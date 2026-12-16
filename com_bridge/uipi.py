# -*- coding: utf-8 -*-
"""UIPI 检测: "副机前台是提权窗口时鼠标失灵"的识别与提示。

## 问题(2026-12-16 用户实测)

副机(agent)以**普通权限**(Medium IL, 未提权)运行时:
  打开任务管理器(Task Manager), 或让 ThrottleStop 这类**提权**程序
  处于前台 —— 鼠标立刻"失灵"(光标不动、点击无效), 键盘也没反应;
  把前台切到别的窗口立刻恢复。

## 根因(Windows 安全边界, 不是本程序的 bug)

UIPI(User Interface Privilege Isolation, 用户界面特权隔离)规定:
  **低完整性(Medium)进程 SendInput 注入的输入, 到不了高完整性
  (High IL, 即以管理员身份运行)的窗口** —— 由系统**静默丢弃**,
  SendInput 的返回值与 GetLastError 都不提示被拦截。

副机 agent 正是用 SendInput 把主电脑转发的键鼠事件注入本机的,
所以前台一旦是提权窗口, 注入就全部无效。

  * 任务管理器: 清单里带 autoElevate=true -> 自动以高完整性运行;
  * ThrottleStop 等需要管理员权限的工具 -> 高完整性运行;
  * 主电脑侧同理: 低级钩子(WH_MOUSE_LL / WH_KEYBOARD_LL)也受 UIPI
    限制 —— 主电脑前台是提权窗口时钩子收不到输入(见 server.py 的
    `_hook_settle` 相关日志), 同一个根因。

**唯一可行的解决**: Com Bridge 也以管理员身份运行
  (High -> High 不受 UIPI 限制)。uiAccess 绕过需要代码签名 +
  Program Files 安装, 本项目(未签名、单文件)不适用。

## 本模块的职责

只做**检测**与**提示**, 不改变注入行为(注入照常发, 被丢是系统的事):
  * `blocks_injection(self_elevated, fg_elevated)`  纯函数判据(可单测)
  * `foreground_info()`   前台窗口的 (pid, 进程名, 是否提权)
  * `UipiWatch`           注入热路径用的**节流**检测器(默认 0.25s 一次)

上层(agent)拿到 `blocked=True` 时会计数、写日志; GUI 状态窗口的
"注入权限"一行把它显式摆出来 —— 不让"鼠标失灵"因为系统静默丢事件
而变成一桩无头悬案。
"""

from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32
_advapi32 = ctypes.windll.advapi32

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20          # TOKEN_INFORMATION_CLASS.TokenElevation

# 64 位下 HANDLE/指针必须显式声明 argtypes/restype(同 input.py 的约定)。
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                  wintypes.DWORD]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
_kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD)]
_advapi32.OpenProcessToken.restype = wintypes.BOOL
_advapi32.OpenProcessToken.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
_advapi32.GetTokenInformation.restype = wintypes.BOOL
_advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD)]
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.GetForegroundWindow.argtypes = []
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                              ctypes.POINTER(wintypes.DWORD)]


def blocks_injection(self_elevated: bool, fg_elevated: bool) -> bool:
    """纯判据: 注入是否会被 UIPI 拦截。

    只有"本进程未提权 + 前台窗口属于提权进程"这一种组合会被拦截;
    本进程已提权时(High -> High)不受限制。
    """
    return bool(fg_elevated) and not bool(self_elevated)


def _pid_elevated(pid: int) -> bool:
    """pid 对应进程是否已提权(High IL)。查询失败返回 False(不误报)。"""
    if not pid:
        return False
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False,
                              int(pid))
    if not h:
        return False
    try:
        tok = wintypes.HANDLE()
        if not _advapi32.OpenProcessToken(h, TOKEN_QUERY,
                                           ctypes.byref(tok)):
            return False
        try:
            val = wintypes.DWORD(0)
            ret = wintypes.DWORD(0)
            if not _advapi32.GetTokenInformation(
                    tok, TOKEN_ELEVATION, ctypes.byref(val),
                    ctypes.sizeof(val), ctypes.byref(ret)):
                return False
            return bool(val.value)
        finally:
            _kernel32.CloseHandle(tok)
    finally:
        _kernel32.CloseHandle(h)


def _pid_name(pid: int) -> str:
    """pid 对应进程的可执行文件名(用于日志/提示; 取不到返回空串)。"""
    if not pid:
        return ""
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False,
                              int(pid))
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = wintypes.DWORD(len(buf))
        if not _kernel32.QueryFullProcessImageNameW(h, 0, buf,
                                                     ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value)
    finally:
        _kernel32.CloseHandle(h)


def foreground_info() -> tuple[int, str, bool]:
    """当前前台窗口的 (pid, 进程名, 是否提权)。取不到返回 (0, "", False)。"""
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return 0, "", False
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return 0, "", False
        return int(pid.value), _pid_name(pid.value), _pid_elevated(pid.value)
    except Exception:  # noqa: BLE001
        return 0, "", False


class UipiWatch:
    """注入热路径上的 UIPI 检测器(节流)。

    副机输入可高达 1000 事件/秒, 没必要每个事件都查一次前台窗口
    (查询要 OpenProcess + 取令牌, 微秒级但也没理由白做)。
    每 INTERVAL_S 秒才真正查询一次, 其余时间返回上次结果。

    本进程是否提权只查一次 —— 进程权限在生命周期内不会变。
    """

    # 查询间隔(秒)。0.25s: 用户把前台切到任务管理器后几乎立刻能反映出来,
    # 又比输入事件率低三个数量级。
    INTERVAL_S = 0.25

    def __init__(self, interval_s: float = INTERVAL_S,
                 self_elevated: bool | None = None):
        self._interval = max(0.0, float(interval_s))
        self._next = 0.0            # 下次允许真正查询的单调时刻
        self._blocked = False
        self._exe = ""
        if self_elevated is None:
            try:
                from .elevated import is_elevated
                self_elevated = is_elevated()
            except Exception:       # noqa: BLE001
                self_elevated = False
        self.self_elevated = bool(self_elevated)

    def poll(self, now: float | None = None, *,
             probe=None) -> tuple[bool, str]:
        """返回 (是否被 UIPI 拦截, 前台进程名)。节流: 未到期直接返回上次结果。

        probe: 可注入的检测函数(默认 `foreground_info`), 便于单测。
        """
        if now is None:
            now = time.monotonic()
        if now < self._next:
            return self._blocked, self._exe
        self._next = now + self._interval
        try:
            _pid, exe, fg_elev = (probe or foreground_info)()
        except Exception:           # noqa: BLE001
            _pid, exe, fg_elev = 0, "", False
        self._blocked = blocks_injection(self.self_elevated, fg_elev)
        self._exe = exe if self._blocked else ""
        return self._blocked, self._exe

    @property
    def last(self) -> tuple[bool, str]:
        """最近一次检测结果(不触发新查询)。"""
        return self._blocked, self._exe
