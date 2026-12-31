"""副电脑(agent)角色。

职责:
  1. 发现主电脑(UDP 广播信标)。
  2. 时钟同步(TCP 控制通道, NTP 四时间戳)。
  3. loopback 采集本机音频 -> 打 server 时钟域时间戳 -> UDP 发送。
  4. 副电脑本地扬声器静音(用户已接受)。
  5. 接收主电脑回传的输入事件(当用户把光标拖回主电脑时), 注入本机。
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time

from .audio import LoopbackCapture
from .paths import data_dir
from .clock import disable_high_res_timer, enable_high_res_timer, now_us
from .input import (InputInjector, enumerate_monitors, get_cursor_pos,
                    position_fraction, return_edge_side)
from .transport import (
    AudioSender,
    BeaconListener,
    ControlClient,
    InputReceiver,
    InputSender,
    _is_virtual_ip,
    _local_addresses,
    local_ips,
)
from .cursor import CursorHider, FullscreenWatch
from .uipi import UipiWatch
from .protocol import (
    CONTROL_PORT,
    EV_HEARTBEAT,
    EV_INPUT_RELEASE,
    EV_KEY,
    EV_MOUSE_BUTTON,
    EV_MOUSE_HWHEEL,
    EV_MOUSE_MODS,
    EV_MOUSE_MOVE_REL,
    EV_MOUSE_PLACE,
    EV_MOUSE_RETURN,
    EV_MOUSE_WHEEL,
    HEARTBEAT_SIZE,
    INPUT_PORT,
    InputEvent,
    MB_DOWN,
    KEY_DOWN,
    KEY_EXTENDED,
    KEY_UP,
    MODFLAG_ALT,
    MODFLAG_CTRL,
    MODFLAG_SHIFT,
    MODFLAG_WIN,
    VK_CONTROL,
    VK_LWIN,
    VK_MENU,
    VK_SHIFT,
)
# 回环地址: 单机自测的合法用法(见 Agent.start 里的地址校验)
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def _main_monitor():
    """本机主显示器(桌面坐标)。越界回传只需要一条基准边。"""
    mons = enumerate_monitors()
    if not mons:
        raise RuntimeError("未枚举到显示器")
    return max(mons, key=lambda r: r.width * r.height)


def _pick_advertised_host(server_host: str) -> str:
    """选一个"主电脑能访问到"的本机地址, 用于上报给主电脑转发输入。

    为什么需要 (真实踩到的坑):
      副电脑经 NAT(主路由是跑在虚拟机里的 OpenWrt)连主电脑时, 主电脑
      看到的 TCP 源地址是**网关**, 而不是副电脑。若主电脑拿那个地址回发
      输入事件, 事件全部落在网关上 —— 表现为"音频正常(副电脑主动发,
      NAT 放行)但鼠标完全不动(主电脑主动发, NAT 不转发)"。

    ⚠ 不要直接用控制连接的 getsockname(): 本机若装了 Tailscale 之类的
      VPN, 而到主电脑的路由恰好走了 VPN 接口, 取到的是 100.64.0.0/10 的
      CGNAT 地址。**主电脑若不在同一 VPN 里就完全不可达**, 上报它等于
      把输入事件送进黑洞(实测: 上报 100.95.120.31 后主电脑仍发不通)。
      local_ips() 已过滤这类虚拟地址。

    选法:
      1. 与主电脑**同网段**的本机地址(最可能被直接路由到);
      2. 否则取默认路由地址(已排除虚拟网卡);
      3. 单机自测用回环。
    """
    if server_host in _local_addresses():
        return "127.0.0.1"
    candidates = local_ips()
    if not candidates:
        return socket.gethostname()
    # 同网段匹配(按 /24 粗略比对 —— 家用/办公 LAN 几乎都是 /24)
    try:
        server_prefix = ".".join(server_host.split(".")[:3])
    except Exception:  # noqa: BLE001
        server_prefix = ""
    if server_prefix:
        for ip in candidates:
            if ".".join(ip.split(".")[:3]) == server_prefix:
                return ip
    # 没有同网段地址(跨网段部署): 用默认路由地址
    return candidates[0]


class HostWaitCancelled(RuntimeError):
    """等待主电脑期间被用户/上层取消 —— **不是错误**, 界面应显示"已取消"。

    单独一个异常类型是为了让 GUI 能区分:
      * 真正启动失败(端口占用/声卡异常/IP 配错) -> 红色"启动失败"
      * 用户按了停止/退出                     -> 灰色"已取消"
    """


class Agent:
    """副电脑(agent)角色: 采集本机音频发给主电脑, 注入主电脑转发的输入。"""

    # ★ 已移除 RETURN_INTENT_S("持续往回拉 0.7 秒就回传")。
    #   那是个 workaround: 起因是光标进入副机时位置不可控, 只好用"拉多久"
    #   来猜用户意图。它带来明显误判 —— 用户在副机上正常向左移动 0.7 秒
    #   就被拽回主机; 副机双屏(桌面宽 3840)时几乎必然触发。
    #
    #   现在照搬 Deskflow: **交接时绝对定位光标到进入边**(EV_MOUSE_PLACE),
    #   于是进入位置确定, 用户往主电脑方向移动一点点就自然越过回传边,
    #   回传判定只需看**位置**, 不需要时间条件。
    #   Deskflow 的 onMouseMoveSecondary 也是纯位置判定(比较 m_x 与计算机
    #   边界), 全程没有时间条件。

    # 打洞心跳间隔(秒)。太大会让 NAT 映射过期, 太小没必要。
    HEARTBEAT_INTERVAL_S = 1.0

    # 主电脑心跳超时(秒) -> 释放残留按键。主电脑每 1s 发一次心跳,
    # 容忍 4 次丢失(server.PEER_LOSS_S 同款阈值)。
    STUCK_KEY_AFTER_S = 5.0

    # 回传之后**丢弃陈旧位移**的时长上限(秒), 见 _on_input_event 的回传去抖。
    # 取值依据(副机真机日志, 2026-10-22): 同一手势最多在 42ms 内触发 145 次
    # 回传, 即管线里积压了 145 个事件; 1000Hz 鼠标下约 0.15s, 500Hz 下约
    # 0.3s。取 0.35s 能覆盖实测最坏情况, 又短到"万一下次交接在这期间发生
    # (用户故意甩回去)"不会误丢。
    RETURN_STALE_DRAIN_S = 0.35

    # ★★★ "一碰就走"(2026-10-22 定稿): 副机回主电脑**不做任何推距累积** ——
    #   光标抵边(距边 ≤2px)且仍在朝主机方向移动, 立刻交回控制权。
    #   曾经试过"必须推过边界 24px 才回传"(为了避免手一抖就弹回主机), 那是错
    #   的方向: 用户要的是"回主机一碰就走", 加了阈值反而把边缘变成需要费力
    #   顶出去的墙。误触问题改由**落点离边更远**(ENTRY_JUMP_ZONE_PX)和
    #   回传去抖(RETURN_STALE_DRAIN_S)承担。

    # 逐事件诊断开关(现场取证用, 平时零开销)。
    # 打开方式(任选其一, 改完重启程序生效):
    #   * 环境变量 COM_BRIDGE_DIAG_EDGE=1
    #   * 存在标记文件 <数据目录>\diag_edge.flag
    # ★ 为什么还要文件开关: 副机的程序是**计划任务/开机自启**拉起来的,
    #   远程改环境变量很不方便, 而"建个文件"一句命令就能切换。
    DIAG_EDGE = (bool(os.environ.get("COM_BRIDGE_DIAG_EDGE"))
                 or os.path.exists(os.path.join(data_dir(), "diag_edge.flag")))
    DIAG_MAX_LINES = 50000

    # ★ 管线延迟报告(每 5 秒一行, 回答"到底是网络慢、注入慢, 还是我们在排队"):
    #   打开方式(任选其一, 重启生效):
    #     * 环境变量 COM_BRIDGE_DIAG_LAT=1
    #     * 存在标记文件 <数据目录>\diag_lat.flag
    #   为什么需要它: "副机某块屏移动迟滞"这种主观描述无法定位 —— 必须看到
    #   (接收速率, 批深/合并数, 单批注入耗时, 光标所在屏) 四个量才能判断
    #   是"系统/驱动注入慢"还是"我们在排队"。见 transport.coalesce_moves。
    # ★★★ 等待主电脑 / 断线重连的**固定**探测间隔(秒)。2026-10-26 用户:
    #   "开机后自动握手连接的过程太慢了。我之前定的不是每5秒请求一次么？"
    #   旧实现是指数退避(1->2->4->5), 上限看着是 5s, 但**连接尝试本身**还会
    #   阻塞(ControlClient 默认 5s 超时), 实测间隔 6.5~9.5s。
    #   现在: 节拍从**本次探测发起时刻**算, 固定 5s 一格; 探测用 1s 短超时,
    #   保证"尝试 + 等待"总是 5s。
    HOST_RETRY_INTERVAL_S = float(
        os.environ.get("COM_BRIDGE_HOST_RETRY_S") or 5.0)
    PROBE_CONNECT_TIMEOUT_S = 1.0

    @staticmethod
    def retry_delay(elapsed_s: float, interval_s: float | None = None) -> float:
        """本次探测已经花了 elapsed_s, 还要再等多久才是下一格(纯函数, 可测)。

        ★ 关键在"从**发起**时刻算": 连接尝试本身可能阻塞(主机还没监听端口时
          TCP 会重试), 若只按"上次等待结束"起算, 实际间隔 = 尝试耗时 + 间隔,
          用户就会看到"比 5 秒慢"(实测 6.5~9.5s)。
          下限 0.2s 防止在极快失败时空转烧 CPU。
        """
        interval = (Agent.HOST_RETRY_INTERVAL_S if interval_s is None
                    else float(interval_s))
        return max(0.2, interval - max(0.0, float(elapsed_s)))

    DIAG_LAT = (bool(os.environ.get("COM_BRIDGE_DIAG_LAT"))
                or os.path.exists(os.path.join(data_dir(), "diag_lat.flag")))

    def __init__(self, server_host: str | None = None, name: str = "agent",
                 mute_local: bool = True, discover_timeout_s: float = 3.0,
                 prefer_rate: int = 48000, control_port: int | None = None,
                 tone_hz: float = 0.0, side: str = "right",
                 enable_return: bool = True,
                 enable_clipboard: bool = True,
                 wait_for_host_s: float = 0.0):
        self.name = name
        self.mute_local = mute_local
        self.discover_timeout_s = discover_timeout_s
        self.prefer_rate = prefer_rate
        self.control_port = control_port
        # ★★★ 等主电脑就绪的最长秒数(0 = 一直等)。
        #   为什么默认**无限等**(2026-10-21 用户实测): 两台机器都是开机自启,
        #   主电脑往往比副电脑慢几十秒。旧实现在第一次 connect 失败时直接
        #   `raise RuntimeError` -> 副机报错退出, 用户必须手动再点一次启动。
        #   正确行为(与 Deskflow 的 ClientListener 一致): 常驻重试, 主机起来
        #   后自动完成握手。等待期间 GUI 显示"等待主电脑…", 且可以取消。
        self.wait_for_host_s = float(wait_for_host_s or 0.0)
        # tone_hz > 0 时用合成正弦代替 WASAPI 采集(自环测试用, 单机无法靠
        # 扬声器验证时也能跑通"采集->传输->对齐->混音->渲染"整条链路)
        self.tone_hz = tone_hz
        # 本机相对主电脑的方位(主电脑是 "right" 则本机在它左边)。
        # 用于光标从副电脑拖回主电脑时的方向: 只有靠近主电脑那一侧的移动
        # 才会触发回传, 往远处屏幕移动不应该把光标"送回"主电脑。
        self.side = side
        # 输入回传要在本机绑定 INPUT_PORT 收主电脑回传的事件。单机自环测试
        # 时 server 与 agent 在同一进程会争抢该端口(独占绑定下必然失败),
        # 且单机上回传毫无意义, 因此可关闭。
        self.enable_return = enable_return
        # 剪贴板同步开关: 便于 A/B 验证与用户按需关闭
        # (用户报过"剪贴板引入后键盘失效", 有开关才能快速隔离)
        self.enable_clipboard = enable_clipboard
        self._tone_phase = 0.0

        self.server_host = server_host
        self._cap: LoopbackCapture | None = None
        self._audio_tx: AudioSender | None = None
        self._input_rx: InputReceiver | None = None
        self._control: ControlClient | None = None
        # 剪贴板跨屏同步(参考 Deskflow, 与 server 侧对称)
        self._clip_rx = None
        self._clip_tx = None          # ClipOutbox(TCP 串行发送队列)
        self._clip_sync = None
        # 输入回传(光标从本机拖回主电脑): _start_return() 里初始化
        self._return_edge = None
        # 本轮穿越是否已发过回程方位(见 _on_input_event 的"只发一次"说明)
        self._return_place_sent = False
        # 本轮穿越是否**已经把控制权交回主电脑**(回传去抖, 见 _on_input_event)
        self._returned = False
        # 交回那一刻的单调时间(RETURN_STALE_DRAIN_S 的起点)
        self._returned_mono = 0.0
        # ★ 控制权是否已在主电脑手上(交回后置 True, 下一次 EV_MOUSE_PLACE 清 False)。
        #   为 True 时本机指针的移动**不得**转发给主机(否则会与用户的物理鼠标
        #   对抗, 见 _on_return_event 的长注释)。
        self._host_has_control = False
        self._local_drift_dropped = 0
        self._local_drift_log = 0.0
        # 诊断日志计数与节流(COM_BRIDGE_DIAG_EDGE / 标记文件开启时用)
        self._diag_lines = 0
        self._diag_edge_last = 0.0
        # 已发出的打洞心跳数(GUI 用它确认打洞在持续进行)
        self._punch_heartbeats = 0
        # 延迟诊断线程(仅在 Agent.DIAG_LAT 时启动)
        self._lat_stop = threading.Event()
        self._lat_thread = None
        self._adv_host: str | None = None
        # 主电脑下发的方位(权威值; None = 旧版主机未下发, 退回本机配置)
        # 语义: 副电脑位于主电脑的哪一侧。见 _start_return 的长注释。
        self._server_side: str | None = None
        # 主电脑桌面几何(x, y, w, h), 由控制通道 SHAPE 交换获得
        self._server_shape: tuple[int, int, int, int] | None = None
        self._input_tx = None
        self._return_listener_obj = None
        # 光标隐藏器(enable_return=True 时创建; 见 start 里 4a 的说明)
        self._hider: CursorHider | None = None
        # 光标回传开关: 开启后 _on_input_event 会判断"这次相对移动会不会把
        # 光标带回主电脑", 会的话就不注入, 留给 _on_return_event 处理。
        self._return_listener = "enabled"
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        # ★ 按键卡死防护(照搬 Deskflow updateKeysCB/leave() 的语义):
        #   UDP 会丢包, 若 EV_KEY 的 down 送达而 up 丢失, 副机上这个键
        #   就**永久按住**(实际症状: 文档里选中的文字被一直拖动、打字
        #   全是大写)。Deskflow 的对策是主端周期补发 key release + 回
        #   主机时释放残留键; 我们在**副机**侧跟踪仍按住的键, 在两个时机
        #   主动释放: (a) 控制通道重连成功(断线期间丢失的 up 无法追回);
        #   (b) 心跳超时(对端疑似失联)。
        #   键: (vk, extended); 鼠标: 1..5。value 记 down 时的时间戳(诊断用)。
        self._down_keys: dict[tuple[int, bool], float] = {}
        self._stop_once_lock = threading.Lock()   # ★ 0.5.31: stop() 可重入保护
        self._stop_done = False
        # ★ 0.5.30: 由 EV_MOUSE_MODS 快照按下的修饰键 —— 下次快照对应位清零时必须
        #   松开(以前只按下不松开, Shift/Ctrl 永远卡在副机直到重连)
        self._snapshot_mods: set = set()
        self._down_buttons: dict[int, float] = {}
        self._down_guard_lock = threading.Lock()
        # ★ 等待主电脑的实时状态(给 GUI 显示, 也给测试断言):
        #   _wait_phase = None(没在等) / "discover"(找不到主机) / "connect"(连不上)
        self._wait_phase: str | None = None
        self._wait_since: float = 0.0
        self._wait_attempts: int = 0
        self._last_wait_log: float = 0.0
        self.stats = {"frames_sent": 0, "bytes_sent": 0, "events_injected": 0}
        # ★★ UIPI 检测(2026-12-16 用户报障: "副机前台是任务管理器 /
        #   ThrottleStop 这类提权窗口时, 鼠标就会失灵")。
        #   见 uipi.py: 普通权限进程的 SendInput 注入会被系统**静默丢弃**,
        #   只能检测并提示, 注入照发(被丢是系统的事)。
        self._uipi = UipiWatch()
        self._uipi_logged_exe = ""
        self._uipi_exe_name = ""          # 最近被拦截时的前台进程名(GUI 显示用)
        # ★ 0.5.34: 独占全屏游戏(Raw Input)只吃相对位移; 桌面仍用绝对坐标。
        self._fullscreen_watch = FullscreenWatch()
        self._fullscreen_game = False
        self._fullscreen_exe = ""

    # -- 发现 ----------------------------------------------------------

    def discover(self) -> str:
        """单次搜索主电脑(找不到就抛错; 供 CLI/工具使用)。

        ★ 开机自启/冷启动路径**不要**用这个, 用 `_wait_discover()` ——
          主电脑比副电脑晚起来是常态, 一次没搜到不等于配错了。
        """
        if self.server_host:
            return self.server_host
        print(f"[agent] 正在搜索局域网主电脑 ({self.discover_timeout_s}s)...", flush=True)
        beacon = BeaconListener(timeout_s=self.discover_timeout_s).listen_once()
        if beacon is None:
            raise RuntimeError(
                "未发现主电脑。请确认主电脑已运行 `com-bridge server`, "
                "且两台机器在同一局域网/同一网段。"
            )
        print(f"[agent] 发现主电脑 {beacon.name} @ {beacon.host}", flush=True)
        # ★ 0.5.29: 记下信标里的控制端口(主电脑用 --port 改了端口时也能连上)
        self._discovered_port = int(getattr(beacon, "port", 0) or 0) or None
        return beacon.host

    # -- 等待主电脑(开机自启/冷启动) ------------------------------------

    def host_wait_state(self) -> tuple[str, float, int] | None:
        """正在等主电脑就绪时返回 (阶段, 已等秒数, 探测次数); 否则 None。

        阶段: "discover" = 还没找到主电脑广播; "connect" = 找到地址但连不上。
        GUI 用它把"启动中…"换成"等待主电脑…", 并据此**不触发 20s 启动超时**
        (那会让等待被误判成失败, 正是用户报的"直接报错")。
        """
        phase = self._wait_phase
        if phase is None:
            return None
        return (phase, time.monotonic() - self._wait_since, self._wait_attempts)

    def _begin_wait(self, phase: str) -> None:
        if self._wait_phase != phase:
            self._wait_phase = phase
            self._wait_since = time.monotonic()
            self._wait_attempts = 0
            self._last_wait_log = 0.0

    def _clear_wait(self) -> None:
        self._wait_phase = None
        self._wait_attempts = 0

    def _park(self, phase: str, what: str) -> None:
        """记录一次"还在等"; 检查是否该取消/超时。返回即表示继续等。

        打印节流: 第一次一定打, 之后每 10s 一行。不节流会把磁盘日志刷满
        (日志只保留两个文件, 一晚上就能冲掉事故现场)。
        """
        self._wait_attempts += 1
        elapsed = time.monotonic() - self._wait_since
        if (not self._stop.is_set()
                and (self._wait_attempts == 1
                     or elapsed - self._last_wait_log >= 10.0)):
            self._last_wait_log = elapsed
            print(f"[agent] 等待{what}…(第 {self._wait_attempts} 次探测, "
                  f"已等 {elapsed:.0f}s; 主电脑就绪后会自动握手, "
                  f"不需要手动重启本程序)", flush=True)
        limit = self.wait_for_host_s
        if limit and elapsed >= limit:
            self._clear_wait()
            raise RuntimeError(
                f"等待主电脑超时({limit:g}s): {what} 始终未就绪。\n"
                f"  请确认主电脑上的 Com Bridge 处于运行状态,"
                f"且两台机器在同一网段。"
            )

    def _wait_discover(self) -> str:
        """反复搜索主电脑广播, 直到搜到 / 超时 / 被取消。"""
        self._begin_wait("discover")
        try:
            while True:
                if self._stop.is_set():
                    raise HostWaitCancelled("等待主电脑期间被取消")
                t0 = time.monotonic()
                listen_s = min(max(0.2, self.HOST_RETRY_INTERVAL_S - 0.5),
                               self.discover_timeout_s)
                beacon = BeaconListener(timeout_s=listen_s).listen_once()
                if beacon is not None:
                    self._clear_wait()
                    print(f"[agent] 发现主电脑 {beacon.name} @ {beacon.host}",
                          flush=True)
                    self._discovered_port = \
                        int(getattr(beacon, "port", 0) or 0) or None
                    return beacon.host
                if self._stop.is_set():
                    raise HostWaitCancelled("等待主电脑期间被取消")
                self._park("discover", "主电脑广播")
                # 补齐到固定间隔(从本次探测**发起**算起)
                delay = self.retry_delay(time.monotonic() - t0)
                if self._stop.wait(delay):
                    raise HostWaitCancelled("等待主电脑期间被取消")
        except BaseException:
            self._clear_wait()
            raise

    def _wait_control(self, host: str) -> "ControlClient":
        """连控制通道; 连不上就等(指数退避 <=5s), 直到连上/超时/被取消。

        ★ 退避上限 5s 与 `_resync_loop` 的重连节奏一致(用户要求"重连间隔
          压在 5 秒内"), 这样冷启动等待和运行期重连的手感相同。
        """
        self._begin_wait("connect")
        try:
            while True:
                if self._stop.is_set():
                    raise HostWaitCancelled("等待主电脑期间被取消")
                t0 = time.monotonic()
                ctrl = ControlClient(
                    host, self.control_port
                    or getattr(self, "_discovered_port", None)
                    or CONTROL_PORT,
                    connect_timeout=self.PROBE_CONNECT_TIMEOUT_S)
                if ctrl.connect():
                    self._clear_wait()
                    return ctrl
                try:
                    ctrl.close()
                except Exception:  # noqa: BLE001
                    pass
                self._park("connect", f"主电脑 {host} 就绪")
                # ★ 固定节拍: 从**本次探测发起**算起补满 5s
                delay = self.retry_delay(time.monotonic() - t0)
                if self._stop.wait(delay):
                    raise HostWaitCancelled("等待主电脑期间被取消")
        except BaseException:
            self._clear_wait()
            raise

    # -- 主流程 --------------------------------------------------------

    def start(self) -> None:
        # 同 server: 20ms 发送间隔不能被 15.6ms 系统节拍量化
        enable_high_res_timer()
        # ★ UIPI 提示(未提权时说一次): 前台是提权窗口(任务管理器 /
        #   ThrottleStop 等)时, 普通权限进程的注入会被系统静默丢弃。
        #   见 uipi.py。提权运行或开启「管理员权限」即可解决。
        if not self._uipi.self_elevated:
            print("[agent] 本进程为普通权限(未提权): 前台若是任务管理器/"
                  "ThrottleStop 等提权窗口, 注入会被系统 UIPI 拦截(鼠标失灵)。"
                  "以管理员身份运行或开启「管理员权限」可解决", flush=True)
        # ★★ 冷启动: 主电脑可能还没起来 —— 这里**等待**而不是报错。
        #   两台机器都开机自启时, 副机几乎总是先到; 旧实现第一次连不上就
        #   raise, 用户看到"启动失败"必须手点一次(用户 2026-10-21 实测报告)。
        host = self.server_host or self._wait_discover()
        self.server_host = host

        # ★ 主电脑 IP 填成本机地址是最容易犯、也最难自查的配置错误:
        #   控制通道会"连上"(其实是连到自己), 时钟同步、音频也都正常,
        #   唯独主电脑把输入事件发回它自己 —— 用户看到鼠标怎么都过不去。
        #   实测踩到: agent 填了 192.168.10.12(本机), 而主电脑是
        #   192.168.10.1; 主电脑日志显示"输入转发目标 -> 192.168.10.1"
        #   (它自己), 副电脑"注入 0 事件"。
        #
        #   回环地址(127.0.0.1/localhost)是**合法的单机自测**用法, 放行;
        #   但填本机的**真实网卡地址**几乎必然是配错了(如果真要单机测,
        #   用 127.0.0.1 即可), 这里直接报错并给出本机地址清单。
        if host not in _LOOPBACK and host in _local_addresses():
            raise RuntimeError(
                f"主电脑 IP 填成了本机地址 {host}。\n"
                f"  本机地址: {', '.join(sorted(_local_addresses() - _LOOPBACK))}\n"
                f"  请填写**另一台**电脑(主电脑)的 IP —— 两台机器不能填同一个。\n"
                f"  (单机自测请用 127.0.0.1)"
            )

        # 1. 控制通道 + 对时
        # ★ 连不上不是错误: 进入等待(见 _wait_control), 主电脑就绪后握手。
        ctrl = self._wait_control(host)
        if self._stop.is_set():
            # ★ 0.5.29: 握手刚返回时用户已点停止 → 别再继续(否则僵尸角色)
            try:
                ctrl.close()
            except Exception:  # noqa: BLE001
                pass
            raise HostWaitCancelled("等待主电脑期间被取消")
        # ★ 在 CAPS 里报告**本机真实地址**: 主电脑要用它当输入转发目标。
        #   不能只靠 TCP 源地址 —— 经过 NAT(如主路由是虚拟机里的 OpenWrt)
        #   时源地址会变成网关, 主电脑把输入事件发到网关就全丢了。
        #
        #   ⚠ 也不是直接用 getsockname(): 到主电脑的路由若走了 Tailscale
        #     之类的 VPN 接口, 取到的是 100.64.0.0/10 的 CGNAT 地址, 主电脑
        #     若不在同一 VPN 里完全不可达(实测上报 100.95.120.31 后仍不通)。
        #     因此只在 getsockname 给出**非虚拟**地址时才采用它。
        adv_host = None
        if ctrl.local_addr and ctrl.local_addr[0]:
            cand = ctrl.local_addr[0]
            if not _is_virtual_ip(cand):
                adv_host = cand
        if adv_host is None:
            adv_host = _pick_advertised_host(host)
        self._adv_host = adv_host       # 重连时要再次上报同一个地址
        ctrl.send_caps({"role": "agent", "name": self.name,
                        "adv_host": adv_host})
        print(f"[agent] 上报本机地址 {adv_host} (供主电脑转发输入)",
              flush=True)
        # ★ 交换桌面几何(照搬 Deskflow 的 DInfo/CInfoAck):
        #   跨屏的进入/退出位置要映射到对端坐标系, 双方都必须知道对方的
        #   桌面矩形。主电脑用它做比例映射的基准, 副机用它校验主电脑的
        #   方位假设(如"副机在主机的右边"对应副机的哪条边)。
        from .input import virtual_desktop
        d = virtual_desktop()
        ctrl.send_shape(d.left, d.top, d.width, d.height)
        self._server_shape = ctrl.recv_shape()
        print(f"[agent] 桌面几何已交换: 本机 {d.width}x{d.height}, "
              f"主电脑 {self._server_shape}", flush=True)
        clock = ctrl.sync_clock()
        print(
            f"[agent] 时钟同步完成: offset={clock.offset_us / 1000:.2f}ms "
            f"rtt={clock.rtt_us / 1000:.2f}ms samples={clock.samples}",
            flush=True,
        )
        self._control = ctrl
        if self._stop.is_set():
            # ★ 0.5.29: 握手(可达 ~1s 的 sync_clock/recv_shape)期间被停止 ——
            #   stop() 早跑完了(那时 _control=None), 这里若继续会静音本机+起线程
            try:
                ctrl.close()
            except Exception:  # noqa: BLE001
                pass
            self._control = None
            raise HostWaitCancelled("等待主电脑期间被取消")

        def _abort_if_stopped() -> None:
            """★ 0.5.30: start() 后半段要反复复查 _stop —— stop() 可能早跑完(那时
            这些对象还没建, 它看不到), 否则留下静音/占端口/半死线程的僵尸角色。"""
            if not self._stop.is_set():
                return
            try:
                self.stop()
            except Exception:  # noqa: BLE001
                pass
            raise HostWaitCancelled("等待主电脑期间被取消")

        # 2. loopback 采集 —— 只构造对象, start() 留到采集线程内(COM 线程亲和)
        self._cap = LoopbackCapture()

        # 3. 本地静音(用户已接受)
        if self.mute_local:
            self._mute_local()
        _abort_if_stopped()

        # 4. 发送/接收线程
        self._audio_tx = AudioSender(host)
        # ★ 剪贴板跨屏同步(参考 Deskflow, 与 server 侧对称):
        #   副机复制 -> 发到主机的 CLIPBOARD_PORT;
        #   主机复制 -> 副机接收并写入本机剪贴板。
        if self.enable_clipboard:
            self._ensure_clipboard(host)
        _abort_if_stopped()
        if self.enable_return:
            # on_heartbeat: 主电脑也可能反向发心跳(它同样可能位于 NAT 后,
            # 例如虚拟机网络)。收到后把**回传**目标切到实际源地址, 保证
            # "从副电脑把光标送回主电脑"这条路也能走通。
            self._input_rx = InputReceiver(on_event=self._on_input_event,
                                           on_heartbeat=self._on_host_heartbeat,
                                           on_peer_side=self._on_server_side)
            # 先绑定再起线程: 端口被占用(例如主电脑与副电脑跑在同一台机器上)
            # 要立刻抛错, 而不是让线程静默死亡
            self._input_rx.bind_now()
            self._input_rx.start()

            # 4a. ★ 光标隐藏器(照搬 Deskflow 的 hider window):
            #   光标回到主机时隐藏本机光标(用户此时在看主机屏幕,
            #   副机光标停在角落若仍可见, 用户会觉得"有两只鼠标")。
            #   hide_on_motion=True: 副机自己的物理键鼠一动就恢复可见
            #   (与 Deskflow 的 secondaryDeskProc 行为一致)。
            self._hider = CursorHider(hide_on_motion=True, name="AgentHider")
            self._hider.start()

            # 4b. 输入回传: 光标从本机拖回主电脑时把事件发回去
            self._start_return(host)

            # 4c. ★ 打洞心跳必须**从输入接收 socket 发出**。
            #   NAT 只为"实际发包的那个源端口"建立映射; 若用另一个 socket
            #   (临时端口)发心跳, 主电脑学到的映射端口指向那个临时端口,
            #   而我们的输入接收端在 INPUT_PORT 上 —— 主电脑把事件发到临时
            #   端口, 我们永远收不到。用同一 socket 才能让映射端口与接收
            #   端口一致, 打洞才真正有效。
            #   旧的独立 HeartbeatSender 无法满足这一点, 故改为在此循环发。
            self._start_punch_heartbeat()

        _abort_if_stopped()
        cap_thread = threading.Thread(
            target=self._capture_loop, daemon=True, name="AgentCapture"
        )
        cap_thread.start()
        # ★ 0.5.27: 用 append, 别覆盖 —— _start_punch_heartbeat 已经把两个
        #   线程 append 进 _threads, 以前被这行赋值冲掉, stop() 永远 join 不到
        self._threads.append(cap_thread)

        # 5. 周期性重新对时
        sync_thread = threading.Thread(
            target=self._resync_loop, daemon=True, name="AgentResync"
        )
        sync_thread.start()
        self._threads.append(sync_thread)

        # 6. 管线延迟诊断(仅 DIAG_LAT 时; 只读计数, 不碰输入路径)
        if self.DIAG_LAT:
            self._lat_thread = threading.Thread(
                target=self._lat_report_loop, daemon=True, name="AgentLatDiag")
            self._lat_thread.start()
            print(f"[agent] 管线延迟诊断已开启(5 秒一行); 关闭请删除 "
                  f"<数据目录>\\diag_lat.flag 并重启",
                  flush=True)

    def _lat_report_loop(self) -> None:
        """每 5 秒打印一次输入管线的吞吐/积压/注入耗时 + 光标所在屏。

        判读方法(时间顺序看几行就够):
          * `接收` 远小于主机的鼠标上报率(常见 1000)而 `最大积压` 一直是 1
            -> 事件在路上就丢了, 不是我们慢;
          * `最大积压` 持续 > 1、`合并` 持续增长
            -> 我们在排队, 但 coalesce_moves 已经把积压塌缩成一次注入,
               主观迟滞应随之消失(这也是这次修复的验证点);
          * `注入均/峰` 本身就是毫秒级
            -> SendInput 在这块屏/这台机器上就慢, 属于系统或驱动层面;
          * `hider` 的隐藏/收起次数在快速上涨
            -> 是隐藏器在反复抖动抢前台, 与鼠标事件量无关。
        """
        interval = 5.0
        last_ev = 0
        last_deliv = 0
        last_hide = 0
        last_show = 0
        last_t = time.monotonic()
        while not self._lat_stop.wait(interval):
            rx = self._input_rx
            if rx is None:
                continue
            now = time.monotonic()
            dt = max(1e-6, now - last_t)
            last_t = now
            try:
                st = rx.stats()
            except Exception:                     # noqa: BLE001
                continue
            rate = (st["events"] - last_ev) / dt
            d_rate = (st["deliveries"] - last_deliv) / dt
            last_ev = st["events"]
            last_deliv = st["deliveries"]
            hider = self._hider
            h_exec = getattr(hider, "_hide_exec", 0) if hider else 0
            s_exec = getattr(hider, "_show_exec", 0) if hider else 0
            h_rate = (h_exec - last_hide) / dt
            s_rate = (s_exec - last_show) / dt
            last_hide, last_show = h_exec, s_exec
            try:
                pos = get_cursor_pos()
                mon = ""
                for r in enumerate_monitors():
                    if r.left <= pos[0] < r.right and r.top <= pos[1] < r.bottom:
                        mon = f"{r.width}x{r.height}@{r.left},{r.top}"
                        break
            except Exception:                     # noqa: BLE001
                pos, mon = (0, 0), "?"
            print(f"[agent][lat] 接收={rate:.0f}/s 交付={d_rate:.0f}/s "
                  f"批={st['batches']} 最大积压={st['max_batch']} "
                  f"合并={st['merged']} "
                  f"注入均={st['inject_ms_avg']:.2f}ms "
                  f"峰={st['inject_ms_max']:.1f}ms | 光标={pos} 屏={mon} "
                  f"| hider 隐藏={h_rate:.1f}/s 收起={s_rate:.1f}/s "
                  f"(累计 {h_exec}/{s_exec})", flush=True)

    def _capture_loop(self) -> None:
        assert self._cap is not None and self._audio_tx is not None
        cap = self._cap
        try:
            cap.start()      # 必须在本线程调用(COM 线程亲和)
        except Exception as exc:  # noqa: BLE001  ★ 0.5.31: 别让线程静默死亡
            self.stats["audio_start_error"] = f"{type(exc).__name__}: {exc}"
            print(f"[agent] !! 采集设备启动失败: {exc}", flush=True)
            return
        # ★ 采集线程提权(见 clock.raise_audio_thread_priority 的说明)
        from .clock import raise_audio_thread_priority
        print(f"[agent] 采集线程优先级: {raise_audio_thread_priority()}",
              flush=True)
        print(
            f"[agent] loopback 就绪: {cap.channels}ch @{cap.rate}Hz {cap.bits}bit "
            f"buffer={cap.buffer_frames}帧"
            f"({cap.buffer_frames * 1_000_000 // max(1, cap.rate)}ms)",
            flush=True,
        )
        clock = self._control.clock if self._control else None
        if self.tone_hz > 0:
            print(f"[agent] 测试音模式 {self.tone_hz}Hz (跳过采集)", flush=True)
            self._tone_loop(cap, clock)
            cap.stop()
            return
        # ★★★ 静音补包(v0.5, 决策 47): 用**设备时钟(QPC)**按 2.5ms 小包
        #   均匀补, 不再用 monotonic 的 30ms catch-up 大突发。
        #   旧实现两个毛病:
        #     ① 时间进程用 time.monotonic() 而不是设备 QPC —— 与真实采样时钟
        #        有漂移, 静音结束/长静音后时间轴与设备时钟错位;
        #     ② read 超时 30ms → 一次补 12 个包(30ms 突发) → 主机队列瞬间
        #        +30ms 再被抽走, 水位锯齿; 突发还会污染到达率测量(旧控制器
        #        振荡的诱因之一)。
        #   现在: 静音模式下标点 = 上一块有声数据的 qpc 终点, 每次补出去的
        #   时间戳严格按 pkt_dur_us 推进; 循环用短超时轮询(≈3ms), 每次最多
        #   补 8 包(20ms)兜底, 正常情况 1~2 包/轮。
        SEND_FRAMES = 120
        pkt_dur_us = int(SEND_FRAMES * 1_000_000 / cap.rate)
        self._capture_t0 = time.monotonic()
        self._silence_anchor_qpc = None       # 静音补包锚点(本地 QPC 域, µs)
        while not self._stop.is_set():
            # ★ 0.5.27: 每轮重取 clock —— 重连会新建 ControlClient/ClockSync,
            #   缓存旧对象会让重连后的对时结果永远用不上
            clock = self._clock_now()
            _in_sil = getattr(self, "_silence_ticks", 0) >= 2
            r = cap.read(timeout_s=0.002 if _in_sil else 0.031)
            if r is None:
                # ★ 静音时 WASAPI 不返回任何包(read 全是 None); 静音期必须
                #   主动补全零包保持主机侧时间轴连续(否则恢复有声时水位已
                #   掉到 0, 又要重新攒 -> 每次静音后都有一下响)。
                self._silence_ticks = getattr(self, "_silence_ticks", 0) + 1
                if self._silence_ticks >= 2:
                    if self._silence_anchor_qpc is None:
                        self._silence_anchor_qpc = getattr(
                            self, "_last_qpc_end_us", 0) or (
                            time.perf_counter_ns() // 1000)
                        # 静音期 qpc 不更新 -> 清掉连续性基准, 免得恢复有声时
                        # 把整段静音误报成"采集时间线断口"
                        self._prev_qpc = 0
                        self._prev_qpc_frames = 0
                    now_q = time.perf_counter_ns() // 1000
                    anchor = self._silence_anchor_qpc
                    k = 0
                    while now_q - anchor >= pkt_dur_us and k < 8:
                        ts_s = anchor
                        if clock is not None and clock.synced:
                            ts_s = clock.local_to_remote(anchor)
                        _prev = getattr(self, "_last_audio_ts", 0)
                        if _prev and ts_s <= _prev:
                            ts_s = _prev + 1
                        silent = b"\x00" * (SEND_FRAMES * cap.block_align)
                        self._audio_tx.send(
                            silent,
                            rate=cap.rate,
                            bits=cap.bits,
                            channels=cap.channels,
                            chan_mask=0x3,
                            ts_us=ts_s,
                        )
                        self._last_audio_ts = ts_s + pkt_dur_us
                        anchor += pkt_dur_us
                        k += 1
                    if k:
                        self._silence_anchor_qpc = anchor
                        self.stats["silence_sent"] = \
                            self.stats.get("silence_sent", 0) + k * SEND_FRAMES
                continue
            self._silence_ticks = 0
            pcm, flags, qpc = r
            # ★★★ qpc 时间线连续性检查(2026-10-21 新增) —— 直接判"源头是否丢数据"。
            #
            #   为什么它是决定性的:
            #     `qpc` 是 WASAPI 给的**设备时钟位置**(100ns), 按采样率严格
            #     线性推进。"上一包 qpc + 上一包帧数对应的时长 == 本包 qpc"
            #     这个等式在设备连续供数时必须成立。一旦不等:
            #       delta > 0 -> 中间有数据没被我们取到(被丢弃/覆盖)= 源头丢帧
            #       delta < 0 -> 重复投递
            #     两者都会让主机侧时间轴出现断口 -> 可听咔哒。
            #   它比"实供=1000ms/s"之类平均值灵敏得多: 平均值会把偶发丢帧
            #   摊薄到看不见, 而 qpc 差值逐包可比。
            #   ★ 若此计数恒为 0, 即可**确定**副机采集端没有丢数据。
            _frames_now = len(pcm) // cap.block_align
            _prev_qpc = getattr(self, "_prev_qpc", 0)
            _prev_qf = getattr(self, "_prev_qpc_frames", 0)
            if qpc and _prev_qpc:
                _exp = _prev_qpc + int(_prev_qf * 10_000_000 / cap.rate)
                _d = int(qpc) - _exp
                _d_us = abs(_d) / 10.0            # 100ns -> us
                if _d_us > getattr(self, "_max_qpc_delta_us", 0.0):
                    self._max_qpc_delta_us = _d_us
                if _d_us > 3000.0:                # >3ms 视为真实断口
                    self.stats["qpc_gaps"] = \
                        self.stats.get("qpc_gaps", 0) + 1
                    if self.stats["qpc_gaps"] <= 5 or \
                            self.stats["qpc_gaps"] % 50 == 0:
                        print(f"[agent] !! 采集时间线断口(第 "
                              f"{self.stats['qpc_gaps']} 次): "
                              f"qpc 偏差={_d / 10000.0:+.2f}ms "
                              f"(上一包 {_prev_qf} 帧)", flush=True)
            if qpc:
                self._prev_qpc = int(qpc)
                self._prev_qpc_frames = _frames_now
            # ★★★ 静音包**必须照发**, 不能丢(2026-10-19 修正)。
            #
            #   旧实现 `if flags & 0x2: continue` 把静音包直接扔掉。
            #   后果: 音频的**时间轴出现空洞** —— 主机的 `pop_aligned`
            #   按时间戳取数据, 它看到的"下一包"突然跳到很远之后,
            #   于是把多出来的时间全当成"该跳过的滞后", 触发重复/跳过
            #   样本 -> 可听杂音。而且静音期间水位会掉到 0, 恢复有声时
            #   又要重新攒 —— 表现为"每次静音后都有一下爆音"。
            #   静音包是**合法的音频内容**(全零), 必须按原样发送,
            #   时间轴才连续。
            #
            # ★★★ 时间戳必须用 **QPC 设备位置**(2026-10-19 修正)。
            #
            #   旧实现用 `now_us()` —— 那是"读到数据的时刻", 与音频真正
            #   被采集的时刻之间隔着不确定的延迟(WASAPI 缓冲、调度)。
            #   这个抖动会让主机的 `pop_aligned` 的 horizon 计算偏移,
            #   进而重复或跳过样本 -> 杂音。
            #   `qpc` 是 WASAPI 给的**设备时钟位置**(100ns 单位), 它
            #   严格按采样率线性推进, 是真正的时间轴基准。
            if qpc and qpc > 0:
                # qpc 单位 100ns -> us
                _ts_local = int(qpc) // 10
                ts = _ts_local
                # 转到主机时钟域(两边设备时钟可能有偏移, 由 clock 校正)
                if clock is not None and clock.synced:
                    ts = clock.local_to_remote(ts)
            else:
                _ts_local = now_us()
                ts = _ts_local
                if clock is not None and clock.synced:
                    ts = clock.local_to_remote(ts)
            # ★★★ 时间戳必须**严格单调递增**。
            #
            #   场景: 静音期我们按 catch-up 推进了时间轴(_last_audio_ts),
            #   恢复有声时 WASAPI 给的 qpc 可能落在我们已推进的位置**之前**
            #   (设备时钟与本地时钟有微小偏移, 加上补包量的取整误差)。
            #   一旦时间戳倒退, 主机侧 `pop_aligned` 会把它当成"乱序/滞后",
            #   触发重复或跳过样本 -> **爆音**。
            #   修法: 若 ts <= 上一个时间戳, 就从上一个继续推进。
            _prev_ts = getattr(self, "_last_audio_ts", 0)
            if _prev_ts and ts <= _prev_ts:
                ts = _prev_ts + 1
            # 静音->有声 切换时, 静音补包锚点要重置, 否则下一次进入静音
            # 分支会从过时的时间点起算, 补出过量音频。
            self._silence_anchor_qpc = None
            # ★★★ 按 MTU 分包发送(2026-10-19 关键修正)。
            #
            #   根因: 一包 480 帧 x 2ch x 32bit = **3840 字节**,
            #   加 IP(20)+UDP(8) = **3868 字节**, 而以太网 MTU 只有 1500
            #   -> 每个音频包被切成 **3 个 IP 分片**。
            #   UDP 无重传, **任一分片丢失 -> 整个数据报被丢弃**
            #   -> 10ms 音频完全消失, 贴包率被放大 ~3 倍,
            #   听感正是"零碎杂音/爆音"。
            #
            #   修复: 每包最多 SEND_FRAMES(120 帧 = 960 字节,
            #   加头 988 < 1500, **不分片**)。每包带精确递增时间戳,
            #   主机侧时间轴完全不受影响。
            #
            #   为什么是 120 帧: 48kHz 下 = 2.5ms, 网络包数量增到 4 倍,
            #   但换来"零分片"; 局域网带宽完全够(每声道 ~1.5Mbps)。
            #   权衡: 包更小 -> 单包丢失影响更短(2.5ms vs 10ms) -> 更不易听出。
            SEND_FRAMES = 120
            per = SEND_FRAMES * cap.block_align
            total_frames = len(pcm) // cap.block_align
            # 本块末帧对应的本地 QPC 时刻(µs) —— 静音补包的锚点
            self._last_qpc_end_us = _ts_local + int(
                total_frames * 1_000_000 / cap.rate)
            sent = 0
            base_ts = ts
            while sent < total_frames:
                n = min(SEND_FRAMES, total_frames - sent)
                piece = pcm[sent * cap.block_align:
                            (sent + n) * cap.block_align]
                # 每片的时间戳按帧偏移推进(微秒)
                piece_ts = base_ts + int(sent * 1_000_000 / cap.rate)
                self._audio_tx.send(
                    piece,
                    rate=cap.rate,
                    bits=cap.bits,
                    channels=cap.channels,
                    chan_mask=0x3,
                    ts_us=piece_ts,
                )
                sent += n
            # ★ 记录本块**末包**时间戳, 供静音补包接续(严格递增)
            self._last_audio_ts = base_ts + int(
                total_frames * 1_000_000 / cap.rate)
            self.stats["frames_sent"] += total_frames
            self.stats["bytes_sent"] += len(pcm)
            self.stats["packets_split"] = \
                self.stats.get("packets_split", 0) + \
                ((total_frames + SEND_FRAMES - 1) // SEND_FRAMES)

            # ★★★ 周期性诊断(每 5 秒) —— 排障靠数据, 不靠猜。
            #   关键量:
            #     cap_buffer_ms  : WASAPI 采集缓冲深度(应 >= 20ms;
            #                      太浅 -> Python 调度抖动就会丢音频)
            #     empty_reads    : GetBuffer 拿不到数据的次数(高=缓冲被抽干)
            #     avg_chunk_ms   : 每次 read 拿到的平均时长
            #   典型故障: avg_chunk_ms 明显小于 cap_buffer_ms 且
            #   empty_reads 很高 -> 采集端在丢帧 -> 主机听到周期性杂音。
            _now = time.monotonic()
            _last_snap = getattr(self, "_last_capture_snapshot", 0.0)
            if _now - _last_snap >= 5.0:
                self._last_capture_snapshot = _now
                _elapsed = max(1e-6, _now - getattr(
                    self, "_capture_t0", _now))
                _sent = self.stats.get("frames_sent", 0)
                _cap_ms = cap.buffer_frames * 1000.0 / max(1, cap.rate)
                _avg_ms = (_sent / max(1, cap.rate) * 1000.0 / _elapsed)
                _clk = f" offset跳变={clock.offset_jumps} 最大={clock.max_offset_jump_us / 1000:.1f}ms" if (
                    clock is not None and getattr(clock, "offset_jumps", 0)) else ""
                print(
                    f"[agent] 采集: 缓冲={_cap_ms:.0f}ms "
                    f"空读={cap.empty_reads} "
                    f"读次数={cap.read_calls} "
                    f"实供={_avg_ms:.0f}ms/s "
                    f"需要={1000.0:.0f}ms/s "
                    f"静包={self.stats.get('silence_sent', 0)} "
                    f"★时间线断口={self.stats.get('qpc_gaps', 0)} "
                    f"最大偏差={getattr(self, '_max_qpc_delta_us', 0.0) / 1000.0:.2f}ms"
                    f"{_clk}",
                    flush=True,
                )
                # ★ 快照窗口内的 qpc 最大偏差只反映本窗口, 归零重测
                self._max_qpc_delta_us = 0.0
        cap.stop()

    def _clock_now(self):
        """当前控制通道的 ClockSync; 没连上 → None(0.5.27: 不缓存, 重连会换新对象)。"""
        c = self._control
        return c.clock if c is not None else None

    def _tone_loop(self, cap, clock) -> None:
        """合成正弦, 按 cap 的实际格式打包发送(自环测试用)。

        用时间驱动: 应发帧数由**已过去的真实时间**决定(catch-up 语义)。

        ★ 旧实现 `next_t += period; 若落后则 next_t = now 重置` 在系统
          卡顿一次后就**永久丢失追赶配额** —— 每次卡顿少发的帧永远缺失,
          供给速率低于设备消费速率, 主电脑端渲染缓冲被缓慢抽干, 每 2~3s
          一次 underrun = 用户听到的周期性杂音簇。
          正确做法: 目标帧数 = 已过时间 × 采样率, 落后多少补多少(一次
          补齐), 这样长期供给速率严格等于时钟速率, 与调度抖动无关。
        """
        import numpy as np

        assert self._audio_tx is not None
        ch = cap.channels
        rate = cap.rate
        frames_per_pkt = max(1, int(rate * 0.02))   # 目标 20ms 一包
        dtype = "<f4" if cap.bits == 32 else "<i2"
        start_t = time.monotonic()
        sent_frames = 0
        PKT_US = int(frames_per_pkt / rate * 1e6)
        # ★ 供给速率只比设备消费高 0.1%: 正好抵消 Event.wait 的调度超调
        #   (实测实际间隔约 20.10ms 而非 20.00ms, 即慢约 0.1%)。
        #   uplift 与音调直接相关: 接收端要用 ratio>1 吸收净流入, 而 ratio
        #   就是读取速率 —— 净流入越大, 稳态 ratio 越偏离 1, 音调被压低
        #   越多(uplift=0.15% 时实测 440Hz 变 438Hz, 可闻)。
        SUPPLY_UPLIFT = 0.0010
        eff_rate = rate * (1.0 + SUPPLY_UPLIFT)
        # ★ 起播预发: 一次性把抖动缓冲垫到**目标水位**再匀速发送。
        #   ⚠ 预发量必须 ≈ 接收端目标水位(60ms): 预发 90ms 而目标 60ms 时,
        #     闭环会长期压低 ratio 去消耗多出的 30ms —— 而 ratio 就是读取
        #     速率, 压低它等于把音调拉低(实测偏 0.45%)。与目标对齐后闭环
        #     只需 ±0.1% 微调, 音调自然准确。
        prebuffer_frames = int(rate * getattr(self, "prebuffer_s", 0.06))
        while not self._stop.is_set():
            clock = self._clock_now()          # ★ 0.5.27: 重连后取新 ClockSync
            # catch-up: 目标帧数 = 已过时间 × 有效供给速率 + 起播预发量
            now = time.monotonic()
            target = int((now - start_t) * eff_rate) + prebuffer_frames
            if target <= sent_frames:
                # 精确睡到下一包的到期时刻(按帧数折算), 而不是固定 2ms —
                # 固定粒度在 target<=sent 分支反复触发时会造成 ~10% 供给缺口
                ahead = (sent_frames - target) / rate
                self._stop.wait(max(0.001, ahead - 0.002))
                continue
            # 一次补齐落后的帧数(封顶 100ms 的量, 防止异常卡顿后雪崩)
            batch = min(target - sent_frames, rate // 10)
            idx = np.arange(sent_frames, sent_frames + batch,
                            dtype=np.float64)
            # ★ 波形必须按**标称采样率** rate 生成, 不能用 eff_rate:
            #   eff_rate 只描述"每秒发多少帧"的节奏(含 uplift), 若拿它当
            #   正弦分母, 生成出的音调就被系统性压低 uplift 的比例
            #   (实测 440Hz 变 439.3Hz, 与 server 端 ratio 叠加后录到 437Hz)。
            wave = np.sin(2.0 * np.pi * self.tone_hz * idx / rate) * 0.25
            sent_frames += batch
            if cap.bits == 32:
                block = wave.astype(np.float32)
            else:
                block = np.clip(wave * 32767.0, -32768, 32767).astype(np.int16)
            pcm = np.repeat(block, ch).astype(dtype).tobytes()

            # 长包拆成 ≤frames_per_pkt 的 UDP 包(避免超过 MTU)
            frame_bytes = (4 if cap.bits == 32 else 2) * ch
            pkt_frames = frames_per_pkt
            off = 0
            # ★★★ 时间戳必须**按帧偏移逐片推进**(2026-10-21 修复):
            #   旧代码给同一批里的所有分片用同一个 now_us(), 于是相邻两片的
            #   ts 差 ≈0, 而数据其实相差 20ms -> 接收端"入站时间线连续性"
            #   判据每秒虚报 64 次断口(实测 5125→6085/5s), 还会让
            #   head_lag_ms 判断失真、触发无谓的 pop_any 重同步。
            base_ts = now_us()
            if clock is not None and clock.synced:
                base_ts = clock.local_to_remote(base_ts)
            while off < batch:
                take = min(pkt_frames, batch - off)
                b0 = off * frame_bytes
                piece = pcm[b0: b0 + take * frame_bytes]
                ts = base_ts + int(off * 1_000_000 / rate)
                self._audio_tx.send(
                    piece, rate=rate, bits=cap.bits, channels=ch,
                    chan_mask=0x3, ts_us=ts,
                )
                self.stats["frames_sent"] += take   # ★ 0.5.29: 按帧计数(与采集路径一致)
                self.stats["bytes_sent"] += len(piece)
                off += take

            # 下一包的到期时刻: 按 sent_frames 折算, 精确等待
            due = start_t + sent_frames / eff_rate
            delay = due - time.monotonic()
            if delay > 0:
                self._stop.wait(min(delay, PKT_US / 1e6))

    def _resync_loop(self) -> None:
        """周期性对时; 断线时**自动重连**而不是退出线程。

        固定 5s 一格(从发起探测时刻算, 用 retry_delay 补满剩余时间);
        重连成功后重置音频时间戳锚点(新 ClockSync 纪元变化, 旧 _last_audio_ts 会把新时间戳钳死)。
        """
        assert self._control is not None
        while not self._stop.is_set():
            ctrl0 = self._control
            alive = (ctrl0 is not None
                     and getattr(ctrl0, "_sock", None) is not None)
            if alive:
                if self._stop.wait(self.HOST_RETRY_INTERVAL_S):
                    break
                try:
                    ctrl0.sync_clock(rounds=4)
                    continue
                except (ConnectionError, OSError):
                    # 控制通道断了: 本轮 5s 已等过, 直接尝试重建
                    pass
            else:
                # ★ 断开态按固定节拍补满 HOST_RETRY_INTERVAL_S
                if self._stop.wait(self.retry_delay(0.0)):
                    break
            host = self.server_host
            if not host or self._stop.is_set():
                break
            if alive:
                print(f"[agent] 控制通道断开 -> 每 "
                      f"{self.HOST_RETRY_INTERVAL_S:.0f}s 重连一次 {host}",
                      flush=True)
            ctrl = None
            t_try = time.monotonic()
            try:
                self._control.close()
                ctrl = ControlClient(
                    host, self.control_port
                    or getattr(self, "_discovered_port", None)
                    or CONTROL_PORT,
                    connect_timeout=self.PROBE_CONNECT_TIMEOUT_S)
                if not ctrl.connect():
                    print("[agent] 重连失败(主电脑未就绪?), 稍后重试",
                          flush=True)
                    if self._stop.wait(self.retry_delay(time.monotonic() - t_try)):
                        break
                    continue
                ctrl.send_caps({"role": "agent", "name": self.name,
                                "adv_host": self._adv_host or host})
                ctrl.sync_clock(rounds=4)
                from .input import virtual_desktop
                d = virtual_desktop()
                ctrl.send_shape(d.left, d.top, d.width, d.height)
                self._server_shape = ctrl.recv_shape()
                if self._stop.is_set():
                    try:
                        ctrl.close()
                    except Exception:  # noqa: BLE001
                        pass
                    break
                self._control = ctrl
                # ★ 0.5.33: 新对时纪元 → 清音频时间戳与静音锚点, 避免被旧 _last_audio_ts 钳在 +1
                self._last_audio_ts = 0
                self._silence_anchor_qpc = None
                # 按键卡死防护: 重连成功即释放残留按键
                self._release_stuck_inputs("控制通道重连")
                print(f"[agent] 控制通道已重连 {host}, 对时完成", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[agent] 重连异常: {type(exc).__name__}: {exc}", flush=True)
                for _c in (ctrl, self._control):
                    if _c is not None:
                        try:
                            _c.close()
                        except Exception:  # noqa: BLE001
                            pass
                if self._stop.wait(self.retry_delay(time.monotonic() - t_try)):
                    break

    def _note_uipi(self) -> None:
        """节流检测"前台是提权窗口 -> 注入正被 UIPI 拦截"并计数/提示。

        ★ 2026-12-16 用户报障: "当鼠标属于副机时, 打开副机的任务管理器后,
          鼠标就会失灵。不只任务管理器, 有一些如 ThrottleStop 这种程序
          处于前台时鼠标也会失灵"。
          根因见 uipi.py: UIPI 规定普通权限进程的 SendInput 注入到不了
          提权窗口(任务管理器/ThrottleStop 等), 系统**静默丢弃**。
          **不改变注入行为** —— 注入照发(被丢是系统的事), 我们只计数、
          写日志让"失灵"有明确的原因可查。
        """
        blocked, exe = self._uipi.poll()
        self.stats["uipi_blocked_now"] = 1 if blocked else 0
        if blocked:
            self.stats["uipi_blocked"] = self.stats.get("uipi_blocked", 0) + 1
            self._uipi_exe_name = exe
            if exe != self._uipi_logged_exe:
                self._uipi_logged_exe = exe
                print(f"[agent] !! 前台是提权窗口({exe or '?'}) —— 本进程未提权, "
                      f"注入会被系统 UIPI 静默拦截(鼠标/键盘无响应)。"
                      f"解决: 以管理员身份运行 Com Bridge, 或在界面里开启"
                      f"「管理员权限」", flush=True)
        elif self._uipi_logged_exe:
            self._uipi_logged_exe = ""
            self._uipi_exe_name = ""
            print("[agent] 前台不再是提权窗口 -> 注入恢复", flush=True)

    def _note_fullscreen(self) -> None:
        """节流检测前台全屏程序, 切换鼠标注入方式并打一次日志。"""
        watch = getattr(self, "_fullscreen_watch", None)
        if watch is None:          # 裸 Agent 测试夹具没有完整 __init__
            return
        active, exe = watch.poll()
        if active != self._fullscreen_game or (
                active and exe != self._fullscreen_exe):
            self._fullscreen_game = bool(active)
            self._fullscreen_exe = exe
            if active:
                print(f"[agent] 前台全屏程序({exe or '?'}) -> "
                      f"鼠标改用相对位移注入", flush=True)
            else:
                print("[agent] 前台不再是全屏程序 -> "
                      "鼠标恢复绝对定位注入", flush=True)

    def _on_input_event(self, ev) -> None:
        """把主电脑转发来的输入事件注入本机。

        注意鼠标移动是**相对**移动(SendInput MOUSEEVENTF_MOVE 无 ABSOLUTE),
        所以注入前必须判断"这个相对移动是否会把光标带回主电脑"。主电脑在自己
        那一侧已经做了 clamp_to_edge() 把光标钉在边界上, 若本机也照搬 clamp,
        光标永远回不去 —— 回传的条件应该是: 光标当前贴着本机朝向主电脑的
        那一条边, 且移动方向是朝主电脑的。get_cursor_pos 是全局虚拟桌面坐标,
        越界判定只关心靠近主电脑的那一侧。
        """
        inj = InputInjector
        # ★★ UIPI 检测(节流, 0.25s 一次): 前台是提权窗口(任务管理器/
        #   ThrottleStop 等)时, 普通权限进程的注入被系统**静默丢弃**
        #   -> 用户看到"鼠标失灵"。只计数/打日志, 不改变注入行为。见 uipi.py。
        self._note_uipi()
        self._note_fullscreen()
        try:
            # ★ 交接定位: 主电脑在越界那一刻告知"把光标放到这里"。
            #   必须**绝对定位**, 否则副机光标从上次位置开始累积,
            #   进入位置完全不可控(实测双屏时停在右屏右边缘蹭)。
            #   照搬 Deskflow 的 enter(x, y)。
            if ev.type == EV_MOUSE_PLACE:
                from .input import fraction_to_pixel, return_edge_side, \
                    virtual_desktop
                eff = self._server_side or self.side
                entry_side = return_edge_side(eff)   # 副机的进入边 = 回传边
                f = ev.a / 65535.0
                px, py = fraction_to_pixel(f, entry_side)
                InputInjector.move_absolute(px, py)
                if self._return_edge is not None:
                    self._return_edge.reset()   # 交接后从干净状态开始判定
                # 新一轮穿越: 允许再发一次回程方位(见 _on_input_event 的闸门)
                self._return_place_sent = False
                # 新一轮穿越: 解除"已交回控制权"的去抖锁(同上)
                self._returned = False
                # 控制权回到本机(副机): 本机指针重新可以参与(手势通道)
                self._host_has_control = False
                d = virtual_desktop()
                # ★ 主机光标进入: 恢复本机光标可见(它就是当前活动光标)。
                #   若之前回传时隐藏了, 这里必须恢复 —— 否则用户在副机上
                #   看不到光标(实测踩到: 光标隐藏后进入副机看不见位置)。
                if self._hider is not None:
                    self._hider.show()
                print(f"[agent] 交接定位 -> ({px},{py}) "
                      f"[桌面 {d.width}x{d.height}, 进入边={entry_side}, "
                      f"f={f:.3f}]", flush=True)
                self.stats["events_injected"] += 1
                return
            if ev.type == EV_INPUT_RELEASE:
                self._release_stuck_inputs("主机强制交还控制权")
                return
            # ★ 0.5.33: 回传去抖窗口提到所有业务事件之前(以前只包 MOVE_REL → 回程后
            #   0.35s 内晚到的按键/点击/滚轮/快照照样注入副机); 但放行 KEY_UP/鼠标键 UP 防卡键。
            if self._returned:
                if (time.monotonic() - self._returned_mono
                        < self.RETURN_STALE_DRAIN_S):
                    _is_release = (
                        (ev.type == EV_KEY and bool(ev.flags & KEY_UP))
                        or (ev.type == EV_MOUSE_BUTTON and not (ev.flags & MB_DOWN))
                    )
                    if not _is_release:
                        self.stats["events_dropped_stale"] = \
                            self.stats.get("events_dropped_stale", 0) + 1
                        return
                else:
                    self._returned = False
            if ev.type == EV_MOUSE_MODS:
                # 修饰键快照(照搬 Deskflow enter 的 toggleMask): 主电脑
                # 进入穿越态时告知它当前按着哪些修饰键, 本机补注入,
                # 使"按住 Shift 跨屏"时副机的选择/拖拽与主机一致。
                import ctypes
                user32 = ctypes.windll.user32
                mask = ev.code
                injected = []
                released = []
                # ★ 0.5.30: 快照按**完整状态**处理 —— mask 里没有的位若之前是快照按下的,
                #   现在要松开; 以前只按下不松开 → 下次无修饰键穿越后 Shift/Ctrl
                #   永远卡在按下状态(打字全大写)
                for flag, vk in ((MODFLAG_SHIFT, VK_SHIFT),
                                 (MODFLAG_CTRL, VK_CONTROL),
                                 (MODFLAG_ALT, VK_MENU),
                                 (MODFLAG_WIN, VK_LWIN)):
                    if mask & flag:
                        # ★ 0.5.32: GetKeyState 读的是本线程消息队列(InputReceiver 无泵
                        #   消息) → 恒 0; 与 server 一致改 GetAsyncKeyState
                        if not (user32.GetAsyncKeyState(vk) & 0x8000):
                            # ★ 0.5.31: 注入 + 记录必须在同一把锁内 —— 否则
                            #   _release_stuck_inputs 可能插在注入与记录之间, 之后又把
                            #   down 记进表 → 修饰键再次卡住
                            with self._down_guard_lock:
                                self._snapshot_mods.add(vk)
                                InputInjector.key(vk, 0, True)
                                injected.append(vk)
                                self._down_keys[(vk, False)] = time.monotonic()
                    elif vk in self._snapshot_mods:
                        with self._down_guard_lock:
                            if vk in self._snapshot_mods:
                                self._snapshot_mods.discard(vk)
                                InputInjector.key(vk, 0, False)
                                released.append(vk)
                                self._down_keys.pop((vk, False), None)
                if injected or released:
                    print(f"[agent] 同步主电脑修饰键快照: down={injected} "
                          f"up={released}", flush=True)
                return
            if ev.type == EV_MOUSE_MOVE_REL and self._return_listener is not None:
                # ★ 回传判定**只看位置**, 不看时间(照搬 Deskflow)。
                #
                #   Deskflow 的 onMouseMoveSecondary 把位移累加到 m_x/m_y,
                #   然后检查是否越出**本计算机的边界**:
                #       m_x < ax             -> 从左边离开 -> 回主电脑
                #       m_x > ax + aw - 1    -> 从右边离开
                #       否则                  -> 仍在机内, 把光标 clamp 到边界
                #   全程没有任何"持续拉动 N 秒"的条件。
                #
                #   为什么它不需要时间条件: 因为**进入时已把光标绝对定位在
                #   边缘**(enter(x,y)), 用户往主电脑方向移动一点点就会越出
                #   边界, 自然回传。
                #
                #   我此前加的 RETURN_INTENT_S(0.7s) 是个 workaround ——
                #   为绕过"位置不可控"而用时间猜意图。它带来误判: 用户在
                #   副机上正常向左移动 0.7 秒就被拽回主机, 双屏时尤其明显
                #   (桌面宽 3840, 向左移动几乎必然超过 0.7 秒)。
                #   现在绝对定位已实现, 时间条件可以而且应该去掉。
                # ★★★ 回传去抖(2026-10-22 修, 副机真机日志实证):
                #   一抵边就把控制权交回主机, 但**管线里还堵着一批旧位移**
                #   —— 那些事件是主机在我们回传之前就已经发出来的。
                #   实测(同一手势): 42ms 内触发 **145 次**回传, 说明副机当时
                #   积压了 145 个事件(≈0.15~0.3s 的滞后)。这带来两个恶果:
                #     ① 每个事件都会重新 hide() 一次。hider 单次 hide ≈ 50ms
                #        (全屏定位 + 抢前台 + 抓捕获 + 两次 ±1px 注入 +
                #        两个 sleep), 145 次 ≈ 7 秒 —— 这期间副机的 hider
                #        线程一直在重设前台/捕获, 重新进入时 show() 排在
                #        几十个 hide() 后面, 光标迟迟不出现; 出现时又被
                #        绝对定位回边缘 12px 处。主观上就是"指针被吸在边上、
                #        拉不出来"。
                #     ② 那 145 条位移还要逐个回传给主机再注入一遍。可主机
                #        那边早已用自己的物理鼠标实时走过同样的路程, 而回程
                #        本身是**绝对定位**的 —— 重复注入等于把手速放大两倍,
                #        指针在回程瞬间猛窜一段。
                #   所以: 同一轮穿越**只回传一次**, 之后积压的陈旧位移一律
                #   丢弃(它们比真实时间晚, 重放只会制造错误)。
                toward_host = self._is_toward_host(ev.a, ev.b)
                if toward_host:
                    x, y = get_cursor_pos()
                    if self._at_return_edge(x, y, ev.a, ev.b):
                        if self._input_tx is not None:
                            # ★★ BUG3② 修复: 先把**回程方位**发给主电脑,
                            #   再发这条位移。主电脑的光标在整个穿越期间
                            #   被钉在**进入时的位置**, 只靠相对位移累积
                            #   的话落点永远是当初跳过来的那一点 —— 用户
                            #   在副机上移动到哪个高度回来完全丢失。
                            #   这里把光标沿回传边的切向比例报过去, 主机
                            #   用它做绝对定位(与去程的 EV_MOUSE_PLACE 对称)。
                            #
                            #   ★ 只发**一次**: `_at_return_edge` 在越过之后
                            #   会持续返回 True(边缘态一直成立), 若不设闸就
                            #   会每个事件都发一条, 主机会被反复绝对定位,
                            #   反而把光标钉死在同一个切向坐标上。
                            if not self._return_place_sent:
                                self._send_return_place(x, y)
                                self._return_place_sent = True
                            self._input_tx.send(ev)
                            self.stats["events_returned"] = \
                                self.stats.get("events_returned", 0) + 1
                            # 去抖锁: 本条之后的积压位移一律丢弃, 因此
                            # 日志与 hide() 每轮穿越只会发生**一次**。
                            self._returned = True
                            self._returned_mono = time.monotonic()
                            self._host_has_control = True
                            self._release_held_mouse_buttons("离开回传边")
                            self._release_snapshot_mods("离开回传边")
                            print("[agent] 光标离开回传边 -> 交回主电脑控制权",
                                  flush=True)
                            # ★ 控制权回到主机: 隐藏本机光标
                            #   (主机光标恢复可见是主机侧 crossing 时做的)。
                            if self._hider is not None:
                                self._hider.hide()
                        return
                    if self.DIAG_EDGE:
                        self._diag_edge("toward", x, y, ev, 0)
            if ev.type == EV_MOUSE_MOVE_REL:
                # ★★★ 诊断**只旁听, 绝不替代注入**(2026-10-22 事故):
                #   上一版写成"命中诊断就交给 _diag_inject, 由它在内部注入",
                #   而那个函数在行数用满后直接 return —— 于是**边缘附近的所有
                #   位移被静默丢弃**: 用户看到的正是"一进副机指针就卡死不动",
                #   而且从日志看 6000 行的配额在 1000 事件/秒下几秒就用完了,
                #   所以每次重启后边缘只正常几秒。
                #   现在: 先把位置读出来(诊断用), 再**无条件**注入, 最后才记日志。
                diag_before = None
                if (self.DIAG_EDGE
                        and self._diag_lines < self.DIAG_MAX_LINES
                        and self._diag_near()):
                    diag_before = get_cursor_pos()
                if getattr(self, "_fullscreen_game", False):
                    inj.move_relative_raw(ev.a, ev.b)
                else:
                    inj.move_relative(ev.a, ev.b)
                if diag_before is not None:
                    self._diag_log_inject(ev, diag_before)
                self._soft_edge(ev.a, ev.b)
            elif ev.type == EV_MOUSE_BUTTON:
                down = bool(ev.flags & MB_DOWN)
                # 按键卡死防护: 记录按住的鼠标键 / 释放时移除
                # ★ 0.5.32: 注入 + 记账同一把锁(同 EV_MOUSE_MODS) —— 以前分开做,
                #   _release_stuck_inputs 插在中间 → 释放完后又被注入 down 并记录, 卡键
                if ev.code in (1, 2, 3, 4, 5):
                    with self._down_guard_lock:
                        if down:
                            self._down_buttons[ev.code] = time.monotonic()
                        else:
                            self._down_buttons.pop(ev.code, None)
                        inj.button(ev.code, down)
                else:
                    inj.button(ev.code, down)
            elif ev.type == EV_MOUSE_WHEEL:
                inj.wheel(ev.b)
            elif ev.type == EV_MOUSE_HWHEEL:
                # 倾斜滚轮: delta 语义与垂直相同, 正=向右
                inj.wheel(ev.b, horizontal=True)
            elif ev.type == EV_KEY:
                down = bool(ev.flags & KEY_DOWN)
                # 按键卡死防护: 记录按住的键 / 释放时移除
                # ★ 0.5.32: 注入 + 记账同一把锁(见上 EV_MOUSE_BUTTON 注释)
                with self._down_guard_lock:
                    k = (ev.code, bool(ev.flags & KEY_EXTENDED))
                    if down:
                        self._down_keys[k] = time.monotonic()
                    else:
                        self._down_keys.pop(k, None)
                    inj.key(ev.code, ev.a, down,
                            bool(ev.flags & KEY_EXTENDED))
            self.stats["events_injected"] += 1
        except OSError:
            pass
        except Exception as exc:  # noqa: BLE001
            # ★★★ 必须捕获**所有**异常, 不能只捕 OSError(用户实测的回归):
            #
            #   旧代码只有 `except OSError: pass`。于是任何其它异常
            #   (ValueError / AttributeError / TypeError ...) 都会一路上抛到
            #   `InputReceiver` 的 `self._on_event(ev)`, 而那里是
            #   `except Exception: pass` —— **静默吞掉, 日志里一个字都没有**。
            #   表现就是"键盘完全无输入, 且没有任何错误线索", 极难排查。
            #
            #   现在: 捕获所有异常 + 计数 + 首次打印详情(类型与消息),
            #   这样用户报问题时有据可查, 而且单个事件失败不会让整条
            #   通路静默停摆。
            n = self.stats.get("event_inject_errors", 0) + 1
            self.stats["event_inject_errors"] = n
            if n <= 5:
                print(f"[agent] !! 注入事件失败(第 {n} 次) "
                      f"type=0x{ev.type:02X} code=0x{ev.code:02X} "
                      f"a=0x{ev.a:02X}: {type(exc).__name__}: {exc}",
                      flush=True)

    def _release_stuck_inputs(self, reason: str) -> None:
        """把所有仍按住的键/鼠标键注入 up(按键卡死防护的补发动作)。

        照搬 Deskflow: updateKeysCB 周期对比按键状态补发 release,
        leave() 时对 m_primaryKeyDownList 逐键 fakeLocalKey 释放。
        注入 key-up/button-up 是幂等的: 本来就没按住也无害。
        """
        with self._down_guard_lock:
            keys = list(self._down_keys.keys())
            buttons = list(self._down_buttons.keys())
            self._down_keys.clear()
            self._down_buttons.clear()
            self._snapshot_mods.clear()     # ★ 0.5.31: 别名表也要清, 否则状态不一致
        if not keys and not buttons:
            return
        try:
            for vk, extended in keys:
                # 扫描码对 key-up 注入无关紧要(Windows 按 vk 匹配),
                # 但给 0 不如照常给 extended 标志稳妥。
                InputInjector.key(vk, 0, False, extended)
            for code in buttons:
                InputInjector.button(code, False)
        except OSError:
            pass
        print(f"[agent] 释放残留按键 ({reason}): "
              f"键={len(keys)} 鼠标键={len(buttons)}", flush=True)

    def _release_held_mouse_buttons(self, reason: str) -> None:
        """★ 0.5.31: 交还控制权时把仍记为按下的鼠标键补发 up —— 服务端 set_relay(False)
        只对键盘补 KEY_UP, 鼠标键没有; 回程后物理 button-up 被门槛丢弃, '_down_buttons'
        残留 → 副机该键一直按下(拖拽/选中异常)直到重连。"""
        with self._down_guard_lock:
            buttons = list(self._down_buttons.keys())
            if not buttons:
                return
            self._down_buttons.clear()
        try:
            for code in buttons:
                InputInjector.button(code, False)
        except OSError:
            pass
        print(f"[agent] 交还控制权, 释放残留鼠标键 ({reason}): {buttons}",
              flush=True)

    def _release_snapshot_mods(self, reason: str) -> None:
        """★ 0.5.32: 交还控制权时松开快照按下的修饰键 —— 在主机按住 Shift 跨入后再
        回主机松开, 此时 relay 已关、物理 key-up 不再转发, 副机的 Shift/Ctrl 会卡住
        直到下一次快照/重连。"""
        with self._down_guard_lock:
            mods = sorted(self._snapshot_mods)
            self._snapshot_mods.clear()
            for vk in mods:
                self._down_keys.pop((vk, False), None)
        if not mods:
            return
        try:
            for vk in mods:
                InputInjector.key(vk, 0, False)
        except OSError:
            pass
        print(f"[agent] 交还控制权, 释放快照修饰键 ({reason}): {mods}", flush=True)

    def _diag_near(self) -> bool:
        """光标是否在回传边附近(诊断只在附近才记录, 避免刷爆日志)。"""
        e = self._return_edge
        if e is None:
            return False
        x, y = get_cursor_pos()
        r = e.self_rect
        if e.side == "left":
            return x - r.left <= 160
        if e.side == "right":
            return r.right - 1 - x <= 160
        if e.side == "top":
            return y - r.top <= 160
        return r.bottom - 1 - y <= 160

    def _diag_log_inject(self, ev, before) -> None:
        """诊断: 记录**注入前后光标实际在哪**(只记日志, 不做注入)。

        ★ 调用方必须已经完成注入 —— 本函数**永远不碰光标**, 它挂在输入
        热路径上, 一旦在这里做条件分支就会改变行为(上一版就是这么把整个
        副机的鼠标卡死的: 行数用满后连注入一起跳过)。
        """
        if self._diag_lines >= self.DIAG_MAX_LINES:
            return
        now = time.monotonic()
        if now - self._diag_edge_last < 0.004:      # 最多 250 行/秒
            return
        self._diag_edge_last = now
        self._diag_lines += 1
        after = get_cursor_pos()
        print(f"[agent][edge] inj dx={ev.a} dy={ev.b} "
              f"({before[0]},{before[1]}) -> ({after[0]},{after[1]})",
              flush=True)
        if self._diag_lines >= self.DIAG_MAX_LINES:
            print("[agent][edge] !! 诊断行数已满, 停止记录(注入不受影响)",
                  flush=True)

    def _diag_edge(self, tag: str, x: int, y: int, ev, acc: int = 0) -> None:
        """COM_BRIDGE_DIAG_EDGE 时的现场取证输出(节流 20Hz)。

        只在回传边附近逐事件打印, 用来还原"指针到底是被什么顶到边上的":
        dx 小而成串 = 手在慢慢漂 / 管道在滞后; dx 大 = 用户在故意推。
        """
        if self._diag_lines >= self.DIAG_MAX_LINES:
            return
        now = time.monotonic()
        if now - self._diag_edge_last < 0.05:
            return
        self._diag_edge_last = now
        self._diag_lines += 1
        side = self._return_edge.side if self._return_edge else "?"
        print(f"[agent][edge] {tag} 边={side} 光标=({x},{y}) "
              f"dx={ev.a} dy={ev.b}", flush=True)

    def _is_toward_host(self, dx: int, dy: int) -> bool:
        """位移是否指向主电脑(即副电脑上的"回程方向")。"""
        side = self._return_edge.side if self._return_edge else None
        if side == "left":
            return dx < 0
        if side == "right":
            return dx > 0
        if side == "top":
            return dy < 0
        if side == "bottom":
            return dy > 0
        return False

    def _at_return_edge(self, x: int, y: int, dx: int, dy: int) -> bool:
        """光标是否已贴着朝向主电脑的那条边, 且仍在朝主电脑方向移动。

        直接复用 EdgeDetector 的抵边几何, 避免两处各写一遍边界条件 ——
        之前这里用 `mon.right - x > h` 判定, 与 EdgeDetector 修复前的
        `x >= right` 是同一类错误(拿光标到不了的坐标当边界)。

        ⚠ 顺序: **先判方向, 再喂 EdgeDetector**。update() 会修改内部
        状态(置 _outside); 若先 update 再判方向, 那么"贴着边但朝屏内
        移动"的事件也会把状态污染成"已抵边", 下一个事件就会被误判为
        "要回主电脑"而把控制权交出去 —— 表现为光标在边界反复跳回主电脑。
        """
        if self._return_edge is None:
            return False
        # 先判方向: 不朝主电脑方向移动就谈不上"回传"
        back_side = self._return_edge.side
        toward_host = (
            (back_side == "left" and dx < 0)
            or (back_side == "right" and dx > 0)
            or (back_side == "top" and dy < 0)
            or (back_side == "bottom" and dy > 0)
        )
        if not toward_host:
            self._return_edge.reset()
            return False
        # 方向正确, 再看是否确实贴在那条边上
        return self._return_edge.update(x, y)

    def _soft_edge(self, dx: int, dy: int) -> None:
        """软边(0.5.5): 光标被系统钳在显示器边界、切向进了「没有相邻屏」
        的区段时, 把它滑进相邻屏(切向夹进相邻屏范围)。

        副机双屏实测: 1920x1080 @(0,0) + 2560x1600 @(1920,-290)。2K 屏
        顶部 290px / 底部 230px 左侧没有屏, Windows 把光标钳在 x=1920
        —— 用户报「2K 屏靠上/靠下回不去主屏」。每注入完一条位移后检查
        一次: 若光标正贴在某显示器边界且切向超出相邻屏范围, 就把 y 夹
        进相邻屏再落到贴边内侧(见 input.soft_edge_target)。
        """
        try:
            from .input import soft_edge_target
            x, y = get_cursor_pos()
            t = soft_edge_target(x, y, dx, dy)
            if t is not None:
                InputInjector.move_absolute(t[0], t[1])
                self.stats["soft_edges"] = self.stats.get("soft_edges", 0) + 1
                print(f"[agent] 软边 -> ({t[0]},{t[1]}) "
                      f"(原 ({x},{y}) dx={dx} dy={dy})", flush=True)
        except Exception:  # noqa: BLE001
            pass

    # -- 输入回传 ------------------------------------------------------

    def _on_host_heartbeat(self, addr) -> None:
        """收到主电脑心跳: 把回传目标切到它实际使用的地址。

        动机与主电脑侧相同(见 Server._on_peer_heartbeat): 双方任一端位于
        NAT 之后时, 配置里填的地址未必是可达的回程地址; 而"主动发来的包"
        其源地址一定是通的, 用它最可靠。
        """
        host = addr[0] if addr else None
        port = int(addr[1]) if (addr and len(addr) > 1) else None
        if not host or self._input_tx is None:
            return
        cur = self._input_tx.addr
        if port is None:
            port = cur[1]
        if cur[0] == host and cur[1] == port:
            return
        old = cur
        # ★ 0.5.27: 必须连端口一起用 —— 对端在 NAT 后时心跳源端口是映射端口,
        #   继续往旧端口发会被 NAT 丢掉(server 侧早已这样)
        self._input_tx.set_addr(host, port)
        print(f"[agent] 由主电脑心跳学到地址 {host}:{port} (原 {old}) "
              f"-> 切换回传目标", flush=True)

    def _on_server_side(self, side: str) -> None:
        """主电脑下发方位: 记录并按其重建回传边。

        这是**消除方位配置困惑**的关键: 副机不必再猜"主电脑在我哪一侧",
        直接用主电脑的权威值取对侧作为回传边。
        若回传边已经建好(心跳晚于 start_return 到达), 这里就地重建。
        """
        self._server_side = side
        if self._return_edge is None:
            return          # _start_return 会用到它
        back_side = return_edge_side(side)
        if self._return_edge.side == back_side:
            return
        from .input import EdgeDetector, ScreenRect, virtual_desktop
        # 同 _start_return: 基准用整个虚拟桌面, 且 confirm_frames=1 保证跟手
        self._return_edge = EdgeDetector(
            self_rect=virtual_desktop(), peer_rect=ScreenRect(0, 0, 0, 0),
            side=back_side, confirm_frames=1,
        )
        print(f"[agent] 按主电脑下发的方位 {side} 重建回传边 -> {back_side}",
              flush=True)

    def _start_punch_heartbeat(self) -> None:
        """从输入接收 socket 周期性向主电脑发心跳, 维持 NAT 映射。

        见 start() 里 4c 的说明: 必须用接收输入的同一个 socket, 否则
        NAT 映射的端口与我们的接收端口不一致, 打洞无效。
        目标为主电脑的 INPUT_PORT; 若已从主电脑心跳学到别的端口则用学到的。
        """
        if self._input_rx is None:
            return

        def _loop() -> None:
            while not self._stop.is_set():
                target = None
                if self._input_tx is not None:
                    target = self._input_tx.addr          # 学了就用学到的
                elif self.server_host:
                    target = (self.server_host, INPUT_PORT)
                if target and self._input_rx is not None:
                    self._input_rx.send_heartbeat_to(target)
                self._punch_heartbeats += 1
                if self._stop.wait(self.HEARTBEAT_INTERVAL_S):
                    break

        t = threading.Thread(target=_loop, daemon=True,
                             name="AgentPunchHeartbeat")
        t.start()
        self._threads.append(t)
        self._start_stuck_key_watchdog()

    def _start_stuck_key_watchdog(self) -> None:
        """主电脑心跳超时 -> 释放残留按键(按键卡死防护第二时机)。

        主电脑每 1s 发一次心跳(server 侧 _start_rx_heartbeat)。若连续
        STUCK_KEY_AFTER_S 秒收不到, 说明对端疑似失联 —— 之前转发来的
        down 事件对应的 up 可能永远来不了, 主动释放(照搬 Deskflow
        updateKeysCB 的"对活动 client 补发 key release"精神)。
        有 down 状态需要兜底时才值得看; 平时仅轻量检查时间戳。
        """
        def _loop() -> None:
            while not self._stop.is_set():
                if self._stop.wait(1.0):
                    break
                if not (self._down_keys or self._down_buttons):
                    continue
                rx = self._input_rx
                last = rx.last_heartbeat_mono if rx is not None else None
                if last is None:
                    continue    # 从未收到过心跳(单机自测), 不判失联
                if time.monotonic() - last > self.STUCK_KEY_AFTER_S:
                    self._release_stuck_inputs("主电脑心跳超时")

        t = threading.Thread(target=_loop, daemon=True,
                             name="StuckKeyWatchdog")
        t.start()
        self._threads.append(t)

    def _start_return(self, server_host: str) -> None:
        """监听本机输入, 在光标从副电脑拖回主电脑时把事件发给主电脑。

        ★ side 的来源(这里曾经极易配错):
          side 的语义是"**副电脑位于主电脑的哪一侧**", 与副机自己的方位无关。
          主电脑从它的配置得知并随 CAPS 下发(见 _serve 的 SERVER_CAPS),
          副机**优先采用**它 —— 用户只需在主电脑上配一次, 副机不再需要
          猜测, 也就不会出现"两台填同一个值才能用"的困惑。

          此前副机用自己配的 side 取对侧作为回传边:
            主机 right(副机在右) + 副机填 left
            -> 副机认为"主电脑在我右边", 回传边算成 right;
               而物理上主电脑在副机左边 => 回传边完全搞反。
               后果: 主机向右推(dx>0)时副机判为"用户要回主机", 立刻把事件
               原样退回, **光标根本进不去副机**(用户实测报告)。
          若用户两台都填 right 则恰好正确 —— 于是表现为"必须填相同值",
          这正是把"配置项语义不清"误当成"必须同值"的根源。
        """
        from .input import (EdgeDetector, RawInputListener, ScreenRect,
                            return_edge_side, virtual_desktop)

        # ★ 边界基准必须是**整个虚拟桌面**, 不是单块显示器。
        #   副机有两块屏时, `_main_monitor()` 只返回面积最大的那一块,
        #   回传边会被算在**那块屏的边缘**(例如右屏的左边缘 x=1920),
        #   而整台机器的最左边缘是 x=0。后果(用户实测):
        #   "在右屏上往左移动一点就被拽回主机" —— 因为一越过 1920 就被
        #   判定为"已到回传边"。
        #   Deskflow 用的是计算机的完整 shape(所有显示器合并),
        #   这里照搬: virtual_desktop()。
        desktop = virtual_desktop()
        # 优先用主电脑下发的 side; 没有(旧版主机)才用本机配置
        effective_side = self._server_side or self.side
        if self._server_side and self._server_side != self.side:
            print(f"[agent] 采用主电脑下发的方位 {self._server_side} "
                  f"(本机配置为 {self.side})", flush=True)
        back_side = return_edge_side(effective_side)
        # ★ confirm_frames=1: 回传要**跟手**。
        #   抵边几何本身已经精确(光标真的贴在最外一列/行), 再要求连续两帧
        #   只是增加延迟。用户常常是"甩一下鼠标到边缘就停手" —— 若需要两帧
        #   而他只产生了一个事件, 就得再动一下才能回传, 手感很别扭。
        #   主电脑侧的进入判定仍保留 confirm_frames=2(那里误触发的代价是
        #   光标意外跳到副机, 更烦人), 两侧策略按各自代价取舍。
        self._return_edge = EdgeDetector(
            self_rect=desktop, peer_rect=ScreenRect(0, 0, 0, 0),
            side=back_side, confirm_frames=1,
        )
        self._input_tx = InputSender(server_host)
        # ★ 回传也必须借用**输入接收端的 socket**: 我们把事件发回主电脑时,
        #   源端口要等于主电脑当初发包的目标端口(24801), 否则主电脑侧的
        #   NAT/conntrack 不认(与主电脑转发输入是同一个道理)。
        if self._input_rx is not None:
            self._input_tx.use_socket(self._input_rx._sock, self._input_rx)
        # ★★★ register_keyboard=False: 与 server 侧同一个根因修复。
        #   副机也用 CursorHider 隐藏光标(hide_on_motion=True), 而
        #   「hider 持前台 + 键盘 RawInput」会让本进程的低级键盘钩子收不到键。
        #   副机的回程判定只需要**鼠标** RawInput, 键盘事件由主电脑转发注入,
        #   不需要键盘 RawInput。
        #   实测依据见 RawInputListener.register_keyboard 的长注释。
        self._return_listener_obj = RawInputListener(
            on_event=self._on_return_event, register_keyboard=False)
        self._return_listener_obj.start()
        if not self._return_listener_obj.wait_ready():
            print("[agent] 输入回传监听启动失败", flush=True)
            return
        self._return_listener = "enabled"
        # ★ 打印 DPI 感知模式: 副机若是高 DPI 屏(2560x1600 常见 150%/200%),
        #   进程 DPI-unaware 会让坐标被系统虚拟化, 进入方位随之偏移。
        from .input import dpi_awareness
        print(
            f"[agent] 输入回传已启用: 本机桌面 {desktop}; 回传边={back_side}\n"
            f"        DPI 感知={dpi_awareness()} (应为 per-monitor)",
            flush=True,
        )

    def _on_return_event(self, ev) -> None:
        """本机物理键鼠(若有)把光标拖到对侧边界时, 把事件发回主电脑。

        常见部署里键鼠只接在主电脑上, 本机收到的鼠标事件全是主电脑注入的
        SendInput 合成事件, 已被 RawInputListener 的合成事件过滤器(标记 +
        hDevice)排除, 所以这条路径平时不触发; 只有副电脑也接了键鼠才生效。

        ⚠ 退出判定同样必须"先判方向, 再看坐标": 若先用 update() 再看坐标,
        本机光标被钳在边界时 update() 会一直返回 True, 回传永不停止 ——
        表现为用户在副电脑上怎么拉都回不去(或反复跳回)。
        """
        if self._return_edge is None or self._input_tx is None:
            return
        # ★ 只处理鼠标事件。这条路径是"副机自己接了物理键鼠、把光标拖到
        #   回传边"的手势通道; 键盘不经它转发(理由见下方 send 处的注释)。
        if not ev.is_mouse:
            return
        # ★★★ 控制权已经在主电脑手上时, **本机指针的任何移动都不许往主机送**
        #   (2026-10-22 真机实测的根因, 用户原话: "慢移真的不动, 拉一下才动"):
        #
        #   交回控制权之后, 本机光标就停在回传边上(它本来就是顶到墙才回传的),
        #   而 `_return_edge.is_outside` 也一直保持 True(要等下一次 EV_MOUSE_PLACE
        #   才复位)。于是**本机指针在自己的桌面上一动** —— 哪怕只是触摸板/无线
        #   接收器的零点漂移 —— 只要方向朝主机, 就会被当成"用户要把光标拖回主机"
        #   而转发出去。主电脑收到后做 `move_relative`, 也就是**注入到它自己的
        #   光标上**, 与用户手上的物理鼠标正面对抗:
        #
        #     用户慢慢往副机里推(+1px/事件) ←→ 本机漂移持续把主机光标往左拽
        #
        #   净效果是主机光标几乎不动 —— 实测 2026-10-22 17:39, 主机光标复位到
        #   (1907,518) 之后, 用户慢推了 **56 秒**才越过 12px 的边界; 而"用力拉"
        #   一次给出 +96px, 漂移拽不过它, 于是"拉一下才动"。
        #
        #   本机指针该管的是它自己(移动本机光标, 由 hide_on_motion 恢复可见),
        #   不该去驱动主电脑的光标 —— 控制权在谁手里, 输入就归谁。
        if self._host_has_control:
            self._local_drift_dropped += 1
            now = time.monotonic()
            if now - self._local_drift_log >= 1.0:
                self._local_drift_log = now
                print(f"[agent] 忽略本机指针移动 {self._local_drift_dropped} 次"
                      f"(控制权在主电脑, 不能让本机漂移驱动主机光标)"
                      f" 最近 dx={ev.a} dy={ev.b}", flush=True)
            return
        if ev.type != EV_MOUSE_MOVE_REL and not self._return_edge.is_outside:
            # ★ 0.5.31: 只有位移才谈"拖到边界" —— 本机接物理鼠标时光标贴边的点击/
            #   滚轮(未穿越)不能调 _return_edge.update() 误判成回传
            return
        side = self._return_edge.side
        if ev.type == EV_MOUSE_MOVE_REL:
            toward_host = (
                (side == "left" and ev.a < 0)
                or (side == "right" and ev.a > 0)
                or (side == "top" and ev.b < 0)
                or (side == "bottom" and ev.b > 0)
            )
            if not toward_host:
                # 往回拉(离主电脑远去): 立刻停止回传, 控制权留在本机
                if self._return_edge.is_outside:
                    self._return_edge.reset()
                    print("[agent] 光标已回到本机 -> 停止回传", flush=True)
                return

        x, y = get_cursor_pos()
        if not self._return_edge.is_outside:
            if not self._return_edge.update(x, y):
                return
            # ★★ BUG3②: 越过回传边的**那一刻**把方位报给主电脑(只发一次,
            #   在状态翻转处)。之后每个事件都只转发位移, 不重复发方位 ——
            #   否则主机会被反复绝对定位, 反而钉死在同一个切向坐标上。
            self._send_return_place(x, y)
            # ★ 0.5.29: 本地返回路径也置位(之前只有 UDP 路径置) —— 否则回程后
            #   本地指针漂移仍会驱动主机光标(正是 1641 行注释描述的"对拉")
            self._host_has_control = True
            self._returned = True
            self._returned_mono = time.monotonic()
            self._release_held_mouse_buttons("本地拖回")
            self._release_snapshot_mods("本地拖回")
            print("[agent] 光标拖回主电脑 -> 回传输入", flush=True)
        # 主电脑的光标已被它自己的钩子冻住(不再随物理鼠标移动), 收到这里的
        # 相对移动后会自然往屏内推; 在本机做绝对定位既无必要也会干扰本机
        # 光标位置(它应该停在边界上, 作为下次进入的入口)。
        #
        # ★ 只回传**鼠标位移**(即"拖到边界"这个手势本身)。
        #   绝不能在这里回传键盘/按键: 本机没有钩子, 物理按键会**同时**
        #   落到本机焦点应用(本机没吞)和主电脑(这里又发一份) —— 表现为
        #   在副机打字时主机也跟着收到一遍, 或两边各打一半, 极易误判为
        #   "键盘错乱"。控制权在谁手里, 键盘就归谁: 主机侧的键盘转移由
        #   主机的钩子+转发完成(见 Server._on_input_event)。
        self._input_tx.send(ev)
        self.stats["events_returned"] = self.stats.get("events_returned", 0) + 1

    def _send_return_place(self, x: int, y: int) -> None:
        """把"从副机哪一点回去"的比例发给主电脑(见调用处的 BUG3② 说明)。

        与去程 EV_MOUSE_PLACE 完全对称: 那边由主机算 `position_fraction`,
        这边由副机算。比例沿**回传边**的切向 —— 副机的回传边与主机的
        跨越边是同一根轴(见 return_edge_side), 所以主机拿到后直接
        `fraction_to_pixel(f, self.side)` 就能还原到自己的桌面坐标。
        """
        if self._return_edge is None or self._input_tx is None:
            return
        try:
            f = position_fraction(x, y, self._return_edge.side)
            frac_q = int(round(min(max(f, 0.0), 1.0) * 65535))
            self._input_tx.send(InputEvent(EV_MOUSE_RETURN, 0, 0,
                                           frac_q, 0, now_us()))
            print(f"[agent] 回程方位 -> f={f:.3f} "
                  f"(xy=({x},{y}) 边={self._return_edge.side})", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[agent] 发送回程方位失败: {exc}", flush=True)

    # -- 剪贴板跨屏同步(参考 Deskflow, 与 server 侧对称) ----------------

    def _ensure_clipboard(self, host: str) -> None:
        """启动剪贴板双向同步(幂等)。设计与 server 侧完全一致。

        ★ Deskflow 要点:
          * 只同步 Text(UTF-8/LF) / HTML / Bitmap(BMP) 三种规范化格式;
          * 序列号检测变化, 不轮询内容;
          * 分块传输(按 MTU 切 1000 字节);
          * 防回环: 自己写进去的不能再发出去。
        """
        from .clipboard_sync import ClipboardSync
        from .clip_transfer import ClipInbox, ClipOutbox, set_peer_host
        set_peer_host(host)          # 粘贴拉取时连对端的 CLIPBOARD_PORT

        if self._clip_rx is None:
            try:
                inbox = ClipInbox(on_payload=self._on_clipboard_recv)
                inbox.bind_now()
                inbox.start()
                self._clip_rx = inbox
                print(f"[agent] 剪贴板接收已启动(TCP 端口 {inbox.port})",
                      flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[agent] 剪贴板接收启动失败: {exc}", flush=True)
                self._clip_rx = None

        if self._clip_tx is None or \
                getattr(self._clip_tx, "host", None) != host:
            try:
                if self._clip_tx is not None:
                    self._clip_tx.stop()
                self._clip_tx = ClipOutbox(host)
                self._clip_tx.start()
            except Exception as exc:  # noqa: BLE001
                print(f"[agent] 剪贴板发送初始化失败: {exc}", flush=True)
                self._clip_tx = None

        if self._clip_sync is None and self._clip_tx is not None:
            try:
                self._clip_sync = ClipboardSync(self._on_local_copy,
                                                on_files=self._on_local_files)
                self._clip_sync.start()
                print("[agent] 剪贴板同步已启用(双向, 含图片/文件)", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[agent] 剪贴板同步启动失败: {exc}", flush=True)
                self._clip_sync = None

    def _on_local_copy(self, blob: bytes) -> None:
        """本机复制了文本/图片 -> 放进串行发送队列(TCP)。"""
        tx = self._clip_tx
        if tx is not None:
            tx.put(blob)

    def _on_local_files(self, blob: bytes, entries: list) -> None:
        """本机复制了文件/文件夹 -> 只发清单(0.5.16 粘贴才传); 文件等对端来拉。"""
        tx = self._clip_tx
        if tx is not None:
            tx.put(blob)

    def _on_clipboard_recv(self, payload: dict) -> None:
        """收到主机的剪贴板 -> 写进本机(写前登记自写标记防回环)。"""
        from . import clipboard as cb
        if not payload:
            return
        ok = cb.apply(payload, timeout_s=1.5)   # ★ 0.5.31: 接收端可能正在 WM_RENDERFORMAT 持锁等拉取(最长 1.2s)
        # ★ 0.5.30: 登记挪到 apply 之后(以前记的是写入前的 seq, 自写兜底失效)
        if ok and self._clip_sync is not None:
            try:
                self._clip_sync.note_self_write()
            except Exception:  # noqa: BLE001
                pass
        self.stats["clip_received"] = self.stats.get("clip_received", 0) + 1
        if ok:
            # 这一行是"本机剪贴板真的写进去了"的唯一凭证 —— 用户报
            # "图片不能粘贴"时, 先看有没有它: 没有 = 没写进本机剪贴板;
            # 有 = 写进去了, 问题在目标程序支不支持 CF_DIB。
            print(f"[agent] 剪贴板已写入本机: {cb.describe(payload)}", flush=True)
        else:
            self.stats["clip_apply_failed"] = \
                self.stats.get("clip_apply_failed", 0) + 1
            print(f"[agent] !! 写剪贴板失败(被别的程序占用?): "
                  f"{cb.describe(payload)}", flush=True)

    def _mute_local(self) -> None:
        try:
            from comtypes import CLSCTX_ALL, CoInitialize
            from pycaw.api.endpointvolume import IAudioEndpointVolume
            from pycaw.utils import AudioUtilities

            CoInitialize()
            dev = AudioUtilities.GetSpeakers()
            vol = dev._dev.Activate(
                IAudioEndpointVolume._iid_, CLSCTX_ALL, None
            ).QueryInterface(IAudioEndpointVolume)
            vol.SetMute(1, None)
            self._muted = True            # ★ 0.5.27: 只有真的静过音, stop() 才取消静音
            print("[agent] 本机扬声器已静音(用户已接受)", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[agent] 本机静音失败: {exc}", flush=True)

    def unmute_local(self) -> None:
        try:
            from comtypes import CLSCTX_ALL, CoInitialize
            from pycaw.api.endpointvolume import IAudioEndpointVolume
            from pycaw.utils import AudioUtilities

            CoInitialize()
            dev = AudioUtilities.GetSpeakers()
            vol = dev._dev.Activate(
                IAudioEndpointVolume._iid_, CLSCTX_ALL, None
            ).QueryInterface(IAudioEndpointVolume)
            vol.SetMute(0, None)
            self._muted = False
            print("[agent] 本机扬声器已取消静音", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[agent] 取消静音失败: {exc}", flush=True)

    def stop(self) -> None:
        # ★ 0.5.32: 不能"一次性 done 就直接 return" —— _abort_if_stopped() 只在
        #   _stop 已置位时才调 self.stop(), 那样清理成了死代码(start() 后段新建的
        #   端口/hider/静音全泄漏)。改为: 锁串行化, 每次调用都跑完整的幂等 teardown
        with self._stop_once_lock:
            self._stop.set()
            self._lat_stop.set()
            # ★ 0.5.30: 先停输入接收再 join/释放残留键 —— 否则 join(最多 2s/线程)期间
            #   InputReceiver 仍在注入主机转发来的事件, 且滞后交付的 down 会出现在
            #   _release_stuck_inputs 之后 → 退出后副机按键卡住
            if self._input_rx is not None:
                try:
                    self._input_rx.stop()
                    self._input_rx.join(timeout=1.0)   # ★ 0.5.31: 等它线程真退出(见下)
                except Exception:  # noqa: BLE001
                    pass
            disable_high_res_timer()
            for t in self._threads:
                t.join(timeout=2.0)
            if self._return_listener_obj is not None:
                # ★ 幂等: 取消一次"还在等主电脑"的启动时, GUI 会先 stop() 一次,
                #   而 start() 的异常清理再 stop() 一次 —— 重复 stop 不能抛。
                try:
                    self._return_listener_obj.stop()
                except Exception:  # noqa: BLE001
                    pass
                self._return_listener_obj = None
            # ★ 退出前释放残留按键: 进程一退, 副机上再没有人为这些键发 up。
            self._release_stuck_inputs("退出")
            # ★ 必须在销毁 hider 窗口之前恢复光标(停止时若光标仍隐藏,
            #   用户会面对一个没有光标的桌面)
            if self._hider is not None:
                self._hider.show()
                self._hider.stop()
                self._hider = None
            # 剪贴板资源先停监听器(否则它还在读剪贴板), 再关收发
            if self._clip_sync is not None:
                try:
                    self._clip_sync.stop()
                except Exception:  # noqa: BLE001
                    pass
                self._clip_sync = None
            for obj in (self._input_rx, self._audio_tx, self._control,
                        self._input_tx, self._clip_rx, self._clip_tx):
                if obj is not None:
                    obj.stop() if hasattr(obj, "stop") else obj.close()
            self._clip_rx = None
            self._clip_tx = None
            if self._cap is not None:
                self._cap.stop()
            if getattr(self, "_muted", False):
                # ★ 0.5.27: 只在真静过音时恢复 —— 以前只要 mute_local 配置为真就
                #   无条件 unmute, 启动等待期间取消会把用户自己手动的静音解掉
                self.unmute_local()
            print(
                f"[agent] 停止: sent={self.stats['frames_sent']} 帧 "
                f"{self.stats['bytes_sent']} 字节, injected={self.stats['events_injected']} "
                f"事件, 回传={self.stats.get('events_returned', 0)} 事件",
                flush=True,
            )
