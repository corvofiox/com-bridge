# -*- coding: utf-8 -*-
"""0.5.23 全量审查修复的回归锁(每条对应一个真 bug)。

* sanitize_name 之前允许 "C:evil.txt" 这种带盘符/非法字符的名字, 拼路径时
  会逃出接收目录;
* read_frame 之前允许单帧 16GB 的畸形头(内存炸弹);
* AudioReceiver._track_seq 把迟到旧包算成"发送端重启"还倒拨 last_seq;
* Beacon.from_json 遇到非对象 JSON/非数字 port 会抛异常打崩发现循环;
* config 之前接受 NaN/Infinity(毒化音频数学, 还让界面构建挂);
* gui._fmt_num 对 nan 直接 int() 崩;
* clipboard_sync 之前先把 seq 记下再读 —— 剪贴板忙那一刻的复制被永久丢掉。
"""
import os
import sys

from com_bridge import paths


# --- clip_transfer.sanitize_name / _safe_dest -----------------------------

def test_sanitize_name_rejects_drive_and_bad_chars():
    from com_bridge.clip_transfer import sanitize_name, sanitize_relpath

    for bad in ("C:evil.txt", 'a<b>c.txt', 'x|y.txt', 'q?.txt', 'p*.txt',
                'foo"bar.txt'):
        out = sanitize_name(bad)
        assert ":" not in out and "<" not in out and ">" not in out
        assert "|" not in out and "?" not in out and "*" not in out
        assert '"' not in out
    assert sanitize_name("C:evil.txt") == "Cevil.txt"
    # 消毒后的相对路径同样不能带冒号(防 NTFS 备用数据流 / 盘符)
    assert ":" not in sanitize_relpath("C:evil.txt")
    assert sanitize_relpath("dir/C:evil.txt") == "dir/Cevil.txt"


def test_safe_dest_stays_under_batch_dir(tmp_path):
    from com_bridge.clip_transfer import _safe_dest

    base = str(tmp_path / "batch")
    d = _safe_dest(base, "sub/a.txt")
    assert d is not None and os.path.abspath(d).startswith(os.path.abspath(base))
    assert _safe_dest(base, "") is None


# --- transport.read_frame 单帧上限 ----------------------------------------

def test_read_frame_rejects_oversized_header():
    import socket
    from com_bridge import clip_transfer as ct

    a, b = socket.socketpair()
    try:
        a.sendall(ct.HDR.pack(ct.MAGIC, ct.K_FILE_DATA, 10_000_000))
        a.shutdown(socket.SHUT_WR)
        assert ct.read_frame(b) is None, "超大长度头必须直接拒收"
    finally:
        a.close()
        b.close()


# --- transport.AudioReceiver._track_seq 乱序不虚报 -------------------------

def test_track_seq_late_packet_is_reorder_not_resync():
    from com_bridge.transport import AudioReceiver

    r = object.__new__(AudioReceiver)
    r.last_seq = -1
    r.dupes = 0
    r.lost = 0
    r.resyncs = 0
    r._track_seq(100)
    r._track_seq(102)          # 真丢 1 个
    r._track_seq(101)          # 迟到的旧包 → 乱序, 不算丢包/不算重启
    assert r.lost == 1, f"lost={r.lost}"
    assert r.resyncs == 0, f"resyncs={r.resyncs}"
    assert r.last_seq == 102, "乱序不能把 last_seq 往回拨"


def test_track_seq_restart_still_detected():
    from com_bridge.transport import AudioReceiver

    r = object.__new__(AudioReceiver)
    r.last_seq = 3897
    r.dupes = 0
    r.lost = 0
    r.resyncs = 0
    r._track_seq(1)            # 重启后从 1 开始
    assert r.resyncs == 1
    assert r.last_seq == 1


# --- Beacon.from_json 防御 -------------------------------------------------

def test_beacon_from_json_tolerates_foreign_payload():
    from com_bridge import transport as tr

    assert tr.Beacon.from_json("[1, 2, 3]") is None
    assert tr.Beacon.from_json("\"hello\"") is None
    assert tr.Beacon.from_json("123") is None
    b = tr.Beacon.from_json(
        '{"magic": "%s", "host": "h", "port": "abc", "role": "server",'
        ' "name": "n", "caps": [1]}' % tr.BEACON_MAGIC)
    assert b is not None
    assert b.port == tr.CONTROL_PORT
    assert isinstance(b.caps, dict)


# --- config NaN 防御 -------------------------------------------------------

def test_config_load_rejects_nan(monkeypatch, tmp_path):
    from com_bridge import config as cfg

    monkeypatch.setenv(paths.ENV_DATA_DIR, str(tmp_path))
    with open(cfg.config_path(), "w", encoding="utf-8") as f:
        f.write('{"version": 1, "jitter_ms": NaN}')
    loaded = cfg.load()
    assert loaded["jitter_ms"] == cfg._DEFAULTS["jitter_ms"]
    assert loaded["jitter_ms"] == loaded["jitter_ms"]      # 不是 NaN


def test_config_save_refuses_nan(monkeypatch, tmp_path):
    from com_bridge import config as cfg

    monkeypatch.setenv(paths.ENV_DATA_DIR, str(tmp_path))
    assert cfg.save({"jitter_ms": float("nan")}) is False


# --- gui._fmt_num nan 不崩 -------------------------------------------------

def test_fmt_num_nan_does_not_raise():
    from com_bridge.gui import _fmt_num

    out = _fmt_num(float("nan"))
    assert isinstance(out, str)
    out2 = _fmt_num(float("inf"))
    assert isinstance(out2, str)
    assert _fmt_num(60.0) == "60"


# --- clipboard_sync: 读不到内容时不提交 seq ---------------------------------

def test_poll_keeps_seq_when_clipboard_unreadable(monkeypatch):
    from com_bridge import clipboard as cbmod
    from com_bridge.clipboard_sync import ClipboardSync

    s = ClipboardSync(lambda blob: None)
    state = {"seq": 10}
    monkeypatch.setattr(cbmod, "sequence_number", lambda: state["seq"])
    monkeypatch.setattr(cbmod, "is_owned_by_us", lambda: False)
    monkeypatch.setattr(cbmod, "sample_files", lambda: [])
    monkeypatch.setattr(cbmod, "sample", lambda: None)
    s._last_seq = 1
    s._poll_once()
    assert s._last_seq == 1, "读不到内容(剪贴板忙)时不能提交 seq, 要下轮重试"
