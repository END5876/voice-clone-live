# voice-clone-live（變聲裊器）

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
| `engines\ffmpeg\` | `ffmpeg.exe`（LGPL 版，約 130 MB） | `scripts\get_ffmpeg.ps1` |
| `engines\yt-dlp\` | 音效板「從網址新增」用的 `yt-dlp.exe`＋`deno.exe`（YouTube 要 JS 執行環境，約 130 MB） | `scripts\get_ytdlp.ps1` |
| `models\whisper\` | Whisper large-v3-turbo（1.6 GB） | 第一次切到語音克隆時自動下載 |
| `voices\` | 聲音，一個聲音一個資料夾，可以隨時增減 | 介面匯入或直接放 |
| `data\` | 介面調過的音高（`overrides.json`）、裝置與設定引導完成與否（`prefs.json`）、回收區（`trash\`，留 7 天） | 程式自動 |
| `logs\` | `gpt-sovits.log`、`rvc.log`、`latency.csv` | 程式自動 |
| `.venv\` | 開發用的 venv（不會打包） | 見下方 |

三個 Python 環境刻意分開：主程式、GPT-SoVITS、RVC 的套件版本互相衝突（RVC 要 fairseq、faiss，兩個引擎用 CUDA 12.8 的 torch 但版本不同，Whisper 要 CUDA 12 的 cuBLAS）。

使用者雙擊最上層的 **`變聲裊器.exe`**（`launcher\launcher.cs`，`scripts\build_launcher.ps1` 用 Windows 內建的 .NET Framework `csc.exe` 編譯，圖示是 `assets\app.ico`；`/*.exe` 不進版控，打包時自動重新建置）：它用 `runtime\pythonw.exe`（沒有才用 `.venv`）執行 `main.py` 就結束，沒有主控台。之後由 `app\desktop.py` 接手：

- 輸出寫進 `logs\app.log`（上一次的留成 `app.prev.log`）；當掉、路徑有中文、連接埠被佔用時跳 Windows 對話框。
- 介面開在 **Edge 應用程式模式**（`--app`，沒有網址列、工作列有自己的圖示），用獨立的設定檔 `data\webview`，加了 `--disable-extensions` 等參數（不加的話 Edge 會自己裝擴充功能，設定檔長到 400 MB，加了約 20 MB）。找不到 Edge 才用預設瀏覽器。視窗用標題（＝網頁 `<title>`「變聲裊器」＋類別 `Chrome_WidgetWin_1`）找。
- **關掉視窗就結束程式**，不在背景執行：WebSocket 連線數變成 0 並維持 5 秒（重新整理、斷線重連不算）就停網頁伺服器，引擎跟著 Job Object 一起關。視窗縮到最小不會結束。`--no-browser` 時不會自己結束。
- 只開一份：每個連接埠一個 Windows 具名 mutex；再雙擊一次就把原本的視窗拉到前面（還在啟動的話等它好）。

`start.bat` 是有主控台的除錯版（`runtime\python.exe`），一樣會開視窗；關掉視窗或主控台都會結束。GPT-SoVITS 和 RVC 會在第一次用到時自動啟動，主程式結束時一起關掉（Windows Job Object）。

第一次打開（`data\prefs.json` 沒有 `setup_done: true`）時，介面是「設定引導」：VB-CABLE 測試 → 麥克風收音 → Discord 兩項設定 → 用選的聲音試唸一句（播到使用者選的裝置，不送 Discord）→ 建立桌面捷徑「變聲裊器」（指向 `變聲裊器.exe`；開發環境沒有 exe 時指向 `start.bat`、視窗最小化；順便刪掉改名前的 `voice-clone-live` 捷徑）。每一步都可以略過；設定卡片最下面可以重新跑一次。

## 從頭建立

需要 Windows 10/11、NVIDIA 顯卡、[VB-Cable](https://vb-audio.com/Cable/)，以及官方的 **RTX 50 版**整合包（CUDA 12.8，同一套也支援 GTX 16、RTX 20／30／40；只用來複製，不用一直留著）：

| 引擎 | 檔案 | 大小 | SHA256 |
| --- | --- | --- | --- |
| GPT-SoVITS | Hugging Face `lj1995/GPT-SoVITS-windows-package` 的 `GPT-SoVITS-v2pro-20250604-nvidia50.7z` | 8.8 GB | `97b4edcd451c42357db7e26e6c1c877ca5d85144fe97beaff6d7005d35bee008` |
| RVC | Hugging Face `lj1995/VoiceConversionWebUI` 的 `RVC20240604Nvidia50x0.7z` | 6.0 GB | `e5750ddda61bed426459ef61e0fd5306d2aaf1eda81cdb7ea57a535a3e0bdd52` |

用 WinRAR 解壓（Windows 內建的 tar 會略過 RVC 包裡兩個中文檔名的檔案）。

```bat
REM 1. 從整合包複製推論需要的部分到 engines\（可以重複執行，只複製有變動的；-Dest engines-xxx 可以先放旁邊測）
powershell -ExecutionPolicy Bypass -File scripts\copy_engines.ps1 -GptSovits <解壓的資料夾>\GPT-SoVITS-v2pro-20250604-nvidia50 -Rvc <解壓的資料夾>\RVC20240604Nvidia50x0

REM 1b. 音效板「從網址新增」用的 yt-dlp 和 deno（從 GitHub 下載最新版到 engines\yt-dlp）
powershell -ExecutionPolicy Bypass -File scripts\get_ytdlp.ps1
powershell -ExecutionPolicy Bypass -File scripts\get_ffmpeg.ps1

REM 2. 主程式的可攜 Python
powershell -ExecutionPolicy Bypass -File scripts\build_runtime.ps1

:: VC++ 執行元件（放進 runtime 和 engines\rvc\runtime；要在兩個都有了之後才執行）
powershell -ExecutionPolicy Bypass -File scripts\add_vcredist.ps1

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

雙擊 `scripts\dev\打包工具.bat`，網頁上有三樣：

| 要給 | 做什麼 | 輸出 |
| --- | --- | --- |
| 已經有程式的人 | **發布更新**（見下一節） | `dist\vcl-update-<版本>.zip`，不到 1 MB |
| 第一次用的人 | **本體包**：只有即時變聲、不含聲音 | `dist\變聲裊器-本體-日期.rar`，3.2 GB（壓縮前 6.4 GB），約 35 秒 |
| 第一次用、想一次拿到聲音的人 | **本體＋聲音**：本體包裡放好勾選的聲音 | `dist\變聲裊器-含聲音-日期.rar` |
| 想加聲音的人 | **聲音包**：每個聲音一個 zip（`voice.yaml`＋`rvc\`），拖進變聲裊器就能用 | `dist\聲音包\<名字>.zip` |

本體包裡的程式舊了沒關係，對方打開按「更新」就好；**換引擎或 Python 套件時才要重新打包**。指令：

```bat
powershell -ExecutionPolicy Bypass -File scripts\package.ps1 -Edition rvc -NoVoices           :: 本體包
powershell -ExecutionPolicy Bypass -File scripts\package.ps1 -Edition rvc -Voices alice,bob  :: 把聲音也包進去
powershell -ExecutionPolicy Bypass -File scripts\package.ps1 -Edition rvc -NoVoices -DryRun  :: 只列出會放什麼、多大
.venv\Scripts\python -X utf8 scripts\dev\check_package.py D:\某處\voice-clone-live alice,bob   :: 解壓後實測全部功能
```

- 即時變聲用不到的套件（Whisper、主程式的 torch、cuBLAS、引擎附的訓練與網頁工具…）列在 `scripts\slim_rvc.txt`，打包時排除，不動這台的資料夾。改了清單要用 `check_package.py` 實測。所以即時變聲版**不能**再靠複製 `engines\gpt-sovits` 變成完整版。
- 要先裝 WinRAR（RAR5）。對方用 Windows 11 檔案總管或 WinRAR 解壓。`Rar.exe` 一定要用 `-r0`：`-r` 會把 `main.py` 這種單一檔名每一層都找，把 `.venv`、`engines\gpt-sovits` 裡同名的檔案也帶進去（實際發生過）。
- 不會打包 `.venv`、`data`、`logs`、`tests`、`scripts\dev`、`__pycache__`。
- 沒有 `engines\gpt-sovits\runtime\python.exe` 就是只有即時變聲（`app/engines.py` 的 `clone_installed()`）：藏起模式切換、停用相關快捷鍵、設定引導最後一步改成「聽聽看」。

## 發布更新（一鍵更新）

已經拿到程式的人不用重新下載整包：程式開著時會到 GitHub Releases 看有沒有新版（剛開的時候、之後每 12 小時），使用者按「更新」就自動下載、換檔、重開。

1. 雙擊 `scripts\dev\打包工具.bat` → 「做更新檔」（或 `runtime\python.exe -X utf8 scripts\dev\make_update.py`）→ `dist\vcl-update-<版本>.zip`（不到 1 MB）。版本是日期，自動寫進 `app\version.json`，記得一起 commit。
   第一次要先 `make_update.py --new-key`：產生簽章私鑰（`%APPDATA%\voice-clone-live\update-signing.key`，換電腦用環境變數 `VCL_UPDATE_KEY` 指到它）並寫好 `app\update_key.pub`（要 commit）。**私鑰不進 repo、要另外備份**：弄丟了就做不出舊使用者裝得進去的更新檔，只能發新的本體包。
2. 到 GitHub 建 Release：標籤 `v<版本>`，內文寫改了什麼（對方會看到，前 600 字），把 zip 拖上去，**檔名不能改**，不要勾 pre-release（勾了不算最新版）。

- `app\update.py` 檢查、下載、核對（GitHub 給的 SHA256、`update.sig` 是 `update.json` 的 Ed25519 簽章（`app\sign.py`，純 Python），用 `app\update_key.pub` 驗證，不對就不裝，GitHub 帳號被盜也裝不進別人的電腦；再核對 `update.json` 裡每個檔案的 SHA256）；`app\apply_update.py` 複製到 `data\update\` 執行：等主程式結束 → 換檔 → 打開新版 → 2 分鐘內開不起來就換回舊的。紀錄在 `logs\update.log`。
- 有 `.git` 的資料夾（開發機）不會更新。`data`、`voices`、`logs`、`config.yaml` 一律不碰，所以**新設定的預設值要寫在 `app\config.py`**，只改 `config.yaml` 舊使用者拿不到。
- 更新檔是完整的程式，**隔了幾版都直接跳到最新**，不用一版一版更新；沒更新到的版本說明會一起列出來。
- 換引擎、Python 套件這種小檔裝不下的：`make_update.py` 會發現跟 `scripts\dev\base.json` 記的不一樣、擋下來；確定真的換過才用 `--new-base`（`base` 加一，舊的會被告知要拿新的本體包），並重新打包本體包。
- `tests\compat\` 是第一版更新程式的副本，測試用它裝現在的更新檔，確保最舊的使用者也更新得了，**不要改**；`update.json` 的格式（version、base、files）和更新檔的檔名規則也不能改。
- GitHub 上標「Latest」的 Release 一定要附更新檔（第一版的更新程式只看 Latest），不要另外開一個只放完整包的 Release。
- 2026-12-11 以前的舊版沒有更新功能：`make_update.py --with-extras` 做一個給他們手動解壓蓋過去（含 ffmpeg、VC++ 執行元件）。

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

目前附的 RVC 是 20240604 版的 RTX 50 整合包（torch 2.8.0 開發版＋CUDA 12.8，即時推論用 `infer/lib/rtrvc.py`，有 fcpe）。RTX 4070 Super 上每塊（0.25 秒）推論約 65 ms。橋接伺服器也還認得舊的 1006 版（`tools/rvc_for_realtime.py`，沒有 fcpe，介面會自動停用這個選項）。

顯示卡檢查（`app/gpu.py`，啟動時用 `nvidia-smi` 查）：引擎的 torch 是 CUDA 12.8 時驅動要 570.65 以上，太舊、找不到 NVIDIA 顯示卡、比 GTX 16 舊的顯示卡，介面和設定引導頂端常駐提示；GTX 16 系列讓 GPT-SoVITS 用全精度（`tts_infer.yaml` 的 `is_half: false`），RVC 自己會判斷。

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
| 顯存（2026-12-04 重新量） | RVC 0.9 GB、GPT-SoVITS 2.9 GB（啟動 1.9 GB，第一句後 +1 GB）、Whisper 2.3 GB（`int8_float16` 1.3 GB，速度一樣）；三個都載入 6.2 GB |
| 顯存：音效板轉換 60 秒 | 轉換那幾秒最高 3.2 GB（有沒有去背景聲都一樣），做完回到 0.8 GB；顯存 ≤ 4 GB 的卡 RVC 會自動縮短段落 |
| 記憶體（工作集／認可） | RVC 1.4／3.6 GB、GPT-SoVITS 2.4／6.7 GB、Whisper +0.9／+3.5 GB；全部約 4.8／14.5 GB |
| 只用即時變聲 | 顯存 0.9 GB、記憶體約 1.7 GB、CPU 約 1.5 個核心、每塊推論平均 87 ms |
| 第一次啟動 | GPT-SoVITS 約 20 秒、RVC 約 10 秒（檔案在快取裡時 9 秒／4 秒） |

## 測試

不需要 GPU 和麥克風：

```bat
.venv\Scripts\python -m pytest -q tests -W error::pytest.PytestUnhandledThreadExceptionWarning
```

## 注意

只在聲音本人知道並同意的情況下使用，而且只在你們的群組裡玩。分享聲音包前確認本人同意，不要上傳到公開的地方，也不要拿去對群組外的人冒充他們。

## 參考資料（換成 RTX 50 版引擎時查的）

- [GPT-SoVITS 官方 50 系列整合包](https://huggingface.co/lj1995/GPT-SoVITS-windows-package/blob/main/GPT-SoVITS-v2pro-20250604-nvidia50.7z)、[RVC 官方 50 系列整合包](https://huggingface.co/lj1995/VoiceConversionWebUI/blob/main/RVC20240604Nvidia50x0.7z)（[鏡像](https://huggingface.co/SaltProphet/VoiceConversionWebUI/blob/main/RVC20240604Nvidia50x0.7z)）
- [RVC 官方說明（50 系列用 cu128）](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI)、[50 系列安裝說明 #2745](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI/issues/2745)
- torch 2.6 起 `torch.load` 預設 `weights_only=True`：[GPT-SoVITS #2026](https://github.com/RVC-Boss/GPT-SoVITS/issues/2026)、[PyTorch 環境變數](https://docs.pytorch.org/docs/2.6/miscellaneous_environment_variables.html)（官方 50 系列包已經處理好）
- 驅動門檻（CUDA 12.8 要 ≥ 570.65，`app/gpu.py` 的 `DRIVER_MIN`）：[CUDA 12.8 版本說明](https://docs.nvidia.com/cuda/archive/12.8.0/cuda-toolkit-release-notes/index.html)、[12.8 Update 1](https://docs.nvidia.com/cuda/archive/12.8.1/cuda-toolkit-release-notes/index.html)
- [NVIDIA Blackwell 移轉指南](https://forums.developer.nvidia.com/t/software-migration-guide-for-nvidia-blackwell-rtx-gpus-a-guide-to-cuda-12-8-pytorch-tensorrt-and-llama-cpp/321330)、[cu128 不再支援 GTX 10](https://github.com/jhj0517/Whisper-WebUI/issues/653)、[語音辨識在 RTX 50 上需要 CUDA 12.8](https://github.com/pluja/whishper/issues/172)
