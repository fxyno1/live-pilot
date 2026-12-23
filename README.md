# Live Pilot (v0.5)

Windows 桌面协作智能体。双击 [LivePilot.pyw](LivePilot.pyw) 或桌面快捷方式 `C:\Users\Dell\Desktop\Live-Pilot\启动 Live Pilot.lnk` 打开[全屏透明浮层和底部操作条](live_pilot/skydive_overlay_app.py)。用语音或文字直接表达目标，Pilot 会由本地大模型通过 Tool Calling 自主观察屏幕、动态检索本机应用、独立操控目标窗口，同时不抢占用户真实鼠标。启动参数 `--classic` 可打开原有[窗口界面](live_pilot/assistant_app.py)。

## v0.5 智能体架构

```text
用户语音 / 文字
  -> LocalASREngine (CPU ONNX: whisper-turbo-int8 默认 / sensevoice 回退)
  -> AppIndex 动态应用索引 + 通用音近/拼音候选 (无固定应用映射表)
  -> AgentBrain + OllamaBrainClient (默认 gemma4:e2b 原生 Tool Calling, 回滚 qwen3-vl:4b)
  -> ToolRegistry (45 个标准化工具，5 大能力域 + reply_user)
  -> 独立执行后端 (UIA / Win32 PostMessageW / Explorer COM / 隔离浏览器 CDP / 按需 qwen3-vl:4b 视觉定位)
  -> 真实 ToolResult 回执 + 循环/重复/未知副作用/取消保护 -> 简洁中文回复
```

- **[live_pilot/app_index.py](live_pilot/app_index.py)**：动态读取 Windows 开始菜单 AppsFolder（`Get-StartApps`）、桌面/开始菜单 `.lnk`、注册表（`App Paths` / `Uninstall`）和当前运行窗口（含最小化），支持 TTL 与 `%LOCALAPPDATA%\LivePilot\app_index_cache.json` 磁盘缓存，以及基于 `jellyfish` / `pypinyin` 的通用音近候选召回与动态热词。
- **[live_pilot/tool_registry.py](live_pilot/tool_registry.py)**：注册 45 个带 JSON Schema 的工具（环境观察 11、应用搜索与管理 10、独立鼠标与界面操作 10、文本与键盘 6、文件与文档 7、`reply_user` 1）。
- **[live_pilot/agent_brain.py](live_pilot/agent_brain.py)**：原生 Ollama `tools` 多步循环（失败时单次严格 JSON Schema 兜底）、滚动记忆摘要压缩、`num_ctx=8192`、耗时/步数/重复动作/`A→B→A→B` 循环/连续无变化/`outcome_unknown` 不盲目重试、`Gate` 取消令牌与脱敏调用轨迹。
- **[live_pilot/asr_engine.py](live_pilot/asr_engine.py)**：基于 `sherpa-onnx` 的 CPU 推理可插拔语音引擎，显存 100% 留给决策与视觉模型。支持 `whisper-turbo`（默认）、`sensevoice`（低延迟基线）以及预留的 `qwen3-asr` 适配口。
- **[live_pilot/app_activation.py](live_pilot/app_activation.py)**：将「窗口激活/恢复前置」与「移动系统鼠标」彻底分离，绝不注入系统鼠标移动。
- **[live_pilot/skydive_overlay_app.py](live_pilot/skydive_overlay_app.py)**：保留全屏点击穿透透明浮层、`WDA_EXCLUDEFROMCAPTURE`、独立 `Pilot` 动画指针、底部悬浮栏、开口打断（提前快照窗口环境）、停止按钮与双击 Esc 急停。

## 启动与依赖配置

本机已配置环境可直接双击 `LivePilot.pyw`（使用 `E:\程序\MiniSkydive\.venv\Scripts\pythonw.exe`）。在其他 Windows Python 3.12（含 Tk）环境中：

```powershell
python -m pip install -r requirements.txt
python -m live_pilot.skydive_overlay_app
```

运行前请检查以下本机模型与组件：

- **决策与视觉模型（Ollama，默认目录 `D:/Ollama/models`）**：
  - 默认决策大脑：`gemma4:e2b`（原生 Tool Calling，RTX 4060 Laptop 8GB 下热推理约 207 ms）。
  - 按需视觉定位（`locate_icon`）及回滚大脑：`qwen3-vl:4b`（图标定位 4/4，平均误差 2.9 px）。
  - 回滚方式：实例化 `SkydiveOverlayApp(..., brain_model="qwen3-vl:4b")`。
- **本地语音识别（CPU ONNX，默认目录 `D:\LivePilotModels`，可用环境变量 `LIVE_PILOT_ASR_DIR` 覆盖）**：
  - 默认：`whisper-turbo-int8`（`D:\LivePilotModels\whisper-turbo-int8\`，含 `turbo-encoder.int8.onnx`、`turbo-decoder.int8.onnx`、`turbo-tokens.txt`），默认 `num_threads=8`。
  - 回退/基线：`sensevoice`（`%LOCALAPPDATA%\MiniSkydive\models\sensevoice\`，含 `model.int8.onnx`、`tokens.txt`）。
  - 语音 VAD 依赖外部 MiniSkydive 工程提供的 `skydive_agent` 0.2.0 与 `sherpa-onnx`、`silero-vad`（可在相同环境执行 `python -m pip install -e "E:\程序\MiniSkydive"`，按实际路径替换）。
- **系统能力**：Windows UI Automation、PowerShell 与 WinRT OCR（中文画面需安装中文 OCR 语言包）。

仓库仅包含应用源码、宿主、测试代码、泛化测试集和三段合成语音演示样本。模型权重、虚拟环境、外部依赖工程、IPC 凭据、日志和私人截图均留在本机。

## 安全与独立鼠标约束

- 正式路径禁止使用 `SendInput` 注入鼠标移动、`SetCursorPos`、`mouse_event`、`pyautogui.moveTo` 或隐藏系统鼠标。
- 独立点击/双击/右击/滚动通过 UIA、`PostMessageW`、Explorer COM 或显式注册的隔离浏览器 CDP 会话执行；用户可同时自由移动真实鼠标。
- `drag` 工具在无受控 CDP 会话时明确返回 `unsupported`，不会退回系统鼠标拖拽。
- 对忽略后台消息的窗口（例如部分非 CDP Electron/自绘应用），返回 `unverified` 并停止重试，绝不抢占用户鼠标。
- 前景键盘输入需要单独授权；敏感操作保留确认；连续按两次 Esc 或点击停止按钮可立即急停。

## 测试与验证

```powershell
# 运行 v0.5 智能体、动态索引、泛化音近匹配、工具注册与护栏单测
cd E:\live-pilot
python -m unittest tests.test_v05_agent -v

# 运行独立指针相关隔离测试（浏览器用例需本机 Chrome）
python -m unittest tests.test_screen_agent tests.test_pointer_continuation tests.test_independent_pointer -v

# 早期接管测试依赖 Python 3.13+（os.path.isreserved）
C:\Python314\python.exe -m unittest tests.test_phase0c_takeover -v
```

`tests/data/generalization_cases.json` 保存独立泛化测试数据（含虚构软件名），与业务实现严格分离。`scripts/v03_live_accept.py` 为历史真机验收脚本，不属于上面的隔离测试。

## 早期宿主与 MCP 集成（Phase 0B）

统一单实例 Live Pilot 宿主、本地 IPC、薄 MCP stdio 适配器、8 态任务状态机、可插拔后端抽象与 Phase 0B 离线/竞态回归套件。

### 目录结构

- `live_pilot/protocol.py`：8 态任务状态机（`created / running / waiting_approval / paused / cancelling / cancelled / succeeded / failed`）、合法转移表、`TaskVersion` 四元组版本锁、`EvidenceReport` 模型。
- `live_pilot/backend.py`：`ExecutionBackend` 统一抽象、`BackendCapability`（Level 1 / 2 / 3 能力分级）、独立 `WindowObserver`、以及为后续预留的 `GroundingProvider`（本地快定位）与 `RealtimeDecisionBackend`（独立实时视觉决策后端）接口。
- `live_pilot/host.py`：单实例 Windows Named Mutex（`SingleInstanceGuard`）、单桌面互斥锁、版本与焦点拦截器、本地审批与急停/人工接管恢复权限控制、独立证据校验。
- `live_pilot/ipc.py`：同用户受限本地 loopback IPC（256-bit 随机令牌 + `icacls` 限制文件权限）。
- `live_pilot/mcp_server.py`：薄 MCP stdio 适配器（暴露 7 个工具，日志严格写 `stderr`，通过本地 IPC 连接唯一宿主）。
- `live_pilot/backends/icode_dive_sidecar.py`：原版 `D:\iCode Dive\resources\sidecar\icode-dive-sidecar.exe` 适配器（Level 2，支持完全离线隔离参数及 `--grounding-url` 预留）。
- `live_pilot/backends/race_harness.py`：可控延迟与乱序竞态测试桩（Level 3）与合成窗口状态观测器。
- `tests/`：单元、IPC/MCP 进程集成、原版 `iCode Dive` 离线集成、Phase 0B 回归与 Phase 0B.1 多线程/GBK 复现回归测试（共 32 项）。

### 宿主启动与测试命令

```powershell
# 早期宿主回归需要原开发机的测试环境和外部依赖
cd E:\live-pilot
$env:PYTHONUTF8 = "0"
python -W default -m unittest tests.test_phase0b_regressions tests.test_phase0b1_codex_repros -v

# 手动启动单实例宿主（Phase 0B 限定离线 mock provider + mock bridge，独立数据目录）
python -m live_pilot.run_host --provider mock --model mock-live --bridge mock --data-dir E:\live-pilot-p0\data\host_mock

# 在外部 Agent（如 DSH / Codex）中作为 MCP stdio server 配置
python -m live_pilot.mcp_server --descriptor E:\live-pilot-p0\runtime\host_ipc.json --client-name dsh
```
