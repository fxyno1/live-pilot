# Live Pilot

**English** | [简体中文](README.zh-CN.md)

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6.svg?logo=windows&logoColor=white)](#quick-start)
[![GitHub stars](https://img.shields.io/github/stars/fxyno1/live-pilot?style=social)](https://github.com/fxyno1/live-pilot/stargazers)
[![Release](https://img.shields.io/github/v/tag/fxyno1/live-pilot?label=release)](https://github.com/fxyno1/live-pilot/tags)

**An open-source, OpenAI Skydive-style Windows desktop agent — bring any OpenAI-compatible model (DeepSeek, Gemini, Qwen-VL, GPT) or local Ollama.**

Steer your real Windows desktop by **voice or text**. Watch a crisp white overlay pointer glide to each target, click across Win32, UWP/WinUI (Windows Settings), Chromium, and Electron apps, verify what actually changed, and **yield instantly the moment you touch your mouse**. Double-tap `Esc` to emergency-stop at any time.

**v0.6.9 · Windows · Python 3.12 · Experimental** · Apache 2.0

[Quick start](#quick-start) · [Real-time demos](#real-time-demos) · [How it works](#how-it-works) · [Share a test result](https://github.com/fxyno1/live-pilot/issues/new?template=desktop-task.yml) · [Launch kit](docs/launch-kit.md)

---

## Real-time demos

All recordings below play at **1× original speed** with page loads and real verification included.

### Wikipedia research → Notepad · 59 s

**“Search Wikipedia for Mount Fuji on the left. Find its elevation in the article. In Notepad on the right, type your introduction, three skills, the elevation and the source character by character. Leave the note unsaved.”**

![Live Pilot searches Wikipedia, reads the article and types the findings in Notepad](docs/live-pilot-search.gif)

[Typing close-up](docs/live-pilot-typing.gif) · [Recording notes and credits](docs/demo-credits.md)

### Google Search → NASA Science · 21 s

Live Pilot searches Google for `NASA Mars Moons`, opens the NASA Science page, and scrolls to the paragraph naming Phobos and Deimos. [Full-resolution MP4](docs/live-pilot-mars.mp4)

![Live Pilot searches Google and finds Phobos and Deimos on NASA Science](docs/live-pilot-mars.gif)

### Python docs → `itertools.count()` · 38 s

Live Pilot searches `itertools`, opens the module reference, scrolls to the summary table, and navigates into `count()`. [Full-resolution MP4](docs/live-pilot-python.mp4)

![Live Pilot searches the Python docs and opens the count example](docs/live-pilot-python.gif)

### Measured real-world runs (`deepseek-flash`, thinking disabled)

| Task | Elapsed | Outcome |
| --- | ---: | --- |
| Switch foreground window to an active meeting | **4.1 s** | 2 steps, verified |
| Google Search → NASA Mars Moons | **21 s** | Real-time recording above |
| Open Windows Settings → Windows Update & read pending updates | **21.6 s** | Single click + scroll, no loop |
| Find Google Earth (not installed locally) → Chrome → search Toyosato Elementary School | **34.7 s** | 12 rounds, all clicks hit first try, verified |
| Python docs → `itertools.count()` | **38 s** | Real-time recording above |
| Wikipedia Mount Fuji → Notepad character-by-character summary | **59 s** | Real-time recording above |

---

## Why Live Pilot?

- **Model-agnostic**: Works with any OpenAI-compatible `/chat/completions` endpoint (DeepSeek, Gemini, Qwen-VL, OpenAI) or local **Ollama** (`gemma4:e2b`, `qwen3-vl`, etc.). Not locked to a single vendor.
- **Universal Windows clicking (Skydive-aligned)**: Uses split-stage Win32 `SendInput` (`0xE001` virtual desktop coords) tagged with per-action random `dwExtraInfo` (`0xD2xxxxxx` / `0xC0xxxxxx`) so UWP/WinUI (`CoreWindow` / Windows Settings), Start Menu, Chrome, Electron, and Win32 apps all respond reliably.
- **Human-priority yield & safety**: Low-level `WH_MOUSE_LL` / `WH_KEYBOARD_LL` hooks separate Pilot's tagged injections from your physical mouse and keyboard. Move your real mouse and Pilot immediately yields and releases held buttons. Double-tap `Esc` to freeze everything instantly.
- **Coordinate-space & loop guards**: Unified `target_ref` / `space="image"` / `space="desktop"` mapping across `click_at`, `click_and_type`, `scroll_at`, and `drag` for high-DPI and multi-monitor desktops, plus dead-spot scroll interception, click-cluster recovery, and post-action verification.
- **Independent local voice input**: Built-in CPU SenseVoice INT8 + Silero VAD with optional NVIDIA CUDA Whisper large-v3-turbo hybrid mode and dynamic hotwords from open windows and dialogue context. Zero dependency on MiniSkydive.

| Feature | Live Pilot | Vendor-locked GUI APIs | Raw SendInput scripts |
| --- | :---: | :---: | :---: |
| Bring your own LLM / local Ollama | ✅ | ❌ | N/A |
| Windows UWP / WinUI / Chrome / Electron | ✅ | Cloud/VM or limited | ✅ |
| Human-priority yield (`dwExtraInfo` + `WH_MOUSE_LL`) | ✅ | Varies | ❌ |
| Local real-time voice + barge-in | ✅ | Separate stack | ❌ |
| Coordinate-space, loop & completion guards | ✅ | Partial | ❌ |
| Transparent overlay pointer & annotations | ✅ | Rare | ❌ |

---

## Try it out

| Ask Pilot | What to expect |
| --- | --- |
| “Tell me what options are on this page without clicking anything.” | Answers from the current screen. Great first smoke test. |
| “Find the browser I already have open and bring it to the front.” | Searches live windows and restores/activates the match. |
| “Open Windows Settings and check Windows Update status.” | Launches Settings, clicks Windows Update, reads and reports status. |
| “Switch this map to satellite view and verify it changed.” | Locates the layer control, clicks, re-observes, and confirms. |

You can add follow-up details across multiple utterances or interrupt mid-task. Start with a blank document or temporary browser window when testing.

---

## Quick start

Requirements: **Windows 10/11**, **Python 3.12 with Tk**, **Git**, **PowerShell**, and Windows OCR language packs matching your app UI language.

### 1. Install and launch

```powershell
git clone https://github.com/fxyno1/live-pilot.git
Set-Location live-pilot
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m live_pilot.skydive_overlay_app
```

You can also double-click `LivePilot.pyw` if `.pyw` files are associated with Python. Pass `--classic` for the classic window. Try text input first.

### 2. Choose a model

Open **Settings** in the overlay bar, choose a provider, and save:

| Provider | What to configure |
| --- | --- |
| Local Ollama | Start Ollama, pull a tool-calling model, and select it in Settings. Default: `gemma4:e2b`. |
| Cloud API | Enter an OpenAI-compatible base URL, model name, and your API key. Enable **Vision** for multimodal models that accept screenshots. |

---

## Voice input

Live Pilot runs its own speech pipeline shared by the overlay and classic windows. Text input works without a microphone or ASR weights.

The standard install includes CPU speech dependencies. On first microphone use, if no local model is found, Live Pilot downloads [SenseVoice INT8](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17) (~240 MB) from Hugging Face, verifies it, and stores it locally. To pre-download:

```powershell
.\.venv\Scripts\python.exe -m live_pilot.voice_models
```

**Optional NVIDIA GPU acceleration** (64-bit Windows with compatible driver):

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-gpu.txt
.\.venv\Scripts\python.exe -m live_pilot.voice_models --whisper
```

Hybrid mode uses SenseVoice (CPU) for low-latency partial transcripts and Whisper large-v3-turbo (GPU) for final recognition.

**Offline ASR**: place `model.int8.onnx` and `tokens.txt` in the SenseVoice folder (or set `LIVE_PILOT_SENSEVOICE_DIR`), and set `$env:LIVE_PILOT_OFFLINE = '1'` before launch to prevent automatic downloads.

See [voice_activity.py](live_pilot/voice_activity.py), [voice_models.py](live_pilot/voice_models.py), and [asr_engine.py](live_pilot/asr_engine.py).

---

## Path configuration

Environment variables take precedence, followed by optional `%USERPROFILE%\.live_pilot\paths.json`, then defaults below:

| Key | Default / Purpose |
| --- | --- |
| `LIVE_PILOT_PYTHON` | Python interpreter used by `LivePilot.pyw` |
| `LIVE_PILOT_ASR_DIR` | `%LOCALAPPDATA%\LivePilot\models` |
| `LIVE_PILOT_SENSEVOICE_DIR` | `LIVE_PILOT_ASR_DIR\sensevoice` |
| `OLLAMA_MODELS` | `%USERPROFILE%\.ollama\models` |
| `LIVE_PILOT_WORK_DIR` | `%USERPROFILE%\.live_pilot` |
| `LIVE_PILOT_IPC_DESCRIPTOR` | `runtime\host_ipc.json` under working directory |
| `LIVE_PILOT_SIDECAR` | Optional iCode Dive backend |

---

## How it works

```mermaid
flowchart LR
    A[Text or local speech transcript] --> B[Conversation & task state]
    B --> C[AgentBrain]
    C <--> D[Local or cloud LLM / VLM]
    C --> E[Tool registry & coordinate checks]
    E --> F["Skydive SendInput + WH_MOUSE_LL / UIA"]
    F --> G[Screenshots / OCR / visual diff]
    G --> C
    C --> H[Verified reply or clarification]
```

| Module | Responsibility |
| --- | --- |
| [skydive_overlay_app.py](live_pilot/skydive_overlay_app.py) · [conversation_state.py](live_pilot/conversation_state.py) | Transparent full-screen overlay, captions, multi-turn voice continuity, and barge-in. |
| [agent_brain.py](live_pilot/agent_brain.py) · [tool_registry.py](live_pilot/tool_registry.py) | Context orchestration, tool schemas, completion verification, and safe input routing. |
| [visual_mouse.py](live_pilot/visual_mouse.py) · [input_monitor.py](live_pilot/input_monitor.py) | Tagged split-stage `SendInput` driver, `WH_MOUSE_LL`/`WH_KEYBOARD_LL` human-priority yield, anchor restore, and self-bar dodging. |
| [desktop_state.py](live_pilot/desktop_state.py) · [visual_targets.py](live_pilot/visual_targets.py) | Observation caching, grid diffs, and unified `target_ref` / `image` / `desktop` coordinate conversion. |
| [loop_guard.py](live_pilot/loop_guard.py) · [instance_guard.py](live_pilot/instance_guard.py) | Dead-spot / oscillation loop prevention and single-instance mutex isolation. |

---

## Privacy and controls

- **Emergency stop**: double-tap `Esc` or click **Stop**. Actions already delivered to another app may have taken effect; inspect state before retrying.
- **Human priority & cursor restore**: physical mouse or keyboard input yields immediately without snapping the cursor back. Anchor restoration after completed clicks/scrolls is configurable in Settings.
- **Elevated windows**: standard-integrity processes cannot inject into Administrator windows (Windows UIPI); Pilot reports `elevated_blocked` and offers an explicit optional elevated restart.
- **Cloud payloads**: prompts, transcripts, window titles, tool receipts, and (when vision is enabled) screenshots are sent to your configured provider. Close private windows before enabling cloud vision.
- **Local secrets**: keep `%USERPROFILE%\.live_pilot\settings.json`, `logs\`, and `runtime\` private. Never commit keys, browser profiles, or personal recordings.

---

## Development and testing

```powershell
.\.venv\Scripts\python.exe -m unittest -v tests.test_skydive_sendinput_driver tests.test_pointer_first tests.test_v066_guards tests.test_v067_completion_and_speed tests.test_v068_voice_dialogue_browser_input tests.test_standalone_voice
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines and good first issues, and [CHANGELOG.md](CHANGELOG.md) for release history.

## Roadmap

- [ ] One-line PowerShell installer (`install.ps1`)
- [ ] UIA semantic-first fast path (`InvokePattern` / `SelectionItemPattern`) ahead of `SendInput` fallback for zero-flash background clicks
- [ ] Packaged MCP server mode for Claude Code / Codex / Antigravity interoperability
- [ ] Faster local app search indexing and less aggressive `title_changed` invalidation on newly opened browser tabs
- [ ] Multi-monitor negative-origin live test matrix and video benchmarks

## Acknowledgments

Thanks to the authors and contributors of [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive) (Apache 2.0). Live Pilot's transparent Windows overlay, floating bar, and caption design drew inspiration from MiniSkydive. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for exact references and dependencies.

## License

Licensed under the [Apache License 2.0](LICENSE). Third-party dependencies and model weights retain their respective licenses.
