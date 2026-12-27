"""General-purpose visual state-action loop guard for Live Pilot.

Prevents arbitrary GUI action cycles (1-step toggles, 2-step A<->B state-flipping
oscillations even with huge single-step visual diffs, 3/4-step multi-action cycles,
and dynamic-background periodic action loops) without hardcoding any app, website,
or coordinate.

Graph-theoretic invariant:
    Any cycle in a finite GUI state space occurs iff the agent revisits a previously
    seen visual state `S_k` and attempts an `action_key` that already led away from
    `S_k` earlier in the same turn (or repeats a multi-step action period `p in 2..4`
    when dynamic animation prevents exact visual matching).

Two-tier response:
    1. First loop hit -> Pre-execution intercept (`decision="intercept"`) BEFORE the
       redundant action fires, instructing the model to abandon the forbidden zone and
       pivot to another region/strategy so the task can still succeed.
    2. Repeated loop hit -> Clean hard stop (`decision="stop"`) so an agent can NEVER
       spin indefinitely.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .desktop_state import compute_grid_diff

_READ_ONLY_OR_DEDICATED_TOOLS = frozenset({
    "observe_screen",
    "wait_for_change",
    "locate_icon",
    "locate_element",
    "list_windows",
    "list_application_windows",
    "inspect_window",
    "list_ui_elements",
    "read_screen_text",
    "get_active_window",
    "search_apps",
    "search_running_apps",
    "capture_region",
    "reply_user",
    "draw_annotation",
    # Scroll has dedicated boundary / oscillation / streak guards in AgentBrain.
    "scroll_at",
    "scroll",
})

_STEPPER_KEYS = frozenset({
    "up", "down", "left", "right",
    "backspace", "delete", "pageup", "pagedown",
    "home", "end", "tab", "space",
})

_EXPLICIT_REPEAT_RE = re.compile(
    r"(?:(?:点|按|切|放|缩|翻|滑|双击|单击)\s*\d+\s*次|连点|多点几下|反复|来回|重复\s*\d*\s*次)",
    re.I,
)


def has_explicit_repeat_intent(utterance: str) -> bool:
    return bool(_EXPLICIT_REPEAT_RE.search(str(utterance or "")))


@dataclass
class LoopDecision:
    decision: str = "allow"  # "allow" | "intercept" | "stop"
    reason: str = ""  # "" | "visual_state_cycle" | "action_period_cycle" | "action_cycle"
    cycle_kind: str = ""
    message: str = ""
    action_key: str = ""
    desc: str = ""


class VisualLoopGuard:
    """Turn-scoped visual state transition graph and periodic action loop detector."""

    def __init__(
        self,
        *,
        click_cluster_radius: int = 40,
        state_global_diff_thresh: float = 0.035,
        state_max_tile_thresh: float = 0.18,
        explicit_repeat_intent: bool = False,
        max_intercepts: int = 2,
    ) -> None:
        self.click_cluster_radius = max(8, int(click_cluster_radius))
        self.state_global_diff_thresh = float(state_global_diff_thresh)
        self.state_max_tile_thresh = float(state_max_tile_thresh)
        self.explicit_repeat_intent = bool(explicit_repeat_intent)
        self.max_intercepts = max(1, int(max_intercepts))

        self._states: List[Dict[str, Any]] = []
        self._current_state_id: int = -1
        self._last_frame_id: int = -1
        self._click_anchors: List[Tuple[int, int]] = []
        # state_id -> {action_key: [to_state_id, ...]}
        self._state_actions: Dict[int, Dict[str, List[int]]] = {}
        self._action_seq: List[Tuple[str, str, bool]] = []  # (action_key, desc, had_visual_change)
        self._transitions: List[Dict[str, Any]] = []
        self._forbidden_zones: List[str] = []
        self._intercept_count: int = 0

    @property
    def current_state_id(self) -> int:
        return self._current_state_id

    @property
    def intercept_count(self) -> int:
        return self._intercept_count

    @property
    def forbidden_zones(self) -> List[str]:
        return list(self._forbidden_zones)

    def forbidden_summary(self) -> str:
        if not self._forbidden_zones:
            return ""
        return "、".join(self._forbidden_zones[-6:])

    def _add_forbidden(self, desc: str) -> None:
        d = str(desc or "").strip()
        if d and d not in self._forbidden_zones:
            self._forbidden_zones.append(d)

    def _cluster_point(self, x: int, y: int) -> int:
        r = self.click_cluster_radius
        best_idx = -1
        best_dist = r + 1
        for idx, (ax, ay) in enumerate(self._click_anchors):
            dist = max(abs(x - ax), abs(y - ay))
            if dist <= r and dist < best_dist:
                best_dist = dist
                best_idx = idx
        if best_idx >= 0:
            return best_idx
        self._click_anchors.append((int(x), int(y)))
        return len(self._click_anchors) - 1

    def register_observation(self, record: Any) -> Tuple[int, bool]:
        """Classify `record` against previously seen visual states.

        Returns `(state_id, revisited)`. If `record` lacks a grayscale grid (e.g. headless
        mock tests without images), returns `(-1, False)` without falsely merging states.
        """
        if record is None:
            return (-1, False)
        fid = int(getattr(record, "frame_id", -1) or -1)
        if fid >= 0 and fid == self._last_frame_id and self._current_state_id >= 0:
            return (self._current_state_id, False)
        grid = getattr(record, "grid_gray", None)
        fg_hwnd = int(getattr(record, "fg_hwnd", 0) or 0)
        fg_title = str(getattr(record, "fg_title", "") or "")
        if grid is None:
            self._last_frame_id = fid
            self._current_state_id = -1
            return (-1, False)

        best_id = -1
        best_gdiff = float("inf")
        for st in self._states:
            st_hwnd = st["fg_hwnd"]
            if fg_hwnd and st_hwnd and fg_hwnd != st_hwnd:
                continue
            gdiff, max_tile, changed_tiles = compute_grid_diff(st["grid"], grid)
            same_visual = (
                (gdiff < self.state_global_diff_thresh and max_tile < self.state_max_tile_thresh)
                or (gdiff < 0.020 and changed_tiles <= 3)
            )
            if same_visual and gdiff < best_gdiff:
                best_gdiff = gdiff
                best_id = st["id"]

        self._last_frame_id = fid
        if best_id >= 0:
            prev_id = self._current_state_id
            self._states[best_id]["visits"] += 1
            self._current_state_id = best_id
            # Only report `revisited=True` when returning from a DIFFERENT state (completed a cycle)
            revisited = (prev_id >= 0 and prev_id != best_id)
            return (best_id, revisited)

        new_id = len(self._states)
        self._states.append({
            "id": new_id,
            "fg_hwnd": fg_hwnd,
            "fg_title": fg_title,
            "grid": grid,
            "visits": 1,
        })
        self._current_state_id = new_id
        return (new_id, False)

    def normalize_action(self, tool_name: str, args: Dict[str, Any]) -> Tuple[str, str]:
        """Map `(tool_name, resolved_args)` to a stable `(action_key, human_desc)` pair."""
        name = str(tool_name or "").strip()
        if not name or name in _READ_ONLY_OR_DEDICATED_TOOLS:
            return ("", "")
        a = args if isinstance(args, dict) else {}

        if name in ("click_at", "click", "double_click", "right_click"):
            if "x" in a and "y" in a:
                try:
                    x, y = int(a["x"]), int(a["y"])
                    pid = self._cluster_point(x, y)
                    btn = "right" if name == "right_click" else str(a.get("button") or "left").lower()
                    dbl = bool(name == "double_click" or a.get("double", False))
                    return (f"click:p{pid}:{btn}:{int(dbl)}", f"点击 ({x}, {y})")
                except (TypeError, ValueError):
                    pass
            tgt = str(a.get("target") or a.get("label") or "").strip()
            if tgt:
                return (f"click_t:{tgt[:32].lower()}", f"点击「{tgt[:20]}」")
            return ("", "")

        if name == "click_and_type":
            txt = str(a.get("text") or "").strip()[:32]
            sub = int(bool(a.get("submit", False)))
            if "x" in a and "y" in a:
                try:
                    x, y = int(a["x"]), int(a["y"])
                    pid = self._cluster_point(x, y)
                    return (f"click_type:p{pid}:{txt}:{sub}", f"点击 ({x}, {y}) 并输入「{txt[:16]}」")
                except (TypeError, ValueError):
                    pass
            return (f"click_type:{txt}:{sub}", f"输入「{txt[:16]}」")

        if name in ("type_and_enter", "type_text"):
            txt = str(a.get("text") or "").strip()[:32]
            sub = int(bool(a.get("submit", name == "type_and_enter")))
            return (f"{name}:{txt}:{sub}", f"输入「{txt[:16]}」")

        if name == "hotkey":
            combo = str(a.get("combo") or a.get("keys") or "").strip().lower().replace(" ", "")
            if combo:
                return (f"hotkey:{combo}", f"快捷键 {combo}")
            return ("", "")

        if name == "press_key":
            key = str(a.get("key") or "").strip().lower()
            if key:
                return (f"key:{key}", f"按键 {key}")
            return ("", "")

        if name == "drag":
            try:
                x1, y1 = int(a["x1"]), int(a["y1"])
                x2, y2 = int(a["x2"]), int(a["y2"])
                p1 = self._cluster_point(x1, y1)
                p2 = self._cluster_point(x2, y2)
                return (f"drag:p{p1}->p{p2}", f"拖拽 ({x1},{y1})->({x2},{y2})")
            except (KeyError, TypeError, ValueError):
                return ("", "")

        if name in ("activate_window", "switch_window", "launch_application", "close_window", "minimize_window", "restore_window"):
            q = str(a.get("query") or a.get("target") or a.get("launch_target") or a.get("hwnd") or "").strip().lower()[:40]
            if q:
                return (f"{name}:{q}", f"{name}({q[:20]})")
            return ("", "")

        return ("", "")

    def _is_stepper_key_action(self, action_key: str) -> bool:
        return action_key.startswith("key:") and action_key[4:] in _STEPPER_KEYS

    def check_before_action(
        self,
        from_state_id: int,
        tool_name: str,
        args: Dict[str, Any],
        *,
        summarize_progress_fn: Optional[Any] = None,
    ) -> LoopDecision:
        """Inspect whether executing `(tool_name, args)` from `from_state_id` would repeat a cycle."""
        action_key, desc = self.normalize_action(tool_name, args)
        if not action_key:
            return LoopDecision("allow")

        progress_str = ""
        if callable(summarize_progress_fn):
            try:
                progress_str = str(summarize_progress_fn() or "")
            except Exception:
                progress_str = ""

        # --- Path A: Graph-complete Visual State-Action Revisit Check ---
        # Triggered iff we are back in a previously visited state `from_state_id` AND
        # `action_key` ALREADY led away from `from_state_id` to another state earlier!
        if from_state_id >= 0:
            prev_targets = (self._state_actions.get(from_state_id) or {}).get(action_key) or []
            departed_before = sum(1 for t in prev_targets if t != from_state_id)
            repeat_threshold = 4 if self.explicit_repeat_intent else (2 if self._is_stepper_key_action(action_key) else 1)
            if departed_before >= repeat_threshold:
                self._add_forbidden(desc)
                self._intercept_count += 1
                recent_pair = " ↔ ".join(
                    dict.fromkeys([d for _k, d, _vc in self._action_seq[-4:]] + [desc])
                )
                if self._intercept_count < self.max_intercepts:
                    msg = (
                        f"⚠️ 检测到视觉状态循环：你在当前界面（状态 S{from_state_id}）之前已经执行过「{desc}」，"
                        f"画面跳转后又绕回到了相同界面（往复路径：{recent_pair}）。"
                        "已拦截本次重复操作并将该区域加入本轮禁区。"
                        "请立刻放弃先前的方位/路径假设，全局重新检视截图的四个角落和工具栏（如左下/左上/顶部），"
                        "或用不含方位假设的描述调用 `locate_icon` 重新查找；若确实找不到目标，请调用 `reply_user` 诚实告知用户。"
                    )
                    return LoopDecision(
                        decision="intercept",
                        reason="visual_state_cycle",
                        cycle_kind="state_action_revisit",
                        message=msg,
                        action_key=action_key,
                        desc=desc,
                    )
                prog_tail = f"（{progress_str}）" if progress_str else ""
                stop_msg = (
                    f"检测到反复在相同界面状态间循环（已尝试：{self.forbidden_summary() or desc}）{prog_tail}，"
                    "多次换路仍回到原界面，已停止以避免死循环。请直接告诉我更具体的按钮位置或下一步操作。"
                )
                return LoopDecision(
                    decision="stop",
                    reason="visual_state_cycle",
                    cycle_kind="state_action_revisit",
                    message=stop_msg,
                    action_key=action_key,
                    desc=desc,
                )

        # --- Path B: Periodic Multi-Action Cycle Fallback (handles dynamic/video backgrounds & no-frame mocks) ---
        seq_keys = [k for k, _d, _vc in self._action_seq] + [action_key]

        # B1: Zero-visual-change 2-cycle jitter (`A -> B -> A -> B` with no verified visual progress) -> immediate stop
        if (
            not self.explicit_repeat_intent
            and len(seq_keys) >= 4
            and seq_keys[-1] == seq_keys[-3]
            and seq_keys[-2] == seq_keys[-4]
            and seq_keys[-1] != seq_keys[-2]
            and not any(vc for _k, _d, vc in self._action_seq[-3:])
        ):
            prog_tail = f"（{progress_str}）" if progress_str else ""
            return LoopDecision(
                decision="stop",
                reason="action_cycle",
                cycle_kind="no_change_ab_cycle",
                message=f"检测到无进展往复操作{prog_tail}，已停止并等待新的指示。",
                action_key=action_key,
                desc=desc,
            )

        # B2: Multi-step periodic cycle `p in (2, 3, 4)` even when dynamic video/animation defeats visual matching.
        # Require `2*p + 1` steps (e.g. A -> B -> A -> B -> [A]) so we intercept on re-entry to A (clean state),
        # NOT on B (which may be closing a wrong popup/view).
        cycles_needed = 3 if self.explicit_repeat_intent else 2
        for period in (2, 3, 4):
            needed = cycles_needed * period + 1
            if len(seq_keys) < needed:
                continue
            tail = seq_keys[-needed:]
            if len(set(tail[-period:])) < 2:
                continue
            if all(tail[i] == tail[i - period] for i in range(period, needed)):
                self._add_forbidden(desc)
                self._intercept_count += 1
                if self._intercept_count < self.max_intercepts:
                    msg = (
                        f"⚠️ 检测到 {period} 步周期性往复循环：你正在反复重复相同操作序列并企图再次执行「{desc}」。"
                        "已拦截本次重复操作并加入本轮禁区；请立刻切换全新操作区域或策略，若仍无法推进请调用 `reply_user` 如实汇报。"
                    )
                    return LoopDecision(
                        decision="intercept",
                        reason="action_period_cycle",
                        cycle_kind=f"period_{period}_cycle",
                        message=msg,
                        action_key=action_key,
                        desc=desc,
                    )
                prog_tail = f"（{progress_str}）" if progress_str else ""
                return LoopDecision(
                    decision="stop",
                    reason="action_period_cycle",
                    cycle_kind=f"period_{period}_cycle",
                    message=f"检测到持续往复循环操作（{self.forbidden_summary() or desc}）{prog_tail}，已停止以避免死循环。",
                    action_key=action_key,
                    desc=desc,
                )

        return LoopDecision("allow", action_key=action_key, desc=desc)

    def record_transition(
        self,
        *,
        step: int,
        from_state_id: int,
        action_key: str,
        desc: str,
        to_state_id: int,
        had_visual_change: bool,
    ) -> None:
        if not action_key:
            return
        self._action_seq.append((action_key, desc, bool(had_visual_change)))
        if from_state_id >= 0 and to_state_id >= 0:
            self._state_actions.setdefault(from_state_id, {}).setdefault(action_key, []).append(to_state_id)
        self._transitions.append({
            "step": int(step),
            "from_state": int(from_state_id),
            "action_key": action_key,
            "desc": desc,
            "to_state": int(to_state_id),
            "had_visual_change": bool(had_visual_change),
        })
