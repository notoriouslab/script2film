"""doc_align with Qwen word timing (qwen-align D4-D7): clamping each line to tts/lines.json, the whisper.cpp shift, Qwen
before whisper.cpp and Scribe, and a cache used whatever engine made it. qwen_align and Scribe are fakes: no model runs
and nothing goes online."""
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doc_align  # noqa: E402

LEAD = doc_align.LEAD
DOC = {"lang": "zh", "lines": [{"text": "第一句"}, {"text": "第二句", "tts": "第二具"}], "asr": "cloud"}
QWEN = {"segments": [{"words": [{"word": "第", "start": 0.5, "end": 0.6}]}], "source": "qwen-align"}


def test_clamp_pulls_in_only_what_is_outside():
    t = [("a", 0.80, 1.0), ("b", 1.0, 1.2), ("c", 1.2, 2.9), ("d", 3.2, 3.4), None, ("e", 3.5, 4.0)]
    line = [1, 1, 1, 2, 2, 2]
    got = doc_align.clamp_lines(t, line, {1: (0.95, 2.5), 2: (3.1, 4.5)})
    assert got[0] == ("a", 0.95, 1.0)     # started before the line: pulled to start + LEAD
    assert got[2] == ("c", 1.2, 2.5)      # ended after the line: pulled back
    assert got[3] == ("d", 3.2, 3.4)      # inside: unchanged
    assert got[5] == ("e", 3.5, 4.0)
    assert got[4] is None and got[1] == t[1]


def test_clamp_keeps_a_token_from_turning_inside_out():
    got = doc_align.clamp_lines([("a", 0.1, 0.3)], [1], {1: (0.5, 2.0)})
    assert got == [("a", 0.5, 0.5)]


def test_shift_stops_at_zero():
    res = {"segments": [{"start": 0.05, "end": 1.0, "words": [{"word": "x", "start": 0.05, "end": 0.1},
                                                               {"word": "y", "start": 0.5, "end": 1.0}]}]}
    got = doc_align.shifted(res)
    assert [(w["start"], w["end"]) for w in got["segments"][0]["words"]] == [(0.0, 0.0), (0.37, 0.87)]
    assert got["segments"][0]["start"] == 0.0


@pytest.fixture
def proj(tmp_path, monkeypatch):
    P = tmp_path / "proj"
    (P / "voice.cleaned/aligned").mkdir(parents=True)
    (P / "voice.cleaned/audio.m4a").write_bytes(b"")
    (P / "tts").mkdir()
    (P / "tts/voice.wav").write_bytes(b"")
    monkeypatch.setenv("S2F_QWEN_ALIGN_MODEL", str(tmp_path / "model"))
    monkeypatch.setenv("ELEVENLABS_API_KEY", "fake-eleven-key-0000")
    monkeypatch.setattr(doc_align, "scribe_words", lambda *a: (_ for _ in ()).throw(AssertionError("Scribe called")))
    monkeypatch.setattr(doc_align, "local_words", lambda *a: (_ for _ in ()).throw(AssertionError("whisper.cpp called")))
    jobs = []
    monkeypatch.setattr(doc_align, "qwen_align", lambda j: jobs.append(j) or {Path(j[0]["audio"]): QWEN})
    return P, jobs


def lines_json(P):
    (P / "tts/lines.json").write_text(json.dumps([{"n": 1, "text": "第一句", "start": 0.0, "end": 1.0},
                                                  {"n": 2, "text": "第二句", "start": 1.3, "end": 2.4}]))


def test_qwen_before_scribe_in_cloud_mode(proj):
    P, jobs = proj
    lines_json(P)
    sj = doc_align.word_times(DOC, P)
    assert json.loads(sj.read_text()) == QWEN
    job = jobs[0][0]
    assert job["lang"] == "zh" and Path(job["audio"]) == P / "voice.cleaned/audio.m4a"
    # each line as it was voiced (its "tts" text), its span moved by the lead silence
    assert job["lines"] == [{"text": "第一句", "start": LEAD, "end": 1.0 + LEAD},
                            {"text": "第二具", "start": 1.3 + LEAD, "end": 2.4 + LEAD}]


def test_qwen_without_lines_json_stops(proj):
    P, jobs = proj
    with pytest.raises(SystemExit) as e:
        doc_align.word_times(DOC, P)
    assert "tts/lines.json" in str(e.value) and jobs == []


def test_cache_from_another_engine_is_kept_until_retime(proj):
    P, jobs = proj
    lines_json(P)
    sj = P / "voice.cleaned/aligned/audio.words.json"
    sj.write_text(json.dumps({"segments": [], "source": "whisper.cpp"}))
    later = time.time() + 5
    os.utime(sj, (later, later))   # newer than tts/voice.wav
    assert doc_align.word_times(DOC, P) == sj and jobs == []
    doc_align.word_times(DOC, P, retime=True)
    assert len(jobs) == 1 and json.loads(sj.read_text())["source"] == "qwen-align"


def test_voice_pauses_use_qwen_without_whisper(tmp_path, monkeypatch):
    """doc_voice.word_timings: with only S2F_QWEN_ALIGN_MODEL set, each new take is timed against its line's spoken text
    (qwen-align T4); a take already in tts/asr_words.json is not timed again."""
    import doc_common
    import doc_voice
    monkeypatch.delenv("S2F_WHISPER_CPP_MODEL", raising=False)
    monkeypatch.setenv("S2F_QWEN_ALIGN_MODEL", str(tmp_path / "model"))
    monkeypatch.setattr(doc_common, "duration", lambda p: 2.5)
    jobs = []

    def fake(j):
        jobs.extend(j)
        return {Path(x["audio"]): {"segments": [{"words": [{"word": "第", "start": 0.1, "end": 0.2}]}]} for x in j}

    monkeypatch.setattr(doc_common, "qwen_align", fake)
    P = tmp_path / "proj"
    (P / "tts").mkdir(parents=True)
    (P / "tts/asr_words.json").write_text(json.dumps({"a_1.wav": [["舊", 0.0, 0.1]]}))
    cands = [[P / "a_1.wav"], [P / "b_1.wav"]]
    got = doc_voice.word_timings(P, DOC, cands, "zh")
    assert [Path(j["audio"]).name for j in jobs] == ["b_1.wav"]
    assert jobs[0]["lines"] == [{"text": "第二具", "start": 0.0, "end": 2.5}]
    assert got == {"a_1.wav": [["舊", 0.0, 0.1]], "b_1.wav": [["第", 0.1, 0.2]]}
