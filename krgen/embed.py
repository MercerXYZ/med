"""Эмбеддинги текстов для группировки фактов: многоязычная модель на процессоре (fastembed, ONNX Runtime).
Вектор текста считается один раз и хранится в базе (таблица embeddings). Модель занимает ~0,8 ГБ памяти,
поэтому считает отдельный процесс (python -m krgen.embed): основной сервер её в памяти не держит."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile

import numpy as np

from . import db
from .config import DATA_DIR, SETTINGS

BATCH = 900  # ключей в одном запросе к SQLite


def _key(text: str) -> str:
    return hashlib.sha1(f"{SETTINGS.embed_model}\n{text}".encode()).hexdigest()[:24]


def _stored(keys: list[str]) -> dict[str, bytes]:
    out = {}
    for i in range(0, len(keys), BATCH):
        part = keys[i:i + BATCH]
        out.update((r["key"], r["vector"]) for r in
                   db.q(f"SELECT key, vector FROM embeddings WHERE key IN ({','.join('?' * len(part))})", part))
    return out


def vectors(texts: list[str]) -> np.ndarray:
    """Нормированные векторы текстов в том же порядке; недостающие считает модель."""
    keys = [_key(t) for t in texts]
    have = _stored(sorted(set(keys)))
    missing = sorted({t for t, k in zip(texts, keys) if k not in have})
    if missing:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(missing, f, ensure_ascii=False)
        res = subprocess.run([sys.executable, "-m", "krgen.embed", f.name], capture_output=True, text=True)
        os.unlink(f.name)
        if res.returncode != 0:
            raise RuntimeError("Не удалось посчитать эмбеддинги: " + res.stderr.strip()[-500:])
        have = _stored(sorted(set(keys)))
    return np.array([np.frombuffer(have[k], dtype=np.float32) for k in keys]).reshape(len(texts), -1)


def _compute(path: str) -> None:
    from fastembed import TextEmbedding
    texts = json.load(open(path, encoding="utf-8"))
    model = TextEmbedding(SETTINGS.embed_model, cache_dir=str(DATA_DIR / "models"), threads=1)
    for i in range(0, len(texts), 256):
        part = texts[i:i + 256]
        vecs = np.array(list(model.embed(part, batch_size=64)), dtype=np.float32)
        vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
        with db.tx():
            for t, v in zip(part, vecs):
                db.upsert("embeddings", dict(key=_key(t), vector=v.tobytes()), key=("key",))


if __name__ == "__main__":
    _compute(sys.argv[1])
