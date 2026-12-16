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
        # ★ 0.5.17: prepare 不再同步阻塞 —— 第一次返回 False(起后台线程去拉),
        #   拉完后再调才返回 True(此时才把 HDROP 交给 Explorer)。
        assert ct._on_files_prepare(paths) is False
        for _ in range(300):
            if ct._on_files_prepare(paths) is True:
                break
            time.sleep(0.02)
        assert ct._on_files_prepare(paths) is True
        assert os.path.exists(paths[0])
        assert open(paths[0], "rb").read() == b"A" * 4096
        prog = ct.transfer_progress()
        assert prog["state"] == "done" and prog["total"] == 4096
    finally:
        inbox.stop()
        _clear_pending()


def test_prepare_never_blocks(tmp_path, monkeypatch):
    """0.5.17 回归: prepare 必须立刻返回(否则 Explorer 的 UI 线程被卡 →
    整个桌面锁死, 用户实测)。"""
    b = tmp_path / "batch3"
    paths = [str(b / "x.bin")]
    ct.register_lazy_batch(str(b), paths, "f", "127.0.0.1",
                           [{"name": "x.bin", "size": 4}])

    def slow_pull(*a, **k):
        time.sleep(1.0)
        return False, "nope"

    monkeypatch.setattr(ct, "pull_files", slow_pull)
    t0 = time.time()
    r = ct._on_files_prepare(paths)
    dt = time.time() - t0
    assert r is False and dt < 0.3, f"prepare 阻塞了 {dt:.2f}s"
    for _ in range(200):
        with ct._PENDING_LOCK:
            st = ct._PENDING.get(str(b)) or {}
        if not st.get("pulling"):
            break
        time.sleep(0.02)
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


def test_is_paste_gesture_window(monkeypatch):
    """0.5.19: 右键后 0.8s 内的读剪贴板 = 菜单读, 不算粘贴。"""
    monkeypatch.setattr(ct, "_rbutton_down_now", lambda: False)
    ct._last_rclick = time.monotonic()
    assert ct._is_paste_gesture() is False
    ct._last_rclick = 0.0
    assert ct._is_paste_gesture() is True


def test_window_shows_only_on_real_paste(tmp_path, monkeypatch):
    """0.5.19: 只有真粘贴(Ctrl+V / 点粘贴)才允许显示浮窗;
    右键菜单读剪贴板(不点粘贴)时 show 必须还是 False。"""
    src = tmp_path / "big.bin"
    src.write_bytes(b"A" * 4096)
    entries, _total, _ = ct.collect_sources([str(src)])
    fid = "fidshow"
    ct.register_outgoing(fid, entries)
    manifest = cb.pack_file_manifest(entries, fid=fid)
    blob = cb.marshall({cb.FMT_FILES: manifest})
    inbox, got = _start_inbox(tmp_path)
    monkeypatch.setattr(ct, "_PEER_HOST", "127.0.0.1")
    monkeypatch.setattr(ct, "CLIPBOARD_PORT", inbox.port)
    try:
        ok, _sent, msg = ct.push_clipboard("127.0.0.1", inbox.port, blob,
                                           timeout=5)
        assert ok, msg
        assert ct.transfer_progress()["show"] is False, "刚收到清单不该显示浮窗"
        paths = cb.unpack_paths(got[-1][cb.FMT_FILES])
        # 右键菜单读 → 不算粘贴
        monkeypatch.setattr(ct, "_is_paste_gesture", lambda: False)
        ct._on_files_prepare(paths)
        assert ct.transfer_progress()["show"] is False, "右键菜单读不该显示浮窗"
        # 真粘贴 → 允许显示
        monkeypatch.setattr(ct, "_is_paste_gesture", lambda: True)
        ct._on_files_prepare(paths)
        assert ct.transfer_progress()["show"] is True
    finally:
        inbox.stop()
        _clear_pending()
        monkeypatch.undo()


def test_new_manifest_cancels_and_cleans_previous_pull(tmp_path, monkeypatch):
    """0.5.21: 第一批还在后台拉时来了新清单(用户在 A 机又复制了一次) →
    旧批被取消, 拉取线程退出后把旧批目录删干净(不留孤儿)。"""
    import threading
    b1 = tmp_path / "batch1"
    b1.mkdir()
    f1 = b1 / "a.bin"
    f1.write_bytes(b"x" * 100)
    paths1 = [str(f1)]
    ct.register_lazy_batch(str(b1), paths1, "fid1", "127.0.0.1",
                           [{"name": "a.bin", "size": 100}])
    started = threading.Event()

    def slow_pull(host, port, fid, manifest, batch_dir, cancel=None):
        started.set()
        while not (cancel is not None and cancel.is_set()):
            time.sleep(0.01)
        return False, "已取消"

    monkeypatch.setattr(ct, "pull_files", slow_pull)
    ct._start_pull_async(str(b1))
    assert started.wait(2.0)
    # 新清单到来 → 旧内容被 cleared
    ct._on_files_cleared(paths1)
    with ct._PENDING_LOCK:
        st = ct._PENDING.get(str(b1))
    assert st is not None and st.get("cancel") is True, "在拉的批次该被标 cancel, 不是直接删"
    for _ in range(300):
        if not os.path.exists(b1):
            break
        time.sleep(0.02)
    assert not os.path.exists(b1), "取消后旧批次没被清掉(孤儿)"
    with ct._PENDING_LOCK:
        assert str(b1) not in ct._PENDING
    _clear_pending()
