# 變聲裊器：疑難排解指南（給 AI 助理看）

> **給使用者**：程式打不開、沒聲音、出現錯誤時，把這個檔案交給 AI 助理（例如 Claude Code、ChatGPT），跟它說「照這份文件幫我排除問題」，再描述你遇到什麼狀況。能讓 AI 直接操作電腦（例如 Claude Code）最好；不行的話，把 AI 要你執行的指令結果、`logs` 資料夾裡的檔案內容貼給它。
>
> **給 AI**：下面是這個程式的架構、常見問題和檢查方法。請照「排查流程」一步一步來，先蒐集資訊再下結論。

---

## 0. 跟使用者溝通的原則（AI 必讀）

- 使用者**不懂技術**。用台灣繁體中文、口語、一次只叫他做一件事，講清楚要點哪裡、會看到什麼。
- 能在程式畫面上解決的，優先叫他在畫面上做；不要叫他改程式碼。
- 要他執行指令時，給完整、可以直接複製貼上的 PowerShell 指令，並先說明要在哪個資料夾執行。
- **不要**：
  - 用 `pip install` 裝任何東西到 `runtime\` 或 `engines\` 裡的 Python（主程式和變聲引擎各有自己的 Python，是刻意分開、版本固定的，裝錯會整個壞掉）。
  - 刪除 `voices\`（聲音）、`data\sounds\`（音效板）、`data\takes\`（存的音檔），那是使用者的資料。
  - 叫他把資料夾搬到有中文的路徑，或改成用系統的 Python 執行。
  - 叫他自己去網路上下載 RVC、PyTorch、CUDA 之類的東西來「修」。這包是完整可攜的，缺東西＝解壓不完整，**重新解壓**才是正解。
- 查不出原因時，請他到「設定」最下面按「回報問題」，把產生的 `data\reports\問題回報-<日期時間>.zip`（紀錄、設定、電腦資訊、`nvidia-smi`，沒有聲音檔）傳給提供程式的人；程式出錯關掉時也會自動產生一份。

---

## 1. 這是什麼程式

本機執行的 Discord 即時變聲工具（變聲用 RVC）：講話的同時就換成別的聲音。

```
麥克風 → 主程式 → RVC 變聲引擎（用顯示卡推論）→ 主程式 → VB-CABLE（虛擬音效線）→ Discord
```

- Discord 的「輸入裝置」選 **CABLE Output**，就會聽到變聲後的聲音。
- 全部在本機跑，不需要網路（除了音效板「從網址新增」要下載影片、檢查更新）。

### 主要功能（方便理解使用者在講什麼）

| 名稱（畫面上） | 是什麼 |
| --- | --- |
| 聲音 | 左邊名單，選要變成誰的聲音。每個聲音是 `voices\<名字>\` 一個資料夾 |
| 原始聲音 | 名單最上面，不變聲、麥克風原音直接送 Discord。**每次打開程式都先是這個**，選一個聲音才開始變聲 |
| 音高 | 每個聲音分開記，男變女通常 +12、女變男 −12 |
| 側音 | 自己也從耳機聽到變聲後的聲音 |
| 音效板 | 把一段音檔／影片網址變成按鈕（不變聲，或用某個聲音重唸），按了播到 Discord |
| 存成音檔 | 不送 Discord，錄一段轉換後存成 wav 下載 |
| 設定引導 | 第一次開會出現的四步驟（VB-CABLE → 麥克風 → Discord → 聽聽看）；設定最下面「重新跑一次設定引導」可以再做一次 |

---

## 2. 系統需求（先確認這些）

| 項目 | 需求 | 怎麼查 |
| --- | --- | --- |
| 作業系統 | Windows 10 / 11（64 位元） | `winver` |
| 顯示卡 | **NVIDIA** GTX 16、RTX 20／30／40／50 系列。AMD、Intel 內顯、GTX 10 以前都**不支援** | `nvidia-smi` |
| 顯示卡驅動 | **570.65 以上**（引擎是 CUDA 12.8） | `nvidia-smi` 右上角 Driver Version |
| 顯示記憶體 | 4 GB 以上（平常約 1 GB，音效板轉換時短暫約 3 GB） | `nvidia-smi` |
| 記憶體 | 8 GB 以上（變聲引擎約佔 3 GB） | 工作管理員 |
| 硬碟 | 解壓後約 7 GB，聲音另外算 | |
| 資料夾路徑 | **只能有英文、數字**，例如 `D:\voice-clone-live`。有中文（含「桌面」「下載」在某些系統是中文路徑）會跑不起來 | 看檔案總管網址列 |
| VB-CABLE | 要安裝，裝完**要重新開機** | 見第 5.3 節 |
| Microsoft Edge | 程式視窗用 Edge 的應用程式模式開；沒有 Edge 會改用預設瀏覽器開分頁（也能用） | |

RTX 50 系列與 GTX 16 系列作者沒有實機測過，若在這兩種卡上出問題，特別值得回報 `logs`。

---

## 3. 程式結構

### 3.1 行程與連接埠

```
變聲裊器.exe（啟動程式，C# 小程式）
 └─ runtime\pythonw.exe main.py          主程式（沒有黑色視窗）
     ├─ Edge --app 視窗                   使用者看到的介面，關掉視窗＝整個程式結束
     ├─ 網頁伺服器 127.0.0.1:8765         介面（FastAPI＋WebSocket）
     └─ engines\rvc\runtime\python.exe   變聲引擎（RVC），127.0.0.1:9890（TCP；被系統保留時自動換一個）
```

- `start.bat`：跟 exe 一樣，但用有黑色主控台的 `python.exe`，可以**直接看到即時輸出**，除錯時很好用。黑色視窗關掉程式也會結束。
- 變聲引擎在第一次需要時才自動啟動；主程式不管怎麼結束，引擎都會一起被關掉（Windows Job Object）。
- 同一時間只會開一份：再雙擊 exe 只會把原本的視窗拉到前面。
- 只接受本機連線（127.0.0.1），沒有對外開放任何連接埠，不需要開防火牆。

### 3.2 資料夾

| 路徑 | 內容 | 壞掉時 |
| --- | --- | --- |
| `變聲裊器.exe` | 啟動程式 | 被防毒刪掉 → 重新解壓或改用 `start.bat` |
| `start.bat` | 有主控台的啟動方式 | |
| `runtime\` | 主程式的 Python 3.12（可攜版） | 重新解壓 |
| `engines\rvc\` | 變聲引擎＋它自己的 Python 3.9、PyTorch（CUDA 12.8） | 重新解壓 |
| `engines\yt-dlp\` | 音效板「從網址新增」用的下載工具 | 重新解壓 |
| `app\`、`rvc_bridge\`、`main.py`、`config.yaml` | 程式本體 | 重新解壓 |
| `voices\` | 聲音（每個一個資料夾：`voice.yaml`＋`rvc\*.pth`＋`rvc\added_*.index`） | **使用者的資料，不要刪** |
| `drivers\VBCABLE_Driver_Pack45\` | VB-CABLE 官方安裝檔 | |
| `data\prefs.json` | 選的麥克風、輸出裝置、音量、側音、快捷鍵、設定引導做完沒（`setup_done`） | 可以刪，會回到預設並重跑設定引導 |
| `data\overrides.json` | 每個聲音在介面上調的音高、快捷鍵 | 刪了音高回到預設 |
| `data\webview\` | Edge 視窗的設定檔 | 可以刪，視窗怪怪的時候試試 |
| `data\sounds\`、`data\takes\` | 音效板、存成音檔 | **使用者的資料，不要刪** |
| `data\trash\` | 刪掉的聲音（7 天後自動清） | |
| `data\convert\`、`data\ytdl-cache\` | 暫存、快取 | 可以刪（程式關著時） |
| `logs\` | 紀錄檔，**排查問題第一個看這裡** | |

### 3.3 紀錄檔（`logs\`）

| 檔案 | 內容 |
| --- | --- |
| `app.log` | 主程式這次執行的輸出（用 exe 開時才有；用 `start.bat` 開時輸出在黑色視窗） |
| `app.prev.log` | 上一次執行的 `app.log` |
| `rvc.log` | 變聲引擎的輸出：載入模型、顯示卡、CUDA 錯誤、推論時間都在這 |

`rvc.log` 有緩衝，剛發生的事可能要等一下才寫進去。

---

## 4. 排查流程

### 步驟 1：問清楚症狀

請使用者回答（或自己看）：
1. 卡在哪裡？雙擊沒反應／跳出錯誤對話框／視窗開了但畫面上有紅字或黃色橫幅／都正常但 Discord 的人聽不到／聲音斷斷續續／某個功能不行。
2. 畫面上的錯誤文字**原文**（請他截圖或照抄）。
3. 顯示卡型號、資料夾放在哪裡（完整路徑）。

### 步驟 2：蒐集資訊

在程式資料夾裡開 PowerShell（檔案總管進到資料夾 → 網址列輸入 `powershell` 按 Enter），執行：

```powershell
# 顯示卡、驅動版本
nvidia-smi

# 資料夾路徑是不是純英文（應該回 True）
[bool]((Get-Location).Path -match '^[\x00-\x7F]+$')

# 必要的檔案在不在（全部應該是 True）
'變聲裊器.exe','runtime\python.exe','runtime\pythonw.exe','engines\rvc\runtime\python.exe','main.py','config.yaml' |
  ForEach-Object { "{0,-35} {1}" -f $_, (Test-Path $_) }

# 最近的紀錄
Get-Content logs\app.log -Tail 80 -Encoding utf8
Get-Content logs\rvc.log -Tail 80 -Encoding utf8

# 連接埠有誰在用（8765 介面、9890 變聲引擎）
Get-NetTCPConnection -LocalPort 8765,9890 -ErrorAction SilentlyContinue |
  Select-Object LocalPort, State, OwningProcess, @{n='程式';e={(Get-Process -Id $_.OwningProcess).Path}}

# 這個資料夾的 Python 行程還有沒有在跑
Get-Process python, pythonw -ErrorAction SilentlyContinue | Select-Object Id, Path, StartTime
```

### 步驟 3：用有主控台的方式開，看即時輸出

先確認程式沒有開著（關掉視窗，等 10 秒），然後雙擊 `start.bat`，或：

```powershell
cmd /c start.bat
```

黑色視窗會印出每一步，出錯時會停住讓人看到原因。把畫面上的文字（特別是 `[錯誤]` 開頭、`Traceback` 開頭的整段）拿來分析。

### 步驟 4：單獨測變聲引擎

如果懷疑是顯示卡／PyTorch 的問題：

```powershell
# PyTorch 看不看得到顯示卡（應該印出 True 和顯示卡名稱）
engines\rvc\runtime\python.exe -I -c "import torch; print(torch.__version__, torch.cuda.is_available()); print(torch.cuda.get_device_name(0)); print(torch.cuda.get_arch_list())"
```

- `torch.cuda.is_available()` 是 `False` → 驅動太舊或沒裝 NVIDIA 驅動（見 5.2）。
- 顯示卡名稱出來了但後面推論出現 `no kernel image is available for execution on the device` → 顯示卡架構不在 `get_arch_list()` 裡（這包涵蓋 sm_75～sm_120，即 GTX 16 到 RTX 50；比 GTX 16 舊的卡不支援）。

手動開變聲引擎看完整輸出（程式要先關掉，不然 9890 被佔用）：

```powershell
cmd /c scripts\start_rvc_server.bat
```

正常會停在等待連線的狀態；有錯誤會直接印出來。

### 步驟 5：列出音訊裝置

```powershell
runtime\python.exe -X utf8 scripts\list_devices.py
```

有標「← VB-Cable」的就是 VB-CABLE；完全沒有 → VB-CABLE 沒裝好（見 5.3）。

---

## 5. 常見問題與解法

### 5.1 打不開／跳出對話框

| 症狀或訊息 | 原因 | 解法 |
| --- | --- | --- |
| 「資料夾路徑有中文或特殊字元」 | 路徑不是純英文 | 整個資料夾搬到 `D:\voice-clone-live` 這種路徑。注意：OneDrive 同步的「桌面」「文件」也可能有問題，建議放 `D:\` 或 `C:\` 根目錄底下 |
| 雙擊後跳出「Windows 已保護您的電腦」 | exe 沒有數位簽章（SmartScreen） | 按「其他資訊」→「仍要執行」 |
| 雙擊後什麼都沒有、或 `變聲裊器.exe` 不見了 | 防毒軟體擋掉或刪掉 | 把整個資料夾加入防毒例外，重新解壓；或改用 `start.bat` |
| 解壓後第一次雙擊要等 10～20 秒才出現視窗 | 防毒第一次掃描新檔案 | 正常，等就好；第二次會快很多 |
| 「連接埠 8765 被別的程式佔用了」 | 有別的程式在用 8765 | 先重開機。還是不行：用步驟 2 的指令查是誰佔用；真的要改就把 `config.yaml` 的 `web_port` 改成別的數字（例如 8766），這是少數需要改設定檔的情況，請 AI 幫他改 |
| 「上一次開的變聲裊器還沒完全關掉，等了 2 分鐘」 | 前一份程式收尾卡住 | 重新開機；或在工作管理員結束所有路徑在這個資料夾裡的 `python.exe`／`pythonw.exe` |
| 「程式出錯關掉了」 | 主程式例外 | 看 `logs\app.log` 最後的 `Traceback` |
| `start.bat` 顯示「找不到 Python 環境」 | 沒有 `runtime\` | 解壓不完整，重新解壓。解壓建議用 7-Zip 或 WinRAR，解壓過程不要有錯誤 |
| 解壓時出現錯誤、檔案數量不對 | 壓縮檔下載不完整（約 5 GB） | 重新下載，確認檔案大小跟提供者的一樣 |

### 5.2 顯示卡、變聲引擎

畫面最上面出現顯示卡的常駐提示時，是程式啟動時用 `nvidia-smi` 檢查到問題（提示文字在 `app/gpu.py` 的 `check()`）：

| 橫幅內容 | 意思 | 解法 |
| --- | --- | --- |
| 沒有 NVIDIA 顯示卡 | `nvidia-smi` 跑不起來 | 不是 NVIDIA 卡就無法使用；是 NVIDIA 卡的話裝驅動 |
| 驅動太舊 | 低於 570.65 | 到 https://www.nvidia.com/zh-tw/drivers/ 裝最新的 Game Ready 或 Studio 驅動，重開機 |
| 顯示卡太舊 | 運算能力低於 7.5（GTX 10 系列以前） | 不支援 |

其他：

| 症狀或訊息 | 原因 | 解法 |
| --- | --- | --- |
| 「正在啟動變聲引擎」很久 | 第一次啟動要載入模型（新資料夾第一次約 30～60 秒，之後約 10 秒） | 等。超過 4 分鐘會報錯 |
| 「RVC 超過 240 秒還沒好」 | 引擎啟動卡住 | 看 `logs\rvc.log`；常見是防毒在掃描 `engines\rvc` 裡大量的檔案，把資料夾加入例外 |
| 「RVC 啟動失敗。最後一行：…」 | 引擎崩潰 | 看 `logs\rvc.log` 完整內容，再用步驟 4 檢查 |
| `rvc.log` 最後是 `srv.bind` 的 `PermissionError: [WinError 10013]` | 連接埠 9890 被 Windows 保留給 Hyper-V／WSL（`netsh interface ipv4 show excludedportrange protocol=tcp` 看得到） | 新版會自動改用別的連接埠（`app.log` 印「連接埠 9890 被系統保留或佔用，改用 …」）；舊版重新開機通常就好 |
| 「找不到 RVC（…python.exe）。engines 資料夾不完整…」、「找不到引擎資料夾」 | `engines\rvc` 不完整 | 重新解壓 |
| `rvc.log` 有 `CUDA out of memory` | 顯示記憶體不夠 | 關掉遊戲或其他吃顯卡的程式（瀏覽器硬體加速、錄影軟體也會吃）再試 |
| `rvc.log` 有 `CUDA error`、`no kernel image`、`cudaErrorInsufficientDriver` | 驅動太舊或顯示卡不支援 | 更新驅動；確認卡在支援清單內 |
| `rvc.log` 有 `DLL load failed`（torch、faiss 相關） | 檔案損壞或被防毒隔離 | 加防毒例外，重新解壓 |
| 選某個聲音時出錯、其他聲音正常 | 那個聲音的 `.pth` 壞了或不是 RVC v2 模型 | 換一個聲音試；那個聲音重新匯入 |
| 筆電：很慢或抓不到顯示卡 | 程式跑在內顯上 | Windows 設定 → 系統 → 顯示器 → 圖形，把 `engines\rvc\runtime\python.exe` 設成「高效能」；插電使用 |

### 5.3 VB-CABLE

| 症狀 | 解法 |
| --- | --- |
| 畫面頂端「找不到 VB-Cable」 | 按橫幅上的按鈕打開安裝檔資料夾 → 對 `VBCABLE_Setup_x64.exe` 按右鍵「以系統管理員身分執行」→「Install Driver」→ **重新開機** |
| 裝了還是找不到、或「VB-Cable 沒有收到測試音」 | 同樣以系統管理員身分執行安裝檔 → 「Remove Driver」→ 重開機 → 再「Install Driver」→ 重開機 |
| 「輸出」欄位下面提醒不是 VB-Cable | 設定 → 裝置 → 輸出，選「自動找 VB-Cable」或 `CABLE Input` |
| 使用者自己的喇叭聽到變聲（但 Discord 聽不到） | 輸出被設成喇叭，或沒裝 VB-CABLE 時退回系統預設。改成 VB-Cable |
| 電腦所有聲音都不見了 | Windows 的「預設播放裝置」被改成 CABLE Input 了（裝 VB-CABLE 時有時會發生）。Windows 音效設定把預設輸出改回耳機／喇叭。**本程式不需要**把 CABLE 設成系統預設 |

確認 Windows 有沒有裝好：

```powershell
Get-PnpDevice -Class AudioEndpoint, MEDIA -ErrorAction SilentlyContinue | Where-Object FriendlyName -match 'CABLE' | Select-Object Status, FriendlyName
```

裝置名稱說明：一般版是 `CABLE Input`（程式送進去）／`CABLE Output`（Discord 收）。A/B 版是 `CABLE-A Input`／`CABLE-A Output`，名稱有時會變亂碼，但括號裡有「VB-Audio Cable A」，程式靠這個認。

### 5.4 Discord 那邊聽不到、被切掉

依序檢查：
1. 程式畫面上，講話時音量條有沒有動？沒動 → 是麥克風問題（見 5.5）。
2. 程式「輸出」是不是 VB-Cable？
3. Discord → 使用者設定 → 語音與視訊：
   - **輸入裝置**：`CABLE Output (VB-Audio Virtual Cable)`（A/B 版選 `CABLE-A Output`）。不是 `CABLE Input`。
   - **回音消除：關掉**（最重要。沒關的話變聲後的聲音會被 Discord 當成回音切掉）。
   - 用 Discord 的「麥克風測試」自己聽聽看。
   - 還是會被切：噪音抑制選「無」、自動增益控制關掉。
   - 輸入模式如果是「按鍵發話」，要按 Discord 自己的發話鍵；建議改「語音啟動」並把靈敏度調低。
4. 太小聲：程式右邊「輸出音量」調大（最多 200%，太大會自動壓住不會爆音）。
5. 聽得到但沒有變聲：現在是「原始聲音」（每次打開程式都是），在左邊選一個聲音。完全聽不到：舞台上是不是切成了「存成音檔」？（存成音檔時不會送 Discord）

### 5.5 麥克風

| 症狀 | 解法 |
| --- | --- |
| 音量條完全不動 | ① 耳機／麥克風上的實體靜音鍵 ② 設定 → 裝置 → 麥克風選對裝置 ③ Windows 設定 → 隱私權與安全性 → 麥克風：「麥克風存取」和「讓桌面應用程式存取您的麥克風」都要開（設定引導裡有按鈕可以直接打開這頁） |
| 「存成音檔」錄完說檢查麥克風 | 錄到的是靜音，同上 |
| 插拔耳機後沒聲音 | 程式每 2 秒偵測一次裝置變化會自動重開；不行的話在設定裡重新選一次裝置，或關掉重開程式 |
| 選的裝置不見了 | 會先用系統預設，插回來自動換回去 |

### 5.6 變聲品質、延遲

| 症狀 | 解法 |
| --- | --- |
| 聲音斷斷續續、有空白 | 畫面上「每塊推論」數字變紅＝顯示卡跟不上。設定 → 進階：把「區塊長度」調長（例如 0.35～0.5），或「音高偵測」改 `pm`（快但音準差一點）。也關掉遊戲等吃顯卡的程式 |
| 延遲太大 | 區塊長度調短（顯示卡要跟得上） |
| 聲音太尖或太低沉 | 調音高（每個聲音分開記）。男生扮女生 +12 左右、女生扮男生 −12 左右 |
| 自己的耳機聽到回音、嘯叫 | 側音裝置設成了喇叭。側音只能用耳機 |
| 沒講話時有雜音、變聲後夾著怪聲 | 一直在的底噪（風扇、冷氣、電流聲）：打開「降低麥克風雜音」（RVC 推論前用 TorchGate 壓底噪，多 0.05 秒延遲，存在 `data\prefs.json` 的 `denoise`）。一下一下的（鍵盤）：進階裡把「靜音門檻」調高（例如 −45 dB） |

### 5.7 音效板

| 症狀 | 解法 |
| --- | --- |
| 新增音效時「變聲」不能選 | 聲音名單裡沒有任何有即時變聲模型的聲音，先匯入一個。「不變聲」不受影響 |
| 網址下載失敗 | 要有網路；私人影片、直播、超過 3 小時的不行。程式遇到不認得的錯誤會自動更新下載工具再試一次；防毒擋了 `engines\yt-dlp\yt-dlp.exe` 的話要加例外 |
| 「去掉背景音樂」不能開 | 下面有紅字寫原因，通常是 `engines\rvc\assets\uvr5_weights\` 不完整，重新解壓 |
| 轉換時講話不會變聲 | 正常，轉完會恢復 |
| 按了 Discord 聽不到 | 同 5.4，音效也是走同一個輸出 |

### 5.8 聲音（匯入、名單）

| 症狀 | 解法 |
| --- | --- |
| 匯入的聲音沒出現、或名單下面寫「不能用」 | 看寫的原因。每個聲音至少要有 `rvc\` 資料夾裡的 `.pth` 檔（RVC v2 模型）；名字是灰的、不能選＝這個聲音包裡沒有 RVC 模型，請提供聲音的人給一份有 `rvc\` 資料夾的 |
| 索引檔 | 只能用 `added_*.index`；`trained_*.index` 不能用 |
| 刪錯聲音 | 刪完當下按「復原」；或到 `data\trash\` 把資料夾搬回 `voices\`（7 天內） |
| 快捷鍵沒反應 | 設定 → 快捷鍵看有沒有紅字（被別的程式佔用）。遊戲用系統管理員身分執行時，一般權限的程式收不到按鍵 → 用系統管理員身分執行 `變聲裊器.exe` 試試 |

### 5.9 更新

程式打開時會到 GitHub Releases 檢查新版，使用者按「更新」才會安裝（`app\update.py` 下載到 `data\update\`，`app\apply_update.py` 等主程式結束後換檔、重開；新版 2 分鐘內開不起來就自動換回舊版）。過程寫在 `logs\update.log`。更新不會動 `data\`、`voices\`、`config.yaml`。

| 症狀 | 處理 |
| --- | --- |
| 「連不到更新伺服器」「下載更新時網路斷了」 | 檢查網路、公司或學校有沒有擋 GitHub，再試一次 |
| 「更新沒有成功，已經換回原本的版本」 | 看 `logs\update.log`，多半是防毒軟體鎖住檔案；把資料夾加進例外再試 |
| 「這一版換了變聲引擎」 | 要跟提供程式的人拿新的完整壓縮檔 |
| 「更新檔的簽章不對」 | 下載到的更新檔不是提供程式的人簽的（更新檔都用他的私鑰簽名，程式用 `app\update_key.pub` 驗證）。**不要**想辦法繞過，跟提供程式的人說一聲 |
| 「少了驗證更新檔的金鑰」 | `app\update_key.pub` 不見了，要拿新的完整壓縮檔 |
| 一直卡在「正在安裝更新」 | 關掉視窗，等 2 分鐘再雙擊「變聲裊器」；還是不行就重新開機 |

### 5.10 視窗、介面

| 症狀 | 解法 |
| --- | --- |
| 關掉視窗後程式就結束 | 這是設計：關視窗＝結束。要邊玩邊用就縮到最小 |
| 視窗空白、一直轉圈 | 關掉重開；還是一樣就（程式關著時）刪掉 `data\webview\` 再開 |
| 畫面上方「連不上程式」之類的橫幅 | 主程式已經結束或卡住，看 `logs\app.log` |
| 想重做設定引導 | 設定最下面「重新跑一次設定引導」；或程式關著時刪掉 `data\prefs.json`（裝置設定也會一起重設） |

---

## 6. 最後手段

依序：
1. 重新開機後再開一次。
2. 程式關著時，刪掉 `data\webview\`、`data\convert\`，再開。
3. 程式關著時，把 `data\prefs.json` 改名成 `prefs.json.bak`，再開（重新跑設定引導）。
4. 把 `voices\`、`data\` 備份到別處 → 整包重新解壓到新的純英文資料夾 → 把備份的 `voices\`、`data\` 放回去。
5. 都不行：在介面「設定」最下面按「回報問題」（打不開介面就用 `data\reports\` 裡最新的那個，或把 `logs\` 資料夾壓縮），加上錯誤畫面截圖，傳給提供程式的人。

---

## 7. 給 AI 的技術補充

- 主程式設定：`config.yaml`（pydantic 讀取，`app/config.py`）。使用者在介面上調的存在 `data\prefs.json`、`data\overrides.json`，會蓋過 `config.yaml`。
- 兩個 Python 環境：主程式 `runtime\`（3.12）、變聲引擎 `engines\rvc\runtime\`（3.9，torch 2.8 cu128）。引擎用 `-I -X utf8` 啟動，工作目錄在 `engines\rvc`。
- 啟動時的檢查在 `main.py`（路徑、只開一份、連接埠、顯示卡）；引擎啟動與錯誤訊息在 `app/engines.py`；顯示卡檢查在 `app/gpu.py`；變聲引擎在 `rvc_bridge/rvc_server.py`。
- 已知的坑：
  - faiss 在 Windows 讀不了中文路徑，所以整個資料夾必須是純英文路徑。
  - 引擎的 `runtime\Lib\site-packages\*.pth` 若有寫死的絕對路徑會出事；這包已改成相對路徑，不要動。
  - RVC 即時推論模組會多開一個子行程；主程式強制結束後如果還有殘留的 `python.exe`（路徑在 `engines\rvc\runtime\`），可以直接結束它。
  - Windows MME 裝置名稱會被截到 31 字，程式存的是 WASAPI 的完整名稱。
- 修改程式碼是最後手段；如果真的要改，改完請告訴使用者改了什麼，並建議他回報給提供程式的人。
