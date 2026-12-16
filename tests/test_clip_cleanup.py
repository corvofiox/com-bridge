# -*- coding: utf-8 -*-
"""0.5.15: 剪贴板文件落位后清理 received 暂存 —— 回归测试。

用户要求: 副机 copy 视频 → 主机桌面粘贴落位 → 数据目录的传输残留应自动清理。
机制: CF_HDROP 延迟渲染(见 clipboard.py) → 粘贴时 WM_RENDERFORMAT → rendered hook
→ 等 Explorer 拷完(文件不再被占用) → 删批次; 剪贴板被换掉 → cleared hook → 立刻删。
"""
import os
import time

from com_bridge import clip_transfer as ct


def _mkbatch(tmp_path):
    b = tmp_path / "20261217-120000-000"
    b.mkdir()
    f = b / "a.bin"
    f.write_bytes(b"x" * 100)
    return str(b), str(f)


def test_cleanup_after_rendered(tmp_path, monkeypatch):
    monkeypatch.setattr(ct, "CLEANUP_GRACE_S", 0.05)
    monkeypatch.setattr(ct, "CLEANUP_POLL_S", 0.01)
    b, f = _mkbatch(tmp_path)
    ct.register_pending_batch(b, [f])
    ct._on_files_rendered([f])
    for _ in range(300):
        if not os.path.exists(b):
            break
        time.sleep(0.01)
    assert not os.path.exists(b), "渲染(粘贴)后暂存目录没被清理"


def test_cleared_deletes_pending(tmp_path):
    b, f = _mkbatch(tmp_path)
    ct.register_pending_batch(b, [f])
    ct._on_files_cleared([f])          # 剪贴板被换掉: 带被换掉那批的路径
    assert not os.path.exists(b), "剪贴板被换掉后暂存目录没被清理"


def test_cleared_does_not_touch_other_batch(tmp_path):
    """新的 apply 会触发旧内容的 cleared —— 不能把刚登记的新批次误删。"""
    b1, f1 = _mkbatch(tmp_path)
    b2 = tmp_path / "20261217-120001-000"
    b2.mkdir()
    f2 = b2 / "b.bin"
    f2.write_bytes(b"y" * 100)
    ct.register_pending_batch(b1, [f1])
    ct.register_pending_batch(str(b2), [str(f2)])
    ct._on_files_cleared([f1])
    assert not os.path.exists(b1)
    assert os.path.exists(b2), "新批次被旧的 cleared 误删了"
    ct._delete_batch(str(b2))


def test_pending_kept_before_any_hook(tmp_path):
    b, f = _mkbatch(tmp_path)
    ct.register_pending_batch(b, [f])
    time.sleep(0.05)
    assert os.path.exists(b)
    ct._delete_batch(b)      # 收尾


def test_is_file_busy(tmp_path):
    f = tmp_path / "busy.bin"
    f.write_bytes(b"x" * 100)
    assert ct._is_file_busy(str(f)) is False
    with open(f, "rb"):
        assert ct._is_file_busy(str(f)) is True
    assert ct._is_file_busy(str(f)) is False
