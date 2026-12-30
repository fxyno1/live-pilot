# 第三方声明 · Third-party notices

## MiniSkydive

- [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive) · MiniSkydive authors and contributors
- [Apache License 2.0](https://github.com/MiG-NJU/MiniSkydive/blob/19013b5915ab38c379f2b08d48a160fa17e654bd/LICENSE) · [本仓库许可证全文 / Local license text](LICENSE)
- [核对版本 / Revision reviewed](https://github.com/MiG-NJU/MiniSkydive/tree/19013b5915ab38c379f2b08d48a160fa17e654bd) · `19013b5915ab38c379f2b08d48a160fa17e654bd`

### Windows 浮层 · Windows overlay

[Live Pilot 的浮层实现](live_pilot/skydive_overlay_app.py) 参考了 MiniSkydive 的 [windows/miniskydive_win.py](https://github.com/MiG-NJU/MiniSkydive/blob/19013b5915ab38c379f2b08d48a160fa17e654bd/windows/miniskydive_win.py)，包括鼠标穿透窗口的设置、透明浮层初始化、悬浮操作栏布局和字幕管理。Live Pilot 贡献者修改了浮层实现，接入独立指针动画、任务反馈和输入控制。

[Live Pilot’s overlay](live_pilot/skydive_overlay_app.py) adapts parts of MiniSkydive’s Windows overlay and follows its design for click-through window styles, transparent window initialization, floating controls, and caption management. Live Pilot contributors modified the overlay to integrate animated pointer rendering, task feedback, and input handling.

### 历史语音依赖 · Historical speech dependency

早期版本的 MicVad 和 Speech 使用过 MiniSkydive 的 skydive_agent 接口。当前版本保留浮层来源声明，语音功能无需安装或导入该包。

Earlier versions of MicVad and Speech used MiniSkydive’s skydive_agent interfaces. The overlay attribution still applies. The current speech pipeline does not import or require that package.

## 语音组件 · Speech components

- [Silero VAD](https://github.com/snakers4/silero-vad) · [faster-whisper](https://github.com/SYSTRAN/faster-whisper) · [ONNX Runtime](https://github.com/microsoft/onnxruntime) — 语音活动检测使用 faster-whisper 随包提供的 ONNX 文件。Live Pilot runs the ONNX model distributed with faster-whisper.
- [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) · [SenseVoice INT8](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17) — 本地 CPU 转写。Local CPU transcription.
- [CTranslate2](https://github.com/OpenNMT/CTranslate2) · [Whisper large-v3-turbo](https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo) — 可选语音识别后端。Optional speech recognition backend.

以上第三方软件和模型适用各自的许可条款。Third-party software and models remain subject to their respective licenses.
