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


def split_document(doc: dict) -> tuple[list[dict], list[dict]]:
    """Документ → абзацы текста и страницы с таблицами (их модель смотрит картинкой).
    Абзац — текстовый блок PDF; блок без точки в конце продолжается в следующем (колонка, страница)."""
    kinds = {p["page_no"]: p["kind"] for p in db.q("SELECT page_no, kind FROM pages WHERE doc_id=?", [doc["id"]])}
    pdf = pymupdf.open(pdf_path(doc))
    pages = []
    for page in pdf:
        if kinds.get(page.number + 1) != "body":
            pages.append(None)
            continue
        boxes = [pymupdf.Rect(t.bbox) for t in page.find_tables().tables]
        blocks = [(pymupdf.Rect(b[:4]), b[4]) for b in page.get_text("blocks") if b[6] == 0 and b[4].strip()]
        pages.append((boxes, blocks))

    # колонтитулы: тот же текст (без цифр) на нескольких страницах
    key = lambda t: re.sub(r"[\d\s]+", "", t.lower())  # noqa: E731
    seen = Counter(key(t) for p in pages if p for _, t in p[1] if len(t) < 200)
    headers = {k for k, n in seen.items() if n >= 2}

    paragraphs, tables, cur = [], [], None
    for no, p in enumerate(pages, start=1):
        if p is None:
            cur = None  # не продолжаем абзац через пропущенную страницу
            continue
        boxes, blocks = p
        has_table = bool(boxes)
        for rect, text in blocks:
            if REF_HEADING.search(text):
                break  # дальше на странице список литературы
            if TABLE_CAPTION.match(text):
                has_table = True
                continue
            if key(text) in headers or any(rect.intersects(b) for b in boxes) or _is_table_cells(text):
                continue
            text = _clean(text)
            if cur and not cur["text"].endswith(SENTENCE_END):
                marker = f"\n[[PAGE {no}]]\n" if no != cur["page_to"] else " "
                cur.update(text=cur["text"] + marker + text, page_to=no)
            else:
                cur = dict(page_from=no, page_to=no, text=text)
                paragraphs.append(cur)
        if has_table:
            tables.append(dict(id=f"{doc['id']}_t{no}", page_from=no, page_to=no, kind="table"))

    out, prev = [], ""
    for p in paragraphs:
        if len(p["text"]) >= SETTINGS.min_paragraph_chars:
            n = sum(1 for o in out if o["page_from"] == p["page_from"]) + 1
            out.append(dict(p, id=f"{doc['id']}_p{p['page_from']}_{n}", kind="text", prev=prev[-500:],
                            text=f"[[PAGE {p['page_from']}]]\n" + p["text"]))
        prev = p["text"]
    return out, tables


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
