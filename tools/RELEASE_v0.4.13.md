# Com Bridge v0.4.13

修一个会让**控制通道永久卡死**的连接状态 bug（今天实测踩到：12:50 起副机
「控制通道断开 → 每 5s 重连」八十多分钟，直到重启主电脑程序才恢复）。

## 现象

* 副机日志一直刷：`[agent] 控制通道断开 -> 每 5s 重连一次 192.168.10.12`、
  `重连失败(主电脑未就绪?)`；
* 主电脑日志里 `agent 已连接` **再也不出现**（但端口仍在 Listen）；
* 键鼠/音频还在走 UDP 所以看起来还能用，但时钟对时、桌面几何、主电脑
  对副机桌面的认知等控制通道功能全停摆；只能重启服务端恢复。

## 根因

`ControlServer` 是**单客户端**设计，`accept` 与 `_serve` 在**同一个线程**里：

1. 网络路径/NAT 变化后，旧连接变成**半开**（对端不再发包、也没发 FIN）；
2. 旧 `_serve` 的读循环把 `socket.timeout` 直接 `continue` —— recv 永远超时
   循环、**accept 永远轮不到**；
3. 监听 socket 还在（`Get-NetTCPConnection` 仍显示 `Listen`），但新连接只被
   系统放进 backlog（listen(1)）后就没人接 → 副机重连的 SYN 一路超时。

另外 `_serve` 里的异常（例如 `SYNCREPLY` 的 `sendall` 原本没包 try）会直接从
线程里冒出去，**把 accept 线程杀掉** —— 同样是永久卡死。

## 修法

* **空闲超时**：`ControlServer.IDLE_TIMEOUT_S = 15.0`（副机每 5s 一次 SYNC，
  3 次没来必然已死）。读超时分支检查距上次收包已超过 15s 就结束会话、打印
  `[server] 控制通道 15s 无数据(半开连接) -> 关闭会话, 等待重连`，回到 accept
  等待副机重连（副机本来就每 5s 重试一次，最多 ~20s 自动恢复）。
* **accept 线程不再被单会话异常杀死**：`run()` 里 `_serve(conn)` 包
  `except Exception: pass`。
* `SYNCREPLY` 的 `sendall` 包 `try/except OSError`。

## 测试

新增 5 项（`tests/test_control_idle.py`）：空闲超时常量量级、**半开连接（握手
后既不发数据也不关）在超时后被清掉且新客户端能连上并正常对时**、三处源码守卫。
全量 **936 通过 / 1 跳过 / 0 失败**（SSH 非交互会话里 1 项托盘用例仍会失败，
与 HEAD 相同，属环境问题）。
