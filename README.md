# voice-clone-live

換成別的聲音在 Discord 講話，兩種模式在網頁介面上一鍵切換：

| 模式 | 流程 | 特色 |
| --- | --- | --- |
| **語音克隆** | 你講話 → Whisper 轉文字 →（AI 整理句子）→ GPT-SoVITS 用選定的聲音唸出來 | 可選擇用 AI 把口語整理通順；放開後約 0.2–0.4 秒出聲，你的情緒、笑聲不會傳過去 |
| **即時變聲** | 你講話 → RVC 只換音色 | 邊講邊變、保留語氣；講話方式還是你自己的 |

兩種模式都輸出到 VB-Cable 虛擬麥克風，Discord 選它當輸入裝置。全部在本機跑。

```
                       ┌─ 語音克隆：斷句 → Whisper → [整理] → GPT-SoVITS(:9880) ─┐
麥克風 → voice-clone-live ┤                                                           ├→ VB-Cable → Discord
                       └─ 即時變聲：RVC 橋接伺服器(:9890) ─────────────────────────┘
                          網頁介面 http://127.0.0.1:8765
```

給使用者的說明在 [使用說明.txt](使用說明.txt)，聲音包怎麼做在 [docs/聲音包格式.md](docs/聲音包格式.md)。這份是給維護、打包的人看的。

## 資料夾

整個專案自給自足，所有東西都在這個資料夾裡，整包搬到別台電腦（純英文路徑）就能用：

| 路徑 | 內容 | 怎麼產生 |
| --- | --- | --- |
| `runtime\` | 主程式的可攜 Python 3.12（約 2 GB） | `scripts\build_runtime.ps1` |
| `engines\gpt-sovits\` | GPT-SoVITS v2Pro 推論需要的部分，含自己的 `runtime\`（約 8 GB） | `scripts\copy_engines.ps1` |
| `engines\rvc\` | RVC 推論需要的部分，含自己的 `runtime\`（約 7 GB） | `scripts\copy_engines.ps1` |
| `engines\yt-dlp\` | 音效板「從網址新增」用的 `yt-dlp.exe`＋`deno.exe`（YouTube 要 JS 執行環境，約 130 MB） | `scripts\get_ytdlp.ps1` |
| `models\whisper\` | Whisper large-v3-turbo（1.6 GB） | 第一次切到語音克隆時自動下載 |
| `voices\` | 聲音，一個聲音一個資料夾，可以隨時增減 | 介面匯入或直接放 |
| `data\` | 介面調過的音高（`overrides.json`）、裝置與設定引導完成與否（`prefs.json`）、回收區（`trash\`，留 7 天） | 程式自動 |
| `logs\` | `gpt-sovits.log`、`rvc.log`、`latency.csv` | 程式自動 |
| `.venv\` | 開發用的 venv（不會打包） | 見下方 |

三個 Python 環境刻意分開：主程式、GPT-SoVITS、RVC 的套件版本互相衝突（RVC 要 fairseq、faiss，兩個引擎用 CUDA 11.8 的 torch，Whisper 要 CUDA 12 的 cuBLAS）。

`start.bat` 優先用 `runtime\`，沒有才用 `.venv\`。主程式啟動後，GPT-SoVITS 和 RVC 會在第一次用到時自動啟動，主程式結束時一起關掉（Windows Job Object，直接關視窗也一樣）。已經有一份在跑時再執行 `start.bat`，只會打開原本那份的網頁就結束。

第一次打開（`data\prefs.json` 沒有 `setup_done: true`）時，介面是「設定引導」：VB-CABLE 測試 → 麥克風收音 → Discord 兩項設定 → 用選的聲音試唸一句（播到使用者選的裝置，不送 Discord）→ 建立桌面捷徑（指向 `start.bat`、視窗最小化）。每一步都可以略過；設定卡片最下面可以重新跑一次。

## 從頭建立

需要 Windows 10/11、NVIDIA 顯卡、[VB-Cable](https://vb-audio.com/Cable/)，以及官方的 GPT-SoVITS v2Pro 和 RVC WebUI Windows 整合包（只用來複製，不用一直留著）。

```bat
REM 1. 從整合包複製推論需要的部分到 engines\（可以重複執行，只複製有變動的）
powershell -ExecutionPolicy Bypass -File scripts\copy_engines.ps1 -GptSovits D:\Apps\GPT-SoVITS-v2pro-20250604 -Rvc D:\Apps\RVC

REM 1b. 音效板「從網址新增」用的 yt-dlp 和 deno（從 GitHub 下載最新版到 engines\yt-dlp）
powershell -ExecutionPolicy Bypass -File scripts\get_ytdlp.ps1

REM 2. 主程式的可攜 Python
powershell -ExecutionPolicy Bypass -File scripts\build_runtime.ps1

REM 3. 執行一次 start.bat，切到語音克隆，讓 Whisper 模型下載到 models\whisper
start.bat
```

開發用的 venv（跑測試需要 GPU 版 torch 以外的東西都一樣）：

```bat
py -3.12 -m venv .venv
.venv\Scripts\pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu124
.venv\Scripts\pip install -r requirements.txt pytest librosa
```

## 打包分享

```bat
powershell -ExecutionPolicy Bypass -File scripts\package.ps1                      :: 包含 voices\ 所有聲音
powershell -ExecutionPolicy Bypass -File scripts\package.ps1 -Voices alice,bob  :: 只包這幾位
```

輸出在 `dist\voice-clone-live-日期.7z`。用 Windows 內建的 `tar` 產生，對方用 Windows 11 的檔案總管或 7-Zip 解壓。不會打包 `.venv`、`data`、`logs`、`tests`。

之後只想分享新的聲音，不用重新打包整個程式：介面上「⋯」→「匯出」，把 zip 傳給對方，拖進網頁就好。

## 新增聲音

詳見 [docs/聲音包格式.md](docs/聲音包格式.md)。重點：

- 打包版只附 GPT-SoVITS v2Pro 的底模，只支援 v2 / v2Pro / v2ProPlus 訓練的權重。
- RVC 用 `added_*.index`，`trained_*.index` 不能用。
- 快捷鍵不用自己配：沒寫或跟別人撞到的聲音，程式會自動往後配（F1–F12 → Ctrl+F1–F12 → Ctrl+Shift+F… → Alt+F…），存在 `data\overrides.json`。使用者也可以在「設定 → 快捷鍵」改（全域的存在 `data\prefs.json`）。
- 程式執行中直接改 `voices\` 也可以，大約 3 秒內生效（連續兩次掃描內容不變才套用，避免讀到複製到一半的檔案）。

## 即時變聲調校

| 現象 | 調整 |
| --- | --- |
| 聲音斷斷續續、每塊推論的數字變紅 | 區塊長度調大（0.3–0.4）、音高偵測改 pm、`config.yaml` 的 `rvc.extra_time` 調小（例如 1.5） |
| 延遲太高 | 區塊長度調小，直到推論快要追上區塊長度 |
| 男聲變女聲 | 音高約 +12；女變男約 −12 |
| 咬字糊 | 索引比例調低 |
| 不夠像 | 索引比例調高、素材多一點重新訓練 |
| 不講話時有怪聲、鍵盤聲被變聲 | 靜音門檻調高（例如 −45 dB） |

目前附的 RVC 是 1006 版（`tools/rvc_for_realtime.py`），沒有 fcpe，介面會自動停用這個選項。RTX 4070 Super 上每塊（0.25 秒）推論約 80 ms。

## 語音克隆調校

```bat
REM 不開介面，單獨測 TTS / 整條流程（GPT-SoVITS 要先開著：scripts\start_tts_server.bat）
runtime\python.exe scripts\offline_test.py --text "今天晚上要不要打牌" --voice alice --out out.wav
runtime\python.exe scripts\bench_latency.py --in my_voice.wav -n 10
```

每句的耗時記在 `logs\latency.csv`。

| 現象 | 調整 |
| --- | --- |
| 出聲太慢 | 首塊大小調小（8–12）、`stt.model` 換 `small` |
| 合成斷斷續續、有接縫 | 首塊大小調大，或串流模式改 2 |
| 顯存不夠 | `stt.compute_type: int8_float16` |
| 遊戲名、專有名詞辨識錯 | 加進 `stt.initial_prompt` |
| 一直出現「字幕」「謝謝觀看」這類怪句 | 加進 `stt.hallucination_blacklist` |
| 唸得怪、咬字跑掉 | 檢查那個聲音的 `ref.txt` 跟 `ref.wav` 是否一字不差 |

AI 整理句子（本地 LLM 修同音錯字、刪贅詞與重複，不改意思、不模仿講話方式）：安裝 [Ollama](https://ollama.com)、`ollama pull qwen2.5:7b-instruct`，在介面打開或按 F12；`config.yaml` 的 `rewrite.enabled` 只決定預設開關。語言跟著介面上的「語言」。超過 `rewrite.timeout_s` 沒回應就用原句。

## 實測（RTX 4070 Super，2026-12）

| 項目 | 數字 |
| --- | --- |
| 語音克隆：放開到出聲（熱機後） | 0.17–0.39 秒；換聲音後第一句多約 1 秒（載入權重） |
| 即時變聲：每 0.25 秒區塊推論 | 約 80 ms；換聲音約 1 秒 |
| 顯存（Whisper + GPT-SoVITS + RVC 都載入） | 約 3.6 GB |
| 第一次啟動 | GPT-SoVITS 約 20 秒、RVC 約 10 秒 |

## 測試

不需要 GPU 和麥克風：

```bat
.venv\Scripts\python -m pytest -q tests -W error::pytest.PytestUnhandledThreadExceptionWarning
```

## 注意

只在聲音本人知道並同意的情況下使用，而且只在你們的群組裡玩。分享聲音包前確認本人同意，不要上傳到公開的地方，也不要拿去對群組外的人冒充他們。
