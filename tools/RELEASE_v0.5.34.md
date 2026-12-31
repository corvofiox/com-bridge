# Com Bridge v0.5.34

## 修复
- **独占全屏游戏鼠标移动失效**：副机在前台是独占全屏程序（如 StudioNEOV2 / HoneySelect2）时，鼠标移动改用相对位移 `MOUSEEVENTF_MOVE` 注入；普通桌面仍沿用绝对定位，不影响指针速度。
- 修正 0.5.33 中 “全屏游戏只对左右键有效、鼠标移动无效” 的问题；原因是全屏游戏走 Raw Input，会忽略带 `MOUSEEVENTF_ABSOLUTE` 的合成移动。

## 验证
- 真机：桌面副机独占全屏游戏内鼠标移动恢复；左右键正常；日志打印 `[agent] 前台全屏程序(StudioNEOV2.exe) -> 鼠标改用相对位移注入`。
- 测试：桌面全量 `1121 passed / 1 skipped / 1 env tray`；新增回归锁 `tests/test_fullscreen_game_input.py`（6 项）。

## 说明
- 服务端（主机）无需改动；本次为副机注入层修复。
