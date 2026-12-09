"""
youtube.py - nahrávání hotových karaoke videí na propojený YouTube kanál.

Používá oficiální YouTube Data API v3 s přihlášením OAuth 2.0. Potřebuje
vlastní "OAuth klienta" (soubor client_secret.json) z Google Cloud Console -
postup je v Nastavení GUI. Přihlášení proběhne ve tvém normálním prohlížeči,
aplikace si uloží jen token (youtube_token.json), heslo nikdy nevidí.

Omezení od Googlu:
  - videa nahraná přes API z neověřeného projektu (nezkontrolovaného auditem
    YouTube API Services) se zamknou jako soukromá
  - kvóta 10 000 jednotek denně, jedno nahrání stojí 1 600 -> ~6 videí za den
  - dokud je aplikace v Cloud Console ve stavu "Testing", přihlášení vyprší
    po 7 dnech (pomůže přepnout na "In production")
"""

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
CLIENT_FILE = HERE / "youtube_client.json"
TOKEN_FILE = HERE / "youtube_token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PRIVACY = ("private", "unlisted", "public")


class YouTubeError(RuntimeError):
    pass


# ---------------------------------------------------------------- přihlášení

def set_client_file(src: str) -> str:
    """Zkontroluje a zkopíruje client_secret.json (typ Desktop app) k aplikaci."""
    try:
        data = json.loads(Path(src).read_text(encoding="utf-8"))
    except Exception:
        raise YouTubeError("Soubor není platný JSON.")
    if "installed" not in data:
        kind = next(iter(data), "?")
        raise YouTubeError(f"Tohle je OAuth klient typu „{kind}“ - potřebuješ typ „Desktop app“.")
    CLIENT_FILE.write_text(json.dumps(data), encoding="utf-8")
    return data["installed"].get("project_id", "")


def has_client() -> bool:
    return CLIENT_FILE.exists()


def _save(creds):
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")


def credentials(required: bool = True):
    """Uložené přihlášení (případně obnovené). Bez přihlášení None, nebo výjimka."""
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not TOKEN_FILE.exists():
        if required:
            raise YouTubeError("YouTube kanál není připojený (Nastavení → YouTube).")
        return None
    creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if not creds.valid:
        try:
            if not creds.refresh_token:
                raise RefreshError("bez refresh tokenu")
            creds.refresh(Request())
            _save(creds)
        except RefreshError:
            raise YouTubeError("Přihlášení k YouTube vypršelo - v Nastavení → YouTube připoj kanál znovu. "
                               "(Aby to nebylo každý týden, přepni aplikaci v Google Cloud na „In production“.)")
    return creds


_login_lock = threading.Lock()


def connect(timeout: int = 300):
    """Otevře přihlášení Googlu v prohlížeči a počká na souhlas. -> info o kanálu"""
    from google_auth_oauthlib.flow import InstalledAppFlow

    if not has_client():
        raise YouTubeError("Nejdřív vyber soubor client_secret.json.")
    if not _login_lock.acquire(blocking=False):
        raise YouTubeError("Přihlašování už probíhá - dokonči ho v prohlížeči.")
    try:
        flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_FILE), SCOPES)
        creds = flow.run_local_server(
            host="localhost", port=0, open_browser=True, timeout_seconds=timeout,
            prompt="consent", access_type="offline",
            authorization_prompt_message="",
            success_message="Hotovo - kanál je připojený. Tohle okno můžeš zavřít a vrátit se do Karaoke studia.")
    except Exception as ex:
        if "timed out" in str(ex).lower() or isinstance(ex, AttributeError):
            raise YouTubeError("Přihlášení nebylo dokončeno včas.")
        raise YouTubeError(f"Přihlášení se nepovedlo: {ex}")
    finally:
        _login_lock.release()
    _save(creds)
    return channel_info()


def disconnect():
    """Zruší oprávnění u Googlu a smaže uložený token."""
    if TOKEN_FILE.exists():
        try:
            import requests
            creds = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
            tok = creds.get("refresh_token") or creds.get("token")
            if tok:
                requests.post("https://oauth2.googleapis.com/revoke", params={"token": tok}, timeout=10)
        except Exception:
            pass
        TOKEN_FILE.unlink(missing_ok=True)


def _service(creds):
    from googleapiclient.discovery import build
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def channel_info() -> Optional[dict]:
    """-> {"id", "title", "url"} připojeného kanálu, nebo None."""
    creds = credentials(required=False)
    if creds is None:
        return None
    try:
        res = _service(creds).channels().list(part="snippet", mine=True).execute()
    except Exception as ex:
        raise YouTubeError(_api_error(ex))
    items = res.get("items") or []
    if not items:
        raise YouTubeError("Účet nemá YouTube kanál - založ si ho na youtube.com.")
    ch = items[0]
    return {"id": ch["id"], "title": ch["snippet"]["title"],
            "url": f"https://www.youtube.com/channel/{ch['id']}"}


class QuotaError(YouTubeError):
    """Došla denní kvóta API - další nahrávání dnes nemá smysl zkoušet."""


QUOTA_REASONS = ("quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded")


def _error_reason(ex) -> str:
    try:
        from googleapiclient.errors import HttpError
        if isinstance(ex, HttpError):
            err = json.loads(ex.content.decode("utf-8"))["error"]
            return (err.get("errors") or [{}])[0].get("reason", "") or err.get("status", "")
    except Exception:
        pass
    return ""


def _api_error(ex) -> str:
    """Chyba z Google API -> česky."""
    try:
        from googleapiclient.errors import HttpError
        if isinstance(ex, HttpError):
            reason = _error_reason(ex)
            try:
                text = json.loads(ex.content.decode("utf-8"))["error"].get("message", "")
            except Exception:
                text = str(ex)
            if reason in ("quotaExceeded", "dailyLimitExceeded"):
                return "Došla denní kvóta YouTube API (asi 6 videí za den) - zkus to zítra."
            if reason == "uploadLimitExceeded":
                return "Kanál dosáhl limitu nahrávání - zkus to později."
            if reason in ("accessNotConfigured", "SERVICE_DISABLED"):
                return "V Google Cloud projektu není zapnuté „YouTube Data API v3“."
            if reason == "youtubeSignupRequired":
                return "Účet nemá YouTube kanál - založ si ho na youtube.com."
            if reason in ("forbidden", "insufficientPermissions"):
                return f"YouTube odmítl požadavek (chybí oprávnění): {text}"
            return f"YouTube: {text or reason}"
    except ImportError:
        pass
    return str(ex)


# ---------------------------------------------------------------- nahrávání

def default_meta(name: str, lyrics: str = "", lang: str = "") -> dict:
    """Výchozí název, popis a štítky videa podle 'Interpret - Písnička (ft. ...)'."""
    from karaoke import parse_title

    artist, song, feat = parse_title(name)
    full = (f"{artist} - " if artist else "") + song + (f" (ft. {feat})" if feat else "")
    title = f"{full} (Karaoke)"
    desc = f"Karaoke verze písničky {full}.\nZpívej s námi! 🎤"
    if lyrics.strip():
        desc += "\n\nText:\n" + lyrics.strip()
    tags = [t for t in ["karaoke", artist, song, f"{artist} {song} karaoke" if artist else "",
                        "instrumental", "lyrics", "text"] if t]
    return {"title": title[:100], "description": desc[:4900], "tags": tags,
            "privacy": "private", "lang": lang}


def _clean_meta(meta: dict) -> dict:
    title = (meta.get("title") or "").replace("<", "").replace(">", "").strip()[:100]
    if not title:
        raise YouTubeError("Video musí mít název.")
    desc = (meta.get("description") or "").replace("<", "‹").replace(">", "›")
    while len(desc.encode("utf-8")) > 4900:
        desc = desc[:-100]
    tags, total = [], 0
    for t in meta.get("tags") or []:
        t = str(t).replace("<", "").replace(">", "").replace(",", " ").strip()
        if t and total + len(t) + 2 <= 480:
            tags.append(t)
            total += len(t) + 2
    privacy = meta.get("privacy") if meta.get("privacy") in PRIVACY else "private"
    return {"title": title, "description": desc, "tags": tags, "privacy": privacy,
            "lang": meta.get("lang") or ""}


def make_thumbnail(video: Path, out: Path, at: float = 2.0) -> Optional[Path]:
    """Snímek z úvodu videa (obal + název) jako miniatura 1280x720 JPG."""
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(video),
                        "-frames:v", "1", "-vf", "scale=1280:720", "-q:v", "3", str(out)],
                       check=True, timeout=60, creationflags=NO_WINDOW)
        return out if out.exists() and out.stat().st_size < 2_000_000 else None
    except Exception:
        return None


def upload(video: Path, meta: dict, progress: Callable[[float, str], None],
           cancel: threading.Event, thumbnail: Optional[Path] = None) -> dict:
    """
    Nahraje video (po částech, s průběhem). -> {"id", "url", "privacy", "warning"}
    Zrušení přes cancel.set() mezi částmi.
    """
    from googleapiclient.http import MediaFileUpload

    meta = _clean_meta(meta)
    creds = credentials()
    yt = _service(creds)
    snippet = {"title": meta["title"], "description": meta["description"], "tags": meta["tags"],
               "categoryId": "10"}  # 10 = Hudba
    if meta["lang"]:
        snippet["defaultLanguage"] = snippet["defaultAudioLanguage"] = meta["lang"]
    body = {"snippet": snippet,
            "status": {"privacyStatus": meta["privacy"], "selfDeclaredMadeForKids": False,
                       "embeddable": True}}
    media = MediaFileUpload(str(video), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media, notifySubscribers=False)

    progress(0, "nahrávám video...")
    resp, retries = None, 0
    while resp is None:
        if cancel.is_set():
            raise YouTubeError("Nahrávání zrušeno.")
        try:
            status, resp = req.next_chunk()
            retries = 0
            if status:
                progress(status.progress() * 100, "nahrávám video...")
        except Exception as ex:
            from googleapiclient.errors import HttpError
            transient = (isinstance(ex, HttpError) and ex.resp.status in (500, 502, 503, 504)) or \
                isinstance(ex, (ConnectionError, TimeoutError, OSError))
            if transient and retries < 5:
                retries += 1
                progress(-1, f"výpadek spojení, zkouším znovu ({retries}/5)...")
                time.sleep(2 ** retries)
                continue
            if _error_reason(ex) in QUOTA_REASONS:
                raise QuotaError(_api_error(ex))
            raise YouTubeError(_api_error(ex))

    vid = resp["id"]
    result = {"id": vid, "url": f"https://youtu.be/{vid}", "privacy": meta["privacy"], "warning": ""}

    if thumbnail is not None and thumbnail.exists():
        progress(100, "nastavuju miniaturu...")
        try:
            yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(thumbnail), mimetype="image/jpeg")).execute()
        except Exception as ex:
            result["warning"] = ("Miniaturu se nepodařilo nastavit (vlastní miniatury jdou jen na "
                                 "ověřeném kanálu - youtube.com/verify). " + _api_error(ex))
    progress(100, "hotovo")
    return result
