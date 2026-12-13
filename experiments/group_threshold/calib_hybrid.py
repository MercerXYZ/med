"""Гибридное правило: близость эмбеддингов (субъект + пациенты) и совпадение основ слов субъекта."""
import json
import re
import sys

sys.stdout.reconfigure(encoding="utf-8")
pairs = {p["n"]: p for p in json.load(open("pairs.json", encoding="utf-8"))}
sims = json.load(open("sims.json", encoding="utf-8"))["pairs"]
labels = {int(k): v for k, v in json.load(open("labels.json")).items()}
STOP = {"при", "для", "без", "или", "после", "перед", "через", "его", "её", "the", "and", "of"}


def stems(text: str) -> set[str]:
    words = re.findall(r"[a-zа-яё0-9]+", text.lower())
    return {w[:5] for w in words if len(w) > 2 and w not in STOP}


def overlap(a: str, b: str) -> float:
    sa, sb = stems(a), stems(b)
    return len(sa & sb) / min(len(sa), len(sb)) if sa and sb else 0.0


rows = []
for s in sims:
    y = labels.get(s["n"])
    if y is None:
        continue
    p = pairs[s["n"]]
    rows.append(dict(n=s["n"], y=y, v2=s["v2"], ov=overlap(p["a"]["subj"], p["b"]["subj"])))
fit = [r for r in rows if r["n"] % 3]
test = [r for r in rows if not r["n"] % 3]


def pr(data, t, o):
    pred = lambda r: r["v2"] >= t and r["ov"] >= o  # noqa: E731
    tp = sum(1 for r in data if pred(r) and r["y"])
    fp = sum(1 for r in data if pred(r) and not r["y"])
    fn = sum(1 for r in data if not pred(r) and r["y"])
    p = tp / (tp + fp) if tp + fp else 1.0
    rc = tp / (tp + fn) if tp + fn else 0.0
    return p, rc, (2 * p * rc / (p + rc) if p + rc else 0.0)


grid = [(round(0.5 + 0.02 * i, 2), o) for i in range(24) for o in (0.0, 0.2, 0.34, 0.5, 0.67)]
print("лучшие по F1 на подборе (порог близости, доля общих основ субъекта):")
for t, o in sorted(grid, key=lambda g: -pr(fit, *g)[2])[:8]:
    pf, rf, ff = pr(fit, t, o)
    pt, rt, ft = pr(test, t, o)
    print(f"  {t:.2f}, {o:.2f}: подбор точн {pf:.0%} полн {rf:.0%} F1 {ff:.2f} | проверка точн {pt:.0%} полн {rt:.0%} F1 {ft:.2f}")
ok = [g for g in grid if pr(fit, *g)[0] >= 0.85 and pr(fit, *g)[1] > 0]
best = max(ok, key=lambda g: pr(fit, *g)[1])
pf, rf, _ = pr(fit, *best)
pt, rt, ft = pr(test, *best)
print(f"\nс точностью ≥ 85% и наибольшей полнотой: {best} → подбор точн {pf:.0%} полн {rf:.0%} | проверка точн {pt:.0%} полн {rt:.0%} F1 {ft:.2f}")
for o in (0.34, 0.5):
    for t in (0.6, 0.66, 0.7, 0.76):
        print(f"  {t:.2f}, {o:.2f}: все пары точн {pr(rows, t, o)[0]:.0%} полн {pr(rows, t, o)[1]:.0%} F1 {pr(rows, t, o)[2]:.2f}")
