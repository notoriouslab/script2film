"""qwen_align's pure parts (qwen-align D3): the text sent to the model, cutting long audio, and matching the model's
words back to doc_common.tokens. No model runs. num2words is needed for the English numbers:
    uvx --with num2words==0.5.14 pytest skills/ve-director/doc/tests/test_qwen_align.py -q"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import qwen_align as qa  # noqa: E402


def words_for(sent, split=None):
    """Fake model output: the kept characters of sent split into words at spaces (or split(word) → parts), 1 s each."""
    out, t = [], 0.0
    for w in sent.split():
        for part in (split(w) if split else [w]):
            out.append({"text": "".join(c for c in part if qa._kept(c) or c == "'"), "start": t, "end": t + 1.0})
            t += 1.0
    return out


def timed(texts, lang, split=None, drop=None):
    sent, owner, toks, groups = qa.prep_text(texts, lang)
    w = words_for(sent, split)
    if drop is not None:
        w = [x for x in w if x["text"] != drop]
    return sent, qa.map_back(w, sent, owner, toks, groups)


def model_words(sent):
    """What the aligner makes of sent: words at spaces, each cut to letters and digits (a "." is left for it to drop)."""
    return [w for w in ("".join(c for c in x if qa._kept(c)) for x in sent.split()) if w]


def test_punctuation_and_line_join():
    sent, *_ = qa.prep_text(["他說：好，", "Amazon、Anthropic。"], "zh")
    assert sent.split() == ["他說", "好", "Amazon", "Anthropic"]
    sent, *_ = qa.prep_text(["on fire.", "We left"], "en")
    assert model_words(sent) == ["on", "fire", "We", "left"]


def test_english_hyphen_becomes_space():
    sent, *_ = qa.prep_text(["Ben-Gvir said so."], "en")
    assert model_words(sent) == ["Ben", "Gvir", "said", "so"]


@pytest.mark.parametrize("text, spoken", [
    ("62 people", "sixty two people"),
    ("the 26th day", "the twenty sixth day"),
    ("in 2024 the", "in twenty twenty four the"),
    ("In 2024, the", "In twenty twenty four the"),
    ("1,000, then", "one thousand then"),
    ("3.5 percent", "three point five percent"),
])
def test_numbers_spelled(text, spoken):
    pytest.importorskip("num2words")
    sent, *_ = qa.prep_text([text], "en")
    assert model_words(sent) == spoken.split()


def test_number_maps_back_to_every_token():
    pytest.importorskip("num2words")
    _, got = timed(["paid 1,000 now"], "en")
    assert [(w["word"], w["start"], w["end"]) for w in got] == [
        ("paid", 0.0, 1.0), ("1", 1.0, 3.0), ("000", 1.0, 3.0), ("now", 3.0, 4.0)]
    _, got = timed(["about 3.5 m"], "en")
    assert [(w["word"], w["start"], w["end"]) for w in got] == [
        ("about", 0.0, 1.0), ("3", 1.0, 4.0), ("5", 1.0, 4.0), ("m", 4.0, 5.0)]


@pytest.mark.parametrize("text, token, start, end", [
    ("mp3 player", "mp3", 0.0, 2.0),          # mp | three
    ("the 1990s era", "1990s", 1.0, 4.0),      # the | nineteen ninety | s
    ("B2B deal", "b2b", 0.0, 3.0),             # B | two | B
])
def test_letters_and_number_in_one_token(text, token, start, end):
    pytest.importorskip("num2words")
    _, got = timed([text], "en")
    w = next(x for x in got if x["word"] == token)
    assert (w["start"], w["end"]) == (start, end)


def test_hyphenated_name_maps_to_both_tokens():
    _, got = timed(["Ben-Gvir said so."], "en")
    assert [w["word"] for w in got] == ["ben", "gvir", "said", "so"]
    assert (got[0]["start"], got[1]["start"]) == (0.0, 1.0)


def test_latin_word_in_chinese_maps_to_letters():
    # the model keeps "RSA" whole and splits the Chinese per character
    split = lambda w: [w] if w.isascii() else list(w)
    _, got = timed(["改用 RSA 或"], "zh", split)
    assert [(w["word"], w["start"]) for w in got] == [("改", 0.0), ("用", 1.0), ("R", 2.0), ("S", 2.0), ("A", 2.0), ("或", 3.0)]
    assert got[2]["end"] == got[4]["end"] == 3.0


def test_chinese_numbers_not_spelled():
    sent, *_ = qa.prep_text(["12 月 3 日"], "zh")
    assert sent.split() == ["12", "月", "3", "日"]


def test_missing_word_leaves_only_that_token_empty():
    _, got = timed(["天氣 很好"], "zh", list, drop="好")
    assert [w["word"] for w in got] == ["天", "氣", "很"]


def lines_every(step, total):
    return [{"text": "x", "start": t + 0.2, "end": t + step - 0.2} for t in range(0, int(total), step)]


def test_short_audio_not_cut():
    assert qa.plan_chunks(lines_every(10, 280), 280) == [(0.0, 280)]


def test_long_audio_cut_in_gaps():
    lines = lines_every(10, 600)
    parts = qa.plan_chunks(lines, 600)
    assert len(parts) == 3 and all(b - a <= 290 for a, b in parts)
    gaps = {(x["end"] + y["start"]) / 2 for x, y in zip(lines, lines[1:])}
    assert all(a in gaps for a, _ in parts[1:])


def test_no_gap_in_range_stops():
    lines = [{"text": "x", "start": 0, "end": 244}, {"text": "x", "start": 246, "end": 539},
             {"text": "x", "start": 541, "end": 600}]   # gaps at 245 and 540: the second piece would be 295 s
    with pytest.raises(SystemExit):
        qa.plan_chunks(lines, 600)
    with pytest.raises(SystemExit):   # 300 s without a gap
        qa.plan_chunks([{"text": "x", "start": 0, "end": 300}, {"text": "x", "start": 301, "end": 310}], 310)


def test_language_names():
    assert qa.LANGS == {"zh": "Chinese", "en": "English"}


def test_tokens_same_as_doc_common():
    import doc_common
    for text, lang in [("Ben-Gvir's 1,000 MS-13 ‘ok’", "en"), ("改用 RSA，或 12 月", "zh")]:
        assert [t for t, *_ in qa.script_tokens(text, lang)] == doc_common.tokens(text, lang)
