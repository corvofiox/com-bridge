# Com Bridge v0.5.33

**第七轮全量审查（6 个分区从零通读全部代码）→ 修复 40 余处确认的真实 BUG。**

## 键鼠钩子与控制权

- 按住鼠标键框选/拖窗口穿越后在本机松开：本机现在也会收到放行的 UP（新增本机鼠标按键按下配对 `_local_buttons`），不再拖拽粘住。
- 键盘钩子回调为空时不再“纯吞键不转发”；panic 强解时保留已出账的 `KEY_UP`、只丢积压 `KEY_DOWN`，副机不再卡键。
- 钩子卸载统一走 `set_relay(False)`（持锁并补发 KEY_UP）；装钩失败自动停掉转发 worker；钩子回调内不再每次分配字典。
- 主机强制交回控制权（逃生键/看门狗/锁屏）时发送 `EV_INPUT_RELEASE`，副机立即释放所有注入按住的鼠标键、普通键与快照修饰键。
- 副机回程去抖窗口覆盖所有业务事件（按键/点击/滚轮/快照不再在回程后 0.35s 内漏注入；放行 UP 事件防卡键），本地拖回与 UDP 回传同口径。
- 钩子启动即安装失败时保持钉住兜底，不再首次越界就把 `_pin_fallback` 清成 False 裸奔；`_acquire_control` 回滚分支同步复位 `edge`。

## NAT / 重连 / 传输 / 音频

- 修复 0.5.31 副作用：副机同 IP 的 NAT 映射端口变化时，若当前目标已是打洞学来的非标端口，会跟随心跳更新端口（默认直连口 `24801` 仍保持直连优先）。
- 副机断线重连严格按 `retry_delay` 对齐 5s 节拍（不再固定 5s+连接耗时拖到约 6s），重连成功重置音频时间戳锚点（避免主机重启后时间戳被钳在旧值 `+1`）。
- Windows 下真正关闭 UDP `WSAECONNRESET`：`_udp_no_reset` 改用 `WSAIoctl(0x9800000C)`（原先查 `socket.SIO_UDP_CONNRESET` 恒为 None，等于没关，ICMP 不可达会卡接收线程）。
- 兼容两段式旧版 `HELLO <name>` 握手（按 `minor=0` 回 `HELLOACK`）；借用 socket 发心跳检查返回值、失败回退自有 socket。
- 音频 `StreamClockTracker` 速率分子改用上一块帧数（与 `dt` 跨度对应）；`pop_aligned(max_frames=0)` 计 `starved_budget` 且不摘帧。

## 剪贴板与文件传输

- 接收端写文件（`makedirs`/`open`/`write`/`close`）异常统一回 NACK、排空并记日志，不再不回 ACK 静默断连；新增批内目标路径去重。
- 200 字符长文件名重名加 ` (2)` 时自动压缩主体长度，保证是接收端清洗规则的不动点，不再被截回原名互相覆盖。
- 修复慢拉取自动补发 Ctrl+V 与再次手动 Ctrl+V 撞车导致“一次粘贴出两份”的竞态（`in_prepare` 接管交付 + 主动撤销补发）。
- 剪贴板监听 `accept()` 遇到瞬时 OSError（如对端 RST）不再退出线程；`pull_files` 写盘异常兜底；`CloseHandle` 补 64 位原型。

## GUI / 托盘 / 提权与基础设施

- 运行中拒绝切换角色时同步恢复分段控件高亮和角色说明文案（不再“显示副电脑实际起 server”）。
- 日志窗口清空同步清主窗口 `_log_backlog`（切主题后不再复活）；首开日志改批量异步插入，主线程不卡。
- 托盘 `stop`/`start` 同实例可重启：在托盘线程上下文 `DestroyWindow` + `UnregisterClassW` 并清 `_ready`；`DestroyIcon`/`DestroyMenu`/`DestroyWindow` 补 64 位 `argtypes`；状态窗口恢复文字颜色。
- 自愈升级旧版提权任务为静默启动时保留原启用/禁用状态（用户关着开机自启不会被重新启用）；`schtasks /XML` 兼容 UTF-16 编码输出。
- 卸载计划任务幂等（任务已不存在返回 0）；卸载“管理员权限”后恢复普通自启失败会明确报错。
- 配置解析捕 `OverflowError`（超长整数不崩）；日志流写盘失败（磁盘满）不弄崩工作线程且缓冲限长；`COM_BRIDGE_DATA_DIR` 指向文件/不可写目录时回退默认目录。
- 版本解析防超长数字崩溃；第二实例激活窗口核对前台结果并带 TOPMOST/闪烁兜底；`com-bridge gui --autostart` 等参数不再被 argparse 拒绝；`selfcheck` 检查 Pillow。

## 验证

- 新增回归锁 `tests/test_review_fixes_0_5_33.py`。
