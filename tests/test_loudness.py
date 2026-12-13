"""自動平衡音量：原始聲音、變聲、語音克隆、音效板都調到差不多的響度。"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.loudness import TARGET_LUFS, Leveler, level_clip, measure  # noqa: E402
from app.sounds import SoundBank, write_wav  # noqa: E402

SR = 48000


def _speech(sec, amp, seed=0):
    """像講話的訊號：一個一個音節（有聲／小聲交替），有低頻也有高頻。"""
    rng = np.random.default_rng(seed)
    t = np.arange(int(sec * SR)) / SR
    env = (np.sin(2 * np.pi * 3 * t) > 0) * 0.8 + 0.2
    x = env * (np.sin(2 * np.pi * 180 * t) + 0.5 * np.sin(2 * np.pi * 900 * t) + 0.3 * rng.standard_normal(len(t)))
    return (amp * x).astype(np.float32)


def _noise(sec, amp=0.001, seed=1):
    return (amp * np.random.default_rng(seed).standard_normal(int(sec * SR))).astype(np.float32)


def _run(lv, x, chunk):
    return np.concatenate([lv(SR, x[i:i + chunk]) for i in range(0, len(x), chunk)])


def test_leveler_brings_quiet_and_loud_voices_to_the_same_loudness():
    # 10 ms 小塊（原始聲音）和 0.25 秒區塊（即時變聲）都要能用
    for chunk in (480, 12000):
        outs = []
        for amp in (0.05, 0.1, 0.5):
            lv = Leveler()
            x = np.concatenate([_noise(1), _speech(6, amp), _noise(3), _speech(2, amp)])
            y = _run(lv, x, chunk)
            late = measure(y[5 * SR:7 * SR], SR)
            after_pause = measure(y[10 * SR:12 * SR], SR)
            assert abs(late - TARGET_LUFS) < 1.5, (chunk, amp, late)
            assert abs(after_pause - TARGET_LUFS) < 1.5, (chunk, amp, after_pause)   # 停頓後不用重新適應
            outs.append(late)
        assert max(outs) - min(outs) < 1.5


def test_leveler_does_not_pump_up_noise_in_pauses():
    lv = Leveler()
    x = np.concatenate([_speech(4, 0.1), _noise(3)])
    y = _run(lv, x, 480)
    gain_in_pause = np.sqrt(np.mean(y[5 * SR:7 * SR] ** 2)) / np.sqrt(np.mean(x[5 * SR:7 * SR] ** 2))
    gain_in_speech = np.sqrt(np.mean(y[3 * SR:4 * SR] ** 2)) / np.sqrt(np.mean(x[3 * SR:4 * SR] ** 2))
    assert gain_in_pause <= gain_in_speech * 1.05, "停頓時增益要維持，不能把底噪拉大"
    # 只有底噪（還沒講話）：完全不動
    lv = Leveler()
    n = _noise(2)
    assert np.allclose(_run(lv, n, 480), n)


def test_leveler_gain_is_bounded_and_smooth():
    lv = Leveler()
    y = _run(lv, _speech(6, 0.003), 480)    # 非常小聲：最多拉 MAX_DB，不硬拉到目標
    assert lv.gain_db <= Leveler.MAX_DB + 1e-6
    assert np.abs(np.diff(y)).max() < 0.05, "增益變化要平滑，不能喀一聲"


def test_leveler_off_passes_through_and_reset_readapts():
    lv = Leveler()
    _run(lv, _speech(4, 0.5), 480)
    assert lv.gain_db < -5
    lv.enabled = False
    x = _speech(1, 0.5)
    y = _run(lv, x, 480)
    assert np.allclose(y[480:], x[480:], atol=1e-6), "關掉就照原本的音量（第一塊內滑順地回到原音量）"
    lv.enabled = True
    lv.reset()                              # 換成本來就小聲的聲音：很快調上來
    y = _run(lv, _speech(3, 0.05, seed=2), 480)
    assert abs(measure(y[2 * SR:], SR) - TARGET_LUFS) < 2


def test_level_clip_ignores_silence_and_caps_peaks():
    x = _speech(3, 0.05)
    x[:SR] = 0                              # 開頭一秒沒聲音：不能因此拉得比較大聲
    y = level_clip(x, SR)
    assert abs(measure(y, SR) - TARGET_LUFS) < 0.5
    assert np.abs(y).max() <= 0.95 + 1e-6
    assert np.array_equal(level_clip(np.zeros(SR, np.float32), SR), np.zeros(SR, np.float32))


def test_soundbank_levels_old_sounds_when_playing(tmp_path):
    """舊版存的音效（用別的方法調過音量）：播的時候用現在這套再調一次，跟講話一樣大聲。"""
    bank = SoundBank(tmp_path / "s")
    write_wav(tmp_path / "a.wav", SR, _speech(2, 0.1))
    d = bank.add(tmp_path / "a.wav", "x")
    write_wav(bank.path(d["id"]), SR, _speech(2, 0.6))     # 假裝是舊版存的、比較大聲的檔案
    bank._cache.clear()
    sr, x = bank.load(d["id"])
    assert abs(measure(x, sr) - TARGET_LUFS) < 1
    raw = SoundBank(tmp_path / "t", index="takes.json", normalize=False)   # 存成音檔：照原本音量
    t = raw.add(tmp_path / "a.wav", "y")
    write_wav(raw.path(t["id"]), SR, _speech(2, 0.6))
    raw._cache.clear()
    assert measure(raw.load(t["id"])[1], SR) > TARGET_LUFS + 5


def test_player_levels_voice_and_raw_separately():
    from app.player import Player

    p = Player("auto", None, silent=True)
    p.push(SR, _speech(3, 0.5))
    assert p.level_voice.gain_db < -5 and p.level_raw.gain_db == 0.0
    p.set_auto_level(False)
    assert not p.auto_level and not p.level_raw.enabled
