"""Порог близости по разметке: python calib_eval.py sims.json labels.json
labels.json — {"номер пары": 1 (одна тема) | 0 (разные) | null (непонятно)}.
Подбор на 2/3 пар (номер не делится на 3), проверка на оставшейся трети.
Правило: самый низкий порог, при котором точность объединения на подборе не ниже 90%."""
import json
import sys

sims = json.load(open(sys.argv[1], encoding="utf-8"))["pairs"]
labels = {int(k): v for k, v in json.load(open(sys.argv[2], encoding="utf-8")).items()}
rows = [dict(s, y=labels[s["n"]]) for s in sims if labels.get(s["n"]) is not None]
fit = [r for r in rows if r["n"] % 3]
test = [r for r in rows if not r["n"] % 3]
print(f"размечено {len(rows)} пар (одна тема — {sum(r['y'] for r in rows)}); подбор {len(fit)}, проверка {len(test)}")


def pr(data, v, t):
    tp = sum(1 for r in data if r[v] >= t and r["y"])
    fp = sum(1 for r in data if r[v] >= t and not r["y"])
    fn = sum(1 for r in data if r[v] < t and r["y"])
    p = tp / (tp + fp) if tp + fp else 1.0
    rc = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * p * rc / (p + rc) if p + rc else 0.0
    return p, rc, f1


grid = [round(0.50 + 0.01 * k, 2) for k in range(50)]
names = {"v1": "формулировка", "v2": "субъект + пациенты", "v3": "триплет + пациенты"}
best = {}
for v, name in names.items():
    ok = [t for t in grid if pr(fit, v, t)[0] >= 0.90 and pr(fit, v, t)[1] > 0]
    t90 = ok[0] if ok else None
    tf1 = max(grid, key=lambda t: pr(fit, v, t)[2])
    best[v] = t90
    print(f"\n{name} ({v}):")
    for t in grid[10::5]:
        p, r, f = pr(fit, v, t)
        print(f"  порог {t:.2f}: точность {p:.0%}, полнота {r:.0%}, F1 {f:.2f}")
    if t90 is not None:
        p, r, f = pr(test, v, t90)
        print(f"  ВЫБОР по точности ≥ 90%: {t90:.2f} → на проверке точность {p:.0%}, полнота {r:.0%}, F1 {f:.2f}")
    p, r, f = pr(test, v, tf1)
    print(f"  максимум F1 на подборе: {tf1:.2f} → на проверке точность {p:.0%}, полнота {r:.0%}, F1 {f:.2f}")
json.dump(best, open("thresholds.json", "w"))
