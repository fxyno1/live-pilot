# Live Pilot

**简体中文** | [English](README.en.md)

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

**用语音或文字操作 Windows 桌面。** 让 Live Pilot 把被遮住的窗口调到前台、指出按钮在哪，或点击后检查页面变化。你能看到浮层指针移向哪里，连按两次 Esc 可以叫停。

**v0.6.8 · Windows · Python 3.12 · 实验性项目** · 支持 Ollama / OpenAI 兼容接口

[快速开始](#快速开始) · [反馈一次试用结果](https://github.com/fxyno1/live-pilot/issues/new?template=desktop-task.yml)

**“左侧维基搜 Mount Fuji 查正文海拔，右侧记事本逐字写自我介绍、三项能力、海拔和来源。不保存。”**

![Live Pilot 搜索富士山、滚动查阅正文、切换窗口，再逐字输入笔记](docs/live-pilot-search.gif)

**59 秒真机实录，原速播放。** Live Pilot 在维基百科搜索 Mount Fuji，滚动查找海拔，再切换到记事本，逐字写下自我介绍、三项能力、海拔和来源。[打字特写](docs/live-pilot-typing.gif) · [录制说明与画面来源](docs/demo-credits.md)

## 浏览器搜索实录

### 从 Google 搜到 NASA 官网 · 21 秒

火星的两颗卫星叫什么？Live Pilot 在 Google 输入 `NASA Mars Moons`，点开 NASA 官网，向下滚动找到答案。[高清 MP4](docs/live-pilot-mars.mp4)

![Live Pilot 从 Google 首页搜索，打开 NASA 词条并读出两颗卫星的名字](docs/live-pilot-mars.gif)

### 在 Python 官方文档里查函数 · 38 秒

Live Pilot 搜索 `itertools`，几次点击后打开模块文档，滚动到表格，再点进 `count()` 查看用法和示例。[高清 MP4](docs/live-pilot-python.mp4)

![Live Pilot 在 Python 官网搜索模块并查阅 count 函数示例](docs/live-pilot-python.gif)

[语音输入](#语音输入) · [路径配置](#路径配置) · [工作原理](#工作原理) · [隐私与控制](#隐私与控制) · [开发与测试](#开发与测试) · [致谢](#致谢) · [许可证](#许可证)

## 可以试试

| 对 Pilot 说 | 可以观察到什么 |
| --- | --- |
| “只看当前页面，告诉我有哪些选项，不要点击。” | 根据屏幕内容回答，适合第一次试用。 |
| “找到已经打开的浏览器，把它调到前面。” | 检索现有窗口，尝试激活目标。 |
| “把当前地图切换到卫星图，确认一下有没有切成功。” | 定位图层控件、点击、重新观察并报告结果。 |

也可以分段补充要求，或在执行中开口打断。语音识别、窗口遮挡和应用自身对后台输入的支持都会影响结果。建议先用空白文档或临时浏览器窗口试用。

## 快速开始

准备带 **Tk** 的 Windows Python 3.12、Git 和 PowerShell。屏幕文字识别使用 Windows WinRT OCR，请安装对应界面语言的 OCR 组件。

### 1. 安装基础依赖

在 PowerShell 中运行以下命令。使用虚拟环境里的解释器即可，无需修改脚本执行策略。

```powershell
git clone https://github.com/fxyno1/live-pilot.git
Set-Location live-pilot
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m live_pilot.skydive_overlay_app
```

也可以双击项目根目录的 `LivePilot.pyw`（需要 Windows 将 .pyw 文件关联到 Python）。传入 `--classic` 可使用经典窗口。首次使用可以先试文字输入。

### 2. 选择决策模型

打开浮层的设置，选择一种模型来源并保存。

| 来源 | 需要准备 |
| --- | --- |
| 本地 Ollama | 启动 Ollama，准备支持工具调用的模型，在设置中选择匹配的模型名。代码默认值是 `gemma4:e2b`。 |
| 云端 API | 填写兼容 OpenAI 接口的服务地址、模型名和自己的 API Key。需要看图时，选择支持图像输入的模型并启用视觉。 |

先试一条只读指令。如果模型没有响应，检查服务地址、模型名、工具调用支持和认证信息。使用中文界面时，OCR 缺字也可能与 Windows 语言组件有关。

## 语音输入

Live Pilot 可独立安装和运行。全屏浮层和经典窗口共用一套语音处理代码，无需下载 MiniSkydive。文字输入无需麦克风或语音模型。

标准安装包含 CPU 语音依赖。允许 Windows 麦克风访问后即可开麦。首次开麦时，如果没有可用的识别模型，默认配置会从 Hugging Face 下载 [SenseVoice INT8](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17)（约 240 MB），校验后存入本机。也可以在启动前预下载。

```powershell
.\.venv\Scripts\python.exe -m live_pilot.voice_models
```

**可选 NVIDIA 加速**。在配有兼容驱动的 64 位 Windows 上，运行以下命令安装 CUDA 12 运行库并额外下载 Whisper large-v3-turbo。重启应用后，默认混合模式可用 SenseVoice 提供中间转写，用 GPU 完成最终识别。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-gpu.txt
.\.venv\Scripts\python.exe -m live_pilot.voice_models --whisper
```

**离线使用**。将配套的 `model.int8.onnx` 和 `tokens.txt` 放在下表指定的 SenseVoice 目录，或用 `LIVE_PILOT_SENSEVOICE_DIR` 指向已有模型。启动前设置 `$env:LIVE_PILOT_OFFLINE = '1'` 可禁止语音模型自动下载。此设置不影响云端决策请求。

[语音活动检测](live_pilot/voice_activity.py) 通过 ONNX Runtime 运行 faster-whisper 随包提供的 Silero VAD。模型准备与识别分别见 [voice_models.py](live_pilot/voice_models.py) 和 [asr_engine.py](live_pilot/asr_engine.py)。

## 路径配置

移动或重新克隆项目后，在新终端中按上面的命令使用基础 Python 重新创建虚拟环境。避免复制旧环境或从另一个虚拟环境嵌套创建。源码、工具和仓库内样本相对项目根目录查找。Windows 快捷方式如指向旧位置，需要更新目标。

启动器按以下顺序选择解释器，直接运行 `python -m live_pilot.skydive_overlay_app` 则使用当前 Python。

1. 环境变量 `LIVE_PILOT_PYTHON`。
2. 仓库内的 `.venv\Scripts\pythonw.exe` 或 `python.exe`。
3. 个人路径配置里的 `LIVE_PILOT_PYTHON`。
4. 打开启动器的 Python。

其他路径优先使用同名环境变量，然后读取可选的 `%USERPROFILE%\.live_pilot\paths.json`，最后使用下表默认值。配置写绝对路径，支持 `~` 和 Windows 环境变量。只需设置有差异的项。请使用自己信任的可执行文件。

| 键名 | 默认位置或用途 |
| --- | --- |
| `LIVE_PILOT_ASR_DIR` | `%LOCALAPPDATA%\LivePilot\models` |
| `LIVE_PILOT_SENSEVOICE_DIR` | `LIVE_PILOT_ASR_DIR\sensevoice` |
| `OLLAMA_MODELS` | `%USERPROFILE%\.ollama\models`，已独立运行的 Ollama 服务需另行配置 |
| `LIVE_PILOT_WORK_DIR` | `%USERPROFILE%\.live_pilot` 下的早期宿主数据、外部测试样本及演示结果 |
| `LIVE_PILOT_IPC_DESCRIPTOR` | 工作目录下的 `runtime\host_ipc.json`，宿主与 MCP 共用 |
| `LIVE_PILOT_SIDECAR` | 可选 iCode Dive 后端，默认从 Windows 安装目录查找 |

例如，将模型和早期演示数据放到自己的目录，保存文件后重启应用。修改路径不会自动迁移原有数据。

```json
{
  "LIVE_PILOT_ASR_DIR": "%LOCALAPPDATA%/LivePilot/models",
  "LIVE_PILOT_WORK_DIR": "~/LivePilotWorkspace"
}
```

## 工作原理

```mermaid
flowchart LR
    A[文字或本地语音转写] --> B[对话与任务状态]
    B --> C[AgentBrain]
    C <--> D[本地或云端模型]
    C --> E[工具注册与执行检查]
    E --> F[Windows 窗口和控件]
    F --> G[截图 / OCR / 控件状态]
    G --> C
    C --> H[回复或请求澄清]
```

| 代码入口 | 负责什么 |
| --- | --- |
| [浮层](live_pilot/skydive_overlay_app.py) · [对话](live_pilot/conversation_state.py) | 接收指令，处理语音续说、纠正和打断。 |
| [决策](live_pilot/agent_brain.py) · [工具](live_pilot/tool_registry.py) | 组织上下文，调用工具，根据执行证据判断任务是否完成。 |
| [桌面状态](live_pilot/desktop_state.py) · [定位](live_pilot/visual_targets.py) | 跟踪观测帧、窗口与目标坐标。 |
| [独立指针](live_pilot/visual_mouse.py) · [输入](live_pilot/independent_input.py) | 通过目标窗口消息和可用的控件接口执行操作。 |
| [循环保护](live_pilot/loop_guard.py) · [实例管理](live_pilot/instance_guard.py) | 限制重复动作，检查并发实例冲突。 |

## 隐私与控制

- **停止操作**可以双击 Esc 或使用停止按钮。已提交给其他应用的操作可能已经生效。遇到结果未知时，请先核对目标应用再重试。
- **独立指针**由浮层绘制。部分应用会拒绝后台消息，输入框也可能要求前台焦点。激活窗口会改变桌面前台，建议先离开敏感输入框。
- **云端数据**可能包含指令、转写文本、窗口标题、工具结果和屏幕内容。启用云端视觉时，截图可能发送给所选服务商。请先关闭不希望共享的页面。
- **本机文件**包括 `%USERPROFILE%\.live_pilot\settings.json`（可能含密钥）、该目录下的 `logs\` 和 `runtime\`。不要上传这些文件、浏览器用户目录、个人录音或未脱敏截图。

## 开发与测试

在仓库根目录运行以下命令，检查对话、浏览器输入、实例隔离、完成核验与重复操作保护。

```powershell
.\.venv\Scripts\python.exe -m unittest -v tests.test_v066_guards tests.test_v067_completion_and_speed tests.test_v068_voice_dialogue_browser_input tests.test_standalone_voice
```

部分测试依赖 Windows、本机模型或外部历史样本。缺少条件时请区分跳过与通过。外部基准脚本 `benchmark_0a1.py` 的路径安全测试依赖 Python 3.13+ 的 `os.path.isreserved`。早期脚本可能启动真实应用，执行前先阅读代码。不要在使用个人桌面时并行运行实机演示。

仓库还保留了早期 [独立宿主](live_pilot/run_host.py) 和 [MCP 服务](live_pilot/mcp_server.py)。普通桌面使用无需单独启动这些组件。

提交前运行 `git status --short` 和 `git diff --cached`，只暂存需要公开的文件。报告问题时请附系统版本、模型类型、复现步骤和脱敏后的错误提示。

## 致谢

感谢 [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive) 的作者和贡献者。Live Pilot 的 Windows 透明浮层、悬浮操作栏和字幕显示参考了 MiniSkydive 的设计与部分实现。早期版本使用过其语音接口，当前版本已独立实现语音处理流程。

MiniSkydive 采用 Apache License 2.0。具体参考文件、改动和依赖关系见[第三方声明](THIRD_PARTY_NOTICES.md)。

## 许可证

Live Pilot 采用 [Apache License 2.0](LICENSE)。你可以在遵守许可条款的前提下使用、修改和分发本项目，包括用于商业用途。

第三方依赖、外部模型及其权重适用各自的许可条款。
