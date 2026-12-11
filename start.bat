@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist runtime\python.exe (
    runtime\python.exe -X utf8 main.py %*
) else if exist .venv\Scripts\python.exe (
    .venv\Scripts\python.exe -X utf8 main.py %*
) else (
    echo 找不到 Python 環境。
    echo 如果是別人給你的打包版，請重新解壓整包，確認有 runtime 資料夾。
    pause
)
rem 正常結束（含「已經開著了」）不停；出錯才停下來讓使用者看到原因
if errorlevel 1 pause
