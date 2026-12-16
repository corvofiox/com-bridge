# -*- coding: utf-8 -*-
"""回归: 控制通道半开连接不得把 accept 线程永久卡死(2026-12-16 实测)。

## 事故

2026-12-16 12:50 起, 副机日志一直「控制通道断开 -> 每 5s 重连一次」,
重连全部失败, 直到 14:12 重启主电脑的服务端才恢复(80 多分钟)。

根因: `ControlServer` 是**单客户端 + accept 与 _serve 同线程**。旧 `_serve`
在握手后的读循环里把 `socket.timeout` 直接 `continue` —— 对端没发 FIN 的
**半开连接**(路由/NAT 路径变化后残留)会让 recv 永远超时循环, accept 永远轮
不到; 监听 socket 还在(Get-NetTCPConnection 仍显示 Listen), 但新连接只被系统
塞进 backlog 后就再没人接 → agent 重连 SYN 超时。另外 `_serve` 里异常若冒出
来还会直接杀死 accept 线程。

修法: ① 空闲超时 `IDLE_TIMEOUT_S`(15s, 对端 5s 一次 SYNC 所以 3 次没来 = 死)
     → 超时主动关会话回到 accept; ② `_serve` 的任何异常都吞掉, 不许杀 accept
     循环; ③ SYNCREPLY 的 sendall 加 try/except(原本未包裹, 异常会冒出)。
"""
from __future__ import annotations

import inspect
import socket
import time

from com_bridge.transport import ControlClient, ControlServer


def _free_port() -> int:
    """取一个当前没人监听的端口(绑 0 拿号后立刻关)。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def test_idle_timeout_is_a_few_sync_misses():
    """对端每 5s 一次 SYNC -> 超时取 3 次没来(15s)量级, 不能太小/太大。"""
    assert 10.0 <= ControlServer.IDLE_TIMEOUT_S <= 30.0


def test_half_open_client_does_not_block_new_connection():
    """半开连接(握手后不发数据也不关)必须被空闲超时清掉, 新客户端能连上。"""
    port = _free_port()
    srv = ControlServer(port=port, name="idle-host")
    srv.IDLE_TIMEOUT_S = 1.0            # 实例级覆盖, 缩短测试时间
    srv.bind_now()
    srv.start()
    c1 = c2 = None
    try:
        c1 = ControlClient("127.0.0.1", port, timeout=3.0)
        assert c1.connect(), "第一个客户端应连上并完成握手"
        # 模拟半开: 握手后什么都不发也不 close(像路径断掉后的旧连接)
        time.sleep(1.6)                 # > IDLE_TIMEOUT_S, 给空闲检测留余量
        c2 = ControlClient("127.0.0.1", port, timeout=3.0,
                           connect_timeout=3.0)
        assert c2.connect(), "旧半开连接被清理后, 新客户端必须能连上"
        c2.sync_clock(rounds=2)         # 还得能正常对时
        assert c2.negotiated_minor is not None
    finally:
        for c in (c1, c2):
            try:
                if c is not None:
                    c.close()
            except Exception:           # noqa: BLE001
                pass
        srv.stop()


def test_serve_loop_has_idle_timeout_branch():
    """源码守卫: 读超时分支必须检查空闲时长并 break(不能被改回无条件 continue)。"""
    src = inspect.getsource(ControlServer._serve)
    assert "IDLE_TIMEOUT_S" in src
    assert "last_rx" in src
    i_timeout = src.index("socket.timeout")
    seg = src[i_timeout:i_timeout + 1500]
    assert "break" in seg, "超时分支必须能退出(否则半开连接永久卡死)"


def test_run_wraps_serve_in_exception_guard():
    """源码守卫: 单次会话的异常不得杀死 accept 循环。"""
    src = inspect.getsource(ControlServer.run)
    i_serve = src.index("self._serve(conn)")
    seg = src[i_serve:i_serve + 400]
    assert "except Exception" in seg


def test_sync_reply_send_is_guarded():
    """SYNCREPLY 的 sendall 必须包 try/except(对端消失时不能冒出 _serve)。"""
    src = inspect.getsource(ControlServer._serve)
    i = src.index("SYNCREPLY")
    seg = src[max(0, i - 200):i + 200]
    assert "try:" in seg and "except OSError" in seg
