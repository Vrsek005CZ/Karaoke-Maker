"""
sources.py - odkud brát písničky a texty.

  - YouTube (a cokoliv dalšího, co umí yt-dlp): stáhne zvuk jako mp3 + náhled jako obal
  - Spotify (skladba / album / playlist): ze Spotify vezme název, interprety, délku
    a obal; samotný zvuk najde na YouTube (Spotify zvuk stáhnout nejde - DRM)
  - obyčejný text (ne odkaz): hledá se na YouTube
  - texty písniček z LRCLIB (lrclib.net) - zdarma, bez klíče, často i s časy řádků

Každá stažená písnička dostane vlastní podsložku ve vstupní složce:
  in/<Interpret - Název>/<Interpret - Název>.mp3 (+ .jpg obal, .txt text, .lrc časy)
"""

import json
import re
import shutil
from pathlib import Path
from typing import Callable, Optional

import requests

from karaoke import AUDIO_EXT, IMAGE_EXT, parse_title

UA = {"User-Agent": "KaraokeGUI/1.0"}
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

Progress = Callable[[Optional[float], str], None]  # (procenta nebo None, zpráva)


def safe_name(s: str) -> str:
    """Název použitelný jako jméno souboru/složky ve Windows."""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", s)
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    return s[:150] or "pisnicka"


def song_name(artists: list, title: str) -> str:
    """'Interpret - Název (ft. Host1, Host2)' - stejný tvar, jaký čte karaoke.parse_title."""
    artists = [a for a in artists if a]
    if not artists:
        return title
    if len(artists) > 1 and not re.search(r"\b(feat|ft)\b\.?", title, re.I):
        title = f"{title} (ft. {', '.join(artists[1:])})"
    return f"{artists[0]} - {title}"


def has_audio(folder: Path) -> bool:
    return folder.is_dir() and any(f.suffix.lower() in AUDIO_EXT for f in folder.iterdir())


# ---------------------------------------------------------------- Spotify

SPOTIFY_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[\w-]+/)?|spotify:)(track|album|playlist)[/:]([A-Za-z0-9]+)")


def is_spotify(url: str) -> bool:
    return bool(SPOTIFY_RE.search(url))


def spotify_tracks(url: str) -> list:
    """
    Skladby ze Spotify odkazu (skladba, album, playlist) bez API klíče - z veřejné
    "embed" stránky. -> [{artists, title, duration (s), cover (url nebo None), uri}]
    """
    m = SPOTIFY_RE.search(url)
    if not m:
        raise ValueError("Tohle není odkaz na Spotify skladbu, album ani playlist.")
    kind, sid = m.groups()
    html = requests.get(f"https://open.spotify.com/embed/{kind}/{sid}",
                        headers=BROWSER_UA, timeout=20).text
    data = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
                     html, re.S)
    if not data:
        raise RuntimeError("Spotify nevrátil informace o skladbě (změnil stránku?).")
    e = json.loads(data.group(1))["props"]["pageProps"]["state"]["data"]["entity"]

    images = (e.get("visualIdentity") or {}).get("image") or e.get("coverArt", {}).get("sources") or []
    cover = max(images, key=lambda i: i.get("maxWidth") or i.get("width") or 0)["url"] if images else None

    if kind == "track":
        return [{"artists": [a["name"] for a in e.get("artists", [])],
                 "title": e.get("title") or e.get("name"),
                 "duration": (e.get("duration") or 0) / 1000, "cover": cover, "uri": e.get("uri")}]
    return [{"artists": [a.strip() for a in (t.get("subtitle") or "").split(",") if a.strip()],
             "title": t.get("title"),
             "duration": (t.get("duration") or 0) / 1000,
             "cover": cover if kind == "album" else None,  # u playlistu se obal dohledá zvlášť
             "uri": t.get("uri")}
            for t in e.get("trackList", []) if t.get("title")]


def spotify_cover(uri: str) -> Optional[str]:
    """Obal jedné skladby (u playlistů ho embed playlistu neobsahuje)."""
    try:
        sid = uri.rsplit(":", 1)[-1]
        return spotify_tracks(f"https://open.spotify.com/track/{sid}")[0]["cover"]
    except Exception:
        return None


# ---------------------------------------------------------------- YouTube

# slova, kvůli kterým nahrávka nejspíš není originál (pokud nejsou i v názvu písničky)
_BAD_WORDS = ["live", "cover", "karaoke", "instrumental", "remix", "sped up", "slowed",
              "reverb", "8d", "nightcore", "bass boosted", "reaction", "tutorial", "acoustic"]


# Přihlášení k YouTube pro věkově omezená videa: cookies z prohlížeče nebo cookies.txt.
# Nastavuje GUI přes set_cookies().
COOKIES = {"browser": "", "file": ""}

BROWSERS = {"firefox": "Firefox", "chrome": "Chrome", "edge": "Edge", "brave": "Brave",
            "opera": "Opera", "vivaldi": "Vivaldi", "chromium": "Chromium"}


CHROME_APP = "chrome_app"  # Chrome s vlastním profilem Karaoke studia (viz chrome_login.py)


def set_cookies(browser: str = "", file: str = ""):
    COOKIES["browser"] = browser if browser in BROWSERS or browser == CHROME_APP else ""
    COOKIES["file"] = file or ""


def _cookie_opts() -> dict:
    if COOKIES["browser"] == CHROME_APP:
        import chrome_login
        # cookies se z profilu vytáhnou čerstvé (nejvýš 2 min staré)
        return {"cookiefile": str(chrome_login.export_cookies(max_age=120))}
    if COOKIES["browser"]:
        return {"cookiesfrombrowser": (COOKIES["browser"], None, None, None)}
    if COOKIES["file"] and Path(COOKIES["file"]).is_file():
        return {"cookiefile": COOKIES["file"]}
    return {}


def _ydl_opts(**extra) -> dict:
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
            "no_color": True, **_cookie_opts()}
    # YouTube dnes potřebuje JavaScript runtime; yt-dlp sám hledá jen deno
    runtimes = {r: {"path": None} for r in ("deno", "node") if shutil.which(r)}
    if runtimes:
        opts["js_runtimes"] = runtimes
    opts.update(extra)
    return opts


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def friendly_error(ex: Exception) -> str:
    """Chybu z yt-dlp přeloží na srozumitelnou hlášku s radou, co dělat."""
    msg = _ANSI_RE.sub("", str(ex)).replace("ERROR: ", "").strip()
    low = msg.lower()
    browser = BROWSERS.get(COOKIES["browser"], COOKIES["browser"])
    if type(ex).__name__ == "ChromeError":
        return msg
    if "confirm your age" in low or "age-restricted" in low or "inappropriate for some users" in low:
        if not (COOKIES["browser"] or COOKIES["file"]):
            return ("Video je věkově omezené - YouTube chce přihlášení. V Nastavení → YouTube "
                    "zapni „Přihlášení pro stahování“ (cookies z prohlížeče, kde jsi přihlášený).")
        return ("Video je věkově omezené a přihlášení nestačí - zkontroluj v Nastavení → YouTube "
                "tlačítkem Vyzkoušet, že je v prohlížeči opravdu přihlášený účet s ověřeným věkem.")
    if "could not copy" in low and "cookie" in low:
        return (f"Nejde přečíst cookies z prohlížeče {browser} - je otevřený a soubor zamyká. "
                f"Zavři ho úplně (i z lišty), nebo použij Firefox či soubor cookies.txt.")
    if "dpapi" in low or "app-bound" in low or "failed to decrypt" in low:
        return (f"Cookies z prohlížeče {browser} jsou zašifrované tak, že je nejde přečíst "
                f"(Chrome/Edge to tak dělají od roku 2024). Použij Firefox nebo soubor cookies.txt.")
    if "sign in to confirm you" in low and "bot" in low:
        return ("YouTube si myslí, že jsi robot - zapni v Nastavení → YouTube přihlášení "
                "pro stahování, nebo to zkus za chvíli znovu.")
    if "requested format is not available" in low or "n challenge solving failed" in low:
        return ("YouTube nevydal žádný formát zvuku - nejspíš změnil ochranu a yt-dlp je potřeba aktualizovat: "
                "uv pip install -U yt-dlp yt-dlp-ejs (ve venv projektu), pak restartuj aplikaci.")
    if "private video" in low:
        return "Video je soukromé."
    if "video unavailable" in low:
        return "Video není dostupné (smazané, nebo blokované ve tvé zemi)."
    return msg


def check_cookies() -> dict:
    """
    Zkusí načíst nastavené cookies a zjistí, jestli obsahují přihlášení k YouTube.
    Hodnoty cookies nikam nevrací. -> {"ok": bool, "msg": str}
    """
    import http.cookiejar

    try:
        if COOKIES["browser"] == CHROME_APP:
            import chrome_login
            jar = http.cookiejar.MozillaCookieJar(str(chrome_login.export_cookies()))
            jar.load(ignore_discard=True, ignore_expires=True)
            src = "Chrome (Karaoke studio)"
        elif COOKIES["browser"]:
            from yt_dlp.cookies import extract_cookies_from_browser
            jar = extract_cookies_from_browser(COOKIES["browser"])
            src = BROWSERS.get(COOKIES["browser"], COOKIES["browser"])
        elif COOKIES["file"]:
            jar = http.cookiejar.MozillaCookieJar(COOKIES["file"])
            jar.load(ignore_discard=True, ignore_expires=True)
            src = Path(COOKIES["file"]).name
        else:
            return {"ok": False, "msg": "Přihlášení není nastavené."}
    except Exception as ex:
        return {"ok": False, "msg": friendly_error(ex)}
    yt = [c for c in jar if c.domain.endswith("youtube.com")]
    if not any(c.name in ("SAPISID", "__Secure-3PSID", "SID") for c in yt):
        if COOKIES["browser"] == CHROME_APP:
            return {"ok": False, "msg": "V Chrome pro Karaoke studio nejsi přihlášený - klikni „Otevřít Chrome "
                                        "pro přihlášení“, přihlas se na YouTube a okno zavři."}
        return {"ok": False, "msg": f"{src}: nejsi přihlášený - přihlas se v tom prohlížeči na youtube.com."}

    # cookies tam jsou, ale jestli přihlášení ještě platí, ví jen YouTube
    try:
        html = requests.get("https://www.youtube.com/", cookies=jar, headers=BROWSER_UA, timeout=20).text
    except requests.RequestException as ex:
        return {"ok": False, "msg": f"Nejde se spojit s YouTube: {ex}"}
    m = re.search(r'"LOGGED_IN"\s*:\s*(true|false)', html)
    if m and m.group(1) == "true":
        return {"ok": True, "msg": f"{src}: přihlášení k YouTube platí ✓ (účet musí mít ověřený věk)"}
    if m:
        if COOKIES["browser"] == CHROME_APP:
            return {"ok": False, "msg": "Přihlášení v Chrome pro Karaoke studio neplatí - klikni „Otevřít Chrome "
                                        "pro přihlášení“, přihlas se znovu a okno zavři."}
        return {"ok": False, "msg": f"{src}: přihlášení je staré a YouTube ho už neuznává. Otevři {src}, "
                                    f"přihlas se znovu na youtube.com (a pusť tam to video, ať potvrdíš věk), "
                                    f"pak to zkus znovu."}
    return {"ok": True, "msg": f"{src}: cookies přihlášení nalezeny (platnost se nepodařilo ověřit)."}


def youtube_results(query: str, n: int = 12) -> list:
    """Výsledky hledání na YouTube pro výběr uživatelem (v pořadí relevance podle YouTube)."""
    import yt_dlp

    with yt_dlp.YoutubeDL(_ydl_opts(extract_flat="in_playlist", skip_download=True)) as y:
        res = y.extract_info(f"ytsearch{n}:{query}", download=False)
    out = []
    for e in (res or {}).get("entries") or []:
        if not e or not e.get("id") or e.get("ie_key", "Youtube") not in ("Youtube", None):
            continue
        title = e.get("title") or ""
        flags = [w for w in _BAD_WORDS if re.search(rf"\b{w}\b", title.lower())
                 and w not in query.lower()]
        out.append({
            "url": e.get("url") or f"https://www.youtube.com/watch?v={e['id']}",
            "id": e["id"], "title": title,
            "channel": e.get("channel") or e.get("uploader") or "",
            "topic": (e.get("channel") or "").endswith(" - Topic"),
            "duration": e.get("duration") or 0, "views": e.get("view_count") or 0,
            "thumb": f"https://i.ytimg.com/vi/{e['id']}/mqdefault.jpg",
            "flags": flags,
        })
    return out


def youtube_search(query: str, duration: float = 0.0, title: str = "") -> str:
    """Najde na YouTube nejpravděpodobnější originální nahrávku. -> URL videa."""
    import yt_dlp

    with yt_dlp.YoutubeDL(_ydl_opts(extract_flat="in_playlist", skip_download=True)) as y:
        res = y.extract_info(f"ytsearch8:{query}", download=False)
    entries = [e for e in (res or {}).get("entries") or [] if e and e.get("id")]
    if not entries:
        raise RuntimeError(f"Na YouTube jsem nic nenašel: {query}")

    def score(e):
        t = (e.get("title") or "").lower()
        ch = e.get("channel") or e.get("uploader") or ""
        s = abs(e["duration"] - duration) if duration and e.get("duration") else 10.0
        s += 40 * sum(bool(re.search(rf"\b{w}\b", t)) and w not in title.lower() for w in _BAD_WORDS)
        if ch.endswith(" - Topic"):  # automaticky nahrané z alba = přesně studiová verze
            s -= 4
        if "audio" in t:
            s -= 1
        return s

    best = min(entries, key=score)
    return best.get("url") or f"https://www.youtube.com/watch?v={best['id']}"


def youtube_name(info: dict) -> str:
    """Název 'Interpret - Písnička' z informací o videu."""
    artists = info.get("artists") or ([info["artist"]] if info.get("artist") else [])
    if info.get("track") and artists:
        return safe_name(song_name(artists, info["track"]))

    t = info.get("title") or "pisnicka"
    t = re.sub(r"\s*[\(\[\{][^\)\]\}]*\b(official|video|audio|lyrics?|visuali[sz]er|clip|hd|hq|4k|"
               r"remaster(ed)?|prod|m/?v)\b[^\)\]\}]*[\)\]\}]", "", t, flags=re.I)
    t = re.sub(r"\s*[|｜].*$", "", t)
    t = re.sub(r"\s+(official\s+(music\s+)?video|official\s+audio|lyric\s+video)\b.*$", "", t,
               flags=re.I)
    t = re.sub(r"\s+[-–—]\s+", " - ", t, count=1)
    if " - " not in t:
        ch = info.get("channel") or info.get("uploader") or ""
        ch = re.sub(r"(\s*-\s*Topic|VEVO|\s+Official)$", "", ch, flags=re.I).strip()
        if ch:
            t = f"{ch} - {t}"
    return safe_name(t)


def _download_audio(info: dict, y, folder: Path, base: str, thumbnail: bool):
    """Stáhne už načtené video jako mp3 (+ náhled jako .jpg) do folder/base.*"""
    folder.mkdir(parents=True, exist_ok=True)
    y.params["outtmpl"] = {"default": str(folder / (base.replace("%", "%%") + ".%(ext)s"))}
    y.params["writethumbnail"] = thumbnail
    y.process_ie_result(info, download=True)


def _download_cover(url: str, dest: Path):
    try:
        r = requests.get(url, headers=BROWSER_UA, timeout=20)
        r.raise_for_status()
        dest.write_bytes(r.content)
    except Exception:
        pass


def _make_ydl(progress: Progress, scale):
    """YoutubeDL, který hlásí průběh stahování. scale(pct) -> celkové procento."""
    import yt_dlp

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                progress(scale(d.get("downloaded_bytes", 0) / total * 90), "stahuju zvuk...")
        elif d.get("status") == "finished":
            progress(scale(92), "převádím na mp3...")

    return yt_dlp.YoutubeDL(_ydl_opts(
        format="bestaudio/best",
        progress_hooks=[hook],
        postprocessors=[
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"},
            {"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
        ],
    ))


# ---------------------------------------------------------------- stahování

def download(url: str, in_dir: Path, progress: Progress, log: Callable[[str], None]) -> list:
    """
    Stáhne písničku/písničky z odkazu (YouTube, Spotify, ...) nebo podle názvu.
    -> [(složka písničky, {"artist", "title", "duration"})]
    """
    url = url.strip()
    in_dir.mkdir(parents=True, exist_ok=True)
    out = []

    if is_spotify(url):
        progress(None, "načítám informace ze Spotify...")
        tracks = spotify_tracks(url)
        log(f"Spotify: {len(tracks)} skladeb")
        for k, tr in enumerate(tracks):
            def scale(p, k=k):
                return (k + p / 100) / len(tracks) * 100

            name = safe_name(song_name(tr["artists"], tr["title"]))
            folder = in_dir / name
            meta = {"artist": tr["artists"][0] if tr["artists"] else "",
                    "title": tr["title"], "duration": tr["duration"]}
            if has_audio(folder):
                log(f"{name}: už je stažená, přeskakuju")
                out.append((folder, meta))
                continue
            progress(scale(0), f"{k + 1}/{len(tracks)}: hledám na YouTube - {name}")
            # do hledání bez "- Remastered 2011" a podobných dovětků
            clean = re.sub(r"\s+-\s+.*$", "", tr["title"])
            query = f"{' '.join(tr['artists'][:2])} {clean}"
            try:
                video = youtube_search(query, tr["duration"], tr["title"])
                with _make_ydl(lambda p, m: progress(p, f"{k + 1}/{len(tracks)}: {m}"), scale) as y:
                    info = y.extract_info(video, download=False)
                    cover = tr["cover"] or spotify_cover(tr.get("uri") or "")
                    _download_audio(info, y, folder, name, thumbnail=cover is None)
                if cover:
                    _download_cover(cover, folder / f"{name}.jpg")
                log(f"{name}: staženo ({info.get('title')})")
                out.append((folder, meta))
            except Exception as ex:
                log(f"{name}: CHYBA - {friendly_error(ex)}")
        progress(100, "hotovo")
        return out

    # YouTube a cokoliv dalšího, co zná yt-dlp; text bez odkazu = hledání na YouTube
    if not re.match(r"(?i)https?://", url):
        progress(None, f"hledám na YouTube: {url}")
        url = youtube_search(url, 0.0, url)
    progress(None, "načítám informace o videu...")
    with _make_ydl(progress, lambda p: p) as y:
        info = y.extract_info(url, download=False)
        if info.get("_type") == "playlist":
            raise RuntimeError("Odkaz je playlist - vlož odkaz na jedno video.")
        name = youtube_name(info)
        folder = in_dir / name
        meta = {"artist": parse_title(name)[0], "title": parse_title(name)[1],
                "duration": info.get("duration") or 0}
        if has_audio(folder):
            log(f"{name}: už je stažená, přeskakuju")
            return [(folder, meta)]
        progress(0, f"stahuju: {name}")
        _download_audio(info, y, folder, name, thumbnail=True)
    log(f"{name}: staženo")
    progress(100, "hotovo")
    return [(folder, meta)]


# ---------------------------------------------------------------- texty (LRCLIB)

LRCLIB = "https://lrclib.net/api"


def _lrclib_item(x: dict) -> dict:
    synced = x.get("syncedLyrics") or ""
    plain = x.get("plainLyrics") or re.sub(r"(?m)^\s*\[[^\]]*\]\s*", "", synced)
    return {"id": x.get("id"), "artist": x.get("artistName") or "", "title": x.get("trackName") or "",
            "album": x.get("albumName") or "", "duration": x.get("duration") or 0,
            "instrumental": bool(x.get("instrumental")), "plain": plain.strip(), "lrc": synced.strip()}


def search_lyrics(query: str = "", artist: str = "", title: str = "") -> list:
    """Hledá text na LRCLIB. Výsledky se synchronizovaným textem (.lrc) jsou první."""
    found = []
    try:
        if artist and title:
            found = requests.get(f"{LRCLIB}/search", params={"artist_name": artist, "track_name": title},
                                 headers=UA, timeout=20).json()
        if not found and (query or title):
            found = requests.get(f"{LRCLIB}/search", params={"q": query or f"{artist} {title}"},
                                 headers=UA, timeout=20).json()
    except requests.RequestException as ex:
        raise RuntimeError(f"LRCLIB nejde načíst: {ex}")
    items = [_lrclib_item(x) for x in found if isinstance(x, dict)]
    items = [x for x in items if x["plain"] or x["instrumental"]]
    items.sort(key=lambda x: not x["lrc"])
    return items[:25]


def find_lyrics_exact(artist: str, title: str, duration: float) -> Optional[dict]:
    """Přesná shoda (interpret, název, délka ±2 s) - pro automatické dohledání po stažení."""
    if not (artist and title and duration):
        return None
    try:
        r = requests.get(f"{LRCLIB}/get", params={"artist_name": artist, "track_name": title,
                                                  "duration": round(duration)},
                         headers=UA, timeout=20)
        if r.status_code != 200:
            return None
        item = _lrclib_item(r.json())
        return item if item["plain"] and not item["instrumental"] else None
    except Exception:
        return None


def lyrics_paths(audio: Path, txt: Optional[Path], lrc: Optional[Path]):
    """Kam uložit text a časy: existující soubory, jinak vedle audia se stejným jménem."""
    return txt or audio.with_suffix(".txt"), lrc or audio.with_suffix(".lrc")


def save_lyrics(audio: Path, txt: Optional[Path], lrc: Optional[Path], text: str,
                lrc_text: Optional[str]):
    """
    Uloží text do .txt a časy řádků do .lrc. Bez lrc_text se případný starý .lrc
    přejmenuje na .lrc.bak (aby se jeho časy už nepoužily).
    """
    txt_path, lrc_path = lyrics_paths(audio, txt, lrc)
    text = text.replace("\r\n", "\n").strip() + "\n"
    if not txt_path.exists() or txt_path.read_text(encoding="utf-8", errors="replace") != text:
        txt_path.write_text(text, encoding="utf-8")
    if lrc_text:
        lrc_text = lrc_text.replace("\r\n", "\n").strip() + "\n"
        if not lrc_path.exists() or lrc_path.read_text(encoding="utf-8", errors="replace") != lrc_text:
            lrc_path.write_text(lrc_text, encoding="utf-8")
    elif lrc_path.exists():
        bak = lrc_path.with_suffix(".lrc.bak")
        bak.unlink(missing_ok=True)
        lrc_path.rename(bak)
    return txt_path

