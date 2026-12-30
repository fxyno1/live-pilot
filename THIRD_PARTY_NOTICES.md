# 第三方声明 · Third-party notices

## MiniSkydive

- [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive) · MiniSkydive authors and contributors
- [Apache License 2.0](https://github.com/MiG-NJU/MiniSkydive/blob/19013b5915ab38c379f2b08d48a160fa17e654bd/LICENSE) · [本仓库许可证全文 / Local license text](LICENSE)
- [核对版本 / Revision reviewed](https://github.com/MiG-NJU/MiniSkydive/tree/19013b5915ab38c379f2b08d48a160fa17e654bd) · `19013b5915ab38c379f2b08d48a160fa17e654bd`

### Windows 浮层 · Windows overlay

[Live Pilot 的浮层实现](live_pilot/skydive_overlay_app.py) 参考了 MiniSkydive 的 [windows/miniskydive_win.py](https://github.com/MiG-NJU/MiniSkydive/blob/19013b5915ab38c379f2b08d48a160fa17e654bd/windows/miniskydive_win.py)，包括鼠标穿透窗口的设置、透明浮层初始化、悬浮操作栏布局和字幕管理。Live Pilot 贡献者修改了浮层实现，接入独立指针动画、任务反馈和输入控制。

[Live Pilot’s overlay](live_pilot/skydive_overlay_app.py) adapts parts of MiniSkydive’s Windows overlay and follows its design for click-through window styles, transparent window initialization, floating controls, and caption management. Live Pilot contributors modified the overlay to integrate animated pointer rendering, task feedback, and input handling.

### 语音运行时依赖 · Speech dependencies

[assistant_local.py](live_pilot/assistant_local.py) 在运行时从外部安装的 `skydive_agent` 包导入以下接口。该包的源码未随本仓库分发。

[assistant_local.py](live_pilot/assistant_local.py) imports the following interfaces at runtime from a separately installed copy of `skydive_agent`. This repository does not bundle the package source.

| Live Pilot | MiniSkydive | 用途 / Purpose |
| --- | --- | --- |
| `MicVad` | [make_vad](https://github.com/MiG-NJU/MiniSkydive/blob/19013b5915ab38c379f2b08d48a160fa17e654bd/src/skydive_agent/audio/vad.py) | 语音活动检测 / Voice activity detection |
| `Speech` | [LocalSenseVoiceASR](https://github.com/MiG-NJU/MiniSkydive/blob/19013b5915ab38c379f2b08d48a160fa17e654bd/src/skydive_agent/audio/asr.py) | 经典语音识别 / Legacy speech recognition |
| `MicVad`, `Speech` | [VADConfig, ASRConfig](https://github.com/MiG-NJU/MiniSkydive/blob/19013b5915ab38c379f2b08d48a160fa17e654bd/src/skydive_agent/config.py) | 语音配置 / Speech configuration |

上述提交用于定位核对过的源码。实际运行版本由本机安装的包决定。

The revision above identifies the source reviewed for this notice. The installed package determines the version used at runtime.
