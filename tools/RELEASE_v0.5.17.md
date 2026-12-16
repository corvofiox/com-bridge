# Com Bridge v0.5.17

**修 0.5.16「粘贴才传」的严重问题：右键读剪贴板就触发拉取 + 拉取期间整个桌面锁死；并新增传输进度浮窗。**

## 问题（用户实测）

副机复制视频 → 主机**只是右键**（没点粘贴）→ 传输就开始；且直到完成前**整个主机桌面
完全无响应**（15 秒）。

## 根因

- 资源管理器右键菜单会去读剪贴板 CF_HDROP → 触发 `WM_RENDERFORMAT`；
- 0.5.16 在这个回调里**同步**拉文件（`pull_files` 阻塞 15s）→ Explorer 的 UI 线程卡在
  `GetClipboardData` → 整个桌面（Explorer）冻结。
- Windows 没法区分「右键菜单读剪贴板」和「真的粘贴」—— 任何 `GetClipboardData` 都会触发。

## 改法

1. **`WM_RENDERFORMAT` 里绝不阻塞**（`clip_transfer._on_files_prepare`）：
   - 文件已就绪 → 立刻返回 True，交 HDROP；
   - 还没拉 → **起后台线程去拉**（进度浮窗显示），本次返回 False → Explorer 拿 NULL
     （不卡桌面）；拉完后再粘贴/再右键 → 立刻成功。
   - 同一批只跑一个拉取线程（`pulling` 标记，防重复）。
2. **新增传输进度浮窗**（`gui_windows.TransferWindow`，用户要求「跟随鼠标所在机出现，
   实时显示传输进度」）：
   - 无边框、置顶、出现在鼠标旁边；显示 文件名 / 进度条 / 百分比 / 速度；
   - 只在**光标所在的那台机器**的 GUI 上显示（server: `edge.is_outside`；agent:
     `_host_has_control`）；
   - 完成 → 「接收完成 · 可以粘贴了」（2.5s 后自动隐藏）；失败 → 「接收失败」+ 原因。
   - 进度来自 `clip_transfer.transfer_progress()`（`_prog_start/_prog_update/_prog_end`），
     `gui._poll` 每 0.5s 驱动一次。

## 测试

- `tests/test_clip_lazy.py` 更新（prepare 第一次返回 False → 后台拉完 → True）+
  新增 `test_prepare_never_blocks`（prepare 必须 <0.3s 返回）。
- 全量：见下（1027 passed / 1 skipped / 1 已知托盘环境失败）。
