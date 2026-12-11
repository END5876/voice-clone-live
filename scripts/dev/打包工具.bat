@echo off
rem Packaging tool: web page for updates, the base package and voice packs
cd /d "%~dp0..\.."
if exist runtime\python.exe (set "PY=runtime\python.exe") else (set "PY=.venv\Scripts\python.exe")
"%PY%" -X utf8 scripts\dev\pack_ui.py
if errorlevel 1 pause
