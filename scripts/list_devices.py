"""列出所有音訊裝置，找麥克風和 VB-Cable 的名稱填進 config.yaml。"""
import sys

import sounddevice as sd

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

apis = sd.query_hostapis()
print(f"{'#':>3}  {'類型':<6} {'Host API':<20} 名稱")
print("-" * 72)
for i, d in enumerate(sd.query_devices()):
    kinds = []
    if d["max_input_channels"] > 0:
        kinds.append("輸入")
    if d["max_output_channels"] > 0:
        kinds.append("輸出")
    mark = "  ← VB-Cable" if "CABLE" in d["name"] else ""
    print(f"{i:>3}  {'/'.join(kinds):<6} {apis[d['hostapi']]['name']:<20} {d['name']}{mark}")

print("\n預設輸入：", sd.query_devices(kind="input")["name"])
print("預設輸出：", sd.query_devices(kind="output")["name"])
if not any("CABLE" in d["name"] for d in sd.query_devices()):
    print("\n⚠ 沒看到 VB-Cable，請先到 https://vb-audio.com/Cable/ 安裝後重開機")
