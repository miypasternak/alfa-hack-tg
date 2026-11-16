import numpy as np

from shturman.dialog.core import best_excerpt
from shturman.retrieval.embedder import HashEmbedder
from shturman.retrieval.reranker import get_reranker
from shturman.retrieval.search import extract_codes, rrf_merge


def test_extract_codes():
    assert extract_codes("Когда сдавать 6-НДФЛ в 2026 году?") == ["6-ндфл"]
    assert extract_codes("форма Р21001 и КНД 1150063") == ["р21001", "1150063"]
    assert extract_codes("блокировка по 115-ФЗ") == ["115-фз"]
    assert extract_codes("как платить УСН 6 процентов") == []  # аббревиатуры и короткие числа — не коды


def test_rrf_prefers_items_found_by_several_lists():
    scores = rrf_merge([([1, 2, 3], 1.0), ([3, 4], 1.0), ([], 1.0)], k=60)
    assert max(scores, key=scores.get) == 3
    assert scores[1] > scores[2] > scores[4] or scores[1] > scores[4]


def test_rrf_list_weight():
    scores = rrf_merge([([1], 1.0), ([2], 2.0)], k=60)
    assert scores[2] == 2 * scores[1]


def test_hash_embedder_is_deterministic_and_normalized():
    e = HashEmbedder()
    a, b = e.embed_query("авансовый платёж по УСН"), e.embed_query("авансовый платёж по УСН")
    assert np.array_equal(a, b) and abs(float(np.linalg.norm(a)) - 1) < 1e-5
    assert e.embed_passages(["а", "б"]).shape == (2, e.dim)
    assert e.embed_passages([]).shape == (0, e.dim)


def test_hash_embedder_similarity_follows_wording():
    e = HashEmbedder()
    q = e.embed_query("как рассчитать авансовые платежи по налогу")
    close = e.embed_query("расчёт авансового платежа: налог за квартал")
    far = e.embed_query("как выбрать помещение для кофейни")
    assert float(q @ close) > float(q @ far)


def test_reranker_none_and_broken_model_degrade(monkeypatch):
    from shturman.retrieval import reranker

    def broken(*args, **kwargs):
        raise OSError("модель не загрузилась")

    monkeypatch.setattr(reranker, "CrossEncoderReranker", broken)
    assert get_reranker("none").score("вопрос", ["текст"]) is None
    assert get_reranker("broken/model").name == "none"  # нет модели — работаем без реранкера


def test_best_excerpt_picks_relevant_paragraph_and_trims():
    text = "Вступление о погоде и природе.\nАвансовый платёж по УСН нужно внести до 28 апреля. " + "Подробности. " * 60
    out = best_excerpt("срок авансового платежа УСН", text, limit=200)
    assert out.startswith("Авансовый платёж") and len(out) <= 201
