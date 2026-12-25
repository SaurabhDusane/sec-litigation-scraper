"""Can the outcome of an SEC case be predicted from what is known when it is filed?

Design fixed before any score was seen:
- Data: the 10,914 releases in the full export (linked in samples/large_sample_files.txt).
- Only resolved cases (a judgment, consent, settlement or dismissal is recorded).
- Three yes/no outcomes, all reported: settled by consent, civil penalty, disgorgement.
- Inputs: court, SEC office, year, charges, topics, roles, business area. Left out because they
  give the outcome away: the text, amounts, status, judge, admission, judgment fields.
- A stacking ensemble (logistic regression, random forest, gradient boosting; logistic on top).
- Two splits: 5 folds with every release of one case kept together, and train up to 2014 / test from 2015.
- Always next to the score of guessing the most common answer.

    pip install numpy scipy scikit-learn
    python experiments/outcome_prediction.py releases.csv "civil penalty" folds
    python experiments/outcome_prediction.py releases.csv "civil penalty" later
"""
import csv, json, re, sys, time
import numpy as np
from scipy.sparse import hstack, csr_matrix
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier, StackingClassifier
from sklearn.feature_extraction.text import CountVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, balanced_accuracy_score, roc_auc_score
from sklearn.model_selection import GroupKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import FunctionTransformer, MaxAbsScaler

csv.field_size_limit(10**9)
rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8", newline="")))
parts = lambda s: [p.strip() for p in (s or "").split(";") if p.strip()]
END = {"Final Judgment", "Consent Judgment", "Settled", "Summary Judgment", "Default Judgment", "Dismissed"}
def resolved(r):
    return bool(set(parts(r["outcome"])) & END) or re.search(r"Final judgment|Settled|Dismissed", r["case_status"])
kept = [r for r in rows if resolved(r)]
year = np.array([int(re.search(r"(?:19|20)\d\d", r["date"]).group()) for r in kept])
key = lambda r: re.sub(r"[^a-z]", "", re.sub(r"(?i)securities and exchange commission|et al|sec|v\.", "", r["case_title"].lower()))[:24]
group = np.array([key(r) for r in kept])
has = lambda *names: np.array([int(bool(set(parts(r["outcome"])) & set(names))) for r in kept])
targets = {
    "settled by consent": np.array([int(bool(set(parts(r["outcome"])) & {"Consent Judgment", "Settled"}) or "Settled" in r["case_status"]) for r in kept]),
    "civil penalty": has("Civil Penalty", "Civil Monetary Penalty"),
    "disgorgement": has("Disgorgement"),
}
FIELDS = ["court", "sec_regional_office", "charges_and_sections", "legal_topic", "defendant_roles", "company_domain"]
docs = [[f"{f}={p}" for f in FIELDS for p in parts(r[f])] for r in kept]

def features(train, test):
    v = CountVectorizer(analyzer=lambda d: d, min_df=10, binary=True)
    a = v.fit_transform([docs[i] for i in train]); b = v.transform([docs[i] for i in test])
    num = lambda idx: csr_matrix(np.c_[(year[idx] - 1995) / 30, [len(parts(kept[i]["charges_and_sections"])) / 10 for i in idx], [len(parts(kept[i]["respondent"])) / 5 for i in idx]])
    return hstack([a, num(train)]).tocsr(), hstack([b, num(test)]).tocsr()

dense = FunctionTransformer(lambda x: x.toarray(), accept_sparse=True)
def model():
    return StackingClassifier([
        ("lr", make_pipeline(MaxAbsScaler(), LogisticRegression(C=0.3, max_iter=2000))),
        ("rf", RandomForestClassifier(200, min_samples_leaf=3, n_jobs=1, random_state=0)),
        ("gb", make_pipeline(dense, HistGradientBoostingClassifier(max_iter=150, learning_rate=0.08, random_state=0))),
    ], final_estimator=LogisticRegression(), cv=4, n_jobs=1)

def run(name, y, train, test):
    a, b = features(train, test); m = model().fit(a, y[train]); p = m.predict_proba(b)[:, 1]; h = (p >= .5).astype(int)
    guess = int(y[train].mean() >= .5)
    return dict(n=len(test), accuracy=accuracy_score(y[test], h), guess=float((y[test] == guess).mean()),
                balanced=balanced_accuracy_score(y[test], h), auc=roc_auc_score(y[test], p))

if __name__ == "__main__":
    want, split = sys.argv[2], sys.argv[3]; y = targets[want]; t = time.time()
    if split == "later":
        parts_ = [(np.where(year <= 2014)[0], np.where(year >= 2015)[0])]
    else:
        parts_ = list(GroupKFold(5).split(y, y, group))
    runs = [run(want, y, a, b) for a, b in parts_]
    out = {"outcome": want, "split": split, "releases": len(rows), "resolved": len(kept), "cases": len(set(group)),
           "tested": sum(r["n"] for r in runs), "share yes": float(y.mean()), "seconds": round(time.time() - t)}
    out |= {k: float(np.average([r[k] for r in runs], weights=[r["n"] for r in runs])) for k in ("accuracy", "guess", "balanced", "auc")}
    print(json.dumps(out))
