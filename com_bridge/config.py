# -*- coding: utf-8 -*-
"""GUI 配置持久化 —— 让程序记住"上次的角色/IP/是否运行中"。

## 为什么需要它
用户要求(2026-10-19):
  "副机模块需要增加一个记忆IP的功能和记忆启动状态的功能。
   如果程序是从启动状态退出的, 而非停止状态退出的,
   下次程序启动时自动重连上次连接的主机IP。"

要实现"开机后静默自动连接", 必须跨进程记住三件事:
  1. 上次选的**角色**(主电脑 / 副电脑) —— 决定了启动后跑什么
  2. 副机的**主电脑 IP** 与延迟目标(主机还要记方位)
  3. 退出时是否处于**运行中** —— 只有"运行状态下退出"才自动重连;
     用户主动点了"停止"再退出, 下次**不该**自作主张连上

## 存放位置
`<数据目录>\\config.json` —— 见 `paths.py`: 打包 exe 放程序旁边的
`data\\`（2026-12-17 起，用户要求数据不占 C 盘）；开发态/不可写时回退
`%LOCALAPPDATA%\\ComBridge`。
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time

# 配置版本: 将来结构变化时用于迁移/丢弃旧配置
CONFIG_VERSION = 1

# ★ 0.5.23: load-modify-save 的读改写要互斥 —— 后台 UpdateCheck 线程会调
#   update() 写缓存, 同时主线程 mark_running/mark_stopped 也改同一份文件,
#   不加锁时最后写入的会把 was_running/role/server_host 覆盖回去。
_LOCK = threading.RLock()

_DEFAULTS = {
    "version": CONFIG_VERSION,
    "role": "server",          # server | agent
    "side": "right",           # 副电脑位于主电脑的哪一侧
    "jitter_ms": 60.0,         # 抖动缓冲目标
    "server_host": "",         # 副机记住的主电脑 IP
    # ★ 只有它为 True 时才在下次启动自动连接(见模块说明)
    "was_running": False,
    # 上次退出时间(诊断用, 也让"多久没动过"可读)
    "last_exit": 0.0,
    # 界面配色: auto(跟随 Windows) | light | dark
    "ui_theme": "auto",
    # 自动更新检查的缓存(见 update_check.py): 上次检查时刻(epoch 秒)、
    # 查到的最新版本号与页面地址。用配置做缓存, 重开窗口不会重复请求。
    "update_checked_at": 0.0,
    "update_latest": "",
    "update_url": "",
}


def config_path() -> str:
    # 数据目录: 打包 exe → <exe 目录>\data(见 paths.data_dir); 开发态/回退 → %LOCALAPPDATA%
    from .paths import data_dir
    d = data_dir()
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "config.json")


def load() -> dict:
    """读取配置; 任何异常都退回默认值(配置坏掉不该阻止程序启动)。

    ★ 0.5.29: 加锁 —— 与 save() 的 os.replace 互斥(Windows 上别的线程正 open
      读时 replace 会 PermissionError → save 返回 False 静默丢状态)。
    """
    with _LOCK:
        return _load_unlocked()


def _load_unlocked() -> dict:
    """读取配置的实现(调用方须已持有 _LOCK; load() 的门面见上)。"""
    cfg = dict(_DEFAULTS)
    try:
        from .paths import migrate_from_legacy
        migrate_from_legacy()   # 首次切到 <exe>\data 时, 把旧 config 抄过来
        path = config_path()
        if not os.path.exists(path):
            return cfg
        # ★ 必须容 BOM(utf-8-sig): 用户用记事本 / PowerShell `Set-Content
        #   -Encoding UTF8` 改过配置时, 文件开头会带 UTF-8 BOM, 而
        #   `json.load` 遇到 BOM 直接抛 ValueError -> 整个配置退回默认值,
        #   表现是"明明 was_running=true 却不自动连接"(2026-10-23 实测踩到)。
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return cfg
        # 版本不符: 保守地只保留能认出的键
        if data.get("version") != CONFIG_VERSION:
            data.pop("version", None)
        for k, v in _DEFAULTS.items():
            if k not in data:
                continue
            dv = data[k]
            if isinstance(v, float):
                # ★ 0.5.23: NaN/Infinity 是 json 合法词, 进来会毒化音频数学,
                #   还会让界面构建 _fmt_num(nan) 抛异常(启动不了)。bool 也不算数。
                if isinstance(dv, (int, float)) and not isinstance(dv, bool):
                    try:
                        fv = float(dv)      # ★ 0.5.33: 超长 int(>308 位) float() 抛 OverflowError
                    except (OverflowError, ValueError):
                        continue
                    if math.isfinite(fv):
                        cfg[k] = fv           # int 也接受, 统一成 float
            elif isinstance(dv, type(v)):
                cfg[k] = dv
        return cfg
    except (OSError, ValueError, TypeError):
        return cfg


def save(cfg: dict) -> bool:
    """原子写入(先写临时文件再 replace), 避免断电/崩溃留下半个文件。

    返回是否成功 —— 失败时调用方可以决定是否提示用户,
    但**绝不抛异常**: 配置写不进去不该让程序崩。
    """
    # ★ 0.5.30: 公开 save() 之前没拿 _LOCK(内部调用方恰好持锁) —— 直接调用与
    #   load()/另一 save() 并发时 os.replace 会因读句柄 PermissionError 静默丢状态
    with _LOCK:
        return _save_unlocked(cfg)


def _save_unlocked(cfg: dict) -> bool:
    try:
        path = config_path()
        payload = dict(_DEFAULTS)
        payload.update({k: v for k, v in (cfg or {}).items() if k in _DEFAULTS})
        payload["version"] = CONFIG_VERSION
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                # allow_nan=False: 绝不把 NaN/Infinity 写进配置(下次读回来毒化)
                json.dump(payload, f, ensure_ascii=False, indent=2,
                          allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return True
    except (OSError, ValueError, TypeError):
        return False


def mark_running(role: str, side: str, jitter_ms: float,
                 server_host: str) -> bool:
    """启动成功时调用: 记住"现在是运行中"以及全部连接参数。

    下次进程启动时若看到 was_running=True, 就自动按这些参数连接。
    """
    with _LOCK:
        cfg = load()
        cfg.update({
            "role": role,
            "side": side,
            "jitter_ms": float(jitter_ms),
            "server_host": server_host or "",
            "was_running": True,
        })
        return save(cfg)


def mark_stopped() -> bool:
    """用户主动**停止**时调用: 清除"运行中"标志。

    ★ 这是"记忆启动状态"的关键语义: 用户点了停止, 说明他不想再连了,
      下次启动就不该自动连。与"直接关窗口/崩溃退出"区分开。
    """
    with _LOCK:
        cfg = load()
        cfg["was_running"] = False
        cfg["last_exit"] = time.time()
        return save(cfg)


def mark_exit_keeping_state() -> bool:
    """进程退出时调用(不改变 was_running): 只记录退出时间。"""
    with _LOCK:
        cfg = load()
        cfg["last_exit"] = time.time()
        return save(cfg)


def should_autostart() -> bool:
    """下次启动是否应自动连接(上次是在运行状态下退出的)。"""
    return bool(load().get("was_running"))


def update(**kwargs) -> bool:
    """更新任意已知字段(角色切换/IP 输入等即时保存)。"""
    with _LOCK:
        cfg = load()
        for k, v in kwargs.items():
            if k in _DEFAULTS:
                cfg[k] = v
        return save(cfg)


def default_host_for_autostart() -> str:
    """自动重连时用的主机地址(空字符串表示还没填过)。"""
    return str(load().get("server_host") or "")
