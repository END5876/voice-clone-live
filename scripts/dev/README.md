# scripts\dev：開發用工具

打包時排除（`package.ps1` 的 `$excludes`）。都不會播放聲音。

| 檔案 | 用途 |
| --- | --- |
| `measure_resources.py` | 量顯存、記憶體、處理器、推論時間；引擎開在 9881／9891，可用 `--rvc-dir` / `--gsv-dir` 指定要測的引擎資料夾（換顯示卡套件時比較前後）。基準數字寫在檔案開頭 |
| `runtime_versions.py` | 用某個 Python 環境執行，列出關鍵套件版本與 torch 支援的顯示卡架構 |
| `ui_fake_server.py` | 介面測試用伺服器：假 RVC、不出聲的播放器、設定引導從頭開始；第二個參數 `full` = 完整版 |
| `打包工具.bat`＋`pack_ui.py`／`pack_ui.html` | 打包的網頁介面（127.0.0.1:8790）：發布更新、本體包（`package.ps1 -Edition rvc`，可選只有本體或本體＋聲音，顯示進度、可取消）、聲音包；上次選的記在 `data\pack_ui.json`。關掉主控台就結束 |
| `make_update.py` | 做一鍵更新的更新檔（打包工具的「做更新檔」就是跑它），說明在最上層 README「發布更新」 |
| `check_package.py` | 實測解壓好的本體包：真的 GPU，把即時變聲、音效板、存成音檔等逐一跑過。**會把測試音播到 VB-Cable** |
| `ui_check_rvc_only.py` | 無頭 Edge 檢查「只有即時變聲」版本的介面（設定引導「聽聽看」、模式切換、快捷鍵、手機寬度），截圖在 `data\ui-check\` |

量測前先確認使用者沒有開著 `start.bat`，也沒有開遊戲（顯存是整張卡的用量差）。
