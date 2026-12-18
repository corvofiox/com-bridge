# -*- coding: utf-8 -*-
"""0.5.31 第五轮全量(从零通读)审查修复的回归锁。"""
from __future__ import annotations

import os
import socket
import threading
import time

import pytest


# --- collect_sources: 点文件重名/文件+目录前缀冲突 ---------------------------

def test_collect_sources_dotfile_rename_no_leading_space(tmp_path):
    from com_bridge.clip_transfer import collect_sources
    f1 = tmp_path / "x" / ".gitignore"
    f2 = tmp_path / "y" / ".gitignore"
    f1.parent.mkdir()
    f2.parent.mkdir()
    f1.write_text("a")
    f2.write_text("b")
    entries, _tot, _w = collect_sources([str(f1), str(f2)])
    names = [e["name"] for e in entries]
    assert len(names) == 2
    assert names[0] == ".gitignore"
    assert names[1] == ".gitignore (2)"      # 不是 " (2).gitignore"


def test_collect_sources_file_and_dir_prefix_conflict(tmp_path):
    from com_bridge.clip_transfer import collect_sources
    a_file = tmp_path / "f" / "a"
    a_dir = tmp_path / "d" / "a"
    (a_dir).mkdir(parents=True)
    a_file.parent.mkdir(parents=True)
    a_file.write_text("x")
    (a_dir / "b").write_text("y")
    entries, _tot, _w = collect_sources([str(a_file), str(a_dir)])
    names = [e["name"] for e in entries]
    assert len(names) == 2
    # 不能出现 "a" 与 "a/..." 同时存在
    assert not any(n.startswith(names[0] + "/") or names[0].startswith(n + "/")
                   for n in names[1:]), names


# --- transport: 可取消 ACK 读取 ---------------------------------------------

def test_read_frame_cancellable_cancel_and_timeout():
    from com_bridge.clip_transfer import _read_frame_cancellable
    a, b = socket.socketpair()
    try:
        cancel = threading.Event()
        threading.Timer(0.15, cancel.set).start()
        t0 = time.monotonic()
        st, _ = _read_frame_cancellable(a, time.monotonic() + 5.0, cancel)
        assert st == "cancel" and time.monotonic() - t0 < 2.0
        st2, _ = _read_frame_cancellable(a, time.monotonic() + 0.2, None)
        assert st2 == "timeout"
    finally:
        a.close()
        b.close()


# --- clipboard_sync: stop 后可重新 start -------------------------------------

def test_clipboard_sync_restart_after_stop():
    from com_bridge import clipboard_sync as cs
    sync = cs.ClipboardSync(on_copy=lambda b: None, enabled=False)
    sync.start()
    sync.stop()
    sync.start()
    try:
        time.sleep(0.1)
        assert sync._thread is not None and sync._thread.is_alive(), \
            "stop() 后再次 start(), 线程应存活(_stop.clear 修复)"
    finally:
        sync.stop()


# --- server._is_lan_peer 同 IP ------------------------------------------------

def test_is_lan_peer_same_host_true():
    from com_bridge.server import Server
    assert Server._is_lan_peer("192.168.10.9", "192.168.10.9") is True
    assert Server._is_lan_peer("192.168.10.9", "192.168.10.1") is True
    assert Server._is_lan_peer("192.168.10.9", "10.0.0.5") is False


# --- paths -------------------------------------------------------------------

def test_is_writable_ignores_remove_failure(tmp_path, monkeypatch):
    from com_bridge import paths
    monkeypatch.setattr(paths.os, "remove",
                        lambda _p: (_ for _ in ()).throw(PermissionError("busy")))
    assert paths._is_writable(str(tmp_path)) is True


def test_migrate_from_legacy_runs_once(tmp_path, monkeypatch):
    from com_bridge import paths
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir(); new.mkdir()
    (old / "config.json").write_text('{"role":"agent"}', encoding="utf-8")
    monkeypatch.setattr(paths, "legacy_dir", lambda: str(old))
    monkeypatch.setattr(paths, "data_dir", lambda: str(new))
    paths.migrate_from_legacy()
    assert (new / "config.json").exists()
    (new / "config.json").unlink()           # 用户删了配置(想重置)
    paths.migrate_from_legacy()
    assert not (new / "config.json").exists(), "旧配置不应被再次抄回来"
