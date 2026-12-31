# Com Bridge 技术文档

实现细节、设计取舍与踩坑记录。面向二次开发与排障。

以下为实现细节与踩坑记录，供二次开发与排障参考。

## 架构

```
┌──────────────────┐  键鼠事件(TCP)   ┌──────────────────┐
│   主电脑 server   │ ───────────────▶ │   副电脑 agent    │
│                  │                  │                  │
│  RawInput 捕获    │  音频(UDP 48k)   │  WASAPI loopback │
│  越界判定/hysteresis│ ◀─────────────── │  本地静音        │
│  渲染 peer 音频    │                  │                  │
└──────────────────┘                  └──────────────────┘
```

两条独立链路, 各自可单独使用:

* **输入(主 → 副)**: 主电脑用 Raw Input(带 `RIDEV_INPUTSINK` 的消息窗口)捕获全局键鼠, 按显示器几何判定光标越界(带 2 帧确认 + 8px 迟滞), 越界后把事件 UDP 发给副电脑, 副电脑用 `SendInput` 注入。光标拖回时副电脑把事件回传, 主电脑把自己被钳在边界的光标往屏内推。
* **音频(副 → 主)**: 副电脑以 WASAPI shared loopback 抓整机输出 → 20ms 分包, 按**主机时钟域**打时间戳 → UDP → 主电脑按时间戳放入抖动缓冲(目标 60ms), 以渲染端点格式对齐、微重采样抵消晶振偏差, 写入自己的默认输出端点。主电脑**不做**本机音频的软件混音(Windows 在端点混音器里完成), 因此本机声音零额外延迟且无反馈回路。

## 发布包与 GUI 细节

`dist/` 目录是一个可直接分发的包, 拷到两台机器即可运行, 目标机无需安装 Python。
发布包里**只有一个可执行文件**:

| 双击 | 说明 |
|---|---|
| `com-bridge-gui.exe` | 图形界面: 选角色/配置/启动停止/托盘/实时状态/日志 |

GUI 窗口里有角色选择(主电脑/副电脑)、屏幕方位、主电脑 IP、延迟目标、启动/停止按钮;
实时状态在独立次级窗口里(顶栏「状态」打开),运行日志在托盘右键菜单「查看日志」打开
(2026-10-21 按用户要求,顶栏只保留图标与名称,日志入口移到托盘)。
关窗口只隐藏到托盘, 托盘右键"退出"才彻底关闭。

方位(`side`)默认 `right`, 若副电脑在主电脑屏幕的其它方向, 在 GUI 里选择。**两边的 side 必须一致**。

界面是 v6 设计(0.4.0, 2026-10-21 重做): **两套配色**——深色(炭黑底 + 悬浮卡片 + 蓝强调)
与浅色(浅灰蓝底 + 白卡片 + 靛蓝强调),布局与尺寸完全一致。顶栏「深色/浅色」按钮
可即时切换并记住选择;首次运行默认 `auto`,跟随 Windows 的「应用深色模式」设置。

视觉语言:卡片圆角 16 + 1px 极淡描边 + 高斯阴影;每行设置带图标徽章;选项卡是分段
控件;主按钮为渐变 + 下方光晕。所有圆角/渐变/阴影均由 `ui_render` 以 4x 超采样渲染,
文字则在**降采样之后**按最终分辨率绘制(否则细笔画会被平均掉、整屏发虚——踩过)。

注意: exe 未签名, 首次运行可能触发 SmartScreen 提示("更多信息 → 仍要运行"); 如需控制 UAC 提权窗口, 以管理员身份运行。

## 从源码运行

依赖: Python 3.10+、`comtypes`、`pycaw`、`numpy`(见 `pyproject.toml`), 两台均为 Windows 10 1809+。

```powershell
pip install -e .
python -m com_bridge.cli gui                 # 图形界面
python -m com_bridge.cli server --side right    # 主电脑(CLI)
python -m com_bridge.cli agent --side right     # 副电脑(CLI)
```

启动后副电脑扬声器会被自动静音(避免与主电脑的声音形成时间差叠加); `--keep-audio` 可关闭。

退出: 两边都 `Ctrl+C`, 副电脑会自动解除静音。

> 命令行子命令(`server` / `agent` / `selfcheck` / `monitors` / `loopback`)
> 只在**源码运行**时可用: `python -m com_bridge.cli selfcheck`。
> 发布包不再包含 console 版 exe(早期版本的 `com-bridge.exe` 与
> `server.bat`/`agent.bat`/`selfcheck.bat`/`gui.bat` 均已移除)。

## 端口与防火墙

| 端口 | 协议 | 用途 |
|---|---|---|
| 24800/UDP | 广播 | 服务发现信标 |
| 24802/TCP | 控制 | 对时(NTP 四时间戳)、能力协商 |
| 4010/UDP | 音频 | PCM 帧 |
| 24801/UDP | 输入 | 键鼠事件(双向) |

两台机器都需在防火墙放行以上端口(专用网络)。

## 自环测试(单机)

```powershell
python -m com_bridge.loopback_test --seconds 12 --tone-hz 440
```

同一进程内同时扮演 server 与 agent(连 127.0.0.1), 用 440Hz 合成音代替真实采集, 验证"传输 → 对时 → 对齐 → 渲染"整条链路。`--tone-hz 0` 切换为真实 loopback 采集(单机上会形成回声, 仅用于观察帧统计)。

## 品牌图标(2026-10-21 定稿)

图形是 **「H」**:两根竖直圆角柱 + 一条横杠 = 两台电脑 + 一条连接链路。
几何**只在 `com_bridge/brand.py` 定义一次**,四处共用,避免各自漂移:

| 用途 | 实现 |
|---|---|
| 窗口 / 任务栏 / Alt+Tab | `com_bridge/appicon.py`(base64 内嵌 9 个尺寸) |
| `.exe` 文件图标 | `com-bridge.ico`(16/24/32/48/64/128/256 七档) |
| 托盘 | `tray._make_channel_icon` 走 GDI 逐像素画,叠加黄/绿状态点 |
| 主界面左上角标记 | `ui_render.brand_icon` |

重新生成:`python tools/icons/gen_app_icon.py`(末尾自带形状自检:柱身行须为
「两段」、横杠行须连通两柱,不合格非零退出)。

## 关键设计决策

1. **主电脑不做软件混音**。若把本机 loopback 也采进来混一遍再写回同一块声卡, 会形成"采集混合结果 → 再混 → 再写回"的闭环, 幅度逐圈累加只能靠削波压住, 表现为持续自激失真。本机音频由 Windows 端点混音器与 peer 流自然相加, 本机零额外延迟。
2. **对时用单调时钟, 且 offset = 对端 − 本地**。`time.monotonic()` 在两台机器上纪元不同(各自的开机时刻), 差值可能是数小时; 媒体时间戳必须与对时用同一时钟域。offset 的符号推导见 `com_bridge/clock.py` 模块 docstring 与 `tests/test_clock.py` 的固定向量——写反后单机测试毫无症状, 双机部署才爆炸。
3. **抖动缓冲的到期判定**。`ts` 记录采集时刻, 播出时刻是 `ts + target_ms`; `pop_aligned` 的 horizon 必须往回退 `target_ms`, 否则刚到的包立刻"到期", 缓冲等于不存在。
4. **取出预算严格守恒**。渲染循环按 `max_frames` 预留缓冲空间, `pop_aligned` 若允许整块超出预算, 超出部分会被 `write()` 丢弃——已从队列摘除并计入统计的帧静默消失。块必须切分而不是丢弃。
5. **注入的合成事件必须过滤, 且必须打标记**。`SendInput` 产生的事件同样会投递给 Raw Input 监听者。仅靠 `hDevice == NULL` **不可靠**(绝对移动事件常带非 NULL hDevice), 因此所有注入都带 `dwExtraInfo` 标记(`InputInjector.TAG`), 监听器按标记无条件丢弃。不过滤/过滤不全会造成两机之间的事件回声。
6. **穿越期间绝不注入"钳制"事件**。Windows 本来就会把光标钳在屏幕边缘; `clamp_to_edge` 只把坐标限制在屏幕范围内, 对已在屏内的坐标原样返回, 因此那种注入既无效又只会制造回声事件(表现为光标在边缘被疯狂弹回)。
7. **跨屏状态机的单一判定者**。进入穿越态 = 抵边 + 持续朝外推(只看**位移方向**, 绝不看绝对坐标——坐标会被自身的注入干扰); 退出由副电脑的回程信号决定(光标抵达回传边), 主电脑保留**光标回屏内**与**时间**两重兜底。两端各按自己的计时器抢控制权会造成弹回。
8. **NAT 环境下必须靠心跳打洞, 不能靠 TCP 源地址**。主路由若是虚拟机里的 OpenWrt(实测 `192.168.10.1` 带 Hyper-V MAC `00:15:5D`), 副电脑的连接会被 SNAT, 主电脑从 TCP accept 学到的"源地址"其实是**网关**。此时音频正常(副电脑主动发, NAT 放行)而鼠标完全不动(主电脑主动发, NAT 不转发)——极具迷惑性。因此: agent 在 `CAPS` 里上报 `adv_host`, 并且**双向**周期性发 UDP 心跳, 双方各自从"实际收到的心跳源地址"学习回程地址。
9. **端口限制型 NAT 要求回程包的源端口 == 对端发包的目标端口**。实测症状极有指向性: 心跳(从 24801 发)全部到达, 输入事件(从 InputSender 的临时端口发)全部丢失——两者目标地址完全相同。因此 `InputSender.use_socket()` **借用输入接收端的 socket** 发送; 且 `server.start()` 里 `_start_input()` 必须在 `_start_discovery()` **之前**(否则 agent 连上时接收端还没建好, 借不到 socket)。
10. **跨屏位置控制照搬 Deskflow 的三件套**(参考其 `server/Server.cpp`):
    * **交接时绝对定位**: `switchComputer()` 会调 `enter(x, y, ...)` 把坐标绝对告知目标机。只发相对位移的话, 副机光标从"上次停在哪"开始累积, 进入位置完全不可控(实测副机双屏时光标停在右屏右边缘蹭)。实现: `EV_MOUSE_PLACE` 事件 + 副机 `move_absolute`。
    * **位置传比例而非像素**: `mapToFraction`/`mapToPixel`——主机 50% 高度出去, 副机就在 50% 高度进来, 分辨率不同也成立。实现: `position_fraction`/`fraction_to_pixel`(0..65535 定点承载)。
    * **边界基准 = 整机完整 shape**: 多显示器时 `_main_monitor()`(面积最大的那块)会把回传边算在**某一屏的边缘**(如 x=1920)而非整机最左(x=0)——正是"往左拉一点就回主机"的原因。实现: `virtual_desktop()`。
    * **回传只看位置, 不看时间**: Deskflow 的 `onMouseMoveSecondary` 纯位置判定, 没有"持续拉动 N 秒"的条件。曾有 `RETURN_INTENT_S=0.7s` 的 workaround(因进入位置不可控而用时间猜意图), 副机双屏时用户正常左移 0.7s 就被误拽回主机——绝对定位修好后已整体移除。
11. **方位(side)由主电脑下发**。side 的语义是"副电脑位于主电脑的哪一侧", 副机取对侧作为回传边。让用户在两台机器上各填"对方方位"必然填反(副机填 left 时回传边算反, 主机转发来的每个位移都被判成"要回主机"而原样退回, 光标进不去副机)。现在主电脑把自己的 side 编进反向心跳(4 字节心跳的第 2 字节)下发, 副机自动采用; GUI 上副机角色的方位框禁用。
12. **光标隐藏必须"接管鼠标输入", 光有全屏窗口不够**。hider 窗口(全屏 + `WS_EX_TRANSPARENT` + 窗口类为全透明光标)是必要条件但**不充分**: 实测证明 `ShowCursor` 的可见性计数器和窗口类光标都是**按线程**生效的, 真正说了算的是"正在接收鼠标输入的那个线程"——hider 线程若不接管鼠标输入, 我们在自己线程里 `ShowCursor(FALSE)` 对屏幕毫无影响, 用户看到的正是"主机光标没有隐藏"。Deskflow 为此在 `deskLeave` 里调 `SetActiveWindow`(主机)/`SetCapture`(副机); 本项目统一用 `SetCapture`(不抢前台, 因而不破坏主机键盘焦点, 且 `hide_on_motion` 能收到本机物理移动)。另外 `ShowCursor` 必须**循环调用**直到计数器达标(Deskflow 同款)。实测生产序列: `hide()` 后本线程计数器 `-1`、`GetCursorInfo` 报 `bShowing=False / hCursor=NULL`, 之后持续 50 次绝对定位注入仍保持隐藏; `show()` 后全部复原。
13. **钉住必须钉"交接时的固定点", 且归一化要除以 w-1**。穿越期间主机光标被钉在边缘, 这是"两台鼠标协同一体"的前提。两个真实教训: (a) 归一化写成 `int((v-origin)*65535/w)`(除以 w 且截断)会让每次注入欠一点; (b) 钉住传的是**读回来的当前坐标**, 等于切向(垂直方向)零约束 —— 用户顶墙猛推时手腕自然上旋, 误差逐事件累积, 光标就沿边缘一路爬到角落。用户实测的"主机鼠标沿边缘一路向上, 最终停在右上角"正是两者叠加。正确做法: 照搬 Deskflow 的 `deskMouseMove` 公式 `65535*(v-origin)/(span-1)+0.5`(幂等, 同一目标反复注入落在同一像素), 并像 Deskflow 存 `m_xCenter/m_yCenter` 那样, 在**交接那一刻**定下钉住点后不再读回。
14. **穿越期间必须用低级钩子"吞掉"本机的物理键鼠, 否则点击会落在主机**。这是用户报的"进入副机后鼠标点击还是落位在主机"的根因: `RawInput`(`RIDEV_INPUTSINK`)是**只观察、不消费**的 —— 你在主机按下鼠标, Windows 照样把这次点击送给主机的焦点窗口, 我们只是"顺手复制"一份发出去。Deskflow 靠 `WH_MOUSE_LL`/`WH_KEYBOARD_LL` 的 `return 1` **吞掉**事件(`MSWindowsHook` 的 `kHOOK_RELAY_EVENTS` 模式), 物理点击根本到不了本机。本项目新增 `LowLevelHook`, 其架构经**实测**确认可行:
    * **钩子吞掉事件后 RawInput 仍照常收到它**(实测 `eaten=20` 而 `total 0→20`, 光标纹丝不动证明吞生效)——RawInput 走设备级管线, 与事件是否被系统应用无关。因此架构是"**钩子只负责吞, RawInput 仍是唯一事件来源**": 位移精度最高, 且钩子回调里无需任何耗时工作。
    * 被吞掉的事件**位移数值完整无损**(实测请求 (13,7)/(−9,4)/(21,−6), 读到的就是这三个值)。
    * 一个附带的巨大简化: 位移被吞掉后**主机光标根本不会移动**, 于是"钉住光标"从根上不再需要 —— 顺带消灭了"归一化丢像素""沿边缘爬角落"一整类 bug(`_pin_cursor_to_edge` 仅保留为钩子不可用时的退化路径)。
    * **两条硬约束**: 回调必须极快(低级钩子有约 300ms 超时, 超时会被 Windows **静默摘掉**, 表现为"用着用着点击又落回主机", 极难自查); `WINFUNCTYPE` 回调对象必须**常驻引用**(被 GC 回收就是野指针 → 进程直接崩溃且无 traceback, 实测踩到)。
    * **我们自己注入的事件(带 `InputInjector.TAG`)必须放行**, 否则副机回程输入会被本机钩子吃掉, 用户被困副机; `Caps/Num/Scroll` 三键即使在 relay 模式也放行, 以保持本机指示灯同步(Deskflow 同款)。所有退出路径(回程信号/时间兜底/`stop()`)都必须**先关 relay** —— 否则用户面对一台"键鼠全无响应"的电脑。
15. **穿越期间键盘必须跟着走, 且不能用 RawInput 单条件过滤**。旧代码写的是 `if ev.is_mouse:`, 把键盘整个丢掉了 —— 用户在副机上打不了字。控制权在谁手里、键盘就归谁: 主机侧靠钩子吞掉物理键盘并转发(副机 `SendInput` 注入), 主机**不**在本机注入键盘(否则两边同时收到按键)。副机侧的 `_on_return_event` 也**只回传鼠标位移**(那是"拖到边界"的手势本身): 副机没有钩子, 若在那里回传键盘, 物理按键会同时落到副机焦点应用和主电脑, 表现为"两边各打一半"。
16. **注入相对位移必须临时禁用指针加速**。Windows 对**注入的**相对位移同样应用加速曲线 —— 实测请求 (40,25)×5 实际走 (457,285), 放大 **2.29 倍**。后果: 副机鼠标手感与主机完全不同, 用户会觉得"飘、不听使唤、划不动", 而且毫无线索指向加速。照搬 Deskflow 的 `deskMouseRelativeMove`(注释原文: *"relative moves are subject to cursor acceleration which we don't want. so we disable acceleration, do the relative move, then restore acceleration"*): `SPI_GETMOUSE` 存旧值 → `SPI_SETMOUSE {0,0,0}` 关加速 → 注入 → `SPI_SETMOUSE` 还原。实测补偿后严格 1:1, 且用户设置分毫不动(用户原本已禁用加速时不写入; 注入抛异常也必须还原, 否则用户鼠标手感被永久改掉, 故用 `try/finally` + 锁串行化)。
17. **`RAWMOUSE` 结构体必须显式补 2 字节填充 —— 否则点击永远无法转发**。这是"进入副机后点击完全没作用、但鼠标能移动"的根因, 也是本项目最隐蔽的一个 bug。Windows 的定义里 `usFlags` 后面是一个 `union { ULONG ulButtons; struct { USHORT usButtonFlags; USHORT usButtonData; } }`; union 含 `ULONG` 所以**按 4 字节对齐**, 编译器会在 `usFlags` 之后插入 **2 字节填充**, 使 `usButtonFlags` 落在 **offset 4**、`usButtonData` 落在 offset 6。而 ctypes 按字段自然对齐, 把 2 字节的 `usButtonFlags` 直接排在 **offset 2** —— 于是读到的"按钮标志"其实是 `usButtonData` 的高半部分, **真正的标志位永远是 0**。
    * 后果: `_emit_mouse` 里每一个 `if bf & RI_MOUSE_*` 都永不成立, **点击与滚轮事件一次都没有被转发出去**; 而位移字段 `lLastX/lLastY` 恰好在 offset 12(两种布局一致), 所以移动始终正常 —— 症状正是"能跨屏移动, 但点击完全没作用到副机"。
    * 证据是**字节级**的(不依赖活动光标, 因此在被其它 KVM 占用的机器上也能确定): 实测捕获的左键按下原始字节为 `00000000 01000000 ...`, 正确布局解出 `usButtonFlags=0x0001`, 错误布局解出 `0x0000`。回归见 `tests/test_rawmouse_layout.py`(用实测字节向量锁死每个字段偏移)。
    * `RAWKEYBOARD` 也一并锁定布局(避免同类错误)。
18. **所有注入都必须打 `dwExtraInfo` 标记, 不只是位移**。历史实现里只有 `move_relative`/`move_absolute` 打了 `InputInjector.TAG`, 而 `button()`/`wheel()`/`key()` 漏了 —— 尽管类文档声称"所有注入都带标记"。后果: 主机侧的低级钩子**只放行带 TAG 的事件**, 于是自己注入的点击被**自己吞掉**(回程点击永远到不了本机); `RawInputListener` 也无法把它识别为合成事件, 形成回声。三类注入现在都打标记, 且用 spy 断言(`tools/verify_button_forward.py` 覆盖 5 种注入全部带 TAG)。
19. **RawInput 的过滤判据顺序: 先 TAG、后 `hDevice == NULL`**。`hDevice == NULL` 是"合成事件"的常见特征但**两个方向都会出错**: 反向会漏判(绝对移动等注入常带非 NULL hDevice → 回声), 正向会误杀(**被低级钩子吞掉的物理事件实测也可能 hDevice 为 NULL** → 真实输入被当合成丢弃, 表现与钩子完全失效一样)。因此先用 TAG 精确识别自己的注入, 再把 `hDevice == NULL` 当兜底(仍能挡掉别的程序的合成事件)。
20. **进入点必须推过"跳入区"** (照搬 Deskflow `Server.cpp` 的 `avoidJumpZone`)。交接定位的落点如果恰好在回传边上, 进入瞬间一次朝主机的轻微抖动就会被判成"要回去"而弹回, 用户感觉"进不去副机"。现在 `fraction_to_pixel` 把落点向屏内推 `ENTRY_JUMP_ZONE_PX = 12` 像素, 与 Deskflow 语义一致。
21. **穿越态有三重自动退出防护, 但没有"时间兜底"**(照搬 Deskflow: 空闲绝不退出): (a) 副机回程信号(正常路径); (b) **心跳丢失看门狗** `PeerWatchdog`——副机心跳静默超过 `PEER_LOSS_S=5s` 判失联, 强制交回控制权(替代早期 `RETURN_FALLBACK_S=2.5s` 的活动间隙兜底——那个把"用户在副机停手"误判成"回程丢失", 造成"停几秒鼠标自动回退"); (c) **会话锁防护** `_start_session_guard`——0.5s 轮询输入桌面名(照搬 Deskflow `checkDesk`), 锁屏/UAC 安全桌面切换时强制交回, 否则穿越态跨锁屏存续, 解锁后键鼠失灵。另加 **钩子健康自检**: 穿越态下主机光标本不该动, 若 `get_cursor_pos` 位移**超过容差**(`HOOK_PROBE_TOLERANCE_PX=2`, 排除 hider 自己的 ±1px 提交抖动)且**不在注入窗口期内**, 说明低级钩子被系统静默摘除(约 300ms 超时机制)。此时**先请求重装钩子**(通常一次即恢复, 见决策 29), 只有重装反复失败才退化为钉住兜底 —— 早期版本一检测到位移就直接转钉住, 键盘侧从此无人吞键, 正是 BUG1 的成因。
22. **穿越交接时同步修饰键快照** (照搬 Deskflow `enter` 的 `toggleMask`)。用户"按住 Shift 跨屏拖选"时, 副机必须知道主机还按着哪些修饰键, 否则拖选变成普通移动。实现: 主机进入穿越态时发 `EV_MOUSE_MODS`(code 承载 `MODFLAG_SHIFT/CTRL/ALT/WIN` 位掩码, 读 `GetKeyState & 0x8000`), 副机对"主机按着而本机没按"的修饰键注入 down 并纳入**卡键防护**跟踪(`_down_keys`), 因此即使后续修饰键的 key-up 包丢失, 心跳超时看门狗也会释放它——两套防护互相兜底。
23. **UDP 键盘必须防"卡键"** (照搬 Deskflow `updateKeysCB`/`leave`)。UDP 会丢包, 丢掉一个 key-up, 副机上那个键就永久卡住(持续输入字符)。副机维护按下状态表 `_down_keys`/`_down_buttons`, 三处触发兜底释放: 重连成功后(Deskflow `cleanupComputer`→`disable` 语义)、心跳静默超 `STUCK_KEY_AFTER_S=5s` 的看门狗、`stop()` 退出前。释放用幂等注入(重复 up 无害)。
24. **被键盘钩子吞掉的按键不会产生 RawInput —— 键盘必须由钩子自产事件**(与鼠标不对称, 实测决定性实验 `tools/diag_hook_kbd_rawinput.py`)。鼠标被 LL 钩子吞掉后 RawInput 照常送达(决策 14 的架构对鼠标成立), 但键盘**不行**: 四阶段实验显示钩子 `return 1` 吞掉按键后 RawInput total 纹丝不动(无钩子时同注入 total+2)。因此生产架构是"鼠标 = 钩子只吞 + RawInput 作事件来源; **键盘 = 钩子既吞又是事件来源**": `_kbd_proc` 在吞键的**同一回调里入队** `InputEvent(EV_KEY, ...)`(up/down/扩展键/WM_SYSKEY* 全覆盖, 与 Deskflow `keyboardHookHandler` 的 `PostThreadMessage` 同型), 由钩子线程消息循环排空后交给与转发链同一个 `_on_input_event` —— 穿越态门槛与计数统计天然复用。★ 注意是"入队"而非"直接回调": 回调里做转发工作会超时被摘钩(决策 29)。
25. **hider 区分"注入 vs 物理"移动不能靠 `GetMessageExtraInfo`, 用注入时间戳**(实测三坑: ①系统合并连续注入后, 消息的 extra 可能取链中某条 —— 60 对带标记注入合并成 2 条消息, 1 条 extra 恰好非标记, hider 被误顶掉; ②窗口激活/`SetWindowPos`/捕获变化会**合成** extra=0 的 `WM_MOUSEMOVE`, 恰好长得像物理移动; ③文档语义有歧义)。现行判据: `InputInjector._last_move_ts` 在每次注入移动成功时打点, `CursorHider._is_injected_motion()` 查 `last_move_age() <= INJECTED_MOVE_WINDOW_S(0.25s)`。与旧"hide() 宽限期"的本质区别: 窗口由**最近一次注入**锚定 —— 主机持续转发注入时窗口一直在(副机光标不误恢复), 主机停注入 0.25s 后副机物理鼠标一动立即生效。
26. **光标隐藏的决定性条件是"hider 窗口真的成为前台窗口" —— 而 `SetForegroundWindow` 会被系统静默拒绝**(BUG2 的真正根因, 实测 `tools/diag_hider_state.py` 稳定复现)。Windows 只允许前台进程(或刚收到用户输入者)抢前台; 被拒时窗口矩形、可见性、`SetCapture` **全都看起来正常**, 但该线程收不到任何鼠标消息(`moves=0`), `ShowCursor` 计数器永不提交 —— 光标就留在屏幕上。成功与失败的唯一可观测差异是 `GetForegroundWindow() == hwnd`:
    * 成功: `is_fg=True` `moves=48` `cursor_showing=False`
    * 失败: `is_fg=False` `moves=0`  `cursor_showing=True`
    修法: `_force_foreground()` 先直接抢, 失败则合成一次 **ALT 按下/抬起**(Windows 官方记载的解锁手法, 单键无任何命令语义)后再抢, 最后退回 `AttachThreadInput` 路径; 并把结果记进 `_activated` 供验收判定。判据用 `GetCursorInfo().flags & CURSOR_SHOWING`(系统直接给出可见性, 不需要目视或截图), 见 `tools/verify_bug2_cursor.py`。
27. **两个角色都用全屏 hider 窗, 不用 Deskflow 的 1x1 窗**。Deskflow 的 1x1 窗之所以有效, 是因为它同时把光标**钉在窗口中心**(`deskLeave` 末尾的 `deskMouseMove(m_xCenter, m_yCenter)`); 我们的副机光标是**会移动**的(主机持续转发注入), 1x1 窗盖不住它 —— 曾据此实现"窗口跟随光标", 但 `WM_MOUSEMOVE` 会被系统**合并**(实测 60 次注入只送达个位数条), 跟随逻辑永远追不上。代价是客户区坐标恒非零, 于是"注入 vs 物理"不能再用 Deskflow 的客户区坐标判据 —— 那本来就是次判据, 主判据是注入时间戳(决策 25), 所以代价为零。
28. **"本机物理鼠标动了"必须连续多条 + 落定静默期才算数**。两道防护都是为滤掉**孤立的合成消息**: ①窗口激活/`SetWindowPos` 会合成一条 `WM_MOUSEMOVE`, 它可能被延迟投递到注入窗口之外, 单条判据会把它误判成物理移动而收起 hider; ②`hide()` 自身为提交光标可见性会注入 ±1px 抖动, 那两条消息的延迟回声同样会落进窗口外。故要求连续 `PHYSICAL_STREAK_N=2` 条非注入移动, 且 `hide()` 后 `HIDE_SETTLE_S=0.4s` 内一律不计。实测把隐藏成功率从约 2/3 提到 24/25 探针全绿(`tools/diag_hider_state.py`)。
29. **钩子回调里绝不能做转发工作, 且必须能自愈重装**(BUG1 的根因)。低级钩子有约 300ms 的 `LowLevelHooksTimeout`, 回调超时会被 Windows **静默摘钩**(无错误码、无回调); 摘钩后物理键不再被吞 —— 主机焦点应用收到一份, 钩子自产/转发又给副机一份, 用户看到的就是"鼠标进入副机后, 主机和副机键盘同步生效"。因此照搬 Deskflow `keyboardHookHandler` 的 `PostThreadMessage` 范式: `_kbd_proc` **只入队 + 唤醒**, 真正的转发在**独立转发线程** `_key_worker_loop` 上做。
    * ★★ **转发工作也不能放在钩子线程里**(用户第二轮实测: 鼠标好了但键盘仍两端生效)。原因: 系统只在钩子线程**处理消息**时才调用钩子过程, 所以钩子线程一忙于转发, 回调较重的**键盘**钩子就得不到服务而超时被摘, 而回调极轻的**鼠标**钩子幸存 —— 症状恰好是"鼠标能跨屏、键盘两台同时生效"。修法: 钩子线程收到 `WM_APP_KEY` 只 `_key_wake.set()`, 工作全在独立线程; 回调路径**连锁都不加**(`deque.append` 在 CPython 下原子, 加锁的争用会阻塞回调)。
    * ★★ **两个钩子是独立句柄, 必须分别检测存活**。`WH_KEYBOARD_LL` 还是**链式**钩子: 系统按"后装的先调用"依次调用, 任何一环返回非零, 链就在那里断掉, **后面的钩子永远不会被调用**。若别的程序(Deskflow/Synergy/输入法全局热键/宏工具/安全软件)的键盘钩子排在我们前面并吞掉按键, 我们的 `_kbd_proc` 一次都不执行 —— `kbd_eaten` 恒为 0 而鼠标一切正常。判据(基于实测: 被键盘钩子吞掉的键**不产生 RawInput**): **穿越态下若 RawInput 仍报来键盘事件, 就是没吞住**。
    * ★ **启动即自检**: `probe_keyboard_hook()` 注入一个带 TAG 的键, 看**自己的回调**能否看到它(TAG 分支在一切过滤之前)。这是"回调到底能不能被调用"的确定性判据, 不依赖用户打字。失败时启动日志直接说明原因, 而不是让人猜。
    * ★ **自愈要验证, 不能"重装完就算"**: 重装可能因句柄竞争、时机窗口没真正生效。`_kbd_heal_loop` 每次重装后**用 `probe_keyboard_hook()` 复验**(注入带 TAG 的键看自己的回调能否收到; 判据不依赖用户打字), 最多 `KBD_HEAL_ATTEMPTS=3` 次, 全程在后台线程(绝不阻塞输入转发)。`kbd_calls` 计数(回调被调用的总次数)已加入 GUI 状态行 —— 现场可区分"回调没被调用(恒 0, 键被别的程序先收走)"与"被调用但没吞(泄漏, 会触发重装自愈)"。
    * ⚠ 检测必须排除 **`PASSTHROUGH_VKS`**(Caps/Num/Scroll): 它们**故意放行**, 本来就产生 RawInput, 不排除则每按 CapsLock 都误判。
    * `diag()` 还新增 `kbd_calls`(回调被调用的**总次数**, 在任何过滤之前自增)—— 没有它就无法区分"回调没被调用"与"被调用但全部放行", 用户实测的 `kbd_eaten=0` 正属于前者却被误读成后者。
    * 自愈: 健康自检发现异常时先 `request_reinstall()` 重装(通常一次即恢复), **只有反复失败**才退化为钉住模式 —— 此前一检测到就转钉住, 键盘侧从此无人吞键, 正是 BUG1 的成因。重装次数**每轮穿越重置**, 且重装失败只能置 `installed=False`, 绝不能抛(抛出去会让钩子线程整个退出)。
30. **回程必须继承副机的实际方位, 不能只发相对位移**(BUG3②)。回程只发相对位移时, 主电脑光标从"它被钉在哪"开始累积 —— 而穿越期间主机光标恰好被钉在**进入时的位置**, 于是"从副机哪里回来"完全丢失: 落点永远是当初跳过去的那个点(用户原话: "依然从主机跳转到副机时指针的位置回退")。修法: 与去程 `EV_MOUSE_PLACE` 完全对称, 新增 `EV_MOUSE_RETURN`(a = 沿回传边的切向比例 0..65535), 副机在越过回传边**那一刻**发一次(状态翻转处, 不重复发), 主机用 `fraction_to_pixel(f, self.side)` **绝对定位**。验证见 `tools/verify_bug3_return.py`: 副机 y=100 回传 → 主机落 y=141(而钉住点是 540)。
31. **比例↔像素的逆变换必须用 `floor(f*extent)`, 不能用 `round()`**。`position_fraction` 给出 `f = (v - origin + 0.5)/extent`, 反解得 `v = f*extent - 0.5 + origin`; 取整要用**四舍五入到最近整数**, 即 `floor(f*extent - 0.5 + 0.5) = floor(f*extent)` —— 那个 `+0.5` 偏置与 `floor` 恰好抵消。**千万别写成 `int(round(f*extent - 0.5))`**: Python 的 `round()` 是 **banker's rounding**(半值取偶), 在 `f*extent` 恰为整数时会算错(实测 `extent=3, f=1/3` 得 0 而正确值是 1)。这是本次修复中**我自己引入又修掉**的一个真实回归, 已由 `tests/test_bugfix_three.py::test_frac_to_axis_rejects_bankers_rounding` 锁死。
    * 附带结论(排除法): BUG3① 的"进入方位略有偏差"**不是换算误差**。全链路实测(host px → f → 65535 量化 → agent px → 注入 → 读回)在 768/900/1080/1200/1440/2160 各高度上**误差 0px**, 跨分辨率最大偏差 0.64px(纯量化残差)。
32. **进程必须声明 per-monitor DPI 感知 —— 这才是 BUG3① 的真正根因**(用户提供分辨率后定位)。进程默认是 `DPI_UNAWARE`, 此时 Windows 会对**所有**坐标类 API 做 **DPI 虚拟化**: 按当前显示缩放把真实像素换算成"逻辑像素"再返回。本机是 96 DPI(100%)所以看不出问题; 而**副机 2560x1600 通常是高 DPI 屏**(150%/200%), 于是 `GetSystemMetrics(SM_CXVIRTUALSCREEN)` 返回缩放后尺寸(2560 在 200% 下读成 1280), `GetCursorPos`/`SetCursorPos`/`SendInput` 也都按逻辑坐标解释 —— "按比例算出的像素"与"屏幕真实像素"根本不是同一套坐标系, 落点自然偏移, 表现就是**方位没有等比例对齐**。
    * 修法: `input._enable_dpi_awareness()` 在**`input.py` 模块导入时**就调用 —— 该模块拥有全部坐标 API, 导入早于一切使用, 因此**任何调用方都绕不过**(包括直接 `Server()` 而不经 `cli.main()` 的路径)。函数幂等, `cli.main()`/`gui.main()` 中的重复调用无副作用。优先 `SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)`, 退 `shcore.SetProcessDpiAwareness(2)`, 再退老 `SetProcessDPIAware()`。实测本机由 `unaware` 变为 `per-monitor-v2`。
    * 选 per-monitor 而非 system-aware: 多显示器各自缩放不同时, system-aware 仍会被虚拟化, 只有 per-monitor 才"永远拿到物理像素"。
    * 诊断: `input.dpi_awareness()` 可随时查询当前模式; `com-bridge monitors` 打印的尺寸现在就是**物理像素**; server/agent 启动日志也会打印 `DPI 感知=...`。
33. **~~"链首抢占"推论已被推翻并撤除~~ —— 教训: 合成实验证明不了生产故障**。曾基于"低级钩子链式调用 + 后装者先调用"的同进程实验, 加过三套机制(每次穿越 `reclaim_head()` 重装 / `_kbd_watch_loop` 2 秒轮询复验 / `kbd_bypassed` 判据), 全部已撤除。
    * **推翻它的证据是用户给的**: Deskflow **只装一次**钩子、从不抢占, 却长期有效运行 —— 若"谁后装谁赢"在生产中真的成立, Deskflow 早就失效了。同进程双钩子实验观察到的翻转, 是**合成环境**的产物(两个钩子属于同一进程、都吞键、注入的是带标记的合成键), 不能外推到真实机器。
    * **合成实验的翻转也无法解释用户症状**: 若真有程序在链首吞掉了按键, 键就**到不了主机**, 用户就不会看到"主机输入法被唤起" —— 但用户恰恰看到了。
    * 现行设计与 Deskflow 同构: **装一次**(`_ensure_hook`), 平时只切 `set_relay`(同 Deskflow `setMode`), **仅**在检出异常时(泄漏检测/健康自检/自愈复验)重装一次。
    * 保留的有价值产物: `kbd_calls` 计数(区分"回调没被调用"与"被调用但没吞"—— 现场最需要的数字, GUI 已显示)、`probe_keyboard_hook()`(不依赖用户打字的确定性复验判据)、`inject_util.py`(防"测量空气")。
    * 锁死撤除状态的回归测试: `test_no_chain_head_reclaim_machinery` / `test_set_relay_is_pure_flag_like_deskflow` / `test_reinstall_only_via_explicit_request`。
34. **`SetForegroundWindow` 的返回值不可信, 且会间歇性失败**(BUG2 残留症状的真正原因)。
    * 实测: 它返回 `True` 时 `GetForegroundWindow()` 仍**不是**我们 —— 系统只闪了一下任务栏。原实现 `if SetForegroundWindow(...): return` 据此提前返回, 于是**永远跳过**了真正有效的 `AttachThreadInput` 路径。唯一可信的判据是 `GetForegroundWindow() == hwnd`。
    * 实测同进程按 `_do_hide` 的确切顺序连续抢 5 次: **成功 1 次 / 失败 4 次**。这精确对应"第一次进副机光标能消失, 退回再进就不消失"(用户报的 BUG2)。
    * 修法(照搬 `MSWindowsDesks.cpp:613-623`): `AttachThreadInput` 是**主路径**而非兜底 —— 始终挂上前台线程的输入队列再抢, 抢完摘下; 抢后用 `GetForegroundWindow()` **验证**, 失败则重试(每轮**重新读取**当前前台窗口, 因为上一次尝试可能已改变它), 必要时用 ALT 合成那一手解锁。修复后同款实验 **8/8 成功**。
35. **诊断脚本必须复用生产结构, 否则会"测量空气"并产出错误根因**(两次真实踩坑的教训)。诊断脚本曾自己拼 `INPUT` 的 union 而只放入 `KEYBDINPUT` → 得到 **32 字节**, 而 64 位下必须是 **40 字节**(union 里 `MOUSEINPUT` 32B 才是最大成员)。`SendInput` 的 `cbSize` 传错时**不抛异常**, 而是返回 0 且 `GetLastError()`=**87 (ERROR_INVALID_PARAMETER)** —— **注入根本没发生**。后果极隐蔽: 钩子计数为 0, 看起来像"钩子收不到按键"的结论, 实际上什么都没测到, 并据此推出过完全错误的根因。
    * 修法: 抽出 `tools/inject_util.py` 供所有诊断脚本复用 —— 内部只用生产 `INPUT` 并 **import 时断言 `sizeof(INPUT)==40`**, 每次注入检查返回码, 提供 `require_injection()` 强制"注入不足就抛异常"而不是让实验继续产出假结论。已修 3 个带此 bug 的脚本(`diag_hook_two_instances.py`、`diag_kbd_rawinput_fallback.py`、`diag_kbd_eat_live.py`)。
    * 副产品: 修好后 `tools/diag_kbd_eat_live.py` **全部通过**(此前被判为"本机无法测量") —— 钩子吞键机制在本机完全成立, 旧的失败结论部分正是由这个 bug 造成的。
36. **诊断脚本之间会互相污染, 活体验收必须串行**。同一 shell 命令里并行跑多个涉及真实光标/hider 窗口/钩子的脚本时, 它们互相抢前台与光标 —— 曾导致 `verify_bug2_cursor.py` 报 3 项失败、`verify_hider.py` 间歇失败, 而**串行重跑即全绿**。凡 `verify_bug2_cursor` / `verify_hider` / `verify_hook_*` 等活体脚本, **必须串行执行**。
37. **必须完整读参考实现, 不要凭推测**(本项目最深刻的一次教训)。
    * 事实: 本项目长期只保存了 Deskflow 的 **3 个**参考文件, 且其中 `MSWindowsHook.cpp` 是 **749 行/22571 字节**, 而真实仓库是 **779 行/23962 字节** —— **缺了 30 行关键逻辑**(`g_lastChars`/`mapKeyDown`/按键释放)。更严重的是, Deskflow 的键盘路径早已**不在** `MSWindowsDesks` 里, 而在 **`MSWindowsComputer.cpp`(1746 行)**。
    * 后果: 我据此连续给出过**多个被推翻的"根因"**(钩子超时被摘 / 键盘钩子单独死亡 / `DESKFLOW_MSG_SWITCH` 每次穿越都重装)。其中最后一条是**误读**: `DESKFLOW_MSG_SWITCH` 由 `checkDesk()` 每 0.2s 轮询 `openInputDesktop()` 触发, 那是 **Windows 输入桌面**(默认/锁屏/UAC 安全桌面)**变了**才发, 与"跨越到副机"**无关**。
    * 另一个被读出来的事实: Deskflow **只装一次**钩子, 用 `setMode()` 切换行为, 且全仓库**没有任何**"钩子存活检测"—— 因为它**假设自己是唯一的钩子拥有者**。我们不是(用户机器上 Deskflow 常驻), 所以必须自己处理链首竞争。
    * 现已在 `tools/deskflow_full/` 完整 clone(864 个文件)。**遇到别人已解决的问题, 先完整读实现再动手。**
38. **诊断脚本必须复用生产结构, 否则会"测量空气"**(两次真实踩坑)。诊断脚本曾自己拼 `INPUT` 的 union 而只放 `KEYBDINPUT` → **32 字节**, 而 64 位下必须是 **40 字节**(union 里 `MOUSEINPUT` 32B 才是最大成员)。`SendInput` 的 `cbSize` 传错时**不抛异常**, 而是返回 0 且 `GetLastError()`=**87** —— **注入根本没发生**。后果极隐蔽: 钩子计数为 0, 看起来像"钩子收不到按键", 并据此推出过完全错误的根因。
    * 修法: `tools/inject_util.py` 是所有注入的**唯一入口** —— 内部只用生产 `INPUT` 并**在 import 时断言 `sizeof(INPUT)==40`**, 每次注入检查返回码, `require_injection()` 强制"注入不足就抛异常"而不是让实验继续产出假结论。已修 3 个带此 bug 的脚本。
    * 副产品: 修好后 `tools/diag_kbd_eat_live.py` **全部通过**(此前被判为"本机无法测量")。
39. **"键被别的程序先收走"是两道检测的公共盲区, 由交还时的复核兜底**(用户真机数据: "鼠标有数字 键盘0 回调0")。键盘钩子在穿越中失效的两条路 —— (a) 被系统静默摘除(300ms 超时, 句柄不置空); (b) 被别的程序先吞掉(键到不了我们) —— 现有检测**全部失明**: 鼠标自检看的是光标位移, 鼠标钩子活着就不报警; 泄漏检测要 RawInput 键盘事件, 而路径 (b) 下键根本不产生 RawInput。于是"键同时落两台"而日志里一个字都没有。修法: `_release_control()`(每轮穿越必经点)里 `_verify_kbd_on_release()` 用探针复核一次, False 就重装(保证**下一轮**穿越是好的; 穿越中不做, 不打断输入)。判据有效性已由 `tools/exp_injected_key_chain.py` 证明: **注入键(带/不带 TAG)都走完整钩子链**; 真实第三方(吞一切不看 TAG)面前探针正确返回 False。⚠ 实验陷阱: 用生产 LowLevelHook 当"抢键者"会让探针误报 True(生产回调放行带自己 TAG 的键, 探针恰好带 TAG)—— 以后"抢键"实验必须用不看 TAG 的原生钩子。复现闭环见 `tools/verify_kbd_blindspot.py`(5/5: 盲区复现/老检测失明/复核发现/重装/恢复)。
40. **Deskflow 在这台主机上是 Windows 服务(SYSTEM), 这才是它"任何情况下永久有效"的真正原因**(回答用户"它只装一次为什么永久有效"的质疑): ① 钩子由 SYSTEM 进程安装 → UIPI 永不过滤; ② C++ 回调纳秒级 → 永不触发 300ms 超时摘钩。"只装一次"的前提是"回调永远够快", Python 做不到第②条, 所以我们必须带检测-重装。现场: `Get-Service Deskflow` = Running/Automatic, core 以 `elevated` 运行, 10:25:55 由服务拉起(比我们的 GUI 晚 3 秒 → 按链式顺序它在前), 配置 `Corvo-Desktop: right = Corvo-Laptop` —— **与 Com Bridge 抢同一条边 + 同一个键盘钩子**。给用户的处置: `Stop-Service Deskflow`(先停服务再杀进程, 否则服务会拉起它)/`Set-Service Deskflow -StartupType Disabled`, 或**以管理员运行 com-bridge-gui.exe**。
41. **--noconsole 打包下 stdout 是无效句柄, 诊断必须落到文件**(自发现的盲点): 用户真机上所有 `[server]` 打印(含"键盘钩子自检失败")全部丢失, 排障等于全盲。修法: `com_bridge/gui_log.py` 在 `cli._cmd_gui` 最早期用 `os.dup2` 把 fd1/2 重定向到 `%LOCALAPPDATA%/ComBridge/logs/com-bridge-gui.log`(2MB 轮转); console 版不受影响(`isatty` 检查)。GUI 状态行同步升级: 钩子三数合一(鼠标吞/过, 键盘吞/过/回调 N), 并在"relay+句柄在+kbd_calls=0+鼠标有数字"时直接提示"键被其它程序先收走 —— 请退出 Deskflow/Synergy 或以管理员运行"。
    * ★ 追加修正(第二次踩坑): 只 `dup2` **不够**。`--noconsole` 下 Python 启动时把 `sys.stdout/stderr` 初始化为 **None**, `print` 根本不走 fd 1 —— 实测 10 个 GUI 会话只写了会话分隔行, 角色输出**一条都没落下**。必须用 `io.open(1, "w", ...)` **重建**这两个对象。已加回归锁死。
42. **★★★ `SetForegroundWindow` 会杀死键盘钩子 —— 这是 BUG1("在副机打字, 主机也同步输入")的最终根因。**
    * 症状: 鼠标进副机后, 在副机打字, **主机焦点窗口/输入法也收到按键**; 自愈日志报"键盘钩子失效(回调从未被调用)", 重装 3 次才恢复, 反复出现。
    * 逐步归因实验(`tools/exp_hide_step_attribution.py`, 每步后测 `kbd_calls`):
      | 步骤 | kbd_calls |
      |---|---|
      | 基线 | +4 ✅ |
      | + 全屏 hider 窗显示 | +4 ✅ |
      | + `SetActiveWindow` | +4 ✅ |
      | + **`SetForegroundWindow`** | **+0 ❌ 钩子当场死亡** |
      | + `SetCapture` | +4 ✅ |
      | + `ShowCursor(FALSE)` | +4 ✅ |
    * 因果链: 穿越 → `_acquire_control()` → `set_relay(True)` + `hider.hide()` → `hide()` 里抢前台 → **Windows 对前台窗口所属进程改变输入路由, 键盘不再经过本进程的 LL 钩子链** → `kbd_calls` 恒 0、键照常流入系统(RawInput 看到泄漏, 触发自愈)、重装无效(钩子没坏, 是路由变了)。
    * 与 Deskflow 对齐: Deskflow 的 primary 分支(`MSWindowsDesks.cpp` deskLeave)**只用 `EnableWindow` + `SetActiveWindow`**, secondary 用 `SetCapture`, 两边都**不抢前台**。本项目文件头注释早就写着"统一用 SetCapture: 它不抢前台", 但代码违背了它。
    * 修法: 删除 `_force_foreground()` 整个方法; `_do_hide` 只做 `EnableWindow` + `SetActiveWindow` + `SetCapture` + 抖动注入; `_activated` 判据改用 `GetActiveWindow`; `_do_show` 不再把前台抢回去(我们从没抢过, 抢回去会打断用户打字)。
    * 验证(`tools/verify_foreground_fix.py`): 穿越后 500ms/1.1s/2.1s `kbd_calls` 恒 +4 且 `kbd_eaten` +4; **光标仍隐藏**(`GetCursorInfo` 判据, BUG2 未回归); 退回后钩子仍活、光标恢复。
    * 回归锁: `tests/test_no_foreground_steal.py` + 重写 `test_hider_never_steals_foreground` / `test_show_does_not_steal_foreground_back`(替换了锁定旧"抢前台"设计的 4 条测试)。
43. **与 Deskflow 的其余实现对比结论**(用户要求"尽可能向 Deskflow 对齐"):
    * **已一致**: 只装一次钩子 + 纯布尔模式开关(`set_relay` ≙ `setMode(kHOOK_RELAY_EVENTS)`); 回调只入队 + `PostThreadMessage` 唤醒独立线程(≙ `DESKFLOW_MSG_KEY`); 穿越期间**无时间兜底**(空闲是合法状态); 边界基准用**整个虚拟桌面**(≙ 计算机 shape)。
    * **我们有而 Deskflow 没有的**: 钩子存活自愈(探针 + 重装)——因为 Python 回调做不到 C++ 的纳秒级, 必须带检测。
    * **Deskflow 有而我们没有的**: `g_fakeServerInput` 开关(本地合成事件不进入转发链)、`LLKHF_INJECTED` 标志位判据(我们改用 `dwExtraInfo == TAG`, 对"副机注入回来"的识别同样有效, 因为我们的注入全部带 TAG)。这两项目前不影响正确性, 记录备查。
    * `WH_GETMESSAGE` 钩子仅用于屏保检测, 与键鼠无关, 不需要移植。
44. **副机前台是"提权窗口"时鼠标失灵 = UIPI 静默拦截, 只能同权限运行**(2026-12-16 用户报障)。
    * 现象(用户原话): "当鼠标属于副机时, 打开副机的任务管理器后, 鼠标就会失灵。不只任务管理器, 有一些如 throttlestop 这种程序处于前台时鼠标也会失灵"。
    * 根因: Windows 的 **UIPI**(用户界面特权隔离)规定 —— 低完整性(Medium, 普通权限)进程用 `SendInput` 注入的输入**到不了**高完整性(High, 管理员)窗口, 由系统**静默丢弃**: `SendInput` 不返回 0, `GetLastError` 也不提示。副机 agent 正是用 `SendInput` 把主电脑转发来的键鼠事件注入本机的。
      * 任务管理器清单里带 `autoElevate=true` → 自动以高完整性运行(实测 `taskmgr.exe` 清单);
      * ThrottleStop 这类工具需要管理员权限 → 高完整性(实测用户副机 `ThrottleStop.exe` `TokenElevation=1`, 而 `com-bridge-gui.exe` 为 0);
      * 主电脑侧同理: 低级钩子(WH_MOUSE_LL / WH_KEYBOARD_LL)在前台是提权窗口时也收不到输入(普通权限进程被 UIPI 限制)。
    * 这是 Windows 安全边界, 程序绕不过: **注入提权窗口必须本程序也以管理员运行**(High→High 不受限)。uiAccess 绕过需要代码签名 + Program Files 安装, 未签名单文件不适用。
    * 修法(两层):
      1. **检测 + 提示(不漏诊)**: 新增 `com_bridge/uipi.py` —— `blocks_injection()` 纯判据 + `foreground_info()`(pid/进程名/是否提权) + 节流 0.25s 的 `UipiWatch`。agent 的 `_on_input_event` 节流调用 `_note_uipi()`: 命中就计数(`stats["uipi_blocked"]` / `uipi_blocked_now`), 并在前台进程变化时打一行 `[agent] !! 前台是提权窗口(X) —— 本进程未提权, 注入会被系统 UIPI 静默拦截(鼠标/键盘无响应)。解决: 以管理员身份运行 Com Bridge, 或在界面里开启「管理员自启」`, 前台恢复时再打一行"注入恢复"。**不改变注入行为**(注入照发, 被丢是系统的事)。状态窗口"输入链路"新增「注入权限」一行: 红=被拦截(带进程名)、琥珀=普通权限(未提权)、绿=管理员权限。
      2. **「管理员自启」开关(真解)**: 设置卡新增「管理员自启」行(盾牌图标), 调既有的 `elevated.request_elevated("install"/"uninstall")` 注册/移除「登录计划任务 + RunLevel Highest」(登录时静默以管理员启动, 之后零 UAC)。**会弹一次 UAC** —— 仅当用户主动点这个开关时; 普通「开机自启」(HKCU Run)那条静默路径不受影响(仍受既有测试锁定"不得弹 UAC")。两者互斥: 开管理员自启自动关掉 HKCU Run 的普通自启; 有管理员自启任务时拒绝再开普通自启 —— 否则登录时两个实例抢单实例互斥量, 谁先抢到看运气(普通权限那个先到 = 管理员自启白开)。注册发生在提权子进程, 父进程 `done()` 里必须 `invalidate_task_cache()`(见决策 36 的父/子进程缓存坑)。
    * 回归锁: `tests/test_uipi.py`(判据真值表 / 节流 / 前台恢复 / 探针异常不抛 / agent 接入 / 状态窗口三档 / 管理员自启开关)。
45. **半开连接会永久卡死控制通道: 单客户端 accept 循环 + `_serve` 无空闲检测**(2026-12-16 实测)。
    * 现象: 12:50 起副机日志一直 `控制通道断开 -> 每 5s 重连一次`, 重连全部失败, 但输入/音频 UDP 照常; 主电脑日志 `agent 已连接` 再也不出现。直到重启主电脑服务端才恢复(80 多分钟)。
    * 根因: `ControlServer` 是**单客户端**, 且 `accept` 与 `_serve` 在同一个线程。网络路径/NAT 变化后旧连接**半开**(对端不再发包但没发 FIN), `_serve` 的读循环把 `socket.timeout` 直接 `continue` → recv 永远超时循环、accept 永远轮不到; 监听 socket 仍在(Get-NetTCPConnection 显示 Listen)但新连接只进 backlog(1)无人接手 → agent 重连 SYN 超时。另外 `_serve` 的异常(如 SYNCREPLY 的 `sendall` 原本未包 try)会直接杀死 accept 线程。
    * 修法: ① `ControlServer.IDLE_TIMEOUT_S = 15.0`(agent 每 5s 一次 SYNC, 3 次没来必然已死), 读超时分支检查 `time.monotonic() - last_rx >= IDLE_TIMEOUT_S` 就 break、关会话回到 accept; 读超时取 `min(10.0, IDLE_TIMEOUT_S)` 兼作检查节拍。② `run()` 里 `_serve(conn)` 包 `except Exception: pass`(单会话任何异常不得杀死 accept 循环)。③ SYNCREPLY 的 `sendall` 包 `try/except OSError`。
    * 回归锁: `tests/test_control_idle.py`(常量量级 / 半开连接清掉后新客户端能连上并对时 / 三处源码守卫)。
46. **「管理员自启」拆成「开机自启」+「管理员权限」两个独立开关**(2026-12-16 用户要求)。
    * 0.4.12 把两件事捆成一项「管理员自启」(最高权限登录任务): 隐含"登录自启"且与普通自启互斥(开它关普通、开普通被拒)。用户要求拆开: 「开机自启」管"登录时是否自动启动", 「管理员权限」管"程序是否以管理员身份运行", 两个都能独立开关、自由组合。
    * 状态模型: **管理员权限** = 最高权限登录任务 `ComBridgeElevatedAutostart` **存在**(`task_exists()`); **开机自启** = 管理员权限开着时任务 **启用/禁用**, 否则 HKCU Run 值在/不在。
    * 组合效果: 关/关=手动普通; 开/关=登录普通静默自启(HKCU Run); 关/开=不自启, `elevated.relaunch_elevated()` 用一次 UAC 以管理员身份重启(gui.main 在单实例前调用, 仅非 `--autostart` 路径); 开/开=登录管理员静默自启(任务启用)。
    * 状态搬运(不能破坏用户的自启选择): `_do_install_admin()`: 先读 HKCU Run -> 注册任务 `enabled=was_auto`(没开自启就注册后立刻 `Disable-ScheduledTask`), 开着则 `autostart.delete_run_value()` 只删 Run 值(**不能**走以前"顺手清理旧任务"的代码 —— 那个任务现在是管理员权限本身, 已删)。`_do_uninstall_admin()`: 先看 `task_enabled()` -> 启用过则卸载后 `autostart.enable()` 还原普通自启。
    * `_do_set_enabled()`: 「开机自启」在管理员权限下的实现(Enable/Disable-ScheduledTask, 需管理员 —— 正常情况 GUI 已提权, 未提权时提示重启)。`task_enabled()`: PowerShell 读 `State` 枚举名(Ready/Running=启用, Disabled=禁用), 与系统语言无关(schtasks 文本在中文系统是本地化的)。
    * 文案: 标题「管理员权限」; 副标题按 `is_elevated()` 分"正以管理员身份运行" / "下次启动起以管理员身份运行（当前进程仍是普通权限）"; collect_status/agent 日志里的「管理员自启」统一改「管理员权限」。
    * ★ 发现: `tests/test_elevated.py::test_child_writes_result_file` 原本**真的**调用 `_run_elevated_child("install")` —— 在提权 ssh 会话里跑 pytest 会把系统上的真实任务重注册成源码兜底形态(`python -m com_bridge.gui --autostart`), 这正是 14:24 桌面任务被"改回 python"的真凶! 已改为 monkeypatch `_do_install_admin`。
    * 回归锁: `tests/test_admin_permission_split.py`(10 项)、`tests/test_uipi.py` 管理员段按新模型改写。
47. **音频同步重做(0.5.0): "速率"与"水位"拆开 —— ratio 只来自两路 45s 长窗回归, 水位靠交叉淡化滑窗丢弃**(2026-12-16 日志实测, 用户批准大改)。
    * 现象(桌面机 1 小时日志 ~600 条 5s 快照): 安静期 ratio=1.0000±0.0005、peer 水位 55-65ms、削波/欠载计数冻结(完美); 一次小扰动后进入发作期: ratio 在 0.985↔1.01445 满量程摆、水位 15↔96↔15(整体 0↔192ms)、削波 +435/5s、见底 195→256、渲染缓冲最低 20-25ms、欠载几百/5s, 持续几十秒~几分钟才自己收敛 —— 正是用户说的"偶尔有点杂音, 过一会儿自动缓解"。
    * 根因(代码层): ① 一个 `ratio` 身兼三职(时钟速率差 / 水位纠偏 / 音高): 死区 15% 积分(权限 ±1%、无抗饱和)+ 只在水位高才生效的单向 P(0.8%)+ 每轮硬切 `trim_to`(0.5ms)+ slew×8 —— 水位一高就被 P+积分顶到限幅 → 抽干 → 见底 → 回补 → 再削, 限幅振荡; ② `trim_to` 硬砍头每次都是采样级台阶(几百次/5s = 可听沙沙); ③ 到达率前馈 = 4s 窗 + EWMA, 窗口端点是"某一包的到达瞬间", 网络突发/丢包/边界抖动直接进分母(实测读数 47516↔48092 = ±1%); ④ agent 静音补包按 `time.monotonic()` 30ms catch-up, 一次补 12 包(30ms 突发)且不走设备 QPC; ⑤ `pop_aligned` 的 `horizon` 是死变量, ts 只进统计/`head_lag` → 偶发 ts 阶跃(NTP offset 原始样本跳变 37-51 次, 最大 117.8ms)误触 `pop_any` 重同步。
    * 新结构(0.5.0): ① `audio_sync.ClockRateEstimator`: 45s 滚动窗口最小二乘斜率(0.1s 采样、残差 MAD 剔除、>0.5s 大断档清窗、<1s 乱序不重置、带锁); 到达帧率(`AlignedStreamBuffer._arrival_est`)与设备消费帧率(`Server._render_rate`, `consumed = written_total − padding`)各一个 → `ratio = 到达/消费`, 0.5s 节拍慢速逼近(每拍 ≤0.0005), 限幅 **±0.5%**(0.995~1.005); ② 水位: 带内不动; >1.5×`jitter_ms` 才 `crossfade_drop`(线性交叉淡化 6ms 叠接、丢 ≤8ms、冷却 0.25s; >`max_level_ms()` 单次 ≤100ms 硬兜底, 仍交叉淡化, 无采样台阶); ③ agent 静音: 锚点 = 上一块末帧 qpc 终点(`_last_qpc_end_us`, 本地 QPC µs), 按 2.5ms 单包均匀补(SEND_FRAMES=120), 静音模式用 0.002s 短超时轮询、每轮最多 8 包; 静音期清 `_prev_qpc` 免得恢复有声时把静音时长误报成断口。
    * 不动的: WASAPI 100ms 渲染缓冲(补到 95ms)、BoundaryFader 边界淡入淡出、起播抹平、Resampler(32-tap Kaiser sinc)、协议字段、NTP 对时。
    * 回归锁: `tests/test_audio_sync_v2.py`(估算器: 抖动下精度/断档清窗/轻微乱序/异常延迟/零跨度; crossfade_drop: 32/16bit 连续性、跨 chunk、数据不足拒绝; 源码守卫: 旧控制器常量/RATIO_* 必须消失、ratio 限幅 ±0.5%、note_packet 接长窗估计器、agent 静音走 QPC 节奏), `tests/test_audio_watermark.py` 与 `tests/test_four_bugfixes_2026_10_19.py` 对应断言随设计改写。全量 962 passed / 1 skipped + 1 环境性托盘失败(SSH 非交互)。
    * ★ 0.5.0 首次真机部署暴露的两处(0.5.1 当日修): ① agent 重启(失联 2s)后水位被耗尽到 0, 之后**永久卡在 0**(速率已匹配 → 消费==到达, 没有任何机制能把水位加回来): 欠载 200/s 涨、见底 +1~7/5s、渲染缓冲 20-46ms 抖动。修法 = "攒回"模式: `primed` 且水位持续 0.3s < 0.3×jitter_ms → `_refill=True` 强制 budget=0(暂停消费, 走 empty 分支补静音维持设备), 队列以 1000ms/s 涨回目标(60ms)即恢复; ② "设备消费速率"原用 `written_total − padding` 代理 —— 真机能跑对(稳态 padding 恒定 → consumed=d 真实消费率, 实测收敛到 1.0032=A/D), 但依赖 padding 稳定且暂停/欠载时会失真; 改用 WASAPI **IAudioClock**(实测共享模式渲染流 `GetService` 可取: GetFrequency=384000=8×48000, GetPosition→(pos,qpc) 同源), frames=pos×rate/freq, t=qpc/1e7s; 位置 0.25s 不走(=设备未在播放)就清窗 —— 否则静止段斜率≈0 把 ratio 拉跑。本机实测设备时钟比名义慢 0.31%(=旧日志里必须靠积分吸收的 0.2~0.5%)。
    * 回归锁(0.5.1 追加): `tests/test_audio_sync_v2.py` 第 4 节 — IAudioClock 接口/GetPosition 探针、`_render_loop` 必须用 device_position + `_devpos_last_pos` 停滞清窗、`_refill/_low_since` 攒回模式。
    * ★★ 0.5.1 真机又暴露两点(0.5.2 修): ① **设备速率用全窗 OLS 斜率会被短停顿拉低**(设备位置只在真正播放时前进; 欠载/起初未供数时"停走" → 观测速率偏低): 实测窗口里一个 ~0.3s 的停走 → D 估 47940(−0.12%) → ratio 偏高 → 消费更快 → 水位更低 → 更多欠载 → 正反馈, 水位从 190→0 塌下去(日志 ratio 1.0001→1.0025→1.0013、欠载 58→1141、见底 9). 修 = `EnvelopeRateEstimator`: 4s 分桶 Δcount/Δt, 取近 12 桶(48s)的**中位数** —— 停顿只污染少数桶; 另实测(`probe_audioclock2.py`) IAudioClock 本身很准(15s OLS: 47999.88 fps vs 实写 48000.23, 误差 0.0007%)。
    * ★★ 0.5.1 攒回触发也太脆: 水位在阈值(18ms)附近抖动(8~16ms 跨阈值)→ `_low_since` 被反复清零 → 永远不触发(日志有首轮触发, 之后水位再次跌到 0 却不触发). 修 = 滞回: 低于 0.35×目标 开始计时, **只有回升超过 0.6×目标才清零**; 累计 0.35s 触发。
    * 回归锁(0.5.2 追加): `tests/test_audio_sync_v2.py` 第 5 节 — EnvelopeRateEstimator(带停顿时恢复真实速率/桶不足返回 None/大断档)、`_render_loop` 用 EnvelopeRateEstimator。
    * ★★ 0.5.2 真机复查(0.5.3 修): ① 攒回只在**水位低**时才动, 但扰动后水位常停在 30~47ms(既不触发攒回也不回目标) → 加**慢速水位微调** `level_trim_update`(PI 速度式, 权限 ±0.3%≈±5 音分, 时间常数几十秒): `ratio = ratio_target×(1+trim)`, 只收敛长期残差 —— 与旧控制器(P 0.8%+积分 1%+硬切)完全不同量级; ② 攒回模式原来要等 `empty_since>0.2s` 才写静音 → 攒回 60ms 在 0.2s 内完成时静音根本没写, 渲染缓冲被撸空 → 退出攒回后 budget 巨大把队列一次吸干 → 0.37s 极限环(日志: 37.025→37.087→37.461→37.523 反复); 修 = 走 `self._refill or ...` 立即写静音; ③ 起播抹平原为 60ms, 首写要把 95ms 渲染缓冲填满 → 队列被抽干(日志: 开始渲染后 1.3s 水位见底); 修 = 抹平目标 = jitter + render_target(≈155ms), 首写后恰好剩 jitter。
    * 回归锁(0.5.3 追加): `tests/test_audio_sync_v2.py` 第 6 节 — level_trim_update 收敛/限幅、`_render_loop` 用 level_trim_update、攒回立即写静音、起播抹平目标含 render_target。

48. **跨屏方位比例必须按「跨越边所在的那块显示器」算, 不能用虚拟桌面包围盒**(2026-12-16 用户报「副机回到主机时鼠标指针相对位置有时不正确」)。
    * 真机几何(副机): DISPLAY1 1920x1080 @(0,0) + DISPLAY4 2560x1600 @(1920,-290) → 虚拟桌面 4480x1600 @(0,-290)。回传边(left, x=0)只有左屏有 → 光标可达 y∈[0,1079]。
    * 根因: `position_fraction` 用包围盒高度 1600(原点 -290) 当分母 → 副机回传时 f 只能落在 [0.182, 0.856](日志实测 min 0.182 / max 0.856 ↔ virtual y 1.2..1079.6); 主机 `fraction_to_pixel` 还原成 y=196..925 → 从副机屏顶退出落到主机 18% 处、从屏底退出落到 86% 处; 中段几乎一致, 越靠上下两端偏差越大(最多 ~18% 屏高) → 就是用户说的"有时"不对。去程也对称偏: 主机 f=0.17 → 副机 y=-14(屏外, 被系统钳走)。
    * 修法(0.5.4): `position_fraction` 的分母取**光标所在那块显示器**的切向长度; `fraction_to_pixel` 用**贴边显示器**(`_edge_monitors(side, ms)`: 贴包围盒 left/right/top/bottom 的那些屏)的切向长度还原; 同一侧边有多块屏共占时按切向长度加权分摊 [0,1]。两函数都加可选 `monitors=` 参数(单测注入假布局用; 不传时用 `enumerate_monitors()`，取不到退回 `virtual_desktop()`)。
    * 回归锁: `tests/test_edge_span_mapping.py` — 用副机真机布局验证: left 边 y=0/1079 → f≈0/≈1; 副机 y ↔ 主机 y 1:1 往返; 去程落点全在左屏内(0..1079); right 边落在右屏; 上下叠放双屏按长度加权; 源码守卫(两个映射函数里不得出现 `virtual_desktop()`)。

49. **软边: 双屏垂直不重叠区段也能跨屏(0.5.5, 2026-12-16 用户报「2K 屏靠上/靠下回不去主屏」)**。
    * 先做了 A/B: 0.5.3 同样回不去 —— 不是回归。真机几何: 1920x1080@(0,0) + 2560x1600@(1920,-290), 垂直重叠只 y∈[0,1079]; 2K 屏顶部 290px / 底部 230px 左侧没屏, Windows 把光标钳在 x=1920 (SetCursorPos 与 SendInput ABSOLUTE 实测都钳; 诊断日志 `[agent][edge] toward 光标=(1920,1183) dx=-1` 反复卡住)。
    * 修法: 新增纯函数 `input.soft_edge_target(x,y,dx,dy)` (可传 monitors 供单测) + agent `_on_input_event` 在 `inj.move_relative` 之后调 `_soft_edge(ev.a, ev.b)`: 光标贴某显示器边界且仍朝外推、切向超出相邻屏范围 → 把切向夹进相邻屏并落到贴边内侧(ENTRY_JUMP_ZONE_PX)。副机实测期望: 2K 屏顶部 y<0 → (1907,0), 底部 y>1079 → (1907,1079); 中间重叠带 / 主屏→2K 方向 / 单屏一律不干预; 计数 `soft_edges`。
    * 回归锁: `tests/test_soft_edge.py` (顶/底/中/倒向/单屏/竖向 + agent 接线与统计)。

50. **回程落点「偶尔不对」的诊断埋点(0.5.6, 2026-12-16)**。
    * 用户报「副机回主机时落点相对位置不总是正确, 偶发（例如从下方回程指针跑到主机上半部分）」, 无固定模式。已知: 0.5.4 后 `回程定位` 的 (px,py) 与 `回程方位 f` 数学上完全一致(日志 84+ 对)；0.5.5 后 host/agent 的 交接/回程 计数也一一对应(12/12、11/11, 无丢包)。待查。
    * 埋点: agent `回程方位` 行加采样坐标 `xy=(x,y)`；server `_on_return_event` 的 EV_MOUSE_MOVE_REL 分支加 `回程位移 dx=.. dy=.. 光标=(..)`（绝对定位后的相对位移会把光标再挪, 合并批可达几十~上百像素）。
    * 回归锁: `tests/test_return_diag_log.py`。

51. **回程落点「偶尔不对」的根因与修复(0.5.7, 2026-12-16)**。
    * 现象(用户): 副机下半部分回程, 主机光标出现在中间; 偶发。0.5.6 诊断日志抓到实证: 18 次回程里 10 次, `回程定位 -> (1907,974)` 之后紧跟的 `回程位移 dx=-4 dy=0 光标=(1909,539)` —— y 停在穿越入口(539)而不是落点(974)。
    * 根因: **SendInput 异步 + move_relative 内部读光标**。`InputInjector.move_relative` 的实现是「get_cursor_pos() + delta → 绝对注入」; `回程定位` 的 move_absolute 刚排进系统输入队列, 紧接着的 move_relative 里 get_cursor_pos() 有时读到的还是**注入生效前**的旧坐标(穿越入口), 于是算出的目标是「旧位置 + delta」并再绝对注入一次 → 光标被拽回入口高度。成功/失败各半, 取决于队列处理与读的赛跑。
    * 修法: `Server._on_return_event` 的 EV_MOUSE_RETURN 分支记下定位点 `_ret_place` + 时刻; 新的 `Server._apply_return_move(dx, dy)` 在紧随(< 0.25s)时以 `_ret_place + (dx,dy)`(夹虚拟桌面)绝对注入并累加基准, **完全不读光标本**; 过期/无基准退回 `move_relative`。
    * 回归锁: `tests/test_return_move_base.py` (基准不读回 + 累加/夹边 + 过期退回)。

52. **回程落点「问题依然存在」的二次核对(0.5.8, 2026-12-16)**。
    * 0.5.7 上线后用户反馈问题仍在。16 次回程日志里 agent f 与 host py 全部一一对应(1:1, 无丢包), `基准定位` 也都算对 —— 但没有「实际光标在哪」的读数, 无法区分: (a) move_absolute 注入本身没生效; (b) 落地后被别的东西(物理鼠标/hider 抖动等)挪走。
    * 埋点: 定位后起守护线程, +60ms / +260ms 各读一次光标, 打 `回程落点核对 期望=.. +60ms=.. +260ms=.. OK/!! 偏差` (偏差=与期望差 > 40px)。
    * 回归锁: `tests/test_return_diag_log.py::test_server_spawns_return_verify_after_placement`。

53. **回程落点 0.5.9: 快速回程复现与忙等采样(2026-12-16)**。
    * 用户实测: **慢速回程正常, 快速才错**; 「在上方进入副机, 快速从下方回程, 回程点位在当初进入副机的地方」(= 进入点高度)。0.5.8 的 7 次全 `!! 偏差`, +60ms 读数多数 ≈ 进入点 (0/203/213/62…) 而非落点。
    * 0.5.8 采样(60/260ms)分不清「注入没生效」与「生效了被手掌余速带飞」。0.5.9 改为忙等精确采样 +3/+10/+30/+100/+300ms, 且 `收到回程信号` 行打印回程前光标(应=进入点);
    * 回归锁: test_return_diag_log (回程前光标= / +3= +300=)。

54. **0.5.9 实证: 快速回程时 转绝对定位真的没落地(2026-12-16)**。
    * 5 次快速回程里 4 次: `回程前光标=(1918,1006)` → `回程定位 (1907,188)` → 实测 `+3=(1894,1006)` —— **y 完全没变**(还是进入点), 只有 x 被手的物理余速带着左漂(-24~-85px); 并 1 次 `+3=(1895,832)` 落点正常(841)。
    * 结论: 不是「落地后被带飞」, 是**两次绝对注入(定位 + 基准定位)都没生效**。0.5.10 加: move_absolute 的 SendInput 返回值 `n=`、采样实测时刻 `t=[..]`(排除 GIL 拖慢误读)、`hider_shown=`(hider 是否还没收起)。

55. **0.5.10 实证 + 0.5.11 重试试验(2026-12-16)**。
    * 0.5.10 数据: 两次 `move_absolute` 的 SendInput 都返回 **n=1**(系统接受了), 采样时刻精确(t≈3/10/30/100/300ms, 排除 GIL 误读), +300ms 时 hider_shown=False —— 但 +3ms 光标 y 仍在进入点(如 期望123 实测730; 期望705 实测171)。**注入被接受却没落地**。
    * 快速回程的穿越时长 277/362/353ms; 慢速没问题。
    * 0.5.11: 若 +3ms 没落上 → 每 6ms 重试 `move_absolute(期望落点)` 最多 5 次, 记录每次读数; 并在 +3ms 读 `hider_shown3`。若某次重试落上 → 是短暂阻挡(重试即补偿/修复)。

56. **0.5.11 实证: 重试即落上 → 短暂阻挡; 0.5.12 把重试做成常驻落点守卫(2026-12-16)**。
    * 0.5.11 日志(23:03–23:04 几十次快速回程): +3ms 几乎都还在进入点, 但**6ms 间隔的重试第 1~3 次就落上**(如 期望771: +3=(1857,85) → 重试1=(1784,90) → 重试2=(1897,771)✓); hider_shown3 恒为 False(不是 hider 还没收起)。
    * 用户反馈「这次复现不出来了」—— 因为重试已经把落点纠正掉了。
    * 0.5.12: 去掉 0.5.8–0.5.11 的诊断采样, `_spawn_return_settler()` 成为常驻修复: 每 6ms 读一次 `_ret_place` 基准(随 dx/dy 更新), ±24px 内算落上, 否则重新绝对注入, 最多 8 次; 每次回程打一行 `回程落点核对 目标=(..) 光标=(..) retries=N OK`。
    * 未解疑点: 最初 1~3ms 内注入为何被挡掉(原因未查明, 已用重试补偿)。
    * 回归锁: tests/test_return_diag_log.py (setter 接线 + range(8) + 旧 verify 已移除)。

57. **0.5.13: 「大改后杂音常驻」的根因 —— BoundaryFader 的静音阈值 1e-3 把低音量音乐误判为静音(2026-12-17)**。
    * 用户线索: 大改(0.5.0)之前只是偶尔杂音、过一会自恢复; 大改之后杂音几乎常驻; 而且是**音量低时**才明显(用户 PotPlayer 调小音量才复现)。
    * 取证: 用 PotPlayer 放 clip10.wav(视频前 10s)、主机 loopback 录 120s; 取最后一轮完整播放(到达主机 gain 0.070)逐 20ms 窗、亚样本对齐比较:
      干净窗残差 −45…−69 dB, 但约 4 成窗口 −7…−29 dB; 这些窗口的波形是 **~5ms 的凹口**(幅度掉到 0.4×),
      残差与信号导数无关(不是相位抖动)。同一文件走 SoundPlayer(gain 0.708)时全窗干净; 主机本地播(不过桥)逐位一致(残差 0)。
    * 机制: `BoundaryFader._is_silent()` 用**固定绝对阈值** `silent_rms=1e-3` 按块判断"有没有声"。音量低时
      (到达主机 0.07×)音乐块 RMS 常落在 3e-4~1e-3 → 39% 的 2.5ms 块被误判为"静音" → 10s 内 静音↔有声 翻转 **591 次**
      → 每次翻转在块边界做 5ms 余弦淡入/淡出 → 常驻"沙沙"。
    * 排除: 重采样器单独喂 ratio=1.0002 重建误差 −82.7 dB(干净); 削波/欠载/重同步 计数在测试期间没变(不是水位/缓冲事件)。
    * 修法: `silent_rms` 默认 1e-3 → **1e-6**。真静音只有 agent 静音补包 / server 静音填充(全零字节, rms=0), 1e-6 足够; 再轻的音乐也远高于它。
    * 回归锁: `tests/test_boundary_fader.py::test_quiet_music_is_not_mistaken_for_silence`。
    * 待查: 为何 0.5 之后才"常驻"(fader 的 1e-3 阈值从 6a95eda 就存在) —— 0.5 重做后送进 fader 的块更碎
      (旧设计 ratio 摆动时会攒出大块, 块 RMS 被平均掉), 误判率显著升高; 未最终证实。

58. **0.5.14: 数据目录搬到程序所在目录 `<exe>\data`(2026-12-17, 用户要求)**。
    * 背景: 互传落盘(received)、config、logs 原来都在 `%LOCALAPPDATA%\ComBridge`(C 盘, 副机攒了 ~10GB)。
      用户要求"改成程序所在目录下, 单开一个数据目录"。
    * 新增 `com_bridge/paths.py`: `data_dir()` —— 打包 exe(sys.frozen) → `<exe 目录>\data`(可写才用,
      不可写回退 `%LOCALAPPDATA%\ComBridge`); 开发态(未打包) → `%LOCALAPPDATA%\ComBridge`(单测不变);
      `COM_BRIDGE_DATA_DIR` 环境变量可覆盖。
    * config.config_path / gui_log._log_dir / clip_transfer.default_recv_root / diag flags 全部改为从
      `data_dir()` 派生 → 打包后即 `<exe>\data\{config.json, logs, received, diag_*.flag}`。
    * 首次切换自动迁移: `config.load()` → `paths.migrate_from_legacy()` (新 data 没 config 而旧位置有 → 抄一份)。
    * 回归锁: `tests/test_paths_data_dir.py`(6 项)。

59. **0.5.15: 互传文件落位(粘贴)后自动清理 `received\` 暂存(2026-12-17, 用户要求)**。
    * 用户原话: "剪贴板传输的数据应该在落位后自行删除, 比如我从副机 copy 一个视频到主机的桌面,
      当视频落位桌面后, 就应该清理数据目录的传输残留。"
    * Windows 没有"粘贴完成"通知; 唯一可靠信号是**剪贴板延迟渲染**:
      `SetClipboardData(CF_HDROP, NULL)` + 剪贴板 owner 设成我们的隐藏消息窗口
      (`clipboard.py`: `_ensure_render_window` / `_render_wndproc`) → Explorer 粘贴时
      `GetClipboardData(CF_HDROP)` → 系统发 `WM_RENDERFORMAT` → 交出真 HDROP + 回调 `rendered(paths)`。
    * 清理(clip_transfer.py): `rendered` → 等"文件不再被占用"(CreateFileW 独占探测;
      Explorer 拷贝中 → ERROR_SHARING_VIOLATION=32 → 继续等) → 删批次目录; 小文件太快抓不到
      占用 → 8 s grace 后删; `WM_DESTROYCLIPBOARD`(剪贴板被换掉) → `cleared` → 立刻删;
      启动 `_prune_batches(keep=30)` 仍兜底。窗口失败 → 退回立即写入(旧行为)。
    * 回归锁: `tests/test_clip_cleanup.py`(4 项)。

60. **0.5.16: 「粘贴才传」— 复制只发清单, 对端粘贴时才拉文件(2026-12-17, 用户选定)**。
    * 用户问 "现在是复制一个文件的同时就开始直接传输么?" → 是(旧行为: Ctrl+C 立刻整份推,
      实测 366.7MB/7s) → 用户选「改成粘贴才传」。
    * 复制端: `ClipboardSync._send_files` 生成 fid → `register_outgoing(fid, entries)`
      (`_OUTGOING` 有界, 最近 8 份) → `pack_file_manifest(entries, fid=fid)` → 只发清单
      (server/agent `_on_local_files` 改 `tx.put(blob)` 不再带 entries)。
    * 接收端: ClipInbox 收到清单(saved 空) → `register_lazy_batch(...)` → emit
      `pack_paths(未来路径)` → clipboard.apply(延迟渲染, 文件尚不存在)。
    * 粘贴时: WM_RENDERFORMAT → **prepare hook** → `_on_files_prepare` → `pull_files`
      (连对端 CLIPBOARD_PORT, 发 `K_PULL + fid`) → 发送端 `ClipInbox._serve_pull`
      按帧回文件 → 落盘 → 才 `_set_hdrop_locked` 给 HDROP(大文件 Explorer 会等)。
      拉取失败 → prepare 返回 False → 不给 HDROP(粘贴失败, 再 Ctrl+V 重试)。
    * `server/agent._ensure_clipboard` 调 `set_peer_host(peer_host/host)`。
    * 兼容: 旧 eager 路径(saved 非空)保留; 顺手修 `_handle` ACK 竞态(ACK 改到落盘/emit 之后)。
    * 回归锁: `tests/test_clip_lazy.py`(5 项)。

61. **0.5.17: 修 0.5.16 的桌面锁死 + 传输进度浮窗(2026-12-17)**。
    * 用户实测: 副机复制视频 → 主机**只是右键**(没点粘贴)就触发传输, 且完成前**整个桌面
      无响应** 15s。根因: 资源管理器右键菜单会读剪贴板 CF_HDROP → WM_RENDERFORMAT →
      0.5.16 在回调里**同步**拉文件 → Explorer 的 UI 线程卡在 GetClipboardData → 桌面冻结。
      (Windows 无法区分"菜单读"与"粘贴": 任何 GetClipboardData 都触发延迟渲染。)
    * 修: `_on_files_prepare` 不再阻塞 —— 未就绪 → 起后台线程(`_pull_worker`)拉 + 立刻
      返回 False(Explorer 拿 NULL, 不卡桌面); 拉完 fetched=True, 再粘贴/右键才交 HDROP。
      `pulling` 标记防重复线程。
    * 新: 传输进度浮窗 `gui_windows.TransferWindow` —— 无边框置顶、鼠标旁、进度条+
      百分比+速度; 只在光标所在机的 GUI 显示(server: not edge.is_outside;
      agent: not _host_has_control); 完成显示"接收完成 · 可以粘贴了"2.5s 后隐藏。
      数据源 `clip_transfer.transfer_progress()`(active/name/done/total/speed/state/error/ts),
      `gui._poll` 每 0.5s 驱动。
    * 回归锁: `tests/test_clip_lazy.py::test_prepare_never_blocks` 等。

62. **0.5.18: 浮窗打磨 + 重新复制必刷清单(2026-12-17 用户要求)**。
    * 浮窗: 屏幕中央(不跟鼠标); 完成后右上角 ✕ 隐藏按钮(点了 `dismissed_ts` 记下,
      同结果不再弹); 完成 1.0s 自动消失(原 2.5s), 失败 5.0s。
    * 去掉 `ClipboardSync._send_files` 的文件摘要去重(名称+大小+mtime): 上一轮拉完/
      清理后对端剪贴板路径已作废, 重新复制同一文件必须发新清单(新 fid)。
      回归锁: `tests/test_clipboard_sync.py::test_files_recopied_resends_manifest`。

63. **0.5.19: 浮窗只在「真粘贴」时显示(2026-12-17 用户要求)**。
    * 右键菜单读剪贴板也会触发拉取 → 浮窗一弹出来用户就知道"只是右键也显示"。要求:
      仅 Ctrl+V 或右键后点"粘贴"才显示, 仅右键不显示(即便后台在传)。
    * `clip_transfer._is_paste_gesture()`: 最近 0.8s 有右键按下(或正按着) = 菜单读, 不算;
      否则算真粘贴。右键时刻: 20ms 轮询 `GetAsyncKeyState(VK_RBUTTON)` 的线程
      (server 有低级钩子但 agent 没有 → 统一轮询), 收清单时启动。
    * 进度 dict 新增 `show`: 收新清单重置 False; `_on_files_prepare` 判真粘贴才
      `_mark_paste()` → True; `gui._tick_transfer` 要 `show` 才显示。
    * 回归锁: `tests/test_clip_lazy.py::test_is_paste_gesture_window`,
      `test_window_shows_only_on_real_paste`。

64. **0.5.21: 拉取中来新清单 → 取消旧拉取并删干净(2026-12-17)**。
    * 用户问: A 复制 → B 右键(后台在拉) → A 再复制 → B 粘贴, 第一批会被清么?
    * 旧行为(0.5.20) 清不干净: 新清单 apply → EmptyClipboard → WM_DESTROYCLIPBOARD →
      `_on_files_cleared(旧路径)` → `_delete_batch` 直接 rmtree —— 旧批拉取线程还在写,
      Windows 删不掉正在写的文件 → 残留 + 已从 _PENDING 移除 → 孤儿。
    * 修: `_delete_batch(force=False)` 遇到 pulling → 置 `cancel` + `cancel_ev.set()`;
      `pull_files(cancel=)` 每帧前检查; `_pull_worker` 被 cancel → `_delete_batch(force=True)`;
      进度加 `token`, 旧拉取的 update/end 被丢弃。
    * 回归锁: `tests/test_clip_lazy.py::test_new_manifest_cancels_and_cleans_previous_pull`。

65. **0.5.22: 真粘贴时等拉完再交数据(2026-12-17 用户实测反馈)**。
    * 用户: 粘贴后进度窗出现、传完, 但文件不出现, 要再粘贴一次才出来。
    * 原因: 0.5.17 起 prepare 一律不阻塞 → 真粘贴也返回 False → 本次粘贴作废。
    * 修: `_on_files_prepare` 判为真粘贴时 `_wait_pull(batch)` 等 fetched → 返回 True
      → 立刻交 HDROP(一次粘贴即可); 非粘贴(右键菜单读)仍不阻塞走后台。
      (ClipRenderWnd 在独立线程 ClipRenderWnd 跑消息循环, 阻塞不影响 Tk 浮窗刷新)
    * 回归锁: `test_paste_waits_and_returns_true`、`test_prepare_never_blocks`。

66. **0.5.23: 全量审查修复(2026-12-17)**。三路并行 code review + 自审, 共修 26 处:
    * 剪贴板: pulling 卡死兜底 / 畸形帧长度守卫 / 超长数据拒收 / 句柄 finally 关闭 /
      manifest 上限与完整性 / 取消删除原子化 / sanitize 非法字符 + _safe_dest /
      read_frame 单帧上限 / _handle 重叠帧与失败批次清理 / clip_sync 不提前提交 seq 与哈希;
    * 控制通道: connect 必须收 HELLOACK 且失败关 socket / 新连接清旧会话状态 /
      beacon 防御 / _track_seq 迟到包算乱序 / hook 半装卸载;
    * GUI/配置/日志/音频: _poll try/finally / _put_log 非阻塞 / 自启 worker 兜底 /
      _on_start 防重入与 jitter 有限校验 / _stop_thread 复位 / _post_ui /
      config NaN 与锁 / data_dir 缓存与原子迁移 / 日志流加锁与 _live_path 时序 /
      audio 空指针与上限。
    * 回归锁: tests/test_review_fixes_0_5_23.py, test_clip_lazy.py 新增 2 项,
      test_paths_data_dir.py 新增 1 项。

67. **0.5.24: 粘贴手势严格化(2026-12-17 用户实测)**。用户报: 复制后鼠标移到另一台
    机器就直接弹传输窗; 一次粘贴贴不出文件、要等传输完了再贴一次。
    * 交互会话探针(root 计划任务跑在用户会话里): `cb.apply({FMT_FILES})` 后 5-18ms,
      `explorer.exe` 就来读 CF_HDROP(新增窗口也会读)。0.5.19 起"不是右键就算粘贴"
      把这次窥屏读当成了用户粘贴 → `_mark_paste` + `_wait_pull` 阻塞 → 弹窗 + 剪贴板
      被 explorer 那次打开的读锁住整个传输期 → 真的 Ctrl+V 贴不出 → 要贴第二次。
    * 修: `_is_paste_gesture()` 只认 Ctrl+V/Shift+Insert 或"3s 内右键过 + 左键刚点";
      `_on_files_prepare` 非手势 → 不拉取不阻塞; 真手势才拉 + 等 + 交 HDROP。
    * 回归锁: tests/test_clip_lazy.py::test_is_paste_gesture_requires_real_gesture。

68. **0.5.25/0.5.26: 大文件 / 放置细节(2026-12-17)**。
    * 0.5.25: MAX_FILE_BYTES 16→64GB(19.7GB 被拒); InputInjector 上报注入手势;
      render 日志(reader/set_ok/用时); rendered 仅 set_ok=True 时回调。
    * 0.5.26 根因: 0.5.25 日志 `render 交 HDROP ... set_ok=False 用时=378.53s` ——
      WM_RENDERFORMAT 里阻塞 378s 后 SetClipboardData 失败(Explorer/系统已放弃
      该延迟渲染请求, 剪贴板不再打开)。
    * 修: wndproc 最多等 1.2s; 等不到 → 放弃本次粘贴 + `_arm_autopaste`;
      拉完 `_maybe_auto_paste` 向原前台窗口补发 Ctrl+V(fetched 同步交数据);
      注入(转发)的 Ctrl+V 在未就绪时被吞掉(不响提示音);
      CLEANUP_GRACE_S 8→15s(跨盘复制/同名确认框别早删源)。
    * 回归锁: test_slow_pull_arms_autopaste_and_replays,
      test_injected_ctrl_v_swallowed_until_ready。

69. **0.5.27: 全量并行审查(6 子系统) + 修复 ~60 处(2026-12-18)**。
    * 子代理并行读完全部 21K 行(剪贴板/音频传输/键鼠钩子/server-agent/GUI/基础设施),
      我逐条核对后修复: 高: ClockRateEstimator 自锁死、COMError 漏捕、文本口径不一致
      清空剪贴板、清理竞态、autopaste 全局态、tray HBITMAP 泄漏、HWND_MESSAGE 收不到
      TaskbarCreated、看门狗复位不全、_force_release 冷静期顺序、agent 重连旧 ClockSync。
    * 中: 传输缓冲/常量/边界、多屏比例互逆、RAWMOUSE 绝对包、ShowCursor 计数、
      relay key-up 补发、PanicCombo 复位、接收端 K_FILE_DATA 边界、清单上限、
      sanitize_name/collect_sources 边界、文本去重哈希、句柄泄漏、心跳日志节流等。
    * 未改项(记录取舍): sample() None 语义、CF_HTML 偏移、on_sync、渲染器启动异常日志。
    * 回归锁: tests/test_review_fixes_0_5_27.py + 既有断言更新。

70. **0.5.28: 第二轮交叉复审(2026-12-18)**。
    * 复审 0.5.27 的 diff + 重读改动文件 → 修 14 处: 高(KY_UP 补发被 is_outside 门槛丢、
      主题切换窗口消失、lb 兜底写坏、看门狗代次、write 异常丢 _pending、提权 cwd)、
      中(seq 后提交、清单超限走 ACK+drain、swallow 只认当前批次、prepare 超时竞态、
      accept 独立线程、FILE_END/size 校验、_render_pending 清空、RawInput 引用计数、
      真实连接态、心跳剪贴板同步、hook 回调去锁、beacon 竞态、tools _stop 残留)。
    * 回归锁: tests/test_review_fixes_0_5_27.py 增 2 项; 全量 1058 passed。


### 开机自启(静默, 不需要管理员)

**要求**: 注册自启的整个过程必须静默, 不能出现需要用户确认的步骤。

**实现**: `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 注册表项
(`com_bridge/autostart.py`)。它属于当前用户, 读写**不需要管理员权限**,
也不弹任何窗口; Windows 在用户登录时自动执行。

操作(全程 GUI 内): 启动 `com-bridge-gui.exe` → 点状态横幅右侧的
**「开机自启」**按钮, **即时生效(实测 <50ms)、无任何弹窗**。再点即关闭。

**静默启动**: 登记的命令带 `--autostart` 标志, GUI 启动后**只创建托盘图标
并自动拉起上次的角色, 不显示主窗口**(`ComBridgeGui(start_hidden=True)` 在
`mainloop` 之前 `withdraw()`)。左键托盘图标可随时把窗口调出来。
顺带一个好处: 窗口不映射就不会抢前台 —— 而"本进程窗口是前台"恰好是键盘
低级钩子失效的唯一原因(见 `gui._release_focus_for_hook`)。

> 旧版本登记的是**裸 exe 路径**(与双击启动完全一样, 登录后窗口直接弹出)。
> `autostart.migrate_command()` 在每次 GUI 启动时检查并改写一次, 所以升级
> 后不需要用户手动关开自启开关 —— 否则会出现"改了但看起来没生效"。

**为什么不用计划任务**: 旧版本用「计划任务 + RunLevel Highest」追求与
Deskflow 同级提权, 但**创建最高权限计划任务在 Windows 上必然弹 UAC** ——
这是系统安全边界, 绕不过, 与"必须静默"的要求直接冲突, 因此已移除。

**代价(已知)**: HKCU Run 启动的是**普通权限**进程。本项目运行时并不
依赖管理员: 低级键鼠钩子、WASAPI 环回采集、光标控制、UDP/TCP 通信
在普通用户会话内都可用。唯一受限场景是"需要吞掉**其他提权窗口**
(如以管理员运行的程序、UAC 界面)的按键"时可能被 UIPI 拦截 ——
若确有该需求, 手动以管理员身份运行本程序即可。

> 旧版本注册过的计划任务 `ComBridgeElevatedAutostart` 若仍存在, 会在
> 登录时与 Run 项同时启动。本项目有**单实例互斥**, 第二个进程会立刻
> 退出并唤起第一个窗口, 不会双开。移除该任务需要一次管理员权限,
> 程序会在**已提权时自动顺手清理**, 未提权则静默跳过。

> 若主机上仍要保留 Deskflow: 两者抢同一个键盘钩子与右边线, 建议二选一
> (`Stop-Service Deskflow`; 或 Com Bridge 提权自启后, 至少不吃优先级亏)。

### 副机等待主电脑(开机自启的握手顺序)

两台机器都开机自启时, **副机几乎总是先到**(主板自检+登录 + 主机也要走一遍)。副机在冷启动路径上**必须等待**, 而不是一次连不上就报错。

| | 旧行为 | 现在 |
|---|---|---|
| 首次 `ControlClient.connect()` 失败 | `raise RuntimeError` → 界面"启动失败", 用户得手动再点一次启动 | 进入**等待**状态, 指数退避(1→2→4→5s 封顶)重试 |
| 界面 | 停在"启动失败" | `等待主电脑…(已等 Ns, 探测 M 次)`, 托盘提示同步 |
| 停止按钮 | 不可用(角色还没构造完) | = **取消**本次启动(归类"已取消", 不是失败) |
| 没填 IP 时 | 一次广播搜不到就错 | 反复搜索主电脑广播 |
| 上限 | —— | `wait_for_host_s`(默认 **0 = 一直等**; CLI `--wait-for-host <秒>`) |

实现要点:

* 等待发生在 `Agent._wait_control()` / `_wait_discover()`, 状态经 `Agent.host_wait_state()` 暴露给 GUI。
* **GUI 的 20s 启动超时看门狗必须让路**: 否则等待会被判成"启动超时(>20s), 已复位", 也就是用户看到的那句"直接报错"。`_check_watchdog` 先查等待状态, 命中则把计时基准往后挪并放开停止按钮。
* 取消用独立异常 `HostWaitCancelled`(继承 `RuntimeError`)区分"用户取消"与"真失败"; GUI 据此显示灰色"已取消"而不是红色"启动失败"。
* 取消/超时都会**清空等待状态**并收紧已构造的资源(半启动的角色由启动线程 `stop()` 收拾)。

实测(`tools/verify_startup_wait.py`, 主机延迟 2.5s 才起来): 副机等待 **3.1s 后自动完成握手**(版本协商 + 对时), 按停止后 **1.47s** 退出且归类为"取消"。

### 指针速度档位(SPI_SETMOUSESPEED)的实测结论

"副机鼠标明显比主机快"的排查中, 实测确认: **速度档位(设置里 1..20 的滑块)对注入位移毫无影响** —— speed=1/5/10/15/20 下同一注入的位移都是 1.000 倍; 只有**加速**会放大注入(2.29 倍), 已由决策 16 补偿。
因此若两台手感仍有差异, 主因通常是**两台的 DPI 缩放不同**(缩放更高的一侧, 同样的物理移动占更多逻辑像素, 观感即"更快"), 与代码无关, 需要在 Windows 显示设置里对齐; 可用 `tools/diag_secondary_speed.py` 在副机上复核(它会打印增益、DPI 缩放与加速度对照)。

### 穿越期间的逃生通道: Ctrl+Alt+Esc

穿越期间本机**几乎没有可用的输入通道** —— 这不是 bug, 而是"控制权交给副机"的必然结果:

| 通道 | 穿越期间的状态 |
|---|---|
| 键盘 | 低级钩子吞掉除 Caps/Num/Scroll 外的**所有**键(含 `Win`、`Alt+Tab`、`Ctrl+Shift+Esc`) |
| 鼠标 | hider 窗口 `SetCapture` 捕获, 点击**不落到任何应用**(含托盘图标) |
| 光标 | 隐藏 |

因此"退出穿越"唯一的正常依据是**副机回传的回程信号**。若触发条件出错(例如在远程桌面/全屏程序里把光标推到屏幕边), 而副机又活着(心跳正常 → 失联看门狗不触发), 用户就会**没有任何自救手段**。

为此增加两个保底机制:

1. **`Ctrl+Alt+Esc` = 强制收回控制权**(`hook.PanicCombo`)。判定发生在低级钩子回调里 —— 不能用 `RegisterHotKey`, 因为 relay 期间 `Ctrl`/`Alt` 本身也被我们吞掉, 系统输入状态里没有它们, 热键反而不会触发。该组合键只在**穿越态**下生效, 常态按到它没有任何副作用。
2. **失联/桌面切换/逃生键之后的冷静期**(`Server.ENTRY_LOCKOUT_S = 2s`): 强制交回后两秒内忽略越界判定。缺了它会出现"抢控制权抖动"——交回后 100ms 又被同一个贴边动作抓回去, 每秒一次地抢前台 + 建全屏窗 + 捕获 + 隐藏光标, 全屏程序被反复打断。

另外, hider 抢前台加了两道刹车(`CursorHider._steal_disabled`), 因为"永不放弃焦点"对全屏程序是灾难性的:

* 前台是**别的进程的全屏窗口**(游戏 / 远程桌面客户端 / 播放器)时**不抢**。代价是本轮光标可能保持可见(隐藏依赖前台), 收益是不会把别人的全屏画面打断成黑屏。
* 连续抢 3 次仍抢不到(有程序比我们更凶)就放弃本轮, 不做无限抖动。

> ⚠ `Ctrl+Alt+Del` 是 Windows 的 SAS, 不经过任何用户态钩子, 所以它**永远**能救场 —— 忘了组合键时按它即可。

### 交接区去抖: 一轮穿越只回传一次(2026-10-22)

用户报"副机指针靠近回主机的那条边时被吸过去、拉不出来"。真机日志给出了量化答案: 副机日志 886 行里有 **712 行**是同一句 `光标离开回传边`, 同一手势最多在 **42ms 内触发 145 次**。

原因是回传分支没有去抖。`_at_return_edge` 一旦成立就会持续成立(光标贴着边、状态机仍是 outside), 于是主机在收到第一个回程包之前发出的**每一个**事件都会再走一遍回传:

* 每个事件都回传一条位移 → 主机在绝对定位之后又被追加注入 145 条位移, 而它的物理鼠标早已实时走过同样的路程 → 回程瞬间指针猛窜;
* 每个事件都调 `hider.hide()`, 而单次 hide ≈ 50ms(全屏定位 + 抢前台 + 抓捕获 + 两次 ±1px 注入 + 两个 sleep)→ 145 次 ≈ **7 秒**。这期间 hider 线程一直在重设前台/捕获, 用户重新进入副机时 `show()` 排在几十个 hide 后面 → 光标迟迟不出现、出现时又落在离边 12px 处。

三处修正:

1. **回传去抖**(`Agent._returned` / `RETURN_STALE_DRAIN_S = 0.35s`): 同一轮穿越只回传一次, 之后积压的陈旧位移直接丢弃并计数(`events_dropped_stale`)。0.35s 之后自动解除 —— 万一回程包丢了、主机没接管, 副机必须能恢复注入, 否则会**永久吞掉**输入。
2. **`CursorHider._do_hide` 幂等**: 已隐藏就直接返回。维持隐藏本来就是保活定时器(100ms)的职责, 重复 hide 只有代价。
3. **键盘钩子自检搬到后台**: `probe_keyboard_hook()` 要轮询等最多 0.5s, 原先在 `_acquire_control` / `_release_control` 里**同步**执行, 而这两个方法分别跑在原始输入回调线程和输入接收线程上 —— 每次越界 / 交还都要把输入管线堵一次, 排队的事件随后一次性倒给副机(指针先僵住再猛窜)。改为 `_spawn_kbd_verify` 后台线程(单飞), 并且**先恢复光标再复核**(探针判据与"本进程是否前台"强相关, hider 还占着前台时问它必然假失败)。

### 交接几何: "一碰就走"是硬要求(2026-10-22 定稿)

* 进入落点固定为**离边 12px**(`input.ENTRY_JUMP_ZONE_PX`, 照搬 Deskflow 的 avoidJumpZone): 日志里是 `交接定位 -> (12, y)`, 回程是 `回程定位 -> (1907, y)`(1920-1-12)。
* 回传触发是"光标真的顶到最外几列(`EDGE_TOLERANCE = 2`)且方向朝主机", 副机侧 `confirm_frames = 1`(一击即走), 主机侧 2。
* **副机回主机必须一碰就走**。曾经试过"必须推过边界 24px 才回传"(想避免手一抖就弹回主机), 已按用户要求撤销 —— 那个方向把边缘变成了"要费力顶出去"的墙。误触改由**去抖**(`RETURN_STALE_DRAIN_S`, 一轮穿越只回传一次)承担。

### 边缘粘滞的真凶: 注入坐标归一化在宽桌面上丢像素(2026-10-23 结案)

前几轮一直在判定逻辑里找原因(去抖 / 推距 / `confirm_frames`), 都没打中。打开逐事件日志后直接拍到:

```
[agent][edge] inj dx=1 dy=0 (14,771) -> (14,771)
[agent][edge] inj dx=1 dy=0 (14,771) -> (14,771)
...（连续几十条, 整整 1.5 秒）
```

**每一帧都请求 +1px, 光标一步没动**。这不是判定问题, 是注入坐标的量化问题。

反推 Windows 对 `MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK` 的反变换(在 1920 宽的屏上逐个定点值实测, 与 floor 模型逐个吻合):

```
px = floor(val * extent / 65536)
```

正向原来用 `round(pos * 65535 / (extent - 1))`(照搬 Deskflow)。它在 1920 宽的屏上只错 **7** 个像素, 但在副机 **4480×1600** 桌面上错 **39** 个 —— 相邻像素被压到同一个定点值:

```
x=13 -> val=190 -> floor(190*4480/65536) = 12   (目标 13, 落回 12)
x=15 -> val=219 -> floor(219*4480/65536) = 14   (目标 15, 落回 14)
```

`move_relative` 读到 14、目标 15、落回 14 …… **永远原地不动**; 只有攒够较大位移("用力拉一下")才跳到下一格。而进入副机的落点正好在 x=12~24, 最先踩到的就是 13/15 这两个坏点 —— 所以症状集中在边缘, 且"往主机走顺畅(绝对定位一次到位)、往副机里粘滞(逐个相对位移, 被量化吃掉)"。

修法: 正向改成**向上取整**, 成为 Windows 反变换的精确逆:

```
val = ceil((pos - origin) * 65536 / extent)
```

`tests/test_injection_roundtrip.py` 对 1920/4480/3840/2560/7680/1366 等宽度**逐像素穷举**验证往返无损(旧公式在 4480 上丢 39 个像素的对照也保留在测试里)。

### 边缘"慢移不动"的真正原因: 进入判定要求"连续两帧外向"(2026-10-22 结案)

用户报"光标在副机靠主机那一侧的边缘附近, 往副机里**慢慢**移动离不开边缘, 用力拉才行; 副机桌面左侧的快捷方式极难点"。主机日志给出了量化证据:

```
17:38:19.998 收到回程信号
17:38:20.001 回程定位 -> (1907,526)      ← 光标复位到离边 12px
17:38:20.255 光标越界 -> 交接 (1917,526)  ← 0.25 秒就重新进去了
...
17:39:11.273 回程定位 -> (1907,518)
17:40:07.097 光标越界 -> 交接 (1919,587)  ← 这次用了 55.8 秒
```

同一条边、同一个人、同样 12px: 有时 0.25 秒, 有时 55.8 秒。副机侧的逐事件记录显示注入完全正常(`inj dx=-8 (160,784) -> (152,783)`), 所以不是注入问题。

根因在主机侧进入判定的两个细节叠加:

1. `Server._start_input` 里 `EdgeDetector(confirm_frames=2)` —— 要"连续 2 帧抵边"才进穿越态;
2. `_on_input_event` 只在 `_is_outward(dx) > 0` 时才把位置喂给探测器, 而**任何 `dx <= 0` 的事件都会把 `_streak` 清零** —— 包括 `dx=0` 的纯竖直/静止报告。

鼠标按固定频率上报, **慢慢移动时绝大多数报告是 `dx=0`**(位移不够一个计数), 夹着偶尔的 `dx=+1`。于是:

| 手势 | 事件序列 | 结果 |
|---|---|---|
| 快甩 | `+30 +28 +31 ...` | 连续满足, 一两帧就过去 |
| 慢移 | `0 0 0 +1 0 0 0 0 +1 0 ...` | 每次 `dx=0` 都把 streak 归零, **永远凑不齐连续两帧** |

而副机回传侧一直是 `confirm_frames=1`(一击即走), 所以"往主机走正常, 往副机里走发涩" —— 与用户描述完全一致, 也解释了为什么"用力拉才行"。

修法: 主机侧 `confirm_frames=1`, 与回传侧对称 —— 光标真的抵到最外几列(`EDGE_TOLERANCE=2`) + 一次外向位移, 立刻过去。

> 排查过程中还顺手修了一处**原则性错误**(虽非本次根因): 副机交回控制权后, 它的"本机物理指针通道"仍会把自己的指针移动转发给主机, 而主机收到后是 `move_relative` 注入到**自己的光标**上 —— 等于用副机的设备去驱动主机光标, 与用户的物理鼠标对抗。现在用 `Agent._host_has_control` 在交回后一律丢弃(实测真机该通道事件数为 0, 所以它只是潜在的隐患, 不是本次现象的原因; 丢弃次数会打日志便于确认)。

> ⚠ **事故记录(2026-10-22 19:16)**: 第一版取证代码写成"命中诊断就交给 `_diag_inject`, 由它在内部完成注入", 而它在行数配额(6000)用满后 `return` —— 于是配额一满, **边缘附近的所有位移被静默丢弃**。1000 事件/秒下 6000 行只要几秒, 所以每次重启后边缘只正常几秒, 用户看到"一进副机指针就卡死不动"(日志里连按 4 次 Ctrl+Alt+Esc 逃出)。
> 现在注入与诊断是两条独立语句, 且**注入在前**: `inj.move_relative(...)` 无条件执行, 诊断函数只读光标位置写日志, 永不改动光标; 新增 4 项测试锁死这个不变量。教训: 任何"为了排障"挂在输入热路径上的代码, 一旦能做条件分支, 就会改变行为。

### 全屏程序(游戏)时禁止穿越(2026-10-22 用户要求)

用户原话: "主机在游戏中鼠标还是能穿梭到副机上。我需要游戏中这种情况时主机的鼠标靠近边缘也不要穿梭。"

前台窗口是**别的进程的、覆盖整个虚拟桌面**的窗口时(游戏 / 播放器 / 远程桌面), `Server._on_input_event` 在"抵边计数"之前就返回, 连计数器都不累, 退出游戏后从干净状态开始:

* 判定复用 `CursorHider` 那套 `is_foreign_fullscreen`(已抽成 `cursor.py` 的模块级函数, 两处共用一套判据): 排除外壳窗口(`Progman`/`WorkerW`/`Shell_TrayWnd`), 用"覆盖整个虚拟桌面"而不是"等于某块显示器", 所以单块屏上的最大化窗口**不会**被误拦(那是正常办公场景), 而无边框全屏游戏**会**被拦;
* 结论按 `GAME_BLOCK_CHECK_S = 0.2s` 缓存, 不在输入热路径上反复查前台窗口;
* 只拦**主机 -> 副机**的进入方向: 用户已经在副机上时要回主机, 仍然一碰就走。

### 边界现场取证(排障用, 平时零开销)

```powershell
# 开启(改完重启两台的程序生效)
New-Item "$env:LOCALAPPDATA\ComBridge\diag_edge.flag" -ItemType File -Force
# 关闭
Remove-Item "$env:LOCALAPPDATA\ComBridge\diag_edge.flag"
```

等价的环境变量是 `COM_BRIDGE_DIAG_EDGE=1`(文件开关是为了能远程给副机开 —— 它的程序由计划任务拉起, 改环境变量不方便)。

开启后, 光标距跨越边 60px 内时逐事件记录(上限 6000 行):

| 侧 | 日志 | 能证明什么 |
|---|---|---|
| 主机 | `[server][edge] dx=.. 光标=(x,y) 穿越=..` | 物理位移有没有到、判定处于什么状态 |
| 副机 | `[agent][edge] inj dx=.. (x0,y0) -> (x1,y1)` | 注入前后光标到底有没有动 |

### 输入积压合并: "手停了光标还在追"的根因(2026-10-23 结案)

输入事件走 UDP。消费端一时跟不上时，事件堆在内核接收缓冲（默认 64KB，
一条事件 19 字节，约可存 3400 条 ≈ 3 秒量）。旧实现**逐条取出逐条注入**，
于是排空速度被"单次注入耗时"卡住。

实测（副机 0.4.6 埋点，`diag_lat.flag` 开启）：

| 量 | 实测值 | 含义 |
| --- | --- | --- |
| `注入均` | **1.01 ms** | 单次 `SendInput`(含 ctypes 开销)的代价 |
| `峰` | **15.8 ms** | 系统抖动时的最坏值 |
| `接收` | 797 /s | 主机鼠标上报率（常见 800~1000） |
| `最大积压` | 39 条 | 单批内堆积的事件数 |

800~1000 事件/秒 × 1ms/次 = 消费端**正好饱和**，任何抖动都会落后；
落后期间事件继续堆，只能慢慢排空 —— 表现为光标追逐手指、一顿一顿。

修复（`transport.coalesce_moves`）：收一条后先 `select(...,0)` 探积压，
有就继续攒（上限 `MAX_DRAIN=64`），再把**相邻位移合并**成一条注入。

- 落点等价：k 条相邻位移 == 1 条 (Σdx, Σdy)；时间戳取链尾；
- **只合并相邻移动**：`[移动, 点击, 移动]` 的顺序即语义，跨越合并会把点击落点搞错；
- 无积压时逐条交付，与旧版完全一致（不引入额外延迟）；
- 流一停（`recvfrom` 超时）立刻 flush 批尾，避免最后几条等下一条事件才生效。

> 为什么"只有副机某块屏迟滞"：每轮穿越的光标都从**进入边**（在 2560 屏上）
> 开始，先背着这段积压跑；等移动到 1920 屏时积压已排空。与那块屏的像素/缩放无关。

## 剪贴板: 文字 / 图片 / 文件(0.4.2 重做, 对照 Deskflow 源码)

### 照搬 Deskflow 的三件事

读了 `tools/deskflow_full/src/lib/deskflow/{IClipboard.h,Clipboard.cpp,StreamChunker.cpp,ClipboardChunk.cpp}`
与 `src/lib/platform/MSWindowsClipboard*.cpp` 之后, 确认它是这么做的:

| 方面 | Deskflow 的做法 | 我们对应 |
|---|---|---|
| 规范化格式 | `IClipboard::Format` 只有 Text(=0)/HTML(=1)/Bitmap(=2), 各端自己转换 | 同值同序, 另加 Files(=3)(桌面复制文件是 CF_HDROP, Deskflow 没有) |
| Bitmap 规范 | **BMP 去掉 14 字节文件头**, 即裸 DIB(BI_RGB), 直接 `SetClipboardData(CF_DIB)` | 改成裸 DIB(之前错传了带文件头的 BMP) |
| 传输 | **TCP**, `StreamChunker` 的 `g_chunkSize = 512 * 1024`, `ClipboardChunk` 用 start/data/end 三种标记, 有序流所以不需要序号重传 | 同结构, 单独一条 TCP 通道(`clip_transfer.py`) |
| 序列化 | `IClipboard::marshall`: `u32 格式数` + 每个 `u32 id + u32 长度 + 数据` | 照此实现(`clipboard.marshall/unmarshall`) |
| 防回环 | 注册 `"Deskflow Ownership"` 剪贴板格式, 写入时一并设置, 采样前查它 | 注册 `"Com Bridge Ownership"`, 原来的"写后 1.2 秒不采样"降为兜底 |

### 为什么要换掉原来的 UDP 分块

原来剪贴板走 UDP, 1000 字节一块 + 逐字节位图重组, 上限 8MB。那是为**小文本**设计的:

* 4K 截图的裸 DIB = 3840×2160×4 ≈ **33MB** = 33 万个包, 逐字节位图还要再吃 33MB;
* 文件动辄几百 MB, 丢任何一块整份作废, 用户只能重来;
* 接收端缓冲只有 4MB(之前为 8MB 文本调到这个值), 大内容必溢出。

换成 TCP + 512KB 分块后, 顺序/可靠/流控都由内核负责, 代码里不再需要序号、位图、限速。

### 文件传输(Deskflow 这块其实没实现)

`ProtocolTypes.h` 里 `kMsgDFileTransfer` / `kMsgDDragInfo` 都明确标了
**"@deprecated File drag and drop is no longer implemented."** —— 也就是说
Deskflow 的拖放文件传输已经废弃, 没有可直接照搬的代码。我们只沿用它的
**消息语义**(先发清单, 再按文件逐个发内容)并扩展成支持文件夹:

```
DDRG 语义(清单)  -> 剪贴板内容的 files 格式 = JSON: [{"name": 相对路径, "size": 字节}]
DFTR 语义(内容)  -> 同一 TCP 连接上, 每个文件: FILE_START(序号, 字节数) + DATA* + FILE_END
```

接收端强制三道安全边界(不能信对端): 路径消毒(拒 `..`/绝对路径/盘符/保留名/超深
路径)、总量上限(2GB)、落盘到 `%LOCALAPPDATA%\ComBridge\received\<时间戳>\` 且只保留
最近 30 批。文件写完才设 `CF_HDROP`, 用户自己粘贴才生效 —— 我们从不执行任何东西。

### 剪贴板为什么同时给 PNG 与 CF_DIB(2026-10-23 审查项 #4)

有些程序只把图放进注册格式 `"PNG"`(`RegisterClipboardFormatW("PNG")`),
不提供 `CF_DIB` —— 只认 `CF_DIB` 的实现对这类图**一张都采不到**。
采样因此改为: 有 `"PNG"` 就用它(体积小一个数量级, 传输更快), 否则回退 `CF_DIB`。

接收端两种都写:
* 注册的 `"PNG"` —— 现代程序(浏览器/Office)优先读它;
* 由 PNG 解出的 `CF_DIB` —— 只认位图的老程序(画图等)照样能粘。

线上格式 id 新增 `4 = png`, 老 id 不变(向后兼容)。

### 传输进度与中止(审查项 #5)

`push_clipboard(..., on_progress, cancel)`:
* 进度回调由 `ClipOutbox` **节流**(时间 ≥0.5s 且进度 ≥1% 才打印一行);
  "或"的写法在 1% 步进下每次都会通过, 一个 200MB 传输能打几百行 —— 实测踩到。
* `cancel` 是 `threading.Event`, 在**分块边界**检查(512KB 粒度),
  所以中止延迟 ≤ 一个分块; `ClipOutbox.stop()` 会置位, 停止服务即中止在途传输。
* 上限 2GB → 16GB: 原数字是随手定的门槛, 不是技术限制;
  真正的限制是"单批一次性传完, 没有断点续传"(未实现)。

### 自动更新: 只提示, 不自动替换(审查项 #7)

运行中的 exe 被 Windows 锁住, 自替换的标准做法是
"下载到临时目录 → 起一个替换进程 → 自己退出再替换"。这条路一旦失败就是
"程序打不开", 而本程序还会被计划任务/自启拉起 —— 失败会被放大。
所以只做: 查 GitHub Release(6 小时一次, 缓存进 config.json) →
比较版本 → 底栏提示 + 可点击打开 Release 页 → 日志留一行。
查不到(离线/限流/代理)完全静默, 不在界面上留红字。

### 为什么没有 Windows 服务级自启

Windows 服务跑在 **Session 0**, 那里没有交互桌面: 拿不到光标坐标、
无法 `SendInput` 到用户会话、也建不了托盘图标。本程序的三个核心
(输入捕获/注入、光标隐藏、托盘)全在交互会话里, 所以服务化在本场景不可行。
等价且正确的做法是**登录触发的计划任务 + RunLevel Highest**,
程序里已有这个开关(`elevated.py`)。

### 发送文件必须"全共享"打开, 否则会挡住用户的剪切/移动(2026-10-25)

`push_clipboard()` 原来用 `open(src, "rb")` 读源文件。Python 在 Windows 上以
`_SH_DENYNO` 打开, 共享 READ|WRITE, **不含 DELETE**; 同卷移动 = rename, 需要
DELETE 权限 -> 传输期间资源管理器报"文件正在使用"(WinError 32)。

实测(本机):

| 打开方式 | 传输期间 `os.replace` |
| --- | --- |
| 普通 `open()` | `PermissionError [WinError 32]` |
| `FILE_SHARE_READ|WRITE|DELETE` | 成功, 且移动后仍能从原句柄读完 |

因此改用 `CreateFileW` + `msvcrt.open_osfhandle`(见 `clip_transfer.open_shared_read`),
整套属性: 全共享、句柄随文件走(改名后继续读同一份数据)、失败退回普通 `open`。
配套: 源文件在采样后消失时**整批中止**(不留半截文件); 接收端把"对端中止"记为信息而非错误。

### 开机自启的两条路径必须都带静默标志(2026-10-26)

| 路径 | 注册者 | 动作 |
| --- | --- | --- |
| HKCU\...\Run | `autostart.py` | `"<exe>" --autostart` |
| 登录计划任务(最高权限) | `elevated.py` | `gui --autostart` |

计划任务这条当初漏了标志 -> 登录后弹 GUI(用户报障)。另外 `USERDOMAIN` 在
工作组机器上是 `WORKGROUP`, 拼 `New-ScheduledTaskPrincipal -UserId` 会
`0x80070534`, 必须退回 `COMPUTERNAME`(见 `elevated._full_user`)。
旧任务不会自己变: 启动时后台自检, 已是管理员就就地重注册(自愈), 否则提示用户。

### 握手探测: 固定 5 秒一格, 且必须从"发起时刻"算(2026-10-26)

"退避上限 5s" ≠ "每 5s 一次": `ControlClient` 默认 5s 超时会让连接尝试自己阻塞,
叠加后实测 6.5~9.5s。现在 `Agent.retry_delay(elapsed)` 补满到 5s 一格,
探测用 1s 短超时, 握手成功后恢复正常超时。广播发现与断线重连同一节奏。

## 已知限制

* 仅在**单机自环**下验证过全部纯逻辑单元; 双机端到端(真实网络延迟、晶振偏差、UIPI/权限差异)已在用户的两台真机上长期运行(音频到达率 48kHz、输入转发与会话锁均实测), **但"另一套 KVM/远控软件同装"的场景仍未覆盖** —— 见下条。
* 端口为**独占绑定**: 同一台机器上不能同时跑两个 server(或两个 agent)。控制/音频/输入端口被占用时会立刻报错提示"可能已有另一个 Com Bridge 实例在运行", 而不是静默失败。
* 键鼠共享假设键鼠物理接在主电脑上; 副电脑自己的键鼠仅在同时操作时生效, 没有做仲裁。
* 全链路要求两端采样率一致(通常都是 48kHz); 不一致时该路会被丢弃而非重采样(`peer_rejected` 计数)。
* 约 60ms 的固定延迟来自抖动缓冲, 对视频/音乐无感, **竞技游戏不可接受**; 游戏音频建议留在本机渲染。
* 注入提权窗口(UAC/管理员程序; 任务管理器、ThrottleStop 等)需要本程序也以管理员运行 —— 否则 UIPI 会静默丢弃注入(见决策 44)。在界面里开启「管理员权限」即可(见决策 46)。
* 未加密, 仅适合可信局域网。
* **对称 NAT 下打洞会失败**: 双向心跳能穿透常见的锥形 NAT(含家用路由器与 OpenWrt 默认 masquerade), 但若两端都在严格对称 NAT 之后则无法建立直连。此时应把两台机器放在同一网段(或让副电脑走桥接而非 NAT)。
* 网络诊断: 若鼠标过不去, 先看 GUI 的"控制权 / 转发 / 已发 / 收到 N 包"几项 —— 它们能把故障定位到"没收到物理输入"、"判定没触发"、"发不出去(地址/防火墙)"还是"收到了没解出来"。

## 测试

```powershell
python -m pytest tests/ -q      # 744 项: 协议/对时/缓冲/混音/越界几何/方位/位置映射/钉住公式/钩子控制/加速补偿/RAWMOUSE 布局/卡键防护/键盘钩子自产/钩子回调廉价性与重装自愈/键盘钩子单独死亡检测/交还复核(盲区)/链首抢占机制撤除锁定/GUI日志与自诊/GUI管理员自启(命令行tag/子进程分发/rc判定)/前台抢占(不信返回值+重试)/DPI 感知/注入时间戳判据/三项 BUG 回归/逃生通道(Ctrl+Alt+Esc)/强制交回冷静期/交接去抖(陈旧位移丢弃+hide幂等)/自检异步化/边界现场取证开关/本机漂移不驱动主机光标/慢推进入(confirm_frames=1)/诊断不得改变行为/全屏程序禁止穿越/注入坐标往返无损/剪贴板图片与文件/全屏前台不抢焦点
python -m com_bridge.cli selfcheck
```

> ⚠ 活体验收(涉及真实光标的 `verify_pin.py` / `verify_hider.py`)**必须在没有其它 KVM 的桌面上跑**。
> 实测踩到: 开发机上跑着 Deskflow 本体时, 它会在屏幕边缘抢占光标并把它移到自己算的中心
> (Deskflow 的 `deskLeave` 调 `deskMouseMove(m_xCenter, m_yCenter)`), 于是"推到边缘再读回坐标"
> 这类测量全部失真(实测 `SetCursorPos(1919,540)` 之后读到 `(960,540)`)。
> `verify_pin.py` 自带环境探测: 检测到 Deskflow/synergy/barrier/input-leap 或边缘被拽走时,
> 纯数学层照常判定、活体层报 **SKIP**(失败的是测量环境, 不是代码)。

独立验证工具(`tools/`, 单机可跑, 双机部署前建议全部过一遍):

| 工具 | 验证什么 |
|---|---|
| `verify_audio.py` | 音频权威验收: spy write 流, 断言稳态零波形断裂、音调正确 |
| `verify_all_events.py` | **全事件类型贯通**: 协议往返 + 分发覆盖 + 真实注入(鼠标移动/五键/滚轮/键盘/扩展键/组合键) |
| `verify_button_forward.py` | **点击/滚轮/键盘能否产出并带标记转发**(用实测字节驱动生产代码, 不依赖物理设备) |
| `verify_hook_e2e.py` | **低级钩子端到端**: 吞掉本机物理点击、放行带标记的回程注入、`stop()` 后恢复 |
| `verify_capture_rawinput.py` | 捕获(hider)与 RawInput 互不干扰(证明 SetCapture 只影响窗口消息) |
| `verify_pin.py` | 钉住注入: 归一化公式对齐 Deskflow + 幂等 + 顶墙漂移对比(环境感知) |
| `verify_hider.py` | 光标隐藏: hider 线程**接管鼠标输入**且 `ShowCursor` 计数器为负 |
| `verify_bug2_cursor.py` | **BUG2 验收**: 用 `GetCursorInfo` 直接判定光标可见性 —— hide() 后、60 次注入移动期间都必须**不显示**, 且物理移动仍能恢复 |
| `verify_bug3_return.py` | **BUG3 验收**: 去程按比例进入(误差 ≤1px) + 回程落点**跟随副机实际位置**(而非停在钉住点) |
| `verify_hook_loop.py` | **BUG1 验收**: 钩子线程消息循环真的分派 `WM_APP_KEY`/`WM_APP_REINSTALL`(hwnd=NULL 的消息必须显式处理), 重装后钩子仍可用 |
| `diag_hider_state.py` | 诊断: hider 窗口矩形/可见性/**是否抢到前台**(BUG2 的决定性条件) |
| `diag_bug2_approach.py` | 对比 1x1 跟随窗 vs 全屏窗的隐藏效果 |
| `diag_accel.py` | 指针加速对注入位移的放大比例(未补偿 vs 已补偿) |
| `diag_secondary_speed.py` | **在副机上跑**: 注入增益 + 指针设置 + DPI 缩放(排查"副机更快") |
| `diag_repro.py` | 按生产顺序复现光标隐藏(含持续钉住注入), 直接读 `GetCursorInfo` |
| `diag_hook_rawinput.py` / `diag_hook_types.py` | 钩子吞事件后 RawInput 是否仍收到 / **各类型事件的原始字节**(布局证据) |
| `diag_occupier.py` | 枚举全屏覆盖窗口, 排查外部程序(如 Deskflow 的 `DeskflowDesk`)抢占光标 |
| `verify_wire.py` | 输入线路径: 心跳+事件混发不混淆、字段无损、序列连续 |
| `verify_punch_port.py` | NAT 打洞**端口**学习: 学到的端口必须是心跳源端口 |
| `verify_borrow_socket.py` | 回程包源端口必须 == 接收端口(端口限制型 NAT 的必要条件) |
| `verify_side_wire.py` | 方位下发: 主电脑 side 经心跳到达副电脑并正确解析 |
| `verify_side_logic.py` | 方位 -> 回传边映射(含副机配置填错时自动纠正) |
| `verify_placement.py` | 跨屏位置控制: 进入点在正确边缘、比例映射、整机桌面基准 |
| `verify_crossing_flow.py` | 双屏端到端场景: 进入定位→双屏移动→拉回→回传 |
| `verify_mapping.py` / `verify_side_exit.py` / `verify_holepunch.py` / `verify_handshake.py` | 比例映射 / 穿越退出 / 打洞 / 双端握手 |

71. **0.5.29: 第三轮全量审查(从零通读, 不看 diff; 2026-12-18)**。
    * 6 个子代理各自从第 1 行完整通读一份模块分区(不携带前两轮上下文), 回报 ~60 条;
      核对后修可确认/可安全落地的一批(详见 RELEASE_v0.5.29.md): 剪贴板自写宽限期只忽略
      自身 seq、`_send_files`/`sample()` 终态提交 seq(止 4Hz 重读)、`sanitize_name` 保前导点、
      `_try_swallow_paste` 原子化、自动补发前校验批次/剪贴板、K_DONE/FILE_END/size/重复头校验、
      取消路径 rmtree 重试、batch_dir 唯一名、Outbox 异常不杀线程; hook 逃生键 clear 顺序、
      KEY_EXTENDED 补发、键盘探针独立计数、_thread_id 发布顺序; input 初始化失败清理/停止事件/
      RawInput 注册-注销同锁; cursor HWND 原型/刹车即 _do_show/跳过分支起保活/幂等 show; audio
      push 帧对齐截断/resample reshape 防线/read·write 异常不丢 pending·先 ReleaseBuffer/声道+整帧校验/
      CoTaskMemFree/ratio 防呆/pop_any 清重采样残留; transport UDP 去掉 SIO_UDP_CONNRESET、
      accept/recv 瞬时 OSError 不再杀线程、AudioSender.pack 异常、BeaconListener 跳过无关报文、
      _serve 握手余量先处理; server 控制权竞态复查、_ensure_clipboard 加锁、stop 顺序、caps 类型、
      _start_mono 以 start() 为准、_on_peer_audio 声道/对齐校验; agent 握手后取消检查、重连双等待
      (10s→5s)、discover 端口、tone 帧计数、诊断单位、本地回传置 _host_has_control; gui 看门狗
      stop 分支清 _pending_role/取消态不进等待分支/托盘失败丢弃/提权前释放单实例互斥量/连接态统一
      _role_connected/次要窗口焦点宽限/_fmt_num OverflowError/_side_seg 拼写/管理员开关 try;
      update_check 版本回退解析与时钟回拨; JitterBufferController PI 方向; elevated 源码计划任务
      WorkingDirectory; gui_log 环境变量兜底/幂等/单次取时间; paths mkstemp; config.load 加锁;
      uidpi nan; single_instance HWND 原型。
    * 明确不改(记录): Resampler 排空忽略 max_out 是 0.5.22 起的既定设计(有 test_resampler_backlog
      锁定, 改回会打破 carry 语义) → 回退; CF_HTML 偏移重算、MAX_TEXT LF/CRLF 口径、DIB V4/V5、
      修饰键快照松开、主题切换保留未保存输入、托盘等待态菜单、提权父超时等留待后续。
    * 回归锁: tests/test_review_fixes_0_5_29.py(6 项) + 更新 test_bugfix_three(源码检查走
      _init_and_loop)/test_clipboard_sync(接线检查走 unlocked)。全量 1067 passed / 1 skipped / 1 环境性 tray。

72. **0.5.30: 第四轮全量审查(从零通读, 2026-12-18)**。
    * 6 个子代理各自从第 1 行通读分区(同 0.5.29 口径, 不带上下文), 核对后修:
      clip_transfer: `note_injected_key` 补左右修饰键 VK(0xA2/0xA3/0xA0/0xA1/0x5C —— 主机
      转发来的左 Ctrl 是 0xA2, 0.5.29 只认 0x11/0x5B → 吞键/自动补发失效)、`_keys_now`
      同补; K_CLIP_END 暂存 items 到 K_DONE 合并 FMT_FILES **一次** apply 并检查返回值
      (失败回 ACK 0x00 + 清 _PENDING 登记 + 删目录; 修复 apply 失败仍 ACK 成功/文件覆盖
      文本); clip_total 校验; 清单上限用 self.max_files; collect_sources 剪 junction/
      symlink 并按上限提前停; push_clipboard 先 open_shared_read 再发 K_FILE_START;
      `_maybe_auto_paste` 排除 rendered + until 到期; 交付成功时 disarm; Outbox clear
      移到 pop 之前; socket 异常路径...
      clipboard: TEXT/HTML 按 LF 口径先判 MAX_TEXT 再转 CRLF(修复大文本被跳过还清空
      剪贴板); normalise_dib 接受 V4/V5 BI_BITFIELDS; sample_files() 打开失败返回 None;
      clipboard_sync 遇 None 不提交 seq; note_self_write 挪到 apply 成功之后(否则
      _self_write_seq 记的是写入前序列号, 宽限兜底死代码)。
      audio: write() 的 memmove 失败用 ReleaseBuffer(0,0)、ReleaseBuffer 失败只回填未提交
      尾部(修复已提交帧重复写); Resampler.process ratio 夹 [0.5,2.0]; JitterBufferController
      改位置式 PI(基准 + kp*e + 积分, 修复双重积分过冲); GetMixFormat 的 CoTaskMem 用
      try/finally 释放(Initialize 抛错也释放)。
      transport: `_recv_line` EOF 抛 ConnectionError(不再被当空行); 三类 run() 在 stop
      先于 run 时不再私自重绑; client_caps 必须 dict; InputReceiver 停止退出时丢弃
      _pending(别在释放残留键之后又注入 down)。
      hook: `_relayed_down` 键改 (vk, ext) 并在 `_relay_lock` 下与 set_relay(False)
      快照/清空互斥(修复赛跑导致副机先收 up 又收 down 卡键); worker finally 排空队列
      (stop 时补发的 KEY_UP 不再被丢)。
      cursor: `_do_show` 仅当前台仍是 hider 才把焦点还给 prev(刹车时不再把全屏程序顶出黑屏);
      刹车路径清 _stolen_foreground。
      input: `_wnd_proc` 整体 try/except + DefWindowProc; `_safe_emit` 逐事件隔离;
      MOUSEMOVE_ABSOLUTE 相对上次绝对坐标折算像素位移(RDP/数位板/触屏); 键盘注册失败时
      回滚注销刚注册的鼠标 RawInput。
      server/agent: `_clip_ensure_lock` 改 __init__ 预建(惰性建仍有竞态);
      _ensure_input_tx/_ensure_clipboard/_on_client_connect 入口查 _stop; watchdog/session
      guard 提到 _ensure_clipboard 之前; `_last_peer_heartbeat` 新建连接重置; 心跳覆盖分支
      用最新 _input_tx.addr 重跑直连优先; hook 重装计数加 0.5s 限频 + 重装成功
      (reinstalls 增长)清零 + 新穿越清 _pin_fallback(修复几个事件就永久退化钉住);
      _acquire_control hide 后再复查一次; `_resync_loop` 存活分支失败去掉多余 wait;
      agent start() 后半段多点 _abort_if_stopped(调用 self.stop + HostWaitCancelled);
      EV_MOUSE_MODS 按完整状态同步(缺位即松开, 修复 Shift 永久卡住); stop() 先停
      _input_rx 再 join。
      gui/tray: `_init_tray` 成功后 `_sync_tray(False)`(覆写 TrayIcon.running=True 的
      线程存活语义, 修复菜单一开始只有"停止服务"); 看门狗超时补 _set_hero_state("idle")
      + _sync_tray(False); 静默启动但托盘失败时显示主窗口; `_on_start` 守卫加
      `_pending_kind == "start"`; collect_status 用局部 listener; worker except 分支清
      _pending_role; done() 自己 try import elevated; `_fmt_num` 对 >=1e15 用 :g。
      misc: update_check parse_version 锚定点分数字(v1.2.3rc1/日期 tag 不再误判);
      elevated task_exists 三态(超时/失败不缓存 False)、relaunch 源码目录、
      request_elevated 已提权分支 invalidate、_exe_path 源码优先 pythonw.exe、结果轮询
      容错(空/OSError continue, 缺 rc= 不算成功); autostart 源码兜底改绝对
      launch_gui.py; single_instance SetLastError(0) 后再 CreateMutexW; gui_log 快照按
      行/UTF-8 边界截断、isatty 容错、成功才标 _installed_once; config.save 加 _LOCK;
      paths ENV 目录 abspath、迁移用 copyfile 不带只读属性。
    * 明确未改(记录): 24-bit WASAPI 全链、音频诊断计数口径、ClockRateEstimator 无锁读、
      各 UI DPI 缩放/窗口夹屏、运行中切角色、日志窗口 pending 截断、主题切换保输入、
      提权到另一用户、品牌小尺寸等。
    * 回归锁: tests/test_review_fixes_0_5_30.py(7 项); 全量 1074 passed / 1 skipped / 1 env tray。

73. **0.5.31: 第五轮全量审查(从零重读, 2026-12-18)**。 核对后修:
    clip_transfer: `_maybe_auto_paste` 有渲染窗口却 `pending_paths() is None`(剪贴板已
      被 WM_DESTROYCLIPBOARD 清掉) → disarm 不补发(以前当成"探不到"放行, Ctrl+V 会把
      用户/对端刚换的内容粘进去); collect_sources 重名改名: 点文件(.gitignore)不再产生
      前导空格的 " (2).gitignore"(接收端 strip 后撞名覆盖), 文件与同名目录前缀冲突时
      重命名外层目录段(以前 ["a","a/b"] 落盘 FileExistsError 整批失败); push_clipboard
      等 ACK 改用 `_read_frame_cancellable(deadline, cancel)` —— stop()/cancel 立即
      生效(以前阻塞最长 300s), 超时与 EOF 区分("等对端确认超时"不再是死代码);
      pull_files 补 seen_idx 重复头拒绝 + K_DONE 时 cur_fh 检查(与 _handle 同口径);
      open_shared_read 的 io.open 失败先关 fd。
    clipboard: FMT_FILES 延迟登记失败整体算失败(以前文本 wrote=True 就返回成功,
      文件粘不出来还 ACK 成功); 服务端/agent 调 cb.apply(payload, timeout_s=1.5) ——
      接收端正 WM_RENDERFORMAT 持锁等拉取(最长 1.2s)时对端 push 不再丢。
    clipboard_sync: 文件分支在 _on_files 前再查 is_owned_by_us()(大目录 collect_sources
      数秒期间对端 push/用户再复制 → 别把陈旧清单发出去覆盖); start() 先 _stop.clear()。
    transport: InputReceiver `_flush`/`_push_incoming` 在 stop 后丢弃未交付批(以前超时
      分支和 recvfrom 后仍注入 down, 释放残留键之后又按下); select 捕获 ValueError
      (socket 被别线程 close); 三类 run() 建 socket 后复查 _stop 并关闭;
      BeaconAdvertiser.stop() 取局部 sock(避免 None.close AttributeError);
      AudioSender 打包失败周期性报告(以前只有前 3 次)。
    audio: GetMixFormat 的 CoTaskMemFree 改为 try/finally(以前 Initialize 抛错即泄漏
      —— 上轮的声称没落到代码上)。
    hook: `_kbd_proc` 拿 _relay_lock 后发现 relay 已被关 → CallNextHookEx 放行(以前
      落到 return 1 吞掉这次按键); TAG 注入不再喂 PanicCombo(保持判定在 TAG 之前
      的源码顺序)。
    cursor: 全屏刹车跳过分支不再置 _shown=True、不调 ShowCursor(TRUE)(每轮 +1 漂移)、
      不起 timer(起来就被 WM_TIMER 的刹车分支 _do_show 拆掉); 留 _shown=False →
      下次 hide() 重试。
    input: WM_INPUT 处理后补调 DefWindowProcW; 绝对鼠标 MOUSE_VIRTUAL_DESKTOP 用虚拟
      桌面尺寸折算 + 保留小数余量 + 相对事件复位基准。
    server: start() 入口与各阶段间查 _stop 并回滚; _ensure_input_tx 入口(所有分支)
      重置 _last_peer_heartbeat; `_send_modifier_snapshot` 改 GetAsyncKeyState(以前
      GetKeyState 读的是 RawInput 线程队列); `_is_lan_peer` 同 IP 返回 True(同 IP
      不同端口心跳不再覆盖当前目标); 渲染/采集设备 start 异常记录 stats+日志(不再
      静默线程死亡)。
    agent: stop() 加 _stop_once_lock/_stop_done(并发 stop 不再 AttributeError);
      stop 里 join _input_rx 线程; _resync_loop 握手后查 _stop(不再把新连接挂进已停
      对象); EV_MOUSE_MODS 注入+记录在同一 _down_guard_lock 内、_release_stuck_inputs
      清 _snapshot_mods; 交还控制权时释放残留鼠标键(服务端只补键盘 up); 本地回传边
      只在 EV_MOUSE_MOVE_REL 时判(贴边的点击/滚轮误回传); 采集设备 start 异常记录。
    gui/tray: `_on_start` 守卫挡任何 _pending_kind(start/stop); start worker 在
      role.start() 返回后若 role._stop 已置 → 报取消(不再显示运行中但已 stop 的僵尸);
      摘要 "已连接(握手中)" 替代 "已连接 None"; config.role 白名单; _rebuild_ui 捕
      所有异常并记日志; 托盘菜单 state != "off" 也显示"停止服务"(等待主电脑时能从
      托盘取消)。
    misc: task_exists 0.35s 超时后再试一次 2s; _do_uninstall_admin 查自启状态返回
      None 时中止卸载(不再静默丢用户开机自启); _RESULT_TIMEOUT_S 25→45s; _result_path
      用 gettempdir 绝对化; paths._is_writable 删临时文件失败不再判不可写;
      migrate_from_legacy 写 .legacy_migrated 标记(删新配置后旧配置不再复活);
      gui_log 快照尾部也过滤截断 UTF-8。
    * 未改(记录): ClipInbox 多连接共享 last_error/stats、apply 的 png_to_dib 移到
      开剪贴板前、空目录清单、AudioHeader bit7=0、COM stop 跨线程与 stop 不 join 线程、
      渲染循环持锁重活、bind_addr/prefer_rate、采样率非 48k 倍数、无 numpy 浮点回退、
      Card._on_resize 防抖与 UI DPI/夹屏、_post_ui 跨线程 after、日志窗 pending 截断等。
    * 回归锁: tests/test_review_fixes_0_5_31.py(7 项); 全量 1081 passed/1 skipped/1 env tray。

74. **0.5.32: 第六轮全量审查(从零重读, 2026-12-18)**。
    * clip: clipboard_sync `note_self_write()` 与"剪贴板换了内容但没发"分支(is_owned_by_us/
      空/超大)都作废 `_last_hash` —— 修复 A(本机发)→B(远端写)→再复制 A 被 skipped_same
      吞掉、两台停在 B; note_self_write 优先用 apply 在**持有剪贴板期间**捕获的 seq
      (`clipboard.last_apply_seq()`, 释放后再读可能已推进成用户新复制 → 被误当自写跳过);
      CF_HTML 原字节透传(归一 LF→写回 CRLF 会破坏头里的字节偏移, Word/Teams 粘出乱码);
      `pending_paths()` 局部引用防 list(None) TypeError; 粘贴手势的 Ctrl 集合去掉
      0x5B/0x5C(Win 键 —— Win+V 剪贴板历史不再被当 Ctrl+V 吞掉/补发)。
    * transport: `_track_seq()` 返回是否交付 —— 重复包/迟到旧包不再进 _on_frame
      (以前只计数照样 push → 重复播放/乱序嗗哒); InputReceiver 心跳/短包/坏包分支先
      _flush()(不再把攒批输入拖到 0.5s 超时); AudioSender sendto 失败计数+限频日志。
    * audio: pop_aligned 的 input_budget `max(1, ...)`(max_frames=1 且 ratio<1 时
      以前恒 0 饿死)。
    * cursor: 刹车(_steal_disabled)判定移到 `SetWindowPos(SWP_SHOWWINDOW)` **之前** ——
      0.5.31 删掉 timer/_shown 后先显示的全屏透明窗口再也没人收回; 必须做隐藏时才显示。
    * hook: `_local_down` 跟踪已放行给本机的键 —— 按住键穿越后松开的 KEY_UP 除了转发
      副机也 CallNextHookEx 给本机(以前被吞, 主机侧 Shift/Ctrl 卡住); 放行分支记账。
    * input: RAWINPUTHEADER.wParam 改 wintypes.WPARAM(8 字节); 键盘 RawInput 注册失败
      的回滚仅 `_RAW_LIVE==0` 时 REMOVE(否则把同进程其它监听器一并注销)。
    * server: `stop()` 用 `_stop_lock2` 包 `_stop_teardown()`(串行/每次幂等, 定时器与
      统计打印用 `_final_done` 一次); `_start_input` 先挂 listener 再 start 并各步查
      `_stop` → stop() + HostWaitCancelled(不再 AttributeError/僵尸 hider)。
    * agent: `stop()` 改为锁内跑完整幂等 teardown(取消 `_stop_done` 一次性早退 —— 它让
      `_abort_if_stopped()` 的清理永远死代码, 启动中停止会泄漏 24801/24803 端口、hider
      及 `_muted` 永久静音); EV_KEY/鼠标键注入+记账同进 `_down_guard_lock`;
      EV_MOUSE_MODS 改 GetAsyncKeyState; 新增 `_release_snapshot_mods()`, 两条交还
      控制权路径同时释放鼠标键+快照修饰键; `_resync_loop` 捕获 Exception(别让非 OSError
      杀掉重连线程)。
    * gui/tray: 焦点监控补 GetAncestor/GetShellWindow 的 HWND 原型(stdsd 64 位不截断);
      运行/启动/停止中拒绝切换角色(恢复旧选中); 校验失败重绘状态胶囊; 日志窗口隐藏期
      待刷新批不再只插最后 1500 行。
    * misc: single_instance CreateMutexW 返回 ERROR_ACCESS_DENIED 视为"已有更高权限实例"
      (不再放行双开); elevated.task_enabled 对 MISSING 返回 False(任务已不存在时卸载
      不再报 -3); update_check 查失败保留上次的 update_latest/url; cli 删 return 后死代码。
    * 未改(记录): 剪贴板超大图片上限/配置项、_read_global 预读上限、_cleanup_after_copy
      的"拷完"判据、ClipInbox 多连接共享状态、24-bit、Resampler 积压相位、COM 跨线程
      stop 与循环体异常兜底、渲染循环持锁、输入目标状态机锁、server PLACE/MODS 重检、
      GUI DPI 缩放与窗口夹屏、_post_ui 跨线程 after、主题切换保留输入、BigButton 绑定、
      提权写数据的 High 完整性标签、task_exists 主线程同步、结果文件父子 TEMP 路径等。
    * 回归锁: tests/test_review_fixes_0_5_32.py(7 项); 另微调 test_hook_control(Server.stop
      委托 _stop_teardown)/test_review_fixes_0_5_29(last_apply_seq 回退);
      全量 1088 passed/1 skipped/1 env tray。

75. **0.5.33: 第七轮全量审查(从零重读, 2026-12-25)**。
    * hook: `_mouse_proc` 增加 `_local_buttons` 本机按下/松开配对(按住鼠标键穿越后在本机松开,
      其 UP 放行给本机解除拖拽粘住); `_kbd_proc` 的 `return 1` 收进 `on_key_event is not None`
      分支(无回调时不纯吞键); panic 清队列只丢 KEY_DOWN 保留 KEY_UP(它们已从 `_relayed_down`
      出账, 丢掉后两边都不补 → 副机卡键); `_unhook` 走 `set_relay(False)`(带锁与补发);
      装钩失败时置 `_stop`/`_key_wake` 停掉转发 worker; `_MOUSE_BTN_MSG` 提为模块常量。
    * clip_transfer: 接收 `_handle` 的 makedirs/open/write/close 补 OSError 捕获(统一发 NACK +
      `_drain` + 失败日志, 不再静默断连)与 `seen_dest` 去重; 重名后缀压缩主体长度保证是接收端
      `sanitize_name` 不动点(200 字符文件名加 " (2)" 不再被截回原名互相覆盖); 重复粘贴竞态:
      `_on_files_prepare` 进入同步等待即 `_disarm_autopaste` 并标记 `in_prepare`(拉取恰在等待
      中完成时 worker 不再补发 Ctrl+V 造成贴两份), 已 fetched 直接交付时也 disarm; `ClipInbox`
      `accept()` 瞬时 OSError 不再 break 杀死监听线程; `pull_files` 写盘 OSError 兜底;
      `open_shared_read` 的 CloseHandle 补 argtypes。
    * transport: `_udp_no_reset` 改 ctypes `WSAIoctl(0x9800000C)`(CPython 无 SIO_UDP_CONNRESET
      属性, 且 0x9800000C 超出 sock.ioctl 有符号 int 范围); `InputSender.send_heartbeat` 检查
      `send_heartbeat_to` 布尔返回; 两段式旧版 `HELLO <name>` 也进协商(按 minor=0 回 HELLOACK)。
    * audio: `StreamClockTracker.update` 分子改用上一块 `_last_frames`(与 ts 差跨度对应);
      `pop_aligned` 入口先判 `max_frames<=0` 计 `starved_budget` 返回 None(不再硬塞 1 帧)。
    * server/agent: 心跳同 IP 但端口变化跟随(仅当前端口为默认直连 INPUT_PORT 时保持直连);
      新增 `EV_INPUT_RELEASE(10)`, `_force_release` 通知副机释放注入按住的鼠标键与普通键;
      agent 回传去抖 `_returned` 窗口前移到所有业务事件之前(放行 KEY_UP/鼠标键 UP 防卡键),
      本地拖回也置同一窗口; 首次越界只在钩子已安装时重置 `_pin_fallback=False`; `_acquire_control`
      回滚分支补 `_edge.reset()`; `_resync_loop` 改 `retry_delay` 固定节拍并在重连换对时纪元后
      重置 `_last_audio_ts`/`_silence_anchor_qpc`。
    * gui/tray: 运行中拒绝切角色同时回滚 `_role_seg.set_value` 与 `_role_hint`; 日志首开回放走
      `_pending` 批量插入; `LogWindow.clear()` 同步清 `_log_backlog`; 自愈升级静默任务保留原
      `task_enabled()`; `StatusWindow.refresh` 恢复文字颜色; `TrayIcon` 补 DestroyIcon/DestroyMenu/
      DestroyWindow/UnregisterClassW 原型并在 `_run` finally 里在托盘线程上下文 DestroyWindow +
      UnregisterClassW(同实例 stop→start 不再失败/残留孤儿窗口), `stop`/`start` 清 `_ready`。
    * misc: `task_action_args` 兼容 UTF-16LE/BE 输出; `_do_unregister` 任务不存在返回 0;
      `_do_uninstall_admin` 检查 `autostart.enable()` 返回值(失败报 -4 与 LAST_ERROR); `config.load`
      捕 OverflowError; `gui_log._TimestampedStream` write/flush 捕 (OSError, ValueError) 并限长
      `_buf`; `paths.data_dir()` env 目录不可建/不可写回退 legacy; `update_check.parse_version`
      防超长数字 int() ValueError; `single_instance.activate_window` 前台核验与 TOPMOST 兜底;
      cli `gui` 补 `--autostart`/`--elevated-child` 等参数, `selfcheck` 依赖补 PIL 并捕 Exception。
    * 回归锁: tests/test_review_fixes_0_5_33.py。

76. **0.5.34: 独占全屏游戏鼠标移动失效(2027-01-01 用户实测)**。
    * 根因: 副机 `InputInjector.move_relative()` 为绕过 Windows 指针加速/速度档位,
      委托给 `move_absolute()` 发 `MOUSEEVENTF_ABSOLUTE|MOUSEEVENTF_VIRTUALDESK`。
      桌面/窗口程序正常, 但独占全屏游戏(实测 `StudioNEOV2` / HoneySelect2)走
      Raw Input / DirectInput, 只接收相对位移; 合成绝对移动被忽略。左右键和
      滚轮仍有效, 且副机是管理员权限、普通游戏是同权限/普通权限, 排除 UIPI。
    * 修法: 新增 `InputInjector.move_relative_raw(dx, dy)` 发纯 `MOUSEEVENTF_MOVE`
      (带 `TAG` 与 `_last_move_ts`); `cursor.py` 新增 `foreground_fullscreen_info()`
      与 0.25s 节流的 `FullscreenWatch` —— 前台窗口覆盖所在显示器且为无标题栏
      `WS_POPUP`(或 `SHQueryUserNotificationState == QUNS_RUNNING_D3D_FULL_SCREEN`)
      且不是外壳类时判定为全屏程序; `agent._on_input_event` 按此分支: 全屏走
      `move_relative_raw`, 桌面仍走原绝对路径; 日志打一次
      `[agent] 前台全屏程序(<exe>) -> 鼠标改用相对位移注入` 便于真机验证。
    * 边界: `EV_MOUSE_PLACE` 仍用绝对定位(全屏游戏忽略也无害); 游戏期间回程
      边缘判定依赖 `GetCursorPos`, 不保证能在游戏内自动回传, 可用 Alt+Tab/逃生键;
      真正离开游戏后 `FullscreenWatch` 自动恢复绝对路径。
    * 回归锁: `tests/test_fullscreen_game_input.py`(6 项: 显示器覆盖判据、节流、
      probe 异常、相对标志/TAG、agent 分支顺序/切换日志)。桌面全量
      `1121 passed / 1 skipped / 1 env tray`; 真机独占全屏实测移动恢复。
