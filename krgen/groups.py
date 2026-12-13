"""Группы фактов по теме и противоречия внутри групп. Без модели: на тех же данных результат всегда одинаковый.
Группа — факты разных публикаций об одном и том же (одно вмешательство или один аспект заболевания у тех же
пациентов); вывод и числа у них могут различаться. Близость — косинус эмбеддингов (embed.py)."""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections import defaultdict

import numpy as np
from scipy.cluster.hierarchy import fcluster, linkage
from scipy.spatial.distance import squareform

from . import db, embed, prompts as P
from .config import SETTINGS
from .llm import CallCtx


def source_key(doc_id: str, biblio: dict) -> str:
    """Независимый источник — публикация, а не файл: DOI, иначе название."""
    doi = (biblio.get("doi") or "").lower().strip()
    title = re.sub(r"[^a-zа-я0-9]", "", (biblio.get("title") or "").lower())
    return "doi:" + doi if doi else ("title:" + title if len(title) >= 30 else "doc:" + doc_id)


def live_facts(project_id: str) -> dict[str, dict]:
    """Доказательства, которые идут в группы: подтверждены, с разделом, не из дубликата."""
    docs = {d["id"]: d for d in db.q("SELECT id, filename, status, biblio FROM documents WHERE project_id=?",
                                     [project_id])}
    out = {}
    for r in db.q("SELECT * FROM cards WHERE project_id=? ORDER BY id", [project_id]):
        doc = docs[r["doc_id"]]
        c = db.effective(r)
        ok = r["user_status"] == "confirmed" or (r["status"] == "verified" and r["user_status"] is None)
        if not ok or doc["status"] == "duplicate" or c.get("topic_relevance") == "none" \
                or c.get("kr_section") in (None, P.UNASSIGNED):
            continue
        b = doc["biblio"] or {}
        c.update(_id=r["id"], _doc=r["doc_id"], _src=source_key(r["doc_id"], b),
                 # пересказ чужой работы: дизайн этой статьи к нему не относится
                 _design=None if c.get("secondary_citation") else b.get("study_design"),
                 _year=b.get("year"), _title=b.get("title") or doc["filename"])
        out[r["id"]] = c
    return out


def topic_text(c: dict) -> str:
    """Текст для эмбеддинга: о чём факт (субъект и пациенты), без вывода и чисел."""
    return f"{c.get('subject') or ''}; {c.get('population') or ''}"


STOP = {"при", "для", "без", "или", "после", "перед", "через", "его", "её", "the", "and", "of"}


def _stems(text: str) -> set[str]:
    """Основы слов: первые 5 букв (дексаметазон и декстрометорфан различаются, «гипса» и «гипсом» — нет)."""
    return {w[:5] for w in re.findall(r"[a-zа-яё0-9]+", text.lower()) if len(w) > 2 and w not in STOP}


def subject_overlap(a: str, b: str) -> float:
    """Доля общих основ слов субъекта (от более короткого); если субъекта нет, условие не применяется."""
    sa, sb = _stems(a), _stems(b)
    return len(sa & sb) / min(len(sa), len(sb)) if sa and sb else 1.0


def group_statement(row: dict) -> str:
    return (row.get("override") or {}).get("statement") or row.get("statement") or ""


def group_id(card_ids: list[str]) -> str:
    return "gr_" + hashlib.sha1("|".join(sorted(card_ids)).encode()).hexdigest()[:10]


def conflict_id(side_a: list[str], side_b: list[str]) -> str:
    return "cf_" + hashlib.sha1((",".join(side_a) + "|" + ",".join(side_b)).encode()).hexdigest()[:10]


def _cluster(ids: list[str], facts: dict, vec: dict) -> list[dict]:
    """Иерархическая кластеризация с полной связью (complete linkage): в группе каждая пара фактов не дальше
    порога и с общими словами субъекта. Факты одной публикации и пара «взрослые — дети» в одну группу
    не попадают никогда."""
    if len(ids) == 1:
        return [_group(ids, facts, np.ones((1, 1)))]
    m = np.array([vec[i] for i in ids])
    sim = np.clip(m @ m.T, -1, 1)
    src = np.array([facts[i]["_src"] for i in ids])
    age = np.array([facts[i].get("age_group") or "" for i in ids])
    forbidden = (src[:, None] == src[None, :]) | ((age[:, None] == "adults") & (age[None, :] == "children"))
    subj = [facts[i].get("subject") or "" for i in ids]
    for a in range(len(ids)):
        for b in range(a + 1, len(ids)):
            if not forbidden[a, b] and sim[a, b] >= SETTINGS.group_threshold \
                    and subject_overlap(subj[a], subj[b]) < SETTINGS.group_subject_overlap:
                forbidden[a, b] = True
    dist = np.where(forbidden | forbidden.T, 2.0, 1.0 - sim)
    np.fill_diagonal(dist, 0.0)
    labels = fcluster(linkage(squareform(dist, checks=False), method="complete"),
                      t=1.0 - SETTINGS.group_threshold, criterion="distance")
    members = defaultdict(list)
    for k, label in enumerate(labels):
        members[label].append(k)
    return sorted((_group([ids[k] for k in ks], facts, sim[np.ix_(ks, ks)]) for ks in members.values()),
                  key=lambda g: g["ids"][0])


def _group(ids: list[str], facts: dict, sim: np.ndarray) -> dict:
    """Формулировка группы — факт, ближе всех к остальным (медоида); близость пар — в описании группы."""
    n = len(ids)
    if n == 1:
        stats = dict(docs=1)
    else:
        pairs = sim[np.triu_indices(n, 1)]
        far = np.unravel_index(np.argmin(sim + 2 * np.eye(n)), sim.shape)
        stats = dict(docs=n, mean=round(float(pairs.mean()), 3), min=round(float(pairs.min()), 3),
                     far=[ids[far[0]], ids[far[1]]])
    medoid = ids[int(np.argmax(sim.sum(axis=1)))]
    return dict(ids=ids, statement=facts[medoid].get("statement_ru") or "", stats=stats)


def _conflict(g: dict, facts: dict) -> dict | None:
    """Противоречие внутри темы: часть доказательств говорит «да», часть — «нет» (negation онтологии)."""
    yes = [i for i in g["ids"] if not facts[i].get("negation")]
    no = [i for i in g["ids"] if facts[i].get("negation")]
    if not yes or not no:
        return None
    return dict(side_a=yes, side_b=no, kind="direction",
                description=f"В одной теме доказательства с противоположным выводом: «да» — {len(yes)}, «нет» — {len(no)}")


def _store(project_id: str, section: str, groups: list[dict], conflicts: list[dict], run_id: str | None) -> None:
    """Записывает группы раздела; правки эксперта переносятся на группу с теми же фактами."""
    old = db.q("SELECT * FROM fact_groups WHERE project_id=? AND section=?", [project_id, section])
    rows = [dict(id=group_id(g["ids"]), project_id=project_id, section=section, statement=g["statement"],
                 card_ids=g["ids"], stats=g["stats"], override=None, excluded=0, run_id=run_id) for g in groups]
    # группа, где осталась хотя бы половина прежних фактов, сохраняет id и правки эксперта:
    # от id группы зависит id тезиса, поэтому тезис и его статус тоже сохраняются
    taken = set()
    for o in sorted(old, key=lambda o: -len(o["card_ids"])):
        overlap = lambda r: len(set(r["card_ids"]) & set(o["card_ids"]))  # noqa: E731
        best = max((r for r in rows if r["id"] not in taken), key=overlap, default=None)
        if best and 2 * overlap(best) >= len(o["card_ids"]):
            best.update(id=o["id"], override=o["override"], excluded=o["excluded"])
            taken.add(o["id"])

    # противоречия, решённые экспертом, остаются; остальные пересоздаются
    expert = [(set(c["side_a"]), set(c["side_b"])) for c in
              db.q("SELECT side_a, side_b FROM conflicts WHERE project_id=? AND decided_by='expert'", [project_id])]
    with db.tx():
        db.ex("DELETE FROM fact_groups WHERE project_id=? AND section=?", [project_id, section])
        for r in rows:
            db.upsert("fact_groups", r)
        db.ex("DELETE FROM conflicts WHERE project_id=? AND section=? AND COALESCE(decided_by, '')!='expert'",
              [project_id, section])
        for cf in conflicts:
            a, b = sorted(cf["side_a"]), sorted(cf["side_b"])
            if any(set(a) <= x and set(b) <= y or set(a) <= y and set(b) <= x for x, y in expert):
                continue
            db.upsert("conflicts", dict(id=conflict_id(a, b), project_id=project_id, section=section, side_a=a,
                                        side_b=b, kind=cf["kind"], description=cf["description"], decision=None,
                                        decided_by=None, reason="", run_id=run_id, created_at=time.time()))


async def group_project(project_id: str, ctx: CallCtx) -> None:
    facts = live_facts(project_id)
    ids = sorted(facts)
    vec = dict(zip(ids, await asyncio.to_thread(embed.vectors, [topic_text(facts[i]) for i in ids]))) if ids else {}
    # блок — раздел КР и тип вмешательства: сравниваются только факты одного блока
    blocks: dict[tuple, list[str]] = defaultdict(list)
    for i in ids:
        blocks[(facts[i]["kr_section"], facts[i].get("intervention_type") or "")].append(i)
    by_sec: dict[str, tuple[list, list]] = defaultdict(lambda: ([], []))
    for (section, _), block in sorted(blocks.items()):
        groups = _cluster(block, facts, vec)
        by_sec[section][0].extend(groups)
        by_sec[section][1].extend(c for c in (_conflict(g, facts) for g in groups) if c)
    for section, (groups, conflicts) in by_sec.items():
        _store(project_id, section, groups, conflicts, ctx.run_id)
    # разделы, где подтверждённых доказательств не осталось
    marks = ",".join("?" * len(by_sec))
    db.ex(f"DELETE FROM fact_groups WHERE project_id=? AND section NOT IN ({marks})", [project_id, *by_sec])
    db.ex(f"DELETE FROM conflicts WHERE project_id=? AND section NOT IN ({marks}) "
          "AND COALESCE(decided_by, '')!='expert'", [project_id, *by_sec])
