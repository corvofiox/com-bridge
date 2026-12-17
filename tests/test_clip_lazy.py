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
        # ★ 0.5.22: 真粘贴时 prepare 等后台拉完再返回 True —— 一次粘贴就出文件
        #   (0.5.17 的"非粘贴不阻塞"见 test_prepare_never_blocks)。
        monkeypatch.setattr(ct, "_is_paste_gesture", lambda: True)
        assert ct._on_files_prepare(paths) is True
        assert os.path.exists(paths[0])
        assert open(paths[0], "rb").read() == b"A" * 4096
        prog = ct.transfer_progress()
        assert prog["state"] == "done" and prog["total"] == 4096
    finally:
        inbox.stop()
        _clear_pending()


def test_prepare_never_blocks(tmp_path, monkeypatch):
    """0.5.17 回归: 右键菜单读(非粘贴)时 prepare 必须立刻返回(否则桌面锁死,
    用户实测)。0.5.22 起真粘贴才等拉取(见 test_paste_waits_and_returns_true)。"""
    monkeypatch.setattr(ct, "_is_paste_gesture", lambda: False)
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


def test_is_paste_gesture_requires_real_gesture(monkeypatch):
    """0.5.24: 只有真实手势(Ctrl+V / 右键菜单里点左键)才算粘贴。

    交互会话探针实测: 资源管理器在剪贴板一变就(5ms 后)来读 CF_HDROP,
    若"不是右键就算粘贴"会把这种窥屏读当成用户粘贴(自动拉取/弹窗/锁剪贴板)。
    """
    monkeypatch.setattr(ct, "_keys_now",
                        lambda: (False, False, False, False, False, False))
    ct._last_rclick = ct._last_lclick = ct._last_vpaste = 0.0
    assert ct._is_paste_gesture() is False, "没手势(资源管理器窥屏读)不算粘贴"
    ct._last_vpaste = time.monotonic()
    assert ct._is_paste_gesture() is True, "刚按过 Ctrl+V → 粘贴"
    ct._last_vpaste = 0.0
    now = time.monotonic()
    ct._last_rclick = now - 1.0
    ct._last_lclick = now - 0.1
    assert ct._is_paste_gesture() is True, "右键后点左键(菜单里点粘贴) → 粘贴"
    ct._last_rclick = now - 10.0
    assert ct._is_paste_gesture() is False, "左键与右键隔了 10s → 不算"
    ct._last_rclick = 0.0
    ct._last_lclick = now - 0.05
    assert ct._is_paste_gesture() is False, "没有右键、只有左键 → 不算"
    # 注入(转发)的键鼠也要能认出粘贴手势 (0.5.25)
    ct._last_vpaste = 0.0
    ct._inj_down.clear()
    ct.note_injected_key(0x11, True)
    ct.note_injected_key(0x56, True)
    assert ct._is_paste_gesture() is True, "注入的 Ctrl+V 也算粘贴"
    ct.note_injected_key(0x56, False)
    ct.note_injected_key(0x11, False)
    ct._last_vpaste = 0.0
    ct._last_rclick = ct._last_lclick = 0.0
    ct.note_injected_mouse(2, True)     # 注入右键
    ct.note_injected_mouse(1, True)     # 注入左键(菜单"粘贴")
    assert ct._is_paste_gesture() is True, "注入的右键+左键也算粘贴"
    ct._last_rclick = ct._last_lclick = 0.0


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


def test_pull_worker_exception_clears_pulling(tmp_path, monkeypatch):
    """0.5.23: _pull_batch 抛异常时不能把 pulling 卡在 True —— 否则之后每次
    粘贴都会在 _wait_pull 里干等(最长 1 小时)。"""
    b = tmp_path / "batch_exc"
    paths = [str(b / "z.bin")]
    ct.register_lazy_batch(str(b), paths, "fex", "127.0.0.1",
                           [{"name": "z.bin", "size": 4}])

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(ct, "_pull_batch", boom)
    ct._start_pull_async(str(b))
    for _ in range(200):
        with ct._PENDING_LOCK:
            st = ct._PENDING.get(str(b)) or {}
        if not st.get("pulling"):
            break
        time.sleep(0.02)
    with ct._PENDING_LOCK:
        st = ct._PENDING.get(str(b)) or {}
    assert st.get("pulling") is False, "异常后 pulling 仍为 True"
    assert not st.get("fetched")
    _clear_pending()


def test_pull_files_rejects_short_file_start(tmp_path):
    """0.5.23: 畸形 K_FILE_START(payload < 10 字节) → 返回失败而不是 struct.error。"""
    import socket
    import threading
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        conn, _ = srv.accept()
        try:
            ct.read_frame(conn)                    # K_PULL
            ct.send_frame(conn, ct.K_FILE_START, b"abcd")   # 太短
        finally:
            conn.close()
            srv.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        ok, msg = ct.pull_files(
            "127.0.0.1", port, "f", [{"name": "a.bin", "size": 10}],
            str(tmp_path / "b1"))
        assert ok is False and "文件帧头部非法" in msg, msg
    finally:
        t.join(2)
        _clear_pending()


def test_slow_pull_arms_autopaste_and_replays(monkeypatch, tmp_path):
    """0.5.26: 拉取慢时 wndproc 不能一直等(Explorer 等不住 → set_ok=False),
    先放弃本次粘贴并挂起自动补发; 拉完自动补发一次 Ctrl+V。"""
    from com_bridge import input as input_mod
    b = tmp_path / "batch_slow"
    paths = [str(b / "slow.bin")]
    ct.register_lazy_batch(str(b), paths, "fslow", "127.0.0.1",
                           [{"name": "slow.bin", "size": 4}])
    monkeypatch.setattr(ct, "_is_paste_gesture", lambda: True)
    monkeypatch.setattr(ct, "_RENDER_WAIT_MAX_S", 0.2)
    monkeypatch.setattr(ct, "_arm_autopaste",
                        lambda batch_dir=None: ct._autopaste.update(
                            batch=None, hwnd=0,
                            until=time.monotonic() + 60.0))
    ct._autopaste.update(batch=None, hwnd=0, until=0.0)

    def slow_ok(host, port, fid, manifest, batch_dir, cancel=None):
        time.sleep(0.6)
        return True, ""

    monkeypatch.setattr(ct, "pull_files", slow_ok)
    calls = []
    monkeypatch.setattr(
        input_mod.InputInjector, "key",
        staticmethod(lambda vk, scan, down, extended=False:
                     calls.append((int(vk), bool(down))) or 1))
    t0 = time.time()
    r = ct._on_files_prepare(paths)
    dt = time.time() - t0
    assert r is False, "慢拉取时本次粘贴先放弃"
    assert dt < 0.6, f"wndproc 被占住了 {dt:.2f}s"
    assert ct._autopaste["until"] > 0, "应当挂起自动补发"
    for _ in range(200):
        if calls:
            break
        time.sleep(0.02)
    assert calls == [(0x11, True), (0x56, True), (0x56, False), (0x11, False)]
    ct._autopaste.update(batch=None, hwnd=0, until=0.0)
    _clear_pending()


def test_injected_ctrl_v_swallowed_until_ready(monkeypatch, tmp_path):
    """0.5.26: 转发(注入)的 Ctrl+V 在数据未就绪时先吞掉, 拉完自动补发。"""
    b = tmp_path / "batch_sw"
    paths = [str(b / "sw.bin")]
    ct.register_lazy_batch(str(b), paths, "fsw", "127.0.0.1",
                           [{"name": "sw.bin", "size": 4}])
    monkeypatch.setattr(ct, "pull_files",
                        lambda *a, **k: (False, "nope"))
    # 0.5.28: _try_swallow_paste 只认当前剪贴板上挂着的批次(按路径对号)
    monkeypatch.setattr(ct.cb, "pending_paths", lambda: list(paths))
    ct._inj_down.clear()
    assert ct.note_injected_key(0x11, True) is False, "Ctrl 本身不吞"
    assert ct.note_injected_key(0x56, True) is True, "数据没好 → 吞掉 Ctrl+V"
    ct.note_injected_key(0x56, False)
    ct.note_injected_key(0x11, False)
    ct._autopaste.update(batch=None, hwnd=0, until=0.0)
    _clear_pending()
