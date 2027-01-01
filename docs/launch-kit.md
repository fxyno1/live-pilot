# Live Pilot Launch Kit

Ready-to-use metadata and organic community launch drafts for [fxyno1/live-pilot](https://github.com/fxyno1/live-pilot).

## 1. GitHub repository metadata

Copy into **GitHub → About (⚙)** on the repository page:

- **Description**:
  `Open-source Skydive-style Windows desktop agent with voice, tagged SendInput, human-priority yield, and any OpenAI-compatible LLM or local Ollama.`
- **Topics**:
  `computer-use` `gui-agent` `desktop-agent` `windows-automation` `voice-assistant` `deepseek` `ollama` `vlm` `sendinput` `uiautomation` `python` `mcp`

## 2. GitHub Release (`v0.6.9`) notes

Paste when creating a Release on tag `v0.6.9`:

> **Live Pilot v0.6.9** brings Skydive-aligned universal clicking to Windows so UWP/WinUI (Windows Settings), Start Menu, Chromium, Electron, and Win32 apps all respond reliably—while yielding instantly the moment you move your real mouse.
>
> Highlights:
> - Split-stage Win32 `SendInput` (`0xE001`) + per-action random `dwExtraInfo` tags + `WH_MOUSE_LL` / `WH_KEYBOARD_LL` human-priority yield.
> - Unified `target_ref` / `space="image"` / `space="desktop"` coordinate conversion for `scroll_at` and `drag`, plus `scroll_dead_spot` interception.
> - Fixed missing `re`, `ctypes`, and `os` imports and preserved `asr_backend` on settings save.
> - English default `README.md`, `CONTRIBUTING.md`, and `CHANGELOG.md`.
>
> Real desktop timings (`deepseek-flash`, thinking disabled):
> - Switch to Tencent Meeting: **4.1 s**
> - Windows Settings → Windows Update: **21.6 s**
> - Google Earth web search (not installed locally): **34.7 s** (all clicks hit first try)

---

## 3. English community drafts

### Show HN

**Title**:
`Show HN: Live Pilot – Open-source Skydive-style Windows desktop agent (BYO LLM or Ollama)`

**Body**:
> I built Live Pilot, an Apache 2.0 Windows desktop agent you can steer by voice or text using any OpenAI-compatible model (DeepSeek, Gemini, Qwen-VL, GPT) or local Ollama.
>
> A few design choices that made it work reliably on real desktops:
> - **Universal clicking with human-priority yield**: Split-stage Win32 `SendInput` (`0xE001` virtual-desktop coords) stamped with per-action random `dwExtraInfo` tokens so `WH_MOUSE_LL` / `WH_KEYBOARD_LL` hooks separate Pilot's events from your physical mouse and yield immediately when you move it. Works across Win32, UWP/WinUI (Settings), Chrome, and Electron.
> - **Coordinate-space & loop guards**: Unified `target_ref` / `space="image"` / `space="desktop"` mapping for clicks, scrolls, and drags on high-DPI/multi-monitor screens, plus dead-spot scroll interception and semantic completion verification.
> - **Local voice pipeline**: CPU SenseVoice INT8 + Silero VAD, with optional NVIDIA CUDA Whisper large-v3-turbo hybrid mode and barge-in.
>
> Normal-speed demos (no cuts): 21 s Google→NASA search, 38 s Python docs lookup, 59 s Wikipedia→Notepad summary, and a 34.7 s live run finding Google Earth and searching a landmark with DeepSeek Flash (thinking disabled).
>
> Repo: https://github.com/fxyno1/live-pilot
> Would love feedback on other Windows apps, multi-DPI setups, and where you'd want a UIA-first fast path.

### Reddit (`r/LocalLLaMA` / `r/AI_Agents` / `r/opensource`)

**Title**:
`Live Pilot (Apache 2.0): Skydive-style Windows desktop agent with local voice, human-priority mouse yield, and BYO LLM / Ollama`

*(Attach `docs/live-pilot-mars.mp4` or `docs/live-pilot-search.gif` directly — native video gets far better reach than bare links!)*

**Body**:
> Built an open-source Windows desktop agent inspired by the real-time Skydive experience, without locking you to one model provider (works with Ollama `gemma4:e2b` / `qwen3-vl`, DeepSeek, Gemini, OpenAI-compatible endpoints).
>
> What's under the hood:
> - Tagged split-stage `SendInput` (`dwExtraInfo`) + `WH_MOUSE_LL` so touching your physical mouse yields control immediately (double-tap `Esc` e-stop).
> - Works on UWP/WinUI Settings, Chrome, Electron, and Win32—not just legacy `PostMessageW`.
> - Local CPU SenseVoice INT8 speech + optional GPU Whisper large-v3-turbo hybrid mode.
> - All demos are 1× speed real runs (21 s Google search, 21.6 s Windows Update check, 34.7 s Google Earth search, 59 s Wikipedia→Notepad).
>
> Repo: https://github.com/fxyno1/live-pilot

### X / Twitter

> Open-sourced **Live Pilot** (Apache 2.0) — a Skydive-style Windows desktop agent you can drive with **any** LLM (DeepSeek, Gemini, GPT, or local Ollama).
>
> - Works across WinUI Settings, Chrome, Electron & Win32 (`dwExtraInfo`-tagged `SendInput`)
> - Touch your mouse → instant yield; double-tap Esc → stop
> - Built-in local voice (SenseVoice / optional GPU Whisper)
> - 1× speed runs: 21s Google→NASA, 34.7s Google Earth search
>
> github.com/fxyno1/live-pilot

---

## 4. 中文社区首发稿

### V2EX（创造）/ 掘金 / 知乎

**标题**：
`开源了一个对标 OpenAI Skydive 的 Windows 实时桌面智能体：Live Pilot（支持 DeepSeek/Gemini/Ollama，动鼠标秒让位）`

**正文**：
> 一直在折腾 Windows 上的实时桌面 Agent，最终开源了这个项目：**Live Pilot**（Apache 2.0）。
>
> **核心特点：**
> 1. **不绑定 ChatGPT**：任意 OpenAI 兼容 API（DeepSeek Flash / Gemini / Qwen-VL / GPT）或本地 Ollama 都能跑。
> 2. **全应用通用点击（对标 Skydive 实现）**：最初试过纯后台 `PostMessageW`，但在 Windows 系统设置（UWP/WinUI `CoreWindow`）、开始菜单等现代应用上会被静默丢弃；后来改成了 **分阶段 `SendInput`（`0xE001`）+ 每次随机 `dwExtraInfo` 打标 + `WH_MOUSE_LL` 低级钩子**——既通杀各类窗口，又能毫秒级区分自己注入与用户物理输入，**动鼠标立即让位 + 双击 Esc 急停**。
> 3. **防死循环与高分屏坐标统一**：`click_at` / `click_and_type` / `scroll_at` / `drag` 全部统一 `target_ref` / `space="image"` / `space="desktop"` 坐标换算，加上原地空滚拦截（`scroll_dead_spot`）、点击簇重定位和结果语义核验。
> 4. **自带本地语音链路**：CPU SenseVoice INT8 + Silero VAD，可选 RTX GPU 跑 Whisper large-v3-turbo 混合识别与打断。
>
> **真机实测（1× 原速，DeepSeek Flash 关思考）：**
> - 切到腾讯会议窗口：**4.1 s**
> - Google 搜 NASA 火星卫星：**21 s**
> - 打开 Windows 系统设置查更新：**21.6 s**（1 次点击 + 滚动，无死循环）
> - 查找谷歌地球并在网页版搜索丰乡小学旧校舍：**34.7 s**（12 轮，全部点击 1 次命中）
> - 维基百科查富士山 → 记事本逐字撰写：**59 s**
>
> 仓库地址：https://github.com/fxyno1/live-pilot
> 仓库里附了全部原速 GIF/MP4，欢迎试用和提 Issue 反馈你在不同 Windows 软件上的实测结果！

---

## 5. Awesome Lists to submit PRs to

Submit clean, single-line PRs matching each list's formatting rules:
- `e2b-dev/awesome-ai-agents`
- `corca-ai/awesome-computer-use` (or active `awesome-computer-use` / `awesome-gui-agents` lists on GitHub)
- `deepseek-ai/awesome-deepseek-integration` (highlight DeepSeek Flash tool-calling integration)
- `ollama/ollama` community integrations / related Awesome Ollama lists
- `ruanyf/weekly`（阮一峰科技爱好者周刊 Issue 投稿，中文社区曝光极高！）
