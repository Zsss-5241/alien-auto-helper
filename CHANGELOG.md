# 更新日志 · CHANGELOG

所有重要功能演进与修复记录如下。项目初期关于“以 Android `mCurrentFocus` 焦点探针代替广告内按钮识别、按发奖下限秒数退出”的实践经验参考自开源项目 [kijids/waixingzai-auto-claim](https://github.com/kijids/waixingzai-auto-claim)（MIT License），本工具 `v2.0.0` 为独立重写的完整桌面客户端。

---

## v2.0.0（2026-12-13）

### 独立绿色版打包与发布体验
- 使用 PyInstaller 打包为独立绿色程序目录与压缩包 `waixingzai-auto-helper-v2.0.0-win64.zip`（内置 ADB 与 WinRT OCR 运行时，解压即双击 `外星仔全自动助手.exe` 运行，无需手动安装 Python 或一堆 `.bat` 脚本）。
- 随机附带 [使用说明.md](USAGE.md) 与 [更新日志.md](CHANGELOG.md)，支持开机自启（写入注册表 `Run` 并带 `--autorun` 静默托盘运行，不会因重装或目录移动丢失记录）。

### 核心自动化与通信架构
- **纯 Python `127.0.0.1:5037` ADB SmartSocket 长连接**：设备枚举、窗口焦点探针、内存级 `screencap -p` 截图、点击滑动、电源控制均走本地 Socket，降低频繁创建 `adb.exe` 子进程的 CPU 抖动与断线风险；优先有线 USB，无线 ADB 作为兜底并支持一键 mDNS 自动配对。
- **硬件档案库 + 开局 0 截图盲跑**：按 `ro.serialno` + `wm size` + 目标包 `versionCode` 持久化坐标与能力；老设备命中档案后跳过开局扫描直接开跑，仅在异常时 按需抓屏排错，末尾统一截 1 屏核验补漏。
- **今日本地账本**：记录当日三阶段完成进度；全自动开机检测到今日已全部领完时 3 秒静默优雅退出。
- **全自动与半自动无缝切换**：
  - **全自动模式**：开机托盘静默运行三阶段 → 末尾验账 → 还原亮度音量并发送 `KEYCODE_SLEEP (223)` 自动息屏锁回设备 → 自动关闭；
  - **半自动模式**：支持「自动连跑三阶段」「仅跑当前阶段（每阶段完停顿等手动继续）」「指定轮数」，配齐自动化开关与开机自启即可转为全自动。
- **紫底白字 OCR 增强**：针对禁用 `uiautomator` 的机型加入 WinRT OCR 3× 放大与紫色胶囊对比增强，解决「加油包 `0 / 9`」等角标漏识别问题；查看截屏浮层支持准星十字标记与点击高亮框。

### Chromium `--app` 桌面工作台与动态壁纸外观
- **现代双栏桌面 UI**：将桌面界面迁移至 Chromium（Chrome/Edge）`--app` 外壳 + 本地 HTTP 接口（`/api/state`、`/api/events`、`/api/action`），配合 `Per-Monitor V2` DPI 感知，消除 Windows 125% / 150% 缩放下的字体模糊与跨控件卡顿。
- **任务栏 / 窗口图标修复**：在 `index.html`、`webserve.py`（`/favicon.ico` 路由）与 Win32 `WM_SETICON` 三处同步注入 `assets/app.ico`，彻底解决 Windows 任务栏与窗口左上角显示默认灰色地球图标的问题。
- **动态壁纸自动接管**：自动识别电脑当前 Wallpaper Engine 壁纸（支持 H.264/VP9/AV1 动态视频、`type: "web"` HTML 交互壁纸、以及从 `scene.pkg` 中自动提取 `TEXV/TEXB` 4K/5K/8K 内嵌原图）或系统桌面壁纸；无可用壁纸时保持极简深色背景，不内置多余图片；支持 HTTP `206 Partial Content` 分片流式播放与路径越权防护。
- **液态玻璃透明度与模糊度实时调节**：顶栏统一透明一体设计，默认参数 `不透明度 34% / 模糊 2px / 底层压暗 18%`，点击右上角「外观(类型)」按钮可打开调参面板实时滑块预览与一键还原。
- **16:9 自适应画幅与对比度修复**：默认窗口比例调整为 `1248×738`（约 16:9）并搭配 `object-fit: contain` + 底层柔和环境虚化 `#bgAmbient`，避免裁切人物与画面主体；同步统一全自动与半自动状态提示文字为高可读性绿色。
