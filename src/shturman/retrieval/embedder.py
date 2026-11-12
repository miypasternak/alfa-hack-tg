"""Эмбеддинги текста. Модели работают локально: корпус не уходит во внешние сервисы.

Бэкенды:
  • sentence-transformers — боевой (multilingual-e5-*, bge-m3). Модель скачивается с Hugging Face
    при первом запуске и кэшируется в томе /models.
  • hash — детерминированные векторы из хешей слов и символьных триграмм. Ничего не скачивает.
    Нужен для тестов и для запуска без интернета; по качеству заметно слабее нейросетевой модели.
"""
from __future__ import annotations

import logging
import re
import zlib
from typing import Protocol

import numpy as np

log = logging.getLogger(__name__)


class Embedder(Protocol):
    name: str
    dim: int

    def embed_passages(self, texts: list[str]) -> np.ndarray: ...
    def embed_query(self, text: str) -> np.ndarray: ...


_WORD = re.compile(r"[0-9a-zа-яё]+", re.IGNORECASE)


class HashEmbedder:
    name = "hash"

    def __init__(self, dim: int = 384):
        self.dim = dim

    def _one(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float32)
        for word in _WORD.findall(text.lower().replace("ё", "е")):
            stem = word[:6]  # грубое усечение окончаний: «налоги»/«налогов» → общий признак
            feats = [(stem, 2.0)]
            padded = f"#{word}#"
            feats += [(padded[i:i + 3], 1.0) for i in range(len(padded) - 2)]
            for feat, weight in feats:
                h = zlib.crc32(feat.encode("utf-8"))
                vec[h % self.dim] += weight if (h >> 16) & 1 else -weight
        norm = float(np.linalg.norm(vec))
        return vec / norm if norm else vec

    def embed_passages(self, texts: list[str]) -> np.ndarray:
        return np.vstack([self._one(t) for t in texts]) if texts else np.zeros((0, self.dim), np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        return self._one(text)


def use_all_cores() -> None:
    """PyTorch в контейнере не всегда видит все ядра — задаём явно."""
    import os

    import torch

    n = os.cpu_count() or 1
    if torch.get_num_threads() < n:
        torch.set_num_threads(n)


def load_cached(factory, model_name: str, **kwargs):
    """Сначала только из локального кэша: иначе библиотека при каждом запуске проверяет обновления
    на Hugging Face, а при медленной сети это минуты таймаутов. Нет в кэше — скачиваем."""
    try:
        return factory(model_name, local_files_only=True, **kwargs)
    except Exception:  # модели ещё нет в кэше
        log.info("модели %s нет в кэше — скачиваю с Hugging Face", model_name)
        return factory(model_name, **kwargs)


class STEmbedder:
    def __init__(self, model_name: str, batch_size: int = 32, max_seq_length: int = 384):
        from sentence_transformers import SentenceTransformer  # импорт тяжёлый — только при необходимости

        use_all_cores()
        self.name = model_name
        self.model = load_cached(SentenceTransformer, model_name, device="cpu")
        self.model.max_seq_length = min(max_seq_length, self.model.max_seq_length or max_seq_length)
        self.batch_size = batch_size
        self.dim = int(self.model.get_sentence_embedding_dimension())
        # Модели семейства E5 обучены с префиксами «query: » и «passage: ».
        self._e5 = "e5" in model_name.lower()

    def embed_passages(self, texts: list[str]) -> np.ndarray:
        prefix = "passage: " if self._e5 else ""
        return self.model.encode(
            [prefix + t for t in texts], batch_size=self.batch_size, normalize_embeddings=True,
            show_progress_bar=False, convert_to_numpy=True,
        ).astype(np.float32)

    def embed_query(self, text: str) -> np.ndarray:
        prefix = "query: " if self._e5 else ""
        return self.model.encode(
            [prefix + text], normalize_embeddings=True, show_progress_bar=False, convert_to_numpy=True
        )[0].astype(np.float32)


_cache: dict[str, Embedder] = {}


def get_embedder(model_name: str) -> Embedder:
    if model_name not in _cache:
        if model_name.strip().lower() == "hash":
            _cache[model_name] = HashEmbedder()
        else:
            log.info("загружаю модель эмбеддингов %s", model_name)
            _cache[model_name] = STEmbedder(model_name)
    return _cache[model_name]
