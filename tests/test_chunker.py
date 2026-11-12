from shturman.etl.chunker import chunk_segments
from shturman.etl.textnorm import Segment


def _text(n: int, word: str = "слово") -> str:
    return (" ".join([word] * (n // (len(word) + 1) + 1)))[:n - 1] + "."


def test_short_material_is_single_chunk():
    chunks = chunk_segments([Segment("text", "Короткий абзац."), Segment("text", "Ещё один.")])
    assert len(chunks) == 1 and chunks[0].text == "Короткий абзац.\nЕщё один."


def test_heading_starts_new_chunk_and_sets_section():
    segs = [Segment("heading", "Первый"), Segment("text", _text(400)),
            Segment("heading", "Второй"), Segment("text", _text(400))]
    chunks = chunk_segments(segs, target_chars=1200, min_chars=200)
    assert [c.section for c in chunks] == ["Первый", "Второй"]


def test_tiny_section_is_not_split_off():
    segs = [Segment("text", "Вступление."), Segment("heading", "Раздел"), Segment("text", _text(300))]
    chunks = chunk_segments(segs, min_chars=200)
    assert len(chunks) == 1 and "Раздел" in chunks[0].text


def test_size_limits_and_no_lost_text():
    paragraphs = [_text(500, f"абзац{i}") for i in range(12)]
    chunks = chunk_segments([Segment("text", p) for p in paragraphs], target_chars=1200, max_chars=1700)
    assert len(chunks) > 3
    assert all(len(c.text) <= 1700 for c in chunks)
    joined = "\n".join(c.text for c in chunks)
    assert all(p in joined for p in paragraphs)


def test_overlap_repeats_short_tail_paragraph():
    segs = [Segment("text", _text(600, "а")), Segment("text", _text(450, "б")), Segment("text", "Короткий хвост."),
            Segment("text", _text(700, "в")), Segment("text", _text(600, "г"))]
    chunks = chunk_segments(segs, target_chars=1200, max_chars=1700, overlap_chars=250)
    assert chunks[0].text.endswith("Короткий хвост.")
    assert chunks[1].text.startswith("Короткий хвост.")


def test_very_long_paragraph_is_split_by_sentences():
    long = " ".join(f"Предложение номер {i} про налоги и сроки." for i in range(200))
    chunks = chunk_segments([Segment("text", long)], target_chars=1200, max_chars=1700)
    assert len(chunks) > 3 and all(len(c.text) <= 1700 for c in chunks)
    assert all(c.text.rstrip().endswith(".") for c in chunks)
