"""Word timing with Qwen3-ForcedAligner-0.6B (qwen-align D2, D3): the script's own words get times on the audio,
nothing is transcribed. Runs inside the Qwen3-TTS venv (it needs torch and qwen-asr); doc_common.qwen_align starts it.

    $S2F_QWEN_TTS_DIR/.venv/bin/python qwen_align.py <in.json> <out.json>

in.json:  [{"audio": path, "lines": [{"text", "start", "end"}], "lang": "zh"|"en"}]   start/end: seconds on that audio
out.json: {path: {"segments": [{"text", "start", "end", "words": [{"word", "start", "end"}]}], "source": "qwen-align"}}
          the shape of doc_common.local_asr(words=True); "word" is a token of the text sent in (doc_common.tokens rules)

What the text goes through:
  lines joined with a space (joined as they are, an English line's last word and the next line's first word become one),
  English numbers spelled out before punctuation goes (a bare "62" got no length and pushed the next word a second late),
  punctuation and English hyphens turned into spaces ("Amazon、Anthropic" became one word),
  audio over 290 s cut in the gap between two lines (the model takes at most 5 minutes at a time).
The model's words are matched back to the tokens character by character, since the two split text differently
("RSA" is one model word and three zh tokens). The pure functions use the standard library only, so the tests run
under any Python; num2words is imported when a number is spelled, torch and qwen-asr only in main."""
import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

PUNCT = re.compile(r"[，、：；。？！,:;?!…—「」『』（）()]")
NUM = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?(?:st|nd|rd|th)?")   # never takes the comma after a number: "In 2024, the"
LANGS = {"zh": "Chinese", "en": "English"}


def plan_chunks(lines, total, limit=290, target=240, min_gap=60):
    """[(a, b)] pieces of the audio, each at most limit seconds. A cut is the middle of the gap between two lines, taken
    from more than min_gap to limit seconds after the last cut, nearest to last cut + target. Stops when no gap is in
    that range (a line would have to run for minutes): the lines are wrong."""
    if total <= limit:
        return [(0.0, total)]
    gaps = sorted((a["end"] + b["start"]) / 2 for a, b in zip(lines, lines[1:]))
    cuts, prev = [], 0.0
    while total - prev > limit:
        ok = [g for g in gaps if prev + min_gap < g <= prev + limit]
        if not ok:
            sys.exit(f"qwen_align: no gap between lines from {prev + min_gap:.1f} to {prev + limit:.1f} s to cut the audio at"
                     " (check the lines' start and end)")
        prev = min(ok, key=lambda g: abs(g - (prev + target)))
        cuts.append(round(prev, 3))
    bounds = [0.0] + cuts + [total]
    return list(zip(bounds, bounds[1:]))


def _lower(s):
    return "".join(c.lower() if len(c.lower()) == 1 else c for c in s)   # same length, so offsets stay put


def script_tokens(text, lang):
    """[(token, start, end)]: the tokens doc_common.tokens gives for text, with their character offsets in it."""
    if lang == "zh":
        return [(c, i, i + 1) for i, c in enumerate(text) if re.match(r"[一-鿿0-9A-Za-z]", c)]
    norm = re.sub(r"[^a-z0-9' ]", " ", _lower(text).replace("’", "'"))
    return [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[a-z0-9']+", norm)]


def spell(t):
    """An English number as words: "26th" → twenty sixth, a 19xx/20xx year as a year, "1,000" → one thousand,
    "3.5" → three point five. Hyphens and commas in the words become spaces."""
    from num2words import num2words
    m = re.fullmatch(r"([\d,]+)(st|nd|rd|th)", t)
    if m:
        s = num2words(int(m.group(1).replace(",", "")), to="ordinal")
    elif re.fullmatch(r"(19|20)\d\d", t):
        s = num2words(int(t), to="year")
    elif "." in t:
        s = num2words(float(t.replace(",", "")))
    else:
        s = num2words(int(t.replace(",", "")))
    return re.sub(r"[-,]", " ", s)


def prep_text(texts, lang):
    """The lines of one piece of audio → (sent, owner, toks, groups).
    sent: the text for the model. owner[i]: for each character of sent, the index of its token in toks, ("n", g) for a
    character of spelled number g, or None. toks: script_tokens of the lines joined with spaces. groups[g]: the token
    indexes the g-th number covers ("1,000" is the two tokens "1" and "000")."""
    joined = " ".join(texts)
    toks = script_tokens(joined, lang)
    tok_at = {i: k for k, (_, a, b) in enumerate(toks) for i in range(a, b)}
    sent, owner, groups, i = [], [], [], 0
    for m in (list(NUM.finditer(joined)) if lang == "en" else []) + [None]:
        stop = m.start() if m else len(joined)
        for j in range(i, stop):
            sent.append(joined[j])
            owner.append(tok_at.get(j))
        if m is None:
            break
        g = len(groups)
        groups.append(sorted({tok_at[j] for j in range(m.start(), m.end()) if j in tok_at}))
        words = f" {spell(m.group(0))} "
        sent.extend(words)
        owner.extend([("n", g)] * len(words))
        i = m.end()
    text = PUNCT.sub(" ", "".join(sent))   # one character for one, so owner still lines up
    if lang == "en":
        text = text.replace("-", " ")
    return text, owner, toks, groups


def _kept(c):
    """The characters the aligner keeps in a word (its clean_token: letters and digits; the apostrophe is left out here)."""
    return unicodedata.category(c)[0] in "LN"


def map_back(words, sent, owner, toks, groups):
    """The model's words [{"text", "start", "end"}] → [{"word", "start", "end"}] for the tokens, in token order.
    The two character runs (letters and digits only, lower case) are normally the same; when they are not, difflib
    matches them and a token none of whose characters matched gets no time. A token starts with the word holding its
    first character and ends with the word holding its last; every token of a spelled number takes the times of the
    whole number."""
    a = [(_lower(c), owner[i]) for i, c in enumerate(sent) if _kept(c)]
    b = [(_lower(c), n) for n, w in enumerate(words) for c in w["text"] if _kept(c)]
    sa, sb = "".join(c for c, _ in a), "".join(c for c, _ in b)
    if sa == sb:
        pairs = [(i, i) for i in range(len(sa))]
    else:
        sm = difflib.SequenceMatcher(None, sa, sb, autojunk=False)
        pairs = [(x.a + k, x.b + k) for x in sm.get_matching_blocks() for k in range(x.size)]
        print(f"qwen_align: the model's words differ from the text ({len(pairs)} of {len(sa)} characters matched)",
              file=sys.stderr)
    span = {}   # owner → [first word, last word]
    for i, j in pairs:
        o, n = a[i][1], b[j][1]
        if o is None:
            continue
        s = span.setdefault(o, [n, n])
        s[1] = n
    times = {}   # a token with letters and a number ("mp3", "1990s") gets both spans: earliest start, latest end
    for o, (f, l) in span.items():
        for k in (groups[o[1]] if isinstance(o, tuple) else [o]):
            a, b = times.get(k, (words[f]["start"], words[l]["end"]))
            times[k] = (min(a, words[f]["start"]), max(b, words[l]["end"]))
    missed = [toks[k][0] for k in range(len(toks)) if k not in times]
    if missed:
        print(f"qwen_align: {len(missed)} tokens got no time: {' '.join(missed[:20])}", file=sys.stderr)
    return [{"word": toks[k][0], "start": round(times[k][0], 3), "end": round(times[k][1], 3)}
            for k in range(len(toks)) if k in times]


def align_job(model, job, tmp):
    """One audio file → its words. The audio goes through ffmpeg to 16 kHz mono wav first (soundfile cannot read m4a)."""
    import soundfile as sf
    wav = Path(tmp) / "audio.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(job["audio"]), "-ac", "1", "-ar", "16000", str(wav)], check=True)
    audio, sr = sf.read(wav, dtype="float32")
    lines, lang, out = job["lines"], job["lang"], []
    for a, b in plan_chunks(lines, len(audio) / sr):
        texts = [L["text"] for L in lines if a <= L["start"] < b]
        if not texts:
            continue
        sent, owner, toks, groups = prep_text(texts, lang)
        if not toks:   # only punctuation: nothing to time
            continue
        r = model.align(audio=(audio[int(a * sr):int(b * sr)], sr), text=sent, language=LANGS[lang])[0]
        got = [{"text": w.text, "start": w.start_time + a, "end": w.end_time + a} for w in r]
        out += map_back(got, sent, owner, toks, groups)
    return out


def main(argv):
    if len(argv) != 3:
        sys.exit(__doc__)
    jobs = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    os.environ.setdefault("HF_HUB_OFFLINE", "1")   # the model is a local folder; nothing to fetch
    import torch
    from qwen_asr import Qwen3ForcedAligner
    dev = "mps" if torch.backends.mps.is_available() else "cuda:0" if torch.cuda.is_available() else "cpu"
    model = Qwen3ForcedAligner.from_pretrained(os.environ["S2F_QWEN_ALIGN_MODEL"], dtype=torch.float32, device_map=dev)
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        for job in jobs:
            words = align_job(model, job, tmp)
            seg = {"text": "", "start": words[0]["start"] if words else 0.0, "end": words[-1]["end"] if words else 0.0,
                   "words": words}
            out[str(job["audio"])] = {"segments": [seg], "source": "qwen-align"}
    Path(argv[2]).write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv)
