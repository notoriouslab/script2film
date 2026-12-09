"""doc_common.qwen_align (qwen-align D1, D2, D6): runs qwen_align.py with the Qwen3-TTS venv's python, JSON in and out,
and stops instead of falling back when that python or the model folder is missing or the run fails. The venv python
is a shell script here: no model runs."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doc_common  # noqa: E402

OUT = {"segments": [{"text": "", "start": 0.5, "end": 0.9, "words": [{"word": "好", "start": 0.5, "end": 0.9}]}],
       "source": "qwen-align"}


def fake_venv(tmp_path, body):
    """tmp_path/tts/.venv/bin/python: a shell script run as `python qwen_align.py in.json out.json`."""
    py = tmp_path / "tts/.venv/bin/python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n" + body)
    py.chmod(0o755)
    return py


@pytest.fixture
def env(monkeypatch, tmp_path):
    (tmp_path / "model").mkdir()
    monkeypatch.setenv("S2F_QWEN_ALIGN_MODEL", str(tmp_path / "model"))
    monkeypatch.setenv("S2F_QWEN_TTS_DIR", str(tmp_path / "tts"))
    return tmp_path


def test_reads_and_writes_json(env):
    log = env / "seen.json"
    fake_venv(env, f'cp "$2" "{log}"\nprintf \'%s\' \'{json.dumps({"/a.wav": OUT})}\' > "$3"\n')
    jobs = [{"audio": Path("/a.wav"), "lines": [{"text": "好", "start": 0.0, "end": 1.0}], "lang": "zh"}]
    got = doc_common.qwen_align(jobs)
    assert got == {Path("/a.wav"): OUT}
    assert json.loads(log.read_text()) == [{**jobs[0], "audio": "/a.wav"}]


def test_failure_stops_with_its_error(env):
    fake_venv(env, 'echo "Traceback: boom" >&2\nexit 3\n')
    with pytest.raises(SystemExit) as e:
        doc_common.qwen_align([{"audio": "/a.wav", "lines": [], "lang": "zh"}])
    assert "boom" in str(e.value) and "not falling back" in str(e.value)


def test_missing_venv_python_stops(env):
    with pytest.raises(SystemExit) as e:
        doc_common.qwen_align([{"audio": "/a.wav", "lines": [], "lang": "zh"}])
    assert ".venv/bin/python" in str(e.value)


def test_missing_model_folder_stops(env, monkeypatch):
    fake_venv(env, "exit 0\n")
    monkeypatch.setenv("S2F_QWEN_ALIGN_MODEL", str(env / "nowhere"))
    with pytest.raises(SystemExit) as e:
        doc_common.qwen_align([{"audio": "/a.wav", "lines": [], "lang": "zh"}])
    assert "nowhere" in str(e.value)


def test_has_qwen_align_only_reads_the_setting(monkeypatch):
    monkeypatch.delenv("S2F_QWEN_ALIGN_MODEL", raising=False)
    assert not doc_common.has_qwen_align()
    monkeypatch.setenv("S2F_QWEN_ALIGN_MODEL", "/does/not/exist")
    assert doc_common.has_qwen_align()
