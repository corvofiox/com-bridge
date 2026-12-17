# -*- coding: utf-8 -*-
"""paths.data_dir() / 数据目录迁移 的回归测试 (0.5.14)。

2026-12-17 用户要求: 主副机互传数据(received)原先落在 %LOCALAPPDATA%\\ComBridge
(C 盘) → 改到**程序所在目录**下的 data\\ 。规则:

  * 打包 exe (sys.frozen) → <exe 目录>\\data (可写时);
  * 开发态(未打包) → %LOCALAPPDATA%\\ComBridge (行为不变, 单测不污染仓库);
  * COM_BRIDGE_DATA_DIR 环境变量覆盖一切;
  * 首次切换时旧 config.json 抄到新目录(保住 role / IP / was_running)。
"""
import os
import sys

from com_bridge import config as cfg
from com_bridge import paths


def test_env_override_wins(monkeypatch, tmp_path):
    d = tmp_path / "custom"
    monkeypatch.setenv(paths.ENV_DATA_DIR, str(d))
    assert paths.data_dir() == str(d)
    assert cfg.config_path() == os.path.join(str(d), "config.json")


def test_dev_mode_keeps_localappdata(monkeypatch, tmp_path):
    monkeypatch.delenv(paths.ENV_DATA_DIR, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert paths.data_dir() == os.path.join(str(tmp_path), "ComBridge")


def test_frozen_uses_data_dir_next_to_exe(monkeypatch, tmp_path):
    monkeypatch.delenv(paths.ENV_DATA_DIR, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    appdir = tmp_path / "app"
    appdir.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(appdir / "com-bridge-gui.exe"))
    assert paths.data_dir() == str(appdir / "data")


def test_frozen_falls_back_when_dir_not_writable(monkeypatch, tmp_path):
    monkeypatch.delenv(paths.ENV_DATA_DIR, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable",
                        str(tmp_path / "app" / "com-bridge-gui.exe"))
    monkeypatch.setattr(paths, "_is_writable", lambda d: False)
    assert paths.data_dir() == os.path.join(str(tmp_path / "lad"), "ComBridge")


def test_recv_root_and_log_dir_follow_data_dir(monkeypatch, tmp_path):
    d = tmp_path / "data2"
    monkeypatch.setenv(paths.ENV_DATA_DIR, str(d))
    from com_bridge import clip_transfer, gui_log
    assert clip_transfer.default_recv_root() == \
        os.path.join(str(d), "received")
    assert gui_log._log_dir() == os.path.join(str(d), "logs")


def test_migrate_copies_legacy_config(monkeypatch, tmp_path):
    old = tmp_path / "lad"
    (old / "ComBridge").mkdir(parents=True)
    with open(old / "ComBridge" / "config.json", "w", encoding="utf-8") as f:
        f.write('{"version": 1, "role": "agent", '
                '"server_host": "192.168.10.12"}')
    monkeypatch.setenv("LOCALAPPDATA", str(old))
    monkeypatch.delenv(paths.ENV_DATA_DIR, raising=False)
    appdir = tmp_path / "app"
    appdir.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(appdir / "com-bridge-gui.exe"))
    loaded = cfg.load()
    assert loaded["role"] == "agent"
    assert loaded["server_host"] == "192.168.10.12"
    assert os.path.exists(appdir / "data" / "config.json")


def test_data_dir_is_cached(monkeypatch, tmp_path):
    """0.5.23: data_dir() 结果要缓存 —— 之前每次调用都做 mkdir + 写/删
    .write_test(日志每行都走 data_dir), 既浪费 IO 又会因并发 remove 误判不可写。"""
    monkeypatch.delenv(paths.ENV_DATA_DIR, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad2"))
    appdir = tmp_path / "app1"
    appdir.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(appdir / "com-bridge-gui.exe"))
    calls = {"n": 0}
    orig = paths._is_writable

    def counting(d):
        calls["n"] += 1
        return orig(d)

    monkeypatch.setattr(paths, "_is_writable", counting)
    assert paths.data_dir() == str(appdir / "data")
    assert paths.data_dir() == str(appdir / "data")
    assert calls["n"] == 1, "data_dir 没缓存(每次调用都写测试文件)"
