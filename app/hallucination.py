"""Whisper 幻覺過濾（純文字處理，不需要模型，方便測試）。

Whisper 在沒有人聲的音訊（按住說話卻沒講、呼吸聲、鍵盤聲、底噪）上，會生出訓練資料裡常見的字幕雜訊，
例如「優優獨播劇場——YoYo Television Series Exclusive」「請不吝點贊 訂閱 轉發 打賞支援明鏡與點點欄目」。
主要防線是 STT 前先用 VAD 確認有人聲；這裡是第二道：把已知的幻覺句型刪掉，剩下的不像一句話就整句略過。

句型只收「正常聊天幾乎不會講」的字幕雜訊；「謝謝」「拜拜」這類真的會講的不收，交給 VAD 擋。
"""
from __future__ import annotations

import re

from opencc import OpenCC

# 用簡體寫；比對前會把文字轉成簡體，所以繁體輸出也抓得到
_PATTERNS_SIMPLIFIED = [
    r"优优独播剧场[^。！？!?]*",
    r"YoYo Television Series Exclusive",
    r"请不吝点[赞讚][^。！？!?]*",
    r"(?:点赞|订阅|转发|打赏)(?:[\s、，,]*(?:点赞|订阅|转发|打赏|支持)){2,}[^。！？!?]*",
    r"明镜(?:与|和|及)点点[^。！？!?]*",
    r"(?:中文|简体|繁体)?字幕(?:由|提供|志愿者|制作|翻译|校对|组|君|by)[^。！？!?]*",
    r"字幕[^。！？!?]{0,12}(?:提供|志愿者|制作人)[^。！？!?]*",
    r"(?:谢谢|感谢)(?:大家|各位|您)?(?:的)?(?:收看|观看|观赏|收听)[^。！？!?]*",
    r"(?:本期|本集|今天的)?(?:视频|节目)(?:就)?(?:到此结束|到这里)[^。！？!?]*",
    r"欢迎(?:订阅|关注)[^。！？!?]*(?:频道|节目|栏目)",
    r"(?:www\.)?amara\.org[^。！？!?]*",
    r"Subtitles? by[^.!?]*",
    r"Thanks? (?:you )?for watching[.!]*",
    r"Please (?:like and )?subscribe[^.!?]*",
    r"ご視聴ありがとうございました[。！]*",
    r"チャンネル登録[^。！？]*",
    r"MING PAO[^.!?]*",
]
_UNIT = re.compile(r"[一-鿿぀-ヿ가-힯]|[A-Za-z0-9]+")
_t2s = OpenCC("t2s")


def speech_units(text: str) -> int:
    """說話量：一個中日韓字算 1、一個英文單字或數字算 1（標點、空白不算）。"""
    return len(_UNIT.findall(text))


class HallucinationFilter:
    def __init__(self, extra_blacklist: list[str] | None = None, prompt: str | None = None):
        pats = list(_PATTERNS_SIMPLIFIED)
        if prompt:
            pats.append(re.escape(_t2s.convert(prompt).strip("。. ")))   # Whisper 有時會把提示詞原樣吐回來
        # 句型也做一次簡體轉換：比對的文字轉過了（例如日文「視」會變「视」），兩邊才對得上
        self.patterns = [re.compile(_t2s.convert(p), re.IGNORECASE) for p in pats]
        self.blacklist = [_t2s.convert(b) for b in (extra_blacklist or []) if b]

    def clean(self, text: str) -> tuple[str | None, str]:
        """回傳（清理後的文字或 None, 略過的原因）。文字以原本的字形（繁或簡）回傳。"""
        if not text:
            return None, ""
        simp = _t2s.convert(text)
        if len(simp) != len(text):          # 轉換改變了長度（極少見），沒辦法對應位置，就只判斷整句
            simp_for_span = None
        else:
            simp_for_span = simp
        for b in self.blacklist:            # 使用者自訂的黑名單：出現就整句略過
            if b in simp:
                return None, f"符合黑名單「{b}」"
        spans = [m.span() for p in self.patterns for m in p.finditer(simp)]
        if not spans:
            return text, ""
        if simp_for_span is None:
            return None, "像是 Whisper 幻覺"
        keep = [True] * len(text)
        for a, b in spans:
            for i in range(a, b):
                keep[i] = False
        rest = "".join(c for c, k in zip(text, keep) if k).strip(" ,，、。.!！?？-—")
        if speech_units(rest) < 2:
            return None, f"像是 Whisper 幻覺（{text[:20]}）"
        return rest, ""
