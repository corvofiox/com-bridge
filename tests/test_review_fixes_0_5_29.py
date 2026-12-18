# -*- coding: utf-8 -*-
"""0.5.29 第三轮全量(从零通读)审查修复的回归锁。"""
from __future__ import annotations

import time

import pytest


# --- clip_transfer.sanitize_name -------------------------------------------

def test_sanitize_name_keeps_leading_dots():
    from com_bridge.clip_transfer import sanitize_name
    assert sanitize_name(".gitignore") == ".gitignore"
    assert sanitize_name(".env") == ".env"
    assert sanitize_name("foo. ") == "foo"
    assert sanitize_name("...") == ""
    assert sanitize_name("  bar  ") == "bar"


# --- update_check.parse_version --------------------------------------------

def test_parse_version_rejects_digit_only_suffix_tags():
    from com_bridge import update_check as uc
    assert uc.parse_version("nightly-20261218") == ()
    assert uc.parse_version("-beta1") == ()
    assert uc.is_newer("nightly-20261218", "0.5.29") is False
    assert uc.parse_version("v0.4.6") == (0, 4, 6)


# --- clock.JitterBufferController ------------------------------------------

def test_jitter_buffer_no_runaway_at_steady_state():
    from com_bridge.clock import JitterBufferController
    jb = JitterBufferController(min_ms=20.0, max_ms=200.0)
    for _ in range(300):
        t = jb.update(jb.target_ms, 10.0)
    assert t < 80.0, f"稳态下 target 单向爬升(旧 bug): {t}"
    # 大抖动 → 水位下限被抬高
    jb2 = JitterBufferController(min_ms=20.0, max_ms=200.0)
    t2 = jb2.update(60.0, 120.0)
    assert t2 >= 120.0


# --- clip_transfer gesture: rclick-while-left-held -------------------------

def test_gesture_rclick_while_left_held_not_paste(monkeypatch):
    from com_bridge import clip_transfer as ct
    now = time.monotonic()
    monkeypatch.setattr(ct, "_keys_now",
                        lambda: (False, True, False, False, False, False))
    ct._last_vpaste = 0.0
    ct._last_rclick = now - 0.2
    ct._last_lclick = now - 2.0
    ct._rclick_lb_down = True          # 右键那一刻左键就按着(拖动/长按)
    try:
        assert ct._is_paste_gesture() is False
        # 正常的右键 → 快速左键(轮询还没采到这次按下) 仍要认
        ct._rclick_lb_down = False
        assert ct._is_paste_gesture() is True
    finally:
        ct._last_rclick = ct._last_lclick = 0.0
        ct._rclick_lb_down = False


# --- hook: set_relay(False) 补发带扩展键标志 --------------------------------

def test_set_relay_off_flush_preserves_extended_flag():
    from com_bridge.hook import EV_KEY, KEY_EXTENDED, KEY_UP, LowLevelHook
    got = []
    h = LowLevelHook(on_key_event=lambda *a: got.append(a))
    h._relayed_down[0x25] = (0x4B, True)   # 扩展键(→)按住中
    h._relay = True
    h.set_relay(False)
    h.drain_sync()
    ev = [g for g in got if g[0] == EV_KEY and g[2] == 0x25]
    assert ev, got
    flags, scan = ev[0][1], ev[0][3]
    assert flags & KEY_UP and flags & KEY_EXTENDED and scan == 0x4B, ev[0]


# --- clipboard_sync: 自写宽限期只忽略自己那一版 ------------------------------

def test_self_write_grace_drops_only_own_seq(monkeypatch):
    from com_bridge import clipboard_sync as cs
    st = {"seq": 1}
    sent = []
    monkeypatch.setattr(cs.cb, "sequence_number", lambda: st["seq"])
    monkeypatch.setattr(cs.cb, "is_owned_by_us", lambda: False)
    monkeypatch.setattr(cs.cb, "sample_files", lambda: [])
    monkeypatch.setattr(cs.cb, "sample", lambda: {cs.cb.FMT_TEXT: b"hello"})
    monkeypatch.setattr(cs.cb, "marshall", lambda p: b"blob")
    monkeypatch.setattr(cs.cb, "describe", lambda p: "text")
    # ★ 0.5.32: note_self_write 会先取 apply 期间捕获的 seq; 这里模拟 apply 调用方
    #   无捕获(返回 None) → 回退 sequence_number
    monkeypatch.setattr(cs.cb, "last_apply_seq", lambda: None, raising=False)
    sync = cs.ClipboardSync(on_copy=lambda b: sent.append(b))
    sync._last_seq = 0
    sync.note_self_write()             # seq=1 是自己写的 → 忽略
    sync._poll_once()
    assert sent == [] and sync._last_seq == 1
    st["seq"] = 2                      # 宽限期内用户又复制了新内容
    sync._poll_once()
    assert sent == [b"blob"]


# --- clipboard_sync: 不支持的格式提交 seq(别 4Hz 重读) ----------------------

def test_unsupported_clipboard_commits_seq(monkeypatch):
    from com_bridge import clipboard_sync as cs
    seq = {"n": 5}
    monkeypatch.setattr(cs.cb, "sequence_number", lambda: seq["n"])
    monkeypatch.setattr(cs.cb, "is_owned_by_us", lambda: False)
    monkeypatch.setattr(cs.cb, "sample_files", lambda: [])
    monkeypatch.setattr(cs.cb, "sample", lambda: {})      # 已打开但无支持格式
    sync = cs.ClipboardSync(on_copy=lambda b: None)
    sync._last_seq = 0
    sync._poll_once()
    assert sync._last_seq == 5         # 提交 seq, 不再每 250ms 重读
    monkeypatch.setattr(cs.cb, "sample", lambda: None)    # 打开失败 → 重试
    sync._last_seq = 0
    sync._poll_once()
    assert sync._last_seq == 0
