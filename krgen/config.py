"""Настройки. Копия настроек пишется в журнал каждого прогона."""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("KRGEN_DATA", ROOT / "data"))
UPLOADS_DIR = DATA_DIR / "uploads"
CACHE_DIR = DATA_DIR / "llm_cache"
DB_PATH = DATA_DIR / "krgen.sqlite"


def _default_cli() -> str | None:
    p = os.environ.get("KRGEN_CLAUDE_CLI") or shutil.which("claude")
    if p:
        return p
    home = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    return str(home) if home.exists() else None


@dataclass
class Settings:
    # модель через Claude Agent SDK, вход по подписке
    model: str = os.environ.get("KRGEN_MODEL", "claude-haiku-5-5")
    effort: str = os.environ.get("KRGEN_EFFORT", "low")  # low | medium | high
    cli_path: str | None = field(default_factory=_default_cli)
    concurrency: int = int(os.environ.get("KRGEN_CONCURRENCY", "6"))
    max_retries: int = 2
    call_timeout_s: int = 600  # ответ по большой главе модель пишет несколько минут
    use_cache: bool = True

    # разбиение документов: один запрос — одна глава (большая — по частям); страница с таблицей — картинкой
    min_page_chars: int = 80        # меньше — страница без текстового слоя
    min_paragraph_chars: int = 100  # короче — заголовок или подпись, не абзац
    section_max_chars: int = 20000  # больше — глава режется на части по подразделам и абзацам
    repeat_threshold: float = 85.0  # сходство формулировок (%), выше — повтор одного утверждения в статье

    # проверка цитат: сходство в процентах
    quote_fuzzy_threshold: float = 90.0
    quote_partial_threshold: float = 75.0
    judge_batch: int = 15

    # группировка по теме: эмбеддинги (fastembed, ONNX); пара фактов — одна тема, если косинусная близость
    # не ниже group_threshold и у субъектов общая доля основ слов не ниже group_subject_overlap
    # (подобрано по разметке 222 пар: на отложенной трети точность 83%, полнота 40%)
    embed_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    group_threshold: float = 0.66
    group_subject_overlap: float = 0.67

    def to_json(self) -> dict:
        return asdict(self)


SETTINGS = Settings()

# config.json в корне проекта переопределяет настройки
_local = ROOT / "config.json"
if _local.exists():
    for k, v in json.loads(_local.read_text(encoding="utf-8")).items():
        if hasattr(SETTINGS, k):
            setattr(SETTINGS, k, v)

for d in (DATA_DIR, UPLOADS_DIR, CACHE_DIR):
    d.mkdir(parents=True, exist_ok=True)
