"""裝置：原始聲音那一路收音、VB-Cable 測試、換裝置、插拔後重新打開。"""
from __future__ import annotations

import threading
import time
import traceback

class DevicesMixin:
    # ================= 原始聲音 =================
    def set_raw(self, on: bool, quiet: bool = False):
        """打開：另開一路麥克風直接送到輸出（不變聲）；關掉：回到目前模式的聲音。"""
        on = bool(on)
        if on == self.raw:
            return
        if on:
            self._open_raw()
            self.raw = True
            if self.output == "file":           # 原始聲音只有即時播放，沒有東西可以存
                self.output = "live"
                self._apply_output()
            self.segmenter.ui_pressed.clear()
            if self.pipeline:
                self.pipeline.cancel_current(quiet=True)
            self.player.clear()
            self.log("info", "原始聲音：麥克風的原音直接送出去，沒有變聲")
        else:
            self._close_raw()
            self.raw = False
            self.player.clear()
            if self.mode == "rvc" and self.rvc.ready:
                self._job(self.rvc.reset)       # 丟掉開原始聲音之前累積的半個區塊
            if not quiet:
                v = self.voices.current
                self.log("info", f"改回{v.name}的聲音" if v else "關掉原始聲音")
        self.push_state()

    def start_raw(self):
        """程式剛打開：先用原始聲音，選了聲音才變聲。還沒插麥克風的話先維持開著，插上（rescan_devices）或
        換麥克風（_reopen_raw）時就會接上；有麥克風卻打不開才退回變聲。"""
        try:
            self.set_raw(True)
        except ValueError as e:
            if self.capture is None or getattr(self.capture, "_stream", True) is None:
                self.raw = True                 # 找不到麥克風的錯誤 main.py 已經提示過了
            else:
                self.log("error", f"沒辦法用原始聲音，現在是變聲：{e}")
            self.push_state()

    def toggle_raw(self):
        self.set_raw(not self.raw)

    def _open_raw(self):
        if self.capture is None or getattr(self.capture, "_stream", True) is None:
            raise ValueError("找不到麥克風。插上麥克風後在「設定 → 麥克風」選它")
        factory = self.passthrough_factory
        if factory is None:
            from ..audio_io import Passthrough as factory
        try:
            self._raw = factory(getattr(self.capture, "device", None), self.player)
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001 — PortAudio 的錯誤是英文
            raise ValueError(f"打不開麥克風，可能被其他程式獨佔或已經拔掉（{e}）") from e

    def _close_raw(self):
        r, self._raw = self._raw, None
        if r is not None:
            r.close()

    def _reopen_raw(self):
        """換了麥克風或輸出裝置：原始聲音那一路也要換過去（取樣率跟著新的輸出）。"""
        if not self.raw:
            return
        self._close_raw()
        try:
            self._open_raw()
        except ValueError as e:
            self.raw = False
            self.log("error", f"原始聲音關掉了：{e}")


    # ================= 裝置 =================
    def _output_is_cable(self) -> bool | None:
        name = getattr(getattr(self.player, "main", None), "name", "")
        if not name:
            return None
        from ..audio_io import _is_vb_cable_playback
        return _is_vb_cable_playback(name)

    def _discord_label(self) -> str:
        """Discord 輸入裝置該選哪個（看輸出的驅動名稱，A/B 版是 CABLE-A Output）；輸出不是 VB-Cable 就空字串。"""
        if not self._output_is_cable():
            return ""
        from ..audio_io import discord_input_label
        return discord_input_label(self.player.main.name)

    @staticmethod
    def _cable_bundled() -> bool:
        from ..audio_io import cable_setup_path
        return cable_setup_path() is not None

    def test_cable(self):
        """「輸出」旁的「測試」：播一段測試音，確認 VB-Cable 的另一端收得到。約 1.5 秒，在自己的執行緒跑。"""
        if self.cable_test["state"] == "running":
            return
        self.cable_test = {"state": "running", "text": ""}
        self.push_state()
        threading.Thread(target=self._run_cable_test, name="cable-test", daemon=True).start()

    def _run_cable_test(self):
        probe = self.cable_probe
        if probe is None:
            from ..audio_io import cable_loopback as probe
        try:
            ok, text = probe(self.player)
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            ok, text = False, f"測試時出錯：{e}"
        self.cable_test = {"state": "ok" if ok else "fail", "text": text}
        self.log("info" if ok else "error", f"輸出測試：{text}")
        self.push_state()

    def _set_device(self, k: str, choice):
        with self._dev_lock:
            self._set_device_locked(k, choice)

    # ---------- 插拔 ----------
    def start_device_watch(self, interval: float = 2.0, signature=None):
        """每 interval 秒看一次系統上的裝置名單（便宜的 winmm），連續兩次一樣且跟上次不同才重新打開，
        免得裝置還在列舉到一半。"""
        if signature is None:
            from ..audio_io import device_signature as signature
        try:
            applied = signature()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return
        if applied is None:
            return                                  # 不是 Windows：不偵測

        def loop():
            nonlocal applied
            last = applied
            while True:
                time.sleep(interval)
                try:
                    sig = signature()
                    if sig != applied and sig == last and self.rescan_devices():
                        applied = sig
                    last = sig
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
        threading.Thread(target=loop, name="device-watch", daemon=True).start()

    def _audio_busy(self) -> bool:
        """「測試」或「試一句」正在用自己開的串流，這時重新初始化會把它們關掉。"""
        return self.cable_test.get("state") == "running" or self._preview_out is not None

    def rescan_devices(self) -> bool:
        """插拔了裝置：全部關掉 → PortAudio 重新初始化 → 照使用者選的重新打開。
        回傳 False = 現在不方便（測試或試一句進行中），下次再試。"""
        from .. import audio_io
        with self._dev_lock:
            if self._audio_busy():
                return False
            try:
                before = audio_io.list_devices()
            except Exception:  # noqa: BLE001
                before = {"inputs": [], "outputs": []}
            was_raw = self.raw
            self._close_raw()
            if self.capture is not None:
                self.capture.stop()
            self.player.close()
            (self.pa_reinit or audio_io.reinit_portaudio)()
            sr_changed, notes = self.player.reopen()
            if self.capture is not None:
                note = self.capture.reopen()
                if note:
                    notes.insert(0, note)
            if was_raw:
                try:
                    self._open_raw()
                except ValueError as e:
                    self.raw = False
                    notes.append(f"原始聲音關掉了：{e}")
            try:
                after = audio_io.list_devices()
                self.cable_installed = audio_io.has_vb_cable()
            except Exception:  # noqa: BLE001
                after = {"inputs": [], "outputs": []}
            self.devices_rev += 1
        names = lambda d: {x["name"] for k in ("inputs", "outputs") for x in d[k]}   # noqa: E731
        added, gone = names(after) - names(before), names(before) - names(after)
        parts = ([f"插上了 {'、'.join(sorted(added))}"] if added else []) +                 ([f"拔掉了 {'、'.join(sorted(gone))}"] if gone else [])
        self.log("info", "裝置有變動：" + "；".join(parts) if parts else "裝置有變動，已重新連接")
        for n in notes:
            self.log("error" if "找不到" in n or "打不開" in n or "關掉" in n else "info", n)
        if sr_changed and self.mode == "rvc":
            self.rvc.loaded_key = None              # RVC 依輸出取樣率建緩衝，要重新載入
            self.set_status("loading")
            self._job(self._activate, "rvc")
        self.cable_test = {"state": "", "text": ""}
        self.push_state()
        return True

    def _set_device_locked(self, k: str, choice):
        try:
            if k == "input_device":
                if self.capture is None:
                    raise ValueError("收音還沒啟動")
                self.capture.set_device(choice)
                self.log("info", f"麥克風換成 {self.capture.name}")
            elif k == "monitor_device":
                self.player.set_monitor_device(choice or "default")
            else:
                sr_changed = self.player.set_main(choice or "auto")
                self.cable_test = {"state": "", "text": ""}   # 換了裝置，上次的測試結果不算數
                self.log("info", f"輸出裝置換成 {self.player.main.name}")
                if sr_changed and self.mode == "rvc":
                    self.rvc.loaded_key = None      # RVC 依輸出取樣率建緩衝，要重新載入
                    self.set_status("loading")
                    self._job(self._activate, "rvc")
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001 — PortAudio 的錯誤訊息是英文，換成看得懂的
            raise ValueError(f"打不開這個裝置，可能被其他程式獨佔或已經拔掉（{e}）") from e
        if k != "monitor_device":
            self._reopen_raw()
        self._save_prefs()
