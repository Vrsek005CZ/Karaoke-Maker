"""
chrome_login.py - přihlášení k YouTube přes Chrome pro stahování věkově omezených videí.

Chrome na Windows od verze 127 šifruje cookies "vázaně na aplikaci", takže je
yt-dlp ani žádný jiný program sám nepřečte. A od verze 136 Chrome nedovolí
ovládat přes DevTools svůj hlavní profil. Proto:

  1. open_login() otevře Chrome s vlastním profilem jen pro Karaoke studio
     (%LOCALAPPDATA%/KaraokeStudio/chrome-profile) - tam se jednou přihlásíš
     k YouTube, potvrdíš věk a okno zavřeš
  2. export_cookies() spustí neviditelný Chrome nad tímhle profilem a přes
     DevTools si od něj nechá cookies vydat (rozšifruje je sám Chrome);
     uloží jen cookies YouTube/Google do youtube_cookies.txt pro yt-dlp

Tvůj normální profil Chrome se nepoužívá ani nečte.
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "KaraokeStudio"
PROFILE = DATA / "chrome-profile"
COOKIE_FILE = DATA / "youtube_cookies.txt"
LOGIN_URL = ("https://accounts.google.com/ServiceLogin?service=youtube&hl=cs"
             "&continue=https%3A%2F%2Fwww.youtube.com%2F")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DOMAINS = ("youtube.com", "google.com")

_last_export = [0.0]


class ChromeError(RuntimeError):
    pass


def find_chrome() -> str:
    cands = [os.path.expandvars(p) for p in (
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
        r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    )]
    try:
        import winreg
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as k:
                    cands.insert(0, winreg.QueryValue(k, None))
            except OSError:
                pass
    except ImportError:
        pass
    for c in cands + [shutil.which("chrome") or ""]:
        if c and Path(c).is_file():
            return c
    raise ChromeError("Google Chrome jsem nenašel.")


def profile_in_use() -> bool:
    """Běží Chrome s naším profilem? (drží zamčený soubor 'lockfile')"""
    lf = PROFILE / "lockfile"
    if not lf.exists():
        return False
    try:
        os.close(os.open(lf, os.O_RDWR))
        return False  # zbyl po spadlém Chromu
    except PermissionError:
        return True
    except OSError:
        return False


def has_profile() -> bool:
    return (PROFILE / "Default").is_dir()


def open_login():
    """Otevře okno Chrome s profilem Karaoke studia na přihlášení k YouTube."""
    chrome = find_chrome()
    PROFILE.mkdir(parents=True, exist_ok=True)
    subprocess.Popen([chrome, f"--user-data-dir={PROFILE}", "--no-first-run",
                      "--no-default-browser-check", "--new-window", LOGIN_URL],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)


def export_cookies(max_age: float = 0.0) -> Path:
    """
    Vytáhne cookies YouTube/Google z profilu do COOKIE_FILE (formát Netscape).
    max_age: nepřetahovat znovu, pokud je soubor mladší (s).
    """
    if max_age and COOKIE_FILE.exists() and time.time() - _last_export[0] < max_age:
        return COOKIE_FILE
    if not has_profile():
        raise ChromeError("V Chrome pro Karaoke studio ještě nejsi přihlášený - "
                          "v Nastavení klikni „Otevřít Chrome pro přihlášení“.")
    if profile_in_use():
        raise ChromeError("Okno Chrome pro přihlášení je ještě otevřené - zavři ho (celé okno) "
                          "a zkus to znovu.")
    import websocket

    chrome = find_chrome()
    port_file = PROFILE / "DevToolsActivePort"
    port_file.unlink(missing_ok=True)
    proc = subprocess.Popen(
        [chrome, "--headless=new", f"--user-data-dir={PROFILE}", "--remote-debugging-port=0",
         "--no-first-run", "--no-default-browser-check", "--disable-extensions", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW)
    try:
        deadline = time.time() + 20
        while not port_file.exists():
            if proc.poll() is not None or time.time() > deadline:
                raise ChromeError("Neviditelný Chrome se nepodařilo spustit "
                                  "(není ještě otevřené okno pro přihlášení?).")
            time.sleep(0.15)
        time.sleep(0.2)
        port, path = port_file.read_text().splitlines()[:2]
        ws = websocket.create_connection(f"ws://127.0.0.1:{port}{path}", timeout=15,
                                         suppress_origin=True)
        try:
            ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == 1:
                    break
            if "error" in msg:
                raise ChromeError(f"Chrome nevydal cookies: {msg['error'].get('message')}")
            cookies = msg["result"]["cookies"]
            try:
                ws.send(json.dumps({"id": 2, "method": "Browser.close"}))
            except Exception:
                pass
        finally:
            ws.close()
    finally:
        try:
            proc.wait(8)
        except subprocess.TimeoutExpired:
            proc.kill()

    keep = [c for c in cookies if c["domain"].lstrip(".").endswith(DOMAINS)]
    lines = ["# Netscape HTTP Cookie File", "# Vytvořeno Karaoke studiem z jeho profilu Chrome", ""]
    for c in keep:
        dom = c["domain"]
        exp = 0 if c.get("session") or c.get("expires", -1) < 0 else int(c["expires"])
        lines.append("\t".join([dom, "TRUE" if dom.startswith(".") else "FALSE", c.get("path") or "/",
                                "TRUE" if c.get("secure") else "FALSE", str(exp),
                                c["name"], c["value"]]))
    DATA.mkdir(parents=True, exist_ok=True)
    COOKIE_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _last_export[0] = time.time()
    return COOKIE_FILE


def forget():
    """Smaže profil Chrome Karaoke studia i vytažené cookies (= odhlášení)."""
    if profile_in_use():
        raise ChromeError("Nejdřív zavři okno Chrome pro přihlášení.")
    COOKIE_FILE.unlink(missing_ok=True)
    shutil.rmtree(PROFILE, ignore_errors=True)
