# -*- coding: utf-8 -*-
"""0.5.34: 独占全屏游戏必须用相对位移注入。

背景(2027-01-01 用户实测): 副机跑 StudioNEOV2 独占全屏时, 主电脑转发来的
鼠标左右键有效, 但移动完全无效; 桌面/窗口模式正常。原因是副机的
`move_relative` 为了实现 1:1 指针而委托给绝对定位注入, 而独占全屏游戏走
Raw Input, 通常忽略带 MOUSEEVENTF_ABSOLUTE 的合成事件。

这里锁住两件事:
  1. `InputInjector.move_relative_raw()` 必须发纯相对 MOUSEEVENTF_MOVE;
  2. agent 在前台全屏程序时选择 raw, 否则仍走原来的绝对路径。
"""
from __future__ import annotations

import inspect

import pytest

from com_bridge import agent as agent_mod
from com_bridge import input as input_mod
from com_bridge.cursor import FullscreenWatch, rect_covers


def test_rect_covers_monitor() -> None:
    assert rect_covers((0, 0, 1920, 1080), (0, 0, 1920, 1080))
    assert rect_covers((-2, -2, 1922, 1082), (0, 0, 1920, 1080))
    assert not rect_covers((0, 0, 1919, 1080), (0, 0, 1920, 1080))
    assert not rect_covers((0, 0, 1920, 1079), (0, 0, 1920, 1080))


def test_fullscreen_watch_throttles_probe() -> None:
    calls = []

    def probe():
        calls.append(1)
        return True, 123, "StudioNEOV2.exe"

    w = FullscreenWatch(interval_s=10.0, probe=probe)
    assert w.poll(now=100.0) == (True, "StudioNEOV2.exe")
    assert w.poll(now=101.0) == (True, "StudioNEOV2.exe")
    assert len(calls) == 1, "0.25s 节流不应每个输入事件都查前台"
    assert w.poll(now=111.0) == (True, "StudioNEOV2.exe")
    assert len(calls) == 2


def test_fullscreen_watch_handles_probe_failure() -> None:
    def probe():
        raise RuntimeError("foreground query failed")

    w = FullscreenWatch(interval_s=0.25, probe=probe)
    assert w.poll(now=1.0) == (False, "")


def test_move_relative_raw_uses_relative_flags(monkeypatch) -> None:
    sent = []

    def fake_send(*inputs):
        sent.extend(inputs)
        return 1

    monkeypatch.setattr(input_mod.InputInjector, "_send",
                        staticmethod(fake_send))
    n = input_mod.InputInjector.move_relative_raw(7, -3)
    assert n == 1
    assert len(sent) == 1
    i = sent[0]
    assert i.type == input_mod.INPUT_MOUSE
    assert i.union.mi.dx == 7
    assert i.union.mi.dy == -3
    assert i.union.mi.dwFlags == input_mod.MOUSEEVENTF_MOVE
    assert not (i.union.mi.dwFlags & input_mod.MOUSEEVENTF_ABSOLUTE)
    assert i.union.mi.dwExtraInfo == input_mod.InputInjector.TAG


def test_agent_selects_raw_in_fullscreen_only() -> None:
    src = inspect.getsource(agent_mod.Agent._on_input_event)
    i = src.index('if getattr(self, "_fullscreen_game", False):')
    j = src.index("inj.move_relative_raw(ev.a, ev.b)", i)
    k = src.index("else:", j)
    l = src.index("inj.move_relative(ev.a, ev.b)", k)
    assert i < j < k < l, "全屏分支必须在普通绝对定位分支之前"


def test_agent_logs_fullscreen_transition(capsys) -> None:
    a = agent_mod.Agent.__new__(agent_mod.Agent)
    a._fullscreen_game = False
    a._fullscreen_exe = ""
    a._fullscreen_watch = FullscreenWatch(
        interval_s=0.0, probe=lambda: (True, 123, "StudioNEOV2.exe"))
    a._note_fullscreen()
    out = capsys.readouterr().out
    assert "相对位移" in out
    assert "StudioNEOV2.exe" in out
    assert a._fullscreen_game is True
    assert a._fullscreen_exe == "StudioNEOV2.exe"
