"""選用（介面叫「AI 整理句子」）：用本地 LLM（Ollama 的 OpenAI 相容 API）把語音辨識出來的口語整理成通順的句子。"""
from __future__ import annotations

import httpx

from .config import RewriteCfg

SYSTEM_TEMPLATE = """你是語音辨識的校稿員。輸入是語音辨識出來的一句口語，請整理成通順的句子。
規則：
- 修正明顯的同音錯字、斷句和標點
- 刪掉「嗯」「呃」「那個」「就是」這類贅詞，以及重複、講錯又改口的部分
- 意思和語氣完全不變，保留口語感；不能新增內容、不能回答問題、不能加解釋
- 本來就通順的話原樣輸出
- 只輸出整理後的句子，不要引號、不要前綴
{lang_rule}"""

LANG_RULES = {
    "zh": "- 用台灣繁體中文",
    "yue": "- 保留粵語口語，用繁體字",
    "en": "- 保持英文，不要翻譯",
    "ja": "- 保持日文，不要翻譯",
    "ko": "- 保持韓文，不要翻譯",
}
DEFAULT_RULE = "- 保持原本的語言，不要翻譯；中文用台灣繁體"


def system_prompt(lang: str) -> str:
    return SYSTEM_TEMPLATE.format(lang_rule=LANG_RULES.get(lang, DEFAULT_RULE))


NEED_OLLAMA = "AI 整理句子需要先安裝並打開 Ollama（ollama.com），開好之後再打開這個開關"


class Rewriter:
    CHECK_TIMEOUT_S = 3.0      # Windows 連沒人聽的連接埠約 2 秒才放棄
    WARMUP_TIMEOUT_S = 90.0    # Ollama 第一次用到模型才載入顯存，要等比較久

    def __init__(self, cfg: RewriteCfg):
        self.cfg = cfg
        self.http = httpx.Client(base_url=cfg.base_url, timeout=cfg.timeout_s)
        self.down = False      # 上一次是連不上（不是單純太慢）；Pipeline 看到會自動關掉

    def _chat(self, text: str, lang: str, timeout: float | None = None) -> str:
        r = self.http.post("/chat/completions", json={
            "model": self.cfg.model,
            "messages": [
                {"role": "system", "content": system_prompt(lang)},
                {"role": "user", "content": text},
            ],
            "temperature": 0.2,
            "max_tokens": self.cfg.max_tokens,
            "stream": False,
        }, **({"timeout": timeout} if timeout else {}))
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"].strip().strip("「」\"'")

    def check(self) -> str | None:
        """打開前確認：Ollama 連得上、有這個模型，順便把模型載入顯存。可以用回傳 None，不行回傳給使用者看的原因。"""
        model = self.cfg.model
        try:
            r = self.http.get("/models", timeout=self.CHECK_TIMEOUT_S)
        except httpx.TransportError:
            return NEED_OLLAMA
        if r.status_code == 200:
            try:
                ids = {m.get("id", "") for m in r.json().get("data", [])}
            except ValueError:
                ids = None
            if ids is not None and model not in ids and f"{model}:latest" not in ids:
                return f"Ollama 裡還沒有 {model} 模型。在命令提示字元執行 ollama pull {model}，下載完再打開這個開關"
        elif r.status_code != 404:      # 很舊的 Ollama 沒有 /models，交給下面的實際呼叫判斷
            return f"Ollama 沒有正常回應（{r.status_code}），把 Ollama 關掉重開再試一次"
        try:
            self._chat("嗯那個你好", "zh", timeout=self.WARMUP_TIMEOUT_S)
        except httpx.TransportError:
            return NEED_OLLAMA
        except httpx.HTTPStatusError as e:
            return f"Ollama 沒辦法執行 {model}（{e.response.status_code}），確認模型名稱和顯卡記憶體夠不夠"
        except (KeyError, IndexError, ValueError):
            return f"Ollama 回傳的格式看不懂，確認 config.yaml 的 rewrite.base_url 是 Ollama 的 /v1 位址"
        self.down = False
        return None

    def rewrite(self, text: str, lang: str = "zh") -> str | None:
        """回傳整理後的句子；失敗或逾時回傳 None（呼叫端改用原句）。"""
        try:
            out = self._chat(text, lang)
            self.down = False
            return out or None
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            self.down = True
            print(f"[整理句子] 連不到 Ollama：{e.__class__.__name__}", flush=True)
            return None
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
            print(f"[整理句子] 失敗，改用原句：{e.__class__.__name__}", flush=True)
            return None
