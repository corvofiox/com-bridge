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
    """目录能建文件/删文件吗。

    ★ 0.5.27: 用**唯一临时文件**(tempfile.mkstemp) —— 以前固定叫 .write_test,
      两个线程/进程同时探测会互相删/抢: 删的时候 PermissionError 或
      FileNotFoundError 被当成"不可写", 结果掉回 C 盘旧目录。
    """
    import tempfile
    tmp = None
    ok = False
    try:
        os.makedirs(d, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".write_test_", dir=d)
        os.close(fd)
        ok = True
    except OSError:
        ok = False
    # ★ 0.5.31: 删临时文件失败(Defender/索引器短暂占用)不能反过来判"不可写" ——
    #   mkstemp 成功已证明目录可写; 清理只是 best-effort
    if tmp:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return ok


_CACHE: dict = {}     # (env/frozen/exe/localappdata) -> 解析结果
_CACHE_LOCK = __import__("threading").Lock()


def data_dir() -> str:
    """当前生效的数据根目录(保证已存在)。

    ★ 0.5.23: 结果按 (env, frozen, exe目录, LOCALAPPDATA) 缓存 —— 之前**每次**
      调用都做一次 mkdir + 写/删 .write_test: 日志每行都走 _log_dir() -> data_dir(),
      既浪费磁盘 IO, 两个线程同时做时 os.remove 可能 FileNotFoundError 被当成
      "不可写" → 偶发掉回 C 盘旧目录。缓存后只在键变化/目录被删时重算。
    """
    env = os.environ.get(ENV_DATA_DIR)
    lad = os.environ.get("LOCALAPPDATA", "")
    frozen = bool(getattr(sys, "frozen", False))
    exe_dir = os.path.dirname(sys.executable) if frozen else ""
    key = (env, frozen, exe_dir, lad)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and os.path.isdir(hit):
            return hit
    if env:
        # ★ 0.5.30: 相对路径按各进程 cwd 解析会分叉 → 规范化为绝对路径
        env = os.path.abspath(env)
        try:
            os.makedirs(env, exist_ok=True)
            if not _is_writable(env):
                raise OSError("env data dir not writable")
            res = env
        except OSError:
            # ★ 0.5.33: 环境变量指向文件/不存在盘符/不可写目录时不能抛给调用方, 回退默认目录
            res = legacy_dir()
            os.makedirs(res, exist_ok=True)
    elif frozen:
        # 打包 exe: 程序所在目录下开一个 data 目录
        cand = os.path.join(exe_dir, "data")
        if _is_writable(cand):
            res = cand
        else:
            res = legacy_dir()
            os.makedirs(res, exist_ok=True)
    else:
        res = legacy_dir()
        os.makedirs(res, exist_ok=True)
    with _CACHE_LOCK:
        _CACHE[key] = res
    return res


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
        marker = os.path.join(new, ".legacy_migrated")
        if os.path.exists(marker):
            return                     # ★ 0.5.31: 迁移只用一次 —— 否则删了新配置后
            #                              下次 load 会把旧 config 又抄回来(角色复活)
        dst = os.path.join(new, "config.json")
        src = os.path.join(old, "config.json")
        if not os.path.exists(dst) and os.path.exists(src):
            # ★ 0.5.23: 先写临时文件再 os.replace —— 之前直接 copy2, 拷贝中途
            #   断电会留半个 config.json(之后 load 解析失败 → 记住的角色/IP 全丢)。
            import shutil
            import tempfile
            # ★ 0.5.29: 固定名 ".tmp" 在两个进程同时首次启动时会互相写坏;
            #   用 mkstemp 唯一名 + 失败清理
            fd, tmp = tempfile.mkstemp(prefix="config.", suffix=".tmp",
                                       dir=os.path.dirname(dst) or ".")
            os.close(fd)
            try:
                # ★ 0.5.30: copyfile 不复制只读属性(旧 config 只读时 copy2 后新
                #   配置也只读 → 之后 config.save 的 replace 永远失败)
                shutil.copyfile(src, tmp)
                os.replace(tmp, dst)
            except OSError:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
        try:
            with open(marker, "w", encoding="utf-8") as f:
                f.write("1")
        except OSError:
            pass
    except OSError:
        pass
