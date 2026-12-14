"""用無頭 Edge 檢查「只有即時變聲」版本的介面（開發用）。先開 scripts\\dev\\ui_fake_server.py。

    .venv\\Scripts\\python -X utf8 -W ignore::DeprecationWarning scripts\\dev\\ui_check_rvc_only.py http://127.0.0.1:8796

用 DevTools 協定（9333）操作；截圖存在 data\\ui-check\\。2026-12-04 22/22 通過。
"""
import atexit, base64, json, shutil, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path
from websockets.sync.client import connect

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8796"
OUT = Path(__file__).resolve().parents[2] / "data" / "ui-check"
OUT.mkdir(parents=True, exist_ok=True)
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
# 每次的 Edge 設定檔約 0.4–0.8 GB：統一放這裡，開始前先清掉之前沒刪乾淨的
PROF_ROOT = Path(tempfile.gettempdir()) / "vcl-ui-edge"
PROF_ROOT.mkdir(exist_ok=True)
for old in PROF_ROOT.iterdir():
    shutil.rmtree(old, ignore_errors=True)
prof = tempfile.mkdtemp(prefix="edge-", dir=PROF_ROOT)
edge = subprocess.Popen([EDGE, "--headless=new", "--remote-debugging-port=9333", f"--user-data-dir={prof}",
                         "--window-size=1280,900", "--no-first-run",
                         # 沒有這個，Edge 會自己換成另一個行程，下面關到的就只是空殼，真正的 Edge 一直留著
                         "--edge-skip-compat-layer-relaunch", "about:blank"])


def close_edge():
    """中途出錯也會執行；關完確認真的沒有留下來的 Edge。程式結束時不能開新執行緒，所以不要用 capture_output。"""
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(edge.pid)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    find = ("@(Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{Path(prof).name}*' }}).Count")
    left = ""
    for _ in range(5):
        left = subprocess.run(["powershell", "-NoProfile", "-Command", find],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.strip()
        if left == "0":
            break
        time.sleep(0.5)
    if left != "0":
        print(f"[注意] 還有 {left or '不明數量的'} 個測試用的 Edge 沒關掉（{prof}）", flush=True)
    # Edge 剛結束時檔案可能還被佔著，一次刪不掉：重試，真的刪不掉就說出來（下次執行開頭會再清）
    for _ in range(10):
        shutil.rmtree(prof, ignore_errors=True)
        if not Path(prof).exists():
            break
        time.sleep(0.5)
    else:
        print(f"[注意] 測試用的 Edge 設定檔刪不掉，下次執行時會再清：{prof}", flush=True)


atexit.register(close_edge)
for _ in range(50):
    try:
        tabs = json.loads(urllib.request.urlopen("http://127.0.0.1:9333/json").read()); break
    except Exception:
        time.sleep(0.2)
ws = connect([t for t in tabs if t["type"] == "page"][0]["webSocketDebuggerUrl"], max_size=50_000_000)
n = 0


def cdp(method, **params):
    global n
    n += 1
    ws.send(json.dumps({"id": n, "method": method, "params": params}))
    while True:
        m = json.loads(ws.recv())
        if m.get("id") == n:
            return m.get("result", {})


def js(expr):
    r = cdp("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
    if "exceptionDetails" in r:
        raise RuntimeError(r["exceptionDetails"])
    return r["result"].get("value")


def wait(expr, t=8):
    end = time.time() + t
    while time.time() < end:
        try:
            if js(expr):
                return True
        except RuntimeError:          # 頁面還沒載入完
            pass
        time.sleep(0.1)
    return False


def state():
    return json.loads(urllib.request.urlopen(URL + "/api/state").read())


def shot(name):
    (OUT / name).write_bytes(base64.b64decode(cdp("Page.captureScreenshot")["data"]))


results = []


def check(label, ok):
    results.append((label, bool(ok)))
    print(("OK  " if ok else "FAIL") + "  " + label, flush=True)


cdp("Page.enable")
cdp("Page.navigate", url=URL)
check("設定引導出現", wait("!document.querySelector('#setup').hidden && document.body.classList.contains('rvc-only')"))
check("第 4 步叫「聽聽看」", wait("document.querySelectorAll('#su-steps .lb')[3]?.textContent === '聽聽看'"))
check("引導時維持即時變聲模式", state()["mode"] == "rvc")
# 略過前三步
for i in range(3):
    js("document.querySelector('#su-skip').click()")
    time.sleep(0.2)
check("到第 4 步", wait("!document.querySelector('.su-step[data-step=\"3\"]').hidden"))
check("標題是聽聽看", js("document.querySelector('#su-t-title').textContent") == "聽聽看")
check("沒有「唸出來」", js("document.querySelector('#su-say').hidden"))
check("有「開始聽」且可以按", wait("!document.querySelector('#su-listen-row').hidden && !document.querySelector('#su-listen').disabled"))
check("聲音只列有變聲模型的", js("[...document.querySelectorAll('#su-voices button')].map(b=>b.textContent).join(',')") == "Aya,Bob")
check("沒聽之前側音是關的", state()["settings"]["monitor"] is False)
shot("ui_rvc_step4.png")

js("document.querySelector('#su-listen').click()")
time.sleep(0.6)
s = state()["settings"]
check("按開始聽 → 側音打開到選的裝置", s["monitor"] is True and s["monitor_device"] == "default")
check("按鈕變成「停止」、問聽到了嗎", js("document.querySelector('#su-listen').textContent") == "停止" and js("!document.querySelector('#su-t-ask').hidden"))
shot("ui_rvc_listening.png")
js("document.querySelector('#su-t-no').click()"); time.sleep(0.2)
check("沒聽到 → 出現提示（含麥克風那條）", js("!document.querySelector('#su-t-nohear').hidden && !document.querySelector('.rv-tip').hidden"))
js("document.querySelector('#su-t-yes') && document.querySelector('#su-listen').click()"); time.sleep(0.6)
check("按停止 → 側音改回關閉", state()["settings"]["monitor"] is False)
js("document.querySelector('#su-listen').click()"); time.sleep(0.6)
js("document.querySelector('#su-t-yes').click()"); time.sleep(0.6)
check("聽到了 → 側音改回關閉、可以下一步", state()["settings"]["monitor"] is False and js("!document.querySelector('#su-next').disabled") and js("!document.querySelector('#su-t-ok').hidden"))
# 聽的時候按上一步也要改回來
js("document.querySelector('#su-listen').click()"); time.sleep(0.6)
check("再聽一次（側音開）", state()["settings"]["monitor"] is True)
js("document.querySelector('#su-back').click()"); time.sleep(0.6)
check("聽的時候按上一步 → 側音改回關閉", state()["settings"]["monitor"] is False)

# 完成引導，看正式介面
urllib.request.urlopen(urllib.request.Request(URL + "/api/setup", data=b'{"done":true}', method="POST",
                                              headers={"Content-Type": "application/json", "Origin": URL}))
check("正式介面出現", wait("document.querySelector('#setup').hidden"))
check("沒有模式切換", js("getComputedStyle(document.querySelector('#modes')).display") == "none")
js("document.querySelectorAll('details').forEach(d => d.open = true)"); time.sleep(0.3)
keys = js("document.querySelector('#keys').textContent")
check("快捷鍵沒有切換模式、AI 整理句子", "切換模式" not in keys and "AI 整理句子" not in keys and "換下一個聲音" in keys)
why = js("document.querySelector('.friend[data-key=\"carol\"]')?.dataset.why || ''")
check("只有語音克隆的聲音寫原因", "只有語音克隆" in why)
check("頁面沒有橫向溢出", js("document.documentElement.scrollWidth <= innerWidth"))
shot("ui_rvc_main.png")
cdp("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True); time.sleep(0.5)
check("手機寬度沒有橫向溢出", js("document.documentElement.scrollWidth <= innerWidth"))
shot("ui_rvc_mobile.png")

ws.close()
print(f"\n{sum(ok for _, ok in results)}/{len(results)} 通過")
