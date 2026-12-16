# -*- coding: utf-8 -*-
"""0.5.16「粘贴才传」回归测试。

用户要求(2026-12-17): 不要「复制就开始传」—— 复制时只发**清单**(带 id),
接收端把"将来落地"的路径挂上剪贴板(延迟渲染); 用户粘贴(WM_RENDERFORMAT)
时 prepare hook 才连回发送端按需拉文件, 拉完才把 HDROP 交给 Explorer。
"""
import os
import time

from com_bridge import clipboard as cb
from com_bridge import clip_transfer as ct


def _start_inbox(tmp_path):
    got: list = []
    inbox = ct.ClipInbox(port=0, on_payload=got.append,
                         recv_root=str(tmp_path / "recv"))
    inbox.bind_now()
    inbox.start()
    time.sleep(0.05)
    return inbox, got


def _clear_pending():
    with ct._PENDING_LOCK:
        ct._PENDING.clear()


def test_manifest_carries_fid():
    m = cb.pack_file_manifest([{"name": "a.txt", "size": 3}], fid="abc123")
    doc = cb.unpack_file_manifest(m)
    assert doc["id"] == "abc123"
    assert doc["files"][0]["name"] == "a.txt"


def test_manifest_only_does_not_transfer_files(tmp_path, monkeypatch):
    src = tmp_path / "big.bin"
    src.write_bytes(b"A" * 4096)
    entries, total, _ = ct.collect_sources([str(src)])
    fid = "testfid1"
    ct.register_outgoing(fid, entries)
    manifest = cb.pack_file_manifest(entries, fid=fid)
    blob = cb.marshall({cb.FMT_FILES: manifest})
    inbox, got = _start_inbox(tmp_path)
    monkeypatch.setattr(ct, "_PEER_HOST", "127.0.0.1")
    try:
        ok, sent, msg = ct.push_clipboard("127.0.0.1", inbox.port, blob,
                                          timeout=5)
        assert ok, msg
        assert sent == len(blob), "只该发清单, 不该发文件内容"
        paths = cb.unpack_paths(got[-1][cb.FMT_FILES])
        assert len(paths) == 1 and paths[0].endswith("big.bin")
        assert not os.path.exists(paths[0]), "复制时不该落盘"
    finally:
        inbox.stop()
        _clear_pending()


def test_paste_pulls_files_from_sender(tmp_path, monkeypatch):
    src = tmp_path / "big.bin"
    src.write_bytes(b"A" * 4096)
    entries, total, _ = ct.collect_sources([str(src)])
    fid = "testfid2"
    ct.register_outgoing(fid, entries)
    manifest = cb.pack_file_manifest(entries, fid=fid)
    blob = cb.marshall({cb.FMT_FILES: manifest})
    inbox, got = _start_inbox(tmp_path)
    monkeypatch.setattr(ct, "_PEER_HOST", "127.0.0.1")
    monkeypatch.setattr(ct, "CLIPBOARD_PORT", inbox.port)
    try:
        ok, sent, msg = ct.push_clipboard("127.0.0.1", inbox.port, blob,
                                          timeout=5)
        assert ok, msg
        paths = cb.unpack_paths(got[-1][cb.FMT_FILES])
        assert not os.path.exists(paths[0])
        # 模拟用户粘贴: prepare hook 去对端拉文件
        assert ct._on_files_prepare(paths) is True
        assert os.path.exists(paths[0])
        assert open(paths[0], "rb").read() == b"A" * 4096
    finally:
        inbox.stop()
        _clear_pending()


def test_prepare_returns_false_when_pull_fails(tmp_path, monkeypatch):
    b = tmp_path / "batch"
    paths = [str(b / "x.bin")]
    ct.register_lazy_batch(str(b), paths, "nope", "127.0.0.1",
                           [{"name": "x.bin", "size": 4}])
    monkeypatch.setattr(ct, "CLIPBOARD_PORT", 1)     # 没人监听
    try:
        assert ct._on_files_prepare(paths) is False
    finally:
        _clear_pending()


def test_outgoing_registry_bounded():
    for i in range(ct._OUTGOING_MAX + 5):
        ct.register_outgoing(f"fid{i}", [{"name": "a", "size": 1,
                                          "src": "x"}])
    assert len(ct._OUTGOING) <= ct._OUTGOING_MAX
    assert ct.lookup_outgoing("fid0") is None, "最老的该被挤掉"
    assert ct.lookup_outgoing(f"fid{ct._OUTGOING_MAX + 4}") is not None
