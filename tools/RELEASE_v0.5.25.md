# Com Bridge v0.5.25

**转发(注入)的键鼠也能识别为粘贴手势；大文件上限 16GB→64GB；render 交数据加日志。**

## 修

1. **注入的键鼠手势**：`InputInjector.button()/key()` 现在把动作报给
   `clip_transfer.note_injected_mouse()/note_injected_key()` —— 光标在副机、
   键鼠由主机转发注入时，右键/左键/Ctrl+V 也能被粘贴手势正确识别。
2. **大文件上限** 16GB → 64GB：0.5.23 加的 `MAX_FILE_BYTES` 上限把用户的
   19.7GB 文件拒了（`拉取失败: 文件总量过大`）。
3. **render 交数据日志**（排障）：`WM_RENDERFORMAT` 每次记录请求方进程
   (`explorer.exe(pid=…)`)、是否拒给、`set_ok` 与耗时；**rendered 钩子只在
   真正交出去 (`set_ok=True`) 时才回调**（此前不论成败都回调，数据没交出去也会
   启动"拷完就删"的清理线程）。
4. `_on_files_prepare` 等拉取失败时打一行日志。

## 回归

- 全量测试（见发布 CI）。
