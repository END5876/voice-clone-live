"""桌面外殼（app/desktop.py）：只開一份、連接埠檢查、紀錄檔、關掉視窗就結束、捷徑指向 exe。
不開真的 Edge、不在桌面建檔。"""
import socket
import subprocess
import sys
import time

import pytest

from app import desktop, winutil

win = pytest.mark.skipif(sys.platform != "win32", reason="只有 Windows")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@win
def test_single_instance_per_port():
    port = _free_port()
    code = ("import sys; sys.path.insert(0, '.'); from app import desktop; "
            f"print(desktop.single_instance({port}))")
    # 這個測試行程先拿到：第一份 True；另一個行程再要同一個連接埠就是 False，換一個連接埠又是 True
    assert desktop.single_instance(port) is True
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30).stdout.strip()
    assert out == "False"
    other = subprocess.run([sys.executable, "-c", code.replace(str(port), str(port + 1))],
                           capture_output=True, text=True, timeout=30).stdout.strip()
    assert other == "True"


@win
def test_take_over_after_first_instance_exits():
    """剛關掉視窗又馬上雙擊：原本那份還在結束時等著，結束了就接手（不是一直卡著、最後開一個連不上的視窗）。"""
    port = _free_port()
    holder = subprocess.Popen([sys.executable, "-c",
                               "import sys, time; sys.path.insert(0, '.'); from app import desktop; "
                               f"print(desktop.single_instance({port}), flush=True); time.sleep(2)"],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "True"
        code = ("import sys; sys.path.insert(0, '.'); from app import desktop; "
                f"first = desktop.single_instance({port}); now = desktop.take_over(0); "
                "later = desktop.take_over(10000); print(first, now, later)")
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30).stdout.split()
        assert out == ["False", "False", "True"]
    finally:
        holder.kill()


def test_port_free():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        assert desktop.port_free("127.0.0.1", s.getsockname()[1]) is False
    finally:
        s.close()
    assert desktop.port_free("127.0.0.1", _free_port()) is True


def test_redirect_output_keeps_previous_log(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    (tmp_path / "app.log").write_text("上一次", encoding="utf-8")
    log = desktop.redirect_output(tmp_path)
    try:
        print("這一次", flush=True)
        assert (tmp_path / "app.prev.log").read_text(encoding="utf-8") == "上一次"
        assert "這一次" in log.read_text(encoding="utf-8")
    finally:
        import faulthandler
        faulthandler.disable()
        sys.stdout.close()


def test_find_windows_ignores_other_titles():
    # 這台電腦上不會有標題剛好是這串的 Edge 視窗
    assert desktop.find_windows("變聲裊器-測試用不存在的視窗") == []
    assert desktop.focus_window("變聲裊器-測試用不存在的視窗") is False


def test_closing_window_quits(tmp_path):
    clients, closed, stop = set(), [], []
    desktop.watch_window_closed(clients, lambda: closed.append(1), lambda: bool(stop), grace=1.0)
    time.sleep(1.5)
    assert closed == []        # 還沒連上過：不算關掉（視窗還在開）
    clients.add(1)
    time.sleep(1)
    clients.clear()            # 關掉視窗
    deadline = time.time() + 5
    while not closed and time.time() < deadline:
        time.sleep(0.1)
    stop.append(1)
    assert closed == [1]


def test_short_reload_does_not_quit():
    clients, closed, stop = {1}, [], []
    desktop.watch_window_closed(clients, lambda: closed.append(1), lambda: bool(stop), grace=2.0)
    time.sleep(1)
    clients.clear()            # 重新整理：斷線一下馬上又連上
    time.sleep(1)
    clients.add(2)
    time.sleep(2.5)
    stop.append(1)
    assert closed == []


@win
def test_shortcut_points_to_exe_when_present(tmp_path, monkeypatch):
    seen = {}

    def fake_run(args, env, **kw):
        seen.update(env)
        return subprocess.CompletedProcess(args, 0, stdout="C:\\桌面\\變聲裊器.lnk".encode(), stderr=b"")

    monkeypatch.setattr(winutil.subprocess, "run", fake_run)
    winutil.create_desktop_shortcut(tmp_path)
    assert seen["VCL_TARGET"].endswith("start.bat") and seen["VCL_NAME"] == "變聲裊器.lnk"
    (tmp_path / "變聲裊器.exe").write_bytes(b"MZ")
    winutil.create_desktop_shortcut(tmp_path)
    assert seen["VCL_TARGET"].endswith("變聲裊器.exe") and seen["VCL_OLD"] == "voice-clone-live.lnk"
