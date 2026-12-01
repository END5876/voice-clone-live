@echo off
chcp 65001 >nul
REM 手動啟動 RVC 橋接伺服器（127.0.0.1:9890），除錯用。平常 start.bat 會自動啟動，不需要執行這個。
REM 用專案裡 engines\rvc；要用別的 RVC WebUI 資料夾就改下一行（路徑不能有中文）。
set "RVC_DIR=%~dp0..\engines\rvc"

set "BRIDGE=%~dp0..\rvc_bridge\rvc_server.py"
set "PATH=%RVC_DIR%\runtime;%PATH%"
if exist "%RVC_DIR%\runtime\python.exe" (
    "%RVC_DIR%\runtime\python.exe" -I -X utf8 "%BRIDGE%" --rvc-dir "%RVC_DIR%"
) else (
    echo 找不到 %RVC_DIR%\runtime\python.exe
)
pause
