@echo off
rem Spustí grafické rozhraní karaoke (bez okna konzole).
start "" "%~dp0..\.venv\Scripts\pythonw.exe" "%~dp0karaoke_gui.py"
