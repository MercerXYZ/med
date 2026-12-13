"""Сквозной тест конвейера и API с подменённой моделью: python tests/test_pipeline_stub.py"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PDF_DIR = ROOT / "Статьи Разбор клинреков"
PDFS = [PDF_DIR / "311.pdf", PDF_DIR / "588.pdf"]
TMP = Path(tempfile.mkdtemp(prefix="krgen_test_"))
os.environ["KRGEN_DATA"] = str(TMP)  # до импорта krgen: config создаёт папки при импорте
sys.path.insert(0, str(ROOT))

from krgen import db, llm, prompts as P  # noqa: E402
from krgen.config import SETTINGS  # noqa: E402

RESULTS: list[tuple[bool, str, str]] = []


def check(name: str, ok, detail="") -> bool:
    RESULTS.append((bool(ok), name, str(detail)))
    print(("PASS " if ok else "FAIL ") + name + ("" if ok or not detail else f" — {detail}"), flush=True)
    return bool(ok)


# ------------------------------------------------------------ заглушка модели ---

TITLES = {"A": ("Open fractures of long bones: antibiotic prophylaxis consensus", 2019, "rct"),
          "B": ("Fractures of the distal end of the radius treated by internal fixation", 1996, "cohort")}
# раздел, субъект, отрицание, возраст, формулировка, вердикт рецензента
CLAIMS = {
    "A": [("3.2", "антибиотикопрофилактика", False, "adults",
           "Антибиотикопрофилактика снижает риск ранней инфекции у взрослых с открытыми переломами", "supported"),
          ("3.2", "антибиотикопрофилактика", False, "adults",
           "Раннее начало антибиотикопрофилактики уменьшает частоту инфекции у взрослых", "supported"),
          ("3.1", "гипсовая иммобилизация", False, "adults",
           "Гипсовая иммобилизация улучшает функциональный исход у взрослых", "supported"),
          ("3.1", "гипсовая иммобилизация", True, "adults",
           "Гипсовая иммобилизация не улучшает функциональный исход у взрослых", "supported"),
          ("1.3", "", False, "unspecified",
           "Открытые переломы длинных костей часто осложняются инфекцией", "supported"),
          ("3.2", "местные антибиотики", False, "adults",
           "Местные антибиотики дополняют системную профилактику у взрослых", "partial")],
    "B": [("3.2", "антибиотикопрофилактика", True, "adults",
           "Антибиотикопрофилактика не снижает риск инфекции у взрослых после остеосинтеза", "supported"),
          ("1.3", "", False, "unspecified",
           "Переломы дистального отдела лучевой кости часто встречаются у пожилых женщин", "supported"),
          ("2.4", "рентгенография", False, "adults",
           "Рентгенография позволяет оценить смещение отломков у взрослых", "supported"),
          ("2.4", "рентгенография", False, "adults",
           "Рентгенография выявляет внутрисуставной характер перелома у взрослых", "supported"),
          ("3.1", "гипсовая иммобилизация", False, "children",
           "Гипсовая иммобилизация эффективна у детей при переломах без смещения", "supported")],
}
SPEC = {c[4]: c for cs in CLAIMS.values() for c in cs}
FIRST: dict[str, str] = {}      # начало первой страницы → роль документа
GROUP_KEY: dict[str, tuple] = {}  # формулировка группы → (вмешательство, направление, возраст)
STATE = {"delay": 0.0, "calls": 0, "table_claim": False}
FIRST_PARAGRAPH: dict[str, str] = {}  # id документа → текст его первой главы


def _json_after(prompt: str, marker: str):
    return json.loads(prompt[prompt.index(marker) + len(marker):])


def _role_by_title(prompt: str) -> str | None:
    for role, (title, _, _) in TITLES.items():
        if title in prompt:
            return role
    return None


def a_biblio(prompt):
    role = next((r for snip, r in FIRST.items() if snip in prompt), "A")
    title, year, design = TITLES[role]
    return dict(title=title, authors=["Author A", "Author B"], year=year, journal="Test Journal", doi="",
                pmid="", study_design=design, sample_size=0, population="взрослые пациенты")


def _docs_of(role: str) -> list[dict]:
    return db.q("SELECT * FROM documents WHERE json_extract(biblio, '$.title')=?", [TITLES[role][0]])


def _first_paragraph(doc: dict) -> str:
    from krgen.pdf_ingest import split_document
    if doc["id"] not in FIRST_PARAGRAPH:
        FIRST_PARAGRAPH[doc["id"]] = split_document(doc)[0][0]["text"]
    return FIRST_PARAGRAPH[doc["id"]]


def a_extract(prompt):
    """Все факты документа — в ответе на его первую главу; цитаты — строки страниц документа.
    Первое утверждение документа A повторяется с другой цитатой — код должен оставить один факт."""
    role = _role_by_title(prompt)
    text = prompt.split("ТЕКСТ (абзацы [¶N], маркеры [[PAGE N]] — номера страниц PDF):\n<<<\n", 1)[1][:-4]
    docs = [d for d in _docs_of(role) if _first_paragraph(d) == text] if role else []
    if not docs:
        return {"claims": []}
    cands, seen = [], set()
    for pg in db.q("SELECT page_no, text FROM pages WHERE doc_id=? ORDER BY page_no", [docs[0]["id"]]):
        for line in pg["text"].split("\n"):
            line = line.strip()
            if len(line) >= 45 and not re.search(r"\d", line) and line not in seen:
                seen.add(line)
                cands.append((pg["page_no"], line))
    claims = []
    for k, (sec, subj, neg, age, stmt, _) in enumerate(CLAIMS[role]):
        page, quote = cands[(2 * k) % len(cands)]
        c = dict(paragraph=1, quote=quote, page=page, statement_ru=stmt, subject=subj, predicate="влияет на", object="исход",
                 negation=neg, population="дети" if age == "children" else "взрослые пациенты", age_group=age,
                 conditions="", dose="", timing="", topic_relevance="direct", secondary_citation=False,
                 kr_section=sec)
        if not sec.startswith("1"):
            c["intervention_type"] = "diagnostic" if sec.startswith("2") else "therapeutic"
        claims.append(c)
    if role == "A":
        page, quote = cands[-1]
        claims.append(dict(claims[0], quote=quote, page=page))
    return {"claims": claims}


TABLE_STATEMENT = "В таблице приведено значение показателя у взрослых пациентов"


def a_table(prompt):
    """Факт из таблицы, если включено: значение и подпись строки берутся из текста страницы."""
    role = _role_by_title(prompt)
    if not (STATE["table_claim"] and role):
        return {"claims": []}
    page = int(re.search(r"Страница (\d+) PDF", prompt).group(1))
    text = db.q1("SELECT text FROM pages WHERE doc_id=? AND page_no=?", [_docs_of(role)[0]["id"], page])["text"]
    value = re.search(r"\d+(?:\.\d+)?", text).group(0)
    label = next(w for w in text.split() if len(w) > 5 and w.isalpha())
    return {"claims": [dict(table="Table 1", row=label, column="", value=value, statement_ru=TABLE_STATEMENT,
                            subject=label, predicate="равно", object=value, negation=False,
                            population="взрослые пациенты", age_group="adults", conditions="", dose="", timing="",
                            topic_relevance="direct", secondary_citation=False, kr_section="3.1")]}


def a_judge(prompt):
    out = []
    for it in _json_after(prompt, "Проверь доказательства:\n"):
        verdict = SPEC[it["statement_ru"]][5] if it["statement_ru"] in SPEC else "supported"
        out.append(dict(card_id=it["card_id"], entailment=verdict, numbers_ok=True, negation_ok=True,
                        population_ok=True, issues=[] if verdict == "supported" else ["Формулировка шире цитаты"]))
    return {"results": out}


def _statement(key: tuple) -> str:
    subj, neg, age = key
    st = f"{subj or 'Сведения о заболевании'}: {'неэффективно' if neg else 'эффективно'} ({age})"
    GROUP_KEY[st] = key
    return st


def _opposite(k1: tuple, k2: tuple) -> bool:
    return k1[0] == k2[0] and k1[2] == k2[2] and k1[1] != k2[1]


DISPUTED = "Местные антибиотики дополняют системную профилактику у взрослых"


def a_section_check(prompt):
    out = []
    for it in _json_after(prompt, "Проверь разделы:\n"):
        disputed = it["statement"] == DISPUTED
        out.append(dict(id=it["id"], section="3.3" if disputed else it["kr_section"],
                         reason="Антибиотики — раздел 3.3" if disputed else ""))
    return {"results": out}


def a_group(prompt):
    buckets: dict[tuple, list[str]] = {}
    for it in _json_after(prompt, "Факты:\n"):
        buckets.setdefault((it.get("subject", ""), it["negation"], it["age_group"]), []).append(it["id"])
    groups = [dict(statement=_statement(k), card_ids=ids) for k, ids in buckets.items()]
    conflicts = [dict(side_a=buckets[k1], side_b=buckets[k2], kind="direction",
                      description=f"Противоположные выводы: {k1[0]}")
                 for k1 in buckets for k2 in buckets if not k1[1] and _opposite(k1, k2)]
    return {"groups": groups, "conflicts": conflicts}


def a_group_merge(prompt):
    items = _json_after(prompt, "Группы:\n")
    # группа из одного факта собрана без модели: её формулировка — формулировка факта
    key = {it["id"]: GROUP_KEY.get(it["statement"]) or tuple(SPEC[it["statement"]][1:4]) for it in items}
    buckets: dict[tuple, list[dict]] = {}
    for it in items:
        buckets.setdefault(key[it["id"]], []).append(it)
    merge = [[x["id"] for x in b] for b in buckets.values() if len({x["part"] for x in b}) > 1]
    conflicts = [dict(side_a=[x["id"]], side_b=[y["id"]], kind="direction", description="Расхождение между частями")
                 for x in items for y in items
                 if x["part"] != y["part"] and not key[x["id"]][1] and _opposite(key[x["id"]], key[y["id"]])]
    return {"merge": merge, "conflicts": conflicts}


def a_synth(prompt):
    section = re.search(r"Раздел (\S+) «", prompt).group(1)
    theses = []
    for g in _json_after(prompt, "Группы:\n"):
        specs = [SPEC[f["statement"]] for f in g["facts"]]
        iv = specs[0][1] or "наблюдение"
        neg = all(s[2] for s in specs)
        body = f"применение метода «{iv}» у пациентов с переломами с целью улучшения исхода"
        crit = section.startswith("2")
        theses.append(dict(
            group_id=g["group_id"], insufficient=False, body=body, body_genitive="применения" + body[10:],
            comment="Данные одного исследования.", subsection_title="", direction="negative" if neg else "positive",
            evidence_backed_core=body, expert_additions=[],
            intervention=dict(action=iv, target_population="пациенты с переломами", comparator="",
                              outcome="улучшение исхода", mnn=""),
            quality_criterion=dict(is_criterion=crit, criterion_text=f"Выполнена {iv}" if crit else "",
                                   measurable=crit)))
    return {"theses": theses}


def a_narrative(prompt):
    section = re.search(r"Раздел (\S+) «", prompt).group(1)
    sec = section if section in P.NARRATIVE_SECTIONS else "7"
    paras = []
    for g in _json_after(prompt, "Группы фактов:\n"):
        ids = [f["id"] for f in g["facts"]]
        paras.append(dict(topic="Эпидемиология", insufficient=False, section=sec,
                          paragraph=f"{g['statement']} [{', '.join(ids)}].", fact_ids=ids))
    return {"paragraphs": paras}


ANSWERS = dict(biblio=a_biblio, extract=a_extract, table=a_table, judge=a_judge, section_check=a_section_check,
               group=a_group,
               group_merge=a_group_merge, synth=a_synth, narrative=a_narrative)


async def fake_call_json(purpose, system, prompt, schema, ctx, image=None):
    if STATE["delay"]:
        await asyncio.sleep(STATE["delay"])
    if purpose in ("table", "judge") and image is not None:
        STATE["images"] = STATE.get("images", 0) + 1
    res = ANSWERS[purpose](prompt)
    err = llm._validate(res, schema)
    if err:
        raise AssertionError(f"заглушка {purpose}: {err}")
    STATE["calls"] += 1
    llm._log(ctx, purpose, f"fake_{purpose}_{STATE['calls']}", False,
             {"input_tokens": len(prompt) // 4, "output_tokens": 50}, 0.001, 1, 1)
    return res


async def no_sdk(*a, **kw):
    raise RuntimeError("реальный вызов модели в тесте запрещён")


def patch_model():
    llm._sdk_call = no_sdk
    llm.call_json = fake_call_json
    import importlib
    for name in ("extract", "verify", "section_check", "groups", "synth", "pipeline", "server"):
        importlib.import_module("krgen." + name)
    for name, mod in list(sys.modules.items()):
        if name.startswith("krgen.") and hasattr(mod, "call_json"):
            mod.call_json = fake_call_json


# ------------------------------------------------------------------- проверки ---

DISCLAIMERS = ("не предназначен", "черновик для экспертной", "для экспертной проверки", "предварительно, требует",
               "требует подтверждения экспертом", "требуется решение эксперта", "требует проверки",
               "должен быть проверен", "ассистент")


def part_rules() -> None:
    from krgen import resolve
    f = lambda design, age="adults": dict(age_group=age, _design=design, _src=design)  # noqa: E731
    facts = {"x": f("rct"), "y": f("cohort"), "z": f("cohort", "children")}
    check("противоречие о разных группах пациентов → оставить оба",
          resolve.decide(["x"], ["z"], "3.1", facts, "direction")[0] == "keep_both")
    check("разные оценки в описательном разделе → оставить оба",
          resolve.decide(["x"], ["y"], "1.3", facts, "numbers")[0] == "keep_both"
          and resolve.decide(["x"], ["y"], "3.1", facts, "numbers")[0] == "prefer_a")


def part_repeats(pid: str) -> None:
    stmt = CLAIMS["A"][0][4]
    n = sum(db.effective(r).get("statement_ru") == stmt for r in db.q("SELECT * FROM cards WHERE project_id=?", [pid]))
    check("повтор утверждения в статье — один факт", n == 1, n)


def part_ontology() -> None:
    schema = json.loads((ROOT / "kr_recommendation.schema.json").read_text(encoding="utf-8"))
    defs = schema["$defs"]

    def resolve(node):
        if isinstance(node, list):
            return [resolve(x) for x in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref = defs[node["$ref"].split("/")[-1]]
            return resolve({**ref, **{k: v for k, v in node.items() if k != "$ref"}})
        return {k: resolve(v) for k, v in node.items() if k != "$comment"}

    def part(name, keys=None):
        d = resolve(defs[name])
        if keys:
            d["properties"] = {k: d["properties"][k] for k in keys}
            d["required"] = [k for k in d.get("required", []) if k in keys]
        return {name: d}

    parts = {"ONT_SOURCE": part("source"),
             "ONT_EVIDENCE": part("evidence_unit", ["subject", "predicate", "object", "negation", "intervention_type"]),
             "ONT_SECTIONS": part("kr_section_enum"), "ONT_CONSENSUS": part("consensus"),
             "ONT_THESIS": part("recommendation_thesis", ["subsection_title", "statement", "direction",
                                                          "strength_phrase", "intervention", "evidence_backed_core",
                                                          "expert_additions", "quality_criterion"])}
    check("куски онтологии в промптах совпадают с kr_recommendation.schema.json",
          all(json.loads(getattr(P, k)) == v for k, v in parts.items()))
    used = {"BIBLIO_SYSTEM": ["ONT_SOURCE"], "JUDGE_SYSTEM": ["ONT_EVIDENCE"],
            "SECTION_CHECK_SYSTEM": ["ONT_SECTIONS"], "GROUP_SYSTEM": ["ONT_CONSENSUS"],
            "GROUP_MERGE_SYSTEM": ["ONT_CONSENSUS"], "SYNTH_SYSTEM": ["ONT_THESIS"]}
    check("каждый этап получает в промпт свою часть онтологии",
          all(getattr(P, o) in getattr(P, k) for k, os_ in used.items() for o in os_))
    check("извлечение получает онтологию целиком",
          json.loads(P.ONT_FULL) == schema and P.ONT_FULL in P.EXTRACT_SYSTEM and P.ONT_FULL in P.TABLE_SYSTEM)
    meta = defs["kr_meta"]["properties"]
    check("перечисления совпадают с онтологией",
          P.STUDY_DESIGNS == defs["study_design_enum"]["enum"]
          and list(P.SECTIONS) == defs["kr_section_enum"]["enum"]
          and P.INTERVENTION_TYPES == defs["intervention_type_enum"]["enum"]
          and P.PHRASES == defs["recommendation_thesis"]["properties"]["strength_phrase"]["enum"]
          and P.AGE_CATEGORIES == meta["age_category"]["enum"] and P.ICD_PATTERN == meta["icd_codes"]["items"]["pattern"])
    check("раздел КР ставится при извлечении",
          P.EXTRACT_SCHEMA["properties"]["claims"]["items"]["properties"]["kr_section"]["enum"]
          == [*P.SECTIONS, P.UNASSIGNED] and "kr_section" in P.TABLE_SCHEMA["properties"]["claims"]["items"]["required"])


def kr_items(model: dict) -> list[dict]:
    return [it for s in model["sections"] for it in s["items"] if it.get("id")]


def part_pipeline() -> str:
    from krgen import export, pipeline, projects, resolve, synth
    from krgen.groups import group_statement, live_facts
    from krgen.pdf_ingest import add_document

    SETTINGS.cluster_batch = 2  # несколько пачек в разделе — проверяется и проход group_merge
    p = projects.create_project("Переломы дистального отдела костей предплечья", "mixed",
                                ["S52.5", "S52.6"], "Тестовая организация")
    pid = p["id"]
    docs = [add_document(pid, f) for f in PDFS]
    for d, role in zip(docs, "AB"):
        first = db.q1("SELECT text FROM pages WHERE doc_id=? AND page_no=1", [d["id"]])["text"]
        FIRST[first[:150]] = role
    check("документы загружены", all(d["status"] == "queued" for d in docs), [d["status"] for d in docs])

    try:
        asyncio.run(pipeline.run_project(pid, stages=["extract", "bogus"]))
        check("неизвестный этап отклоняется", False, "нет ValueError")
    except ValueError:
        check("неизвестный этап отклоняется", True)

    rid = asyncio.run(pipeline.run_project(pid))
    run = db.q1("SELECT * FROM runs WHERE id=?", [rid])
    check("прогон завершён", run["status"] == "completed", f"{run['status']}: {run['error']}")
    check("журнал этапов", {e["stage"] for e in run["log"]} >= set(pipeline.STAGES), sorted({e["stage"] for e in run["log"]}))

    cards = db.q("SELECT * FROM cards WHERE project_id=?", [pid])
    by_status = {}
    for c in cards:
        by_status[c["status"]] = by_status.get(c["status"], 0) + 1
    n_claims = sum(len(v) for v in CLAIMS.values())
    check("факты извлечены", len(cards) == n_claims, f"{len(cards)} из {n_claims}")
    not_ok = [(db.effective(c)["statement_ru"][:40], c["verification"]["issues"]) for c in cards
              if c["status"] != "verified"]
    check("факты подтверждены проверкой", by_status.get("verified") == n_claims - 1 and by_status.get("needs_review") == 1,
          (by_status, not_ok))
    check("триплет онтологии в фактах", all({"subject", "predicate", "object", "negation"} <= set(c["auto"]) for c in cards))
    live = live_facts(pid)
    check("живые факты: без needs_review", len(live) == n_claims - 1, len(live))
    stmt_id = {f["statement_ru"]: i for i, f in live.items()}

    groups = db.q("SELECT * FROM fact_groups WHERE project_id=?", [pid])
    check("группы созданы", len(groups) == 7, [(g["section"], len(g["card_ids"])) for g in groups])
    check("у групп есть формулировки", all(group_statement(g) for g in groups))
    check("есть группа из нескольких фактов", any(len(g["card_ids"]) > 1 for g in groups))
    check("группа не смешивает направления",
          all(len({live[i]["negation"] for i in g["card_ids"] if i in live}) == 1 for g in groups))
    abx = {stmt_id[c[4]] for c in CLAIMS["A"][:2]}
    check("одинаковые факты из разных пачек слиты", any(set(g["card_ids"]) == abx for g in groups),
          [g["card_ids"] for g in groups if g["section"] == "3.2"])

    cfs = db.q("SELECT * FROM conflicts WHERE project_id=?", [pid])
    check("противоречия найдены", len(cfs) >= 2, len(cfs))
    check("у противоречий есть стороны", all(c["side_a"] and c["side_b"] for c in cfs))
    rule_ok = all((c["decision"], c["reason"]) == resolve.decide(c["side_a"], c["side_b"], c["section"], live, c["kind"])
                  for c in cfs if c["decided_by"] != "expert")
    check("решения по правилам", rule_ok, [(c["section"], c["decision"], c["reason"]) for c in cfs])
    b_neg = stmt_id[CLAIMS["B"][0][4]]
    cast = {stmt_id[CLAIMS["A"][2][4]], stmt_id[CLAIMS["A"][3][4]]}
    abx_cf = [c for c in cfs if b_neg in c["side_a"] + c["side_b"]]
    cast_cf = [c for c in cfs if set(c["side_a"] + c["side_b"]) == cast]
    check("УДД 2 против 3 → сильная сторона", abx_cf and all(
        c["decision"] == ("prefer_b" if b_neg in c["side_a"] else "prefer_a") for c in abx_cf),
        [(c["decision"], c["reason"]) for c in abx_cf])
    check("равные доказательства → решение не принято", len(cast_cf) == 1 and cast_cf[0]["decision"] is None,
          [(c["decision"], c["reason"]) for c in cast_cf])
    excl = resolve.excluded_fact_ids(pid)
    check("исключённые факты", excl == cast | {b_neg}, (len(excl), excl ^ (cast | {b_neg})))

    m = export.kr_model(pid)
    items = kr_items(m)
    theses = [i for i in items if i["type"] == "thesis"]
    texts = [i for i in items if i["type"] == "text"]
    check("КР: тезисы и абзацы", len(theses) == 3 and len(texts) == 1, (len(theses), len(texts)))
    check("КР: факты проигравших сторон не используются", not ({f for i in items for f in i["fact_ids"]} & excl))
    check("КР: тезис со ссылками и уровнями", all(t["refs"] and t["udd"] and t["uur"] and t["grade"] for t in theses),
          [(t["udd"], t["uur"], t["refs"]) for t in theses])
    rows = [db.effective(r) for r in db.q("SELECT * FROM theses WHERE project_id=?", [pid])]
    recs = [t for t in rows if t.get("kind") != "narrative"]
    check("тезисы по онтологии: вводная фраза из направления и УУР, шкала УДД из типа вмешательства",
          all(t["strength_phrase"] == synth.strength_phrase(t["direction"], t["uur"])
              and t["statement"].startswith(t["strength_phrase"])
              and t["intervention"]["scale_ref"] == ("udd_diagnostic" if t["intervention"]["type"] == "diagnostic"
                                                     else "udd_treatment")
              and t["consensus"]["agreement"] in ("consistent", "mixed", "conflicting") for t in recs),
          [(t["strength_phrase"], t["uur"], t["intervention"]["type"]) for t in recs])
    check("КР: абзац со ссылками", texts and texts[0]["refs"] == [1, 2] and "[1, 2]" in texts[0]["text"]
          and "ev_" not in texts[0]["text"] and "ev_" not in texts[0]["body"], texts and texts[0]["text"])
    check("КР: литература", len(m["references"]) == 2, len(m["references"]))
    check("КР: критерий качества", len(m["criteria"]) == 1, m["criteria"])
    check("КР: свежая после сборки", not projects.kr_is_stale(pid))
    meta = (db.q1("SELECT meta FROM projects WHERE id=?", [pid])["meta"] or {})
    check("время сборки КР записано", meta.get("kr_built_at"))

    out = TMP / "export"
    files = export.export_all(pid, out)
    names = [f.name for f in files]
    check("экспорт: json, md, docx",
          [n.rsplit(".", 1)[1] for n in names] == ["json", "md", "docx"] and all(f.stat().st_size for f in files),
          names)
    md = files[1].read_text(encoding="utf-8")
    from docx import Document
    docx_text = "\n".join(p.text for p in Document(files[2]).paragraphs)
    check("в Markdown и Word нет дисклеймеров и флагов",
          not any(d in (md + docx_text).lower() for d in DISCLAIMERS) and "Числа не найдены" not in md + docx_text)
    check("Markdown: разделы и уровни", "## 3. Лечение" in md and "Уровень убедительности рекомендаций" in md
          and "Нет данных в загруженных источниках." in md and "## Список литературы" in md, md[:300])
    snap = TMP / "snapshots" / rid
    check("снимок прогона", all((snap / f).exists() for f in ("draft.docx", "draft.md", "export.json", "summary.json")))
    summ = json.loads((snap / "summary.json").read_text(encoding="utf-8"))
    check("сводка снимка", summ["n_facts"] == n_claims and summ["n_groups"] == 7 and summ["n_theses"] == 3
          and summ["calls"] > 0 and summ["n_conflicts_open"] == 1, summ)

    # решения эксперта и пересборка КР
    cid = cast_cf[0]["id"]
    projects.decide_conflict(cid, "keep_both", "оба верны")
    check("решение эксперта сохранено", db.q1("SELECT decision, decided_by FROM conflicts WHERE id=?", [cid])
          == dict(decision="keep_both", decided_by="expert"))
    check("КР устарела после решения", projects.kr_is_stale(pid))
    abx_group = next(g for g in groups if set(g["card_ids"]) == abx)
    projects.edit_group(abx_group["id"], statement="Антибиотикопрофилактика при открытых переломах у взрослых")
    child = next(g for g in groups if stmt_id[CLAIMS["B"][4][4]] in g["card_ids"])
    projects.edit_group(child["id"], excluded=True)
    g2 = db.q1("SELECT * FROM fact_groups WHERE id=?", [abx_group["id"]])
    check("правка формулировки группы", group_statement(g2).startswith("Антибиотикопрофилактика при")
          and g2["statement"] != group_statement(g2))
    check("решение меняет доказательства КР", cast <= {f["_id"] for fs in synth.kr_evidence(pid).values() for f in fs})
    rid2 = asyncio.run(pipeline.run_project(pid, stages=["resolve", "kr"]))
    run2 = db.q1("SELECT status, error FROM runs WHERE id=?", [rid2])
    check("пересборка КР завершена", run2["status"] == "completed", run2)
    check("КР свежая после пересборки", not projects.kr_is_stale(pid))
    m2 = export.kr_model(pid)
    items2 = kr_items(m2)
    th2 = [i for i in items2 if i["type"] == "thesis"]
    used2 = {f for i in items2 for f in i["fact_ids"]}
    check("КР после решений: оба факта противоречия вошли", cast <= used2 and len(th2) == 4, (len(th2), cast - used2))
    check("исключённая группа не вошла в КР", stmt_id[CLAIMS["B"][4][4]] not in used2)
    check("тезис с отрицательным выводом", any(t["phrase"].startswith("Не рекомендуется") for t in th2),
          [t["phrase"] for t in th2])
    # повторная группировка сохраняет правки эксперта
    asyncio.run(pipeline.run_project(pid, stages=["group", "resolve", "kr"]))
    g3 = db.q1("SELECT * FROM fact_groups WHERE id=?", [abx_group["id"]])
    ch3 = db.q1("SELECT excluded FROM fact_groups WHERE id=?", [child["id"]])
    cf3 = db.q1("SELECT decision, decided_by FROM conflicts WHERE id=?", [cid])
    check("перегруппировка: правки групп и решения сохранены",
          g3 and (g3.get("override") or {}).get("statement") and ch3 and ch3["excluded"] == 1
          and cf3 == dict(decision="keep_both", decided_by="expert"), (g3 and g3.get("override"), ch3, cf3))
    return pid


def part_api(pid: str) -> None:
    from fastapi.testclient import TestClient
    from krgen import projects
    from krgen.server import app

    with TestClient(app) as c:
        r = c.get("/")
        check("GET / отдаёт интерфейс без кэша", r.status_code == 200 and "app.js" in r.text
              and r.headers.get("cache-control") == "no-cache")
        check("GET /static/app.js", c.get("/static/app.js").status_code == 200)
        r = c.get("/api/projects")
        check("GET /api/projects", r.status_code == 200 and any(p["id"] == pid for p in r.json())
              and set(r.json()[0]) == {"id", "title", "created_at"}, r.text[:200])
        bad = [dict(title="Второй проект", icd_codes=["bad"]), dict(title="Второй проект", icd_codes=[]),
               dict(title="КР", icd_codes=["S52.5"]), dict(title="Второй проект", icd_codes=5)]
        codes = [c.post("/api/projects", json=dict(b, age_category="adults", developer_org="")).status_code
                 for b in bad]
        check("POST /api/projects: проверка темы и МКБ", codes == [400] * 4, codes)
        r = c.post("/api/projects", json=dict(title="Второй проект", age_category="adults",
                                              icd_codes=["S52.5"], developer_org="Орг"))
        check("POST /api/projects", r.status_code == 200 and r.json()["id"].startswith("prj_"), r.text[:200])
        pid2 = r.json()["id"]

        r = c.get(f"/api/projects/{pid}")
        d = r.json()
        check("GET /api/projects/{pid}", r.status_code == 200 and set(d) == {"project", "counts", "run", "running"}
              and set(d["counts"]) >= {"documents", "facts", "facts_verified", "facts_review", "facts_rejected",
                                       "groups", "conflicts", "conflicts_open", "theses"}
              and d["counts"]["documents"] == 2 and d["counts"]["conflicts_open"] == 0 and d["run"]["status"] == "completed",
              d.get("counts"))
        check("404 для несуществующего проекта", c.get("/api/projects/nope").status_code == 404)

        with open(PDFS[0], "rb") as f:
            r = c.post(f"/api/projects/{pid2}/upload", files=[("files", (PDFS[0].name, f, "application/pdf")),
                                                              ("files", ("notes.txt", b"x", "text/plain"))])
        up = r.json()
        check("POST upload", r.status_code == 200 and up[0]["id"] and up[0]["status"] == "queued"
              and up[1]["status"] == "error", up)
        db.upsert("documents", dict(id="doc_nofile", project_id=pid2, filename="nofile.pdf", n_pages=1, status="duplicate",
                                    biblio={}, created_at=time.time()))

        r = c.get(f"/api/projects/{pid}/documents")
        docs = r.json()
        check("GET documents", r.status_code == 200 and len(docs) == 2 and all(
            set(x) >= {"id", "filename", "n_pages", "status", "status_label", "detail", "facts", "pages", "biblio"}
            for x in docs) and all(x["status_label"] == "обработан" for x in docs), [x["status"] for x in docs])
        doc_id = docs[0]["id"]
        r = c.get(f"/api/docs/{doc_id}/pdf")
        check("GET pdf", r.status_code == 200 and r.content[:4] == b"%PDF")
        check("нет файла PDF → 404", c.get("/api/docs/doc_nofile/pdf").status_code == 404
              and c.get("/api/docs/doc_nofile/page/1.png").status_code == 404)

        r = c.get(f"/api/projects/{pid}/facts")
        fl = r.json()
        check("GET facts", r.status_code == 200 and fl["total"] == 11 and set(fl["items"][0]) >= {
            "id", "statement", "section", "status", "user_status", "doc_id", "filename", "page"}, fl.get("total"))
        totals = {s: c.get(f"/api/projects/{pid}/facts", params={"status": s}).json()["total"]
                  for s in ("verified", "needs_review", "unverified", "confirmed", "rejected")}
        check("фильтр фактов по статусу", totals == dict(verified=10, needs_review=1, unverified=0, confirmed=0,
                                                          rejected=0), totals)
        check("фильтры: раздел, документ, поиск, страницы",
              c.get(f"/api/projects/{pid}/facts", params={"section": "3.1"}).json()["total"] == 3
              and c.get(f"/api/projects/{pid}/facts", params={"doc": doc_id}).json()["total"] in (5, 6)
              and c.get(f"/api/projects/{pid}/facts", params={"q": "рентгенография"}).json()["total"] == 2
              and len(c.get(f"/api/projects/{pid}/facts", params={"limit": 4, "offset": 8}).json()["items"]) == 3)
        check("неверный статус фильтра → 400", c.get(f"/api/projects/{pid}/facts", params={"status": "x"}).status_code == 400)
        disputed = c.get(f"/api/projects/{pid}/facts", params={"section": "disputed"}).json()["items"]
        check("глава спорная: фильтр и пометка", len(disputed) == 1 and disputed[0]["disputed"]
              and disputed[0]["statement"] == DISPUTED and disputed[0]["section"] == "3.2", disputed)
        if disputed:
            did = disputed[0]["id"]
            sc = c.get(f"/api/facts/{did}").json()["section_check"]
            check("глава спорная: предложенный раздел и причина", sc == {"section": "3.3", "reason": "Антибиотики — раздел 3.3"}, sc)
            r = c.patch(f"/api/facts/{did}", json={"kr_section": "3.2"})
            check("эксперт оставил раздел — пометка снята", r.status_code == 200 and r.json()["section_check"] is None
                  and r.json()["section"] == "3.2")

        fid = next(x["id"] for x in fl["items"] if x["section"] == "3.2" and x["status"] == "verified")
        r = c.get(f"/api/facts/{fid}")
        f = r.json()
        check("GET fact", r.status_code == 200 and set(f) >= {
            "id", "statement", "quote", "page", "section", "subject", "predicate", "object", "negation",
            "intervention_type", "population", "age_group", "dose", "timing", "conditions",
            "secondary_citation", "topic_relevance", "status", "user_status", "source", "checks", "judge", "group_id"}
            and f["group_id"] and f["checks"] and all(set(x) == {"ok", "text"} for x in f["checks"])
            and set(f["source"]) >= {"doc_id", "filename", "title", "year", "design", "doi"}, f)
        page = f["page"]
        r = c.get(f"/api/docs/{f['doc_id']}/page/{page}.png", params={"card": fid})
        check("GET page png с подсветкой", r.status_code == 200 and r.content[:4] == b"\x89PNG")
        check("png: страница вне документа → 404", c.get(f"/api/docs/{f['doc_id']}/page/999.png").status_code == 404)
        r = c.patch(f"/api/facts/{fid}", json={"object": "снижение инфекций", "comment": "уточнение"})
        check("PATCH fact", r.status_code == 200 and r.json()["object"] == "снижение инфекций" and r.json()["edited"])
        r = c.patch(f"/api/facts/{fid}", json={"intervention_type": "surgery"})
        check("PATCH fact: значение вне перечисления онтологии → 400", r.status_code == 400, r.text[:200])
        before = db.q1("SELECT override FROM cards WHERE id=?", [fid])["override"]
        r = c.patch(f"/api/facts/{fid}", json={"page": "abc"})
        check("PATCH fact: неверный тип → 400 без записи", r.status_code == 400
              and db.q1("SELECT override FROM cards WHERE id=?", [fid])["override"] == before, r.text[:200])
        r = c.post(f"/api/facts/{fid}/status", json={"status": "confirmed"})
        check("POST fact status", r.status_code == 200 and r.json()["user_status"] == "confirmed")
        check("статус факта: проверка значения", c.post(f"/api/facts/{fid}/status", json={"status": "x"}).status_code == 400)
        # факт остаётся подтверждённым: после правки триплета он ждёт повторной смысловой проверки
        check("404 для несуществующего факта", c.get("/api/facts/ev_nope").status_code == 404)

        r = c.get(f"/api/projects/{pid}/groups")
        gs = r.json()
        flat = [g for s in gs["sections"] for g in s["groups"]]
        check("GET groups", r.status_code == 200 and len(flat) == 7 and all(set(g) >= {
            "id", "statement", "auto_statement", "edited", "excluded", "n_facts", "n_sources", "in_conflict", "facts"}
            for g in flat) and all(set(s) >= {"section", "title", "groups"} for s in gs["sections"])
            and any(g["edited"] for g in flat) and any(g["excluded"] for g in flat), len(flat))
        gid = next(g["id"] for g in flat if g["n_facts"] == 2 and g["section"] == "2.4")
        r = c.patch(f"/api/groups/{gid}", json={"statement": "Рентгенография при подозрении на перелом"})
        check("PATCH group", r.status_code == 200 and r.json()["edited"] and r.json()["statement"].startswith("Рентгеногр"))
        r = c.patch(f"/api/groups/{gid}", json={"statement": ""})
        check("PATCH group: вернуть исходную", r.status_code == 200 and not r.json()["edited"])
        check("404 для несуществующей группы", c.patch("/api/groups/gr_nope", json={"excluded": True}).status_code == 404)

        r = c.get(f"/api/projects/{pid}/conflicts")
        cl = r.json()
        check("GET conflicts", r.status_code == 200 and len(cl) >= 2 and all(set(x) >= {
            "id", "section", "kind", "description", "decision", "decided_by", "reason", "side_a", "side_b"} for x in cl)
            and all(set(s) >= {"id", "statement", "udd", "source"} for x in cl for s in x["side_a"] + x["side_b"]),
            cl[:1])
        auto_cf = next(x for x in cl if x["decided_by"] == "auto")
        r = c.post(f"/api/conflicts/{auto_cf['id']}/decision", json={"decision": "exclude", "comment": "оба сомнительны"})
        check("POST conflict decision", r.status_code == 200 and r.json()["decision"] == "exclude"
              and r.json()["decided_by"] == "expert")
        check("решение: проверка значения", c.post(f"/api/conflicts/{auto_cf['id']}/decision",
                                                   json={"decision": "x"}).status_code == 400)
        check("404 для несуществующего противоречия",
              c.post("/api/conflicts/cf_nope/decision", json={"decision": "keep_both"}).status_code == 404)

        r = c.get(f"/api/projects/{pid}/kr")
        kr = r.json()
        items = [it for s in kr["sections"] for it in s["items"] if it.get("id")]
        check("GET kr", r.status_code == 200 and set(kr) >= {"title", "meta", "sections", "references", "criteria",
                                                             "stale", "pending_conflicts"}
              and kr["stale"] is True and kr["pending_conflicts"] == 0 and items
              and all(set(s) >= {"key", "title", "level", "items"} for s in kr["sections"]), kr.get("stale"))
        tid = next(it["id"] for it in items if it["type"] == "thesis")
        r = c.patch(f"/api/theses/{tid}", json={"body": "выполнение рентгенографии пациентам", "udd": 3, "uur": "В"})
        th = r.json()
        check("PATCH thesis", r.status_code == 200 and th["udd"] == 3 and th["uur"] == "B" and th["edited"], th)
        check("PATCH thesis: проверка УДД", c.patch(f"/api/theses/{tid}", json={"udd": 9}).status_code == 400)
        check("PATCH thesis: неверный тип → 400", c.patch(f"/api/theses/{tid}", json={"comment": 123}).status_code == 400
              and c.get(f"/api/projects/{pid}/kr").status_code == 200)
        r = c.post(f"/api/theses/{tid}/status", json={"status": "approved"})
        check("POST thesis status", r.status_code == 200 and r.json()["status"] == "approved")
        r = c.post(f"/api/projects/{pid}/theses", json={"section": "3.3", "phrase": "Рекомендуется",
                                                        "body": "обезболивание пациентам", "comment": "экспертное"})
        check("POST expert thesis", r.status_code == 200 and r.json()["id"].startswith("rec_expert_"), r.text[:200])
        r = c.post(f"/api/projects/{pid}/theses", json={"section": "1.1", "phrase": "", "body": "Абзац эксперта"})
        check("POST expert paragraph", r.status_code == 200 and r.json()["type"] == "text", r.text[:200])
        kr = c.get(f"/api/projects/{pid}/kr").json()
        items = [it for s in kr["sections"] for it in s["items"] if it.get("id")]
        check("правки тезиса и экспертные тезисы в КР", any(it["id"] == tid and it["udd"] == 3 for it in items)
              and sum(it.get("provenance") == "manual" for it in items) == 2)

        for fmt, kind in (("docx", "wordprocessingml"), ("md", "markdown"), ("json", "json")):
            r = c.get(f"/api/projects/{pid}/export/{fmt}")
            check(f"GET export/{fmt}", r.status_code == 200 and kind in r.headers.get("content-type", "")
                  and len(r.content) > 100, r.headers.get("content-type"))
        check("export: неизвестный формат → 404", c.get(f"/api/projects/{pid}/export/pdf").status_code == 404)

        # прогон через API: запуск, повторный запуск → 409, опрос до конца
        STATE["delay"] = 0.05
        r = c.post(f"/api/projects/{pid2}/run", json={"mode": "all"})
        run_id = r.json().get("run_id")
        check("POST run", r.status_code == 200 and run_id and run_id.startswith("run_"), r.text[:200])
        check("POST run во время прогона → 409", c.post(f"/api/projects/{pid2}/run", json={"mode": "kr"}).status_code == 409)
        check("неверный режим → 400", c.post(f"/api/projects/{pid}/run", json={"mode": "x"}).status_code == 400)
        t0 = time.time()
        while time.time() - t0 < 120:
            d = c.get(f"/api/projects/{pid2}").json()
            if not d["running"]:
                break
            time.sleep(0.1)
        STATE["delay"] = 0.0
        check("прогон через API завершён", not d["running"] and d["run"]["id"] == run_id
              and d["run"]["status"] == "completed" and d["counts"]["facts"] == 6, (d["run"], d["counts"]))
        r = c.post(f"/api/projects/{pid2}/upload",
                   files=[("files", ("download", PDFS[1].read_bytes(), "application/octet-stream"))])
        check("upload: PDF без расширения", r.status_code == 200 and r.json()[0]["status"] == "queued"
              and r.json()[0]["filename"] == "download.pdf", r.text[:200])

        r = c.post(f"/api/projects/{pid}/run", json={"mode": "kr"})
        t0 = time.time()
        while time.time() - t0 < 60 and c.get(f"/api/projects/{pid}").json()["running"]:
            time.sleep(0.05)
        kr = c.get(f"/api/projects/{pid}/kr").json()
        check("сборка КР через API снимает «устарела»", r.status_code == 200 and kr["stale"] is False)
        check("утверждённый тезис сохранён после пересборки",
              any(it.get("id") == tid and it["status"] == "approved" for s in kr["sections"] for it in s["items"]))

        r = c.get(f"/api/projects/{pid}/runs")
        runs = r.json()
        check("GET runs", r.status_code == 200 and len(runs) >= 4 and all(
            set(x) >= {"id", "status", "started_at", "finished_at", "summary"} for x in runs)
            and runs[0]["summary"] and runs[0]["summary"]["n_theses"] >= 4, len(runs))
        r = c.get(f"/api/runs/{runs[0]['id']}")
        rd = r.json()
        check("GET run", r.status_code == 200 and set(rd) >= {"run", "summary", "log"} and rd["log"]
              and set(rd.get("files") or []) == {"draft.docx", "draft.md", "export.json"})
        for name in ("draft.docx", "draft.md", "export.json"):
            r = c.get(f"/api/runs/{runs[0]['id']}/file/{name}")
            check(f"GET run file {name}", r.status_code == 200 and len(r.content) > 100)
        check("файл снимка: чужое имя → 404", c.get(f"/api/runs/{runs[0]['id']}/file/summary.json").status_code == 404)
        check("404 для несуществующего прогона", c.get("/api/runs/run_nope").status_code == 404)
    check("КР свежая после API-сборки", not projects.kr_is_stale(pid))


def part_regressions(pid: str) -> None:
    from fastapi.testclient import TestClient
    from krgen import export, pipeline, projects, server, synth
    from krgen.groups import live_facts

    def kr_facts() -> set[str]:
        return {f["_id"] for fs in synth.kr_evidence(pid).values() for f in fs}

    # подтверждённый после группировки факт попадает в КР по кнопке «Собрать КР»
    nr = next(r["id"] for r in db.q("SELECT * FROM cards WHERE project_id=?", [pid])
              if db.effective(r)["statement_ru"] == CLAIMS["A"][5][4])  # рецензент: «частично»
    projects.set_card_status(nr, "confirmed")
    check("подтверждённый факт вне групп → КР устарела", projects.kr_is_stale(pid))
    asyncio.run(pipeline.run_project(pid, stages=server.RUN_STAGES["kr"]))
    check("«Собрать КР» включает подтверждённый факт", nr in kr_facts() and not projects.kr_is_stale(pid))

    # у утверждённого тезиса обновляются доказательства после смены решения по противоречию
    stmt = {f["statement_ru"]: i for i, f in live_facts(pid).items()}
    abx = {stmt[x[4]] for x in CLAIMS["A"][:2]}
    b_neg = stmt[CLAIMS["B"][0][4]]
    g = next(g for g in db.q("SELECT * FROM fact_groups WHERE project_id=?", [pid]) if set(g["card_ids"]) == abx)
    for cf in db.q("SELECT id, side_a, side_b FROM conflicts WHERE project_id=?", [pid]):
        if set(cf["side_a"] + cf["side_b"]) & (abx | {b_neg}):
            projects.decide_conflict(cf["id"], "keep_both")
    a1 = sorted(abx)[0]
    db.upsert("conflicts", dict(id="cf_test", project_id=pid, section="3.2", side_a=[a1], side_b=[b_neg],
                                kind="direction", description="", created_at=time.time()))
    projects.decide_conflict("cf_test", "prefer_b")
    asyncio.run(pipeline.run_project(pid, stages=["resolve", "kr"]))
    tid = synth.thesis_id(g["id"])
    projects.set_thesis_status(tid, "approved")
    projects.decide_conflict("cf_test", "keep_both")
    asyncio.run(pipeline.run_project(pid, stages=["resolve", "kr"]))
    item = next((it for it in kr_items(export.kr_model(pid)) if it["id"] == tid), {})
    check("утверждённый тезис получает факт, возвращённый решением", a1 in item.get("fact_ids", []), item)

    with TestClient(server.app) as c:
        para = next(it for it in kr_items(export.kr_model(pid)) if it["type"] == "text" and it["provenance"] != "manual")
        r = c.patch(f"/api/theses/{para['id']}", json={"body": "Первое предложение [1]. Второе предложение [2]."})
        text = next(it["text"] for it in kr_items(export.kr_model(pid)) if it["id"] == para["id"])
        check("правка абзаца сохраняет ссылки по предложениям",
              r.status_code == 200 and text == "Первое предложение [1]. Второе предложение [2].", text)

        # отклонённый тезис без правок остаётся отклонённым, когда состав группы меняется
        t2 = next(it["id"] for it in kr_items(export.kr_model(pid)) if str(it["section"]).startswith("2"))
        db.update("theses", t2, override=None, pending_auto=None)
        projects.set_thesis_status(t2, "rejected")
        xray = sorted(i for i, f in live_facts(pid).items() if f.get("kr_section") == "2.4")
        projects.set_card_status(xray[0], "rejected")
        asyncio.run(pipeline.run_project(pid, stages=["group", "resolve", "kr"]))
        row = db.q1("SELECT status, orphan FROM theses WHERE id=?", [t2])
        check("отклонённый тезис остаётся отклонённым при смене состава группы", row == dict(status="rejected", orphan=0)
              and not any(str(it["section"]).startswith("2") for it in kr_items(export.kr_model(pid))), row)
        kr = c.get(f"/api/projects/{pid}/kr").json()
        shown = [it for s in kr["sections"] for it in s["items"] if it.get("id") == t2]
        check("отклонённый тезис виден в окне 4", shown and shown[0]["status"] == "rejected"
              and shown[0]["refs"] == [] and not kr["criteria"], shown)
        r = c.post(f"/api/theses/{t2}/status", json={"status": "draft"})
        check("отклонённый тезис можно вернуть", r.status_code == 200
              and any(it["id"] == t2 for it in kr_items(export.kr_model(pid))))


def part_tables() -> None:
    """Таблица уходит модели картинкой, факт из таблицы проверяется по странице и рецензентом по изображению."""
    from krgen import pipeline, projects
    from krgen.pdf_ingest import add_document, split_document
    pid = projects.create_project("Переломы дистального отдела костей предплечья", "adults", ["S52.5"], "")["id"]
    doc = add_document(pid, PDFS[0])
    FIRST[db.q1("SELECT text FROM pages WHERE doc_id=? AND page_no=1", [doc["id"]])["text"][:150]] = "A"
    sections, tables = split_document(db.q1("SELECT * FROM documents WHERE id=?", [doc["id"]]))
    check("документ делится на главы с нумерованными абзацами, таблицы отдельно", sections and tables
          and all(s["kind"] == "text" and s["text"].count("[¶") == len(s["paragraphs"]) >= 1
                  and len(s["text"]) <= SETTINGS.section_max_chars + 400 for s in sections),
          [(s["heading"], len(s["paragraphs"]), len(s["text"])) for s in sections])
    STATE["table_claim"], STATE["images"] = True, 0
    try:
        asyncio.run(pipeline.run_project(pid, stages=["extract", "verify"]))
    finally:
        STATE["table_claim"] = False
    rows = [r for r in db.q("SELECT * FROM cards WHERE project_id=?", [pid]) if db.effective(r).get("table")]
    c = db.effective(rows[0]) if rows else {}
    check("факт из таблицы извлечён по изображению страницы", rows and c["quote"].startswith("Table 1;")
          and STATE["images"] >= 2, (len(rows), STATE["images"]))
    check("факт из таблицы проверен: значение на странице, рецензент согласен",
          rows and rows[0]["status"] == "verified", rows and rows[0]["verification"]["issues"])
    doc2 = add_document(pid, PDFS[1])
    sections = split_document(db.q1("SELECT * FROM documents WHERE id=?", [doc2["id"]]))[0]
    heads = " · ".join(s["heading"] for s in sections)
    check("главы по заголовкам статьи, небольшие соседние — в одном запросе",
          -1 < heads.find("PATIENTS") < heads.find("RESULTS") < heads.find("DISCUSSION")
          and all(len(s["text"]) <= SETTINGS.section_max_chars + 400 for s in sections), heads)
    last = sections[-1]
    check("название главы — в промпте извлечения", f"ГЛАВА: {last['heading']}\n" in P.extract_prompt("тема", {}, last)
          and "[¶1]" in P.extract_prompt("тема", {}, last), last["heading"])
    old = SETTINGS.section_max_chars
    SETTINGS.section_max_chars = 1500
    try:
        small = split_document(db.q1("SELECT * FROM documents WHERE id=?", [doc2["id"]]))[0]
    finally:
        SETTINGS.section_max_chars = old
    names = " · ".join(s["heading"] for s in small)
    check("большая глава режется на части по абзацам, с названием главы",
          names.count("DISCUSSION (часть ") >= 2 and len(small) > len(sections)
          and sum(len(s["paragraphs"]) for s in small) == sum(len(s["paragraphs"]) for s in sections), names)


def no_disclaimers() -> None:
    files = list((ROOT / "krgen").rglob("*.py")) + list((ROOT / "krgen" / "static").glob("*.*"))
    files += [f for d in ("gold", "experiments") for f in (ROOT / d).glob("*.json")]
    files.append(ROOT / "config.example.json")
    bad = []
    for f in files:
        t = f.read_text(encoding="utf-8").lower()
        bad += [f"{f.relative_to(ROOT)}: {d}" for d in DISCLAIMERS if d in t]
    check("нет дисклеймеров", not bad, bad)


def part_sections(pid: str) -> None:
    from fastapi.testclient import TestClient
    from krgen import groups, pipeline, server
    with TestClient(server.app) as c:
        kr = c.get(f"/api/projects/{pid}/kr").json()
        items = [it for s in kr["sections"] for it in s["items"] if it.get("id") and it.get("provenance") != "manual"]
        check("пункты КР ссылаются на группы", items and all(it.get("group_ids") for it in items),
              [it["id"] for it in items if not it.get("group_ids")])
        known = {g["id"] for s in c.get(f"/api/projects/{pid}/groups").json()["sections"] for g in s["groups"]}
        check("ссылки КР ведут на существующие группы", all(g in known for it in items for g in it["group_ids"]))
        live = groups.live_facts(pid)
        fid = sorted(live)[0]
        db.update("cards", fid, auto={**db.q1("SELECT auto FROM cards WHERE id=?", [fid])["auto"],
                                      "kr_section": P.UNASSIGNED})
        check("факт без раздела не идёт в группы", fid not in groups.live_facts(pid))
        asyncio.run(pipeline.run_project(pid, stages=server.RUN_STAGES["kr"]))
        g = c.get(f"/api/projects/{pid}/groups").json()
        check("факт без раздела показан отдельно", fid in {f["id"] for f in g["unassigned"]}, g.get("unassigned"))
        in_groups = {f["id"] for s in g["sections"] for gr in s["groups"] for f in gr["facts"]}
        check("факт без раздела убран из групп", fid not in in_groups)
        f = c.get(f"/api/facts/{fid}").json()
        check("раздел факта — none", f["section"] == P.UNASSIGNED, f["section"])


def main() -> int:
    if not all(f.exists() for f in PDFS):
        print("Нет тестовых PDF:", [str(f) for f in PDFS if not f.exists()])
        return 2
    patch_model()
    try:
        part_ontology()
        part_rules()
        pid = part_pipeline()
        part_repeats(pid)
        part_api(pid)
        part_regressions(pid)
        part_sections(pid)
        part_tables()
        no_disclaimers()
    except Exception:  # noqa: BLE001 — падение теста тоже результат
        import traceback
        traceback.print_exc()
        check("тест выполнен без исключений", False)
    finally:
        if db._CONN is not None:
            db._CONN.close()
        shutil.rmtree(TMP, ignore_errors=True)
    failed = [r for r in RESULTS if not r[0]]
    print(f"\nИтого: {len(RESULTS) - len(failed)} из {len(RESULTS)} проверок прошли")
    return 1 if failed else 0


def test_pipeline_stub():
    assert main() == 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
