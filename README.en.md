# Live Pilot

[简体中文](README.md) | **English**

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

**A Windows desktop agent you can steer by voice or text.** Ask Live Pilot to bring a hidden window forward, point out a button, or click it and check what changed. Watch the pointer on the overlay and double-tap Esc to stop.

**v0.6.8 · Windows · Python 3.12 · Experimental** · Ollama / OpenAI-compatible API

[Quick start](#quick-start) · [Share a test result](https://github.com/fxyno1/live-pilot/issues/new?template=desktop-task.yml)

**“Search Wikipedia for Mount Fuji on the left. Find its elevation in the article. In Notepad on the right, type your introduction, three skills, the elevation and the source character by character. Leave the note unsaved.”**

![Live Pilot searches Wikipedia, reads the article and types the findings in Notepad](docs/live-pilot-search.gif)

**59 seconds of real-time desktop footage.** Live Pilot searches Wikipedia for Mount Fuji, scrolls to find its elevation, then switches to Notepad and types its introduction, three skills, the elevation and the source character by character. [Typing close-up](docs/live-pilot-typing.gif) · [Recording notes and credits](docs/demo-credits.md)

## Browser searches in real time

### From Google to NASA · 21 seconds

Live Pilot searches Google for `NASA Mars Moons`, opens the NASA Science result and scrolls to the paragraph naming both moons. [Full-resolution MP4](docs/live-pilot-mars.mp4)

![Live Pilot searches Google and finds Phobos and Deimos on NASA Science](docs/live-pilot-mars.gif)

### Finding a function in the Python docs · 38 seconds

Live Pilot searches for `itertools`, retries a missed link, opens the module reference and follows the table to the example for `count()`. [Full-resolution MP4](docs/live-pilot-python.mp4)

![Live Pilot searches the Python docs and opens the count example](docs/live-pilot-python.gif)

[Voice input](#voice-input) · [Path configuration](#path-configuration) · [How it works](#how-it-works) · [Privacy and controls](#privacy-and-controls) · [Development and testing](#development-and-testing) · [Acknowledgments](#acknowledgments) · [License](#license)

## Try it out

| Ask Pilot | What to expect |
| --- | --- |
| “Tell me what options are on this page without clicking anything.” | Pilot answers from the screen. This is a good first test. |
| “Find the browser I already have open and bring it to the front.” | Pilot looks through existing windows and tries to activate the matching one. |
| “Switch this map to satellite view and check that it worked.” | Pilot locates the layer control, clicks it, checks the map again, and reports the result. |

You can add details as you speak or interrupt Pilot during a task. Speech recognition, overlapping windows, and how each app handles background input can affect the result. Start with a blank document or a temporary browser window.

## Quick start

You need Windows, Python 3.12 with **Tk**, Git, and PowerShell. Live Pilot uses Windows WinRT OCR to read text on the screen. Install the Windows OCR components for the languages used in your apps.

### 1. Install the base dependencies

Run these commands in PowerShell. They call the virtual environment’s Python interpreter directly, so you can leave your execution policy unchanged.

```powershell
git clone https://github.com/fxyno1/live-pilot.git
Set-Location live-pilot
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m live_pilot.skydive_overlay_app
```

You can also double-click `LivePilot.pyw` in the repository root if Windows associates `.pyw` files with Python. Pass `--classic` to open the classic window. Try text input first.

### 2. Choose a model

Open Settings in the overlay, choose a provider, and save your configuration.

| Provider | What to configure |
| --- | --- |
| Local Ollama | Start Ollama, install a model that supports tool calling, and select its name in Settings. The default model name is `gemma4:e2b`. |
| Cloud API | Enter an OpenAI-compatible endpoint, a model name, and your own API key. To share screenshots with the model, choose one that accepts images and enable vision. |

Try a read-only request first. If the model doesn’t respond, check the endpoint, model name, tool-calling support, and credentials. If OCR misses Chinese characters, check that the matching Windows language components are installed.

## Voice input

Live Pilot runs independently of MiniSkydive. The overlay and classic window share Live Pilot’s speech pipeline. Text input works without a microphone or speech recognition weights.

The standard install includes CPU speech dependencies. Grant microphone access in Windows. On first microphone use, the default configuration downloads [SenseVoice INT8](https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17) (about 240 MB) from Hugging Face if no suitable model is available. Live Pilot verifies the download before installing it locally. To prepare the model before launching the app, run the following command.

```powershell
.\.venv\Scripts\python.exe -m live_pilot.voice_models
```

**Optional NVIDIA acceleration**. On 64-bit Windows with a compatible driver, install the CUDA 12 runtime libraries and download Whisper large-v3-turbo. Restart the app to let hybrid mode use SenseVoice for partial transcripts and the GPU for final recognition.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-gpu.txt
.\.venv\Scripts\python.exe -m live_pilot.voice_models --whisper
```

**Offline speech recognition**. Place matching `model.int8.onnx` and `tokens.txt` files in the SenseVoice directory listed below, or point `LIVE_PILOT_SENSEVOICE_DIR` to an existing model. Set `$env:LIVE_PILOT_OFFLINE = '1'` before launch to prevent automatic speech model downloads. This setting does not disable requests to a cloud decision model.

[Voice activity detection](live_pilot/voice_activity.py) runs the Silero VAD model bundled with faster-whisper through ONNX Runtime. See [voice_models.py](live_pilot/voice_models.py) for model setup and [asr_engine.py](live_pilot/asr_engine.py) for recognition.

## Path configuration

After moving or cloning the project, open a fresh terminal and use the base Python installation to recreate the virtual environment as shown above. Avoid copying an old environment or creating one inside another. Live Pilot resolves source files, tools, and bundled samples relative to the repository root. Update any Windows shortcuts that still point to the old location.

`LivePilot.pyw` looks for a Python interpreter in the following order. Running `python -m live_pilot.skydive_overlay_app` directly uses the current interpreter.

1. The `LIVE_PILOT_PYTHON` environment variable.
2. `.venv\Scripts\pythonw.exe` or `.venv\Scripts\python.exe` in the repository.
3. `LIVE_PILOT_PYTHON` in your personal path configuration.
4. The interpreter that opened the launcher.

For other paths, Live Pilot checks the corresponding environment variable first, then the optional `%USERPROFILE%\.live_pilot\paths.json` file, and finally the defaults below. Set only the entries you want to override. Use absolute paths. You can include `~` and Windows environment variables. Only point Live Pilot to executables you trust.

| Key | Default location or purpose |
| --- | --- |
| `LIVE_PILOT_ASR_DIR` | `%LOCALAPPDATA%\LivePilot\models` |
| `LIVE_PILOT_SENSEVOICE_DIR` | `LIVE_PILOT_ASR_DIR\sensevoice` |
| `OLLAMA_MODELS` | `%USERPROFILE%\.ollama\models`. Configure a separately running Ollama service independently. |
| `LIVE_PILOT_WORK_DIR` | `%USERPROFILE%\.live_pilot` for legacy host data, external test fixtures, and demo results |
| `LIVE_PILOT_IPC_DESCRIPTOR` | `runtime\host_ipc.json` under the working directory, shared by the host and MCP server |
| `LIVE_PILOT_SIDECAR` | Optional iCode Dive backend. Live Pilot searches Windows installation directories by default. |

For example, save the following in `paths.json` and restart Live Pilot. Changing a path does not move existing files.

```json
{
  "LIVE_PILOT_ASR_DIR": "%LOCALAPPDATA%/LivePilot/models",
  "LIVE_PILOT_WORK_DIR": "~/LivePilotWorkspace"
}
```

## How it works

```mermaid
flowchart LR
    A[Text or local speech transcript] --> B[Conversation and task state]
    B --> C[AgentBrain]
    C <--> D[Local or cloud model]
    C --> E[Tool registry and execution checks]
    E --> F[Windows apps and controls]
    F --> G[Screenshots / OCR / Control state]
    G --> C
    C --> H[Reply or ask for clarification]
```

| Source | Responsibility |
| --- | --- |
| [Overlay](live_pilot/skydive_overlay_app.py) · [Conversation](live_pilot/conversation_state.py) | Accept instructions and handle follow-ups, corrections, and interruptions. |
| [Agent](live_pilot/agent_brain.py) · [Tools](live_pilot/tool_registry.py) | Build context, call tools, and check the results before reporting completion. |
| [Desktop state](live_pilot/desktop_state.py) · [Visual targets](live_pilot/visual_targets.py) | Track screen observations, windows, and target coordinates. |
| [Pointer](live_pilot/visual_mouse.py) · [Input](live_pilot/independent_input.py) | Send messages to the target window and interact with controls through available interfaces. |
| [Loop guard](live_pilot/loop_guard.py) · [Instance guard](live_pilot/instance_guard.py) | Limit repeated actions and detect conflicts between running instances. |

## Privacy and controls

- **To stop Pilot**, press Esc twice or use the Stop button. Actions already sent to an app may have taken effect. If the outcome is uncertain, check the target app before retrying.
- **The overlay draws Pilot’s pointer.** Some apps ignore background messages, and some text fields require foreground focus. Activating a window can change which app receives input. Move focus away from sensitive fields before starting a task.
- **Cloud requests** may include instructions, transcripts, window titles, tool results, and screen content. With cloud vision enabled, Live Pilot may send screenshots to your provider. Close anything you don’t want to share.
- **Local files** include `%USERPROFILE%\.live_pilot\settings.json`, which may contain credentials, and the `logs\` and `runtime\` folders next to it. Keep these files, browser profiles, personal recordings, and unredacted screenshots private.

## Development and testing

Run the following command from the repository root to check conversation handling, browser input, instance isolation, completion checks, and safeguards against repeated actions.

```powershell
.\.venv\Scripts\python.exe -m unittest -v tests.test_v066_guards tests.test_v067_completion_and_speed tests.test_v068_voice_dialogue_browser_input tests.test_standalone_voice
```

Some tests require Windows, local models, or external fixtures. Check which tests were skipped when prerequisites are missing. The path safety tests for the external `benchmark_0a1.py` script require `os.path.isreserved` from Python 3.13 or later. Read older scripts before running them because they may open real applications. Avoid running desktop demos while you’re using the same desktop.

The repository also includes a legacy [standalone host](live_pilot/run_host.py) and [MCP server](live_pilot/mcp_server.py). You can use the desktop app without starting either service separately.

Before committing, run `git status --short` and `git diff --cached`. Stage only files you intend to publish. When reporting a problem, include your Windows version, model type, steps to reproduce, and redacted error messages.

## Acknowledgments

We thank the authors and contributors of [MiG-NJU/MiniSkydive](https://github.com/MiG-NJU/MiniSkydive). Live Pilot draws on MiniSkydive’s design and implementation of the transparent Windows overlay, floating controls, and captions. Earlier versions used its speech interfaces. Live Pilot now maintains its own speech pipeline.

MiniSkydive is licensed under Apache License 2.0. See [Third-party notices](THIRD_PARTY_NOTICES.md) for the source files, adaptations, and runtime dependencies.

## License

Live Pilot is licensed under the [Apache License 2.0](LICENSE). You may use, modify, and distribute the project, including for commercial purposes, subject to the license terms.

Third-party dependencies, external models, and model weights are subject to their own licenses.
