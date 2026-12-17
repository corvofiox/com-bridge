# Com Bridge v0.5.27

**全量并行审查（6 个子系统，21K 行）→ 修复 ~60 处 BUG。** 逐条: 高/中危已修并加回归锁
（`tests/test_review_fixes_0_5_27.py` + 更新既有断言），低危/仅理论可达的已记录取舍。

## 高（会卡死/丢数据/资源泄漏）

- **audio_sync.ClockRateEstimator.note() 时间倒退自锁死**：`_note_locked` 持非重入锁又调
  `reset()` → 永久死锁（实测 `note(100)` 后 `note(50)` 永不返回）。改为锁内联复位。
- **audio 采集/渲染的 COM 错误捕不到**：pycaw 抛 `comtypes.COMError`（不是 OSError）→ 切
  默认播放设备/拔耳机 → 采集线程直接死。改捕 `Exception`；`write()/available_frames()`
  同样兜底；`AUDCLNT_BUFFERFLAGS_SILENT` 按规范填零（不再发未定义的残留字节）。
- **文本/HTML 大小口径不一致**：sender 按 UTF-8 ≤16MB，receiver 按 UTF-16 长度判 →
  8MB+ ASCII 文本采样通过、接收时被静默丢弃且**清空了本机剪贴板**。统一按 UTF-8。
- **剪贴板清理竞态**：v0.5.26 已把 rendered 标记改成 wndproc 内同步打；本轮：清理需连续 3 次
  空闲才算拷完（多文件间隙不误删）、宽限 30s、rmtree 失败保留跟踪并 3s 重试。
- **自动补发 Ctrl+V 状态全局不清理**：改按批次绑定；拉送失败/取消即撤销；失败批次不再吞键。
- **tray 图标 HBITMAP 泄漏**：`DeleteObject` 在把 bitmap 从 DC 选回之前调用 → 删除失败，每
  500ms 漏一个（约 1 小时撞 10k GDI 句柄上限）；同时 `set_status` 状态没变不再重画。
- **托盘窗口用 HWND_MESSAGE 收不到 `TaskbarCreated`** → 资源管理器重启后图标永久消失。改隐藏顶层窗口。
- **gui 看门狗超时不完整复位**：超时后 `_pending_role`/`_role` 没清 → 按钮点了被静默拦截。
- **server `_force_release` 冷静期设得太晚** → 期间位移可绕过 ENTRY_LOCKOUT_S；`_on_input_event` 无条件检查。
- **agent 重连后采集线程仍用旧 ClockSync**（时钟域错）；另：重连双等待 ~10s、半握手 socket 泄漏。

## 中

- transport：`recv_shape` 旧对端 SHAPEACK 后 continue→超时抛错（改直接 return None）；
  `_recv_line` 丢弃同行多余字节（ControlClient + ControlServer 握手都加缓冲余量）；
  `sync_clock` 校验回显 t1；BeaconListener bind 失败不再把 OSError 抛给发现流程；
  `BeaconAdvertiser` 用过滤虚拟网卡后的地址（不再兜底 127.0.0.1）；`_stop` 属性遮住
  `Thread._stop()`（改名 `_stop_ev`）；AudioReceiver 回调异常不再全静默。
- input：`position_fraction` 多屏贴边改为按切向长度加权（与 `fraction_to_pixel` 互逆）；
  RAWMOUSE 绝对坐标包不再丢按键/滚轮；RawInputListener 退出注销 RawInput/窗口/类。
- cursor：`WM_CAPTURECHANGED` 常量写错（0x031D→0x0215）；隐藏侧已隐藏时不再重复
  ShowCursor(FALSE)（计数器越负越深、show 拉不回来）；`_stolen_foreground` 只在真抢过前台时记；
  `_run` 窗口创建失败路径补资源清理。
- hook：`set_relay(False)` 给仍按着的转发键补发 KEY_UP（防副机卡键）；重装/卸载钩子时复位
  PanicCombo 修饰键状态（避免丢 key-up 残留）。
- clip_transfer：接收端 K_FILE_DATA 补声明长度边界检查（与 pull_files 同口径）；
  pull_files K_FILE_START 重叠句柄守卫；`_try_swallow_paste` 按当前剪贴板路径找批次；
  清单在接收时就卡 MAX_FILES/MAX_FILE_BYTES；复制阶段也卡上限；`_prog_start` 序号自增进锁；
  sanitize_name 超长扩展名截断；collect_sources 重名只改文件名段；`clipboard_sync` 发过
  文件清掉文本去重哈希（文本A→文件→文本A 曾被 skipped_same 丢）；`_handle` 成功清 last_error；
  ClipOutbox 停止后不再处理队列；`_set_clip_fmt` 失败 GlobalFree 等 HGLOBAL 泄漏修正。
- agent：`_on_host_heartbeat` 用 (IP,端口) 切回传目标；`_threads` append 不覆盖（stop 能 join
  全部线程）；只在真静过音时 unmute；启动握手 OSError 半连接清理（另见上）。
- server：`_ensure_input_tx` 更新/早退分支也调用 `_ensure_clipboard`（剪贴板跟随地址）；
  `_on_return_event` 补 EV_MOUSE_HWHEEL；`_keyboard_relay_ready` 用 edge.is_outside 判穿越态；
  起播等待的 sleep 从 10ms→2ms（持锁期）；NAT 心跳日志 60s 节流（原每秒一行）。
- gui：焦点监控包含传输浮窗（点浮窗后键盘钩子曾失效）；重建 UI 后次级窗口引用置 None
  （日志窗口重建不回灌）；`_tray_wait_set` 随 `_clear_pending` 复位；`_log_q.put_nowait` 全换
  `_put_log`（队列满不再抛 queue.Full）；托盘三态按真实连接（connected/waiting）；
  MediaButton 深色主题下 idle 颜色跟随主题（原写死 #0D1117 看不见）。
- infra：elevated 子进程缺 CREATE_NO_WINDOW（黑框）；is_elevated token / ShellExecuteEx
  hProcess 句柄泄漏；`_shell_runas` 用 `WinDLL(use_last_error=True)`；非 frozen 提权用
  `sys.executable -m com_bridge.gui`；single_instance 排除次级窗口标题；paths._is_writable
  用唯一临时文件（并发探测互删）；update_check parse_version 预发布后缀不再抬高版本、
  fetch 读满 4MB；uidpi GetDC/GetDeviceCaps 声明 64 位签名。

## 测试

- 新增 `tests/test_review_fixes_0_5_27.py`（13 项）；更新 `test_clip_lazy` / `test_update_check` /
  `test_mouse_and_audio_2026_10_19_c` 断言。
- 全量：1058 passed / 1 skipped / 1 已知托盘环境失败（SSH 会话无托盘）。

## 明确未改（记录取舍）

- `sample()` 对"打开失败"和"无支持格式"都返回 None（最坏每 0.25s 重试一次，开销可忽略）；
- CF_HTML 头部偏移在换行转换后不重算（与 Deskflow 同款取舍）；
- ControlServer 的 `on_sync(offset)` 未实现（无调用方）；
- 渲染器启动异常仍走 stderr（GUI 只 tee stdout）—— 暂未改。
