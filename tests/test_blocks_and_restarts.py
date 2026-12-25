"""Runs the real scraper against a stand-in for sec.gov that blocks requests, then stops it partway.

    python -m unittest discover tests
"""
import os
import pathlib
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
PAGES, PER_PAGE = 3, 20
TOTAL = PAGES * PER_PAGE

RUNNER = """
import sys, asyncio, argparse
sys.path.insert(0, sys.argv[1])
import sec_litigation_scraper_v8 as s
s.BASE_URL = sys.argv[2]
s.LIST_URL = s.BASE_URL + "/enforcement-litigation/litigation-releases"
s.RSS_URL = s.LIST_URL + "/rss"
s.REQUEST_DELAY = float(sys.argv[4])
s.RETRY_DELAY = 0.01
asyncio.run(s.run_pipeline(argparse.Namespace(db=sys.argv[3], workers=3, pages=%d, year="", month="",
                                              rss_only=False, incremental=False)))
""" % PAGES


class FakeSec:
    """`answer(path, nth)` returns the status for the nth request of a path."""

    def __init__(self, answer):
        hits = self.hits = Counter()
        lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                with lock:
                    hits[self.path] += 1
                    nth = hits[self.path]
                status = 404 if self.path.endswith("/rss") else answer(self.path, nth)
                body = page(self.path).encode() if status == 200 else b"blocked"
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def page(path):
    case = re.search(r"/lr-(\d+)$", path)
    if case:
        n = case.group(1)
        return (f"<main><p>Litigation Release No. {n}</p><p>Securities and Exchange Commission v. Person {n}</p>"
                f"<p>The complaint, filed in the U.S. District Court for the Southern District of New York, charges "
                f"Person {n} with violating Section 10(b) of the Securities Exchange Act of 1934.</p></main>")
    number = int((re.search(r"[?&]page=(\d+)", path) or [0, 0])[1])
    rows = "".join(
        f'<tr><td>Jan. 1, 2025</td><td><a href="/lr-{n}">Person {n}</a> Release No. LR-{n}</td></tr>'
        for n in range(1000 + number * PER_PAGE, 1000 + (number + 1) * PER_PAGE))
    return f"<table><tr><th>Date</th><th>Respondent</th></tr>{rows}</table>"


class BlocksAndRestarts(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.dir.name, "cases.db")

    def tearDown(self):
        self.dir.cleanup()

    def start(self, site, delay=0.0):
        env = {**os.environ, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        return subprocess.Popen([sys.executable, "-c", RUNNER, str(ROOT), site.url, self.db, str(delay)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)

    def run_to_end(self, site):
        process = self.start(site)
        log = process.communicate(timeout=60)[1].decode()
        self.assertEqual(process.returncode, 0, log[-2000:])
        return log

    def rows(self):
        if not os.path.exists(self.db):
            return []
        with sqlite3.connect(self.db, timeout=5) as c:
            try:
                return c.execute("select source_url, summary, charges_and_sections from cases").fetchall()
            except sqlite3.OperationalError:
                return []

    def assert_complete(self):
        rows = self.rows()
        self.assertEqual(len(rows), TOTAL)
        self.assertEqual(len({r[0] for r in rows}), TOTAL)
        self.assertEqual([r[0] for r in rows if not r[2]], [], "records saved without their contents")

    def test_two_blocked_tries_per_page_lose_nothing(self):
        site = FakeSec(lambda path, nth: 403 if nth <= 2 else 200)
        self.addCleanup(site.close)
        self.run_to_end(site)
        self.assert_complete()

    def test_a_killed_run_continues_without_fetching_again(self):
        site = FakeSec(lambda path, nth: 200)
        self.addCleanup(site.close)
        process = self.start(site, delay=0.1)
        deadline = time.time() + 40
        while len(self.rows()) < 15 and time.time() < deadline:
            time.sleep(0.02)
        process.send_signal(signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM)
        process.communicate()
        saved = {r[0] for r in self.rows()}
        self.assertTrue(15 <= len(saved) < TOTAL, len(saved))
        self.run_to_end(site)
        self.assert_complete()
        again = [u for u in saved if site.hits[u[len(site.url):]] > 1]
        self.assertEqual(again, [])

    def test_pages_blocked_for_a_whole_run_are_fetched_by_the_next(self):
        blocked = True
        site = FakeSec(lambda path, nth: 429 if blocked and re.search(r"/lr-\d*[05]$", path) else 200)
        self.addCleanup(site.close)
        log = self.run_to_end(site)
        self.assertEqual(len(self.rows()), TOTAL - TOTAL // 5, "a blocked page must not count as saved")
        self.assertIn(f"{TOTAL // 5} releases could not be fetched", log)
        blocked = False
        self.run_to_end(site)
        self.assert_complete()

    def test_a_blocked_listing_page_is_reported(self):
        site = FakeSec(lambda path, nth: 403 if "page=1" in path else 200)
        self.addCleanup(site.close)
        log = self.run_to_end(site)
        self.assertEqual(len(self.rows()), TOTAL - PER_PAGE)
        self.assertIn("1 listing page could not be fetched", log)


if __name__ == "__main__":
    unittest.main()
