# Com Bridge v0.5.14

**数据目录搬家：互传落盘 / 日志 / 配置 从 C 盘 `%LOCALAPPDATA%\ComBridge` 挪到程序目录下的 `data\`。**

## 背景

用户反馈：主副机互传（剪贴板文件落盘）的数据目录默认在 C 盘
（`C:\Users\<user>\AppData\Local\ComBridge\received`，副机那边攒了 ~10GB），
要求改到**程序所在目录**下、单开一个 `data\` 目录。

## 改动（`com_bridge/paths.py`，决策 58）

- 新增 `paths.data_dir()`：
  - 打包后的 exe → `<exe 所在目录>\data`（可写就用；不可写如装在 Program Files → 回退 `%LOCALAPPDATA%\ComBridge`）；
  - 开发态（未打包源码/测试）→ 仍 `%LOCALAPPDATA%\ComBridge`（单测与旧行为不变）；
  - `COM_BRIDGE_DATA_DIR` 环境变量可覆盖。
- 以下路径全部改为从 `data_dir()` 派生：
  - `config.json`、`logs\com-bridge-gui.log`、`received\`（互传落盘）、
    排障标记 `diag_edge.flag` / `diag_lat.flag`；
  - 打包后即 `<exe 目录>\data\{config.json, logs, received, ...}`。
- **首次切换自动迁移**：`config.load()` 调 `paths.migrate_from_legacy()` ——
  新 data 目录没有 config.json 而旧位置有时，抄一份（保住 role / IP / was_running）。
  logs 与 received 的旧文件不搬（用户可自行移动；本机部署时手工搬迁）。

## 测试

- 新增 `tests/test_paths_data_dir.py`（6 项）：env 覆盖 / 开发态不变 /
  冻结 exe → `<exe>\data` / 不可写回退 / recv+logs 跟随 / 旧 config 迁移。
- 全量：1015 passed / 1 skipped（+1 项 SSH 无托盘的环境性失败）。
