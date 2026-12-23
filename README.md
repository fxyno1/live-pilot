# Live Pilot (Phase 0B)

统一单实例 Live Pilot 宿主、本地 IPC、薄 MCP stdio 适配器、8 态任务状态机、可插拔后端抽象与 Phase 0B 离线/竞态回归套件。

## 目录结构

- `live_pilot/protocol.py`：8 态任务状态机（`created / running / waiting_approval / paused / cancelling / cancelled / succeeded / failed`）、合法转移表、`TaskVersion` 四元组版本锁、`EvidenceReport` 模型。
- `live_pilot/backend.py`：`ExecutionBackend` 统一抽象、`BackendCapability`（Level 1 / 2 / 3 能力分级）、独立 `WindowObserver`、以及为后续预留的 `GroundingProvider`（本地快定位）与 `RealtimeDecisionBackend`（独立实时视觉决策后端）接口。
- `live_pilot/host.py`：单实例 Windows Named Mutex（`SingleInstanceGuard`）、单桌面互斥锁、版本与焦点拦截器、本地审批与急停/人工接管恢复权限控制、独立证据校验。
- `live_pilot/ipc.py`：同用户受限本地 loopback IPC（256-bit 随机令牌 + `icacls` 限制文件权限）。
- `live_pilot/mcp_server.py`：薄 MCP stdio 适配器（暴露 7 个工具，日志严格写 `stderr`，通过本地 IPC 连接唯一宿主）。
- `live_pilot/backends/icode_dive_sidecar.py`：原版 `D:\iCode Dive\resources\sidecar\icode-dive-sidecar.exe` 适配器（Level 2，支持完全离线隔离参数及 `--grounding-url` 预留）。
- `live_pilot/backends/race_harness.py`：可控延迟与乱序竞态测试桩（Level 3）与合成窗口状态观测器。
- `tests/`：单元、IPC/MCP 进程集成、原版 `iCode Dive` 离线集成、Phase 0B 回归与 Phase 0B.1 多线程/GBK 复现回归测试（共 32 项）。

## 启动与测试命令

```powershell
# 在 Windows 默认 GBK 环境下运行全部 Phase 0B / 0B.1 自动化测试（零云端请求、零真机点击）
cd E:\live-pilot
$env:PYTHONUTF8 = "0"
python -W default -m unittest discover -s tests -v

# 手动启动单实例宿主（Phase 0B 限定离线 mock provider + mock bridge，独立数据目录）
python -m live_pilot.run_host --provider mock --model mock-live --bridge mock --data-dir E:\live-pilot-p0\data\host_mock

# 在外部 Agent（如 DSH / Codex）中作为 MCP stdio server 配置
python -m live_pilot.mcp_server --descriptor E:\live-pilot-p0\runtime\host_ipc.json --client-name dsh
```
