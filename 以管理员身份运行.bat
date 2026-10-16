@echo off
cd /d "%~dp0"
powershell -NoProfile -Command "Start-Process -FilePath '.venv\Scripts\pythonw.exe' -ArgumentList 'app.py' -WorkingDirectory '%~dp0' -Verb RunAs"
