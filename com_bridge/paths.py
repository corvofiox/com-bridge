# -*- coding: utf-8 -*-
"""程序数据目录解析 —— 「单开一个数据目录」放在程序旁边。

历史: config.json / logs / received(剪贴板互传落盘) 全在
`%LOCALAPPDATA%\\ComBridge` —— 也就是 **C 盘** (用户 2026-12-17: 副机那边
received 攒了 ~10GB, 想挪到程序目录下面)。

现在的规则:

  * 打包后的 exe (sys.frozen): **<exe 所在目录>\\data**；
    若该目录不可写(例如装在 Program Files) → 回退 `%LOCALAPPDATA%\\ComBridge`
  * 开发态(未打包, 直接跑源码/测试): 仍用 `%LOCALAPPDATA%\\ComBridge`
    —— 不让单测往仓库里写, 也不改测试里 `LOCALAPPDATA` monkeypatch 的行为
  * 环境变量 `COM_BRIDGE_DATA_DIR` 存在时优先(测试 / 特殊部署用)

一切路径都从 `data_dir()` 派生:
    <数据目录>\\config.json
    <数据目录>\\logs\\com-bridge-gui.log
    <数据目录>\\received\\...
    <数据目录>\\diag_edge.flag / diag_lat.flag (排障标记)

首次切到新目录时, 旧位置的 `config.json` 会被 copying 过来
(`migrate_from_legacy()`, 见 config.load), 保住上次的角色/IP/是否在运行。
"""
from __future__ import annotations

import os
import sys

ENV_DATA_DIR = "COM_BRIDGE_DATA_DIR"


def legacy_dir() -> str:
    """旧位置: `%LOCALAPPDATA%\\ComBridge`。"""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "ComBridge")


def _is_writable(d: str) -> bool:
    try:
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, ".write_test")
        with open(p, "w", encoding="utf-8") as f:
            f.write("")
        os.remove(p)
        return True
    except OSError:
        return False


def data_dir() -> str:
    """当前生效的数据根目录(保证已存在)。"""
    env = os.environ.get(ENV_DATA_DIR)
    if env:
        os.makedirs(env, exist_ok=True)
        return env
    if getattr(sys, "frozen", False):
        # 打包 exe: 程序所在目录下开一个 data 目录
        cand = os.path.join(os.path.dirname(sys.executable), "data")
        if _is_writable(cand):
            return cand
    old = legacy_dir()
    os.makedirs(old, exist_ok=True)
    return old


def migrate_from_legacy() -> None:
    """首次启用新 data 目录时, 把旧位置的 config.json 抄一份过来。

    只抄 config (角色/IP/是否运行 这些都是用户设过的); logs/received 不动。
    已经存在新配置、或新旧是同一个目录 → 直接返回(幂等)。
    """
    try:
        new = data_dir()
        old = legacy_dir()
        if os.path.normcase(os.path.abspath(new)) == \
                os.path.normcase(os.path.abspath(old)):
            return
        dst = os.path.join(new, "config.json")
        src = os.path.join(old, "config.json")
        if not os.path.exists(dst) and os.path.exists(src):
            import shutil
            shutil.copy2(src, dst)
    except OSError:
        pass
