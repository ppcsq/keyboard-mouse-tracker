# keyboard-mouse-tracker

Windows 本地输入行为统计工具。统计**键盘**、**鼠标移动**、**鼠标点击**三类行为的聚合量，不记录任何内容，不联网。

## 模块

| 模块 | 目录 | 采集方式 | 数据文件 |
|---|---|---|---|
| mouse | `src/modules/mouse/` | poll：每帧 1 次 `GetCursorPos` + 5 次 `GetAsyncKeyState` | `mouse_daily.csv`、`mouse_state.json`、`mouse_slots.csv`（可选） |
| keyboard | `src/modules/keyboard/` | poll `GetAsyncKeyState`，不装钩子 | `keyboard_keys.csv`、`keyboard_daily.csv`、`keyboard_state.json`、`keyboard_slots.csv`（可选） |
| report | `src/report.py` | 读 CSV 生成离线 HTML | `reports/report.html`（固定名，覆盖） |

三层数据：每日总事件数、键盘 116 键日累计（常开）；15 分钟时段可选，由 `config.json` 的 `global.slot_enabled` 控制（默认开）。

## 运行

- Python 3.10，依赖 `pystray`、`Pillow`
- `pythonw src/main.py` 启动托盘常驻，无命令行；查看图表、诊断信息、暂停、退出都在托盘右键菜单
- 数据目录 `data/`；图表 `reports/report.html`；诊断 `diagnostics.txt`；崩溃记录 `crash.txt`
- 单实例保护：重复启动会提示后退出，避免双倍计数
- 测试：`python -m unittest discover src/tests`；模块测试需按模块单独跑（同名文件会撞名）
