"""Загрузка PDF: текст по страницам, дубликаты, разметка страниц, абзацы и таблицы, подсветка цитаты."""
from __future__ import annotations

import hashlib
import re
import shutil
import time
from collections import Counter
from pathlib import Path

import pymupdf

from . import db
from .config import SETTINGS, UPLOADS_DIR
from .textnorm import norm_hard_with_map, norm_soft

REF_HEADING = re.compile(
    r"^\s*(references|reference list|bibliography|literature cited|"
    r"список литературы|литература|список использованной литературы)\s*:?\s*$",
    re.I | re.M)
REF_LINE = re.compile(
    r"(\b(19|20)\d{2}\s*[;,.:]\s*\d+|et al\.|doi:|https?://doi|\b(19|20)\d{2}\)\s*[;,.]?\s*\d+|"
    r"//\s*[А-ЯA-Z]|\bvol\.|\bpp?\.\s*\d+)", re.I)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def text_fingerprint(pages: list[str]) -> str:
    # одна статья из разных источников: байты разные, текст первых страниц тот же
    t = norm_soft(" ".join(pages[:2]))[:4000]
    return hashlib.sha1(re.sub(r"[^a-zа-я0-9]", "", t).encode()).hexdigest()


def ref_density(text: str) -> float:
    lines = [l for l in text.splitlines() if len(l.strip()) > 15]
    if len(lines) < 6:
        return 0.0
    return sum(bool(REF_LINE.search(l)) for l in lines) / len(lines)


def add_document(project_id: str, src: Path, original_name: str | None = None) -> dict:
    name = original_name or src.name
    sha = sha256_file(src)
    doc_id = "doc_" + sha[:12]
    owner = db.q1("SELECT project_id FROM documents WHERE id=?", [doc_id])
    if owner and owner["project_id"] != project_id:
        # тот же файл в другом проекте — свой id (от doc_id строятся id фактов)
        doc_id += "_" + hashlib.sha1(project_id.encode()).hexdigest()[:6]
    existing = db.q1("SELECT * FROM documents WHERE id=? AND project_id=?", [doc_id, project_id])
    if existing:
        return existing
    dest_dir = UPLOADS_DIR / project_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{doc_id}.pdf"
    if not dest.exists():
        shutil.copyfile(src, dest)

    now = time.time()
    row = dict(id=doc_id, project_id=project_id, sha256=sha, filename=name, path=str(dest),
               n_pages=0, status="queued", status_detail="", biblio={}, duplicate_of=None,
               created_at=now, updated_at=now)
    try:
        pdf = pymupdf.open(dest)
    except Exception as e:  # noqa: BLE001 — битый файл
        pdf, error = None, f"Не удалось открыть PDF: {e}"
    else:
        error = "PDF защищён паролем" if pdf.needs_pass else None
    if error:
        row.update(status="error", status_detail=error)
        db.upsert("documents", row)
        return row

    # без sort=True: сортировка по координатам перемешивает строки двух колонок
    texts = [p.get_text("text") for p in pdf]
    row["n_pages"] = len(texts)

    fp = text_fingerprint(texts)
    for other in db.q("SELECT id, biblio FROM documents WHERE project_id=? AND duplicate_of IS NULL",
                      [project_id]):
        if (other.get("biblio") or {}).get("_fingerprint") == fp:
            row.update(status="duplicate", duplicate_of=other["id"],
                       status_detail=f"Совпадает по тексту с {other['id']} — не обрабатывается повторно")
    row["biblio"] = {"_fingerprint": fp}
    db.upsert("documents", row)

    in_refs = False
    for i, text in enumerate(texts, start=1):
        chars = len(text.strip())
        kind, reason = "body", ""
        m = REF_HEADING.search(text)
        if chars < SETTINGS.min_page_chars:
            kind, reason = "no_text", "Нет текстового слоя (скан/рисунок) — OCR не выполнялся"
        elif (in_refs and ref_density(text) > 0.15) or ref_density(text) > 0.45:
            kind, reason = "references", "Список литературы — клинические утверждения не извлекаются"
        else:
            in_refs = False
        if m and kind == "body":
            # литература начинается посреди страницы: текст до заголовка — тело
            in_refs = True
            text = text[: m.start()]
        db.upsert("pages", dict(doc_id=doc_id, page_no=i, chars=chars, kind=kind,
                                status="pending", reason=reason, text=text), key=("doc_id", "page_no"))
    if row["status"] != "duplicate":
        body = db.q1("SELECT COUNT(*) n FROM pages WHERE doc_id=? AND kind='body'", [doc_id])["n"]
        if body == 0:
            row.update(status="unsupported",
                       status_detail="Нет страниц с текстовым слоем: документ не обработан (нужен OCR)")
            db.update("documents", doc_id, status=row["status"], status_detail=row["status_detail"])
    return row


TABLE_CAPTION = re.compile(r"^\s*(table|tab\.|таблица)\s*\d+", re.I)
FIGURE_CAPTION = re.compile(r"^\s*(fig\.|figure|рис\.|рисунок)\s*\d+", re.I)
KNOWN_HEADING = re.compile(
    r"(\d+(\.\d+)*\.?\s+)?(abstract|summary|introduction|background|(materials?|patients|subjects) and methods|"
    r"methods( and materials)?|results|discussion|conclusions?|limitations|аннотация|резюме|введение|"
    r"материалы? и методы|методы|результаты|обсуждение|заключение|выводы)\s*:?", re.I)
SENTENCE_END = (".", "!", "?", ":", ";", ")", "»", '"', "”")


def pdf_path(doc: dict) -> Path:
    return UPLOADS_DIR / doc["project_id"] / f"{doc['id']}.pdf"


def _clean(text: str) -> str:
    text = re.sub(r"(\w)-\n(?=[a-zа-яё])", r"\1", text.strip())  # перенос слова
    return re.sub(r"\s*\n\s*", " ", text)


def _is_table_cells(text: str) -> bool:
    # ячейки таблицы: несколько коротких строк («70.9 ± 14.8», «Mean ± sd») или почти одни цифры;
    # в некоторых PDF каждое слово — отдельная строка, там короткие строки ничего не значат
    lines = [l for l in text.split("\n") if l.strip()]
    digits = sum(c.isdigit() for c in text) / max(1, len(text.strip()))
    one_word_lines = len(text.split()) < 1.5 * len(lines)
    short = len(lines) >= 2 and sum(map(len, lines)) / len(lines) < 25
    return digits > 0.3 or (short and not one_word_lines)


WEIGHTS = ("bold", "semibold", "medium", "heavy", "black")


def _read_page(page: pymupdf.Page, fonts: Counter) -> list[tuple]:
    """Текстовые блоки страницы: строки со шрифтом, размером и жирностью."""
    blocks = []
    for b in page.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
        lines = []
        for line in b["lines"]:
            spans = [sp for sp in line["spans"] if sp["text"].strip()]
            if spans:
                lines.append(dict(text="".join(sp["text"] for sp in line["spans"]), font=spans[0]["font"],
                                  size=min(sp["size"] for sp in spans),
                                  bold=all(sp["flags"] & 16 or any(w in sp["font"].lower() for w in WEIGHTS)
                                           for sp in spans)))
            for sp in spans:
                fonts[sp["font"], round(sp["size"], 1)] += len(sp["text"])
        if lines:
            rect = pymupdf.Rect(b["bbox"])
            # у верхнего и нижнего края страницы — колонтитулы, там заголовков нет
            edge = rect.y1 < 0.08 * page.rect.height or rect.y0 > 0.92 * page.rect.height
            blocks.append((rect, lines, edge))
    return blocks


def _heading_level(text: str, line: dict, body: tuple, first_page: bool) -> int:
    """1 — заголовок главы (намного крупнее текста), 2 — заголовок раздела, 0 — не заголовок.
    Заголовок — известное название (Results, Введение…) или короткая строка крупнее основного текста либо жирная.
    На первой странице шрифтом выделены название статьи, авторы, журнал — там только известные названия."""
    text = text.strip()
    if len(text) > 80 or len(text.split()) > 10 or text.endswith((".", ",", ";")) \
            or not re.search(r"[^\W\d_]{3}", text) or TABLE_CAPTION.match(text) or FIGURE_CAPTION.match(text):
        return 0
    body_font, body_size = body
    if not first_page and line["size"] >= body_size + 3:
        return 1
    if KNOWN_HEADING.fullmatch(text):
        return 2
    # жирный другим шрифтом и не мельче текста (мелкие жирные строки — подписи на рисунках)
    bold = line["bold"] and line["font"] != body_font and line["size"] >= body_size - 0.6
    return 2 if not first_page and (line["size"] >= body_size + 0.4 or bold) else 0


def split_document(doc: dict) -> tuple[list[dict], list[dict]]:
    """Документ → главы текста и страницы с таблицами (их модель смотрит картинкой).
    Абзац — текстовый блок PDF; блок без точки в конце продолжается в следующем (колонка, страница).
    Глава — абзацы под одним заголовком (Introduction, Results…; в книге — глава); см. _sections."""
    kinds = {p["page_no"]: p["kind"] for p in db.q("SELECT page_no, kind FROM pages WHERE doc_id=?", [doc["id"]])}
    pdf = pymupdf.open(pdf_path(doc))
    fonts = Counter()
    pages = [None if kinds.get(page.number + 1) != "body"
             else ([pymupdf.Rect(t.bbox) for t in page.find_tables().tables], _read_page(page, fonts))
             for page in pdf]
    body = fonts.most_common(1)[0][0] if fonts else ("", 0)  # шрифт и размер основного текста

    # колонтитулы: тот же текст (без цифр) на нескольких страницах
    key = lambda t: re.sub(r"[\d\s]+", "", t.lower())  # noqa: E731
    text_of = lambda lines: "\n".join(line["text"] for line in lines)  # noqa: E731
    seen = Counter(key(text_of(ls)) for p in pages if p for _, ls, _ in p[1] if len(text_of(ls)) < 200)
    headers = {k for k, n in seen.items() if n >= 2}

    paragraphs, tables, cur, chapter, heading = [], [], None, "", ""
    for no, p in enumerate(pages, start=1):
        if p is None:
            cur = None  # не продолжаем абзац через пропущенную страницу
            continue
        boxes, blocks = p
        has_table = bool(boxes)
        for rect, lines, edge in blocks:
            text = text_of(lines)
            if REF_HEADING.search(text):
                break  # дальше на странице список литературы
            if TABLE_CAPTION.match(text):
                has_table = True
                continue
            if any(rect.intersects(b) for b in boxes):
                continue
            # заголовок — первая строка блока (номер раздела бывает отдельной строкой); дальше может идти текст
            n = 2 if len(lines) > 1 and re.fullmatch(r"\s*\d+(\.\d+)*\.?\s*", lines[0]["text"]) else 1
            title = " ".join(line["text"].strip() for line in lines[:n]).rstrip(":")
            level = 0 if edge else _heading_level(title, lines[n - 1], body, no == 1)
            if not level and not edge and len(lines) <= n + 2 and len(text) <= 80:
                # короткий блок в 2–3 строки целиком — заголовок в несколько строк («Materials and / Methods»)
                n, title = len(lines), " ".join(line["text"].strip() for line in lines).rstrip(":")
                level = _heading_level(title, lines[-1], body, no == 1)
            if not level and _is_table_cells(text):
                continue
            if key(text) in headers and level != 1:
                continue  # колонтитул; название главы в колонтитуле повторяется, но крупно оно только в начале главы
            if level == 1:  # название главы бывает в две-три строки того же шрифта
                while n < len(lines) and lines[n]["size"] == lines[n - 1]["size"]:
                    title, n = f"{title} {lines[n]['text'].strip()}", n + 1
            if level:
                chapter, heading = (title, "") if level == 1 else (chapter, title)
                cur, text = None, text_of(lines[n:])
                if not text.strip():
                    continue
            text = _clean(text)
            if cur and not cur["text"].endswith(SENTENCE_END):
                marker = f"\n[[PAGE {no}]]\n" if no != cur["page_to"] else " "
                cur.update(text=cur["text"] + marker + text, page_to=no)
            else:
                cur = dict(page_from=no, page_to=no, text=text, chapter=chapter, heading=heading)
                paragraphs.append(cur)
        if has_table:
            tables.append(dict(id=f"{doc['id']}_t{no}", page_from=no, page_to=no, kind="table"))

    paragraphs = [p for p in paragraphs if len(p["text"]) >= SETTINGS.min_paragraph_chars]
    return _sections(doc["id"], paragraphs), tables


def _sections(doc_id: str, paragraphs: list[dict]) -> list[dict]:
    """Абзацы → единицы извлечения (один запрос к модели).
    Глава — подряд идущие абзацы под одним заголовком верхнего уровня; у статьи без заголовков — весь текст.
    Глава больше section_max_chars режется на части: сначала по подразделам, а подраздел, который сам
    больше предела, — по абзацам; абзац неделим. Соседние небольшие главы идут в один запрос, пока
    помещаются в предел: так модель видит статью крупными кусками и не повторяет одно утверждение."""
    limit = SETTINGS.section_max_chars
    size = lambda paras: sum(len(p["text"]) for p in paras)  # noqa: E731
    chapters: list[tuple[str, list[dict]]] = []
    for p in paragraphs:
        title = p["chapter"] or p["heading"]
        if not chapters or chapters[-1][0] != title:
            chapters.append((title, []))
        chapters[-1][1].append(p)

    pieces = []  # (название, абзацы): глава или часть главы
    for title, paras in chapters:
        subs: list[list[dict]] = []
        for p in paras:
            if not subs or subs[-1][0]["heading"] != p["heading"]:
                subs.append([])
            subs[-1].append(p)
        parts, cur = [], []
        for sub in subs:
            for piece in ([sub] if size(sub) <= limit else [[p] for p in sub]):
                if cur and size(cur) + size(piece) > limit:
                    parts.append(cur)
                    cur = []
                cur = cur + piece
        parts.append(cur)
        for k, part in enumerate(parts, start=1):
            name = (title or "Текст без заголовка") + (f" (часть {k} из {len(parts)})" if len(parts) > 1 else "")
            pieces.append((name, part))

    units, cur = [], []
    for piece in pieces:
        if cur and sum(size(paras) for _, paras in cur) + size(piece[1]) > limit:
            units.append(cur)
            cur = []
        cur.append(piece)
    if cur:
        units.append(cur)
    return [_section(f"{doc_id}_s{i}", unit) for i, unit in enumerate(units, start=1)]


def _section(sid: str, pieces: list[tuple[str, list[dict]]]) -> dict:
    """Текст для модели: названия глав (если их несколько) и подразделов, абзацы [¶N], маркеры страниц."""
    lines, page, n, meta = [], None, 0, []
    for name, paras in pieces:
        if len(pieces) > 1:
            lines.append(f"## {name}")
        sub = None
        for p in paras:
            if p["chapter"] and p["heading"] and p["heading"] != sub:
                lines.append(f"### {p['heading']}")
            sub = p["heading"]
            if p["page_from"] != page:
                lines.append(f"[[PAGE {p['page_from']}]]")
            n += 1
            lines.append(f"[¶{n}] {p['text']}")
            page = p["page_to"]
            meta.append(dict(page_from=p["page_from"], page_to=p["page_to"]))
    return dict(id=sid, kind="text", heading=" · ".join(name for name, _ in pieces), text="\n".join(lines),
                page_from=meta[0]["page_from"], page_to=max(m["page_to"] for m in meta), paragraphs=meta)


def page_png(path: Path | str, page_no: int, zoom: float = 2.0) -> bytes:
    return pymupdf.open(path)[page_no - 1].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes("png")


def locate_quote_rects(page: pymupdf.Page, quote: str) -> list[pymupdf.Rect]:
    """Прямоугольники слов, покрывающих цитату (нормализация как при проверке)."""
    from rapidfuzz import fuzz

    words = page.get_text("words")
    if not words or not quote:
        return []
    joined, starts = "", []
    for w in words:
        starts.append(len(joined))
        joined += w[4] + " "
    hay, hmap = norm_hard_with_map(joined)
    needle, _ = norm_hard_with_map(quote)
    if not needle or not hay:
        return []
    pos = hay.find(needle)
    if pos >= 0:
        s, e = pos, pos + len(needle)
    else:
        al = fuzz.partial_ratio_alignment(needle, hay)
        if al is None or al.score < SETTINGS.quote_partial_threshold:
            return []
        s, e = al.dest_start, al.dest_end
    a, b = hmap[s], hmap[max(s, e - 1)]
    rects = []
    for i, st in enumerate(starts):
        en = st + len(words[i][4])
        if en > a and st <= b:
            rects.append(pymupdf.Rect(words[i][:4]))
    return rects


def render_page_png(path: Path | str, page_no: int, quote: str | None = None, zoom: float = 1.6) -> bytes:
    pdf = pymupdf.open(path)
    page = pdf[page_no - 1]
    if quote:
        for r in locate_quote_rects(page, quote):
            annot = page.add_highlight_annot(r)
            annot.set_colors(stroke=(1, 0.85, 0.1))
            annot.update()
    return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes("png")
