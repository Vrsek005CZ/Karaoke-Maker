#!/usr/bin/env python3
"""
karaoke_gui.py - grafické rozhraní ke karaoke.py.

  python karaoke_gui.py

Okno (pywebview) s HTML rozhraním v gui/index.html. Samotné zpracování běží
jako samostatný proces "karaoke.py ... --progress-json": GUI čte jeho průběh,
dá se kdykoliv zrušit a po skončení se uvolní paměť grafické karty.
"""

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import webview

import karaoke
import sources

HERE = Path(__file__).resolve().parent
SETTINGS_FILE = HERE / "karaoke_gui.json"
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
    "auto_lyrics": True,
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
        self._current = None       # (název písničky, krok) právě zpracovávané
        self._downloading = False
        self._events = queue.Queue()
        self._window = None
        threading.Thread(target=self._pusher, daemon=True).start()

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
            res.append({
                "key": key, "name": s.name, "audio": str(s.audio), "extra": extra,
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
               "--device", st["device"], "--res", st["res"]]
        if st.get("lang"):
            cmd += ["--lang", st["lang"]]
        if opts.get("rerender"):
            cmd.append("--rerender")
        if opts.get("force"):
            cmd.append("--force")

        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        self._proc = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                      creationflags=NO_WINDOW)
        self._current = None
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
            result = {"ok": False, "error": str(ex)}
            log(f"CHYBA: {ex}")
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


def main():
    api = Api()
    window = webview.create_window("Karaoke studio", str(HERE / "gui" / "index.html"), js_api=api,
                                   width=1180, height=860, min_size=(860, 600),
                                   background_color="#120a24")
    api._window = window

    def on_closing():
        api.cancel()

    window.events.closing += on_closing
    webview.start(debug="--debug" in sys.argv)


if __name__ == "__main__":
    main()
