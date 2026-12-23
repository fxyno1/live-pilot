# Live Pilot

Windows 桌面协作助手。桌面入口在 [LivePilot.pyw](LivePilot.pyw)，主界面在 [assistant_app.py](live_pilot/assistant_app.py)。可以用文字或语音下达指令，让 Pilot 指向目标、查找文档内容或操作支持的窗口。

## 启动桌面助手

本机已配置的环境可直接双击 `LivePilot.pyw`，它使用 `E:\程序\MiniSkydive\.venv\Scripts\pythonw.exe`。在其他路径下，使用已安装依赖、带 Tk 的 Windows Python 3.12，从仓库根目录运行以下命令。

```powershell
python -m pip install -r requirements.txt
python -m live_pilot.assistant_app
```

启动前请检查以下本机依赖。

- 规划与图标定位使用 Ollama 的 `qwen3-vl:4b`。当前 [LocalModel.start](live_pilot/assistant_local.py) 在本机回环地址上启动服务，设置的模型目录为 `D:/Ollama/models`。如需在其他机器运行，请先准备对应模型并核对目录。
- 语音依赖外部 MiniSkydive 工程提供的 `skydive_agent`，本机使用 0.2.0 版。可在相同环境运行 `python -m pip install -e "E:\程序\MiniSkydive"`，按实际路径替换。语音识别需要本地 Silero 和 SenseVoice 模型缓存，SenseVoice 已禁用自动下载。
- 窗口操作依赖 Windows UI Automation、PowerShell 和 WinRT OCR。操作中文画面需要相应的 OCR 语言支持。

仓库包含应用、宿主、测试、脚本和三段合成语音演示样本。模型权重、外部依赖工程、个人环境、IPC 凭据和历史测试截图留在本机。

## 操作和验证

“帮我指一下”只显示位置。点击或滚动优先调用控件，也可向支持的窗口投递消息，不调用系统鼠标代替。普通浏览器和部分自绘控件可能忽略窗口消息。前景键盘输入需要单独授权，连续按两次 Esc 可急停。

以下命令运行指针相关的隔离测试。浏览器用例需要本机 Chrome，使用临时配置和本地测试页。部分历史测试写有原开发机路径，需要在原目录或调整路径后运行。

```powershell
python -m unittest tests.test_pointer_continuation tests.test_independent_pointer -v
```

`scripts/v03_live_accept.py` 是历史真机验收脚本，涉及桌面输入。它不属于上面的隔离测试。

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
