# Changelog

All notable changes to Live Pilot are documented in this file.

## v0.6.9 — 2027-01-01

### Universal Skydive-style input & coordinate fixes
- **Skydive-aligned `SendInput` engine** (`live_pilot/visual_mouse.py`, `live_pilot/input_monitor.py`):
  - Replaced legacy `PostMessageW`-only overlay clicks with split-stage Win32 `SendInput` (`0xE001` virtual desktop absolute coordinates) so UWP/WinUI (`CoreWindow` / Windows Settings), Start Menu, Chromium, Electron, and Win32 apps all respond reliably.
  - Added per-action random 32-bit `dwExtraInfo` tag minting (`0xD2xxxxxx` actions / `0xC0xxxxxx` loopback probes) with TTL cleanup and `WH_MOUSE_LL` / `WH_KEYBOARD_LL` discrimination for immediate human-priority yield and held-button release.
  - Added `GetLastInputInfo` idle helper, `release_held()` emergency cleanup, `input_monitor_unhealthy` safety refusal, and zero-pixel `probe_loopback()` self-check.
  - Fixed `_normalize_virtual_desktop()` to map accurately over `(vw - 1)` / `(vh - 1)`.
  - Automatically dodges Pilot's own floating bar before injecting clicks.
- **Unified coordinate space for `scroll_at` and `drag`** (`live_pilot/visual_targets.py`, `live_pilot/tool_registry.py`, `live_pilot/agent_brain.py`):
  - Added `resolve_scroll()` and `resolve_drag()` supporting `target_ref`, `space="image"`, and `space="desktop"` so thumbnail coordinates never silently land in the top-left corner on high-DPI displays.
  - Omitting `x, y` in `scroll_at` now defaults to the active foreground work window center.
  - Added red crosshair feedback on zero-change scrolls and `scroll_dead_spot` (`loop_prevented`) interception after 2 unchanged scrolls in the same ±80 px region.
- **Pointer-first & packaged UWP frame verification** (`live_pilot/independent_input.py`, `live_pilot/agent_brain.py`, `live_pilot/pilot_cursor_engine.py`, `live_pilot/skydive_overlay_app.py`):
  - Added `_packaged_process()` and `_verified_frame_content()` checks for `ApplicationFrameHost.exe` → packaged `Windows.UI.Core.CoreWindow`.
  - Added `_automatic_tab()` guard so Tab/Shift+Tab navigation is only used when explicitly requested by the user.
  - Tuned white triangle pointer scale and distance-scaled smooth glide timing.
- **Bug fixes**:
  - Added missing `import re` and `import ctypes` in `live_pilot/tool_registry.py` (fixes `launch_application` `NameError: name 're' is not defined` and enables native edit writes).
  - Added missing `import os` in `live_pilot/skydive_overlay_app.py` (fixes `_get_expected_pointer_target` lookup).
  - Preserved `asr_backend` when saving settings in `live_pilot/settings_dialog.py` and restored the `restore_anchor` toggle.
- **Docs & tests**:
  - Added `tests/test_skydive_sendinput_driver.py` and `tests/test_pointer_first.py`.
  - Promoted English `README.md` as default landing page, moved Chinese documentation to `README.zh-CN.md`, and added `CONTRIBUTING.md`, `CHANGELOG.md`, and `docs/launch-kit.md`.

### Verified highlights (2026-12-30 real desktop runs, `deepseek-flash`, thinking disabled)
- Zero-move Win32 `SendInput → WH_MOUSE_LL` loopback probe: `receipt_ok=true`, `moved_cursor=false`, `0.23 ms`.
- Switch foreground window to Tencent Meeting: **4.1 s** (2 steps, verified).
- Open Windows Settings → Windows Update: **21.6 s** (single click + scroll, no oscillation loop).
- Find Google Earth (not installed) → Chrome → search Toyosato Elementary School: **34.7 s** (12 rounds, all clicks hit first try, verified).

## v0.6.8
- Standalone voice pipeline (independent of MiniSkydive) with CPU SenseVoice INT8 + Silero VAD and optional CUDA Whisper large-v3-turbo hybrid mode.
- Continuous multi-segment dialogue state, soft-pause barge-in handling, and dynamic context hotwords.
- Portable paths configuration, Apache 2.0 license, third-party notices, and real-time browser search demo recordings.

## v0.6.7
- Semantic completion verification fixes distinguishing task success from user-requested negative constraints.
- 0–1000 coordinate ruler grid for `locate_icon`, frame/OCR caching, and adaptive inline settle waits.
