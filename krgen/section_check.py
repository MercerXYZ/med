"""Проверка раздела КР: раздел ставит модель при извлечении, отдельная модель с подробным описанием разделов
проверяет его пачками фактов. При несогласии у факта появляется пометка «глава спорная»."""
from __future__ import annotations

import asyncio
import json

from . import db, prompts as P
from .llm import CallCtx, LLMError, call_json

BATCH = 40
AGE = {"adults": "взрослые", "children": "дети", "mixed": "взрослые и дети"}


def _facts_by_doc(project_id: str) -> dict[str, list[tuple[str, dict]]]:
    out: dict[str, list] = {}
    for r in db.q("SELECT c.id, c.doc_id, c.auto, c.override FROM cards c JOIN documents d ON d.id=c.doc_id "
                  "WHERE c.project_id=? AND d.status!='duplicate' AND COALESCE(c.user_status, '')!='rejected' "
                  "ORDER BY c.id", [project_id]):
        if "kr_section" in (r["override"] or {}):
            db.update("cards", r["id"], section_check=None)  # раздел выбрал эксперт
            continue
        c = db.effective(r)
        if c.get("topic_relevance") != "none":
            out.setdefault(r["doc_id"], []).append((r["id"], c))
    return out


async def _check(project: dict, part: list[tuple[str, dict]], ctx: CallCtx) -> None:
    items = [dict(id=i, kr_section=c.get("kr_section"), statement=c.get("statement_ru"), subject=c.get("subject"),
                  population=c.get("population")) for i, c in part]
    prompt = (f"КР: «{project['title']}». Коды МКБ-10: {', '.join(project.get('icd_codes') or [])}. "
              f"Возрастная группа: {AGE.get(project.get('age_category'), 'не указана')}.\n"
              f"Проверь разделы:\n{json.dumps(items, ensure_ascii=False, indent=0)}")
    try:
        res = await call_json("section_check", P.SECTION_CHECK_SYSTEM, prompt, P.SECTION_CHECK_SCHEMA, ctx)
    except LLMError:
        return  # пометки остаются прежними
    sections = dict((i, c.get("kr_section")) for i, c in part)
    for r in res["results"]:
        if r["id"] in sections:
            disputed = r["section"] != sections[r["id"]]
            db.update("cards", r["id"], section_check=dict(section=r["section"], reason=r["reason"]) if disputed else None)


async def check_sections(project: dict, ctx: CallCtx) -> None:
    # пачки внутри документа: новая статья не сбивает кэш ответов по уже обработанным
    parts = [fs[i:i + BATCH] for fs in _facts_by_doc(project["id"]).values() for i in range(0, len(fs), BATCH)]
    checked = {i for part in parts for i, _ in part}
    for r in db.q("SELECT id FROM cards WHERE project_id=? AND section_check IS NOT NULL", [project["id"]]):
        if r["id"] not in checked:
            db.update("cards", r["id"], section_check=None)  # факт выпал из проверки (отклонён, вне темы)
    await asyncio.gather(*(_check(project, p, ctx) for p in parts))
