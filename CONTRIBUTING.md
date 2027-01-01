# Contributing to Live Pilot

Thank you for helping improve Live Pilot! Every contribution—bug reports, real desktop test logs (redacted), documentation improvements, and PRs—is welcome.

## Development setup

```powershell
git clone https://github.com/fxyno1/live-pilot.git
Set-Location live-pilot
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Run the core offline test suite before submitting a PR:

```powershell
.\.venv\Scripts\python.exe -m unittest -v `
  tests.test_skydive_sendinput_driver `
  tests.test_pointer_first `
  tests.test_v066_guards `
  tests.test_v067_completion_and_speed `
  tests.test_v068_voice_dialogue_browser_input `
  tests.test_standalone_voice
```

Also run:

```powershell
git diff --check
```

## Design principles

1. **General primitives, no app-specific hacks**: Fix issues at the OS, geometry, input, or state-machine layer instead of adding rules for specific websites, brands, or apps.
2. **Human priority is non-negotiable**: Any physical mouse/keyboard input from the user must yield immediately. Double-tap `Esc` must always freeze actions.
3. **Never fake verification**: Distinguish "input dispatched" from "outcome verified". Never silence failing tests or weaken safety assertions.
4. **No secrets or personal data**: Never commit API keys, `%USERPROFILE%\.live_pilot\settings.json`, logs, browser profiles, personal audio, or unredacted screenshots.

## Good first areas

- UIA semantic-first fast path (`InvokePattern` / `SelectionItemPattern`) before `SendInput` fallback.
- One-line PowerShell installer script (`install.ps1`).
- Smarter app index lookup to reduce redundant `search_apps` calls.
- Packaging the MCP server interface for interoperability with Claude Code, Codex, and Antigravity.
- Multi-monitor / mixed-DPI test coverage and redacted task feedback via the [Desktop Task Issue Template](https://github.com/fxyno1/live-pilot/issues/new?template=desktop-task.yml).
