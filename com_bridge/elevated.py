# -*- coding: utf-8 -*-
"""提权自启管理: 让 GUI 里的一个按钮完成"登录时以最高权限自动启动"的注册。

## 为什么是"计划任务 + RunLevel Highest"而不是 Windows 服务

服务跑在 Session 0, 那里没有用户桌面 —— 装在服务里的低级钩子**收不到
你会话的键鼠**(等于哑巴)。Deskflow 自己也没让服务装钩子: 它的 Windows
服务(SYSTEM)只是个启动器, 真正装钩子的 deskflow-core 是服务用**用户令牌
在用户会话里提权拉起**的(daemon 日志: `running command (elevated)`)。
"登录计划任务 + RunLevel Highest" 与之完全等价, 且以后每次登录自动
启动、无 UAC 弹窗。

## GUI 集成的实现方式

注册/卸载需要管理员权限。GUI 进程本身保持未提权(用户平时手动启动时
不该被迫弹 UAC), 点按钮时才用 `ShellExecuteW(verb="runas")` 提权调起
**本 exe 自己**, 带 `--install-elevated` / `--uninstall-elevated` 隐藏
参数在子进程里完成注册后立即退出 —— 这是 Windows 上 GUI 程序请求
一次 UAC 的标准做法(ShellExecute 带 runas 是官方文档姿势)。

★ 子进程回传结果: 写到 %TEMP% 下的结果文件, GUI 轮询等待后读取展示
  (提权进程与普通进程之间最简单可靠的信道; stdout 不可用, 因为
  --noconsole 打包下子进程没有控制台)。
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import time

TASK_NAME = "ComBridgeElevatedAutostart"
_RESULT_TIMEOUT_S = 45.0   # ★ 0.5.31: 要盖住子进程最坏(30s powershell + 6s 查询)


def _result_path(tag: str) -> str:
    # ★ 0.5.31: TEMP 为空/未设时以前进 cwd(相对路径) → 父子进程 cwd 不同就对不上;
    #   用 tempfile.gettempdir() 并绝对化
    base = os.environ.get("TEMP") or tempfile.gettempdir()
    return os.path.abspath(os.path.join(base, f"combridge_elev_{tag}.txt"))


def is_elevated() -> bool:
    """当前进程是否已提权(供 GUI 状态展示)。"""
    try:
        advapi = ctypes.windll.advapi32
        kernel = ctypes.windll.kernel32
        from ctypes import wintypes
        advapi.OpenProcessToken.restype = wintypes.BOOL
        advapi.OpenProcessToken.argtypes = [
            wintypes.HANDLE, wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE)]
        tok = wintypes.HANDLE()
        if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008,
                                       ctypes.byref(tok)):
            return False
        try:                                 # ★ 0.5.27: 句柄要关, 以前每次都漏
            v = wintypes.DWORD()
            rl = wintypes.DWORD()
            advapi.GetTokenInformation.restype = wintypes.BOOL
            return bool(advapi.GetTokenInformation(tok, 20, ctypes.byref(v),
                                                   4, ctypes.byref(rl))
                        and v.value)
        finally:
            try:
                kernel.CloseHandle(tok)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        return False


def task_exists(force: bool = False) -> bool:
    """自启任务是否已注册。

    ★★★ 为什么不能只用 schtasks(用户实测"每次操作卡 3 秒"):
      `subprocess.run(["schtasks", ...])` 要**创建子进程** ——
      在打包 exe 里(单文件解包 + 杀软扫描)实测可达 1~3 秒。
      它在主线程被调用就会**冻住整个界面**, 这正是用户报的
      "启动/开启自启/关闭自启时锁死 3 秒"。

    ★★★ 缓存必须能被**主动作废**(这里踩过一个真实回归):
      注册/卸载发生在**提权子进程**里, 那里调 `invalidate_task_cache()`
      只清掉子进程自己的内存, **父进程的缓存纹丝不动**。
      于是父进程操作完成后查询仍返回旧值 -> 界面继续显示"未启用"
      -> 用户认为"注册不成功"。
      所以: 任何"状态可能已变"的地方, 都必须显式 `force=True` 或先
      调 `invalidate_task_cache()`。
    """
    cached = _TASK_EXISTS_CACHE.get("value")
    if cached is not None and not force:
        return bool(cached)
    result = _query_task_real(0.35)
    if result is None:
        # ★ 0.5.31: 冷启动/杀软下 schtasks 可达 1~3s —— 0.35s 不够, 再给一次机会
        result = _query_task_real(2.0)
    # ★ 0.5.30: 查询失败/超时(None)不再缓存成 False —— 以前一次偶发超时就永久
    #   认为"管理员任务不存在"(不重提权/界面错/又写 HKCU 导致登录双启动)
    if result is not None:
        _TASK_EXISTS_CACHE["value"] = result
        return bool(result)
    return bool(cached)


_TASK_EXISTS_CACHE: dict[str, bool] = {}


def invalidate_task_cache() -> None:
    """作废查询缓存。注册/卸载后**必须**调用, 否则界面显示旧状态。"""
    _TASK_EXISTS_CACHE.pop("value", None)


def _query_task_real(timeout: float = 0.35) -> bool | None:
    """真正查询(可能起子进程)。**只应由后台线程调用**。

    ★ timeout 给得很小: schtasks 正常情况下 15~30ms 就返回; 若它卡住,
      说明系统调度服务有问题 —— 此时宁可判"未知(False)"也不要冻界面。
    """
    try:
        r = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME],
            capture_output=True, timeout=max(0.3, timeout),
            # ★ 0.5.27: 打包的 --noconsole GUI 起子进程不带 CREATE_NO_WINDOW
            #   会闪一个控制台黑框
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return None                     # 未知(超时/启动失败) — 调用方不得缓存

def _run_elevated_child(mode: str, tag: str = "") -> int:
    """在(已被 runas 提权的)子进程里执行注册/卸载, 返回退出码。

    mode: "install" | "uninstall"
    tag:  父进程通过 `--elevated-tag` 传来的结果文件名标记 —— 结果写到
          对应文件, 供父进程轮询读取。(提权子进程环境是全新的,
          环境变量传不过去, 所以必须走命令行。)
    """
    try:
        rc = _do_install_admin() if mode == "install" else _do_uninstall_admin()
        # 状态已变 -> 清掉查询缓存, 否则界面显示的仍是旧状态
        invalidate_task_cache()
        if tag:
            with open(_result_path(tag), "w", encoding="utf-8") as f:
                # ★ 把 PowerShell 的真实错误一起带回去: "ok rc=1" 什么
                #   都说明不了, 而 Access denied / 参数不合法 的处理方式
                #   完全不同。父进程会把它拼进用户可见的提示。
                detail = (LAST_ERROR or "").replace("\n", " ")[:300]
                f.write(f"ok rc={rc}" + (f" detail={detail}" if detail
                                         and rc != 0 else "") + "\n")
        return rc
    except Exception as exc:  # noqa: BLE001
        invalidate_task_cache()
        if tag:
            try:
                with open(_result_path(tag), "w", encoding="utf-8") as f:
                    f.write(f"error {exc}\n")
            except OSError:
                pass
        return 1


def _powershell(script: str) -> int:
    """跑一段 PowerShell(已是管理员上下文), 返回退出码。

    ★ 失败时把 stderr 记进 LAST_ERROR —— 否则上层只能报"退出码 1",
      用户和我们都不知道真实原因(Access denied / 任务不存在 /
      参数不合法 全都长得一样)。
    """
    global LAST_ERROR
    LAST_ERROR = ""
    # ★ 让 PowerShell 用 UTF-8 输出: 否则中文 Windows 上 stderr 是 GBK,
    #   我们按 UTF-8 解码会得到乱码("�ܾ�����"), 用户看不到真实原因。
    #   OutputEncoding 管 stdout, 错误流同样受影响。
    wrapped = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        "$OutputEncoding=[System.Text.Encoding]::UTF8;" + script
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-Command", wrapped],
            capture_output=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        LAST_ERROR = "PowerShell 超时(30s)"
        return 124
    except OSError as exc:
        LAST_ERROR = f"无法启动 PowerShell: {exc}"
        return 125
    if r.returncode != 0:
        # ★ 编码: 中文 Windows 上 PowerShell 的 stderr 是**本地代码页**
        #   (GBK/936), 直接按 UTF-8 解码会得到乱码(实测:
        #   "Register-ScheduledTask : �ܾ����ʡ�")。先试 UTF-8, 失败退
        #   回 mbcs(Windows 的 ANSI 代码页), 保证用户看到可读的原因。
        def _decode(b: bytes) -> str:
            if not b:
                return ""
            for enc in ("utf-8", "mbcs", "gbk"):
                try:
                    return b.decode(enc).strip()
                except (UnicodeDecodeError, LookupError):
                    continue
            return b.decode("utf-8", "replace").strip()

        err = _decode(r.stderr or b"")
        out = _decode(r.stdout or b"")
        LAST_ERROR = (err or out or f"退出码 {r.returncode}")[:400]
    return r.returncode


# 最近一次 _powershell 的错误文本(供上层拼进用户可见的消息)
LAST_ERROR = ""


# ★★★ 计划任务的动作参数必须带静默标志(2026-10-26 用户报障):
#   "开机自启没有后台静默, 而是前台弹出 GUI"。
#   原因: 这里原来只注册 `gui` 子命令, **没有 --autostart** —— 任务拉起时程序
#   走"正常启动"分支, 于是登录后直接把窗口怼到用户面前。
#   HKCU\...\Run 那条路一直是对的(autostart._with_flag 会补标志), 只有计划
#   任务这条漏了。
SILENT_ARG = "--autostart"


def _exe_path() -> tuple[str, str]:
    """返回 (exe, 默认参数) —— 计划任务的动作项。

    打包场景: dist 里的 com-bridge-gui.exe, 参数 "gui --autostart"。
    源码场景: python.exe, 参数 '-m com_bridge.gui --autostart' —— exe 路径里
    可能 有空格, 由 _do_register 负责加引号。
    """
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable), "gui " + SILENT_ARG
    here = os.path.dirname(os.path.abspath(__file__))
    dist = os.path.join(os.path.dirname(here), "dist", "com-bridge-gui.exe")
    if os.path.exists(dist):
        return dist, "gui " + SILENT_ARG
    # 源码兜底: 用同目录 pythonw.exe(无黑框)跑模块(任务只在本机有效)
    _py = sys.executable
    try:
        _pw = os.path.join(os.path.dirname(_py), "pythonw.exe")
        if os.path.exists(_pw):
            _py = _pw
    except OSError:
        pass
    return _py, "-m com_bridge.gui " + SILENT_ARG


def task_action_args() -> str | None:
    """读现有计划任务的**动作参数**(判断是否为静默自启)。失败返回 None。

    ★ 只在启动时后台调用一次(子进程 ~0.2s), 不进任何热路径。
      `/XML ONE` 的输出里只有一个 <Arguments> 节点。
    """
    try:
        r = subprocess.run(
            ["schtasks", "/Query", "/TN", TASK_NAME, "/XML", "ONE"],
            capture_output=True, timeout=4.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode != 0:
            return None
        raw = r.stdout
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw[:200]:
            for _enc in ("utf-16", "utf-16-le", "utf-16-be"):
                try:
                    text = raw.decode(_enc)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                text = raw.decode("utf-8", "replace")
        else:
            text = raw.decode("utf-8-sig", "replace")
        if "<Arguments>" not in text:
            return ""
        return text.split("<Arguments>", 1)[1].split("</Arguments>", 1)[0]
    except (OSError, subprocess.SubprocessError):
        return None


def task_is_silent() -> bool | None:
    """计划任务的动作带静默标志吗? None = 查不到(任务不存在/查询失败)。"""
    args = task_action_args()
    if args is None:
        return None
    return SILENT_ARG in args.split()


def _ps_quote(s: str) -> str:
    """PowerShell 单引号字符串转义: 内部单引号翻倍。"""
    return "'" + s.replace("'", "''") + "'"


def _full_user(env: dict | None = None) -> str:
    """当前账户的完整名(域\\用户), 用于计划任务主体。纯函数, 便于单测。

    ★★★ 为什么不能直接用 USERDOMAIN(2026-10-26 实测踩到):
      工作组机器上 `USERDOMAIN` 是 **"WORKGROUP"** —— 拿它拼
      `New-ScheduledTaskPrincipal -UserId` 会注册失败:
          HRESULT 0x80070534 "账户名与安全标识间无任何映射"
      本地账户的真实域是**计算机名**(如 CORVO-LAPTOP\\gaoxi)。
      所以域为 WORKGROUP(或空)时退回 COMPUTERNAME。
    """
    env = os.environ if env is None else env
    user = env.get("USERNAME", "") or ""
    dom = env.get("USERDOMAIN", "") or ""
    if not dom or dom.upper() == "WORKGROUP":
        dom = env.get("COMPUTERNAME", "") or ""
    return f"{dom}\\{user}" if dom and user else user


def _register_script(exe: str, exe_args: str, full_user: str,
                     enabled: bool = True,
                     workdir: str | None = None) -> str:
    """注册登录任务的 PowerShell 脚本(纯函数, 便于单测)。

    ★ enabled=False: 注册完**立刻禁用** —— 对应「管理员权限=开、开机自启=关」:
      这个任务只用来让程序以管理员身份运行(手动启动时按需提权), 不许它
      自己在登录时把程序拉起来。
    """
    script = (
        f"$ErrorActionPreference='Stop';"
        f"try {{ Unregister-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} "
        f"-Confirm:$false -ErrorAction SilentlyContinue }} catch {{ }};"
        f"$a = New-ScheduledTaskAction -Execute {_ps_quote(exe)} "
        f"-Argument {_ps_quote(exe_args)}"
        + (f" -WorkingDirectory {_ps_quote(workdir)}" if workdir else "")
        + ";"
        f"$t = New-ScheduledTaskTrigger -AtLogOn "
        f"-User {_ps_quote(full_user)};"
        f"$p = New-ScheduledTaskPrincipal -UserId {_ps_quote(full_user)} "
        f"-RunLevel Highest -LogonType Interactive;"
        f"$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
        f"-DontStopIfGoingOnBatteries -StartWhenAvailable "
        f"-ExecutionTimeLimit (New-TimeSpan -Seconds 0);"
        f"Register-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} "
        f"-Action $a -Trigger $t -Principal $p -Settings $s | Out-Null;"
    )
    if not enabled:
        script += (f"Disable-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} "
                   f"| Out-Null;")
    return script + "exit 0"


def _do_register(enabled: bool = True) -> int:
    exe, exe_args = _exe_path()
    full_user = _full_user()
    wd = None
    if not getattr(sys, "frozen", False):
        # ★ 0.5.29: 源码兜底 `python -m com_bridge.gui` 的 sys.path[0]=cwd; 计划
        #   任务默认 cwd 是 System32 → ModuleNotFoundError。给 -WorkingDirectory
        #   (包父目录) —— 与 request_elevated 的 lpDirectory 同一修法
        wd = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return _powershell(_register_script(exe, exe_args, full_user, enabled,
                                        workdir=wd))


def _do_unregister() -> int:
    script = (
        f"$t = Get-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} "
        "-ErrorAction SilentlyContinue; if (-not $t) { exit 0 }; "
        f"try {{ Unregister-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} "
        f"-Confirm:$false -ErrorAction Stop; exit 0 }} "
        f"catch {{ exit 2 }}"
    )
    return _powershell(script)


def _do_set_enabled(enabled: bool) -> int:
    """启用/禁用登录任务 —— 「开机自启」开关在管理员权限下的实现(需管理员)。"""
    verb = "Enable-ScheduledTask" if enabled else "Disable-ScheduledTask"
    return _powershell(
        f"$ErrorActionPreference='Stop'; "
        f"{verb} -TaskName {_ps_quote(TASK_NAME)} | Out-Null; exit 0")


def task_enabled() -> bool | None:
    """登录任务是否存在且处于**启用**状态(None = 不存在/查不到)。

    ★ 用 PowerShell 读 `State` 枚举名(Ready/Running/Disabled): 与系统语言
      无关; 中文 Windows 上 schtasks 的文本是本地化的("已禁用"), 不能硬解析。
    ★ 会起子进程(~0.5s) —— **只在后台线程/提权子进程里调**。
    """
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"$t = Get-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} "
             f"-ErrorAction SilentlyContinue; "
             f"if ($t) {{ $t.State }} else {{ 'MISSING' }}"],
            capture_output=True, timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.decode("utf-8", "replace").strip()
    if out in ("Ready", "Running", "Queued"):
        return True
    if out == "Disabled":
        return False
    if out == "MISSING":
        # ★ 0.5.32: 任务不存在(被手工删/已卸载) = 没启用(False), 不是"查不到(None)" ——
        #   否则 _do_uninstall_admin 会把"-3 无法确认"报给"任务已不存在"的卸载
        return False
    return None


def _do_install_admin() -> int:
    """「管理员权限」开: 注册最高权限登录任务, 并**保持原来的开机自启状态**。

    * 原来开着普通自启(HKCU Run) -> 任务保持启用 + 删掉 Run 值(登录后由
      最高权限任务拉起, 天生是管理员);
    * 原来没开自启 -> 任务注册后立刻禁用(只要管理员权限, 不自动启动;
      手动启动时由 relaunch_elevated() 用一次 UAC 以管理员身份重启自己)。
    """
    was_auto = False
    try:
        from . import autostart
        was_auto = autostart.is_enabled()
    except Exception:  # noqa: BLE001
        was_auto = False
    rc = _do_register(enabled=was_auto)
    if rc == 0 and was_auto:
        try:
            from . import autostart
            # ★ 只删 Run 值, 绝不能走 autostart.disable() 那类会顺带动
            #   任务的东西 —— 这个任务正是我们刚注册的「管理员权限」。
            autostart.delete_run_value()
        except Exception:  # noqa: BLE001
            pass
    return rc


def _do_uninstall_admin() -> int:
    """「管理员权限」关: 移除登录任务, 并把原来的开机自启状态还原回去。

    任务启用着 = 之前「开机自启」是开的 -> 卸载后恢复普通自启(HKCU Run);
    任务禁用着 = 之前没开自启 -> 什么都不用补。
    """
    global LAST_ERROR
    was_auto = task_enabled()
    if was_auto is None:
        # ★ 0.5.31: 查询失败/超时(None) ≠ 原本没开自启 —— 以前会把用户开着的开机自启
        #   静默丢掉; 无法确认就中止卸载
        LAST_ERROR = "无法确认原任务启用状态, 已中止卸载"
        return -3
    rc = _do_unregister()
    if rc == 0 and was_auto:
        try:
            from . import autostart
            ok, msg = autostart.enable()
            if not ok:
                LAST_ERROR = f"任务已删除, 但恢复普通开机自启失败: {msg}"
                return -4
        except Exception as exc:  # noqa: BLE001
            LAST_ERROR = f"任务已删除, 但恢复普通开机自启异常: {exc}"
            return -4
    return rc


# ---------------------------------------------------------------- 父进程侧

def _shell_runas(exe: str, params: str, nshow: int = 0,
                 directory: str | None = None) -> tuple[bool, int]:
    """用 ShellExecuteExW(verb=runas) 以管理员身份拉起 exe。

    返回 (成功, 错误码)。错误码 1223/5 = 用户取消 UAC / 拒绝访问。
    directory: 子进程工作目录(lpDirectory); None = 继承当前 cwd。
    """
    SEE_MASK_NOCLOSEPROCESS = 0x40

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint), ("fMask", ctypes.c_uint),
            ("hwnd", ctypes.c_void_p), ("lpVerb", ctypes.c_wchar_p),
            ("lpFile", ctypes.c_wchar_p), ("lpParameters", ctypes.c_wchar_p),
            ("lpDirectory", ctypes.c_wchar_p), ("nShow", ctypes.c_int),
            ("hInstApp", ctypes.c_void_p), ("lpIDList", ctypes.c_void_p),
            ("lpClass", ctypes.c_wchar_p), ("hkeyClass", ctypes.c_void_p),
            ("dwHotKey", ctypes.c_uint), ("hIconOrMonitor", ctypes.c_void_p),
            ("hProcess", ctypes.c_void_p),
        ]

    sei = SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "runas"
    sei.lpFile = exe
    sei.lpParameters = params
    if directory:
        sei.lpDirectory = directory
    sei.nShow = nshow        # 0=SW_HIDE(子进程只做注册), 1=SW_SHOWNORMAL
    # ★ 0.5.27: 必须用 use_last_error=True 的 WinDLL —— ctypes.windll 共享实例
    #   默认不记 last error, get_last_error() 拿不到真实错误码(取消 UAC 会报 0)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        return False, int(ctypes.get_last_error())
    # ★ 0.5.27: SEE_MASK_NOCLOSEPROCESS 给的进程句柄要还, 否则每次提权漏一个
    if sei.hProcess:
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle(sei.hProcess)
        except Exception:  # noqa: BLE001
            pass
    return True, 0


def relaunch_elevated() -> bool:
    """以管理员身份重新拉起自己(手动启动且「管理员权限」开着时用)。

    ★ 登录自启那条路本来就是最高权限任务直接拉起, 不会走到这里; 这里只
      服务「管理员权限=开、开机自启=关」时的手动双击: 普通权限进程用一次
      UAC 把以管理员身份的自己拉起来, 然后**当前进程立即退出**。
    返回 True = 已拉起(调用方应 return); False = 用户取消/失败(继续普通权限)。
    """
    if getattr(sys, "frozen", False):
        exe = os.path.abspath(sys.executable)
        params = ""                     # launch_gui 直接进 gui, 不带静默标志
    else:
        exe = sys.executable
        params = "-m com_bridge.gui"
        # ★ 0.5.30: 源码分支要显式 lpDirectory(包父目录) —— 与 request_elevated 一致,
        #   否则从别的 cwd 启动时提权子进程 ModuleNotFoundError
        cwd = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        ok, _err = _shell_runas(exe, params, nshow=1, directory=cwd)
        return bool(ok)
    ok, _err = _shell_runas(exe, params, nshow=1)
    return bool(ok)


def request_elevated(mode: str) -> tuple[bool, str]:
    """GUI 调用: 以管理员身份执行「管理员权限」开关的注册/卸载, 等待结果。

    返回 (成功与否, 给用户看的消息)。用户拒绝 UAC 时返回明确提示。
    mode: "install"(开) | "uninstall"(关)
    """
    if is_elevated():
        # 已提权(比如本就由最高权限任务拉起): 直接执行, 不再弹 UAC
        rc = (_do_install_admin() if mode == "install"
              else _do_uninstall_admin())
        if rc == 0:
            invalidate_task_cache()     # ★ 0.5.30: 状态变了要作废缓存
        if rc == 0:
            return True, ("已开启管理员权限(本次进程已是管理员, 未弹窗)"
                          if mode == "install" else "已关闭管理员权限")
        return False, f"操作失败(退出码 {rc})"

    tag = f"{mode}_{int(time.time() * 1000) & 0xFFFFFF}"
    try:
        os.unlink(_result_path(tag))
    except OSError:
        pass

    # ★ 结果通道只能走**命令行参数**: ShellExecuteW(runas) 拉起的提权
    #   子进程拿的是全新环境, os.environ 里塞的变量**传不过去**
    #   (与 CreateProcess 不同, 它不继承调用方环境块的自定义项)。
    #   子进程把 tag 写进结果文件名, 父进程按名轮询。
    cwd = None
    if getattr(sys, "frozen", False):
        exe = sys.executable
        params = f'--elevated-child {mode} --elevated-tag {tag}'
    else:
        # ★ 0.5.27: 源码运行时不能用 sys.argv[0](可能是 cli.py) —— 用
        #   python -m com_bridge.gui --elevated-child ...
        # ★ 0.5.28: -m 的 sys.path[0] 是 cwd → 必须显式给 lpDirectory=包父目录,
        #   否则从别的 cwd 启动时子进程 ModuleNotFoundError
        exe = sys.executable
        params = (f'-m com_bridge.gui --elevated-child {mode} '
                  f'--elevated-tag {tag}')
        cwd = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ok, err = _shell_runas(exe, params, nshow=0, directory=cwd)
    if not ok:
        if err in (1223, 5):   # ERROR_CANCELLED / ACCESS_DENIED
            return False, "已取消(未授予管理员权限)"
        return False, f"提权请求失败(错误 {err})"

    # 等子进程写结果文件(它只做一次 schtasks 注册, 几秒即完)
    deadline = time.monotonic() + _RESULT_TIMEOUT_S
    path = _result_path(tag)
    while time.monotonic() < deadline:
        if os.path.exists(path):
            time.sleep(0.2)
            try:
                with open(path, encoding="utf-8") as f:
                    content = f.read().strip()
            except OSError:
                # ★ 0.5.30: 瞬时占用/半截 → 继续轮询, 别当成最终失败
                time.sleep(0.1)
                continue
            if not content:
                # 子进程刚 open("w") 还没写完 → 等它写完
                time.sleep(0.1)
                continue
            try:
                os.unlink(path)
            except OSError:
                pass
            if content.startswith("ok"):
                # 格式: "ok rc=N" 或 "ok rc=N detail=<PowerShell 错误>"
                rc_part = content[len("ok"):].strip()
                rc_val = -1
                detail = ""
                if rc_part.startswith("rc="):
                    rest = rc_part[3:].strip()
                    head = rest.split("detail=", 1)
                    try:
                        rc_val = int(head[0].split()[0]) if head[0].strip() \
                            else -1
                    except (ValueError, IndexError):
                        rc_val = -1
                    if len(head) > 1:
                        detail = head[1].strip()
                else:
                    # ★ 0.5.30: 没有 rc= 不再是"默认成功"(解析 truncated 结果会误报 ok)
                    rc_val, detail = -1, rc_part
                if rc_val != 0:
                    # ★ 把真实原因告诉用户, 并给出可操作的建议。
                    #   只报"退出码 1"等于没说 —— 拒绝访问和参数不合法
                    #   的处理方式完全不同。
                    low = detail.lower()
                    if "access is denied" in low or "0x80070005" in low:
                        advice = "拒绝访问, 请确认 UAC 弹窗中点的是「是」"
                    elif "already exists" in low:
                        advice = "任务已存在, 请先点「移除自启」再重新注册"
                    elif "cannot find" in low or "not found" in low:
                        advice = "系统找不到任务计划服务, 请检查服务是否被禁用"
                    else:
                        advice = "计划任务服务拒绝了操作"
                    msg = f"操作失败: {advice}"
                    if detail:
                        msg += f" (系统信息: {detail})"
                    return False, msg
                return True, ("已开启管理员权限 —— 之后启动将以管理员身份运行"
                              if mode == "install"
                              else "已关闭管理员权限 —— 之后启动以普通权限运行")
            if content.startswith("error"):
                return False, f"注册失败: {content[6:]}"
            return False, f"结果异常: {content}"
        time.sleep(0.2)
    return False, "等待超时(子进程未回报, 请重试或查看日志)"
