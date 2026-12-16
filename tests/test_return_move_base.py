"""0.5.7: 回程定位后的相对位移在基准点上累加, 不被 stale get_cursor_pos 拽回。

0.5.6 日志实证(2026-12-16, 18 次回程 10 次出错):
  `回程定位` 的 move_absolute(1907, 974) 之后紧跟的 MOVE_REL 里,
  `get_cursor_pos()` 有时读到的还是**注入生效前**的旧光标(穿越入口,
  如 (1919, 539)) —— SendInput 只是排队, 光标坐标更新异步。旧的
  `move_relative` 用「读到的光标 + delta」再绝对注入, 把光标从正确
  落点硬拽回入口高度(用户: 从下方回程, 指针出现在主机中间)。

修法: 定位后记下基准, 紧随(< 0.25s)的相对位移 = 基准 + delta(夹在虚拟
桌面内), 不读回; 基准过期 / 没有基准才退回 move_relative。
"""

from __future__ import annotations

import time
from collections import defaultdict
from types import SimpleNamespace

import pytest

from com_bridge import server as server_mod
from com_bridge.protocol import EV_MOUSE_MOVE_REL, EV_MOUSE_RETURN, InputEvent
from com_bridge.server import Server


VD = SimpleNamespace(left=0, top=0, right=1920, bottom=1080)


def _make_server():
    s = Server.__new__(Server)
    s._edge = None
    s.stats = defaultdict(int)
    s.side = "right"
    s._ret_place = None
    s._ret_place_ts = 0.0
    s._spawn_return_verify = lambda ex, ey: None   # 0.5.8 诊断线程不在单测里跑
    return s


def _patch_inject(monkeypatch, calls):
    monkeypatch.setattr(server_mod, "virtual_desktop", lambda: VD)
    monkeypatch.setattr(server_mod, "fraction_to_pixel",
                        lambda f, side: (1907, 974))
    monkeypatch.setattr(server_mod, "get_cursor_pos", lambda: (1919, 539))
    monkeypatch.setattr(
        server_mod.InputInjector, "move_absolute",
        staticmethod(lambda x, y: (calls.append(("abs", x, y)), 1)[1]))
    monkeypatch.setattr(
        server_mod.InputInjector, "move_relative",
        staticmethod(lambda dx, dy: (calls.append(("rel", dx, dy)), 1)[1]))


def test_following_move_uses_placement_base_not_stale_cursor(monkeypatch):
    """定位 (1907,974) 后紧跟 dx=-4: 必须落在 (1903,974), 不是 (1915,539)。"""
    calls = []
    _patch_inject(monkeypatch, calls)
    s = _make_server()

    s._on_return_event(InputEvent(EV_MOUSE_RETURN, 0, 0,
                                  int(round(0.902 * 65535)), 0, 0))
    s._on_return_event(InputEvent(EV_MOUSE_MOVE_REL, 0, 0, -4, 0, 0))

    abs_calls = [c for c in calls if c[0] == "abs"]
    assert abs_calls == [("abs", 1907, 974), ("abs", 1903, 974)]
    assert not [c for c in calls if c[0] == "rel"]


def test_base_accumulates_and_clamps(monkeypatch):
    calls = []
    _patch_inject(monkeypatch, calls)
    s = _make_server()
    s._on_return_event(InputEvent(EV_MOUSE_RETURN, 0, 0,
                                  int(round(0.902 * 65535)), 0, 0))
    s._apply_return_move(-30, -5)
    s._apply_return_move(-30, 0)
    s._apply_return_move(0, 5000)          # 往下越界 -> 夹到 bottom-1

    abs_calls = [c for c in calls if c[0] == "abs"]
    assert abs_calls == [
        ("abs", 1907, 974),
        ("abs", 1877, 969),
        ("abs", 1847, 969),
        ("abs", 1847, 1079),
    ]


def test_stale_base_falls_back_to_move_relative(monkeypatch):
    calls = []
    _patch_inject(monkeypatch, calls)
    s = _make_server()
    s._ret_place = (1907, 974)
    s._ret_place_ts = time.monotonic() - 1.0      # 过期
    s._apply_return_move(-4, 0)
    assert calls == [("rel", -4, 0)]
    assert s._ret_place is None


def test_no_base_falls_back_to_move_relative(monkeypatch):
    calls = []
    _patch_inject(monkeypatch, calls)
    s = _make_server()
    s._apply_return_move(-4, 0)
    assert calls == [("rel", -4, 0)]
