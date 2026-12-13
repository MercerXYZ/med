"""Подготовка разметки для порога близости.
Векторы формулировок всех подтверждённых фактов → пары из разных документов внутри блоков
(раздел КР, тип вмешательства, совместимый возраст) → равномерная по близости выборка → ещё два варианта
текста для тех же пар. Пишет pairs.json (для разметки, без близостей) и sims.json."""
import json
import random
import sqlite3
import time
from collections import defaultdict

import numpy as np
from fastembed import TextEmbedding

MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
OUT = "/tmp/calib"
db = sqlite3.connect("file:/var/lib/krgen/krgen.sqlite?mode=ro", uri=True)
facts = []
for fid, doc, auto, ov in db.execute(
        "SELECT c.id, c.doc_id, c.auto, c.override FROM cards c JOIN documents d ON d.id=c.doc_id "
        "WHERE c.project_id='prj_f66c1000' AND c.status='verified' AND d.status!='duplicate' ORDER BY c.id"):
    c = {**json.loads(auto), **json.loads(ov or "{}")}
    if c.get("kr_section") in (None, "none") or c.get("topic_relevance") == "none":
        continue
    facts.append(dict(id=fid, doc=doc, sec=c["kr_section"], itype=c.get("intervention_type") or "",
                      age=c.get("age_group") or "unspecified", st=c.get("statement_ru") or "",
                      subj=c.get("subject") or "", pred=c.get("predicate") or "", obj=c.get("object") or "",
                      pop=c.get("population") or "", neg=bool(c.get("negation"))))
print("фактов", len(facts), flush=True)

model = TextEmbedding(MODEL, threads=1)


def emb(texts):
    v = np.array(list(model.embed(texts, batch_size=64)), dtype=np.float32)
    return v / np.linalg.norm(v, axis=1, keepdims=True)


t = time.time()
V1 = emb([f["st"] for f in facts])
np.save(f"{OUT}/v1.npy", V1)
print("векторы формулировок за", round(time.time() - t), "с", flush=True)

blocks = defaultdict(list)
for i, f in enumerate(facts):
    blocks[(f["sec"], f["itype"])].append(i)
cand = []  # (близость, i, j) по всем допустимым парам
for idx in blocks.values():
    idx = np.array(idx)
    S = V1[idx] @ V1[idx].T
    for a in range(len(idx)):
        for b in range(a + 1, len(idx)):
            fa, fb = facts[idx[a]], facts[idx[b]]
            if fa["doc"] == fb["doc"] or {fa["age"], fb["age"]} == {"adults", "children"}:
                continue
            cand.append((float(S[a, b]), int(idx[a]), int(idx[b])))
print("допустимых пар", len(cand), flush=True)

random.seed(20261213)
bins = [(0.30, 0.50, 20), (0.50, 0.60, 22), (0.60, 0.65, 24), (0.65, 0.70, 26), (0.70, 0.75, 28),
        (0.75, 0.80, 28), (0.80, 0.85, 28), (0.85, 0.90, 26), (0.90, 1.01, 22)]
picked = []
for lo, hi, n in bins:
    pool = [p for p in cand if lo <= p[0] < hi]
    picked += random.sample(pool, min(n, len(pool)))
random.shuffle(picked)

need = sorted({i for _, i, j in picked} | {j for _, i, j in picked})
pos = {k: n for n, k in enumerate(need)}
V2 = emb([f"{facts[k]['subj']}; {facts[k]['pop']}" for k in need])
V3 = emb([f"{facts[k]['subj']} {facts[k]['pred']} {facts[k]['obj']}; {facts[k]['pop']}" for k in need])

pairs, sims = [], []
for n, (s1, i, j) in enumerate(picked, start=1):
    fi, fj = facts[i], facts[j]
    pairs.append(dict(n=n, sec=fi["sec"], itype=fi["itype"],
                      a=dict(st=fi["st"], subj=fi["subj"], pop=fi["pop"], age=fi["age"], neg=fi["neg"]),
                      b=dict(st=fj["st"], subj=fj["subj"], pop=fj["pop"], age=fj["age"], neg=fj["neg"])))
    sims.append(dict(n=n, a=fi["id"], b=fj["id"], v1=round(s1, 4),
                     v2=round(float(V2[pos[i]] @ V2[pos[j]]), 4), v3=round(float(V3[pos[i]] @ V3[pos[j]]), 4)))
json.dump(pairs, open(f"{OUT}/pairs.json", "w", encoding="utf-8"), ensure_ascii=False, indent=0)
json.dump(dict(model=MODEL, facts=len(facts), candidates=len(cand), pairs=sims),
          open(f"{OUT}/sims.json", "w", encoding="utf-8"), ensure_ascii=False, indent=0)
print("пар для разметки", len(pairs), "готово", flush=True)
