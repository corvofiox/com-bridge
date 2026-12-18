# -*- coding: utf-8 -*-
"""0.5.32 第六轮全量(从零通读)审查修复的回归锁。"""
from __future__ import annotations

import inspect
import subprocess

from com_bridge import clipboard as cb_mod


class _FakeCb:
    MAX_PAYLOAD = 64 * 1024 * 1024

    def __init__(self, seq=100, apply_seq=None, owned=False):
        self.seq = seq
        self.apply_seq = apply_seq
        self.owned = owned
        self.samples = []

    def sequence_number(self):
        return self.seq

    def is_owned_by_us(self):
        return self.owned

    def sample(self):
        return {}

    def sample_files(self):
        return []

    def last_apply_seq(self):
        v = self.apply_seq
        self.apply_seq = None
        return v


def _mk_sync(fake):
    from com_bridge import clipboard_sync as cs
    cs.cb = fake            # ClipboardSync 用模块级 cb
    return cs.ClipboardSync(on_copy=lambda b: None, enabled=True)


def test_note_self_write_clears_last_hash_and_prefers_apply_seq():
    from com_bridge import clipboard_sync as cs
    fake = _FakeCb(seq=100, apply_seq=42)
    s = _mk_sync(fake)
    try:
        s._last_hash = b"stale"
        s.note_self_write()
        assert s._last_hash == b""            # 远端写入后旧哈希必须作废
        assert s._self_write_seq == 42        # 用 apply 期间捕获的 seq
        assert s._last_seq == 42
        fake.apply_seq = None
        s.note_self_write()
        assert s._self_write_seq == 100       # 回退读 sequence_number
    finally:
        cs.cb = cb_mod


def test_skipped_self_branch_invalidates_last_hash():
    from com_bridge import clipboard_sync as cs
    fake = _FakeCb(seq=7, owned=True)
    s = _mk_sync(fake)
    s._last_seq = 1
    s._last_hash = b"stale"
    # 把模块级 cb 替换成 fake(该分支只用 is_owned_by_us/sequence_number)
    orig = cs.cb
    cs.cb = fake
    try:
        s._poll_once()
    finally:
        cs.cb = orig
    assert s._last_hash == b""


def test_track_seq_drops_dup_and_late_packets():
    from com_bridge.transport import AudioReceiver
    r = AudioReceiver("127.0.0.1", 0)
    assert r._track_seq(10) is True
    assert r._track_seq(10) is False and r.dupes == 1
    assert r._track_seq(12) is True and r.lost == 1
    assert r._track_seq(11) is False      # 迟到旧包不能交付
    assert r.last_seq == 12


def test_cursor_brake_check_precedes_show_window():
    from com_bridge.cursor import CursorHider
    src = inspect.getsource(CursorHider._do_hide)
    assert src.index("_steal_disabled") < src.index("SWP_SHOWWINDOW"), \
        "刹车判定必须先于 SetWindowPos(SWP_SHOWWINDOW) —— 否则残窗收不回去"


def test_hook_tracks_local_down_for_keyup_passthrough():
    from com_bridge import hook as hook_mod
    src = inspect.getsource(hook_mod.LowLevelHook._kbd_proc)
    assert "_local_down" in src and "self._local_down.discard((vk, _ext))" in src


def test_agent_stop_is_not_one_shot():
    from com_bridge import agent as agent_mod
    src = inspect.getsource(agent_mod.Agent.stop)
    assert "_stop_done" not in src, "stop() 不能一次性早退(_abort_if_stopped 的清理会变死代码)"
    assert "with self._stop_once_lock" in src and "with self._down_guard_lock" not in src


def test_task_enabled_missing_is_false(monkeypatch):
    from com_bridge import elevated
    class R:
        stdout = b"MISSING\n"
    monkeypatch.setattr(elevated.subprocess, "run", lambda *a, **k: R())
    assert elevated.task_enabled() is False
