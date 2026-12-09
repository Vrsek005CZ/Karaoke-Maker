@echo off
rem Spusti graficke rozhrani Karaoke studia (bez okna konzole).
rem Python hleda ve virtualnim prostredi .venv v projektu, pripadne o slozku vys.
set "PY=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%PY%" set "PY=%~dp0..\.venv\Scripts\pythonw.exe"
if not exist "%PY%" (
  echo Nenasel jsem .venv\Scripts\pythonw.exe - nejdriv nainstaluj zavislosti podle README.md
  pause
  exit /b 1
)
start "" "%PY%" "%~dp0karaoke_gui.py"
