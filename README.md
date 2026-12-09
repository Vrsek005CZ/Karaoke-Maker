# Karaoke Maker 🎤

Udělá z libovolné písničky karaoke video: oddělí zpěv od hudby, načasuje text po
slovech a vyrenderuje video, kde se slova postupně podbarvují.

- **Demucs** oddělí zpěv od hudby
- **WhisperX** přepíše zpěv / načasuje tvůj text po slovech
- **ffmpeg** vyrenderuje video (rozmazaný obal na pozadí, spektrum hudby, úvodní obrazovka)

K tomu grafické rozhraní **Karaoke studio**: stahování z YouTube / Spotify, hledání
textů, editor časování, výběr obalu a nahrávání hotových videí na YouTube.

## Co potřebuješ

- **Windows 10/11**
- **Python 3.12**
- **NVIDIA grafika** (doporučeno – na procesoru to jde taky, jen výrazně pomaleji)
- **ffmpeg** a **Node.js** v PATH:
  ```
  winget install Gyan.FFmpeg
  winget install OpenJS.NodeJS.LTS
  ```
- *(volitelně)* **Google Chrome** – přihlášení k YouTube pro věkově omezená videa

## Instalace

V příkazové řádce ve složce projektu:

```bat
py -3.12 -m venv .venv
.venv\Scripts\activate

:: PyTorch s podporou grafiky (CUDA 12.8) - musí být první
pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu128

:: všechno ostatní
pip install -r requirements.txt
```

Bez NVIDIA grafiky vynech `--index-url ...` (nainstaluje se verze pro procesor).

Při prvním zpracování se stáhnou modely (Demucs, Whisper large-v3, zarovnávací
model pro jazyk) – jednorázově pár GB.

## Spuštění

Dvojklik na **`Karaoke.bat`** (nebo `python karaoke_gui.py`).

### Základní postup

1. **Přidej písničku** – vlož odkaz na YouTube / Spotify (skladba, album, playlist),
   nebo napiš název a vyber z výsledků hledání. Případně „+ Soubory…“ / „+ Složka…“.
2. **Text** – tlačítko *Text* najde text na [LRCLIB](https://lrclib.net) (často i s časy
   řádků), nebo ho vlož ručně. Bez textu se použije přepis z Whisperu (méně přesné).
3. **Spustit vybrané** – separace → časování → video. Hotová videa jsou ve složce `out/`.
4. *(volitelně)* **Časování** – editor, kde jde posouvat slova a řádky, ťukat do rytmu
   a ukotvit začátky řádků (⚓). „Dočasovat automaticky“ pak znovu načasuje text
   jen mezi kotvami – pomůže, když automatika umístí text do intra.
5. *(volitelně)* **Obal** – vyber obal z Deezeru / iTunes / YouTube nebo vlastní obrázek.
6. *(volitelně)* **YouTube** – nahraj video (nebo víc najednou) na svůj kanál.

### Písničky ve složce `in/`

Každá písnička jako podsložka (jména souborů uvnitř nejsou důležitá):

```
in/
  Interpret - Název (ft. Host)/
    pisnicka.mp3        audio (mp3, m4a, wav, flac, ...)
    text.txt            text - jeden řádek = jeden řádek karaoke (volitelné)
    text.lrc            časy řádků (volitelné, stáhne se s textem z LRCLIB)
    obal.jpg            obal alba (volitelné)
```

V textu se `[cokoliv v hranatých závorkách]` ignoruje, `[Verse: Jméno]` obarví řádky
podle interpreta a `(výkřiky)` budou menší. Refrén vypiš tolikrát, kolikrát zazní.

Pracovní soubory (oddělené stopy, časování) jsou v `work/<název>/`.

## Příkazová řádka

Všechno jde i bez GUI:

```bat
python karaoke.py in -o out --lang cs                 :: celá složka
python karaoke.py in -o out --only "Dupat budu"       :: jen vybrané
python karaoke.py in -o out --rerender                :: jen přegenerovat video
python karaoke.py --help                              :: všechny volby
```

## YouTube

- **Věkově omezená videa** – Nastavení → YouTube · stahování → *Chrome – přihlášení ve
  vlastním okně*. Otevře se samostatný profil Chrome jen pro tuhle aplikaci, přihlas se
  k YouTube, okno zavři a dej *Vyzkoušet*.
- **Nahrávání na kanál** – potřebuje vlastní přístup k YouTube Data API
  (`client_secret.json` z Google Cloud Console). Postup krok za krokem je přímo v
  Nastavení → YouTube · nahrávání. Omezení od Googlu: asi 6 videí denně a dokud projekt
  neprojde auditem YouTube API, nahraná videa zůstanou soukromá.

## Když něco nejde

| Problém | Řešení |
| --- | --- |
| Stahování hlásí „Requested format is not available“ | YouTube změnil ochranu: Nastavení → YouTube · stahování → *Aktualizovat* (yt-dlp) a restartuj aplikaci |
| „Video je věkově omezené“ | zapni přihlášení přes Chrome (viz výše), účet musí mít ověřený věk |
| Text je načasovaný špatně / v intru | editor *Časování* → ukotvi začátek řádku (klávesa S) → *Dočasovat automaticky* |
| „Došla denní kvóta YouTube API“ | kvóta se obnovuje v 9:00 našeho času, zbylá videa nahraj přes „Jen nenahrané“ |
| Chybí ffmpeg | `winget install Gyan.FFmpeg` a otevři novou příkazovou řádku |

Osobní soubory (`in/`, `out/`, `work/`, nastavení `karaoke_gui.json`, přihlášení k YouTube)
se do gitu nenahrávají – viz `.gitignore`.
