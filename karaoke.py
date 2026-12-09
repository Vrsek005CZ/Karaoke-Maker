#!/usr/bin/env python3
"""
karaoke.py - udělá z libovolné písničky karaoke video.

  1) Demucs oddělí zpěv od hudby
  2) WhisperX přepíše zpěv a načasuje jednotlivá slova
  3) vygenerují se titulky .ass (slova se postupně podbarvují) + .lrc
  4) ffmpeg spojí instrumentálku a titulky do .mp4

Použití:
  python karaoke.py pisnicka.mp3
  python karaoke.py slozka_s_pisnickami/ -o karaoke/ --lang cs
  python karaoke.py in -o out --lang cs --only "6 Shots"     (jen vybrané)
  python karaoke.py in -o out --rerender     (jen nové titulky + video, bez Demucsu/Whisperu)
  python karaoke_gui.py                      (grafické rozhraní)

Vstup: buď samostatné soubory (<název>.mp3 + volitelně <název>.txt a
<název>.jpg/.png jako obal), nebo podsložka <název>/ s audiem, textem a
obrázkem uvnitř - tam na jménech souborů nezáleží, video se jmenuje podle
podsložky.

Vlastní text: polož vedle písničky <název>.txt (stejné jméno, jeden řádek
textu = jeden řádek karaoke). Pak se nepoužije přepis z Whisperu, ale tvůj
text - WhisperX k němu jen dopočítá časování slov. Cokoliv v [hranatých
závorkách] se ignoruje (i uprostřed řádku), stejně jako prázdné řádky a
řádky typu "Ref:". Refrén, který se zpívá víckrát, musí být v textu
vypsaný tolikrát, kolikrát zazní.

Video: 4 řádky najednou na pevných pozicích; jakmile se začne zpívat
řádek N, řádek N-2 se vymění za řádek N+2. Pozadí je rozmazaný obal alba
(vložený v souboru, nebo <název>.jpg/.png vedle písničky), jinak barevný
přechod; dole spektrum hudby a ukazatel průběhu.

Do výstupní složky (-o) jdou jen hotová videa; vše ostatní do pracovní složky
(-w, výchozí "work" vedle výstupní), pro každou písničku vlastní podsložka:
  work/<název>/vocals.wav, no_vocals.wav (= instrumentálka), lyrics.json,
  karaoke.ass, karaoke.lrc, přepis z Whisperu, obal, pozadí...

Časy řádků: položíš-li vedle písničky i <název>.lrc (synchronizovaný text,
např. z LRCLIB), použijí se jeho časy řádků jako pevné body a WhisperX
dopočítá jen slova uvnitř řádku - pomáhá u rapu a hlasitých mixů. Když
chybí .txt, vezme se text přímo z .lrc. Pokud .lrc nesedí na nahrávku
(jiná verze), automaticky se ignoruje.

Oprava textu: uprav work/<název>/lyrics.json (pole "word")
a spusť skript znovu - separaci i přepis přeskočí a jen přegeneruje video.
(Pokud upravíš .txt, časování se přepočítá automaticky - ledaže má
lyrics.json "manual": true, tj. byl ručně upraven; pak jen --force.)
"""

import argparse
import difflib
import json
import math
import re
import shutil
import statistics
import subprocess
import sys
import unicodedata
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

AUDIO_EXT = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".opus", ".aac", ".wma"}


# ---------------------------------------------------------------- průběh

PROGRESS_JSON = False  # --progress-json: strojově čitelné řádky "@@{...}" pro GUI
_pct_last = [None]


def emit(ev: str, **kw):
    """Událost pro GUI (jen s --progress-json)."""
    if PROGRESS_JSON:
        print("@@" + json.dumps({"ev": ev, **kw}, ensure_ascii=False), flush=True)


def stage(step: int, name: str, msg: str):
    print(f"  [{step}/3] {msg}", flush=True)
    _pct_last[0] = None
    emit("stage", step=step, stage=name)


def progress(pct: float):
    """Průběh aktuálního kroku v %. V terminálu přepisuje jeden řádek."""
    pct = max(0.0, min(100.0, pct))
    if _pct_last[0] is not None and int(pct) == int(_pct_last[0]):
        return
    _pct_last[0] = pct
    if PROGRESS_JSON:
        emit("pct", pct=round(pct, 1))
    else:
        print(f"\r        {pct:3.0f} %", end="", flush=True)


def progress_end():
    if _pct_last[0] is not None and not PROGRESS_JSON:
        print(flush=True)
    _pct_last[0] = None


def run_progress(cmd, on_line, cwd=None):
    """
    Spustí příkaz a každý řádek jeho výstupu (stdout i stderr, oddělené \\r
    i \\n) předá on_line(řádek) -> True, pokud šlo o průběh (nevypisuje se).
    Ostatní řádky vypíše. Při chybě vyhodí výjimku s posledními řádky výstupu.
    """
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL)
    tail, buf = deque(maxlen=15), b""

    def handle(raw: bytes):
        s = raw.decode("utf-8", errors="replace").strip()
        if s and not on_line(s):
            tail.append(s)
            print(f"    {s}", flush=True)

    while True:
        chunk = proc.stdout.read1(4096)
        if not chunk:
            break
        buf += chunk
        parts = re.split(rb"[\r\n]", buf)
        buf = parts.pop()
        for raw in parts:
            handle(raw)
    if buf:
        handle(buf)
    code = proc.wait()
    progress_end()
    if code != 0:
        raise RuntimeError(f"{Path(cmd[0]).name} skončil s chybou {code}: " + " | ".join(tail))


# ---------------------------------------------------------------- utils

def detect_device(choice: str) -> str:
    if choice != "auto":
        return choice
    try:
        import torch
        return "cuda" if torch.cuda.is_available() else "cpu"
    except ImportError:
        return "cpu"


def cs(t: float) -> int:
    """sekundy -> centisekundy (jednotka ASS)"""
    return int(round(max(t, 0.0) * 100))


def ass_time(t: float) -> str:
    c = cs(t)
    return f"{c // 360000}:{c // 6000 % 60:02d}:{c // 100 % 60:02d}.{c % 100:02d}"


def lrc_time(t: float) -> str:
    c = cs(t)
    return f"{c // 6000:02d}:{c // 100 % 60:02d}.{c % 100:02d}"


def ass_escape(s: str) -> str:
    return s.replace("\\", "/").replace("{", "(").replace("}", ")")


# ---------------------------------------------------------------- 1) separace

def separate(song: Path, song_dir: Path, device: str, model: str):
    vocals, inst = song_dir / "vocals.wav", song_dir / "no_vocals.wav"
    if vocals.exists() and inst.exists():
        stage(1, "demucs", "stopy už existují, přeskakuju separaci")
        return vocals, inst
    stage(1, "demucs", "odděluju zpěv od hudby (Demucs)...")
    tmp = song_dir / "_demucs"  # Demucs si vždy přidá podsložky <model>/<písnička>

    # u "bag of models" (htdemucs_ft = 4 modely) běží progress bar víckrát za sebou
    state = {"bars": 4 if model.endswith("_ft") or model.startswith("mdx") else 1,
             "done": 0, "last": 0}

    def on_line(s):
        m = re.match(r"\s*(\d+)%\|", s)
        if not m:
            return False
        pct = int(m.group(1))
        if pct < state["last"]:  # začal další model
            state["done"] += 1
            state["bars"] = max(state["bars"], state["done"] + 1)
        state["last"] = pct
        progress((state["done"] + pct / 100) / state["bars"] * 100)
        return True

    run_progress([sys.executable, "-m", "demucs", "--two-stems=vocals", "-n", model,
                  "-d", device, "-o", str(tmp), str(song)], on_line)
    for f in (vocals, inst):
        found = next(tmp.rglob(f.name), None)
        if found is None:
            raise RuntimeError(f"Demucs nevytvořil {f.name}")
        shutil.move(str(found), str(f))
    shutil.rmtree(tmp, ignore_errors=True)
    return vocals, inst


# ---------------------------------------------------------------- 2) přepis

_whisper_cache = {}


def normalize_segment(seg: dict) -> dict:
    """Sjednotí segment na {start, end, words:[{word,start,end}]} a doplní chybějící časy."""
    s, e = float(seg["start"]), float(seg["end"])
    words = [
        {"word": w.get("word", "").strip(), "start": w.get("start"), "end": w.get("end")}
        for w in (seg.get("words") or [])
        if w.get("word", "").strip()
    ]

    if not words:  # zarovnání selhalo -> rozprostři slova podle délky
        toks = seg.get("text", "").split()
        total = sum(len(t) for t in toks) or 1
        t = s
        for tok in toks:
            d = (e - s) * len(tok) / total
            words.append({"word": tok, "start": round(t, 3), "end": round(t + d, 3)})
            t += d
        return {"start": s, "end": e, "words": words}

    # slova bez časů (čísla, zkratky...) dopočítej mezi sousedy
    n, i = len(words), 0
    while i < n:
        if words[i]["start"] is not None:
            if words[i]["end"] is None:
                words[i]["end"] = words[i]["start"] + 0.3
            i += 1
            continue
        j = i
        while j < n and words[j]["start"] is None:
            j += 1
        a = words[i - 1]["end"] if i > 0 else s
        b = words[j]["start"] if j < n else e
        b = max(a, b)
        step = (b - a) / (j - i)
        for k in range(i, j):
            words[k]["start"] = round(a + step * (k - i), 3)
            words[k]["end"] = round(a + step * (k - i + 1), 3)
        i = j

    return {"start": s, "end": e, "words": words}


_align_cache = {}


def get_align_model(language: str, device: str):
    import whisperx
    key = (language, device)
    if key not in _align_cache:
        _align_cache[key] = whisperx.load_align_model(language_code=language, device=device)
    return _align_cache[key]


def whisper_transcribe(vocals: Path, device: str, model_name: str, lang, force=False):
    """Přepis Whisperem s časy slov. Výsledek se cachuje vedle stop z Demucsu."""
    cache = vocals.parent / f"whisper_{model_name}_{lang or 'auto'}.json"
    if cache.exists() and not force:
        return json.loads(cache.read_text(encoding="utf-8"))

    import whisperx

    key = (model_name, lang)
    if key not in _whisper_cache:
        compute = "float16" if device == "cuda" else "int8"
        _whisper_cache[key] = whisperx.load_model(
            model_name, device, compute_type=compute, language=lang
        )
    model = _whisper_cache[key]

    audio = whisperx.load_audio(str(vocals))
    res = model.transcribe(audio, batch_size=16 if device == "cuda" else 4, language=lang)
    language = res.get("language") or lang
    segments = res["segments"]

    try:
        align_model, meta = get_align_model(language, device)
        segments = whisperx.align(
            segments, align_model, meta, audio, device, return_char_alignments=False
        )["segments"]
    except Exception as ex:  # jazyk bez zarovnávacího modelu apod.
        print(f"  ! zarovnání po slovech selhalo ({ex}), časuju jen přibližně")

    data = {
        "language": language,
        "segments": [normalize_segment(s) for s in segments if s.get("text", "").strip()],
    }
    cache.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return data


# --- vlastní text z .txt

_SECTION_RE = re.compile(
    r"(?i)(ref(r[eé]n)?|r|sloka|verse|chorus|hook|intro|outro|bridge|pre-?chorus)"
    r"\s*\d*\s*[:.]?"
)


TXT_RULES = 2  # zvýšit při změně pravidel čtení .txt -> přepočítá se časování

# značky z .lrc: časy [01:23.45] a metadata [ar:Interpret] - nejsou to interpreti
_LRC_TIME_RE = re.compile(r"\d+:\d+(?:[.:]\d+)?")
_LRC_META_RE = re.compile(r"(?i)(ar|ti|al|au|by|re|ve|length|offset|lang|#)\s*:.*")


def read_text_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return path.read_text(encoding="cp1250")


def parse_lyrics_txt(path: Path) -> list:
    """
    -> [(řádek, interpret nebo None)]. Text v [hranatých závorkách] se zahodí,
    ale ze značek typu [Verse 1: Řezník] se pozná, kdo rapuje další řádky.
    Funguje i na .lrc (časy a metadata se zahodí).
    """
    raw = read_text_file(path)
    out, singer = [], None
    for s in raw.splitlines():
        for tag in re.findall(r"\[([^\]]*)\]", s):
            tag = tag.strip()
            if _LRC_TIME_RE.fullmatch(tag) or _LRC_META_RE.fullmatch(tag):
                continue
            singer = tag.split(":", 1)[1].strip() or None if ":" in tag else None
        s = re.sub(r"\[[^\]]*\]?", " ", s)  # cokoliv v [hranatých závorkách] pryč
        s = re.sub(r"\s+", " ", s).strip()
        if not s or _SECTION_RE.fullmatch(s):
            continue
        out.append((s, singer))
    return out


def read_lyrics_txt(path: Path) -> list:
    return [s for s, _ in parse_lyrics_txt(path)]


def norm_word(w: str) -> str:
    w = unicodedata.normalize("NFKD", w.lower())
    w = "".join(c for c in w if not unicodedata.combining(c))
    return re.sub(r"[^\w]", "", w)


def map_times(user_words: list, whisper_words: list, t0: float, t1: float, matched=None) -> list:
    """
    Každému slovu z .txt přiřadí přibližný čas podle shodných slov z Whisperu.
    Do seznamu matched (pokud je dán) zapíše, která slova se opravdu spárovala.
    """
    a = [norm_word(w["word"]) or f"\0a{i}" for i, w in enumerate(whisper_words)]
    b = [norm_word(u) or f"\0b{i}" for i, u in enumerate(user_words)]
    times = [None] * len(b)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for blk in sm.get_matching_blocks():
        for k in range(blk.size):
            w = whisper_words[blk.a + k]
            times[blk.b + k] = (w["start"], w["end"])
    if matched is not None:
        matched[:] = [t is not None for t in times]

    # nespárovaná slova rozprostři mezi sousední spárovaná
    n, i = len(b), 0
    while i < n:
        if times[i] is not None:
            i += 1
            continue
        j = i
        while j < n and times[j] is None:
            j += 1
        cnt = j - i
        lo = times[i - 1][1] if i > 0 else None
        hi = times[j][0] if j < n else None
        if lo is None and hi is None:
            lo, hi = t0, t1
        elif lo is None:
            lo = max(t0, hi - 0.4 * cnt)
        elif hi is None:
            hi = min(t1, lo + 0.4 * cnt)
        if hi <= lo:
            hi = lo + 0.3 * cnt
        step = (hi - lo) / cnt
        for k in range(cnt):
            times[i + k] = (lo + step * k, lo + step * (k + 1))
        i = j
    return times


def parse_lrc(path: Path) -> list:
    """Synchronizovaný text .lrc -> [(čas v s, text)] seřazené podle času."""
    out = []
    for s in read_text_file(path).splitlines():
        stamps = re.findall(r"\[(\d+):(\d+(?:[.:]\d+)?)\]", s)
        if not stamps:
            continue
        text = re.sub(r"\s+", " ", re.sub(r"\[[^\]]*\]", " ", s)).strip()
        for m, sec in stamps:
            out.append((int(m) * 60 + float(sec.replace(":", ".")), text))
    out.sort(key=lambda x: x[0])
    return out


def norm_line(s: str) -> str:
    return " ".join(n for n in (norm_word(w) for w in s.split()) if n)


def lrc_anchors(lines: list, lrc: Path) -> list:
    """
    Řádkům textu přiřadí (začátek, konec) podle stejných (nebo hodně podobných)
    řádků v .lrc; konec = začátek dalšího řádku .lrc, nejvýš rozumná délka.
    Nespárované řádky -> None.
    """
    entries = parse_lrc(lrc)
    texts = [(k, norm_line(t)) for k, (_, t) in enumerate(entries) if norm_line(t)]
    a = [n for _, n in texts]
    b = [norm_line(ln) for ln in lines]
    pairs = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            pairs += zip(range(i1, i2), range(j1, j2))
        elif tag == "replace":  # upravené řádky: spáruj po pořadí, jen když jsou hodně podobné
            pairs += [(i, j) for i, j in zip(range(i1, i2), range(j1, j2))
                      if difflib.SequenceMatcher(None, a[i], b[j]).ratio() >= 0.6]

    res = [None] * len(lines)
    for i, j in pairs:
        k = texts[i][0]
        start = entries[k][0]
        nxt = next((t for t, _ in entries[k + 1:] if t > start), None)
        n = len(lines[j].split())
        end = min(nxt, start + 1.0 * n + 1.5) if nxt is not None else start + 0.6 * n + 1.0
        res[j] = (start, max(end, start + 0.25 * n))
    return res


def align_txt(vocals: Path, txt: Path, device: str, model_name: str, lang, force=False,
              lrc: Path = None) -> dict:
    import whisperx

    lines = read_lyrics_txt(txt)
    if not lines:
        raise RuntimeError(f"{txt.name} neobsahuje žádný text")

    ref = whisper_transcribe(vocals, device, model_name, lang, force)
    language = lang or ref["language"]
    whisper_words = [w for s in ref["segments"] for w in s["words"]]

    audio = whisperx.load_audio(str(vocals))
    dur = len(audio) / 16000
    if whisper_words:
        t0, t1 = whisper_words[0]["start"], whisper_words[-1]["end"]
    else:
        t0, t1 = 0.0, dur

    line_words = [ln.split() for ln in lines]
    flat = [w for lw in line_words for w in lw]
    matched = []
    times = map_times(flat, whisper_words, t0, t1, matched)

    anchors = [None] * len(lines)
    if lrc is not None and lrc.exists():
        anchors = lrc_anchors(lines, lrc)
        # .lrc může být k jiné verzi (delší intro...) -> porovnej s Whisperem na
        # řádcích, kde Whisper spolehlivě trefil první slovo, a případně posuň
        diffs, pos = [], 0
        for lw, an in zip(line_words, anchors):
            m, tt = matched[pos:pos + len(lw)], times[pos:pos + len(lw)]
            pos += len(lw)
            if an and m and m[0] and sum(m) >= len(lw) / 2:
                diffs.append(tt[0][0] - an[0])
        off = 0.0
        if len(diffs) >= 3:
            off = statistics.median(diffs)
            spread = statistics.median(abs(d - off) for d in diffs)
            if spread > 1.5:
                print(f"  ! časy z {lrc.name} nesedí na nahrávku (rozptyl {spread:.1f} s), "
                      f"nepoužívám je")
                anchors = [None] * len(lines)
        anchors = [(max(0.0, an[0] + off), min(dur, an[1] + off)) if an else None
                   for an in anchors]
        n_an = sum(an is not None for an in anchors)
        if n_an:
            shift = f", posun {off:+.2f} s" if abs(off) >= 0.05 else ""
            print(f"  časy řádků z {lrc.name}: {n_an}/{len(lines)} řádků{shift}")

    try:
        align_model, meta = get_align_model(language, device)
    except Exception as ex:
        print(f"  ! nemám zarovnávací model ({ex}), časuju jen přibližně")
        align_model = None

    segments, pos, failed = [], 0, 0
    for ln, lw, an in zip(lines, line_words, anchors):
        tt = times[pos:pos + len(lw)]
        pos += len(lw)
        if an:  # pevný čas řádku z .lrc
            s, e = max(0.0, an[0] - 0.25), min(dur, an[1] + 0.25)
        else:
            s = max(0.0, min(t[0] for t in tt) - 0.3)
            e = min(dur, max(t[1] for t in tt) + 0.3)
        if e <= s:
            e = s + 0.3 * len(lw)

        words = []
        if align_model is not None:
            try:
                res = whisperx.align([{"text": ln, "start": s, "end": e}], align_model, meta,
                                     audio, device, return_char_alignments=False)
                words = [w for seg in res["segments"] for w in seg.get("words", [])]
                if not any(w.get("start") is not None for w in words):
                    words = []
            except Exception:
                words = []
        if not words:
            failed += 1
            if an:  # rozprostři slova po řádku z .lrc
                s, e, words = an[0], max(an[1], an[0] + 0.1), []
            else:  # přibližné časy ze shody s Whisperem
                words = [{"word": w, "start": round(t[0], 3), "end": round(t[1], 3)}
                         for w, t in zip(lw, tt)]
        segments.append(normalize_segment({"start": s, "end": e, "text": ln, "words": words}))

    if failed:
        print(f"  ! {failed}/{len(lines)} řádků se nepodařilo přesně zarovnat")
    return {"language": language, "source": txt.name, "rules": TXT_RULES,
            "anchors": lrc.name if lrc is not None and lrc.exists() else None,
            "segments": segments}


def align_anchored(vocals: Path, line_words: list, anchors: dict, device: str, model_name: str,
                   lang) -> dict:
    """
    Časování podle ručních kotev z editoru: anchors = {index řádku: začátek v s}.
    Text mezi dvěma kotvami se zarovná najednou přímo na zvuk (wav2vec2 přes
    WhisperX) jen v úseku [kotva, další kotva] - nezávisle na přepisu Whisperu,
    takže funguje i tam, kde Whisper zpěv nerozpoznal (rap, efekty, intro).
    line_words = [[slovo, ...], ...]  -> stejná struktura jako align_txt
    """
    import whisperx

    audio = whisperx.load_audio(str(vocals))
    dur = len(audio) / 16000
    language = lang
    if not language:  # jazyk z uloženého přepisu, ať se nemusí přepisovat znovu
        cached = sorted(vocals.parent.glob("whisper_*.json"))
        language = (json.loads(cached[0].read_text(encoding="utf-8")).get("language") if cached
                    else whisper_transcribe(vocals, device, model_name, None)["language"])
    align_model, meta = get_align_model(language, device)

    n = len(line_words)
    anchors = {int(k): float(v) for k, v in anchors.items() if 0 <= int(k) < n}
    starts = sorted(set([0] + list(anchors)))
    out_words = [None] * n
    failed = 0
    for gi, a in enumerate(starts):
        b = starts[gi + 1] if gi + 1 < len(starts) else n
        lo = anchors.get(a, 0.0)
        hi = anchors[b] if b < n else dur
        group = line_words[a:b]
        flat = [w for lw in group for w in lw]
        s = max(0.0, lo - 0.15) if a in anchors else lo
        aligned = []
        if hi - s > 0.2 * len(flat):
            try:
                res = whisperx.align([{"text": " ".join(flat), "start": s, "end": hi}], align_model, meta,
                                     audio, device, return_char_alignments=False)
                aligned = [w for seg in res["segments"] for w in seg.get("words", [])]
            except Exception as ex:
                print(f"  ! zarovnání řádků {a + 1}-{b} selhalo ({ex})")
        if len(aligned) != len(flat) or not any(w.get("start") is not None for w in aligned):
            failed += b - a
            aligned = [{"word": w, "start": None, "end": None} for w in flat]
        # slova bez času dopočítej mezi sousedy (normalize_segment), pak rozděl zpátky do řádků
        filled = normalize_segment({"start": s, "end": hi,
                                    "words": [{"word": f, "start": w.get("start"), "end": w.get("end")}
                                              for f, w in zip(flat, aligned)]})["words"]
        if len(filled) != len(flat):  # (prázdná slova) -> rovnoměrně
            step = (hi - s) / max(1, len(flat))
            filled = [{"word": f, "start": s + k * step, "end": s + (k + 1) * step} for k, f in enumerate(flat)]
        pos = a
        for lw in group:
            out_words[pos] = filled[:len(lw)]
            filled = filled[len(lw):]
            pos += 1
        # ukotvený řádek začíná na kotvě (zarovnání ho smí posunout jen o kousek)
        if a in anchors and out_words[a]:
            w0 = out_words[a][0]
            if w0["start"] > lo + 0.3 or w0["start"] < lo - 0.15:
                w0["start"] = lo
                w0["end"] = max(w0["end"], lo + 0.05)

    segments = []
    for i, words in enumerate(out_words):
        words = [{"word": w["word"], "start": round(w["start"], 3), "end": round(max(w["end"], w["start"] + 0.02), 3)}
                 for w in words]
        if i in anchors and words:
            words[0]["anchor"] = True
        segments.append({"start": words[0]["start"], "end": words[-1]["end"],
                         "text": " ".join(w["word"] for w in words), "words": words})
    if failed:
        print(f"  ! {failed}/{n} řádků se nepodařilo zarovnat, časy jsou jen rozprostřené")
    print(f"  načasováno podle {len(anchors)} ručních kotev")
    return {"language": language, "segments": segments}


def lyrics_source(txt: Optional[Path], lrc: Optional[Path]) -> Optional[Path]:
    """Odkud vzít text: .txt, jinak text z .lrc (prázdný soubor = jako by nebyl)."""
    for f in (txt, lrc):
        if f is not None and f.exists() and read_lyrics_txt(f):
            return f
    return None


def transcribe(vocals: Path, cache_json: Path, device: str, model_name: str, lang,
               txt: Path = None, force=False, lrc: Path = None):
    if lrc is not None and not lrc.exists():
        lrc = None
    src = lyrics_source(txt, lrc)

    if cache_json.exists() and not force:
        data = json.loads(cache_json.read_text(encoding="utf-8"))
        if data.get("manual"):  # ručně upravené časování se samo nepřepisuje
            newer = [f.name for f in (src, lrc) if f is not None
                     and f.stat().st_mtime > cache_json.stat().st_mtime]
            if newer:
                print(f"  ! {', '.join(newer)} je novější než ručně upravený {cache_json.name}"
                      f" - nechávám ruční úpravy (přepočet: --force)")
            stage(2, "whisper", f"používám ručně upravený text: {cache_json.name}")
            return data

    if src is not None:
        if not force and cache_json.exists():
            mtime = cache_json.stat().st_mtime
            if (all(f.stat().st_mtime <= mtime for f in (src, lrc) if f is not None)
                    and data.get("rules") == TXT_RULES and data.get("source") == src.name
                    and data.get("anchors") == (lrc.name if lrc else None)):
                stage(2, "whisper", f"používám existující text: {cache_json.name}")
                return data
        stage(2, "whisper", f"časuju text z {src.name} (WhisperX)...")
        data = align_txt(vocals, src, device, model_name, lang, force, lrc)
    else:
        if cache_json.exists() and not force and not data.get("source"):
            stage(2, "whisper", f"používám existující text: {cache_json.name}")
            return data
        stage(2, "whisper", "přepisuju zpěv (WhisperX)...")
        data = whisper_transcribe(vocals, device, model_name, lang, force)

    cache_json.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return data


# ---------------------------------------------------------------- 3) titulky

def split_lines(segments, max_words=8, max_chars=40, max_gap=1.5):
    lines = []
    for seg in segments:
        cur = []
        for w in seg["words"]:
            if cur:
                length = len(" ".join(x["word"] for x in cur)) + 1 + len(w["word"])
                if (len(cur) >= max_words or length > max_chars
                        or w["start"] - cur[-1]["end"] > max_gap):
                    lines.append(cur)
                    cur = []
            cur.append(w)
        if cur:
            lines.append(cur)
    return lines


# --- vzhled

FONT_FILE = Path(r"C:\Windows\Fonts\segoeuib.ttf")
FONT_NAME = "Segoe UI" if FONT_FILE.exists() else "Arial"
PLAY_W, PLAY_H = 1280, 720
SLOTS = 4                              # kolik řádků je najednou na obrazovce
SLOT_Y = [0.27, 0.42, 0.57, 0.72]      # svislé pozice řádků (podíl výšky)
FONT_SIZE = 54
SIDE_MARGIN = 70
MIN_SCALE = 0.6                        # delší řádky se zmenší, pod tuhle mez se zalomí
PRE_ROLL = 5.0                         # s předem se ukážou první řádky
MIN_PRE_ROLL = 2.0                     # ...nejméně, když je potřeba místo na úvodní obrazovku
INTRO_MIN = 4.0                        # výchozí nejkratší úvodní obrazovka (--intro)
FADE = 250                             # ms

SUNG = "FFC845"      # zlatá - už zazpívané
UNSUNG = "F4F2FA"    # bílá - čeká na zazpívání
OUTLINE = "160C2C"
BG_COLORS = ("1d0f3a", "0e2a47", "3b1046")  # pomalu se otáčející přechod na pozadí

# barvy interpretů podle značek [Verse: Jméno] v .txt (první interpret = zlatá)
SINGER_COLORS = ["FFC845", "FF6FB0", "4FD8FF", "9BE564", "FF8A3D", "B28DFF", "FF5C5C", "3DDBB5"]
SINGER_Y = 72                          # štítek se jménem interpreta (px v PlayRes)
ADLIB_UNSUNG = "B9A8E6"                # výkřiky v (závorkách) - fialkové
ADLIB_SIZE = 0.8
GLOW_BORD, GLOW_BLUR, GLOW_ALPHA = 7, 7, 0xCB  # záře za právě zpívaným slovem (~30 %)

# průhlednost (text, stín): čekající / zpívaný / dozpívaný řádek
ALPHA_NEXT, ALPHA_NOW, ALPHA_DONE = (0x60, 0xB0), (0x00, 0x70), (0x90, 0xD8)


def ass_color(rgb: str) -> str:
    return f"&H00{rgb[4:6]}{rgb[2:4]}{rgb[0:2]}".upper()


def alpha_tags(a) -> str:
    t, s = a
    return f"\\1a&H{t:02X}&\\2a&H{t:02X}&\\3a&H{t:02X}&\\4a&H{s:02X}&"


ASS_HEADER = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {PLAY_W}
PlayResY: {PLAY_H}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Lyric,{FONT_NAME},{FONT_SIZE},{ass_color(SUNG)},{ass_color(UNSUNG)},{ass_color(OUTLINE)},&H70000000,-1,0,0,0,100,100,0,0,1,3,2,5,{SIDE_MARGIN},{SIDE_MARGIN},0,1
Style: Title,{FONT_NAME},66,{ass_color(UNSUNG)},{ass_color(UNSUNG)},{ass_color(OUTLINE)},&H70000000,-1,0,0,0,100,100,0,0,1,3,2,5,{SIDE_MARGIN},{SIDE_MARGIN},0,1
Style: Small,{FONT_NAME},26,{ass_color(SUNG)},{ass_color(SUNG)},{ass_color(OUTLINE)},&H70000000,-1,0,0,0,100,100,8,0,1,2,1,5,{SIDE_MARGIN},{SIDE_MARGIN},0,1
Style: Feat,{FONT_NAME},28,{ass_color(UNSUNG)},{ass_color(UNSUNG)},{ass_color(OUTLINE)},&H70000000,0,0,0,0,100,100,1,0,1,2,1,5,{SIDE_MARGIN},{SIDE_MARGIN},0,1
Style: Shape,{FONT_NAME},20,{ass_color(SUNG)},{ass_color(SUNG)},&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

_font = {}


def text_width(text: str, size: float) -> float:
    """Přibližná šířka textu v px (ASS velikost písma = výška ascent+descent)."""
    try:
        if "f" not in _font:
            from PIL import ImageFont
            f = ImageFont.truetype(str(FONT_FILE) if FONT_FILE.exists() else "arialbd.ttf", 100)
            asc, desc = f.getmetrics()
            _font["f"] = (f, asc + desc)
        f, h = _font["f"]
        return f.getlength(text) * size / h
    except Exception:
        return len(text) * size * 0.45


def parse_title(name: str):
    """'Interpret - Písnička (ft. Host)' -> (interpret, písnička, hosté)"""
    name = re.sub(r"\s*\[[^\]]*\]", "", name).strip()  # [TTL] apod.
    feat = ""
    m = re.search(r"\s*[\(\[]?\b(?:ft|feat|featuring)\.?\s+([^\)\]]+)[\)\]]?", name, re.I)
    if m:
        feat = m.group(1).strip()
        name = (name[:m.start()] + name[m.end():]).strip()
    artist, song = name.split(" - ", 1) if " - " in name else ("", name)
    return artist.strip(), song.strip(), feat


# začátek kreslených tvarů: pevná pozice, jinak je libass při překryvu
# odsouvá od sebe (jako titulky) a zmizí z obrazu
SHAPE = "\\an7\\pos(0,0)\\p1"


def rect(x1, y1, x2, y2) -> str:
    return f"m {x1:.0f} {y1:.0f} l {x2:.0f} {y1:.0f} l {x2:.0f} {y2:.0f} l {x1:.0f} {y2:.0f}"


# svislé rozložení úvodu: s obalem alba (obal nahoře) / bez něj
THUMB_Y, THUMB_H = 0.29, 0.32           # střed a výška obalu (podíl výšky)
INTRO_Y = {True: (0.55, 0.635, 0.71), False: (0.40, 0.49, 0.565)}
PROGRESS_H = 6                          # výška ukazatele průběhu dole (px v PlayRes)
MARKER_W, MARKER_H = 6, 7               # trojúhelníček nad ním (půlka šířky, výška)
INDICATOR_Y = 0.815                    # "♪ instrumentál ♪" + ubývající čára
MIN_BREAK = 8.0                         # od kolika s pauzy ukázat ukazatel


def intro_lead(lines, intro_min: float) -> float:
    """
    Kolik s ticha s úvodní obrazovkou předsadit před písničku, aby se úvod
    (intro_min s) vešel před první řádky, i když zpěv začíná hned. 0 = netřeba.
    """
    if not lines or intro_min <= 0:
        return 0.0
    need = intro_min + 0.2 + MIN_PRE_ROLL
    return round(max(0.0, need - lines[0][0]["start"]), 2)


def build_ass(lines, title: str, duration: float, thumb: bool, singers=None, intro_min: float = 0.0):
    """
    4 řádky pod sebou na pevných pozicích. Jakmile se začne zpívat řádek i,
    řádek i-2 (už dozpívaný) se na své pozici vymění za řádek i+2.
    Čekající řádky jsou ztlumené, zpívaný svítí, dozpívaný zase zhasne.
    Vrací (text .ass, konec úvodní obrazovky nebo None).
    """
    events = []

    def ev(style, t0, t1, text, layer=0):
        events.append(f"Dialogue: {layer},{ass_time(t0)},{ass_time(t1)},{style},,0,0,0,,{text}")

    def progress(parts):
        """
        Ukazatel průběhu úplně dole. parts = [(od, do, barva)] úseky jednotlivých
        interpretů: předem ztlumeně v jejich barvě, odehraná část plnou barvou.
        """
        if duration <= 0:
            return
        y1, y2 = PLAY_H - 1 - PROGRESS_H, PLAY_H - 1
        ms = int(duration * 1000)
        grow = f"\\clip(0,{y1},0,{y2})\\t(0,{ms},\\clip(0,{y1},{PLAY_W},{y2}))"
        full = rect(0, y1, PLAY_W, y2)
        ev("Shape", 0, duration, f"{{{SHAPE}\\1c&HFFFFFF&\\1a&HC8&}}{full}", 3)

        # trojúhelníček nad čárou na aktuální pozici, v barvě toho, kdo zrovna rapuje
        pieces, t = [], 0.0
        for t0, t1, col in parts:
            if t0 > t:
                pieces.append((t, t0, UNSUNG))
            pieces.append((max(t0, t), t1, col))
            t = max(t, t1)
        if t < duration:
            pieces.append((t, duration, UNSUNG if parts else SUNG))
        tw, th = MARKER_W, MARKER_H
        tri = f"m 0 0 l {2 * tw} 0 l {tw} {th}"
        y = y1 - th - 1
        for t0, t1, col in pieces:
            if t1 - t0 < 0.02:
                continue
            x0, x1 = PLAY_W * t0 / duration - tw, PLAY_W * t1 / duration - tw
            ev("Shape", t0, t1, f"{{\\an7\\move({x0:.1f},{y},{x1:.1f},{y},0,{int((t1 - t0) * 1000)})"
                                f"\\p1\\1c{ass_color(col)}&\\bord1\\3c{ass_color(OUTLINE)}&}}{tri}", 7)

        if not parts:
            ev("Shape", 0, duration, f"{{{SHAPE}\\1a&H30&{grow}}}{full}", 4)
            return
        ev("Shape", 0, duration, f"{{{SHAPE}\\1c&HFFFFFF&\\1a&H80&{grow}}}{full}", 4)
        for t0, t1, col in parts:
            seg = rect(PLAY_W * t0 / duration, y1, PLAY_W * t1 / duration, y2)
            c = f"\\1c{ass_color(col)}&"
            ev("Shape", 0, duration, f"{{{SHAPE}{c}\\1a&H90&}}{seg}", 5)
            ev("Shape", 0, duration, f"{{{SHAPE}{c}\\1a&H00&{grow}}}{seg}", 6)

    n = len(lines)
    if not n:
        progress([])
        return ASS_HEADER + "\n".join(events) + "\n", None
    starts = [ln[0]["start"] for ln in lines]
    ends = [ln[-1]["end"] for ln in lines]

    # první řádky se ukážou PRE_ROLL s předem; když by tím nezbylo místo na úvodní
    # obrazovku (intro_min s), předstih se zkrátí, nejvýš na MIN_PRE_ROLL
    first = starts[0] - PRE_ROLL
    if intro_min > 0:
        first = max(first, min(intro_min + 0.2, starts[0] - MIN_PRE_ROLL))
    appear = []
    for i in range(n):
        if i < SLOTS:
            a = first
        else:  # nahradí řádek i-SLOTS ve chvíli, kdy se začne zpívat řádek i-2
            a = max(starts[i - 2], ends[i - SLOTS] + 0.3)
        appear.append(max(0.0, min(a, starts[i] - 0.3)))

    # úvodní obrazovka: (obal), interpret, název, hosté
    intro_end = None
    if appear[0] > 1.5:
        intro_end = appear[0] - 0.2
        artist, song, feat = parse_title(title)
        ya, ys, yf = INTRO_Y[thumb]
        fad = "\\fad(600,400)"
        cx = PLAY_W // 2
        if artist:
            ev("Small", 0, intro_end, f"{{\\an5\\pos({cx},{int(PLAY_H * ya)}){fad}}}"
                                      f"{ass_escape(artist.upper())}")
        ev("Title", 0, intro_end, f"{{\\an5\\pos({cx},{int(PLAY_H * ys)}){fad}\\q0}}{ass_escape(song)}")
        if feat:
            ev("Feat", 0, intro_end, f"{{\\an5\\pos({cx},{int(PLAY_H * yf)}){fad}\\1a&H40&\\q0}}"
                                     f"ft. {ass_escape(feat)}")

    # ukazatel delší instrumentální pasáže (i intra): text + ubývající čára
    for i in range(n):
        t0 = ends[i - 1] + 1.0 if i else 0.5
        t1 = starts[i] - 0.3
        if t1 - t0 < MIN_BREAK - 1.0:
            continue
        cx, y = PLAY_W // 2, int(PLAY_H * INDICATOR_Y)
        label = "intro" if i == 0 else "instrumentál"
        ev("Small", t0, t1, f"{{\\an5\\pos({cx},{y})\\fad(500,300)\\1a&H30&}}♪   {label}   ♪", 1)
        bx1, bx2, by1, by2 = cx - 130, cx + 130, y + 22, y + 25
        ms = int((t1 - t0) * 1000)
        ev("Shape", t0, t1, f"{{{SHAPE}\\fad(500,300)\\1c&HFFFFFF&\\1a&HC0&}}{rect(bx1, by1, bx2, by2)}", 1)
        ev("Shape", t0, t1, f"{{{SHAPE}\\fad(500,300)\\1a&H20&\\clip({bx1},{by1},{bx2},{by2})"
                            f"\\t(0,{ms},\\clip({cx},{by1},{cx},{by2}))}}{rect(bx1, by1, bx2, by2)}", 2)

    # odpočet ●●● před prvním řádkem a po delších pauzách
    for i in range(n):
        gap = starts[i] - (ends[i - 1] if i else 0.0)
        if gap < 6.0 or starts[i] < 3.0:
            continue
        y = int(PLAY_H * SLOT_Y[i % SLOTS]) - 48
        for k, dots in enumerate(("●   ●   ●", "●   ●", "●")):
            t0 = starts[i] - 3.0 + k
            ev("Small", t0, t0 + 1.0, f"{{\\an5\\pos({PLAY_W // 2},{y})\\fad(100,150)}}{dots}", 1)

    # barvy interpretů (jen když jich je víc) + štítek se jménem nahoře
    singers = list(singers) if singers and len(singers) == n else [None] * n
    names = list(dict.fromkeys(s for s in singers if s))
    multi = len(names) > 1
    color_of = {s: SINGER_COLORS[k % len(SINGER_COLORS)] for k, s in enumerate(names)}
    line_color = [color_of[s] if multi and s else SUNG for s in singers]

    parts = []  # úseky interpretů pro barevný ukazatel průběhu
    if multi:
        i = 0
        while i < n:
            j = i
            while j + 1 < n and singers[j + 1] == singers[i]:
                j += 1
            if singers[i]:
                t0 = max(starts[i] - 1.0, (ends[i - 1] + 0.3) if i else 0.0)
                t1 = ends[j] + 0.6
                ev("Small", t0, t1, f"{{\\an5\\pos({PLAY_W // 2},{SINGER_Y})\\fad(300,300)"
                                    f"\\1c{ass_color(line_color[i])}&}}▸  {ass_escape(singers[i].upper())}", 1)
                # krátkou mezeru k dalšímu úseku vyplň, ať v čáře nejsou drobné díry
                p1 = starts[j + 1] if j + 1 < n and starts[j + 1] - ends[j] < 3.0 else ends[j]
                parts.append((starts[i], p1, line_color[i]))
            i = j + 1
    progress(parts)

    maxw = PLAY_W - 2 * SIDE_MARGIN
    for i, line in enumerate(lines):
        a = appear[i]
        last = i + SLOTS >= n
        # řádek, který už nemá čím nahradit (konec písničky), po dozpívání zmizí
        d = ends[i] + 0.8 if last else appear[i + SLOTS]
        col = line_color[i]

        text = " ".join(w["word"] for w in line)
        scale = min(1.0, maxw / (text_width(text, FONT_SIZE) * 1.03 + 10))
        wrap = scale < MIN_SCALE
        scale = max(scale, MIN_SCALE)
        s_now, s_idle = round(scale * 100), round(scale * 93)
        pos = (f"\\an5\\pos({PLAY_W // 2},{int(PLAY_H * SLOT_Y[i % SLOTS])})"
               f"\\q{0 if wrap else 2}")

        # výkřiky v (kulatých závorkách): menší, kurzívou, jinou barvou
        prefixes, glow_prefixes, depth, inside_prev = [], [], 0, False
        for w in line:
            t = w["word"]
            inside = depth > 0 or t.startswith("(")
            depth = max(0, depth + t.count("(") - t.count(")"))
            if inside and not inside_prev:
                glow_prefixes.append(f"{{\\i1\\fs{int(FONT_SIZE * ADLIB_SIZE)}}}")
                prefixes.append(glow_prefixes[-1][:-1] + f"\\2c{ass_color(ADLIB_UNSUNG)}&}}")
            elif inside_prev and not inside:
                glow_prefixes.append(f"{{\\i0\\fs{FONT_SIZE}}}")
                prefixes.append(glow_prefixes[-1][:-1] + f"\\2c{ass_color(UNSUNG)}&}}")
            else:
                glow_prefixes.append("")
                prefixes.append("")
            inside_prev = inside

        t_on = int((starts[i] - a) * 1000)
        t_off = int((ends[i] - a) * 1000)
        head = (
            f"{{{pos}\\fad({FADE},{500 if last else FADE})\\1c{ass_color(col)}&"
            f"{alpha_tags(ALPHA_NEXT)}\\fscx{s_idle}\\fscy{s_idle}"
            f"\\t({max(0, t_on - 250)},{t_on},{alpha_tags(ALPHA_NOW)}\\fscx{s_now}\\fscy{s_now})"
            f"\\t({t_off + 300},{t_off + 800},{alpha_tags(ALPHA_DONE)}\\fscx{s_idle}\\fscy{s_idle})}}"
        )

        parts = [head]
        lead = cs(starts[i]) - cs(a)
        if lead > 0:
            parts.append(f"{{\\k{lead}}}")
        for j, w in enumerate(line):
            nxt = line[j + 1]["start"] if j + 1 < len(line) else w["end"]
            dur = max(1, cs(nxt) - cs(w["start"]))
            sep = " " if j + 1 < len(line) else ""
            parts.append(f"{prefixes[j]}{{\\kf{dur}}}{ass_escape(w['word'])}{sep}")

        ev("Lyric", a, d, "".join(parts), 2)

        # záře za právě zpívaným slovem (stejný řádek, viditelné jen to jedno slovo)
        glow_head = (f"{{{pos}\\fscx{s_now}\\fscy{s_now}\\bord{GLOW_BORD}\\blur{GLOW_BLUR}"
                     f"\\3c{ass_color(col)}&\\alpha&HFF&}}")
        for j, w in enumerate(line):
            g0 = w["start"]
            g1 = max(w["end"], g0 + 0.15)
            gms = int((g1 - g0) * 1000)
            body = []
            for k, x in enumerate(line):
                sep = " " if k + 1 < len(line) else ""
                word = ass_escape(x["word"])
                if k == j:
                    word = (f"{{\\3a&HFF&\\t(0,70,\\3a&H{GLOW_ALPHA:02X}&)"
                            f"\\t({max(70, gms - 150)},{gms},\\3a&HFF&)}}{word}{{\\alpha&HFF&}}")
                body.append(f"{glow_prefixes[k]}{word}{sep}")
            ev("Lyric", g0, g1, glow_head + "".join(body), 1)

    return ASS_HEADER + "\n".join(events) + "\n", intro_end


def build_lrc(lines, title: str) -> str:
    out = [f"[ti:{title}]"]
    for line in lines:
        out.append(f"[{lrc_time(line[0]['start'])}]" + " ".join(w["word"] for w in line))
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- 4) video

IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")
SPECTRUM_H = 0.16          # výška spektra dole (podíl výšky videa)
SPECTRUM_ALPHA = 0.4
THUMB_MIN = 300            # menší obal se v úvodu neukazuje (byl by rozmazaný)


def find_cover(song, work_dir: Path):
    """Obal alba: obrázek dodaný k písničce, jinak obrázek vložený v audio souboru."""
    if song.cover is not None:
        return song.cover
    cover = work_dir / "cover.png"
    if not cover.exists():
        subprocess.run(["ffmpeg", "-y", "-v", "quiet", "-i", str(song.audio), "-map", "0:v:0",
                        "-frames:v", "1", str(cover)], check=False)
    return cover if cover.exists() else None


def image_size(path: Path):
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size
    except Exception:
        return (0, 0)


_codec = []


def video_codec() -> list:
    """Kódování na grafice (NVENC), když to jde, jinak na procesoru (libx264)."""
    if not _codec:
        ok = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=256x256:d=0.1",
             "-c:v", "h264_nvenc", "-f", "null", "-"], capture_output=True,
        ).returncode == 0
        _codec.extend(["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "24", "-b:v", "0"]
                      if ok else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"])
        print(f"  (video kóduju {'na grafice - NVENC' if ok else 'na procesoru - libx264'})")
    return _codec


def render(inst: Path, ass_path: Path, out: Path, res: str, cover=None, intro_end=None,
           duration: float = 0.0, lead: float = 0.0):
    """duration = délka celého videa; lead = s ticha s úvodem před začátkem písničky."""
    stage(3, "render", "renderuju video (ffmpeg)...")
    work = ass_path.parent
    W, H = (int(x) for x in res.lower().split("x"))
    # nekonečné pozadí omezit na délku písničky, jinak ho ffmpeg po konci zvuku
    # dál načítá do paměti, až mu dojde (Cannot allocate memory)
    limit = ["-t", f"{duration + 1:.2f}"] if duration > 0 else []

    # písmo přibalím do podsložky, ať ho libass najde i bez systémového vyhledávání
    fonts = work / "fonts"
    fonts.mkdir(exist_ok=True)
    if FONT_FILE.exists() and not (fonts / FONT_FILE.name).exists():
        shutil.copyfile(FONT_FILE, fonts / FONT_FILE.name)

    # pozadí: rozmazaný ztmavený obal, nebo pomalu se otáčející barevný přechod
    if cover is not None:
        bg_png = work / f"bg_{W}x{H}.png"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(cover), "-frames:v", "1", "-vf",
             f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
             f"gblur=sigma={W // 35},eq=saturation=1.3,"
             f"colorchannelmixer=rr=0.42:gg=0.42:bb=0.42", str(bg_png)],
            check=True,
        )
        bg_input = ["-loop", "1", "-framerate", "25", *limit, "-i", bg_png.name]
    else:
        c0, c1, c2 = BG_COLORS
        bg_input = ["-f", "lavfi", *limit, "-i",
                    f"gradients=s={W}x{H}:r=25:n=3:c0=0x{c0}:c1=0x{c1}:c2=0x{c2}"
                    f":x0=0:y0=0:x1={W}:y1={H}:speed=0.004"]

    # spektrum z instrumentálky: basy uprostřed, výšky do stran, zlaté a průsvitné.
    # Pozor: žádný filtr "fps" za showfreqs - na konci zvuku se zasekne a ffmpeg
    # sežere všechnu paměť. ~25 snímků/s místo toho dává overlap (44100/(4096*0.43)).
    sw, sh = W // 2, int(H * SPECTRUM_H)
    r, g, b = (int(SUNG[k:k + 2], 16) for k in (0, 2, 4))
    graph, aud_sp, aud_out = [], "[1:a]", "1:a"
    if lead > 0:  # písnička začne až po úvodní obrazovce
        graph.append(f"[1:a]adelay=delays={int(round(lead * 1000))}:all=1,asplit=2[asp][aout]")
        aud_sp, aud_out = "[asp]", "[aout]"
    graph += [
        f"{aud_sp}aformat=channel_layouts=mono,showfreqs=s={sw}x{sh * 2}:mode=bar:ascale=log"
        f":fscale=log:win_size=4096:overlap=0.57:averaging=3:colors=white,"
        f"crop={sw}:{sh}:0:0,format=gray,split[l][rr]",
        "[l]hflip[lf]",
        "[lf][rr]hstack,split[m1][m2]",
        f"[m1]format=rgb24,lutrgb=r={r}:g={g}:b={b}[col]",
        f"[col][m2]alphamerge,colorchannelmixer=aa={SPECTRUM_ALPHA}[sp]",
        "[0:v]vignette=PI/5[bgv]",
        # spektrum stojí až nad ukazatelem průběhu (ne za ním)
        f"[bgv][sp]overlay=0:H-h-{math.ceil((PROGRESS_H + 4) * H / PLAY_H)}:eof_action=pass[v1]",
    ]
    last = "v1"

    # obal alba v úvodu
    thumb_input = []
    if cover is not None and intro_end and min(image_size(cover)) >= THUMB_MIN:
        ts = int(H * THUMB_H)
        ty = int(H * THUMB_Y - ts / 2)
        thumb_input = ["-loop", "1", "-framerate", "25", "-t", f"{intro_end:.2f}",
                       "-i", str(cover.resolve())]
        graph += [
            f"[2:v]scale={ts}:{ts}:force_original_aspect_ratio=decrease,format=rgba,"
            f"fade=in:st=0:d=0.6:alpha=1,fade=out:st={max(0.0, intro_end - 0.4):.2f}:d=0.4:alpha=1[th]",
            f"[v1][th]overlay=(W-w)/2:{ty}:eof_action=pass[v2]",
        ]
        last = "v2"

    graph.append(f"[{last}]ass={ass_path.name}:fontsdir=fonts[v]")

    def on_line(s):  # -progress pipe:1 -> řádky "klíč=hodnota"
        m = re.fullmatch(r"(\w+)=(.*)", s)
        if not m:
            return False
        if m.group(1) == "out_time_us" and duration > 0 and m.group(2).strip().isdigit():
            progress(int(m.group(2)) / 1e6 / duration * 100)
        return True

    # ffmpeg filtr "ass=" špatně snáší cesty s dvojtečkou/mezerami -> spouštím ve složce titulků
    codec = video_codec()
    run_progress(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
         *bg_input, "-i", str(inst.resolve()), *thumb_input,
         "-filter_complex", ";".join(graph),
         "-map", "[v]", "-map", aud_out,
         "-shortest", *codec, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
         str(out.resolve())],
        on_line, cwd=work,
    )


# ---------------------------------------------------------------- main

@dataclass
class Song:
    name: str                 # podle něj se jmenuje video i pracovní složka
    audio: Path
    txt: Optional[Path] = None
    cover: Optional[Path] = None
    lrc: Optional[Path] = None   # synchronizovaný text - časy řádků


def _first(files, exts):
    return next((f for f in sorted(files) if f.suffix.lower() in exts), None)


def collect_songs(src: Path) -> list:
    """
    Písničky ze vstupu:
      - samostatný soubor: <název>.mp3 (+ volitelně <název>.txt, .lrc, .jpg/.png)
      - podsložka <název>/: audio, .txt, .lrc a obrázek uvnitř se můžou jmenovat jakkoliv
    Když existuje podsložka i samostatný soubor se stejným názvem, vyhraje podsložka.
    """
    def loose(f: Path) -> Song:
        cover = next((f.with_suffix(e) for e in IMAGE_EXT if f.with_suffix(e).exists()), None)
        txt, lrc = f.with_suffix(".txt"), f.with_suffix(".lrc")
        return Song(f.stem, f, txt if txt.exists() else None, cover, lrc if lrc.exists() else None)

    def folder(d: Path):
        files = [f for f in d.iterdir() if f.is_file()]
        audio = _first(files, AUDIO_EXT)
        if audio is None:
            return None
        if sum(f.suffix.lower() in AUDIO_EXT for f in files) > 1:
            print(f"! {d.name}: víc audio souborů, beru {audio.name}")
        return Song(d.name, audio, _first(files, {".txt"}), _first(files, set(IMAGE_EXT)),
                    _first(files, {".lrc"}))

    if src.is_file():
        return [loose(src)]
    # rovnou složka jedné písničky (jediné audio, žádné podsložky s písničkami)
    audio_here = [f for f in src.iterdir() if f.is_file() and f.suffix.lower() in AUDIO_EXT]
    if len(audio_here) == 1 and not any(d.is_dir() and folder(d) for d in src.iterdir()):
        return [folder(src)]
    songs = {}
    for f in sorted(src.iterdir()):
        if f.is_file() and f.suffix.lower() in AUDIO_EXT:
            songs.setdefault(f.stem, loose(f))
    for d in sorted(src.iterdir()):
        if d.is_dir():
            s = folder(d)
            if s is not None:
                songs[s.name] = s
    return sorted(songs.values(), key=lambda s: s.name.lower())


def process(song: Song, args, device: str):
    name = song.name
    work = args.work / name  # vše kromě hotového videa, každá písnička zvlášť
    work.mkdir(parents=True, exist_ok=True)
    lyrics_json = work / "lyrics.json"

    if args.rerender:  # jen nové titulky + video z hotových stop a lyrics.json
        vocals, inst = work / "vocals.wav", work / "no_vocals.wav"
        missing = [f.name for f in (vocals, inst, lyrics_json) if not f.exists()]
        if missing:
            raise RuntimeError(f"chybí {', '.join(missing)} - nejdřív spusť celé zpracování")
        stage(1, "demucs", "stopy už existují, přeskakuju separaci")
        stage(2, "whisper", f"používám existující text: {lyrics_json.name}")
        data = json.loads(lyrics_json.read_text(encoding="utf-8"))
    elif args.realign:  # znovu načasovat podle ručních kotev z editoru (work/<název>/anchors.json)
        vocals, inst = work / "vocals.wav", work / "no_vocals.wav"
        req_file = work / "anchors.json"
        missing = [f.name for f in (vocals, inst, req_file) if not f.exists()]
        if missing:
            raise RuntimeError(f"chybí {', '.join(missing)}")
        stage(1, "demucs", "stopy už existují, přeskakuju separaci")
        stage(2, "whisper", "časuju text podle ručních kotev (WhisperX)...")
        req = json.loads(req_file.read_text(encoding="utf-8"))
        old = json.loads(lyrics_json.read_text(encoding="utf-8")) if lyrics_json.exists() else {}
        data = align_anchored(vocals, req["lines"], req["anchors"], device, args.whisper_model,
                              args.lang or old.get("language"))
        if lyrics_json.exists() and not old.get("manual"):  # automatické časování si schovej
            shutil.copyfile(lyrics_json, work / "lyrics.auto.json")
        data.update({"source": old.get("source") or "ruční úprava", "rules": old.get("rules"),
                     "anchors": old.get("anchors"), "manual": True})
        lyrics_json.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        (work / "lyrics.draft.json").unlink(missing_ok=True)
    else:
        vocals, inst = separate(song.audio, work, device, args.demucs_model)
        data = transcribe(vocals, lyrics_json, device, args.whisper_model, args.lang,
                          txt=song.txt, force=args.force, lrc=song.lrc)

    singers = None
    if data.get("source"):  # text z .txt -> řádky přesně tak, jak jsou napsané
        lines = [seg["words"] for seg in data["segments"] if seg["words"]]
        src = lyrics_source(song.txt, song.lrc)
        if src is not None:
            parsed = parse_lyrics_txt(src)
            if len(parsed) == len(lines):
                singers = [s for _, s in parsed]
    else:
        lines = split_lines(data["segments"], max_words=args.max_words, max_chars=args.max_chars)
    if not lines:
        print("  ! nenašel jsem žádný zpěv")
    try:
        import soundfile
        duration = soundfile.info(str(inst)).duration
    except Exception:
        duration = 0.0
    cover = find_cover(song, vocals.parent)
    thumb = cover is not None and min(image_size(cover)) >= THUMB_MIN
    # zpěv začíná hned -> před písničku krátké ticho s úvodní obrazovkou (titulky se posunou)
    lead = intro_lead(lines, args.intro)
    if lead:
        print(f"  zpěv začíná brzy - před písničku přidávám {lead:.1f} s s úvodní obrazovkou")
    video_lines = [[{**w, "start": w["start"] + lead, "end": w["end"] + lead} for w in ln]
                   for ln in lines] if lead else lines
    ass, intro_end = build_ass(video_lines, name, duration + lead if duration else 0.0, thumb, singers,
                               intro_min=args.intro)
    lrc = build_lrc(lines, name)  # .lrc odpovídá původní nahrávce (bez předsazení)

    ass_path = work / "karaoke.ass"  # bezpečné jméno bez divných znaků (kvůli ffmpeg)
    ass_path.write_text(ass, encoding="utf-8")
    (work / "karaoke.lrc").write_text(lrc, encoding="utf-8")

    if args.no_video:
        return None
    out = args.output / f"{name}_karaoke.mp4"
    render(inst, ass_path, out, args.res, cover, intro_end, duration + lead if duration else 0.0, lead)
    return out


def main():
    global PROGRESS_JSON
    p = argparse.ArgumentParser(description="Udělá karaoke z libovolné písničky.")
    p.add_argument("input", type=Path, nargs="+", help="audio soubory nebo složky")
    p.add_argument("-o", "--output", type=Path, default=Path("karaoke"),
                   help="výstupní složka - jen hotová videa")
    p.add_argument("-w", "--work", type=Path, default=None,
                   help="pracovní složka (stopy, text, titulky); výchozí: 'work' vedle výstupní")
    p.add_argument("--only", nargs="+", metavar="NÁZEV",
                   help='jen písničky, jejichž název obsahuje tento text, např. --only "6 Shots"')
    p.add_argument("--lang", default=None, help="jazyk zpěvu, např. cs / en (výchozí: autodetekce)")
    p.add_argument("--whisper-model", default="large-v3", help="large-v3 / medium / small ...")
    p.add_argument("--demucs-model", default="htdemucs_ft", help="htdemucs_ft (lepší) / htdemucs (rychlejší)")
    p.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    p.add_argument("--res", default="1920x1080", help="rozlišení videa")
    p.add_argument("--intro", type=float, default=INTRO_MIN,
                   help="nejkratší úvodní obrazovka v s; když zpěv začíná dřív, předsadí se ticho "
                        "(0 = úvod jen když je před zpěvem místo, jako dřív)")
    p.add_argument("--max-words", type=int, default=8, help="max slov na řádek")
    p.add_argument("--max-chars", type=int, default=40, help="max znaků na řádek")
    p.add_argument("--no-video", action="store_true", help="jen titulky + instrumentálka")
    p.add_argument("--force", action="store_true", help="znovu přepsat text i když už existuje")
    p.add_argument("--rerender", action="store_true",
                   help="jen přegenerovat titulky a video z hotových stop a work/<název>/lyrics.json")
    p.add_argument("--realign", action="store_true",
                   help="znovu načasovat text podle ručních kotev z editoru (work/<název>/anchors.json)")
    p.add_argument("--progress-json", action="store_true",
                   help="vypisovat průběh jako řádky '@@{json}' (pro GUI)")
    args = p.parse_args()
    PROGRESS_JSON = args.progress_json
    if PROGRESS_JSON:  # v logu GUI jen to podstatné, ne varování knihoven (torchcodec, pyannote...)
        import logging
        import warnings
        warnings.filterwarnings("ignore")
        logging.getLogger("lightning").setLevel(logging.ERROR)
        logging.getLogger("lightning.pytorch").setLevel(logging.ERROR)
    if args.work is None:
        args.work = args.output.parent / "work"

    def fail(msg):
        emit("fatal", msg=msg)
        sys.exit(msg)

    for src in args.input:
        if not src.exists():
            fail(f"Nenalezeno: {src}")
    if not args.no_video and not shutil.which("ffmpeg"):
        fail("Chybí ffmpeg v PATH (Windows: winget install ffmpeg)")

    songs = {}
    for src in args.input:
        for s in collect_songs(src):
            songs.setdefault(s.name, s)
    songs = list(songs.values())
    if args.only:
        songs = [s for s in songs if any(o.lower() in s.name.lower() for o in args.only)]
    if not songs:
        fail("Žádné audio soubory.")

    device = detect_device(args.device)
    args.output.mkdir(parents=True, exist_ok=True)
    print(f"Zařízení: {device}, písniček: {len(songs)}\n", flush=True)
    emit("start", total=len(songs), device=device, songs=[s.name for s in songs])

    failed = []
    for i, song in enumerate(songs, 1):
        extra = [f"text: {song.txt.name}"] if song.txt else []
        extra += [f"časy řádků: {song.lrc.name}"] if song.lrc else []
        extra += [f"obrázek: {song.cover.name}"] if song.cover else []
        print(f"[{i}/{len(songs)}] {song.name}" + (f"  ({', '.join(extra)})" if extra else ""),
              flush=True)
        emit("song", i=i, total=len(songs), name=song.name)
        try:
            out = process(song, args, device)
            print("  hotovo\n", flush=True)
            emit("done", name=song.name, out=str(out.resolve()) if out else None)
        except Exception as ex:
            progress_end()
            print(f"  CHYBA: {ex}\n", flush=True)
            emit("error", name=song.name, msg=str(ex))
            failed.append(song.name)

    print(f"Výstup: {args.output.resolve()}")
    if failed:
        print("Nepovedlo se: " + ", ".join(failed))
    emit("finished", failed=failed, output=str(args.output.resolve()))


if __name__ == "__main__":
    main()
