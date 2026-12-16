"""0.5.6: 回程落点诊断日志 —— 追「偶尔落点错」的现场证据。

- agent `回程方位` 行带上采样坐标 (x,y) 与 f 一起打, 可对账 f 是否等于 (y+0.5)/1080;
- server 在 `_on_return_event` 的 EV_MOUSE_MOVE_REL 分支打 `回程位移 dx=.. dy=..`,
  可核查绝对定位之后紧跟的相对位移把光标又挪了多少。
"""

from __future__ import annotations

import inspect

from com_bridge import agent as agent_mod
from com_bridge import server as server_mod


def test_agent_return_place_logs_sampled_xy():
    src = inspect.getsource(agent_mod.Agent._send_return_place)
    assert "xy=" in src
    assert "f=" in src


def test_server_logs_post_return_move():
    # 0.5.7 起 EV_MOUSE_MOVE_REL 分支委托给 _apply_return_move(基准累加)
    src = inspect.getsource(server_mod.Server._apply_return_move)
    assert "回程位移" in src
    assert "dx={dx} dy={dy}" in src


def test_server_logs_move_absolute_return_value():
    src = inspect.getsource(server_mod.Server._on_return_event)
    assert "n={n}" in src
    assert "n={n2}" in inspect.getsource(server_mod.Server._apply_return_move)


def test_server_logs_cursor_before_return_place():
    src = inspect.getsource(server_mod.Server._on_return_event)
    assert "回程前光标=" in src


def test_server_spawns_return_settler_after_placement():
    """0.5.12: 回程定位后起落点守卫(没落上就重试绝对注入, 最多 8 次)。"""
    src = inspect.getsource(server_mod.Server._on_return_event)
    assert "_spawn_return_settler()" in src
    v = inspect.getsource(server_mod.Server._spawn_return_settler)
    assert "retries={tries}" in v
    assert "range(8)" in v


def test_server_settler_not_old_verify():
    assert not hasattr(server_mod.Server, "_spawn_return_verify")
