# -*- coding: utf-8 -*-
"""回归: 「开机自启」与「管理员权限」两个独立开关(0.4.14 拆分)。

用户要求: 原来的「管理员自启」一项 = (登录自启 + 管理员权限) 捆绑在一起;
应拆成「开机自启」和「管理员权限」两个能独立开关的项, 自由组合:

  自启 权限 | 登录后                         | 手动启动
  关   关   | 不自启                         | 普通权限
  开   关   | 普通权限静默自启(HKCU Run)     | 普通权限
  关   开   | 不自启(任务禁用)               | UAC 提权重启(管理员)
  开   开   | 管理员权限静默自启(任务启用)   | 管理员(自启实例)

实现要点(本文件锁定):
  * 管理员权限 = 最高权限登录任务 ComBridgeElevatedAutostart 是否存在;
  * 开机自启 = 管理员权限开 ? 任务启用/禁用 : HKCU Run 值在/不在;
  * 开/关管理员权限 **不改** 用户的「开机自启」选择
    (_do_install_admin/_do_uninstall_admin 负责把状态搬运过去);
  * 管理员权限开而当前进程未提权时, 手动启动 -> relaunch_elevated (UAC),
    静默自启(--autostart)那条路不得再弹 UAC。
"""
from __future__ import annotations

import inspect

import com_bridge.autostart as auto
import com_bridge.elevated as elev
import com_bridge.gui as gui_mod


def test_register_script_disables_task_when_autostart_off():
    """注册脚本: enabled=False 时注册完立刻 Disable(只给权限、不自启)。"""
    s_on = elev._register_script("C:\\x\\a.exe", "gui --autostart",
                                 "PC\\u", enabled=True)
    s_off = elev._register_script("C:\\x\\a.exe", "gui --autostart",
                                  "PC\\u", enabled=False)
    assert "Register-ScheduledTask" in s_on and "RunLevel Highest" in s_on
    assert "Disable-ScheduledTask" not in s_on
    assert "Disable-ScheduledTask" in s_off
    assert (s_off.index("Register-ScheduledTask")
            < s_off.index("Disable-ScheduledTask"))
    assert s_on.endswith("exit 0") and s_off.endswith("exit 0")


def test_install_admin_preserves_autostart_choice():
    """开管理员权限要保住原来的开机自启选择。"""
    src = inspect.getsource(elev._do_install_admin)
    assert "autostart.is_enabled()" in src
    assert "_do_register(enabled=was_auto)" in src
    assert "delete_run_value()" in src, "Run 值必须只删值(不能连带删任务)"


def test_uninstall_admin_restores_autostart_choice():
    """关管理员权限要把开机自启状态还原到普通自启。"""
    src = inspect.getsource(elev._do_uninstall_admin)
    assert "task_enabled()" in src
    assert "_do_unregister()" in src
    assert "autostart.enable()" in src


def test_install_and_uninstall_go_through_admin_helpers():
    """提权子进程/已提权路径必须走 _do_install_admin/_do_uninstall_admin。"""
    src = inspect.getsource(elev._run_elevated_child)
    assert "_do_install_admin()" in src
    assert "_do_uninstall_admin()" in src
    req = inspect.getsource(elev.request_elevated)
    assert "_do_install_admin()" in req
    assert "_do_uninstall_admin()" in req


def test_autostart_module_does_not_touch_task():
    """autostart 模块不能再"顺手清理"计划任务 —— 那个任务现在是管理员权限本身。"""
    src = inspect.getsource(auto)
    for banned in ("_try_remove_legacy_task", "_do_unregister"):
        live = [ln for ln in src.splitlines()
                if banned in ln and not ln.strip().startswith("#")]
        assert not live, f"autostart 不得动计划任务: {live}"
    assert hasattr(auto, "delete_run_value")


def test_set_enabled_and_task_enabled_exist():
    assert callable(elev._do_set_enabled) and callable(elev.task_enabled)
    s = inspect.getsource(elev)
    assert "Enable-ScheduledTask" in s and "Disable-ScheduledTask" in s
    assert "Get-ScheduledTask" in s


def test_refresh_elev_state_uses_task_enabled_when_admin_on():
    src = inspect.getsource(gui_mod.ComBridgeGui._refresh_elev_state)
    assert "task_enabled()" in src
    assert "autostart.is_enabled()" in src


def test_autostart_switch_uses_set_enabled_when_admin_on():
    src = inspect.getsource(gui_mod.ComBridgeGui._on_autostart_switch)
    assert "_do_set_enabled" in src
    assert "request_elevated" not in src  # 普通自启路径仍不弹 UAC


def test_main_relaunches_elevated_when_admin_on():
    """管理员权限开 + 手动启动 + 未提权 -> UAC 提权重启; 静默自启不弹。"""
    src = inspect.getsource(gui_mod.main)
    assert "relaunch_elevated" in src
    assert "task_exists()" in src
    assert "is_elevated()" in src
    assert "start_hidden" in src, "静默自启(--autostart)路径不得弹 UAC"

    rsrc = inspect.getsource(elev.relaunch_elevated)
    assert "_shell_runas" in rsrc
    # 静默标志绝不能出现在重启参数里(那就成了自启, 窗口不显示)
    assert "--autostart" not in rsrc


def test_relaunch_and_request_share_shell_runas():
    assert "_shell_runas" in inspect.getsource(elev.request_elevated)
    assert "runas" in inspect.getsource(elev._shell_runas)
