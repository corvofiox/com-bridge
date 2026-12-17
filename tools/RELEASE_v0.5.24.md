# Com Bridge v0.5.24

**修：复制后（）Explorer 自动读剪贴板被当成"粘贴" → 自动开始传输 + 弹窗 + 剪贴板被锁住 → 真粘贴贴不出文件。**

## 实测根因（交互会话探针，非猜测）

在交互会话里放探针：`cb.apply({FMT_FILES: ...})`（延迟渲染）之后 **5–18ms** 内，
`explorer.exe` 主动来读 CF_HDROP（更新"粘贴"命令状态/新开窗口也会读，探针实测
`GetOpenClipboardWindow()` 指向 explorer.exe）。0.5.19–0.5.22 的判据是"不是右键菜单
读 = 粘贴"，于是：

* 收到清单 → apply → Explorer 立刻读 → 被当成粘贴 → `_mark_paste()` → 弹传输窗、
  `_wait_pull()` 阻塞 —— **所以一复制、鼠标刚切到那台机器就出现传输窗**；
* 而 Explorer 的那次读正卡在我们的 `WM_RENDERFORMAT` 里（剪贴板被它开着），
  整个传输期间剪贴板被锁 → 用户真正按 Ctrl+V 时贴不出文件 → **必须等传输结束再贴一次**。

## 改法

* 粘贴手势只认两种真实输入（`_keys_now()` 直接查 `GetAsyncKeyState` 当前状态 +
  20ms 轮询记录时间戳，防"刚按下那一下"漏检）：
  1. 刚按过 **Ctrl+V**（或 Shift+Insert）；
  2. 最近 3s 内右键开过菜单，并且 **左键刚点下**（菜单里点"粘贴"）。
* `_on_files_prepare`：不是真粘贴手势 → **不拉取、不阻塞**（返回 False，Explorer 拿到
  NULL 而已）；只有真粘贴才 `_mark_paste()` + 起拉取 + `_wait_pull()` 等完直接交 HDROP
  —— 一次 Ctrl+V 落位。
* `read()` 回退：已经拉好的批次（fetched）或非 lazy 批次照常立刻交数据。

## 测试

- `test_is_paste_gesture_requires_real_gesture`（探针读不算、Ctrl+V 算、右键+左键算）。
- 交互会话探针确认：apply 后 Explorer 的 4 次自动读 `is_paste=False`（0.5.23 之前是 True）。
- 全量：1043 passed / 1 skipped / 1 已知托盘环境失败。
