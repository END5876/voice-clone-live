"""假的 GPT-SoVITS api_v2：回傳串流 wav（第一塊帶檔頭，之後只有 PCM），用來測試用戶端。"""
import json
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

SR = 32000


def wav_header(sr=SR, ch=1, bits=16, data_size=0xFFFFFFFF - 36):
    return (b"RIFF" + struct.pack("<I", 36 + data_size if data_size < 0xFFFFFFFF - 36 else 0xFFFFFFFF)
            + b"WAVE" + b"fmt " + struct.pack("<IHHIIHH", 16, 1, ch, sr, sr * ch * bits // 8, ch * bits // 8, bits)
            + b"data" + struct.pack("<I", data_size))


class Handler(BaseHTTPRequestHandler):
    requests = []
    weights = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/set_"):
            Handler.weights.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"success")
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Handler.requests.append(body)
        if body["text"] == "ERROR":
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"message":"bad"}')
            return
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.end_headers()
        # 0.5 秒 440Hz，切成 5 塊；第一塊帶檔頭，並刻意在奇數位元組處切開
        t = np.arange(SR // 2) / SR
        pcm = (np.sin(2 * np.pi * 440 * t) * 0.5 * 32767).astype("<i2").tobytes()
        payload = wav_header() + pcm
        cuts = [0, 45, 7001, 15003, 24001, len(payload)]
        try:
            for a, b in zip(cuts, cuts[1:]):
                self.wfile.write(payload[a:b])
                self.wfile.flush()
                time.sleep(0.05)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 用戶端中斷（測試取消功能）


def start(port=0):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"
