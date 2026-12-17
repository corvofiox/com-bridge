# -*- coding: utf-8 -*-
"""0.5.27 全量审查修复的回归锁(并行审查 6 个子系统 → 逐条修 + 锁)。"""
from __future__ import annotations

import inspect
import socket
import threading
import time

import pytest


# --- audio_sync: 时间倒退不再死锁 ------------------------------------------

def test_clock_rate_estimator_note_backwards_does_not_deadlock():
    from com_bridge.audio_sync import ClockRateEstimator
    est = ClockRateEstimator()
    est.note(100.0, 1.0)
    done = []

    def run():
        est.note(50.0, 2.0)          # 时间倒退 > 1s → 复位分支
        done.append(1)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(2.0)
    assert done == [1], "note() 时间倒退时自锁死了(旧实现 reset() 重入同一把锁)"
    for i in range(1, 30):
        est.note(50.0 + i * 0.5, 2.0 + i * 24)
    assert est.slope() is not None


def test_envelope_rate_estimator_recovers_after_time_reversal():
    from com_bridge.audio_sync import EnvelopeRateEstimator
    est = EnvelopeRateEstimator(bucket_s=1.0, buckets=4, min_buckets=1,
                                reset_gap_s=5.0)
    est.note(100.0, 0.0)
    est.note(102.0, 200.0)
    est.note(50.0, 0.0)              # 倒退
    for i in range(1, 6):
        est.note(50.0 + i, 50.0 * i)
    assert est.slope() is not None


# --- transport -------------------------------------------------------------

class _FakeSock:
    """模拟 TCP 套接字: 按块返回数据, 用尽后 raise socket.timeout。"""

    def __init__(self, chunks):
        self.chunks = list(chunks)

    def recv(self, n):
        if not self.chunks:
            raise socket.timeout("timeout")
        return self.chunks.pop(0)[:n]


def _mk_client(chunks):
    from com_bridge.transport import ControlClient
    c = ControlClient.__new__(ControlClient)
    c._sock = _FakeSock(chunks)
    c._rxbuf = b""
    return c


def test_recv_line_keeps_leftover_bytes():
    c = _mk_client([b"LINE1\nLINE2\n"])
    assert c._recv_line() == "LINE1"
    assert c._recv_line() == "LINE2", "同一包里多出来的下一行不能丢"


def test_recv_shape_old_peer_shapeack_returns_none_without_blocking():
    c = _mk_client([b"SHAPEACK\n"])
    # 旧版对端只回 SHAPEACK: 必须立刻返回 None, 不能再读下一行(会超时抛错)
    assert c.recv_shape() is None


# --- clip_transfer ---------------------------------------------------------

def test_gesture_requires_left_click_after_right_click(monkeypatch):
    from com_bridge import clip_transfer as ct
    monkeypatch.setattr(ct, "_keys_now",
                        lambda: (False, False, False, False, False, False))
    now = time.monotonic()
    ct._last_vpaste = 0.0
    ct._last_rclick = now - 0.5
    ct._last_lclick = now - 1.0     # 左键在右键之前(旧点击) → 不算粘贴
    assert ct._is_paste_gesture() is False
    ct._last_lclick = now - 0.1     # 右键之后点了左键 → 粘贴
    assert ct._is_paste_gesture() is True
    ct._last_rclick = ct._last_lclick = 0.0


def test_failed_batch_is_not_swallowed(tmp_path, monkeypatch):
    from com_bridge import clip_transfer as ct
    b = tmp_path / "bfail"
    paths = [str(b / "x.bin")]
    ct.register_lazy_batch(str(b), paths, "ff", "127.0.0.1",
                           [{"name": "x.bin", "size": 1}])
    with ct._PENDING_LOCK:
        ct._PENDING[str(b)]["failed"] = True
    monkeypatch.setattr(ct, "pull_files", lambda *a, **k: (False, "x"))
    monkeypatch.setattr(ct.cb, "pending_paths", lambda: None)
    ct._inj_down.clear()
    try:
        ct.note_injected_key(0x11, True)
        assert ct.note_injected_key(0x56, True) is False, \
            "已经拉取失败的批次不能再吞 Ctrl+V(否则永远没反应)"
        ct.note_injected_key(0x56, False)
        ct.note_injected_key(0x11, False)
    finally:
        with ct._PENDING_LOCK:
            ct._PENDING.clear()
        ct._autopaste.update(batch=None, hwnd=0, until=0.0)


def test_sanitize_name_long_extension_bounded():
    from com_bridge import clip_transfer as ct
    for raw in ("a." + "x" * 300, "x" * 300, "b" * 250 + ".tar.gz"):
        out = ct.sanitize_name(raw)
        assert 0 < len(out) <= ct.MAX_NAME_LEN, (len(out), raw[:20])


def test_collect_sources_collision_keeps_dir(tmp_path):
    from com_bridge import clip_transfer as ct
    d1 = tmp_path / "p1" / "a.b"
    d2 = tmp_path / "p2" / "a.b"
    d1.mkdir(parents=True)
    d2.mkdir(parents=True)
    (d1 / "f").write_bytes(b"1")
    (d2 / "f").write_bytes(b"2")
    entries, _total, _w = ct.collect_sources([str(d1), str(d2)])
    names = [e["name"] for e in entries]
    assert names == ["a.b/f", "a.b/f (2)"], names


def test_receiver_file_data_bounded():
    from com_bridge import clip_transfer as ct
    src = inspect.getsource(ct.ClipInbox._handle)
    assert "文件数据超出声明长度" in src
    psrc = inspect.getsource(ct.pull_files)
    assert "文件帧重叠" in psrc


# --- hook ------------------------------------------------------------------

def test_set_relay_off_flushes_still_pressed_keys():
    from com_bridge.hook import EV_KEY, KEY_UP, LowLevelHook
    got = []
    h = LowLevelHook(on_key_event=lambda *a: got.append(a))
    h._relayed_down[0x41] = 30       # 模拟转发期间按下了 'A'
    h._relay = True
    h.set_relay(False)               # 交回主机 → 必须补发 KEY_UP
    h.drain_sync()
    assert any(g[0] == EV_KEY and g[1] == KEY_UP and g[2] == 0x41
               and g[3] == 30 for g in got), got


# --- cursor / audio --------------------------------------------------------

def test_wm_capturechanged_constant():
    from com_bridge import cursor
    assert cursor.WM_CAPTURECHANGED == 0x0215


def test_renderer_pending_cap_aligned():
    from com_bridge.audio import LoopbackRenderer
    src = inspect.getsource(LoopbackRenderer.write)
    assert "cap -= cap % self.block_align" in src


# --- paths -----------------------------------------------------------------

def test_is_writable_parallel_threads(tmp_path):
    from com_bridge import paths
    d = str(tmp_path / "wdata")
    res = []
    lock = threading.Lock()

    def run():
        r = paths._is_writable(d)
        with lock:
            res.append(r)

    ts = [threading.Thread(target=run) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5.0)
    assert len(res) == 8 and all(res)


def test_gesture_lb_realtime_fallback(monkeypatch):
    """0.5.28: 右键菜单里快速点左键 —— 20ms 轮询还没采到本次按下时,
    当前左键正按着(lb=True)必须当作粘贴(旧的 _last_lclick 还是右键前的值)。"""
    from com_bridge import clip_transfer as ct
    monkeypatch.setattr(ct, "_keys_now",
                        lambda: (False, True, False, False, False, False))
    now = time.monotonic()
    ct._last_vpaste = 0.0
    ct._last_rclick = now - 1.0
    ct._last_lclick = now - 5.0
    assert ct._is_paste_gesture() is True
    ct._last_rclick = ct._last_lclick = 0.0


def test_swallow_requires_current_clipboard_batch(tmp_path, monkeypatch):
    """0.5.28: 剪贴板不是那批(不匹配)时不再乱吞注入的 Ctrl+V。"""
    from com_bridge import clip_transfer as ct
    b = tmp_path / "bnc"
    paths = [str(b / "y.bin")]
    ct.register_lazy_batch(str(b), paths, "fy", "127.0.0.1",
                           [{"name": "y.bin", "size": 1}])
    monkeypatch.setattr(ct.cb, "pending_paths", lambda: None)
    monkeypatch.setattr(ct, "pull_files", lambda *a, **k: (False, "x"))
    ct._inj_down.clear()
    try:
        ct.note_injected_key(0x11, True)
        assert ct.note_injected_key(0x56, True) is False
        ct.note_injected_key(0x56, False)
        ct.note_injected_key(0x11, False)
    finally:
        with ct._PENDING_LOCK:
            ct._PENDING.clear()
        ct._autopaste.update(batch=None, hwnd=0, until=0.0)
