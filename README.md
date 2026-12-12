# keyboard-mouse-tracker

Windows 本地输入行为统计工具。统计**键盘按键**、**鼠标移动**、**鼠标点击**三类行为的聚合量。

不记录任何输入内容，不联网，不装键盘钩子，数据只落在本机 `data/` 目录。

## 截图

托盘右键菜单：上方灰色两段是鼠标/键盘的今日摘要（只读，每 2 秒刷新），下方是全部操作项。

<img src="assets/screenshots/tray-menu.png" alt="托盘菜单" width="360">

当日时段图表，同一份 `reports/report.html`，右上角可切主题：

浅色：

<img src="assets/screenshots/chart-light.png" alt="浅色图表">

深色：

<img src="assets/screenshots/chart-dark.png" alt="深色图表">

## 快速开始

| 项 | 要求 |
|---|---|
| 系统 | Windows 10/11 |
| Python | 3.10（只用 `pystray 0.19.5` + `Pillow 10.2.0`） |

```bat
python -m pip install -r pack\requirements.txt
pythonw src\main.py
```

启动后没有窗口，只有任务栏通知区的一个图标。所有操作都在托盘右键菜单里：查看图表、打开数据目录、诊断信息、暂停、退出。

单实例保护：重复启动会弹提示后退出，避免双倍计数。

## 托盘菜单

| 菜单项 | 行为 |
|---|---|
| 鼠标 / 键盘（灰字区） | 今日光标行程、点击次数、按键次数的只读摘要，每 2 秒刷新一次 |
| 查看图表 | 让模块立即落盘，生成 `reports/report.html`，用默认浏览器打开 |
| 打开数据目录 | 用资源管理器打开 `data/` |
| 诊断信息 | 写 `diagnostics.txt` 并打开：屏幕换算、模块状态、今日数值、时段自检 |
| 时段统计 | 勾选项，控制 15 分钟时段是否记录，即时生效，不用重启 |
| 开机自启 | 勾选项，写入/删除启动文件夹里的 `keyboard-mouse-tracker.cmd`（不写注册表 Run 键） |
| 暂停记录 / 继续记录 | 真正停止采集（不读键鼠状态），不是隐藏窗口 |
| 退出 | 落盘后退出 |

## 图表怎么读

图表是单文件离线 HTML，手写 SVG，没有 JS、没有 CDN：

- **三个面共享一条时间轴**：键盘按键 / 鼠标点击 / 光标位移。面板标题里直接带当日总量与单位（如「键盘按键 · 12,830 次」），总量和分布同一行读完。
- **横轴固定基准窗口 08:00–18:00**。事件超出这个范围时向两侧扩展到整点，保证同一天的图不会因为少一次点击就整体缩放，跨日对比有共同刻度。
- **空时段不画 0 柱，留白**。未采集 ≠ 观测到 0，两者在图上不能混。
- **光标位移**：日表里同时有 `move_px` 与 `screen_m` 时才换算成米，否则退回 px 并在标题里写明单位。
- **键盘键位热力图**：104 键 ANSI 布局，色阶按当日峰值取 5% / 20% / 50% 相对分档（每天按键量差一个量级，固定阈值会让低强度日整片发灰）。虚线框表示该键**采不到**（如小键盘 Enter 与主 Enter 共用 VK 0x0D，系统层面无法区分），与「没按」是两回事。
- **主题切换**是纯 CSS 的浅色/深色开关，跟随系统偏好，手动选择不持久化——刷新或重新生成会回到跟随系统。
- 图表是**打开瞬间的快照**，刷新页面不会更新。要看最新数据，回托盘再点一次「查看图表」。

## 数据文件

三层数据：每日总量、逐键日累计、15 分钟时段（可选，`global.slot_enabled` 控制）。

| 文件 | 内容 |
|---|---|
| `keyboard_daily.csv` | 每日按键总数、首次/末次按键时刻 |
| `keyboard_keys.csv` | 逐键日累计次数（键名，不含内容） |
| `keyboard_slots.csv` | 15 分钟时段按键数（时段关闭时不存在） |
| `mouse_daily.csv` | 每日移动 px、换算米数、点击总数与左右中分项、首次/末次时刻 |
| `mouse_slots.csv` | 15 分钟时段的点击与位移（时段关闭时不存在） |
| `*_state.json` | 运行期中间状态，保证暂停/重启不丢当日数据（跨天不继承） |
| `reports/report.html` | 图表，固定名覆盖写，不留历史 |
| `diagnostics.txt` | 托盘「诊断信息」的输出 |
| `crash.txt` | 原生崩溃栈（faulthandler），空文件代表没崩过 |

未采集的指标一律写空值或 `None`，界面上显示 `N/A` / `—`，不写 0。

## 配置

`config.json` 顶层只有 `global` 一份，模块各自的段由模块自己声明默认值。常改的几项：

| 键 | 默认 | 说明 |
|---|---|---|
| `global.slot_enabled` | `true` | 是否记录 15 分钟时段，托盘可切 |
| `global.slot_minutes` | `15` | 时段粒度 |
| `global.paused` | `false` | 暂停状态，托盘可切，会持久化 |
| `global.autostart` | `true` | 开机自启，托盘可切 |
| `global.single_instance` | `true` | 单实例保护，关掉会有双倍计数风险 |
| `mouse.high_precision` | `false` | 开启后用 Raw Input 统计手部距离，需 `platform_win/rawinput.py` |
| `mouse.max_jump_px` | `2500` | 超过该位移视为跳变丢弃（拖动滚动条、远程桌面切换） |

## 目录结构

```
src/
  main.py              唯一入口：装配、生命周期、托盘回调、诊断
  report.py            读 CSV 生成离线 HTML（纯读，不采集）
  core/                bus / clock / config / errors / logs / storage
  platform_win/        screen（DPI 与换算）、win32（GetCursorPos 等）、rawinput
  modules/mouse/       poll 采集：位移、点击、时段、落盘
  modules/keyboard/    poll 采集：116 键白名单、时段、落盘
  ui/tray.py           pystray 封装，只渲染，不认识任何模块字段
  tests/               底座与报表的离线用例
pack/                  免安装包构建脚本（嵌入式 Python，不用 PyInstaller）
docs/                  架构、键盘、鼠标、报表四份规格
```

模块边界：只改 `src/modules/<模块>/`；`core/`、`platform_win/`、`ui/`、`main.py` 属底座，改动需走变更评审。

## 打包

```bat
python pack\build.py --zip --out dist\keyboard-mouse-tracker
```

产物默认落在 `dist/keyboard-mouse-tracker/`，用 `--out` 可改名（如 `dist\my-tracker`）；`--zip` 额外打一个压缩包。目录里是嵌入式 Python + 编译成 `.pyc` 的源码 + `.cmd` 入口，免安装、可直接拷走。

刻意不用 PyInstaller——它的自解压引导代码被大量恶意样本复用，杀软会按特征命中。`--slim` 会裁标准库，`--offline` 只用 `pack/cache/` 里的解释器包。

## 常见问题

**托盘里找不到图标**
Windows 11 默认把新图标收进通知区的折叠面板（`^`），点开就是；想常显就把它拖到任务栏上。

**点了「查看图表」浏览器没反应**
报告一定生成了，看 `reports/report.html`。`os.startfile` 在没有默认浏览器关联时会失败，日志里有一条 warning。

**数字不再变化**
先看托盘是不是「暂停记录」状态（图标带红色斜杠），再看 `diagnostics.txt` 里的模块 `state`。`degraded` 通常表示 `mode="hook"` 回退到了轮询。

**图表显示「该日没有时段数据」**
当天还没跑满一个 15 分钟时段，或者当时「时段统计」是关的。日汇总仍可读。

**跨天或重启后数字变小了**
时段文件与日表是 upsert 覆盖写，重启后只累加当日已落盘部分；诊断里的「时段自检」会指出差额来源。

## 测试

```bat
python -m unittest discover src/tests
```

模块用例与底座同名文件会撞名，需按模块单独跑：

```bat
python -m unittest discover src/modules/keyboard/tests
python -m unittest discover src/modules/mouse/tests
```
