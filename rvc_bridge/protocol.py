"""voice-clone-live ↔ RVC 橋接伺服器的通訊格式（只用標準函式庫 + numpy，兩邊共用）。

每個訊框 = 1 byte 類型 + 4 byte 長度（little-endian）+ 內容
  b"J"  JSON（UTF-8）：控制指令、回覆、事件
  b"A"  音訊：float32 mono little-endian
"""
from __future__ import annotations

import json
import socket
import struct

import numpy as np

HEADER = struct.Struct("<cI")
JSON = b"J"
AUDIO = b"A"
MAX_FRAME = 64 * 1024 * 1024


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("連線中斷")
        buf += chunk
    return bytes(buf)


def recv_frame(sock: socket.socket) -> tuple[bytes, bytes]:
    kind, size = HEADER.unpack(recv_exact(sock, HEADER.size))
    if size > MAX_FRAME:
        raise ConnectionError(f"訊框太大：{size}")
    return kind, recv_exact(sock, size)


def send_frame(sock: socket.socket, kind: bytes, payload: bytes):
    sock.sendall(HEADER.pack(kind, len(payload)) + payload)


def send_json(sock: socket.socket, obj: dict):
    send_frame(sock, JSON, json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def send_audio(sock: socket.socket, pcm: np.ndarray):
    send_frame(sock, AUDIO, np.ascontiguousarray(pcm, dtype="<f4").tobytes())


def decode_json(payload: bytes) -> dict:
    return json.loads(payload.decode("utf-8"))


def decode_audio(payload: bytes) -> np.ndarray:
    return np.frombuffer(payload, dtype="<f4").astype(np.float32)
