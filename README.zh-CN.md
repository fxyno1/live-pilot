# Live Pilot

[English](README.md) | **简体中文**

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6.svg?logo=windows&logoColor=white)](#快速开始)
[![GitHub stars](https://img.shields.io/github/stars/fxyno1/live-pilot?style=social)](https://github.com/fxyno1/live-pilot/stargazers)
[![Release](https://img.shields.io/github/v/tag/fxyno1/live-pilot?label=release)](https://github.com/fxyno1/live-pilot/tags)

**开源的 OpenAI Skydive 风格 Windows 实时桌面智能体 —— 支持任意 OpenAI 兼容模型（DeepSeek / Gemini / Qwen-VL / GPT）或本地 Ollama。**

用**语音或文字**指挥你的真实 Windows 桌面：全屏透明浮层绘制白色三角指针平滑滑向目标，通用支持 Win32 / UWP / WinUI（系统设置）/ Chromium / Electron 等各类应用，动作后自动截图核验结果，**你一动物理鼠标立刻让位归还控制权**，连按两次 `Esc` 毫秒级急停。

**v0.6.9 · Windows · Python 3.12 · 实验性项目** · Apache 2.0

[快速开始](#快速开始) · [真机实录](#真机实录) · [工作原理](#工作原理) · [反馈一次试用结果](https://github.com/fxyno1/live-pilot/issues/new?template=desktop-task.yml) · [推广文案包](docs/launch-kit.md)

---

## 真机实录

以下录屏均为 **1× 原速播放**，保留完整页面加载与核验过程。

### 维基百科查富士山 → 记事本逐字撰写 · 59 秒

**“左侧维基搜 Mount Fuji 查正文海拔，右侧记事本逐字写自我介绍、三项能力、海拔和来源。不保存。”**

![Live Pilot 搜索富士山、滚动查阅正文、切换窗口，再逐字输入笔记](docs/live-pilot-search.gif)

[打字特写](docs/live-pilot-typing.gif) · [录制说明与画面来源](docs/demo-credits.md)

### Google 搜索 → NASA 官网 · 21 秒

Live Pilot 在 Google 输入 `NASA Mars Moons`，点开 NASA 官网并向下滚动找到火星两颗卫星的名字。[高清 MP4](docs/live-pilot-mars.mp4)

![Live Pilot 从 Google 首页搜索，打开 NASA 词条并读出两颗卫星的名字](docs/live-pilot-mars.gif)

### Python 官方文档 → `itertools.count()` · 38 秒

Live Pilot 搜索 `itertools`，打开模块文档，滚动到表格并点进 `count()` 查看用法与示例。[高清 MP4](docs/live-pilot-python.mp4)

![Live Pilot 在 Python 官网搜索模块并查阅 count 函数示例](docs/live-pilot-python.gif)

### 实测耗时记录（`deepseek-flash` 关闭思考）

| 任务 | 总耗时 | 结果 |
| --- | ---: | --- |
| 切换到正在进行的会议窗口 | **4.1 s** | 2 步，核验通过 |
| Google 搜索 → NASA Mars Moons | **21 s** | 上方原速录屏 |
| 打开 Windows 系统设置 → 查看 Windows 更新 | **21.6 s** | 1 次点击 + 滚动，零死循环 |
| 查找 Google Earth（未装桌面版）→ Chrome 搜索丰乡小学旧校舍 | **34.7 s** | 12 轮，全部点击 1 次命中，核验通过 |
| Python 文档 → `itertools.count()` | **38 s** | 上方原速录屏 |
| 维基百科富士山 → 记事本逐字撰写来源笔记 | **59 s** | 上方原速录屏 |

---

## 核心特色

- **模型完全解耦**：支持任意 OpenAI 兼容 `/chat/completions` 接口（DeepSeek / Gemini / Qwen-VL / OpenAI）及本地 **Ollama**（`gemma4:e2b`、`qwen3-vl` 等），不绑定单一厂商。
- **全应用通用点击（对标 OpenAI Skydive）**：采用分阶段 Win32 `SendInput`（`0xE001` 虚拟桌面绝对坐标）+ 每次动作随机 `dwExtraInfo` 打标（`0xD2xxxxxx` / `0xC0xxxxxx`），通杀 UWP/WinUI（`CoreWindow` / 系统设置）、开始菜单、Chrome、Electron 和 Win32。
- **人类绝对优先与硬安全边界**：`WH_MOUSE_LL` / `WH_KEYBOARD_LL` 低级钩子精确区分自身注入与用户物理输入；动鼠标立刻让位并释放按键；双击 `Esc` 急停。
- **坐标空间统一与防死循环**：`click_at` / `click_and_type` / `scroll_at` / `drag` 统一支持 `target_ref`、`space="image"` 与 `space="desktop"`，适配高分屏与多屏；内置原地空滚拦截（`scroll_dead_spot`）、红十字落点反馈、点击簇重定位与结果语义核验。
- **独立本地语音链路**：自带 CPU SenseVoice INT8 + Silero VAD，可选 NVIDIA CUDA Whisper large-v3-turbo 混合识别与动态热词，完全独立于 MiniSkydive。

---

## 可以试试

| 对 Pilot 说 | 可以观察到什么 |
| --- | --- |
| “只看当前页面，告诉我有哪些选项，不要点击。” | 根据当前屏幕内容直接回答，适合首次试用。 |
| “找到已经打开的浏览器，把它调到前面。” | 检索现有窗口并激活目标。 |
| “打开系统设置，查看 Windows 更新相关内容。” | 启动设置、点击更新页并汇报当前状态。 |
| “把当前地图切换到卫星图，确认一下有没有切成功。” | 定位图层控件、点击、重新观察并核验结果。 |

支持多段语音补充和执行中打断。建议首次在空白文档或临时浏览器窗口中体验。

---

## 快速开始

环境要求：**Windows 10/11**、带 **Tk** 的 **Python 3.12**、**Git**、**PowerShell**，以及对应界面语言的 Windows WinRT OCR 组件。

### 1. 安装并启动

```powershell
git clone https://github.com/fxyno1/live-pilot.git
Set-Location live-pilot
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m live_pilot.skydive_overlay_app
```

也可双击根目录 `LivePilot.pyw`（需将 `.pyw` 关联到 Python）。传入 `--classic` 可打开经典窗口。首次建议先试用文字输入。

### 2. 配置决策模型

打开浮层右下角**设置**，选择模型来源并保存：

| 来源 | 需要准备 |
| --- | --- |
| 本地 Ollama | 启动 Ollama，拉取支持工具调用的模型并在设置中选择，默认 `gemma4:e2b`。 |
| 云端 API | 填写 OpenAI 兼容服务地址、模型名和自己的 API Key；需要看截图时勾选视觉支持。 |

---

## 语音输入

文字输入无需麦克风或语音模型。标准安装已包含 CPU 语音依赖，首次开麦且本地无模型时会自动从 Hugging Face 下载校验 [SenseVoice INT8](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17)（约 240 MB）。预下载命令：

```powershell
.\.venv\Scripts\python.exe -m live_pilot.voice_models
```

**可选 NVIDIA GPU 加速**（64 位 Windows + 兼容驱动）：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-gpu.txt
.\.venv\Scripts\python.exe -m live_pilot.voice_models --whisper
```

混合模式下由 CPU SenseVoice 输出中间转写，由 GPU Whisper large-v3-turbo 完成最终识别。

**离线使用**：将 `model.int8.onnx` 和 `tokens.txt` 放入 SenseVoice 目录（或设置 `LIVE_PILOT_SENSEVOICE_DIR`），启动前设置 `$env:LIVE_PILOT_OFFLINE = '1'` 可禁止自动下载语音模型。

---

## 路径配置

环境变量优先，其次为可选 `%USERPROFILE%\.live_pilot\paths.json`，最后使用默认路径：

| 键名 | 默认位置或用途 |
| --- | --- |
| `LIVE_PILOT_PYTHON` | `LivePilot.pyw` 使用的 Python 解释器 |
| `LIVE_PILOT_ASR_DIR` | `%LOCALAPPDATA%\LivePilot\models` |
| `LIVE_PILOT_SENSEVOICE_DIR` | `LIVE_PILOT_ASR_DIR\sensevoice` |
| `OLLAMA_MODELS` | `%USERPROFILE%\.ollama\models` |
| `LIVE_PILOT_WORK_DIR` | `%USERPROFILE%\.live_pilot` |
| `LIVE_PILOT_IPC_DESCRIPTOR` | 工作目录下的 `runtime\host_ipc.json` |
| `LIVE_PILOT_SIDECAR` | 可选 iCode Dive 后端 |

---

## 工作原理

```mermaid
flowchart LR
    A[文字或本地语音转写] --> B[对话与任务状态]
    B --> C[AgentBrain]
    C <--> D[本地或云端 LLM / VLM]
    C --> E[工具注册与坐标空间校验]
    E --> F["Skydive SendInput + WH_MOUSE_LL / UIA"]
    F --> G[截图 / OCR / 画面差异]
    G --> C
    C --> H[核验回复或请求澄清]
```

| 代码入口 | 负责什么 |
| --- | --- |
| [skydive_overlay_app.py](live_pilot/skydive_overlay_app.py) · [conversation_state.py](live_pilot/conversation_state.py) | 透明全屏浮层、字幕、多段语音续说与打断。 |
| [agent_brain.py](live_pilot/agent_brain.py) · [tool_registry.py](live_pilot/tool_registry.py) | 上下文组织、工具调度、完成核验与安全输入路由。 |
| [visual_mouse.py](live_pilot/visual_mouse.py) · [input_monitor.py](live_pilot/input_monitor.py) | 分阶段打标 `SendInput`、`WH_MOUSE_LL`/`WH_KEYBOARD_LL` 人类优先让位、光标归位与浮条避让。 |
| [desktop_state.py](live_pilot/desktop_state.py) · [visual_targets.py](live_pilot/visual_targets.py) | 观察缓存、网格差异及统一 `target_ref` / `image` / `desktop` 坐标换算。 |
| [loop_guard.py](live_pilot/loop_guard.py) · [instance_guard.py](live_pilot/instance_guard.py) | 原地空滚/震荡死循环防护与多实例互斥隔离。 |

---

## 隐私与控制

- **急停**：双击 `Esc` 或点击「停」按钮。已投递的动作可能已生效，请先核对界面再重试。
- **人类优先与光标归位**：动物理鼠标或键盘时立刻让位，不强行拉回原坐标；完成操作后是否归位光标可在设置中切换。
- **管理员窗口**：受 Windows UIPI 限制，普通权限无法向提权窗口注入输入，程序会提示 `elevated_blocked` 并提供可选「提权重启」按钮。
- **云端数据**：指令、转写文本、窗口标题、工具结果及开启视觉时的截图会发送给所选模型服务商，请先关闭敏感页面。
- **本地敏感文件**：切勿上传 `%USERPROFILE%\.live_pilot\settings.json`、`logs\`、`runtime\`、浏览器用户目录或个人录音。

---

## 开发与测试

```powershell
.\.venv\Scripts\python.exe -m unittest -v tests.test_skydive_sendinput_driver tests.test_pointer_first tests.test_v066_guards tests.test_v067_completion_and_speed tests.test_v068_voice_dialogue_browser_input tests.test_standalone_voice
```

详见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [CHANGELOG.md](CHANGELOG.md)。

## 致谢

感谢 [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive)（Apache 2.0）。Live Pilot 的 Windows 透明浮层、悬浮条与字幕显示借鉴了其设计与部分实现。详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 许可证

采用 [Apache License 2.0](LICENSE)。第三方依赖及模型权重适用其各自许可条款。
