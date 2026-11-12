"""Реранкер: кросс-энкодер точнее упорядочивает кандидатов относительно вопроса.

По умолчанию выключен (RERANKER_MODEL=none): на CPU bge-reranker-v2-m3 добавлял ~16 с
к каждому поиску, а порядок выдачи после гибридного поиска менялся мало.

Работает локально на CPU. Если модель отключена (RERANKER_MODEL=none) или не загрузилась,
поиск продолжает работать на порядке, полученном слиянием RRF, — без падения.
"""
from __future__ import annotations

import logging
from typing import Protocol

log = logging.getLogger(__name__)


class Reranker(Protocol):
    name: str

    def score(self, query: str, passages: list[str]) -> list[float] | None: ...


class NoReranker:
    name = "none"

    def score(self, query: str, passages: list[str]) -> list[float] | None:
        return None


class CrossEncoderReranker:
    def __init__(self, model_name: str, max_length: int = 384):
        from sentence_transformers import CrossEncoder

        from .embedder import load_cached, use_all_cores

        use_all_cores()
        self.name = model_name
        self.model = load_cached(CrossEncoder, model_name, device="cpu", max_length=max_length)

    def score(self, query: str, passages: list[str]) -> list[float] | None:
        if not passages:
            return []
        import numpy as np

        raw = self.model.predict([(query, p) for p in passages], batch_size=16, show_progress_bar=False)
        raw = np.asarray(raw, dtype=np.float64).reshape(-1)
        # Приводим к диапазону 0…1: у разных версий библиотеки на выходе логиты либо вероятности.
        if raw.min() < 0 or raw.max() > 1:
            raw = 1 / (1 + np.exp(-raw))
        return [float(x) for x in raw]


_cache: dict[str, Reranker] = {}


def get_reranker(model_name: str) -> Reranker:
    key = (model_name or "none").strip()
    if key not in _cache:
        if key.lower() in ("none", "", "off"):
            _cache[key] = NoReranker()
        else:
            try:
                log.info("загружаю реранкер %s", key)
                _cache[key] = CrossEncoderReranker(key)
            except Exception as exc:  # нет сети, нет памяти и т. п. — деградируем, а не падаем
                log.warning("реранкер %s недоступен (%s) — работаю без него", key, exc)
                _cache[key] = NoReranker()
    return _cache[key]
