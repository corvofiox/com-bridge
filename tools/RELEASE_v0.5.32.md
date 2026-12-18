# Com Bridge v0.5.32

**第六轮全量审查（从零重读全部代码）→ 再清一批真实 BUG + 2 个 0.5.31 回归。**

## 高 / 中

- **0.5.32 回归：`Agent.stop()` 的一次性守卫让 `_abort_if_stopped()` 的清理变成死代码**：`stop()` 一进来就 `if _stop_done: return`，而 `_abort_if_stopped` 只在 `_stop` 已置位时调 `self.stop()` → 一行清理都不做。启动中停止会泄漏 24801/24803 端口、hider 窗口，甚至系统扬声器永久静音。改为锁内跑完整幂等 teardown。
- **回归：光标刹车分支把全屏透明 hider 窗口留在桌面**：0.5.31 删除 timer/_shown 前，`SetWindowPos(SWP_SHOWWINDOW)` 先于刹车判定执行 → 窗口显示后永远收不回去。刹车判定移到显示之前。
- **剪贴板哈希作废**：远端 push 写进来后 `_last_hash` 淭未清 → A（本机发）→B（对端发）→再复制 A 被 `skipped_same` 吞掉，两台剪贴板停在 B；同时用 apply 持有剪贴板期间捕获的 seq（释放后可能已变成用户新复制的 seq → 那份复制被永久跳过）。
- **CF_HTML 原字节透传**：以前 sample 归一 LF、apply 再展开 CRLF → 头里 StartHTML/EndHTML 字节偏移错位，Word/Teams 粘出乱码。
- **Win+V 不再当 Ctrl+V**（Ctrl 集合误含 0x5B/0x5C = Win 键）；`pending_paths()` 局部引用防 `list(None)` 打死自动补发线程。
- **重复/迟到音频包仍被送进回调** → 重复播放/乱序咔哒；现在 `_track_seq()` 返回是否交付。心跳/短包/坏包分支先 `_flush()`（不再把攒批输入拖 0.5s）。`pop_aligned` 预算 `max(1,…)`（max_frames=1 且 ratio<1 时以前恒饿死）。
- **按住键穿越后主机收不到 KEY_UP → 主机侧 Shift/Ctrl 卡住**：`_local_down` 记录已放行给本机的键，松开时同时 CallNextHookEx 放行。
- **交还控制权只释放鼠标键、不释放快照修饰键**（Shift 跨入后主机松开 → 副机卡住）；EV_KEY/鼠标键注入+记账进同一把锁；MODS 改 GetAsyncKeyState。
- **`single_instance`**：提权实例持有互斥量时普通权限进程 `CreateMutexW` 返回 ERROR_ACCESS_DENIED → 以前当“创建失败”放行双开，现在判定已有实例。
- **`task_enabled` MISSING 返回 False**（0.5.31 引入的回归：任务已不存在时卸载报“-3 无法确认”）。
- **其它**：`Server.stop()` 锁内 `_stop_teardown` 幂等 + 打印/定时器一次（start/stop 并发不再 AttributeError）；`_start_input` 各步查 `_stop`；focus watcher 的 GetAncestor/GetShellWindow 补 HWND 原型；运行/启动中拒绝切角色；校验失败重绘胶囊；日志窗口隐藏期不再丢前 1500 行以外的批；`_resync_loop` 捕 Exception；update_check 查失败保留旧版本缓存；RAWINPUTHEADER.wParam 改 WPARAM；键盘 RawInput 注册失败回滚有条件；AudioSender sendto 失败计数；cli 删死代码。

## 测试

1088 passed / 1 skipped / 1 已知托盘环境项。新增 `tests/test_review_fixes_0_5_32.py`（7 项）。
