# Com Bridge v0.5.19

**传输浮窗只在「真粘贴」时显示：仅右键（菜单读剪贴板）不显示，哪怕后台已经在传输。**

## 背景

0.5.17 的浮窗只要后台在拉取就显示 —— 但资源管理器**右键**也会读剪贴板触发拉取，
于是只是右键（没点粘贴）也会弹出进度窗。用户要求：只有真正触发粘贴
（Ctrl+V，或右键后点击「粘贴」）才显示。

## 改法（决策 63）

- 判定「真粘贴」：`clip_transfer._is_paste_gesture()` —— 若**最近 0.8s 内有右键按下**
  （或右键此刻正按着）= 右键菜单的读剪贴板，不算粘贴；否则（Ctrl+V、或右键后过一会儿
  点「粘贴」）算真粘贴。
- 右键时刻来自一个小线程 20ms 轮询 `GetAsyncKeyState(VK_RBUTTON)`（server 有低级钩子但
  agent 没有，轮询两边都能用），在收到清单（`register_lazy_batch`）时启动。
- 进度状态新增 `show` 字段：收到新清单时重置 False；`_on_files_prepare` 里判定为真粘贴
  才 `_mark_paste()` 置 True；`gui._tick_transfer` 必须 `show` 才显示浮窗。
- 拉取仍然在「任何读剪贴板」时后台开始（不改传输时机），只是不显示窗口。

## 测试

- `tests/test_clip_lazy.py` 新增 `test_is_paste_gesture_window`、
  `test_window_shows_only_on_real_paste`。
- 全量：1029 passed / 1 skipped / 1 已知托盘环境失败。
