@echo off
chcp 65001 >nul
REM 手動啟動 GPT-SoVITS（127.0.0.1:9880），除錯用。平常 start.bat 會自動啟動，不需要執行這個。
REM 用專案裡 engines\gpt-sovits；要用別的 GPT-SoVITS 資料夾就改下一行。
set "GPT_SOVITS_DIR=%~dp0..\engines\gpt-sovits"

cd /d "%GPT_SOVITS_DIR%"
if exist runtime\python.exe (
    runtime\python.exe -I -X utf8 api_v2.py -a 127.0.0.1 -p 9880 -c GPT_SoVITS/configs/tts_infer.yaml
) else (
    echo 找不到 %GPT_SOVITS_DIR%\runtime\python.exe
)
pause
