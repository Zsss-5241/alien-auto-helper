<div align="center">
  <img src="docs/icon.png" width="96" height="96" alt="外星仔全自动助手图标" />
  <h1>外星仔全自动助手</h1>
  <p><strong>alien-auto-helper</strong> · 基于纯 Python ADB 长连接与 Chromium 工作台的无人值守桌面助手</p>
  <p>
    <img src="https://img.shields.io/badge/Version-v2.0.0-5b67e8?style=flat-square" alt="Version v2.0.0" />
    <img src="https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-0078d4?style=flat-square" alt="Windows 10/11" />
    <img src="https://img.shields.io/badge/Python-3.10%2B-3ddc97?style=flat-square" alt="Python 3.10+" />
    <img src="https://img.shields.io/badge/License-MIT-9aa5ff?style=flat-square" alt="MIT License" />
  </p>
</div>

基于纯 Python `127.0.0.1:5037` ADB 长连接协议从零重构的独立 Windows 桌面客户端与系统托盘无人值守助手，用于自动完成手机/平板上外星仔加速器的三阶段（阶段一 → 阶段二 → 加油包）每日领时长任务。

<h3 align="center">默认</h3>

<div align="center">
  <img src="docs/ui-preview.png" width="880" alt="外星仔全自动助手 默认界面" />
</div>

<h3 align="center">读取壁纸后</h3>

<div align="center">
  <img src="docs/ui-wallpaper.png" width="880" alt="外星仔全自动助手 读取壁纸后（《交错战线》）" />
</div>

> 致敬与参考说明：本仓库最初针对 Android 激励视频“以 `mCurrentFocus` 焦点探针代替广告内假关闭按钮识别、按发奖下限秒数退出”的实践方案参考自原作者开源仓库 [kijids/waixingzai-auto-claim](https://github.com/kijids/waixingzai-auto-claim)（MIT License）。在此基础上，本项目 `v2.0.0` 已完全独立重写为基于 `5037` SmartSocket + 硬件档案 + 本地账本 + Chromium 工作台的绿色单程序版本。

## 快速上手（推荐下载 Release 绿色版）

1. 在本仓库右侧 **Releases** 下载最新版 `waixingzai-auto-helper-v2.0.0-win64.zip`。
2. 解压到任意文件夹，直接双击 **`外星仔全自动助手.exe`**（首次如遇 SmartScreen 拦截，选“更多信息 → 仍要运行”或右键属性勾选解除锁定）。
3. 手机/平板开启 **「开发者选项 → USB 调试」**（如需自动亮屏解锁，锁屏方式需设为“无”或“仅滑动”），连接后点击开始即可。详见附带 [使用说明.md](USAGE.md) 与 [更新日志.md](CHANGELOG.md)。

## 与传统脚本方案的核心区别

1. **纯 `5037` SmartSocket 通道**：不再每 0.3 秒创建和销毁 `adb.exe` 子进程；`dumpsys window`、点击、滑动、电源控制以及内存级 `screencap -p` PNG 字节流全走本地 Socket，显著降低 CPU 抖动和杀软干扰，并自带运行中途断线自愈。
2. **硬件档案系统 + 开局 0 截图盲跑**：
   - 按设备真序列号 `ro.serialno` + 当前宽高分辨率 `wm size` + 目标包 `versionCode` 缓存坐标与能力；
   - 老设备命中档案后默认锁定 **开局 0 截图**，直接按历史坐标（附带按钮框内防机械随机偏移）全速连跑，仅在“点不进广告”时按需抓 1 帧排查（已领完 / 待解锁 / UI改版自愈）并在末尾统一截 1 屏核验补漏。
3. **今日本地账本**：按日记录进度；同天二次开机若账本已标记今日完成，直接跳过唤醒与操作，3 秒优雅退出。
4. **双模式联动 + 无人值守闭环**：
   - **全自动模式**：开机托盘静默自动运行全部三阶段 → 末尾验账 → 还原亮度音量并发送 `KEYCODE_SLEEP (223)` 自动息屏锁回设备 → 自动关闭；
   - **半自动模式**：支持「仅跑当前阶段」（每阶段完成后需手动点击继续进入下一阶段）与「指定轮数」；勾选「自动连跑三阶段」与开机自启等开关即可无缝切换为全自动；
   - **无密码自动亮屏与解锁**：支持 `wm dismiss-keyguard` 及按实时分辨率比例上滑解锁；
   - **夜间防打扰模式**：开跑前备份当前媒体音量与屏幕亮度，期间静音调暗，结束后还原再息屏。

## 界面实现（Chromium `--app` 外壳 + 动态壁纸 / 液态玻璃）

界面为 HTML/CSS/JS（`src/alien_helper/webui/`），由系统已装的 **Chrome/Edge 以 `--app` 模式**承载（默认 `1248×738` 约 16:9 宽屏画幅），
Python 侧只暴露本地 HTTP 接口，不依赖 pywebview / pythonnet 的 JS 注入桥：

| 部件 | 文件 | 职责 |
|---|---|---|
| 渲染层 | `webui/index.html` `styles.css` `app.js` | 两栏工作台、模式卡、滑块式分段器、开关组、液态玻璃滑块浮层、截屏与无线配对浮层 |
| 接口层 | `webserve.py` | `/api/state`、`/api/events`、`/api/action`、`/api/bg`（HTTP `206` 分片流）、`/api/bg-web/*`、`/favicon.ico` |
| 壁纸解析 | `wallpaper.py` | 自动读取 Wallpaper Engine（视频 / HTML Web 壁纸 / `scene.pkg` 高清贴图提取）或 Windows 桌面壁纸 |
| 状态层 | `web_host.py` | 复用 `engine / adb_client / profiles / startup`，合成快照、外观持久化与增量事件流 |
| 外壳层 | `web_desktop.py` | 拉起 Chromium `--app` 窗口、DWM 深色标题栏/圆角、`WM_SETICON` 应用图标、系统托盘与单实例互斥 |
| 配对 | `webui` 浮层 + `web_host.wireless_scan/wireless_pair` | 6 位码配对 + mDNS 自动发现，全程不依赖 Tk |

> 为什么不用 pywebview：本机 pywebview 的 WinForms/WebView2 注入通道会阻塞首帧 28–84 秒
> 且 `CoreWebView2` 初始化回调不到达（Python 3.14 与 3.13 均复现）。改用 Chromium `--app`
> 后启动 < 1 秒，渲染与动效完全由浏览器保证。Tk 版 `app.py` / `run_app.py` 保留可用。
>
> 打包时已 `--exclude-module tkinter/_tkinter`，安装包不含 tcl/tk 运行库；`dpi.py` 对 tkinter 做了可选导入，缺失时自动降级。
>
> 视觉评审不需要 Python：`python tools\preview_web.py --open` 用静态服务打开同一套页面，
> 页面检测不到 `/api` 时自动进入模拟数据预览模式。

## 界面与高 DPI（字体清晰度）

Windows 在 125% / 150% 缩放下会对「DPI 不感知」进程做整窗位图拉伸，字形边缘被插值糊化。Tk 版在 `Tk()` 创建前声明 `Per-Monitor V2` DPI 感知（逐级降级到 Per-Monitor / System），并配套：

- `src/alien_helper/dpi.py`：`enable_dpi_awareness()` + `px()` 逻辑像素换算 + `scale_layout_metrics()` 控件树度量缩放；
- 窗口尺寸、内外边距、画布高度、矢量图标与拨动开关位图全部按 `dpi/96` 输出设备像素，字号由 `tk scaling` 同步放大，缩放下版面比例与 100% 时 1:1 一致；
- 100% 缩放下系数为 1.0，全部换算自动跳过，行为与旧版完全相同。

Web 版由 Chromium 自行处理缩放（CSS 像素 × DPR），但仍需 `enable_dpi_awareness()`，否则浏览器窗口同样会被系统位图拉伸。

## 本地运行与打包

```powershell
# 运行自动化测试
.venv\Scripts\python.exe tests\test_core.py

# 自检环境（OCR 与 5037 服务）
.venv\Scripts\python.exe src\run_web.py --selftest

# 启动图形界面（Chromium --app 桌面版，推荐）
.venv\Scripts\python.exe src\run_web.py

# 启动托盘静默全自动模式（Chromium 版）
.venv\Scripts\python.exe src\run_web.py --autorun

# 浏览器预览新 UI（模拟数据，不需要 Python 桥）
.venv\Scripts\python.exe tools\preview_web.py --open

# 启动旧 Tk 版界面（回退用）
.venv\Scripts\python.exe src\run_app.py

# 本地编译打包成纯 .exe
.venv\Scripts\python.exe tools\build_exe.py
```

## 目录结构

- [src/alien_helper/adb_client.py](src/alien_helper/adb_client.py)：5037 SmartSocket 协议客户端、有线优先+无线记住+mDNS 发现与断线重连
- [src/alien_helper/device_env.py](src/alien_helper/device_env.py)：亮屏、无密码上滑解锁、音量亮度备份还原、安全息屏
- [src/alien_helper/profiles.py](src/alien_helper/profiles.py)：设备硬件档案、版本号指纹与今日本地账本 (`%LOCALAPPDATA%\AlienAutoHelper\state.json`)
- [src/alien_helper/ocr_winrt.py](src/alien_helper/ocr_winrt.py)：纯内存 Pillow + WinRT OCR 与紫底白字 3x 增强识别
- [src/alien_helper/engine.py](src/alien_helper/engine.py)：0 开局截图调度器、异常触发补截与末尾终验补跑
- [src/alien_helper/wallpaper.py](src/alien_helper/wallpaper.py)：Wallpaper Engine（视频 / 网页 / `scene.pkg` `TEXV` 原图提取）与 Windows 桌面壁纸自动解析
- [src/alien_helper/tray.py](src/alien_helper/tray.py) / [src/alien_helper/web_desktop.py](src/alien_helper/web_desktop.py)：系统托盘、单实例互斥与 Chromium `--app` 桌面外壳
- [src/alien_helper/web_host.py](src/alien_helper/web_host.py) / [src/alien_helper/webserve.py](src/alien_helper/webserve.py) / [src/alien_helper/webui/](src/alien_helper/webui/)：Web 工作台状态宿主、本地 HTTP 接口与静态资源
- [src/alien_helper/app.py](src/alien_helper/app.py) / [src/alien_helper/dpi.py](src/alien_helper/dpi.py) / [src/alien_helper/ui_widgets.py](src/alien_helper/ui_widgets.py)：旧 Tk 回退控制台与高 DPI 适配组件
- [docs/icon.png](docs/icon.png) / [docs/ui-preview.png](docs/ui-preview.png) / [docs/ui-wallpaper.png](docs/ui-wallpaper.png)：项目展示图标、默认界面与读取壁纸后效果预览图
- [USAGE.md](USAGE.md) / [CHANGELOG.md](CHANGELOG.md) / [tools/build_exe.py](tools/build_exe.py) / [LICENSE](LICENSE)：使用说明、版本更新日志、PyInstaller 打包脚本与 MIT 开源许可

> 原作致谢：早期激励视频焦点探测与奖励下限等待思路参考了 [kijids/waixingzai-auto-claim](https://github.com/kijids/waixingzai-auto-claim)（MIT License），本仓库 `v2.0.0` 全套通讯引擎、硬件档案账本、Chromium `--app` 外壳与动态壁纸适配均基于此独立重构完成。
