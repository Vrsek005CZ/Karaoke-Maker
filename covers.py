"""
covers.py - obaly alb: hledání na internetu a nastavení obalu písničky.

Zdroje (veřejná API bez klíče):
  - Deezer   - velké obaly 1000x1000, dobře pokrývá i českou scénu
  - iTunes   - obaly 1000x1000, hlavně světová hudba
  - YouTube  - náhledy videí té písničky (16:9)
Výsledky se seřadí podle shody s interpretem a názvem písničky.

Obal se uloží jako <audio>.jpg vedle písničky; dosavadní obrázky se
přejmenují na *.bak, aby karaoke.py vzal ten nový.
"""

import difflib
import io
import re
import subprocess
from pathlib import Path
from typing import Optional

import requests

from karaoke import IMAGE_EXT, norm_line, parse_title

UA = {"User-Agent": "KaraokeStudio/1.0"}
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _sim(a: str, b: str) -> float:
    a, b = norm_line(a), norm_line(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if f" {a} " in f" {b} " or f" {b} " in f" {a} ":  # celá slova, ne "6 shots" v "16 shots"
        return 0.9
    return difflib.SequenceMatcher(None, a, b).ratio()


_OTHER_VERSION = re.compile(r"(?i)\b(karaoke|live|cover|remix|instrumental|sped up|slowed|reaction|nightcore)\b")


def _get(url, **params):
    try:
        r = requests.get(url, params=params, headers=UA, timeout=15)
        return r.json() if r.ok else {}
    except Exception:
        return {}


def _deezer(artist: str, title: str, query: str) -> list:
    out = []
    data = _get("https://api.deezer.com/search", q=query, limit=15).get("data") or []
    for x in data:
        al = x.get("album") or {}
        if al.get("cover_xl"):
            out.append({"url": al["cover_xl"], "preview": al.get("cover_medium") or al["cover_xl"],
                        "w": 1000, "h": 1000, "source": "Deezer",
                        "label": al.get("title", ""), "artist": (x.get("artist") or {}).get("name", ""),
                        "title": x.get("title", ""), "key": f"dz{al.get('id')}"})
    # málo výsledků -> další alba stejného interpreta
    if artist and len(out) < 6:
        arts = _get("https://api.deezer.com/search/artist", q=artist, limit=3).get("data") or []
        arts = [a for a in arts if _sim(a.get("name", ""), artist) > 0.8][:1]
        for a in arts:
            if a.get("picture_xl"):
                out.append({"url": a["picture_xl"], "preview": a.get("picture_medium") or a["picture_xl"],
                            "w": 1000, "h": 1000, "source": "Deezer", "label": "fotka interpreta",
                            "artist": a["name"], "title": "", "key": f"dza{a['id']}", "weak": True})
            albums = _get(f"https://api.deezer.com/artist/{a['id']}/albums", limit=25).get("data") or []
            for al in albums:
                if al.get("cover_xl"):
                    out.append({"url": al["cover_xl"], "preview": al.get("cover_medium") or al["cover_xl"],
                                "w": 1000, "h": 1000, "source": "Deezer", "label": al.get("title", ""),
                                "artist": a["name"], "title": al.get("title", ""), "key": f"dz{al['id']}",
                                "weak": True})
    return out


def _itunes(query: str) -> list:
    out = []
    for x in _get("https://itunes.apple.com/search", term=query, media="music", entity="song",
                  limit=15, country="CZ").get("results") or []:
        art = x.get("artworkUrl100")
        if art:
            out.append({"url": art.replace("100x100bb", "1000x1000bb"),
                        "preview": art.replace("100x100bb", "300x300bb"), "w": 1000, "h": 1000,
                        "source": "iTunes", "label": x.get("collectionName", ""),
                        "artist": x.get("artistName", ""), "title": x.get("trackName", ""),
                        "key": f"it{x.get('collectionId')}"})
    return out


def _youtube(query: str) -> list:
    try:
        import yt_dlp
        import sources
        with yt_dlp.YoutubeDL(sources._ydl_opts(extract_flat="in_playlist", skip_download=True,
                                                playlistend=6)) as y:
            res = y.extract_info(f"ytsearch6:{query}", download=False)
    except Exception:
        return []
    out = []
    for e in (res or {}).get("entries") or []:
        if not e or not e.get("id"):
            continue
        vid = e["id"]
        out.append({"url": f"https://i.ytimg.com/vi/{vid}/maxresdefault.jpg",
                    "fallback": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                    "preview": f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg", "w": 1280, "h": 720,
                    "source": "YouTube", "label": e.get("title", ""),
                    "artist": e.get("channel") or e.get("uploader") or "", "title": e.get("title", ""),
                    "key": f"yt{vid}"})
    return out


def search_covers(name: str, query: str = "", limit: int = 10) -> list:
    """Nejrelevantnější obaly k písničce 'Interpret - Název'. -> [{url, preview, w, h, source, label}]"""
    artist, title, _ = parse_title(name)
    query = (query or f"{artist} {title}").strip()
    title = re.sub(r"\s*[\(\[].*?[\)\]]", "", title).strip()

    cands = _deezer(artist, title, query) + _itunes(query) + _youtube(query)
    prio = {"Deezer": 0.06, "iTunes": 0.04, "YouTube": 0.0}

    def score(c):
        art = _sim(c["artist"], artist) if artist else 0.6
        if artist and f" {norm_line(artist)} " in f" {norm_line(c['label'])} ":  # interpret v názvu videa
            art = max(art, 0.9)
        s = 0.55 * art + 0.45 * max(_sim(c["title"], title), _sim(c["label"], title) * 0.9)
        if c.get("weak"):
            s -= 0.35
        if _OTHER_VERSION.search(c["label"]) and not _OTHER_VERSION.search(name):
            s -= 0.3
        return s + prio.get(c["source"], 0)

    seen, out = set(), []
    for c in sorted(cands, key=score, reverse=True):
        if c["key"] in seen or c["url"] in seen:
            continue
        seen.update((c["key"], c["url"]))
        out.append({k: c.get(k) for k in ("url", "fallback", "preview", "w", "h", "source", "label")})
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- nastavení obalu

def _load_image(data: bytes):
    from PIL import Image
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        raise ValueError("Soubor není obrázek, který umím přečíst.")
    if min(img.size) < 50:
        raise ValueError("Obrázek je moc malý.")
    return img.convert("RGB")


def download_image(url: str, fallback: Optional[str] = None) -> bytes:
    for u in (url, fallback):
        if not u:
            continue
        try:
            r = requests.get(u, headers=BROWSER_UA, timeout=20)
            if r.ok and len(r.content) > 2000:
                return r.content
        except requests.RequestException:
            pass
    raise ValueError("Obrázek se nepodařilo stáhnout.")


def apply_cover(song, data: bytes) -> Path:
    """Uloží obrázek jako obal písničky (<audio>.jpg) a staré obrázky odsune na *.bak."""
    img = _load_image(data)
    audio: Path = song.audio
    folder_mode = audio.parent.name == song.name
    old = ([f for f in audio.parent.iterdir() if f.is_file() and f.suffix.lower() in IMAGE_EXT]
           if folder_mode else [audio.with_suffix(e) for e in IMAGE_EXT if audio.with_suffix(e).exists()])
    for f in old:
        bak = f.with_name(f.name + ".bak")
        bak.unlink(missing_ok=True)
        f.rename(bak)
    dest = audio.with_suffix(".jpg")
    if max(img.size) > 2000:
        img.thumbnail((2000, 2000))
    img.save(dest, "JPEG", quality=92)
    return dest


def current_cover(song, work: Path) -> Optional[Path]:
    """Současný obal: obrázek u písničky, jinak obrázek vložený v audio souboru."""
    if song.cover is not None and song.cover.exists():
        return song.cover
    cover = work / "cover.png"
    if not cover.exists():
        work.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-y", "-v", "quiet", "-i", str(song.audio), "-map", "0:v:0",
                        "-frames:v", "1", str(cover)], check=False, creationflags=NO_WINDOW)
    return cover if cover.exists() else None


def image_size(path: Path):
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size
    except Exception:
        return (0, 0)
