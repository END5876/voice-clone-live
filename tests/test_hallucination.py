"""Whisper 幻覺句型過濾（不需要模型）。輸入都是實測時 Whisper 在靜音、底噪、鍵盤聲上真的生出來的句子。"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.hallucination import HallucinationFilter, speech_units  # noqa: E402

F = HallucinationFilter(prompt="以下是繁體中文的 Discord 聊天。")


@pytest.mark.parametrize("text", [
    "優優獨播劇場——YoYo Television Series Exclusive",
    "请不吝点赞 订阅 转发 打赏支持明镜与点点栏目",
    "請不吝點贊 訂閱 轉發 打賞支援明鏡與點點欄目",
    "中文字幕志願者 李宗盛",
    "中文字幕志愿者 杨栋梁",
    "字幕由Amara.org社群提供",
    "謝謝觀看",
    "感謝您的收看!",
    "Thank you for watching.",
    "ご視聴ありがとうございました",
    "以下是繁體中文的 Discord 聊天。",
])
def test_known_hallucinations_are_dropped(text):
    out, why = F.clean(text)
    assert out is None and why


@pytest.mark.parametrize("text", [
    "謝謝",                           # 真的會講的話不能擋（沒人聲的情況交給 VAD）
    "謝謝大家",
    "這部電影沒有字幕",
    "你有訂閱那個實況主嗎",
    "下次再見啦",
    "今天晚上要不要一起打排位",
    "好啊",
])
def test_normal_chat_is_kept(text):
    assert F.clean(text) == (text, "")


def test_trailing_hallucination_is_trimmed_but_speech_kept():
    out, _ = F.clean("等我一下我去倒水。謝謝觀看")
    assert out == "等我一下我去倒水"
    out, _ = F.clean("好啊 優優獨播劇場——YoYo Television Series Exclusive")
    assert out == "好啊"                  # 真的講的兩個字要留下
    assert F.clean("嗯。謝謝觀看")[0] is None   # 刪掉後只剩一個字，不像一句話


def test_user_blacklist_drops_whole_sentence():
    f = HallucinationFilter(["明鏡新聞"])
    assert f.clean("歡迎收看明鏡新聞")[0] is None
    assert f.clean("今天天氣不錯")[0] == "今天天氣不錯"


def test_speech_units_counts_cjk_chars_and_english_words():
    assert speech_units("今天 play 一下 LOL!") == 6
    assert speech_units("…，。") == 0
