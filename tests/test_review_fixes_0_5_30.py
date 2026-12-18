# -*- coding: utf-8 -*-
"""0.5.30 第四轮全量(从零通读)审查修复的回归锁。"""
from __future__ import annotations

import socket
import struct
import time

import pytest


# --- 注入键 VK: 左右 Ctrl/Shift 也要认 --------------------------------------

def test_injected_ctrl_v_left_ctrl_vk(monkeypatch):
    from com_bridge import clip_transfer as ct
    monkeypatch.setattr(ct.cb, "pending_paths", lambda: None)
    ct._inj_down.clear()
    ct._last_vpaste = 0.0
    try:
        ct.note_injected_key(0xA2, True)       # 左 Ctrl(低级钩子转发来的 VK)
        got = ct.note_injected_key(0x56, True)  # V
        assert ct._last_vpaste > 0.0, "左 Ctrl(0xA2)+V 没被识别为粘贴"
        assert got is False
        ct.note_injected_key(0x56, False)
        ct.note_injected_key(0xA2, False)
        ct._last_vpaste = 0.0
        ct.note_injected_key(0xA1, True)       # 右 Shift
        ct.note_injected_key(0x2D, True)       # Insert
        assert ct._last_vpaste > 0.0, "右 Shift(0xA1)+Insert 没被识别"
    finally:
        ct._inj_down.clear()


# --- parse_version: 锚定点分数字 ---------------------------------------------

def test_parse_version_anchored():
    from com_bridge import update_check as uc
    assert uc.parse_version("v1.2.3rc1") == (1, 2, 3)
    assert uc.parse_version("2026-12-18") == ()
    assert uc.parse_version("v0.5.29") == (0, 5, 29)
    assert uc.parse_version("0.5.29") == (0, 5, 29)
    assert uc.is_newer("2026-12-18", "0.5.29") is False


# --- hook: (vk, ext) 键 + 扩展标志 -------------------------------------------

def test_hook_relay_flush_tuple_key():
    from com_bridge.hook import EV_KEY, KEY_EXTENDED, KEY_UP, LowLevelHook
    got = []
    h = LowLevelHook(on_key_event=lambda *a: got.append(a))
    h._relayed_down[(0x25, True)] = (0x4B, True)
    h._relay = True
    h.set_relay(False)
    h.drain_sync()
    ev = [g for g in got if g[0] == EV_KEY and g[2] == 0x25]
    assert ev and (ev[0][1] & KEY_UP) and (ev[0][1] & KEY_EXTENDED) \
        and ev[0][3] == 0x4B, got


# --- clipboard.normalise_dib: BITMAPV4/V5 BI_BITFIELDS 合法位图 --------------

def test_normalise_dib_accepts_v4_bitfields():
    from com_bridge import clipboard as cb
    # BITMAPV4HEADER: biSize=108, BI_BITFIELDS, 32bpp, 1x1
    hdr = bytearray(108)
    struct.pack_into("<I", hdr, 0, 108)
    struct.pack_into("<i", hdr, 4, 1)
    struct.pack_into("<i", hdr, 8, 1)
    struct.pack_into("<H", hdr, 12, 1)
    struct.pack_into("<H", hdr, 14, 32)
    struct.pack_into("<I", hdr, 16, cb.BI_BITFIELDS)
    raw = bytes(hdr) + b"\x00\x00\x00\x00"
    assert cb.normalise_dib(raw) == raw


# --- transport: EOF 不能当空行 -----------------------------------------------

class _EofSock:
    def recv(self, n):
        return b""


def test_recv_line_eof_raises():
    from com_bridge.transport import ControlClient
    c = ControlClient("127.0.0.1", 24802, connect_timeout=0.1)
    c._sock = _EofSock()
    c._rxbuf = b""
    with pytest.raises(ConnectionError):
        c._recv_line()


# --- gui_log: 快照按行边界截断, 严格 UTF-8 可解 ------------------------------

def test_log_snapshot_utf8_boundary(tmp_path):
    from com_bridge import gui_log
    p = tmp_path / "t.log"
    line = "中文日志行 " * 30 + "\n"
    p.write_text(line * 40, encoding="utf-8")
    n = gui_log.snapshot_and_truncate(str(p), tail=1001, keep=2)
    assert n > 0
    snap = (tmp_path / "t.log.1").read_bytes()
    snap.decode("utf-8")                    # 不抛 UnicodeDecodeError


# --- elevated: 查询超时返回 None, 不污染缓存 --------------------------------

def test_task_query_timeout_not_cached(monkeypatch):
    from com_bridge import elevated
    elevated.invalidate_task_cache()

    def boom(*a, **k):
        raise TimeoutError("schtasks timeout")
    monkeypatch.setattr(elevated.subprocess, "run", boom)
    assert elevated._query_task_real(0.1) is None
    # task_exists 不应把未知缓存成 False: 随后真查询(False)时仍能返回 False
    assert elevated.task_exists(force=False) is False
    assert "value" not in elevated._TASK_EXISTS_CACHE
