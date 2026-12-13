"""Описание источника и извлечение доказательств: из каждой главы текста и из таблиц по изображению страницы."""
from __future__ import annotations

import asyncio
import hashlib
import re
import time

from rapidfuzz import fuzz

from . import db, prompts as P
from .config import SETTINGS
from .llm import CallCtx, LLMError, call_json
from .pdf_ingest import page_png, pdf_path, split_document
from .textnorm import norm_hard, norm_soft, numbers

DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>,;]+[^\s\"<>,;.)])", re.I)
PMID_RE = re.compile(r"PMID:?\s*(\d{6,9})", re.I)


async def extract_biblio(doc: dict, ctx: CallCtx) -> dict:
    """Источник (source онтологии) по первым двум страницам."""
    biblio = doc.get("biblio") or {}
    if biblio.get("title"):
        return biblio
    pages = db.q("SELECT text FROM pages WHERE doc_id=? ORDER BY page_no LIMIT 2", [doc["id"]])
    text = "\n".join(p["text"] for p in pages)[:7000]
    res = await call_json("biblio", P.BIBLIO_SYSTEM, P.biblio_prompt(text), P.BIBLIO_SCHEMA, ctx)
    # DOI и PMID — только те, что есть в тексте
    if res["doi"] and norm_hard(res["doi"]) not in norm_hard(text):
        res["doi"] = ""
    m = DOI_RE.search(text)
    res["doi"] = res["doi"] or (m.group(1) if m else "")
    m = PMID_RE.search(text)
    res["pmid"] = m.group(1) if m else ""
    res["year"] = res["year"] or None
    res["sample_size"] = res["sample_size"] or None
    res["_fingerprint"] = biblio.get("_fingerprint")
    db.update("documents", doc["id"], biblio=res, updated_at=time.time())
    doc["biblio"] = res
    return res


def card_id(doc_id: str, quote: str, statement: str) -> str:
    h = hashlib.sha1(f"{doc_id}|{norm_hard(quote)[:400]}|{norm_soft(statement)}".encode()).hexdigest()
    return "ev_" + h[:12]


def _store_cards(project_id: str, doc_id: str, chunk_id: str, claims: list[dict], run_id: str) -> int:
    """Сохраняет ответ модели, не затирая правки эксперта."""
    now = time.time()
    seen = set()
    for c in claims:
        if not c["quote"].strip() or not c["statement_ru"].strip():
            continue
        cid = card_id(doc_id, c["quote"], c["statement_ru"])
        if cid in seen:
            continue
        seen.add(cid)
        old = db.q1("SELECT auto, override, user_status FROM cards WHERE id=?", [cid])
        if old is None:
            db.upsert("cards", dict(id=cid, project_id=project_id, doc_id=doc_id, chunk_id=chunk_id, auto=c,
                                    status="extracted", run_id=run_id, created_at=now, updated_at=now))
        elif old["override"] and old["auto"] != c:
            db.update("cards", cid, pending_auto=c, run_id=run_id, updated_at=now)
        else:
            upd = dict(auto=c, pending_auto=None, run_id=run_id, updated_at=now)
            if old["user_status"] == "confirmed" and old["auto"] != c:
                upd["user_status"] = None  # эксперт подтверждал прежнее содержимое
            db.update("cards", cid, **upd)
    # пропавшие доказательства фрагмента удаляются, если эксперт их не трогал
    db.ex("DELETE FROM cards WHERE chunk_id=? AND override IS NULL AND user_status IS NULL AND id NOT IN (%s)"
          % ",".join("?" * len(seen)), [chunk_id, *seen])
    return len(seen)


async def _extract_unit(project: dict, doc: dict, unit: dict, ctx: CallCtx) -> None:
    """Один запрос: глава текста (или её часть) или страница с таблицами (картинкой)."""
    db.upsert("chunks", dict(id=unit["id"], doc_id=doc["id"], page_from=unit["page_from"], page_to=unit["page_to"],
                             status="running", error=None, n_claims=0, updated_at=time.time()))
    biblio = doc.get("biblio") or {}
    try:
        if unit["kind"] == "table":
            image = page_png(pdf_path(doc), unit["page_from"])
            res = await call_json("table", P.TABLE_SYSTEM, P.table_prompt(project["title"], biblio, unit["page_from"]),
                                  P.TABLE_SCHEMA, ctx, image=image)
        else:
            res = await call_json("extract", P.EXTRACT_SYSTEM, P.extract_prompt(project["title"], biblio, unit),
                                  P.EXTRACT_SCHEMA, ctx)
    except LLMError as e:
        db.update("chunks", unit["id"], status="error", error=str(e), updated_at=time.time())
        return
    claims = res["claims"]
    for c in claims:
        if unit["kind"] == "table":
            # адрес ячейки вместо дословной цитаты
            c.update(quote=f"{c['table']}; {c['row']}; {c['column']}: {c['value']}", page=unit["page_from"])
        else:
            # страница должна быть в пределах абзаца, из которого цитата; иначе её уточнит проверка цитаты
            paras = unit["paragraphs"]
            para = paras[c["paragraph"] - 1] if 1 <= c["paragraph"] <= len(paras) else unit
            if not para["page_from"] <= c["page"] <= para["page_to"]:
                c["page"] = para["page_from"]
    n = _store_cards(project["id"], doc["id"], unit["id"], claims, ctx.run_id)
    db.update("chunks", unit["id"], status="done", n_claims=n, updated_at=time.time())


def _same_claim(a: dict, b: dict) -> bool:
    """Одно утверждение: тот же раздел КР, субъект, отрицание и возраст, похожие формулировки,
    числа одного факта входят в числа другого (у повтора в аннотации чисел обычно меньше)."""
    key = lambda c: (c.get("kr_section"), norm_soft(c.get("subject") or ""), bool(c.get("negation")),  # noqa: E731
                     c.get("age_group"))
    if key(a) != key(b):
        return False
    na, nb = numbers(a.get("statement_ru") or ""), numbers(b.get("statement_ru") or "")
    return (na <= nb or nb <= na) and fuzz.token_sort_ratio(
        norm_soft(a.get("statement_ru") or ""), norm_soft(b.get("statement_ru") or "")) >= SETTINGS.repeat_threshold


def drop_repeats(doc_id: str) -> int:
    """Повторы одного утверждения в разных главах статьи (аннотация, результаты, обсуждение) — один факт.
    Остаётся факт с большим числом чисел в цитате, потом с более длинной цитатой; удаляются только факты,
    которых не касался эксперт. Правило без модели: на тех же данных результат всегда одинаковый."""
    rows = db.q("SELECT id, auto, override, user_status FROM cards WHERE doc_id=?", [doc_id])
    facts = sorted(((r["id"], db.effective(r), r["override"] is None and r["user_status"] is None) for r in rows),
                   key=lambda f: (-len(numbers(f[1].get("quote") or "")), -len(f[1].get("quote") or ""), f[0]))
    kept, dropped = [], 0
    for fid, c, untouched in facts:
        if untouched and any(_same_claim(c, k) for k in kept):
            db.ex("DELETE FROM cards WHERE id=?", [fid])
            dropped += 1
        else:
            kept.append(c)
    return dropped


async def extract_document(project: dict, doc: dict, ctx: CallCtx, only_failed: bool = False) -> None:
    """Все главы и страницы с таблицами документа, затем удаление повторов."""
    sections, tables = await asyncio.to_thread(split_document, doc)  # книга — минуты, сайт не должен ждать
    units = sections + tables
    # фрагменты прежнего разбиения и их нетронутые экспертом факты удаляются
    current = {u["id"] for u in units}
    done = set()
    for old in db.q("SELECT id, status FROM chunks WHERE doc_id=?", [doc["id"]]):
        if old["id"] not in current:
            db.ex("DELETE FROM cards WHERE chunk_id=? AND override IS NULL AND user_status IS NULL", [old["id"]])
            db.ex("DELETE FROM chunks WHERE id=?", [old["id"]])
        elif old["status"] == "done":
            done.add(old["id"])
    await asyncio.gather(*(_extract_unit(project, doc, u, ctx) for u in units
                           if not (only_failed and u["id"] in done)))
    drop_repeats(doc["id"])
    # страница обработана, если ни один её абзац или таблица не упали
    db.ex("UPDATE pages SET status='done', reason='' WHERE doc_id=? AND kind='body'", [doc["id"]])
    for ch in db.q("SELECT page_from, page_to, error FROM chunks WHERE doc_id=? AND status='error'", [doc["id"]]):
        db.ex("UPDATE pages SET status='error', reason=? WHERE doc_id=? AND page_no BETWEEN ? AND ?",
              [f"Ошибка обработки: {ch['error']}"[:300], doc["id"], ch["page_from"], ch["page_to"]])
