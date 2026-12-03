# voice-clone-live

本機執行的 Discord 變聲工具，讓使用者換成別的聲音講話（聲音本人知情、只在群組內玩）。兩種模式，在網頁介面或快捷鍵切換：

- **clone（語音克隆）**：麥克風 → 斷句（PTT / Silero VAD）→ faster-whisper（含幻覺防線）→（選用）Ollama LLM 整理句子（介面叫「AI 整理句子」，只通順化、不模仿講話方式）→ GPT-SoVITS 串流 TTS → 播放
- **rvc（即時變聲）**：麥克風 → RVC 橋接伺服器（TCP）→ 播放
- **存成音檔**（舞台上「即時播放｜存成音檔」切換，兩種模式都有）：不送到 Discord，產生的聲音存進「音檔」給使用者下載。clone＝每一句不串流、整段合成；rvc＝按著錄一段（最長 10 分鐘）→ RVC 整段推論（跟音效板同一套 `convert`）
- **音效板**：影片網址（yt-dlp 下載）或上傳音檔 →（選用）只取一段、UVR5 去掉背景音樂 →（即時變聲模式）RVC 橋接伺服器整段推論（官方 WebUI「模型推理」那套）→ 存成一顆按鈕；按下去混進送到 Discord 的輸出（兩種模式都能按）；留著原始音檔，事後可以改音高重新轉換

播放送到 VB-Cable（預設 `auto` 自動找），Discord 輸入裝置選 `CABLE Output`（A/B 版是 `CABLE-A Output`）；可選擇同時送一份到自己的耳機監聽。

使用環境：Windows 11、RTX 4070 Super（12 GB）。介面與文件一律用**台灣繁體中文**。

**專案要整包打包給別人用**（完整可攜資料夾，對方都有 NVIDIA 顯卡）。所有執行需要的東西都放在這個資料夾裡，不依賴外部路徑；聲音要能熱插拔；使用者不懂技術，能在介面上做的就不要叫他們改設定檔。

## 目前狀態（2026-12-02）

- 兩種模式都在真的 GPU、真的模型上跑通：`start.bat` → 自動啟動引擎 → 語音克隆 / 即時變聲 → VB-Cable。
- 開發機上有七個聲音（`voices/` 不進版控）：GPT-SoVITS 都是 v2Pro 微調權重，其中一個（guga）只有語音克隆、akubi 的參考音是日文（`prompt_lang: ja`）；RVC 音高：女聲 +12（男聲扮女聲），duckweed、alallalllal 是 0（參考音約 155–160 Hz，看起來是男聲）。
- 打包腳本寫好了，但**打包被使用者取消**（先自己用用看），還沒產出過 7z，也沒在別台電腦上測過。
- 第一次打開是「設定引導」（VB-CABLE → 麥克風 → Discord → 試一句 → 桌面捷徑），取代原本照說明檔自己設定的安裝流程。使用者看過 DEMO 後同意這個設計，已經接進正式介面，但還沒在真的程式上走過一次。
- 測試 128 個，約 35 秒。
- 「存成音檔」2026-12-03 加入：只用假引擎（假 GPT-SoVITS、假 RVC＋真的橋接伺服器）跑過單元測試，介面用無頭 Edge＋CDP 在假引擎（8798／8799）上按過（開始／停止錄音、⋯ 加入音效板、試聽、切回即時播放、手機寬度沒有橫向溢出）；**還沒在真的 GPT-SoVITS / RVC 上跑過**。
- 「轉換音檔」2026-12-03 加入：在真的 RVC 模型上測過（在 9891 另開一份，沒碰使用者開著的程式）：5.5 秒的音檔 0.6–0.95 秒轉完、+12 半音時基頻 164 → 約 300 Hz、44.1 kHz 立體聲與 mp3 都讀得到、轉完即時變聲照常。同一天改成音效板（使用者要的是「轉好的變成按鈕、按了播到虛擬麥克風」）；音效板介面只用 jsdom 跑過，**還沒在真的程式上按過、沒實際聽過混音**（寫的時候使用者開著程式）。之後加了事後調整音高：真的 RVC 上指定音高 +12／0／−5 → 基頻約 300／150／118 Hz。
- 音效板「新增音效」對話框（2026-12-03）：來源＝網址（yt-dlp）或音檔，可填開始／結束、可開「去掉背景音樂」（UVR5 HP5_only_main_vocal）。實測：真的 yt-dlp（D:\ytdl 那份＋deno）下載 YouTube 19 秒影片、進度與標題正常、不存在的影片給中文錯誤；真的 RVC（9891）上剪 6 秒 0.6 秒、加 UVR5 0.95 秒、拿留下的版本調音高 0.2 秒，UVR 跑完顯存釋放。後來改成網址先下載、在對話框裡看波形裁剪試聽（使用者要「即時裁剪」，只要聲音、不顯示影片），用無頭 Edge＋CDP 跑過 41 項（下載進度、拖曳選範圍、拖把手、輸入框、滾輪放大、播放選取、點波形播、設為開始／結束、加入、音檔、關掉後繼續、取消），假引擎在 8799；`scripts\get_ytdlp.ps1` 還沒執行過；2026-12-03 用專案內的 yt-dlp＋deno（沒指定任何外部路徑）實際下載 YouTube、用 `engines\rvc` 的 UVR5 去背景聲＋轉換都通過；開發機的 `engines\yt-dlp\` 是從 `D:\ytdl\yt-dlp.exe`（2026.11.23）和使用者的 deno（2.6.3）複製來的。

## 行程架構

```
voice-clone-live (main.py，runtime\python.exe 或開發用 .venv)
 ├─ FastAPI + WebSocket 介面          127.0.0.1:8765
 ├─ HTTP → GPT-SoVITS api_v2.py       127.0.0.1:9880   engines\gpt-sovits\runtime\python.exe -I -X utf8
 └─ TCP  → rvc_bridge/rvc_server.py   127.0.0.1:9890   engines\rvc\runtime\python.exe -I -X utf8
```

- 三個 Python 環境刻意分開：主程式（Python 3.12 嵌入版，CPU 版 torch 只給 Silero VAD、`nvidia-cublas-cu12` 給 Whisper）、GPT-SoVITS 與 RVC 各自的整合包 runtime（Python 3.9、torch cu118）。**不要**把 fairseq、faiss、GPT-SoVITS 的套件裝進主程式環境，也不要反過來。
- `app/engines.py` 在第一次用到某個模式時自動啟動對應引擎，連接埠已有人在聽就沿用。子行程放進 Windows Job Object，主程式不管怎麼結束（含直接關視窗）都會一起關。輸出寫到 `logs\gpt-sovits.log`、`logs\rvc.log`。
- venv 不能搬到別台電腦，所以打包用 `runtime\`（`python312._pth` 加 `..` 讓 `import app` 找得到）。`.venv` 只給開發和測試用；`start.bat` 優先用 `runtime\`。

## 資料夾

| 路徑 | 內容 | 怎麼產生 |
| --- | --- | --- |
| `runtime\` | 主程式的可攜 Python（2.1 GB） | `scripts\build_runtime.ps1` |
| `engines\gpt-sovits\` | GPT-SoVITS v2Pro 推論需要的部分＋自己的 runtime | `scripts\copy_engines.ps1`（來源 `D:\Apps\GPT-SoVITS-v2pro-20250604`） |
| `engines\rvc\` | RVC 1006 版推論需要的部分＋自己的 runtime（兩個引擎共 16 GB） | `scripts\copy_engines.ps1`（來源 `D:\Apps\RVC`） |
| `engines\rvc\assets\uvr5_weights\` | 只有 `HP5_only_main_vocal.pth`（63 MB，音效板「去掉背景音樂」） | `scripts\copy_engines.ps1` |
| `engines\yt-dlp\` | `yt-dlp.exe`＋`deno.exe`（音效板「從網址新增」；程式會自己 `-U` 更新） | `scripts\get_ytdlp.ps1`（或直接複製這兩個 exe）；`package.ps1` 沒有就擋 |
| `data\ytdl-cache\` | yt-dlp（`--cache-dir`）與 deno（`DENO_DIR`）的快取，不寫到 `%LOCALAPPDATA%` | 程式 |
| `models\whisper\` | Whisper large-v3-turbo（1.6 GB，HF 快取格式） | 第一次用語音克隆時自動下載 |
| `voices\` | 聲音，一個聲音一個資料夾 | 介面匯入或直接放 |
| `data\overrides.json` | 介面上調的 RVC 音高等（每個聲音分開，不改 voice.yaml） | 程式 |
| `data\prefs.json` | 麥克風、送到 Discord 的裝置與音量、監聽開關／裝置／音量、說的語言、`setup_done`（設定引導做完了沒） | 程式 |
| `data\trash\` | 刪除的聲音（7 天後自動清） | 程式 |
| `data\convert\` | 轉換中的暫存（上傳或 yt-dlp 下載的 `input.*`、結果 `out.wav`），存進音效板、取消、開始新的一個時刪；啟動時整個清掉（`main._clear_convert()`，在 `_already_running()` 之後，免得刪到開著的那份正在用的） | 程式 |
| `data\takes\` | 「存成音檔」產生的檔案：`takes.json`（id、名字、聲音、`kind`＝clone／rvc、clone 的 `text`、rvc 的音高）＋`<id>.wav`（**不**正規化，照原本音量）＋rvc 的 `<id>.src.wav`（原始錄音，16 kHz，加進音效板後可以調整音高）；`_tmp-*` 是做到一半的暫存，啟動時清掉；刪除／復原跟音效板一樣 | 程式（`SoundBank("data/takes", index="takes.json", normalize=False)`） |
| `data\sounds\` | 音效板：`sounds.json`（id、名字、聲音名字與 key、音高、秒數，照加入順序）＋`<id>.wav`（存的時候音量正規化到約 −20 dBFS）＋`<id>.src.<副檔名>`（原始上傳檔，調整音高時重新轉換用；最早的版本沒留）；刪掉的加 `.del`，同一次執行內可復原、下次啟動清掉 | 程式 |
| `logs\` | 引擎輸出、`latency.csv` | 程式 |
| `drivers\VBCABLE_Driver_Pack45\` | VB-CABLE 官方套件，**原封不動**解壓（授權只允許原樣散布、不允許整合進別的安裝流程，所以程式只幫忙打開資料夾，不替使用者執行安裝） | 從 vb-audio.com 下載解壓；`package.ps1` 沒有就擋 |
| `dist\` | 打包輸出（`package.ps1`），暫存檔也放這裡 | `scripts\package.ps1` |

`engines\`、`runtime\`、`models\`、`data\`、`logs\`、`dist\`、`drivers\`、`voices\*` 都不進版控。

## 程式檔案

| 路徑 | 用途 |
| --- | --- |
| `main.py` | 組裝元件；先讀 `data/prefs.json` 開上次選的裝置（打不開就退回預設；連預設都沒有時播放用 `_NullSink`、麥克風不啟動，程式照樣開、錯誤顯示在介面）；`Hotkeys.register_all()`（全域＋各聲音全部重新註冊；聲音增減、介面改鍵時呼叫；衝突只提示一次；`ctrl.hotkeys_paused` 時不觸發）；`chdir` 到專案資料夾、拒絕非 ASCII 路徑；`_already_running()`：連接埠上已經有一份在跑就只打開網頁、結束（桌面捷徑點第二次的情況） |
| `app/controller.py` | 核心。模式狀態、收音分流；連線與載入模型放進單一背景佇列 `_jobs`；`_ensure_engine()` 自動啟動引擎；`start_voice_watch()` 熱插拔；`_set_device()`、`set_language()`、`load_prefs()` / `_save_prefs()`；快捷鍵 `set_hotkey(target, key)`（target 是 `global:<名稱>` 或 `voice:<key>`，撞鍵、認不得的鍵丟 ValueError）、`assign_hotkeys()`、`pause_hotkeys()`（介面錄新鍵時暫停，20 秒自動恢復）；設定引導用的 `set_setup_done()`、`preview()`（「試一句」：`Pipeline.say(out=…)` 播到 `player.OneOff`，不送主輸出，播完推 `preview` 事件）；`snapshot()` 是推給網頁的完整狀態；網址新增 `convert_url()`（只下載，自己的執行緒；好了 `convert_state.state = "ready"`、檔案在 `_source`）→ `convert_source(start, end, uvr)`／`discard_source()`；轉換音檔 `convert_file()`（只在即時變聲模式、放進 `_jobs`、狀態在 `convert_state` / `snapshot()["convert"]`，做完 `sounds.add()`）；存成音檔：`output`（`"live"`／`"file"`，只在記憶體）、`set_output()`、`_apply_output()`（rvc＋file 時 `segmenter.force_ptt`、`max_s = RECORD_MAX_S`、啟動斷句器；`feed()` 把麥克風改送 `seg_frames` 不送 RVC）；clone 的句子掛 `utt.save = _save_clone_take`；rvc 錄好的一段 `_record_rvc()` → `_jobs` 裡 `_run_take_rvc()`（`takes_pending` 計數）；`take_to_sound()`（複製到音效板，原始錄音也複製）、`delete_take()` / `restore_take()`；事後調整音高 `repitch_sound()`：拿原始音檔、`_load_rvc_voice()` 載入**當初的聲音**（不一定是目前選的，語音克隆模式也行），轉完 `sounds.replace_audio()`，`_restore_live_voice()` 在即時變聲模式下換回目前的聲音；音效板 `play_sound()`（同一顆再按＝停）、`stop_sound()`（`cancel()` 也會停）、`rename_sound()` / `delete_sound()` / `restore_sound()`，正在播的 id 在 `fx_playing`，`_watch_fx` 播完推狀態 |
| `app/engines.py` | `Engine`（啟動、等連接埠、失敗時回報 log 最後一行）、`_Job`（Job Object）、`reset_gsv_config()` |
| `app/rewrite.py` | 選用：本地 LLM（Ollama）把辨識結果整理通順（修錯字、刪贅詞），語言跟 `tts.text_lang`；失敗或逾時用原句。介面上一律叫「AI」。打開時 `Controller.set_rewrite()` 先 `check()`（Ollama 連得上、有模型、順便載入顯存），不行就維持關閉、原因放 `rewrite_error` 顯示在開關下面；使用中連不上 Pipeline 送 `rewrite_down` 自動關掉 |
| `app/pipeline.py` | 語音克隆管線：STT 執行緒 + TTS 執行緒；`utt.save` 不是 None 的句子走 `_save_take()`：`tts.synth(streaming_mode=0)` 整段合成、不播放、交給 `save(sr, pcm, 文字, 聲音, seq)`（被「停止」就丟掉）；`utt.text` 是顯示用的句子（送 TTS 的可能轉成簡體）；`_prepare()` 只在中文時轉簡體；STT 略過時把 `stt.last_reject` 寫進紀錄；寫 `logs/latency.csv` |
| `app/segmenter.py` | 把 512 取樣（32 ms）的小塊組成 `Utterance`；PTT 與 VAD 可在執行中切換；`ui_pressed` 是網頁的按住說話（即時變聲的「開始錄音」也是設它）；`force_ptt` 讓 `mode` 一律是 ptt（不改 cfg）、`max_s` 取代 `max_utterance_s`；`start()` 只會啟動一次 |
| `app/stt.py` | faster-whisper 包裝；`add_cuda_dll_dirs()` 找 cuBLAS；幻覺防線（見下方）；`last_reject` 記略過原因；中文才轉台灣繁體；中文提示詞只在語言是中文時用 |
| `app/hallucination.py` | 已知的字幕雜訊句型（用簡體寫，比對前文字與句型都轉簡體）；只收正常聊天不會講的，「謝謝」這類交給 VAD |
| `app/tts_client.py` | GPT-SoVITS `/tts` 串流用戶端；`WavStreamParser` 解析只有第一塊帶檔頭的串流 wav；權重用絕對路徑；`forget_weights()` 讓同路徑的新權重也會重新載入；`build_request` / `stream` / `synth` 可以指定 `streaming_mode`（0＝不串流） |
| `app/rvc_client.py` | RVC 橋接用戶端：累積成區塊送出、收回音訊、`id` 對應同步請求；`convert(src, dst, pitch=None)` 轉換整個音檔（路徑轉成絕對路徑；`pitch` 只用在這次轉換、不動即時變聲的音高；期間 `busy`，麥克風音訊丟掉，做完 `reset`）；關鍵字參數 `start` / `end` / `uvr` / `pre` 只在有剪輯或去背景聲時才送 |
| `app/player.py` | `_Sink` = 一個輸出裝置（push 時套音量＋`soft_limit()` 軟限幅）；`Player` = 主輸出（`set_main`、`main_volume`）＋可在執行中開關的監聽（`set_monitor`、`set_monitor_device`）；`trim()` 限制 RVC 延遲累積；`OneOff` = 「試一句」用的單次播放裝置（拒絕 VB-Cable）；音效板走 `play_fx()` / `stop_fx()` 另一條緩衝，在 callback 裡**疊加**到講話的聲音上（一次一個，新的取代舊的），`trim()` / `clear()` 不會動到它 |
| `app/winutil.py` | 建立桌面捷徑（PowerShell + WScript.Shell，指向 `start.bat`、視窗最小化；桌面位置用 `GetFolderPath` 問，OneDrive 搬走的也找得到）、打開 Windows 麥克風權限設定頁 |
| `app/audio_io.py` | 收音（`set_device()` 執行中換麥克風；WASAPI 要 `auto_convert` 才能開 16 kHz）；`find_device()`（完全同名優先、`"auto"` 看括號裡的驅動名稱找 VB-Cable）；`list_devices()` 給介面選（WASAPI 完整名稱優先、濾掉音效對應表）；VB-Cable 檢查：`has_vb_cable()`（`main.py` 啟動時查一次，存在 `ctrl.cable_installed`）、`cable_loopback()`（「輸出」旁的「測試」：經 `player.push` 播 1 kHz 測試音、從同驅動名稱的 CABLE Output 收音、`tone_snr()` > 30 算通）、`cable_setup_path()` |
| `app/sounds.py` | `SoundBank(root, index=, normalize=)`：音效板（也拿來存「存成音檔」的 `data\takes`）的存檔、正規化、`add(**extra)` 多存的欄位、`tmp_path()`、改名、刪除／復原（連原始音檔）、`replace_audio()`（調整音高後換掉聲音）；`summary()` 的 `repitch` = 有沒有原始音檔 |
| `app/voices.py` | `VoiceBank`：熱插拔 `rescan()`、`import_zip` / `export_zip`、`trash` / `restore` / `purge_trash` |
| `app/ytdl.py` | 音效板「從網址新增」：執行 `engines\yt-dlp\yt-dlp.exe`（有 `deno.exe` 就用 `--js-runtimes` 指給它）只下載原始音軌（`-f bestaudio/best`，不轉檔、不用 ffmpeg）到 `data\convert\input.*`；從輸出的 `META` / `PROG` / `FILE` 行取得標題、長度、進度；直播與超過 3 小時的擋掉；英文錯誤對照成中文（`explain()`，只看 ERROR 行）；不認得的錯誤先 `yt-dlp -U` 自動更新再試一次 |
| `app/web.py` | FastAPI 路由 + `EventHub`；`/api/devices`；聲音包 API（`/api/voices/...`，匯出傳完就刪）；轉換音檔（`POST /api/convert?name=&start=&end=&uvr=`，本體是檔案、上限 500 MB；網址分兩步：`POST /api/convert-url` `{url}` 只下載 → `GET /api/convert/source`（給介面畫波形、試聽，支援 Range）→ `POST /api/convert/source` `{start, end, uvr}` 轉換；`POST /api/convert/discard` 不要了）；音效板（`/api/sounds/{id}/play|pitch|rename|delete|restore`、`/api/sounds/stop`、`GET /api/sounds/{id}/file[?download=true]`）；存成音檔（`GET /api/takes/{id}/file[?download=true]`（檔名「聲音-名字.wav」，Windows 檔名不能用的字元換成 `_`）、`POST /api/takes/{id}/to-sound|delete|restore`）；快捷鍵（`POST /api/hotkey`、`/api/hotkey/pause`）；設定引導 API（`/api/setup`、`/api/preview`、`/api/shortcut`、`/api/open-mic-privacy`）；非 GET 請求與 WebSocket 檢查 `Origin`，擋跨站請求 |
| `app/static/index.html` | 單檔前端（HTML + CSS + 原生 JS），無建置步驟 |
| `app/config.py` | pydantic 設定模型，對應 `config.yaml` |
| `rvc_bridge/rvc_server.py` | 在 RVC 環境執行；`Engine` 照 RVC 官方實作緩衝、rms mix、SOLA；新舊兩版 `infer()` 都支援（`self.legacy`），`info()` 回報支援的音高偵測方式；`convert` 指令（可帶 `pitch` 覆蓋這次的音高，回傳實際用的 `pitch`）：用 `infer.lib.audio.load_audio`（av，各種格式都吃）解碼、官方 `infer/modules/vc/pipeline.Pipeline` 整段推論，**直接沿用即時版已載入的 HuBERT／合成器／RMVPE**（不多佔顯存），寫 16-bit wav；最長 20 分鐘、fcpe 換成 rmvpe、`protect` 0.33、不支援共振峰。有 `start`/`end`/`uvr` 時先 `_prepare()`：`decode_segment()`（av 解碼成 44.1 kHz 單聲道，先跳到開始附近，用影格時間戳記對齊）→ 寫成 `pre`（沒給就用完刪掉）→ `uvr` 時 `_uvr()` 用官方 `infer.modules.uvr5.vr.AudioPre`（HP5、agg 10，不 import 會叫 ffmpeg 的 `modules.py`），用完 `del model`＋`empty_cache()` → 再照原本的路轉換；`pre` 存進音效板當原始音檔，調整音高就不用再剪、再去背景聲 |
| `rvc_bridge/protocol.py` | 兩邊共用的訊框格式：1 byte 類型（`J` JSON / `A` float32 音訊）+ 4 byte 長度 |
| `scripts/` | `copy_engines.ps1`、`build_runtime.ps1`、`package.ps1`（.ps1 要存成 UTF-8 BOM）；除錯用 `start_tts_server.bat`、`start_rvc_server.bat`（.bat 要 CRLF）；`list_devices.py`、`offline_test.py`、`bench_latency.py`；`add_voice.py`（從 GPT-SoVITS / RVC 整合包的訓練結果新增聲音：挑 epoch 最大的權重、轉參考音、猜語言與音高、配快捷鍵（跟程式同一套候選順序，避開全域快捷鍵與 `overrides.json` 裡的）；整合包路徑記在 `data\add_voice.json`） |
| `使用說明.txt` | 給使用者的純文字說明（含 Discord 必要設定），打包時放最上層 |
| `docs/聲音包格式.md` | 聲音資料夾 / zip 的格式 |
| `README.md` | 給維護、打包的人看（從頭建立、打包、調校表、實測數字） |

## 介面上可以調的（存在哪）

| 設定 | 位置 | 存在 |
| --- | --- | --- |
| 麥克風、輸出（送到 Discord 的裝置）、輸出音量（0–200%） | 設定 → 裝置 | `data/prefs.json` |
| 側音（自己也聽）、側音裝置、側音音量 | 設定 → 側音 | `data/prefs.json` |
| 語言（zh / en / ja / ko / yue / auto，同時設 Whisper 與 GPT-SoVITS） | 語音克隆設定 | `data/prefs.json` |
| 音高（−24～+24）、共振峰、索引比例 | 即時變聲設定（每個聲音分開） | `data/overrides.json` |
| 全域快捷鍵（按住說話、切換模式、換下一個聲音、停止播放、AI 整理句子開關） | 設定 → 快捷鍵 | `data/prefs.json` 的 `hotkeys` |
| 各聲音的快捷鍵 | 設定 → 快捷鍵 | `data/overrides.json` 的 `hotkey`（空字串＝刻意不要，不會自動補） |
| 輸出方式（即時播放／存成音檔） | 舞台上 | 只在記憶體（重開回到即時播放，免得忘了切回來 Discord 收不到） |
| 斷句方式、停頓長度、AI 整理句子、語速、串流、首塊大小、音高偵測、靜音門檻、音量跟隨、區塊長度 | 各模式設定 | 只在記憶體（重開回到 `config.yaml`） |

## 聲音資料夾（熱插拔）

```
voices/<key>/
  voice.yaml          name、hotkey、prompt_lang、rvc: {pitch, formant, index_rate}
  ref.wav + ref.txt   語音克隆必要（參考音檔 3–10 秒 + 一字不差的逐字稿）
  *.ckpt / *.pth      選用：GPT-SoVITS 微調權重（只看資料夾根目錄；只支援 v2 / v2Pro / v2ProPlus）
  rvc/*.pth           即時變聲必要
  rvc/added_*.index   選用；trained_*.index 不能用，_pick_index 會排除
```

- 每 1.5 秒掃描；資料夾指紋連續兩次一樣才套用。`_` 或 `.` 開頭的略過（`_incoming-*` 是解壓暫存）。
- 丟進 `voices/` 的 `.zip` 自動解壓；名字重複不會自動取代（要從介面匯入並確認）。
- 壞掉的資料夾放進 `VoiceBank.problems`，介面列出原因，不影響其他聲音。
- 可以沒有任何聲音（`current` 會是 `None`），所有用到 `voices.current` 的地方都要處理 `None`。
- 快捷鍵自動配：`Controller.assign_hotkeys()` 在啟動（`start_voice_watch`）和聲音新增／更新時呼叫 `VoiceBank.auto_hotkeys()`：沒有快捷鍵或撞到全域／別的聲音的，依 `HOTKEY_CANDIDATES`（F1–F12 → Ctrl+F → Ctrl+Shift+F → Alt+F）配第一個空的；撞到時舊的聲音優先保留、新加的讓。結果寫 `overrides.json`，不改 voice.yaml。

## Whisper 幻覺防線（`app/stt.py`）

1. Silero VAD（faster-whisper 內建 ONNX）確認有人聲，少於 `min_speech_s` 就不送 Whisper
2. 只把有人聲的片段接起來送進去
3. 丟掉壓縮比 > `compression_ratio_max` 的段落（鬼打牆）
4. `HallucinationFilter` 刪掉字幕雜訊句型，剩下不到 2 個字就整句略過；`hallucination_blacklist` 是使用者自訂、出現就整句略過
5. 字數超過 `max_units_per_s × 人聲秒數 + 3` 就略過

實測：靜音、底噪、呼吸、鍵盤 25 次全部擋下（改之前約 22 次生出假句子），正常講話不受影響；VAD 讓 6 秒的句子多約 100 ms。小聲講話被當成沒講就調低 `speech_threshold`。

## Discord 那邊必須設定

只要**回音消除關**（使用者 2026-12-02 實測：其他維持預設就正常）。沒關的話合成的聲音會被切掉（使用者實際遇過）。寫在設定引導第 3 步（輸入裝置的名字照 `snapshot()["cable"]["discord_label"]`）；`使用說明.txt` 的常見問題也有，噪音抑制選「無」、自動增益控制關只放在那裡當備案。

## 指令

```bat
.venv\Scripts\python -m pytest -q tests -W error::pytest.PytestUnhandledThreadExceptionWarning   :: 128 個，約 35 秒，不需要 GPU / 麥克風
start.bat                               :: 啟動（runtime\ 優先，沒有才用 .venv）
runtime\python.exe -X utf8 main.py --mode rvc --no-browser
powershell -ExecutionPolicy Bypass -File scripts\package.ps1 [-Voices a,b] [-Compression fast|store|small]
```

實機測試前先確認使用者沒有開著 `start.bat`（8765 上已經有一份在跑時，新開的只會打開網頁就結束；被別的程式佔用則啟動失敗）；使用者開著時不要播聲音、不要切 GPT-SoVITS 權重，會影響他正在用的。

## 測試設計

- `tests/fake_tts_server.py`：假 GPT-SoVITS，故意把 wav 切在奇數位元組位置串流回傳
- `tests/fake_rvc.py`：假 RVC 模組（新版 `RVC` 與舊版 `LegacyRVC`），`infer()` 回傳原音；`offline` 是假的整段推論（只讀 16 kHz wav、記下收到的參數）；搭配**真的** `rvc_server.Engine` 驗證區塊對齊與 SOLA（輸入正弦波 → 輸出必須是無爆音的連續正弦波）
- `tests/test_core.py`：wav 解析、TTS 用戶端、聲音庫、Pipeline、VAD 斷句邏輯、播放緩衝、軟限幅
- `tests/test_modes.py`：RVC 用戶端 ↔ 真的橋接伺服器（真 TCP）、Controller 模式切換、引擎自動啟動、熱插拔重載、網頁 API（聲音包、跨站防護）、監聽與語言設定的記憶、快捷鍵（自動配、介面修改、撞鍵、存檔、暫停 API）、轉換音檔（伺服器端參數與錯誤、網頁 API 整條路、轉完存進音效板、即時變聲恢復）
- `tests/test_url.py`（網址兩步流程：ready 狀態、下載的檔案與 Range、錯誤時檔案還留著、discard、改上傳時丟掉下載的）：`tests/fake_ytdlp.py` 代替 yt-dlp（照網址決定成功、私人影片、怪錯誤、太長、直播）；`parse_time()`；伺服器端剪片段＋去背景聲（`pre` 留 44.1 kHz 版本、暫存清掉、錯誤訊息）；網頁 API 整條路（標題當名字、留剪好的版本、調整音高不再剪也不再去背景聲、上傳也能剪）
- `tests/test_sounds.py`：音效板存檔與音量正規化、改名／刪除／復原、重開後的清單、播放器混音（疊加不排隊、trim 不切到、新的取代舊的）、播放／停止／Esc／API、保留原始音檔與 `replace_audio()`
- `test_modes.py::test_repitch_sound_reconverts_with_original_voice`：目前選別的聲音時用當初的聲音轉、做完換回來、語音克隆模式也能調、音高夾到 ±24、錯誤訊息
- `tests/test_takes.py`：存成音檔：clone 整段合成（`streaming_mode` 0、不送播放器、不正規化、講的跟打字的都存、改回即時播放照常）；rvc 錄音（啟動模式是 VAD 也強制按著錄、錄的時候不變聲、用介面上的音高、留原始錄音、網頁 API 下載／加入音效板／刪除／復原、改回即時播放恢復變聲）；沒有 RVC 模型時的錯誤；`SoundBank(normalize=False)` 與暫存清理
- `tests/test_voices.py`：熱插拔、zip 匯入（路徑穿越、不完整的包）、匯出、回收區、快捷鍵自動配（撞鍵時新的讓、F 鍵用完換 Ctrl+F、清掉的不補）、VB-Cable 自動偵測、裝置清單、GPT-SoVITS 設定重設
- `tests/test_cable.py`：VB-Cable 偵測、收音端配對（含 A/B 版亂碼名稱）、測試音判斷、「測試」按鈕與 API
- `tests/test_setup.py`：設定引導完成狀態的記憶、「試一句」只播到選的裝置（不送主輸出）與合成失敗回報、設定引導 API（捷徑用假的，不會真的在桌面建檔）、`_already_running()`（真的 uvicorn）、`OneOff` 拒絕 VB-Cable
- `tests/test_rewrite.py`：假 Ollama；AI 整理句子打開前的確認、連不上維持關閉、使用中斷線自動關掉
- `tests/test_hallucination.py`：實測時 Whisper 真的生出來的幻覺句子要擋下、正常聊天要留下

背景執行緒丟例外也要算失敗，所以一定加 `-W error::pytest.PytestUnhandledThreadExceptionWarning`。

## 慣例

- 所有使用者看得到的字（介面、log、錯誤訊息）用台灣繁體中文口語、用詞通用：講「聲音」「使用者」，不講「朋友」（程式註解、文件也一樣）；錯誤訊息要寫清楚怎麼修。使用者是拿到打包版、不懂技術的人，不要叫他們執行 .bat 或改程式，優先給介面上能做的事。
- 執行緒之間的狀態變化一律走 `Controller.emit()`；`type` 有 `state`、`status`、`log`、`level`、`rvc_stats`、`preview`。要更新整個介面就呼叫 `push_state()`。
- 會碰網路或載入模型的動作，丟進 `Controller._job()`，不要在網頁請求或快捷鍵的執行緒裡直接做。
- 換 TTS 聲音要透過 `Pipeline.set_voice()`，讓 TTS 執行緒在下一句之前換。
- `sounddevice`、`keyboard`、`faster_whisper`、`silero_vad` 都延後到用到時才 import。
- 簡繁轉換只對中文做（日文漢字轉了會變錯字）：Whisper 輸出轉台灣繁體顯示，送 GPT-SoVITS 前轉簡體。
- 新的介面設定要記住的話：加進 `snapshot()["settings"]`、`update_settings()`、`load_prefs()` / `_save_prefs()`，前端用 `data-key` 就會自動接上。
- 前端維持單一 HTML 檔、無框架、無建置步驟。
- 路徑一律相對於專案資料夾；不要寫死 `D:\Apps\...`。

## 已知的坑

- **uvicorn 必須裝 `uvicorn[standard]`**，只裝本體沒有 WebSocket（`/ws` 回 404）。TestClient 測不到。
- **`-I` 會忽略所有 `PYTHON*` 環境變數**，`PYTHONIOENCODING` 沒用；引擎要用 `-X utf8`，不然 GPT-SoVITS 印中文時在 cp950 主控台直接崩潰（合成中斷、用戶端看到 incomplete chunked read）。
- GPT-SoVITS 整合包的 `runtime\Lib\site-packages\users.pth` 寫死原資料夾的絕對路徑，複製過來會偷偷 import 舊位置的程式碼。`copy_engines.ps1` 改寫成相對路徑；`tools\AP_BWE_main` 也必須帶（api_v2 啟動就會 import）。
- GPT-SoVITS 換權重時會把絕對路徑寫回 `tts_infer.yaml`；`reset_gsv_config()` 每次啟動前改回內建底模。各聲音的權重路徑送給 API 時要用絕對路徑（`ref_audio_path` 也是），它的工作目錄不在本專案。RVC 橋接伺服器也一樣（工作目錄在 `engines\rvc`）：音效板轉換的音檔路徑在 `RVCClient.convert()` 轉成絕對路徑，曾經因為送了 `data\convert\...` 而全部「找不到音檔」。
- faster-whisper 的 ctranslate2 自帶 cuDNN 但沒有 cuBLAS，要 `nvidia-cublas-cu12`（CUDA 12）。引擎 runtime 裡的是 CUDA 11.8，不能借用。
- **Whisper 在沒有人聲的音訊上幾乎一定會幻覺**（實測靜音 5/5 次「優優獨播劇場——YoYo Television Series Exclusive」、鍵盤聲 5/5 次「請不吝點贊 訂閱 轉發…」）。黑名單擋不完（「點讚」vs「點贊」），一定要先用 VAD 擋。不要把「字幕」「訂閱」這種短詞放黑名單。
- `WhisperModel.transcribe()` 回傳惰性產生器，暖機要 `list(segs)` 才真的會跑。GPT-SoVITS 啟動後第一句要 5 秒以上，所以第一次進語音克隆時先唸一句丟掉。
- 附的 RVC 是 1006 版，`infer(feats, indata, block_frame_16k, rate, cache_pitch, cache_pitchf, f0method)`，音高快取由呼叫端管理、沒有 fcpe（介面會停用）。`rvc_server.Engine` 用 `inspect.signature` 判斷，照該版 `gui_v1.py` 準備參數。新版是 `infer/rtrvc.py`。
- RVC 的 `Config()` 會解析 `sys.argv`，所以 `rvc_server.main()` 先清空 argv；也必須 `chdir` 到 RVC 資料夾（相對路徑找 hubert / rmvpe）。
- faiss 在 Windows 讀不了含中文的路徑；`ascii_safe()` 會把模型複製到純英文路徑。整個專案也不能放在中文路徑（`main.py` 會擋）。
- `rtrvc.RVC.__init__` 會吞掉例外，載入失敗只能靠檢查 `net_g` / `tgt_sr` 屬性判斷。
- RVC 橋接伺服器一次只服務一個連線；新連線進來會關掉舊的。
- 這台電腦的 VB-Cable 是 A/B 版，裝置名稱前半段是亂碼，只有「(VB-Audio Cable A)」可靠；`find_device("auto")` 看括號裡的驅動名稱。
- Windows 的 MME 裝置名稱最多 31 字會被截斷，存設定要用 WASAPI 的完整名稱；WASAPI 不會自動轉取樣率，麥克風要 `WasapiSettings(auto_convert=True)`。PortAudio 的裝置清單在啟動時固定，新插的裝置要重開才看得到。
- 播放前 32 kHz → 48 kHz 重新取樣會讓接近 0 dBFS 的波形衝過 1.0；以前用 `np.clip` 硬截斷會破音，現在用 `soft_limit()`。
- `shutil.move` 會保留資料夾舊的修改時間；移進回收區後要 `os.utime`，不然剛刪的會被當成超過 7 天清掉。
- **`.bat` 一定要用 CRLF 換行**。Write 工具寫出來是 LF，cmd 遇到 LF 加中文會把指令切錯位置（出現 `'on.exe' 不是內部或外部命令`）。改完用 PowerShell 執行 `cmd /c "完整路徑\start.bat"` 實測。`start.bat` 只有出錯（exit code 非 0）才 `pause`，正常結束或「已經開著了」直接關視窗。
- Windows 內建 `tar` 壓 7z 會先把整包寫到 `%TEMP%`（C 槽、約 10 GB）；`package.ps1` 已改成放在 `dist\tmp`（這個改動還沒實際跑過）。
- 在 Git Bash 用 curl 傳中文 JSON 會被編碼弄壞，手動測 API 用 Python。heredoc 裡寫 `'''` 或 `\\` 容易出錯，補丁腳本用 Write 寫檔再執行。
- 監聽裝置不能設成喇叭，VAD 模式下會形成迴圈。
- 引擎連不上時的提示由 `Controller._engine_hint()` 和前端 `engineDown()` 依 `snapshot()["engines"]`（引擎資料夾在不在）決定：有裝就叫他看紀錄、按重新連線；沒裝就叫他重新解壓。不要叫使用者執行 .bat。
- 沒裝 VB-Cable 時輸出會退回系統預設（喇叭），使用者會以為成功了但 Discord 收不到。所以介面頂端用常駐橫幅（`#cable-banner`），「輸出」不是 VB-Cable 時欄位下面也會提醒。

## 前端設計

依 `/frontend-page-design` skill：簡潔、整齊、方便。2026-12 從「你好，我是＿＿」名牌貼紙改版成現在的樣子。
- 灰階為底，只有一個強調色 `--accent`（淺色 `#1F5FD1`、深色 `#A8C7FA`），意義是**可以點的東西與選取中**。兩種模式不再用不同顏色區分
- 紅色 `--danger` 只給錯誤，一律搭配「!」圖示與文字；`--danger-solid` 給錯誤提示條與確認框的破壞按鈕
- 卡片無框無陰影，層次靠底色：頁面 `--paper` → 卡片 `--card` → 卡片內的群組 `--surface`；陰影只給浮層（提示條、選單、確認框）
- 唯一的大字是目前選的聲音名字（霞鶩文楷 TC，離線退回標楷體）；其他介面用 Segoe UI ＋ 微軟正黑體
- 版面：≥1100 三欄（聲音｜舞台＋紀錄｜設定）、701–1100 兩欄、≤700 單欄（舞台 → 聲音 → 紀錄 → 設定）
- 設定卡片由上而下：裝置（麥克風、輸出、輸出音量）→ 側音（開了才出現側音裝置與音量）→ 目前模式的設定（語音克隆最上面是「語言」；斷句方式叫「啟動模式」、VAD 停頓叫「停頓間隔」）→ 進階 → 快捷鍵
- 深淺色：跟隨系統，頁首按鈕可手動切換並存在 `localStorage["vcl-theme"]`；`<head>` 的行內腳本先設好 `data-theme` 避免閃白
- 提示分級：一般 3 秒、帶「復原」8 秒、`sticky`（匯入中）、API 錯誤不自動消失；後端沒連上、WebSocket 斷線用常駐橫幅
- 聲音包：整頁可拖放 .zip、「匯入」按鈕、每列「⋯」選單（`.row-more`，不要叫 `.more`，會撞到 `details.more`）放匯出 / 刪除；刪除不確認、給「復原」；名字重複才用 `<dialog>` 確認取代
- 裝置下拉選單：`fillDevices()` 內容沒變就不重建（不然打開中的選單會被關掉）；設定失敗時 `render()` 把選單改回原本的值
- 滑桿數值：`data-unit` 加單位、`data-signed` 加正號、`data-scale` 換算（音量 0–1 顯示成百分比）
- 沒有聲音時：名單顯示空狀態（匯入聲音／打開資料夾），舞台引導去匯入，隱藏每個聲音專屬的 RVC 設定
- 音效板：`#sounds-card`（舞台下面，兩種模式都有），`renderSounds()`。按鈕 `.pad`（播放中 `aria-pressed`＝強調色，再按一次停），每顆的「⋯」跟聲音列共用 `#menu`（`data-kind="sound"`，項目用 `data-for="sound"` 區分：試聽（瀏覽器播，不送 Discord）、下載、調整音高（`#pitch-dlg` 滑桿，沒改不能按；沒有原始音檔的直接提示原因）、重新命名（`#rename` 對話框）、刪除＋復原）；按鈕上顯示聲音名字＋音高；選單開著時不重建按鈕。「新增」只在即時變聲模式，打開 `#add-dlg`（`openAdd()` / `addUI()`，狀態在 `ADD`），兩步：第 1 步來源 `.seg`（網址→「下載」，`ADD.waiting` 記送出時的 convert id，等新的那個變 `ready` 就自動進第 2 步；音檔→選了直接進第 2 步，不先上傳）；第 2 步裁剪器（狀態在 `TR`，只有聲音沒有影片）：`<audio id=tr-audio>` 播放（網址用 `/api/convert/source`，音檔用 blob URL），波形用 `OfflineAudioContext(…, 8000).decodeAudioData` 算每秒 100 個峰值畫在 `#tr-canvas`（超過 30 分鐘不畫，照樣能播能剪；webm 讀不到長度時用下載時的 `duration`），拖曳重新選、拖兩邊把手（觸控 20 px、滑鼠 10 px）、點一下從那裡播、滾輪以滑鼠位置放大（Shift 左右移）、「放大選取／看全部」、「設為開始／結束」用播放位置、空白鍵播放／停止；開始／結束輸入框（`.tin`，`parseT()` 跟後端 `parse_time` 同格式）雙向同步；選整段就不送 start/end；「去掉背景音樂」開關；「換一個」回第 1 步、「取消」在網址的裁剪中會 discard；只是關掉（Esc）會留著，音效板顯示 `#cv-ready`（「選要哪一段」／「不要了」）；`snapshot()["tools"]` 的 `url` / `uvr` 是 false 時寫原因：「網址」分頁**不要停用**（使用者回報過「網址按鈕點不了」又看不到原因），改成停用網址框、在下面用紅字說明，去背景聲開關才停用；錯誤顯示在對話框裡（`#add-err`）不關閉；取消鈕是 `type=button`（不然在網址框按 Enter 會觸發取消）。轉換中：下載階段顯示百分比＋有長度的進度條（`.cv-bar.det`），轉換階段不定進度條，`#cv-note` 寫目前在做什麼；完成提示「已加入音效」（`cvInit` 避免重新整理又提示）。整頁拖放時音檔打開對話框（已選好檔案）、`.zip` 照舊匯入，拖進來時遮罩文字跟著變；不在輸入框裡按 Ctrl+V 貼網址也會打開對話框
- 存成音檔：舞台上 `.seg.out-seg[data-key=output]`（「即時播放｜存成音檔」）；`body.out-file` 控制 `.only-file` / `.only-live`（停止播放鈕、RVC 推論數字是 `.only-live`）。即時變聲時 `#rec`（「開始錄音」↔「停止並轉換」，`recOn` 記網頁上按下去了沒，換模式或輸出方式時歸零）設 `/api/ptt`。`#takes-card`（`.only-file`，舞台下面）`renderTakes()`：新的在上面，每列試聽鈕（瀏覽器播，跟音效的試聽共用 `listen(id, url)`）、名字（clone 是那句話）、聲音＋音高（0 不寫）＋時間、長度、「下載」、「⋯」（`data-kind="take"`：加入音效板、刪除＋復原）；`takes_pending` 顯示「錄音轉換中…」不定進度條。紀錄裡 clone 的句子多一行「已存成音檔 N 秒」（`kind: saved`）。`setStatus()` 在 file 時換一套說明
- 快捷鍵（設定最下面的摺疊區）：上面全域、下面「聲音」每個聲音一列，標籤靠左、鍵靠右；點了變成「按下新的鍵…」（`REC`），在捕獲階段攔下 keydown／keyup，轉成 `keyboard` 套件的鍵名（`keyName()`：`caps lock`、`page up`、`right ctrl`…），只按一個 Ctrl／Shift／Alt 就放開＝用它本身；Backspace／Delete 清除、點別處或收起來取消；錯誤顯示在那一列下面（`HKERR`），不用提示條。顯示用 `keyLabel()`（`ctrl+f1` → `Ctrl+F1`），聲音名單、按住說話的提示也用它
- 紀錄依 `seq` 把同一句的辨識、整理後的句子、出聲延遲放成一塊；即時變聲模式只顯示狀態訊息
- `body.mode-clone` / `body.mode-rvc` 控制 `.only-clone` / `.only-rvc`；`body[data-status]` 控制狀態圓點與錄音中外框
- 設定引導（`#setup`，`body.setup-on` 時取代整個版面、藏起模式切換）：一欄、一次一步；頂端步驟列常駐每步的結果（通了／裝置名稱／設好了／聽到了／略過），點了跳回；底部「上一步｜略過｜下一步」位置固定，這步沒過關「下一步」不能按但隨時可略過。各步的元素是固定的 HTML、用 `hidden` 切換，`setupUI()` 在 `render()` 最後呼叫；進度在 `W`（只存在分頁裡）。CSS class 都用 `su-` 開頭，避免撞到正式介面的 `.group`、`.meter`。麥克風選單直接用 `data-key="input_device"` 接上既有的設定。進到引導就切到語音克隆，讓引擎在前幾步時載入
- 「試一句」播到使用者選的裝置（預設系統預設，清單濾掉 VB-Cable），不強迫用耳機
- 避免：大寫英文標籤、中間點連接的資訊字串、卡片陰影、裝飾性動畫、「無 XX」這類填空字

## 實測（RTX 4070 Super）

| 項目 | 數字 |
| --- | --- |
| 語音克隆：放開到出聲（熱機後） | 0.17–0.39 秒；換聲音後第一句多約 1 秒（載入權重） |
| 即時變聲：每 0.25 秒區塊推論 | 約 80 ms；換聲音約 1 秒 |
| 顯存（Whisper + GPT-SoVITS + RVC 都載入） | 約 3.6 GB |
| 第一次啟動 | GPT-SoVITS 約 20 秒、RVC 約 10 秒 |

## 還沒驗證

- 在真的程式上用日文 / 英文唸一句（只有單元測試確認不會被轉成簡體）
- 實際切換監聽裝置、送到 Discord 的裝置（只測過換麥克風）
- 打包出 7z、解壓到別的路徑執行、在別台電腦上執行
- 「輸出 → 測試」在真的 VB-Cable 上跑（只有假資料的單元測試；寫的時候使用者開著程式，沒播測試音）
- 沒裝 VB-Cable 的電腦上看到頂端橫幅、按「打開安裝檔」
- 裁剪器在真的 YouTube 檔案上（webm／m4a 在瀏覽器裡的長度、Range 跳轉、超過 30 分鐘不畫波形）、觸控裝置；`get_ytdlp.ps1` 執行一次；yt-dlp 自動更新（`-U`）在 `engines\yt-dlp\` 裡會不會被防毒擋
- 音效板在真的程式上用：新增、按了 Discord 那邊聽得到、跟即時變聲／語音克隆同時出聲的混音、試聽、下載的中文檔名
- 快捷鍵在真的瀏覽器上錄鍵（只有 jsdom 跑過）：F5／F11／F12 這類瀏覽器自己的鍵攔不攔得住、錄的時候全域快捷鍵真的不觸發、改完不用重開就生效
- 設定引導在真的瀏覽器、真的程式上走一次（只有 jsdom 跑過整個流程和單元測試）：VB-CABLE 自動測試、麥克風音量門檻 0.12 是否合適、「試一句」真的從選的裝置出聲、建立的桌面捷徑點了能開、再點一次只打開網頁
- 捷徑路徑有中文時 PowerShell 回傳的字串會變亂碼（捷徑本身建得出來，前端沒用到這個值）

- 存成音檔在真的程式上用：GPT-SoVITS v2Pro 的 `streaming_mode: 0` 回傳整段 wav 能不能被 `WavStreamParser` 正確讀（假伺服器只測了串流格式的 wav）；真的 RVC 整段轉換麥克風錄音的品質；10 分鐘的錄音；中文檔名下載

## 可能的下一步

- RVC 輸入降噪（官方 GUI 有 TorchGate，橋接伺服器目前沒做）
- 每個聲音的音量正規化（聲音之間實測差到約 11 dB，目前只能調整體音量）
- 音效板：快捷鍵播特定音效、音效音量滑桿、拖曳排序
- GPT-SoVITS v3 / v4 權重支援（要多帶底模與 BigVGAN）
- GPT-SoVITS / RVC 微調訓練流程的說明文件
- 有一個聲音的 `ref.txt` 看起來是自動辨識的結果，可能跟音檔對不上
