# -*- coding: utf-8 -*-
"""UIPI 回归测试: 副机前台是提权窗口时的"鼠标失灵"(2026-12-16 用户报障)。

现象: 当鼠标属于副机时, 打开副机的任务管理器(或让 ThrottleStop 这类
提权程序处于前台), 鼠标就会"失灵"。

根因: UIPI 规定普通权限(Medium)进程 SendInput 注入的输入到不了
提权(High)窗口 —— 系统**静默丢弃**(不报错)。agent 就是以普通权限
用 SendInput 注入主电脑转发来的键鼠事件的。解决只有同权限:
Com Bridge 以管理员身份运行(或在界面里开启「管理员自启」)。

本文件锁住: 纯判据、节流检测器、接入点(agent 输入热路径 / 状态窗口 /
管理员自启开关)。
"""
import inspect
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from com_bridge.uipi import UipiWatch, blocks_injection  # noqa: E402


# ---------------------------------------------------------------- 纯判据

def test_blocks_injection_truth_table():
    """只有"本进程未提权 + 前台是提权进程"这一种组合会被 UIPI 拦截。"""
    assert blocks_injection(self_elevated=False, fg_elevated=True) is True
    assert blocks_injection(self_elevated=False, fg_elevated=False) is False
    assert blocks_injection(self_elevated=True, fg_elevated=True) is False
    assert blocks_injection(self_elevated=True, fg_elevated=False) is False


class _Probe:
    """可控的前台检测替身: 记录调用次数, 返回预设三元组。"""

    def __init__(self, pid=1234, exe="Taskmgr.exe", elevated=True):
        self.calls = 0
        self.val = (pid, exe, elevated)

    def __call__(self):
        self.calls += 1
        return self.val


# ---------------------------------------------------------------- 节流检测器

def test_watch_blocks_when_foreground_elevated():
    p = _Probe(exe="ThrottleStop.exe", elevated=True)
    w = UipiWatch(interval_s=0.0, self_elevated=False)
    blocked, exe = w.poll(now=1.0, probe=p)
    assert blocked is True and exe == "ThrottleStop.exe"
    assert w.last == (True, "ThrottleStop.exe")


def test_watch_not_blocked_when_self_elevated():
    p = _Probe(elevated=True)
    w = UipiWatch(interval_s=0.0, self_elevated=True)
    blocked, exe = w.poll(now=1.0, probe=p)
    assert blocked is False and exe == ""


def test_watch_throttles_probe_calls():
    """0.25s 内不得重复查询(输入可达 1000 事件/秒)。"""
    p = _Probe(elevated=True)
    w = UipiWatch(interval_s=0.25, self_elevated=False)
    w.poll(now=10.0, probe=p)
    w.poll(now=10.05, probe=p)
    w.poll(now=10.2, probe=p)
    assert p.calls == 1
    w.poll(now=10.26, probe=p)
    assert p.calls == 2


def test_watch_clears_when_foreground_returns_to_normal():
    p = _Probe(elevated=True)
    w = UipiWatch(interval_s=0.0, self_elevated=False)
    blocked, exe = w.poll(now=1.0, probe=p)
    assert blocked and exe == "Taskmgr.exe"
    p.val = (4321, "explorer.exe", False)
    blocked, exe = w.poll(now=2.0, probe=p)
    assert blocked is False and exe == ""


def test_watch_probe_exception_does_not_raise():
    """检测本身失败不得影响注入热路径(不误报、不抛)。"""
    def boom():
        raise OSError("boom")
    w = UipiWatch(interval_s=0.0, self_elevated=False)
    blocked, exe = w.poll(now=1.0, probe=boom)
    assert blocked is False and exe == ""


# ---------------------------------------------------------------- agent 接入

def test_agent_notes_uipi_on_input_path():
    """_on_input_event 必须调用节流检测(否则"失灵"依旧无声)。"""
    from com_bridge.agent import Agent
    src = inspect.getsource(Agent._on_input_event)
    assert "_note_uipi" in src


def test_agent_note_uipi_updates_stats_and_logs_advice():
    from com_bridge.agent import Agent
    src = inspect.getsource(Agent._note_uipi)
    assert "uipi_blocked_now" in src
    assert "uipi_blocked" in src
    assert "UIPI" in src
    assert "管理员" in src, "日志必须给出处置建议(以管理员运行/管理员自启)"


def test_agent_init_creates_uipi_watch():
    from com_bridge.agent import Agent
    src = inspect.getsource(Agent.__init__)
    assert "UipiWatch" in src


# ---------------------------------------------------------------- 状态窗口

def test_status_window_has_uipi_row():
    from com_bridge import gui_windows as gw
    keys = [k for k, _g, _l in gw.StatusWindow.FIELDS]
    assert "uipi" in keys, "状态窗口必须有'注入权限'一行"


def _stub_gui_with_agent_role(**stats):
    """构造一个不建窗口的 ComBridgeGui + 最小 agent 替身, 调 collect_status。"""
    from com_bridge.gui import ComBridgeGui
    gui = ComBridgeGui.__new__(ComBridgeGui)
    base = {"frames_sent": 0, "bytes_sent": 0, "events_injected": 0}
    base.update(stats)
    role = SimpleNamespace(
        stats=base, _control=None, _input_rx=None,
        _clip_tx=None, _clip_rx=None, _clip_sync=None,
        server_host="192.168.10.12",
        _uipi=UipiWatch(interval_s=0.0, self_elevated=False),
        _uipi_exe_name="Taskmgr.exe",
    )
    gui._role = role
    return gui, role


def test_collect_status_flags_uipi_blocked():
    gui, _role = _stub_gui_with_agent_role(uipi_blocked_now=1)
    out = gui.collect_status()
    text, level = out["uipi"]
    assert level == 3, "被 UIPI 拦截必须是红色告警"
    assert "Taskmgr.exe" in text and "UIPI" in text
    assert "管理员" in text


def test_collect_status_plain_agent_warns_not_elevated():
    gui, _role = _stub_gui_with_agent_role()
    out = gui.collect_status()
    text, level = out["uipi"]
    assert level == 2 and "未提权" in text


def test_collect_status_elevated_agent_is_green():
    gui, role = _stub_gui_with_agent_role()
    role._uipi = UipiWatch(interval_s=0.0, self_elevated=True)
    out = gui.collect_status()
    text, level = out["uipi"]
    assert level == 1 and "管理员" in text


# ---------------------------------------------------------------- 管理员权限开关

def test_build_has_admin_row():
    from com_bridge.gui import ComBridgeGui
    src = inspect.getsource(ComBridgeGui._build)
    assert "管理员权限" in src
    assert "_on_admin_autostart_switch" in src
    assert "shield" in src


def test_build_has_independent_autostart_and_admin_rows():
    """「开机自启」与「管理员权限」必须是两个独立开关(0.4.14 拆分)。"""
    from com_bridge.gui import ComBridgeGui
    src = inspect.getsource(ComBridgeGui._build)
    assert "开机自启" in src and "管理员权限" in src
    assert "self._elev_sw" in src and "self._admin_sw" in src
    assert "_on_autostart_switch" in src and "_on_admin_autostart_switch" in src


def test_admin_toggle_uses_elevated_flow_and_refreshes():
    from com_bridge.gui import ComBridgeGui
    src = inspect.getsource(ComBridgeGui._on_admin_autostart_switch)
    assert "request_elevated" in src
    assert '"install"' in src and '"uninstall"' in src
    assert "_refresh_elev_state" in src
    assert "_refresh_admin_autostart_state" in src
    assert "invalidate_task_cache" in src, "父进程缓存必须作废(在子进程里改的)"
    # 拆开后开关管理员权限不再手动关普通自启: 自启状态由 elevated 的
    # _do_install_admin/_do_uninstall_admin 保持
    assert "autostart.disable()" not in src


def test_admin_query_is_async():
    from com_bridge.gui import ComBridgeGui
    src = inspect.getsource(ComBridgeGui._refresh_admin_autostart_state)
    assert "Thread" in src and "_post_ui" in src


def test_autostart_switch_works_in_both_modes():
    """管理员权限开着时, 开机自启开关不再被拒绝 —— 改任务启用/禁用。"""
    from com_bridge.gui import ComBridgeGui
    src = inspect.getsource(ComBridgeGui._on_autostart_switch)
    assert "task_exists" in src
    assert "_do_set_enabled" in src
    assert "无需再开" not in src
    assert "request_elevated" not in src, "普通自启路径仍不得弹 UAC"
