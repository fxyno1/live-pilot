# Live Pilot

**简体中文** | [English](README.en.md)

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

用语音或文字指挥 Windows 桌面。Live Pilot 会观察窗口和屏幕，调用工具执行操作，再检查画面或控件是否发生了预期变化。透明浮层上的独立指针会显示它准备点哪里。

**v0.6.8 · Windows · Python 3.12 · 实验性项目**

[快速开始](#快速开始) · [语音输入](#语音输入) · [路径配置](#路径配置) · [工作原理](#工作原理) · [隐私与控制](#隐私与控制) · [开发与测试](#开发与测试) · [致谢](#致谢) · [许可证](#许可证)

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

也可以双击项目根目录的 `LivePilot.pyw`（需要 Windows 将 .pyw 文件关联到 Python）。传入 `--classic` 可使用经典窗口。基础依赖不包含模型权重和完整语音环境，可以先使用文字输入。

### 2. 选择决策模型

打开浮层的设置，选择一种模型来源并保存。

| 来源 | 需要准备 |
| --- | --- |
| 本地 Ollama | 启动 Ollama，准备支持工具调用的模型，在设置中选择匹配的模型名。代码默认值是 `gemma4:e2b`。 |
| 云端 API | 填写兼容 OpenAI 接口的服务地址、模型名和自己的 API Key。需要看图时，选择支持图像输入的模型并启用视觉。 |

先试一条只读指令。如果模型没有响应，检查服务地址、模型名、工具调用支持和认证信息。使用中文界面时，OCR 缺字也可能与 Windows 语言组件有关。

## 语音输入

语音为可选功能。开麦前需要可用的录音设备、Windows 麦克风权限和以下额外依赖。

- **语音活动检测**使用外部 MiniSkydive 工程的 `skydive_agent`。仓库未包含该工程。已有兼容源码时，在同一虚拟环境安装它及所需的 VAD 依赖。
- **SenseVoice** 使用 `sherpa-onnx`，读取 `%LOCALAPPDATA%\MiniSkydive\models\sensevoice\` 中的 `model.int8.onnx` 和 `tokens.txt`。
- **faster-whisper** 使用 `faster-whisper` 包。模型缓存位于 `LIVE_PILOT_ASR_DIR` 指定目录下的 `faster-whisper-cache`，默认根目录为 `%LOCALAPPDATA%\LivePilot\models`。GPU 推理还需匹配的 CUDA 运行库。

运行下例时，输入本机 MiniSkydive 源码目录。环境变量需在启动应用前设置。

```powershell
$env:LIVE_PILOT_ASR_DIR = Join-Path $env:LOCALAPPDATA 'LivePilot\models'
$miniSkydive = Read-Host 'MiniSkydive 源码目录'
.\.venv\Scripts\python.exe -m pip install -e "$miniSkydive"
.\.venv\Scripts\python.exe -m pip install sherpa-onnx silero-vad faster-whisper
```

默认混合策略会根据本地模型和硬件选择后端。安装 Python 包不等于已经备好模型。具体检测条件见 [asr_engine.py](live_pilot/asr_engine.py)。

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
| `LIVE_PILOT_SENSEVOICE_DIR` | `%LOCALAPPDATA%\MiniSkydive\models\sensevoice` |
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
.\.venv\Scripts\python.exe -m unittest -v tests.test_v066_guards tests.test_v067_completion_and_speed tests.test_v068_voice_dialogue_browser_input
```

部分测试依赖 Windows、本机模型或外部历史样本。缺少条件时请区分跳过与通过。外部基准脚本 `benchmark_0a1.py` 的路径安全测试依赖 Python 3.13+ 的 `os.path.isreserved`。早期脚本可能启动真实应用，执行前先阅读代码。不要在使用个人桌面时并行运行实机演示。

仓库还保留了早期 [独立宿主](live_pilot/run_host.py) 和 [MCP 服务](live_pilot/mcp_server.py)。普通桌面使用无需单独启动这些组件。

提交前运行 `git status --short` 和 `git diff --cached`，只暂存需要公开的文件。报告问题时请附系统版本、模型类型、复现步骤和脱敏后的错误提示。

## 致谢

感谢 [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive) 的作者和贡献者。Live Pilot 的 Windows 透明浮层、悬浮操作栏和字幕显示参考了 MiniSkydive 的设计与部分实现。语音活动检测和经典语音识别路径还会调用其 `skydive_agent` 包。

MiniSkydive 采用 Apache License 2.0。具体参考文件、改动和依赖关系见[第三方声明](THIRD_PARTY_NOTICES.md)。

## 许可证

Live Pilot 采用 [Apache License 2.0](LICENSE)。你可以在遵守许可条款的前提下使用、修改和分发本项目，包括用于商业用途。

第三方依赖、外部模型及其权重适用各自的许可条款。
