@echo off
rem Packaging tool: pick voices in a web page, then run scripts\package.ps1 -Edition rvc
cd /d "%~dp0..\.."
if exist runtime\python.exe (set "PY=runtime\python.exe") else (set "PY=.venv\Scripts\python.exe")
"%PY%" -X utf8 scripts\dev\pack_ui.py
if errorlevel 1 pause
