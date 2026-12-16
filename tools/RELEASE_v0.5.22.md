# Com Bridge v0.5.22

**一次 Ctrl+V 就贴出文件：真粘贴时等拉取完成再交出 HDROP。**

## 问题（用户实测）

触发粘贴后进度窗出现、传输完成，但**文件不出现，要再粘贴一次**。

原因：0.5.17 起 `_on_files_prepare` 一律不阻塞 —— 真粘贴时也返回 False，
Explorer 拿到 NULL → 本次粘贴作废；只能等人工第二次 Ctrl+V。

## 改法

- `clip_transfer._wait_pull(batch_dir)`：等后台拉取结束（fetched）。
- `_on_files_prepare`：判定为**真粘贴**（Ctrl+V / 右键后点「粘贴」）时，
  起/等后台拉取（进度浮窗照常显示），拉完直接返回 True → 立刻交出 HDROP，
  一次粘贴文件就落位。
- **右键菜单读（非粘贴手势）仍不阻塞**，走后台（0.5.17 的桌面锁死修复保留）。
- 浮窗完成文案改为「接收完成」（不再提示「可以粘贴了」）。

## 测试

- `test_paste_waits_and_returns_true`（真粘贴会等拉取并返回 True）；
- `test_prepare_never_blocks`（非粘贴手势仍立刻返回）；
- `test_paste_pulls_files_from_sender` 改为断言粘贴一次即 True。
- 全量：1030 passed / 1 skipped / 1 已知托盘环境失败。
