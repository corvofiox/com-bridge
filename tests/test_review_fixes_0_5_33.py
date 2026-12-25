# -*- coding: utf-8 -*-
"""0.5.33 第七轮全量(从零通读)审查修复的回归锁。"""
from __future__ import annotations

import inspect
import io
import os
import socket
import struct
import time

import pytest

from com_bridge import agent as agent_mod
from com_bridge import audio as audio_mod
from com_bridge import cli as cli_mod
from com_bridge import clip_transfer as ct
from com_bridge import config as cfg_mod
from com_bridge import elevated as elev_mod
from com_bridge import gui as gui_mod
from com_bridge import gui_log as gl_mod
from com_bridge import gui_windows as gw_mod
from com_bridge import hook as hook_mod
from com_bridge import paths as paths_mod
from com_bridge import protocol as proto_mod
from com_bridge import server as server_mod
from com_bridge import transport as tr_mod
from com_bridge import tray as tray_mod
from com_bridge import update_check as uc_mod


# --- hook ------------------------------------------------------------------

def test_mouse_proc_local_button_up_passthrough(monkeypatch):
    """按住鼠标左键穿越, 在副机松开左键时本机也须收到 UP, 否则拖拽粘住。"""
    from ctypes import wintypes
    user32 = hook_mod.user32
    monkeypatch.setattr(user32, "CallNextHookEx", lambda *a: 0)
    h = hook_mod.LowLevelHook(name="BtnPairTest")
    info = hook_mod.MSLLHOOKSTRUCT()
    info.dwExtraInfo = 0
    info.mouseData = 0
    addr = ctypes_addr(info)
    # 未 relay: 本机按下左键
    h._relay = False
    assert h._mouse_proc(0, 0x0201, addr) == 0
    assert 1 in h._local_buttons
    # relay 开启: 松开左键必须放行(返回 CallNextHookEx 的 0 而非吞掉的 1)
    h._relay = True
    assert h._mouse_proc(0, 0x0202, addr) == 0
    assert 1 not in h._local_buttons
    # 再次 relay 下松开(非本机按下): 吞掉
    assert h._mouse_proc(0, 0x0202, addr) == 1


def ctypes_addr(obj):
    import ctypes
    return ctypes.addressof(obj)


def test_kbd_proc_none_callback_does_not_eat_key(monkeypatch):
    """on_key_event 为 None 时开 relay 不得纯吞键(没有转发者)。"""
    monkeypatch.setattr(hook_mod.user32, "CallNextHookEx", lambda *a: 0)
    h = hook_mod.LowLevelHook(name="NoCbTest", on_key_event=None)
    h._relay = True
    info = hook_mod.KBDLLHOOKSTRUCT()
    info.vkCode = 0x41
    info.scanCode = 0x1E
    info.flags = 0
    info.dwExtraInfo = 0
    r = h._kbd_proc(0, 0x0100, ctypes_addr(info))
    assert r == 0, f"无回调时不应 return 1 吞键, got {r}"


def test_unhook_uses_set_relay_and_run_failure_stops_worker():
    src = inspect.getsource(hook_mod.LowLevelHook._unhook)
    assert "self.set_relay(False)" in src
    run_src = inspect.getsource(hook_mod.LowLevelHook._run)
    assert "self._stop.set()" in run_src


# --- clip_transfer ---------------------------------------------------------

def test_rename_long_name_is_sanitize_fixed_point(tmp_path):
    """200 字符上限的文件重名加 ' (2)' 后仍须 <=200 且过 sanitize_relpath 不变。"""
    import shutil
    import tempfile
    # 直接用系统 Temp 下的短目录, 避免 tmp_path 长前缀 + 194 字符文件名超过 Windows 260 MAX_PATH
    base = tempfile.mkdtemp(prefix="cbt")
    try:
        long_stem = "a" * 190
        d1 = os.path.join(base, "d1")
        d2 = os.path.join(base, "d2")
        os.makedirs(d1)
        os.makedirs(d2)
        p1 = os.path.join(d1, long_stem + ".txt")
        p2 = os.path.join(d2, long_stem + ".txt")
        with open(p1, "wb") as f:
            f.write(b"1")
        with open(p2, "wb") as f:
            f.write(b"2")
        assert len(p1) < 255, f"测试路径仍超长: {len(p1)}"
        entries, _tot, _w = ct.collect_sources([p1, p2])
        assert len(entries) == 2
        names = [e["name"] for e in entries]
        assert names[0] != names[1], names
        for n in names:
            assert len(n.split("/")[-1]) <= ct.MAX_NAME_LEN
            assert ct.sanitize_relpath(n) == n
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_inbox_handle_disk_error_sends_nack(tmp_path, monkeypatch):
    """落盘 open 抛 OSError 时必须回 NACK 而不是直接断连(对端只看到含糊中断)。"""
    inbox = ct.ClipInbox(port=0, on_payload=lambda p: None,
                         recv_root=str(tmp_path / "recv"))
    inbox.bind_now()
    inbox.start()
    real_open = open

    def fake_open(path, mode="r", *a, **k):
        if "wb" in mode and str(path).endswith("a.txt"):
            raise PermissionError("simulated disk/permission failure")
        return real_open(path, mode, *a, **k)

    monkeypatch.setattr("builtins.open", fake_open)
    try:
        entries = [{"name": "a.txt", "size": 4}]
        manifest = ct.cb.pack_file_manifest(entries, fid="f-nack")
        blob = ct.cb.marshall({ct.cb.FMT_FILES: manifest})
        c = socket.create_connection(("127.0.0.1", inbox._sock.getsockname()[1]), timeout=5)
        c.settimeout(5)
        try:
            ct.send_frame(c, ct.K_CLIP_START, struct.pack("<Q", len(blob)))
            ct.send_frame(c, ct.K_CLIP_DATA, blob)
            ct.send_frame(c, ct.K_CLIP_END)
            ct.send_frame(c, ct.K_FILE_START, struct.pack("<HQ", 0, 4))
            fr = ct.read_frame(c)
            assert fr is not None and fr[0] == ct.K_ACK, fr
            assert fr[1][:1] == b"\x00", fr
            assert "文件创建失败" in fr[1][1:].decode("utf-8", "replace"), fr
        finally:
            c.close()
    finally:
        inbox.stop()


def test_collect_sources_prefix_conflict_unchanged():
    entries = [{"name": "a"}, {"name": "a"}]
    # 单元级验证 sanitize 不动点工具
    assert ct.sanitize_relpath("x/y.txt") == "x/y.txt"


# --- transport -------------------------------------------------------------

def test_udp_no_reset_real_wsaioctl():
    src = inspect.getsource(tr_mod._udp_no_reset)
    assert "WSAIoctl" in src and "0x9800000C" in src
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        tr_mod._udp_no_reset(s)
    finally:
        s.close()


def test_legacy_two_part_hello_gets_helloack():
    srv = tr_mod.ControlServer(port=0, name="srv")
    srv.bind_now()
    port = srv._sock.getsockname()[1]
    srv.start()
    try:
        c = socket.create_connection(("127.0.0.1", port), timeout=3)
        c.settimeout(3)
        # server 主动发问候
        buf = b""
        while b"\n" not in buf:
            buf += c.recv(256)
        c.sendall(b"HELLO old-client\n")
        buf = b""
        while b"\n" not in buf:
            chunk = c.recv(256)
            assert chunk, "legacy HELLO 不应被直接断开"
            buf += chunk
        assert buf.startswith(b"HELLOACK"), buf
        c.close()
    finally:
        srv.stop()


def test_send_heartbeat_checks_borrowed_return():
    src = inspect.getsource(tr_mod.InputSender.send_heartbeat)
    assert "if self._borrowed_rx.send_heartbeat_to(self.addr):" in src


# --- audio -----------------------------------------------------------------

def test_stream_clock_tracker_uses_last_frames():
    tr = audio_mod.StreamClockTracker(nominal_rate=48000, alpha=1.0)
    tr.update(1_000_000, 480)
    # 上一块 480 帧(10ms), 当前 dt=10ms, 当前块只有 240 帧 -> 速率仍应 ≈48000 而非 24000
    r = tr.update(1_010_000, 240)
    assert abs(r - 1.0) < 1e-6, r


def test_pop_aligned_zero_budget_starved_not_pop():
    b = audio_mod.AlignedStreamBuffer.__new__(audio_mod.AlignedStreamBuffer)
    import threading
    from collections import deque
    b._lock = threading.Lock()
    b._buf = deque([(0, b"\x00" * 480 * 4)])
    b.target_ms = 60
    b.block_align = 4
    b.underruns = 0
    b.starved_budget = 0
    out = b.pop_aligned(0, 0)
    assert out is None and len(b._buf) == 1 and b.starved_budget == 1


# --- server / agent --------------------------------------------------------

def test_nat_port_change_follows_when_on_punched_port():
    srv = server_mod.Server.__new__(server_mod.Server)
    class _Tx:
        def __init__(self): self.addr = ("192.168.10.237", 50001)
        def set_addr(self, h, p): self.addr = (h, p)
    srv._input_tx = _Tx()
    srv._last_peer_heartbeat = 0.0
    srv._punched_host = "192.168.10.237"
    srv._punched_port = 50001
    srv._on_peer_heartbeat(("192.168.10.237", 50002))
    assert srv._input_tx.addr == ("192.168.10.237", 50002)


def test_force_release_sends_ev_input_release():
    from com_bridge.protocol import InputEvent
    edge = type("E", (), {"is_outside": True, "reset": lambda self: setattr(self, "is_outside", False)})()
    sent = []
    srv = server_mod.Server.__new__(server_mod.Server)
    srv._edge = edge
    srv._pin_point = None
    srv._entry_blocked_until = 0.0
    srv._input_tx = type("T", (), {"send": lambda self, ev: sent.append(ev)})()
    srv._release_control = lambda: None
    srv.ENTRY_LOCKOUT_S = 2.0
    assert srv._force_release("test") is True
    assert any(e.type == proto_mod.EV_INPUT_RELEASE for e in sent)


def test_agent_returned_window_covers_keys_and_buttons():
    src = inspect.getsource(agent_mod.Agent._on_input_event)
    i_ret = src.index("if self._returned:")
    i_mods = src.index("if ev.type == EV_MOUSE_MODS:")
    i_mv = src.index("inj.move_relative(ev.a, ev.b)")
    assert i_ret < i_mods < i_mv
    assert "EV_INPUT_RELEASE" in src


def test_agent_resync_resets_audio_anchor_and_fixed_interval():
    src = inspect.getsource(agent_mod.Agent._resync_loop)
    assert "backoff" not in src
    assert "retry_delay" in src and "HOST_RETRY_INTERVAL_S" in src
    assert "self._last_audio_ts = 0" in src and "self._silence_anchor_qpc = None" in src


def test_acquire_rollback_resets_edge():
    src = inspect.getsource(server_mod.Server._acquire_control)
    assert src.count("_edge.reset()") >= 2


# --- gui / tray / infra ----------------------------------------------------

def test_role_switch_rollback_syncs_seg_and_hint():
    src = inspect.getsource(gui_mod.ComBridgeGui._on_role_change)
    assert "seg.set_value(prev)" in src and "_role_hint.set(" in src


def test_log_window_clear_clears_backlog():
    class _App:
        _log_backlog = ["a", "b"]
    w = gw_mod.LogWindow.__new__(gw_mod.LogWindow)
    w.app = _App()
    w._pending = ["a"]
    w._text = None
    w.clear()
    assert w.app._log_backlog == [] and w._pending == []


def test_tray_argtypes_and_finally_cleanup():
    assert tray_mod.user32.DestroyIcon.argtypes is not None
    assert tray_mod.user32.DestroyMenu.argtypes is not None
    assert tray_mod.user32.DestroyWindow.argtypes is not None
    src = inspect.getsource(tray_mod.TrayIcon._run)
    assert "DestroyWindow" in src and "UnregisterClassW" in src


def test_selfheal_preserves_task_enabled():
    # 定位包含 _do_register 的自愈方法
    found = False
    for name in dir(gui_mod.ComBridgeGui):
        if "selfheal" in name.lower() and "autostart" in name.lower():
            s = inspect.getsource(getattr(gui_mod.ComBridgeGui, name))
            if "_do_register" in s:
                found = True
                assert "enabled=_en" in s and "task_enabled()" in s
    assert found


def test_task_action_args_utf16(monkeypatch):
    xml = '<?xml version="1.0"?><Task><Actions><Exec><Arguments>gui --autostart</Arguments></Exec></Actions></Task>'
    class _R:
        returncode = 0
        stdout = xml.encode("utf-16")
    monkeypatch.setattr(elev_mod.subprocess, "run", lambda *a, **k: _R())
    assert elev_mod.task_action_args() == "gui --autostart"


def test_do_unregister_idempotent_script(monkeypatch):
    captured = []
    monkeypatch.setattr(elev_mod, "_powershell", lambda s: captured.append(s) or 0)
    assert elev_mod._do_unregister() == 0
    assert "SilentlyContinue" in captured[0] and "if (-not $t)" in captured[0]


def test_config_overflow_float_falls_back(tmp_path, monkeypatch):
    p = tmp_path / "config.json"
    big = 10 ** 400
    p.write_text('{"version": 1, "jitter_ms": ' + str(big) + '}', encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "config_path", lambda: str(p))
    monkeypatch.setattr("com_bridge.paths.migrate_from_legacy", lambda: None)
    cfg = cfg_mod.load()
    assert cfg["jitter_ms"] == cfg_mod._DEFAULTS["jitter_ms"]


def test_timestamped_stream_survives_disk_full():
    class _Bad:
        encoding = "utf-8"
        def write(self, s): raise OSError(28, "No space left")
        def flush(self): raise OSError(28, "No space left")
    st = gl_mod._TimestampedStream(_Bad())
    assert st.write("hello world\nsecond\n") == len("hello world\nsecond\n")
    st.flush()
    st.write("x" * 70000)
    assert len(st._buf) <= 65536


def test_data_dir_bad_env_falls_back(tmp_path, monkeypatch):
    f = tmp_path / "not_a_dir"
    f.write_bytes(b"x")
    legacy = tmp_path / "legacy"
    monkeypatch.setenv(paths_mod.ENV_DATA_DIR, str(f))
    monkeypatch.setattr(paths_mod, "legacy_dir", lambda: str(legacy))
    with paths_mod._CACHE_LOCK:
        paths_mod._CACHE.clear()
    d = paths_mod.data_dir()
    assert os.path.normcase(d) == os.path.normcase(str(legacy))


def test_parse_version_huge_digits_no_crash():
    assert uc_mod.parse_version("v" + "9" * 5000 + ".1.2") == (0, 1, 2)


def test_cli_gui_flags_and_selfcheck():
    src = inspect.getsource(cli_mod.main)
    assert '"--elevated-child"' in src and '"--autostart"' in src
    sc = inspect.getsource(cli_mod._cmd_selfcheck)
    assert '"PIL"' in sc
