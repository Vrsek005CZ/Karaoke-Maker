#!/usr/bin/env python3
"""
karaoke_gui.py - grafické rozhraní ke karaoke.py.

  python karaoke_gui.py

Okno (pywebview) s HTML rozhraním v gui/index.html, editor časování v
gui/editor.html (vlastní okno). Stránky i zvuk pro editor servíruje malý
lokální HTTP server (jen 127.0.0.1, náhodný token v adrese).

Samotné zpracování běží jako samostatný proces "karaoke.py ... --progress-json":
GUI čte jeho průběh, dá se kdykoliv zrušit a po skončení se uvolní paměť grafické karty.

Editor časování ukládá do work/<název>/lyrics.json s "manual": true (karaoke.py
pak ruční časování sám nepřepíše). Původní automatické časování se schová do
lyrics.auto.json, rozpracované neuložené změny do lyrics.draft.json.
"""

import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import webview

import chrome_login
import covers
import karaoke
import sources
import youtube

HERE = Path(__file__).resolve().parent
# KARAOKE_GUI_SETTINGS = jiný soubor nastavení (testy nesmí přepsat skutečné nastavení)
SETTINGS_FILE = Path(os.environ.get("KARAOKE_GUI_SETTINGS") or HERE / "karaoke_gui.json")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DEFAULTS = {
    "input": str(HERE / "in"),
    "output": str(HERE / "out"),
    "work": str(HERE / "work"),
    "lang": "",
    "whisper_model": "large-v3",
    "demucs_model": "htdemucs_ft",
    "device": "auto",
    "res": "1920x1080",
    "intro": 4,                 # nejkratší úvodní obrazovka (s); 0 = jen když je před zpěvem místo
    "auto_lyrics": True,
    "yt_cookies_browser": "",   # přihlášení pro stahování věkově omezených videí
    "yt_cookies_file": "",
    "yt_privacy": "private",
    "yt_lyrics": True,          # text písničky do popisu videa
    "yt_thumb": True,           # miniatura z úvodu videa
}


def audio_duration(path: Path) -> float:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", str(path)], capture_output=True, text=True,
                           timeout=20, creationflags=NO_WINDOW)
        return float(r.stdout.strip())
    except Exception:
        return 0.0


class Api:
    """Metody volané z JavaScriptu (window.pywebview.api.*). Interní věci začínají '_'."""

    def __init__(self):
        self._settings = dict(DEFAULTS)
        if SETTINGS_FILE.exists():
            try:
                self._settings.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
            except Exception:
                pass
        self._extra = []           # písničky přidané odjinud než ze vstupní složky
        self._songs = {}           # klíč -> (Song, cesta pro příkazovou řádku)
        self._proc = None
        self._job = {"running": False, "code": None, "error": None, "id": 0, "realign": False}
        self._current = None       # (název písničky, krok) právě zpracovávané
        self._downloading = False
        self._events = queue.Queue()
        self._window = None
        self._editor = None        # okno editoru časování
        self._upload = None        # threading.Event pro zrušení běžícího nahrávání
        self._base = ""            # http://127.0.0.1:<port>/<token>
        self._apply_cookies()
        threading.Thread(target=self._pusher, daemon=True).start()

    def _apply_cookies(self):
        sources.set_cookies(self._settings.get("yt_cookies_browser", ""),
                            self._settings.get("yt_cookies_file", ""))

    # ------------------------------------------------------------ události -> JS

    def _push(self, kind, data=None):
        self._events.put([kind, data])

    def _pusher(self):
        """Posílá události do stránky po dávkách (evaluate_js je pomalé)."""
        while True:
            batch = [self._events.get()]
            time.sleep(0.08)
            while not self._events.empty() and len(batch) < 500:
                batch.append(self._events.get_nowait())
            if self._window is not None:
                try:
                    self._window.evaluate_js(f"window.onBackend({json.dumps(batch, ensure_ascii=False)})")
                except Exception:
                    pass

    # ------------------------------------------------------------ nastavení

    def get_settings(self):
        return self._settings

    def save_settings(self, values: dict):
        self._settings.update({k: v for k, v in values.items() if k in DEFAULTS})
        SETTINGS_FILE.write_text(json.dumps(self._settings, ensure_ascii=False, indent=1),
                                 encoding="utf-8")
        self._apply_cookies()
        return self._settings

    def pick_folder(self, key: str):
        res = self._window.create_file_dialog(webview.FileDialog.FOLDER,
                                              directory=self._settings.get(key, str(HERE)))
        if res:
            self.save_settings({key: res[0]})
            return res[0]
        return None

    # ------------------------------------------------------------ seznam písniček

    @staticmethod
    def _song_folder(d: Path):
        """Je d složka jedné písničky? -> Song nebo None"""
        songs = karaoke.collect_songs(d)
        if len(songs) == 1 and songs[0].name == d.name and songs[0].audio.parent == d:
            return songs[0]
        return None

    def _scan_dir(self, d: Path, library: bool, extra: bool) -> dict:
        """
        Písničky ve složce -> {název: (Song, cesta pro příkazovou řádku, ruční?)}.
        Cesta je vždy soubor nebo složka jedné písničky, aby karaoke.py zpracoval
        přesně ji a pod stejným názvem.
        """
        if not library:
            s = self._song_folder(d)
            if s is not None:
                return {s.name: (s, d, extra)}
        found = {}
        for entry in sorted(d.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_file() and entry.suffix.lower() in karaoke.AUDIO_EXT:
                s = karaoke.collect_songs(entry)[0]
                found.setdefault(s.name, (s, entry, extra))
            elif entry.is_dir():
                s = self._song_folder(entry)
                if s is not None:  # podsložka písničky má přednost před souborem
                    found[s.name] = (s, entry, extra)
                else:
                    for s in karaoke.collect_songs(entry):
                        found.setdefault(s.name, (s, s.audio, extra))
        return found

    def _scan(self):
        """Písničky ze vstupní složky + ručně přidané. -> {klíč: (Song, cesta pro CLI, ruční?)}"""
        found = {}
        inp = Path(self._settings["input"])
        if inp.is_dir():
            found.update(self._scan_dir(inp, library=True, extra=False))
        for p in list(self._extra):
            p = Path(p)
            if not p.exists():
                self._extra.remove(str(p))
            elif p.is_dir():
                for name, v in self._scan_dir(p, library=False, extra=True).items():
                    found.setdefault(name, v)
            else:
                s = karaoke.collect_songs(p)[0]
                found.setdefault(s.name, (s, p, True))
        self._songs = {str(v[0].audio): v for v in found.values()}
        return self._songs

    def get_songs(self):
        out_dir, work_dir = Path(self._settings["output"]), Path(self._settings["work"])
        res = []
        for key, (s, _, extra) in sorted(self._scan().items(), key=lambda kv: kv[1][0].name.lower()):
            video = out_dir / f"{s.name}_karaoke.mp4"
            work = work_dir / s.name
            lj = work / "lyrics.json"
            manual = False
            if lj.exists():
                try:
                    manual = bool(json.loads(lj.read_text(encoding="utf-8")).get("manual"))
                except Exception:
                    pass
            yt_url = None
            if (work / "youtube.json").exists():
                try:
                    yt_url = json.loads((work / "youtube.json").read_text(encoding="utf-8")).get("url")
                except Exception:
                    pass
            res.append({
                "key": key, "name": s.name, "audio": str(s.audio), "extra": extra, "youtube": yt_url,
                "txt": str(s.txt) if s.txt else None, "lrc": str(s.lrc) if s.lrc else None,
                "cover": str(s.cover) if s.cover else None,
                "stems": (work / "vocals.wav").exists() and (work / "no_vocals.wav").exists(),
                "lyrics": lj.exists(), "manual": manual,
                "video": str(video) if video.exists() else None,
            })
        return res

    def add_files(self):
        types = ("Zvuk (" + ";".join(f"*{e}" for e in sorted(karaoke.AUDIO_EXT)) + ")", "Vše (*.*)")
        res = self._window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=True,
                                              file_types=types)
        for f in res or []:
            if f not in self._extra:
                self._extra.append(f)
        return self.get_songs()

    def add_folder(self):
        res = self._window.create_file_dialog(webview.FileDialog.FOLDER)
        if res and res[0] not in self._extra:
            self._extra.append(res[0])
        return self.get_songs()

    def remove_extra(self, key: str):
        entry = self._songs.get(key)
        if entry:
            for p in list(self._extra):
                if Path(p) in (entry[1], entry[0].audio):
                    self._extra.remove(p)
        return self.get_songs()

    def open_path(self, path: str):
        if path and Path(path).exists():
            os.startfile(path)

    def show_in_folder(self, path: str):
        if path and Path(path).exists():
            subprocess.Popen(["explorer", "/select,", str(Path(path))])

    # ------------------------------------------------------------ zpracování

    def start(self, keys: list, opts: dict):
        if self._proc is not None:
            return {"error": "Zpracování už běží."}
        self._scan()
        paths = [str(self._songs[k][1]) for k in keys if k in self._songs]
        if not paths:
            return {"error": "Nevybral jsi žádnou písničku."}
        st = self._settings
        # při spuštění přes pythonw.exe (bez konzole) pustit zpracování přes python.exe
        exe = Path(sys.executable)
        if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
            exe = exe.with_name("python.exe")
        cmd = [str(exe), "-u", str(HERE / "karaoke.py"), *paths,
               "-o", st["output"], "-w", st["work"], "--progress-json",
               "--whisper-model", st["whisper_model"], "--demucs-model", st["demucs_model"],
               "--device", st["device"], "--res", st["res"], "--intro", str(st.get("intro", 4))]
        if st.get("lang"):
            cmd += ["--lang", st["lang"]]
        if opts.get("realign"):  # dočasování podle ručních kotev - jen text, bez videa
            cmd += ["--realign", "--no-video"]
        elif opts.get("rerender"):
            cmd.append("--rerender")
        if opts.get("force"):
            cmd.append("--force")

        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        self._proc = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                      creationflags=NO_WINDOW)
        self._current = None
        self._job = {"running": True, "code": None, "error": None, "id": time.time(),
                     "realign": bool(opts.get("realign"))}
        self._push("job_started", {"keys": [k for k in keys if k in self._songs],
                                   "rerender": bool(opts.get("rerender"))})
        self._push("log", "> " + subprocess.list2cmdline(cmd[1:]))
        threading.Thread(target=self._reader, args=(self._proc,), daemon=True).start()
        return {"ok": True}

    def _reader(self, proc):
        buf = b""

        def handle(raw: bytes):
            line = raw.decode("utf-8", errors="replace").rstrip()
            if not line.strip():
                return
            if line.startswith("@@"):
                try:
                    ev = json.loads(line[2:])
                except ValueError:
                    return
                if ev.get("ev") == "song":
                    self._current = (ev["name"], None)
                elif ev.get("ev") == "stage" and self._current:
                    self._current = (self._current[0], ev.get("stage"))
                elif ev.get("ev") in ("error", "fatal"):
                    self._job["error"] = ev.get("msg")
                self._push("job", ev)
            else:
                self._push("log", line)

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
        self._proc = None
        self._job.update(running=False, code=code)
        self._push("exit", {"code": code})

    def cancel(self):
        proc = self._proc
        if proc is None:
            return
        # celý strom procesů (Demucs i ffmpeg běží jako potomci)
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True,
                       creationflags=NO_WINDOW)
        if self._current:
            name, stage = self._current
            if stage == "render":  # nedodělané video pryč, ať nevypadá jako hotové
                (Path(self._settings["output"]) / f"{name}_karaoke.mp4").unlink(missing_ok=True)
            tmp = Path(self._settings["work"]) / name / "_demucs"
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
        self._push("log", "Zrušeno.")

    def is_running(self):
        return {"running": self._proc is not None, "downloading": self._downloading}

    # ------------------------------------------------------------ stahování

    def download(self, url: str):
        if self._downloading:
            return {"error": "Už se stahuje."}
        if not url.strip():
            return {"error": "Vlož odkaz nebo název písničky."}
        self._downloading = True
        threading.Thread(target=self._download, args=(url,), daemon=True).start()
        return {"ok": True}

    def _download(self, url):
        def prog(pct, msg):
            self._push("dl", {"pct": pct, "msg": msg})

        def log(msg):
            self._push("log", f"[stahování] {msg}")

        result = {"ok": True, "names": []}
        try:
            got = sources.download(url, Path(self._settings["input"]), prog, log)
            for folder, meta in got:
                result["names"].append(folder.name)
                if self._settings.get("auto_lyrics"):
                    self._auto_lyrics(folder, meta, log)
        except Exception as ex:
            msg = sources.friendly_error(ex)
            result = {"ok": False, "error": msg}
            log(f"CHYBA: {msg}")
        self._downloading = False
        self._push("dl_done", result)

    def _auto_lyrics(self, folder: Path, meta: dict, log):
        songs = karaoke.collect_songs(folder)
        if not songs or songs[0].txt or songs[0].lrc:
            return
        s = songs[0]
        dur = meta.get("duration") or audio_duration(s.audio)
        item = sources.find_lyrics_exact(meta.get("artist", ""), meta.get("title", ""), dur)
        if item is None:
            log(f"{s.name}: text jsem automaticky nenašel - zkus tlačítko Text")
            return
        sources.save_lyrics(s.audio, None, None, item["plain"], item["lrc"] or None)
        log(f"{s.name}: text z LRCLIB uložen" + (" i s časy řádků" if item["lrc"] else ""))

    # ------------------------------------------------------------ texty

    def lyrics_load(self, key: str):
        self._scan()
        if key not in self._songs:
            return {"error": "Písnička nenalezena."}
        s = self._songs[key][0]
        artist, title, _ = karaoke.parse_title(s.name)
        return {
            "name": s.name, "artist": artist, "title": title,
            "duration": audio_duration(s.audio),
            "text": karaoke.read_text_file(s.txt) if s.txt else "",
            "lrc": karaoke.read_text_file(s.lrc) if s.lrc else "",
            "txt_path": str(sources.lyrics_paths(s.audio, s.txt, s.lrc)[0]),
        }

    def lyrics_search(self, query: str, artist: str = "", title: str = ""):
        try:
            return {"items": sources.search_lyrics(query, artist, title)}
        except Exception as ex:
            return {"error": str(ex)}

    def lyrics_save(self, key: str, text: str, lrc: str):
        self._scan()
        if key not in self._songs:
            return {"error": "Písnička nenalezena."}
        s = self._songs[key][0]
        if not text.strip():
            return {"error": "Text je prázdný."}
        path = sources.save_lyrics(s.audio, s.txt, s.lrc, text, lrc or None)
        return {"ok": True, "path": str(path)}

    # ------------------------------------------------------------ editor časování

    def _song_work(self, key: str):
        """-> (Song, pracovní složka) nebo None"""
        if key not in self._songs:
            self._scan()
        if key not in self._songs:
            return None
        s = self._songs[key][0]
        return s, Path(self._settings["work"]) / s.name

    def open_editor(self, key: str):
        sw = self._song_work(key)
        if sw is None:
            return {"error": "Písnička nenalezena."}
        s, work = sw
        missing = [f for f in ("vocals.wav", "no_vocals.wav", "lyrics.json") if not (work / f).exists()]
        if missing:
            return {"error": "Nejdřív písničku zpracuj (chybí " + ", ".join(missing) + ")."}
        url = f"{self._base}/gui/editor.html?key={quote(key)}"
        title = f"Časování · {s.name}"
        if self._editor is not None:
            self._editor.load_url(url)
            self._editor.set_title(title)
            self._editor.restore()
            self._editor.show()
        else:
            self._editor = webview.create_window(title, url, js_api=self, width=1400, height=920,
                                                 min_size=(1000, 680), background_color="#120a24")

            def on_closed():
                self._editor = None

            self._editor.events.closed += on_closed
        return {"ok": True}

    @staticmethod
    def _lines_of(data: dict) -> list:
        """Řádky přesně tak, jak je skládá karaoke.process()."""
        if data.get("source"):
            return [seg["words"] for seg in data["segments"] if seg["words"]]
        return karaoke.split_lines(data["segments"])

    @staticmethod
    def _clean_lines(lines) -> list:
        out = []
        for line in lines or []:
            words = []
            for w in line or []:
                text = str(w.get("word", "")).strip()
                try:
                    a, b = float(w["start"]), float(w["end"])
                except (KeyError, TypeError, ValueError):
                    continue
                if text:
                    words.append({"word": text, "start": round(max(0.0, a), 3),
                                  "end": round(max(a + 0.01, b), 3)})
                    if w.get("anchor") and len(words) == 1:  # ruční kotva = začátek řádku
                        words[0]["anchor"] = True
            if words:
                out.append(words)
        return out

    def timing_realign(self, key: str, lines):
        """Znovu načasuje text podle ručních kotev (začátků řádků označených v editoru)."""
        sw = self._song_work(key)
        if sw is None:
            return {"error": "Písnička nenalezena."}
        if self._proc is not None:
            return {"error": "Právě běží jiné zpracování - počkej, až doběhne."}
        lines = self._clean_lines(lines)
        anchors = {str(i): ln[0]["start"] for i, ln in enumerate(lines) if ln[0].get("anchor")}
        if not anchors:
            return {"error": "Nejdřív ukotvi aspoň jeden začátek řádku."}
        work = sw[1]
        (work / "anchors.json").write_text(
            json.dumps({"lines": [[w["word"] for w in ln] for ln in lines], "anchors": anchors},
                       ensure_ascii=False), encoding="utf-8")
        (work / "lyrics.draft.json").unlink(missing_ok=True)
        r = self.start([key], {"realign": True})
        return {**r, "id": self._job["id"]} if r.get("ok") else r

    def job_state(self):
        return dict(self._job)

    def timing_load(self, key: str):
        sw = self._song_work(key)
        if sw is None:
            return {"error": "Písnička nenalezena."}
        s, work = sw
        lj, draft = work / "lyrics.json", work / "lyrics.draft.json"
        if not lj.exists():
            return {"error": "Chybí lyrics.json - nejdřív písničku zpracuj."}
        data = json.loads(lj.read_text(encoding="utf-8"))
        lines, from_draft = self._lines_of(data), False
        if draft.exists() and draft.stat().st_mtime > lj.stat().st_mtime:
            try:
                lines, from_draft = json.loads(draft.read_text(encoding="utf-8"))["lines"], True
            except Exception:
                pass
        k = quote(key)
        return {
            "name": s.name, "lines": lines, "draft": from_draft,
            "manual": bool(data.get("manual")), "has_auto": (work / "lyrics.auto.json").exists(),
            "audio": {"vocals": f"{self._base}/audio?key={k}&track=vocals",
                      "inst": f"{self._base}/audio?key={k}&track=inst"},
        }

    def timing_draft(self, key: str, lines):
        sw = self._song_work(key)
        if sw is not None:
            (sw[1] / "lyrics.draft.json").write_text(
                json.dumps({"lines": self._clean_lines(lines)}, ensure_ascii=False), encoding="utf-8")
        return {"ok": True}

    def timing_discard(self, key: str):
        sw = self._song_work(key)
        if sw is not None:
            (sw[1] / "lyrics.draft.json").unlink(missing_ok=True)
        return self.timing_load(key)

    def timing_save(self, key: str, lines):
        sw = self._song_work(key)
        if sw is None:
            return {"error": "Písnička nenalezena."}
        s, work = sw
        lines = self._clean_lines(lines)
        if not lines:
            return {"error": "Žádný text k uložení."}
        lj = work / "lyrics.json"
        old = json.loads(lj.read_text(encoding="utf-8")) if lj.exists() else {}
        if lj.exists() and not old.get("manual"):  # automatické časování si schovej
            shutil.copyfile(lj, work / "lyrics.auto.json")
        data = {
            "language": old.get("language"),
            "source": old.get("source") or "ruční úprava",  # řádky se pak berou tak, jak jsou
            "rules": old.get("rules"), "anchors": old.get("anchors"),
            "manual": True,
            "segments": [{"start": ln[0]["start"], "end": ln[-1]["end"],
                          "text": " ".join(w["word"] for w in ln), "words": ln} for ln in lines],
        }
        lj.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        (work / "lyrics.draft.json").unlink(missing_ok=True)
        self._push("songs_changed")
        self._push("log", f"Časování uloženo: {s.name}")
        return {"ok": True}

    def timing_reset(self, key: str):
        """Zahodí ruční časování a vrátí automatické (lyrics.auto.json)."""
        sw = self._song_work(key)
        if sw is None:
            return {"error": "Písnička nenalezena."}
        work = sw[1]
        auto = work / "lyrics.auto.json"
        if not auto.exists():
            return {"error": "Automatické časování není uložené."}
        shutil.copyfile(auto, work / "lyrics.json")
        auto.unlink()
        (work / "lyrics.draft.json").unlink(missing_ok=True)
        self._push("songs_changed")
        return self.timing_load(key)

    # ------------------------------------------------------------ aktualizace yt-dlp

    @staticmethod
    def ytdlp_versions():
        import importlib.metadata as md
        out = {}
        for p in ("yt-dlp", "yt-dlp-ejs"):
            try:
                out[p] = md.version(p)
            except md.PackageNotFoundError:
                out[p] = None
        return out

    def ytdlp_update(self):
        """Aktualizuje yt-dlp a jeho řešič JS výzev (YouTube často mění ochranu)."""
        if getattr(self, "_updating", False):
            return {"error": "Aktualizace už běží."}
        if self._downloading:
            return {"error": "Počkej, až doběhne stahování."}
        exe = Path(sys.executable)
        if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
            exe = exe.with_name("python.exe")
        uv = shutil.which("uv")
        pkgs = ["yt-dlp", "yt-dlp-ejs"]
        cmd = ([uv, "pip", "install", "--python", str(exe), "-U", *pkgs] if uv
               else [str(exe), "-m", "pip", "install", "-U", *pkgs])
        self._updating = True

        def run():
            before = self.ytdlp_versions()
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=300, creationflags=NO_WINDOW)
                out = (r.stdout + r.stderr).strip()
                if r.returncode != 0:
                    hint = (" (v prostředí chybí pip i uv - nainstaluj uv: winget install astral-sh.uv)"
                            if "No module named pip" in out else "")
                    res = {"ok": False, "error": out.splitlines()[-1] if out else f"chyba {r.returncode}",
                           "hint": hint}
                else:
                    after = self.ytdlp_versions()
                    res = {"ok": True, "before": before, "after": after, "changed": before != after}
                self._push("log", f"[yt-dlp] {subprocess.list2cmdline(cmd[1:] if uv else cmd)}")
                for line in out.splitlines()[-6:]:
                    self._push("log", f"[yt-dlp] {line}")
            except Exception as ex:
                res = {"ok": False, "error": str(ex), "hint": ""}
            self._updating = False
            self._push("ytdlp_upd", res)

        threading.Thread(target=run, daemon=True).start()
        return {"ok": True}

    def restart_app(self):
        """Spustí aplikaci znovu (např. po aktualizaci yt-dlp) a tuhle zavře."""
        if self._proc is not None or self._upload is not None or self._downloading:
            return {"error": "Něco ještě běží (zpracování, stahování nebo nahrávání) - počkej, až doběhne."}
        # samostatný proces, který přežije zavření tohohle (i jeho konzole / job objektu)
        exe = Path(sys.executable)
        if exe.with_name("pythonw.exe").exists():
            exe = exe.with_name("pythonw.exe")
        args = dict(cwd=HERE, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    close_fds=True)
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            proc = subprocess.Popen([str(exe), str(HERE / "karaoke_gui.py"), *sys.argv[1:]],
                                    creationflags=flags | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0), **args)
        except OSError:  # job nedovoluje "breakaway"
            proc = subprocess.Popen([str(exe), str(HERE / "karaoke_gui.py"), *sys.argv[1:]],
                                    creationflags=flags, **args)

        def close():
            time.sleep(0.3)
            for w in (self._editor, self._window):
                try:
                    if w is not None:
                        w.destroy()
                except Exception:
                    pass
        threading.Thread(target=close, daemon=True).start()
        return {"ok": True, "pid": proc.pid}

    # ------------------------------------------------------------ hledání na YouTube

    def yt_find(self, query: str):
        query = (query or "").strip()
        if not query:
            return {"error": "Napiš, co hledat."}
        try:
            return {"items": sources.youtube_results(query)}
        except Exception as ex:
            return {"error": sources.friendly_error(ex)}

    # ------------------------------------------------------------ obal

    def cover_info(self, key: str):
        sw = self._song_work(key)
        if sw is None:
            return {"error": "Písnička nenalezena."}
        s, work = sw
        cur = covers.current_cover(s, work)
        artist, title, _ = karaoke.parse_title(s.name)
        w, h = covers.image_size(cur) if cur else (0, 0)
        return {
            "name": s.name, "query": f"{artist} {title}".strip(),
            "current": f"{self._base}/cover?key={quote(key)}&t={int(time.time())}" if cur else None,
            "embedded": cur is not None and s.cover is None, "w": w, "h": h,
            "can_render": (work / "vocals.wav").exists() and (work / "lyrics.json").exists(),
        }

    def cover_search(self, key: str, query: str = ""):
        sw = self._song_work(key)
        if sw is None:
            return {"error": "Písnička nenalezena."}
        try:
            return {"items": covers.search_covers(sw[0].name, query)}
        except Exception as ex:
            return {"error": str(ex)}

    def _cover_done(self, s, path):
        self._push("log", f"Nový obal: {s.name} ({path.name})")
        self._push("songs_changed")
        self._scan()  # Song.cover se změnil
        return {"ok": True, "path": str(path)}

    def cover_apply(self, key: str, url: str, fallback: str = ""):
        sw = self._song_work(key)
        if sw is None:
            return {"error": "Písnička nenalezena."}
        try:
            data = covers.download_image(url, fallback or None)
            return self._cover_done(sw[0], covers.apply_cover(sw[0], data))
        except Exception as ex:
            return {"error": str(ex)}

    def cover_pick_file(self, key: str):
        sw = self._song_work(key)
        if sw is None:
            return {"error": "Písnička nenalezena."}
        res = self._window.create_file_dialog(
            webview.FileDialog.OPEN, file_types=("Obrázky (*.jpg;*.jpeg;*.png;*.webp;*.bmp)", "Vše (*.*)"))
        if not res:
            return {"cancel": True}
        try:
            return self._cover_done(sw[0], covers.apply_cover(sw[0], Path(res[0]).read_bytes()))
        except Exception as ex:
            return {"error": str(ex)}

    def _cover_file(self, key: str):
        sw = self._song_work(key)
        return covers.current_cover(*sw) if sw else None

    # ------------------------------------------------------------ YouTube

    def open_url(self, url: str):
        if isinstance(url, str) and url.startswith("https://"):
            os.startfile(url)

    def cookies_pick_file(self):
        res = self._window.create_file_dialog(webview.FileDialog.OPEN,
                                              file_types=("Cookies (*.txt)", "Vše (*.*)"))
        if res:
            self.save_settings({"yt_cookies_file": res[0], "yt_cookies_browser": ""})
            return res[0]
        return None

    def cookies_check(self):
        return sources.check_cookies()

    def chrome_open_login(self):
        try:
            chrome_login.open_login()
            return {"ok": True}
        except Exception as ex:
            return {"error": str(ex)}

    def chrome_state(self):
        return {"profile": chrome_login.has_profile(), "open": chrome_login.profile_in_use()}

    def chrome_forget(self):
        try:
            chrome_login.forget()
            return {"ok": True}
        except Exception as ex:
            return {"error": str(ex)}

    def yt_status(self):
        st = {"client": youtube.has_client(), "channel": None, "error": None}
        if st["client"]:
            try:
                st["channel"] = youtube.channel_info()
            except Exception as ex:
                st["error"] = str(ex)
        return st

    def yt_pick_client(self):
        res = self._window.create_file_dialog(webview.FileDialog.OPEN,
                                              file_types=("OAuth klient (*.json)", "Vše (*.*)"))
        if not res:
            return {"cancel": True}
        try:
            project = youtube.set_client_file(res[0])
        except Exception as ex:
            return {"error": str(ex)}
        return {"ok": True, "project": project}

    def yt_connect(self):
        def run():
            try:
                ch = youtube.connect()
                self._push("yt_conn", {"ok": True, "channel": ch})
                self._push("log", f"YouTube kanál připojen: {ch['title']}")
            except Exception as ex:
                self._push("yt_conn", {"ok": False, "error": str(ex)})
        threading.Thread(target=run, daemon=True).start()
        return {"ok": True}

    def yt_disconnect(self):
        youtube.disconnect()
        return self.yt_status()

    def yt_meta(self, key: str):
        sw = self._song_work(key)
        if sw is None:
            return {"error": "Písnička nenalezena."}
        s, work = sw
        video = Path(self._settings["output"]) / f"{s.name}_karaoke.mp4"
        lyrics = ""
        src = karaoke.lyrics_source(s.txt, s.lrc)
        if src is not None:
            lyrics = "\n".join(karaoke.read_lyrics_txt(src))
        meta = youtube.default_meta(s.name, lyrics if self._settings.get("yt_lyrics") else "",
                                    self._settings.get("lang", ""))
        meta["privacy"] = self._settings.get("yt_privacy", "private")
        prev = None
        if (work / "youtube.json").exists():
            try:
                prev = json.loads((work / "youtube.json").read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"name": s.name, "meta": meta, "lyrics": lyrics, "video": video.exists(),
                "previous": prev, "thumb": self._settings.get("yt_thumb", True),
                "uploading": self._upload is not None}

    def yt_metas(self, keys: list, with_lyrics: bool):
        """Výchozí údaje pro hromadné nahrání (jen písničky s hotovým videem)."""
        self.save_settings({"yt_lyrics": bool(with_lyrics)})
        out = []
        for k in keys:
            m = self.yt_meta(k)
            if not m.get("error") and m["video"]:
                out.append({"key": k, **m})
        return {"items": out, "privacy": self._settings.get("yt_privacy", "private"),
                "thumb": self._settings.get("yt_thumb", True), "lyrics": with_lyrics,
                "uploading": self._upload is not None}

    def yt_upload(self, key: str, meta: dict, thumb: bool):
        return self.yt_upload_batch([{"key": key, "meta": meta}], thumb)

    def yt_upload_batch(self, items: list, thumb: bool):
        """Nahraje videa postupně za sebou. items = [{"key", "meta"}]"""
        if self._upload is not None:
            return {"error": "Už se nahrává - počkej, až doběhne."}
        if not youtube.TOKEN_FILE.exists():
            return {"error": "YouTube kanál není připojený (Nastavení → YouTube)."}
        jobs, missing = [], []
        for it in items:
            sw = self._song_work(it.get("key", ""))
            if sw is None:
                continue
            s, work = sw
            video = Path(self._settings["output"]) / f"{s.name}_karaoke.mp4"
            (jobs if video.exists() else missing).append((s, work, video, it.get("meta") or {}))
        if not jobs:
            return {"error": "Žádné z vybraných videí není vyrenderované."}
        self.save_settings({"yt_privacy": jobs[0][3].get("privacy", "private"), "yt_thumb": bool(thumb)})
        cancel = threading.Event()
        self._upload = cancel
        total = len(jobs)

        def run():
            done, failed, skipped = [], [], []
            try:
                for i, (s, work, video, meta) in enumerate(jobs, 1):
                    if cancel.is_set():
                        skipped += [j[0].name for j in jobs[i - 1:]]
                        break

                    def prog(pct, msg, s=s, i=i):
                        self._push("up", {"name": s.name, "i": i, "total": total,
                                          "pct": None if pct < 0 else pct, "msg": msg})

                    prog(0, "připravuju...")
                    try:
                        th = youtube.make_thumbnail(video, work / "youtube_thumb.jpg") if thumb else None
                        r = youtube.upload(video, meta, prog, cancel, th)
                        rec = {**r, "title": meta.get("title"), "uploaded": time.strftime("%Y-%m-%d %H:%M")}
                        (work / "youtube.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1),
                                                           encoding="utf-8")
                        self._push("log", f"Nahráno na YouTube: {s.name} → {r['url']}")
                        if r.get("warning"):
                            self._push("log", f"! {r['warning']}")
                        done.append(s.name)
                        self._push("up_item", {"ok": True, "name": s.name, "i": i, "total": total, **r})
                        self._push("songs_changed")
                    except Exception as ex:
                        cancelled = cancel.is_set()
                        self._push("log", f"YouTube {'zrušeno' if cancelled else 'CHYBA'} ({s.name}): {ex}")
                        self._push("up_item", {"ok": False, "name": s.name, "i": i, "total": total,
                                               "error": str(ex), "cancelled": cancelled})
                        if cancelled:
                            skipped += [j[0].name for j in jobs[i:]]
                            break
                        failed.append(s.name)
                        if isinstance(ex, youtube.QuotaError):  # dnes už nic dalšího neprojde
                            skipped += [j[0].name for j in jobs[i:]]
                            self._push("log", "Došla denní kvóta YouTube API - zbytek nahraj zítra.")
                            break
            finally:
                self._upload = None
                self._push("up_done", {"total": total, "done": done, "failed": failed, "skipped": skipped,
                                       "cancelled": cancel.is_set()})
                self._push("songs_changed")

        threading.Thread(target=run, daemon=True).start()
        return {"ok": True, "total": total, "missing": [m[0].name for m in missing]}

    def yt_cancel(self):
        if self._upload is not None:
            self._upload.set()

    def _audio_file(self, key: str, track: str):
        sw = self._song_work(key)
        if sw is None:
            return None
        f = sw[1] / {"vocals": "vocals.wav", "inst": "no_vocals.wav"}.get(track, "")
        return f if f.is_file() else None


# ---------------------------------------------------------------- lokální HTTP server

def make_server(api: Api):
    """Servíruje gui/ a zvukové stopy pro editor. Jen 127.0.0.1 a s tajným tokenem v cestě."""
    token = secrets.token_urlsafe(16)
    gui_dir = (HERE / "gui").resolve()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send_file(self, path: Path, ctype: str):
            size = path.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with open(path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, 1 << 20)

        def do_GET(self):
            url = urlsplit(self.path)
            parts = url.path.split("/", 2)  # ["", token, zbytek]
            if len(parts) < 3 or not secrets.compare_digest(parts[1], token):
                return self.send_error(404)
            rest = unquote(parts[2])
            try:
                if rest.startswith("gui/"):
                    f = (gui_dir / rest[4:]).resolve()
                    if gui_dir in f.parents and f.is_file():
                        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
                        if ctype.startswith("text/") or ctype.endswith("javascript"):
                            ctype += "; charset=utf-8"
                        return self.send_file(f, ctype)
                elif rest == "audio":
                    q = parse_qs(url.query)
                    f = api._audio_file(q.get("key", [""])[0], q.get("track", [""])[0])
                    if f is not None:
                        return self.send_file(f, "audio/wav")
                elif rest == "cover":
                    f = api._cover_file(parse_qs(url.query).get("key", [""])[0])
                    if f is not None:
                        ctype = mimetypes.guess_type(f.name)[0] or "image/jpeg"
                        return self.send_file(f, ctype)
            except (ConnectionError, OSError):
                return
            self.send_error(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}/{token}"


def main():
    api = Api()
    api._base = make_server(api)
    window = webview.create_window("Karaoke studio", f"{api._base}/gui/index.html", js_api=api,
                                   width=1180, height=860, min_size=(860, 600),
                                   background_color="#120a24")
    api._window = window

    def on_closing():
        api.cancel()
        if api._editor is not None:
            try:
                api._editor.destroy()
            except Exception:
                pass

    window.events.closing += on_closing
    webview.start(debug="--debug" in sys.argv)


if __name__ == "__main__":
    main()
