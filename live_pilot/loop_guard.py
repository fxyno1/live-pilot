"""General-purpose visual state-action loop & runaway-streak guard for Live Pilot.

Prevents:
1. Arbitrary GUI state-action cycles (1-step toggles, 2-step A<->B state flips even with
   huge single-step visual diffs, 3/4-step cycles, dynamic-video periodic loops).
2. Unbounded same-action streaks where every click keeps changing the screen (e.g.
   mis-clicking zoom-out 17 times in a row while trying to inspect a map).
3. Unintended consecutive backtrack oscillations (`A -> B -> C -> B -> A`) while
   preserving intentional single-step returns (e.g. detail -> back to list) and
   explicit user-requested repetition counts.
4. Unauthorized retries of high-risk or `outcome_unknown` actions.
5. Negation bypasses ("不要连点", "不要点", "点三次，不对，改成一次") via structured
   `RepeatPolicy` parsing that separates permission from count and binds counts to
   action scope and target.

Zero hardcoded apps, websites, UI regions, or pixel coordinates.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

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

_CLICK_TOOLS = frozenset({"click_at", "click", "double_click", "right_click"})

_STEPPER_KEYS = frozenset({
    "up", "down", "left", "right",
    "backspace", "delete", "pageup", "pagedown",
    "home", "end", "tab", "space",
})

_HIGH_RISK_KW_RE = re.compile(
    r"(?:发送|提交|删除|清空|卸载|转账|支付|付款|下单|确认购买|永久|send|submit|delete|pay|transfer|checkout)",
    re.I,
)

# Clause splitters indicating self-correction / revocation ("点三次，不对，改成一次")
_CORRECTION_SPLIT_RE = re.compile(
    r"(?:[，,；;。！!\s]+(?:不对|不是|算了|别了|等等|等一下|改成|改为|换成|还是|其实|只(?:要|需|点|按|放大|缩小))|(?:不对|算了|改成|改为|换成)[，,：\s]*)",
    re.I,
)

# Negations that forbid clicking altogether ("不要点", "别点击")
_FORBID_CLICK_RE = re.compile(
    r"(?:(?:不要|别|勿|禁止|不能|不要再|别再)\s*(?:去|乱|随便)?\s*(?:点击|点它|点这|点按|点一下|点(?!\s*评|\s*赞|\s*餐))(?!.*?(?:连点|多次|连续|反复))|\b(?:don'?t|do\s+not|never|stop)\s+click(?:ing)?\b)",
    re.I,
)

# Negations that forbid pressing keys ("不要按", "别按回车")
_FORBID_KEY_RE = re.compile(
    r"(?:(?:不要|别|勿|禁止|不能|不要再|别再)\s*(?:去|乱|随便)?\s*(?:按键|按回车|按下|按(?!\s*照|\s*需))(?!.*?(?:连续|反复|多次))|\b(?:don'?t|do\s+not|never|stop)\s+press(?:ing)?\b)",
    re.I,
)

# Negations that forbid repeating ("不要连点", "别反复切换", "不要连续放大")
_FORBID_REPEAT_RE = re.compile(
    r"(?:(?:不要|别|勿|禁止|不能|不要再|别再)\s*(?:一直|不停|持续|连续|连着|反复|来回|重复|多次|多|连)|只(?:点|按|切|放大|缩小|翻)?\s*(?:一|1)\s*(?:次|下|步|级|页)|\b(?:don'?t|do\s+not|never|stop)\s+(?:repeat|keep\s+clicking|spam)\b)",
    re.I,
)

_CN_DIGIT = {
    "零": 0, "〇": 0,
    "一": 1, "二": 2, "两": 2, "俩": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

_NUM_PAT = r"(?:\d{1,2}|[一二两俩三四五六七八九]?十[一二三四五六七八九]?|[一二两俩三四五六七八九])"

_EXACT_COUNT_RE = re.compile(
    rf"(?P<verb>连续\s*放大|连续\s*缩小|连续\s*点击|连续\s*翻页|连续\s*切换|来回\s*切换|反复\s*切换|放大|缩小|点击|双击|单击|连点|点|按|切(?:换)?|翻(?:页)?|滑(?:动)?|改成|改为|只要|只需|共)?\s*(?<![上下每这那另任])(?P<num>{_NUM_PAT})\s*(?P<unit>次|下|步|级|页)",
    re.I,
)

_EXACT_COUNT_EN_RE = re.compile(
    r"(?P<verb>zoom\s*in|zoom\s*out|click|press|switch|tap|scroll)?\s*(?P<num>\d{1,2})\s*(?:times|steps|pages)\b",
    re.I,
)

_FUZZY_REPEAT_RE = re.compile(
    r"(?:连点|多点几下|多按几下|多点几次|反复|来回|重复|多次|连续\s*(?:放大|缩小|点击|翻页|切换|按)|一直\s*(?:点|按|放大|缩小))",
    re.I,
)

_VISUAL_QA_RE = re.compile(
    r"(?:[？?]$|(?:是不是|对不对|是.+吗|是.+吧|不一样|什么意思|这是什么|哪里|哪个|为什么|咋回事|帮我看(?:看|下)|看看(?:这个|这里|图上)))",
    re.I,
)

_EXPLICIT_ACT_VERB_RE = re.compile(
    r"(?:打开|关闭|切换|放大|缩小|点击|点一下|搜索|查一下|帮我查|输入|发送|提交|删除|下载|滚动|翻页|截图|拖拽|最小化|最大化|圈出|标出)",
    re.I,
)


def _parse_cn_or_int(raw: str) -> Optional[int]:
    s = str(raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if 0 <= val <= 99 else None
    if s in _CN_DIGIT:
        return _CN_DIGIT[s]
    if "十" in s:
        left, right = s.split("十", 1)
        tens = 1 if not left else _CN_DIGIT.get(left, -1)
        ones = 0 if not right else _CN_DIGIT.get(right, -1)
        if tens >= 0 and ones >= 0:
            return tens * 10 + ones
    return None


def _infer_action_scope(text: str) -> str:
    t = str(text or "").strip().lower()
    if not t:
        return "any"
    if any(k in t for k in ("放大", "拉近", "zoom in", "zoom_in")):
        return "zoom_in"
    if any(k in t for k in ("缩小", "拉远", "zoom out", "zoom_out")):
        return "zoom_out"
    if any(k in t for k in ("翻页", "翻", "下一页", "上一页", "page")):
        return "page"
    if any(k in t for k in ("切换", "切", "switch")):
        return "switch"
    if any(k in t for k in ("按", "press", "键")):
        return "key"
    if any(k in t for k in ("点击", "连点", "双击", "单击", "点", "click", "tap")):
        return "click"
    return "any"


@dataclass
class RepeatPolicy:
    """Structured repetition permission & count policy derived from a user utterance."""
    mode: str = "unspecified"  # "forbid" | "unspecified" | "exact" | "fuzzy"
    count: Optional[int] = None
    action_scope: str = "any"  # "zoom_in" | "zoom_out" | "click" | "key" | "switch" | "page" | "any"
    forbid_click: bool = False
    forbid_key: bool = False
    forbid_repeat: bool = False
    is_visual_qa: bool = False
    final_clause: str = ""


def parse_repeat_policy(utterance: str) -> RepeatPolicy:
    """Parse user repetition intent with negation, self-correction, Chinese/Arabic numerals, and scope."""
    raw = str(utterance or "").strip()
    if not raw:
        return RepeatPolicy()

    # 1. Detect self-corrections / revocations ("点三次，不对，改成一次", "放大五次，算了不要连点")
    parts = [p.strip() for p in _CORRECTION_SPLIT_RE.split(raw) if p and p.strip()]
    prior_scope = _infer_action_scope(raw)
    final_clause = parts[-1] if len(parts) > 1 else raw
    is_visual_qa = bool(_VISUAL_QA_RE.search(final_clause)) and not bool(_EXPLICIT_ACT_VERB_RE.search(final_clause))

    # 2. Negations take absolute precedence over any earlier repeat phrasing
    if _FORBID_REPEAT_RE.search(final_clause):
        # Check if clause also forbids clicking altogether (e.g. "不要连点，也不要点")
        forbid_click = bool(_FORBID_CLICK_RE.search(final_clause)) and "连点" not in final_clause
        scope = _infer_action_scope(final_clause)
        if scope == "any":
            scope = prior_scope
        # Distinguish "只点一次" (exact count 1) vs "不要连点" (forbid repeat)
        m_one = _EXACT_COUNT_RE.search(final_clause)
        if m_one and _parse_cn_or_int(m_one.group("num")) == 1 and not any(k in final_clause for k in ("不要", "别", "勿", "禁止", "不能")):
            return RepeatPolicy(
                mode="exact", count=1, action_scope=scope,
                forbid_click=False, forbid_repeat=True,
                is_visual_qa=is_visual_qa, final_clause=final_clause,
            )
        return RepeatPolicy(
            mode="forbid", count=0 if forbid_click else 1, action_scope=scope,
            forbid_click=forbid_click, forbid_repeat=True,
            is_visual_qa=is_visual_qa, final_clause=final_clause,
        )

    if _FORBID_CLICK_RE.search(final_clause):
        return RepeatPolicy(
            mode="forbid", count=0, action_scope="click",
            forbid_click=True, forbid_key=bool(_FORBID_KEY_RE.search(final_clause)), forbid_repeat=True,
            is_visual_qa=is_visual_qa, final_clause=final_clause,
        )

    if _FORBID_KEY_RE.search(final_clause):
        return RepeatPolicy(
            mode="forbid", count=0, action_scope="key",
            forbid_click=False, forbid_key=True, forbid_repeat=True,
            is_visual_qa=is_visual_qa, final_clause=final_clause,
        )

    # 3. Exact numeric counts (Chinese or Arabic numerals), taking the LAST match in the final clause
    matches = list(_EXACT_COUNT_RE.finditer(final_clause))
    if matches:
        m = matches[-1]
        num = _parse_cn_or_int(m.group("num"))
        if num is not None and num >= 1:
            verb = str(m.group("verb") or "")
            unit = str(m.group("unit") or "")
            scope = _infer_action_scope(verb or final_clause)
            if scope == "any":
                if unit == "页":
                    scope = "page"
                elif prior_scope != "any":
                    scope = prior_scope
            return RepeatPolicy(
                mode="exact",
                count=num,
                action_scope=scope,
                forbid_click=False,
                forbid_repeat=(num == 1),
                is_visual_qa=False,
                final_clause=final_clause,
            )

    en_matches = list(_EXACT_COUNT_EN_RE.finditer(final_clause))
    if en_matches:
        m = en_matches[-1]
        num = _parse_cn_or_int(m.group("num"))
        if num is not None and num >= 1:
            scope = _infer_action_scope(str(m.group("verb") or final_clause))
            if scope == "any":
                scope = prior_scope
            return RepeatPolicy(
                mode="exact",
                count=num,
                action_scope=scope,
                forbid_click=False,
                forbid_repeat=(num == 1),
                is_visual_qa=False,
                final_clause=final_clause,
            )

    # 4. Fuzzy repeat intent (bounded, NEVER unlimited)
    if _FUZZY_REPEAT_RE.search(final_clause):
        scope = _infer_action_scope(final_clause)
        if scope == "any":
            scope = prior_scope
        return RepeatPolicy(
            mode="fuzzy",
            count=None,
            action_scope=scope,
            forbid_click=False,
            forbid_repeat=False,
            is_visual_qa=False,
            final_clause=final_clause,
        )

    return RepeatPolicy(
        mode="unspecified",
        count=None,
        action_scope=prior_scope,
        forbid_click=False,
        forbid_repeat=False,
        is_visual_qa=is_visual_qa,
        final_clause=final_clause,
    )


def has_explicit_repeat_intent(utterance: str) -> bool:
    """Backward-compatible boolean helper: True iff user explicitly authorized >=2 repetitions."""
    pol = parse_repeat_policy(utterance)
    if pol.mode == "forbid" or pol.forbid_repeat or pol.forbid_click:
        return False
    if pol.mode == "exact":
        return (pol.count or 0) >= 2
    return pol.mode == "fuzzy"


@dataclass
class LoopDecision:
    decision: str = "allow"  # "allow" | "intercept" | "stop"
    reason: str = ""  # "" | "visual_state_cycle" | "action_period_cycle" | "action_cycle" | "repeated_action_streak" | "state_backtrack_oscillation" | "forbidden_by_user_intent" | "exact_count_reached" | "outcome_unknown_no_retry"
    cycle_kind: str = ""
    message: str = ""
    advisory: str = ""  # Non-blocking verification hint (e.g. after 2nd identical click)
    action_key: str = ""
    target_key: str = ""
    desc: str = ""
    exact_scope_matched: bool = False


class VisualLoopGuard:
    """Turn-scoped visual state transition graph, streak limiter, and backtrack detector."""

    def __init__(
        self,
        *,
        click_cluster_radius: int = 40,
        state_global_diff_thresh: float = 0.035,
        state_max_tile_thresh: float = 0.18,
        explicit_repeat_intent: Optional[bool] = None,
        repeat_policy: Optional[RepeatPolicy] = None,
        utterance: str = "",
        max_intercepts: int = 2,
        default_streak_intercept_at: int = 4,
        default_streak_hard_stop_at: int = 6,
    ) -> None:
        self.click_cluster_radius = max(8, int(click_cluster_radius))
        self.state_global_diff_thresh = float(state_global_diff_thresh)
        self.state_max_tile_thresh = float(state_max_tile_thresh)
        self.max_intercepts = max(1, int(max_intercepts))
        self.default_streak_intercept_at = max(2, int(default_streak_intercept_at))
        self.default_streak_hard_stop_at = max(self.default_streak_intercept_at + 1, int(default_streak_hard_stop_at))

        if repeat_policy is not None:
            self.policy = repeat_policy
        elif utterance:
            self.policy = parse_repeat_policy(utterance)
        elif explicit_repeat_intent is True:
            self.policy = RepeatPolicy(mode="fuzzy", action_scope="any")
        else:
            self.policy = RepeatPolicy(mode="unspecified", action_scope="any")

        self.explicit_repeat_intent = bool(
            (self.policy.mode == "exact" and (self.policy.count or 0) >= 2)
            or self.policy.mode == "fuzzy"
        )

        self._states: List[Dict[str, Any]] = []
        self._current_state_id: int = -1
        self._last_frame_id: int = -1
        self._click_anchors: List[Tuple[int, int]] = []
        # state_id -> {action_key: [to_state_id, ...]}
        self._state_actions: Dict[int, Dict[str, List[int]]] = {}
        # Sequence of actually DISPATCHED (or confirmed) actions: (action_key, target_key, desc, had_visual_change, outcome)
        self._action_seq: List[Tuple[str, str, str, bool, str]] = []
        # Real cross-state transitions ONLY (from_state != to_state): (from_state, action_key, target_key, to_state)
        self._state_transitions: List[Tuple[int, str, str, int]] = []
        self._transitions: List[Dict[str, Any]] = []
        self._forbidden_zones: List[str] = []
        self._intercept_count: int = 0
        # Target-level budget tracking (survives read-only observe/wait/locate/compaction/tool-name swaps!)
        self._target_dispatch_counts: Dict[str, int] = {}
        self._target_streak_key: str = ""
        self._target_streak_count: int = 0
        self._target_intercepted_keys: set[str] = set()
        # Scope binding for `mode == "exact"` so "放大6次" binds ONLY to its first confirmed target
        self._exact_bound_target: Optional[str] = None
        self._exact_used_count: int = 0
        # Actions whose previous execution ended with `outcome_unknown` (never auto-retry!)
        self._unknown_outcome_keys: set[str] = set()
        # In-flight dispatched keys within the same batch before post-observation settles
        self._pending_batch_dispatches: List[Tuple[str, str, str]] = []
        # Map action_key -> target_key so legacy callers passing only action_key still align budgets
        self._action_to_target: Dict[str, str] = {}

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

        Repeatedly registering the same `frame_id` is strictly idempotent (`revisited=False`).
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
        """Map `(tool_name, resolved_args)` to `(action_key, human_desc)`."""
        ak, _tk, desc = self._normalize_action_full(tool_name, args)
        return (ak, desc)

    def _normalize_action_full(self, tool_name: str, args: Dict[str, Any]) -> Tuple[str, str, str]:
        """Return `(action_key, target_key, human_desc)`.

        `target_key` unifies tool-name swaps (e.g. `click_at` vs `click` vs `double_click`)
        and alternating `target_ref` vs raw coordinates onto the same 40px spatial cluster.
        """
        name = str(tool_name or "").strip()
        if not name or name in _READ_ONLY_OR_DEDICATED_TOOLS:
            return ("", "", "")
        a = args if isinstance(args, dict) else {}

        if name in _CLICK_TOOLS:
            if "x" in a and "y" in a:
                try:
                    x, y = int(a["x"]), int(a["y"])
                    pid = self._cluster_point(x, y)
                    btn = "right" if name == "right_click" else str(a.get("button") or "left").lower()
                    dbl = bool(name == "double_click" or a.get("double", False))
                    return (f"click:p{pid}:{btn}:{int(dbl)}", f"pt:p{pid}:{btn}", f"点击 ({x}, {y})")
                except (TypeError, ValueError):
                    pass
            tgt = str(a.get("target") or a.get("label") or "").strip()
            if tgt:
                norm_t = tgt[:32].lower()
                return (f"click_t:{norm_t}", f"click_t:{norm_t}", f"点击「{tgt[:20]}」")
            return ("", "", "")

        if name == "click_and_type":
            txt = str(a.get("text") or "").strip()[:32]
            sub = int(bool(a.get("submit", False)))
            if "x" in a and "y" in a:
                try:
                    x, y = int(a["x"]), int(a["y"])
                    pid = self._cluster_point(x, y)
                    return (
                        f"click_type:p{pid}:{txt}:{sub}",
                        f"click_type:p{pid}:{txt}:{sub}",
                        f"点击 ({x}, {y}) 并输入「{txt[:16]}」",
                    )
                except (TypeError, ValueError):
                    pass
            return (f"click_type:{txt}:{sub}", f"click_type:{txt}:{sub}", f"输入「{txt[:16]}」")

        if name in ("type_and_enter", "type_text"):
            txt = str(a.get("text") or "").strip()[:32]
            sub = int(bool(a.get("submit", name == "type_and_enter")))
            key = f"{name}:{txt}:{sub}"
            return (key, key, f"输入「{txt[:16]}」")

        if name == "hotkey":
            combo = str(a.get("combo") or a.get("keys") or "").strip().lower().replace(" ", "")
            if combo:
                key = f"hotkey:{combo}"
                return (key, key, f"快捷键 {combo}")
            return ("", "", "")

        if name == "press_key":
            key_s = str(a.get("key") or "").strip().lower()
            if key_s:
                key = f"key:{key_s}"
                return (key, key, f"按键 {key_s}")
            return ("", "", "")

        if name == "drag":
            try:
                x1, y1 = int(a["x1"]), int(a["y1"])
                x2, y2 = int(a["x2"]), int(a["y2"])
                p1 = self._cluster_point(x1, y1)
                p2 = self._cluster_point(x2, y2)
                key = f"drag:p{p1}->p{p2}"
                return (key, key, f"拖拽 ({x1},{y1})->({x2},{y2})")
            except (KeyError, TypeError, ValueError):
                return ("", "", "")

        if name in ("activate_window", "switch_window", "launch_application", "close_window", "minimize_window", "restore_window"):
            q = str(a.get("query") or a.get("target") or a.get("launch_target") or a.get("hwnd") or "").strip().lower()[:40]
            if q:
                key = f"{name}:{q}"
                return (key, key, f"{name}({q[:20]})")
            return ("", "", "")

        return ("", "", "")

    def _is_stepper_key_action(self, action_key: str) -> bool:
        return action_key.startswith("key:") and action_key[4:] in _STEPPER_KEYS

    def _is_high_risk_action(self, tool_name: str, args: Dict[str, Any]) -> bool:
        a = args if isinstance(args, dict) else {}
        if tool_name in ("type_and_enter", "click_and_type") and bool(a.get("submit")):
            return True
        if tool_name == "close_window":
            return True
        lbl = " ".join(str(a.get(k) or "") for k in ("label", "target", "text", "combo", "key"))
        return bool(_HIGH_RISK_KW_RE.search(lbl))

    def _action_matches_policy_scope(self, tool_name: str, args: Dict[str, Any], target_key: str) -> Tuple[bool, str]:
        """Verify whether this action matches the user's explicit repeat scope & direction."""
        scope = self.policy.action_scope
        a = args if isinstance(args, dict) else {}
        lbl = " ".join(str(a.get(k) or "") for k in ("label", "target", "key", "combo")).lower()

        if self._is_high_risk_action(tool_name, a):
            return (False, "high_risk_no_repeat_exemption")

        if scope == "zoom_in":
            if any(k in lbl for k in ("缩小", "拉远", "zoom out", "zoom_out", "minus", "−")) or re.search(r"(?:^|\s)-(?:\s|$)", lbl):
                return (False, "direction_mismatch_zoom_out")
            if tool_name not in _CLICK_TOOLS and tool_name not in ("press_key", "hotkey"):
                return (False, "scope_mismatch")
        elif scope == "zoom_out":
            if any(k in lbl for k in ("放大", "拉近", "zoom in", "zoom_in", "plus", "+")):
                return (False, "direction_mismatch_zoom_in")
            if tool_name not in _CLICK_TOOLS and tool_name not in ("press_key", "hotkey"):
                return (False, "scope_mismatch")
        elif scope == "key":
            if tool_name not in ("press_key", "hotkey"):
                return (False, "scope_mismatch")
        elif scope == "click":
            if tool_name not in _CLICK_TOOLS:
                return (False, "scope_mismatch")
        elif scope == "switch":
            if tool_name not in _CLICK_TOOLS and tool_name not in ("hotkey", "activate_window", "switch_window"):
                return (False, "scope_mismatch")
        elif scope == "page":
            if tool_name not in _CLICK_TOOLS and tool_name not in ("press_key", "hotkey"):
                return (False, "scope_mismatch")

        if self.policy.mode == "exact" and self._exact_bound_target is not None and target_key != self._exact_bound_target:
            return (False, "different_target_from_exact_scope")
        return (True, "")

    def _has_backtrack_abcba(self, proposed_action_key: str, proposed_target_key: str) -> bool:
        """Detect unintended 2-step undo/backtrack oscillation `A -> B -> C -> B -> A`.

        Does NOT trigger on:
        - Normal single-step return (`A -> B -> A`, e.g. detail -> back to list)
        - Repeated identical observations (`from == to`) or read-only calls
        - Switching to an unrelated new action/region (`proposed_target_key` not involved in the ping-pong)
        """
        if len(self._state_transitions) < 4:
            return False
        t1, t2, t3, t4 = self._state_transitions[-4:]
        # Exact 2-step forward then 2-step backward mirror: S_a -> S_b -> S_c -> S_b -> S_a
        s_a, ak1, tk1, s_b = t1
        s_b2, ak2, tk2, s_c = t2
        s_c2, ak3, tk3, s_b3 = t3
        s_b4, ak4, tk4, s_a2 = t4
        if not (s_b == s_b2 and s_c == s_c2 and s_b3 == s_b4 and s_b3 == s_b and s_a2 == s_a):
            return False
        if len({s_a, s_b, s_c}) < 3:
            return False
        # Only flag if the proposed next action continues either the forward or reverse oscillation target!
        osc_targets = {tk1, tk2, tk3, tk4}
        osc_actions = {ak1, ak2, ak3, ak4}
        return (proposed_target_key in osc_targets) or (proposed_action_key in osc_actions)

    def check_before_action(
        self,
        from_state_id: int,
        tool_name: str,
        args: Dict[str, Any],
        *,
        summarize_progress_fn: Optional[Any] = None,
    ) -> LoopDecision:
        """Inspect whether executing `(tool_name, args)` from `from_state_id` should proceed, intercept, or stop."""
        action_key, target_key, desc = self._normalize_action_full(tool_name, args)
        if not action_key:
            return LoopDecision("allow")
        self._action_to_target[action_key] = target_key

        progress_str = ""
        if callable(summarize_progress_fn):
            try:
                progress_str = str(summarize_progress_fn() or "")
            except Exception:
                progress_str = ""
        prog_tail = f"（{progress_str}）" if progress_str else ""

        # --- Guard 0: Explicit user prohibition ("不要点" / "不要按") -> ZERO dispatch ---
        if self.policy.forbid_click and tool_name in (_CLICK_TOOLS | {"click_and_type", "drag"}):
            return LoopDecision(
                decision="stop",
                reason="forbidden_by_user_intent",
                cycle_kind="user_forbid_click",
                message=f"用户已明确要求不要点击，已阻止「{desc}」（零投递）。请直接观察回答或按用户要求处理。",
                action_key=action_key,
                target_key=target_key,
                desc=desc,
            )
        if self.policy.forbid_key and tool_name in ("press_key", "hotkey"):
            return LoopDecision(
                decision="stop",
                reason="forbidden_by_user_intent",
                cycle_kind="user_forbid_key",
                message=f"用户已明确要求不要按键，已阻止「{desc}」（零投递）。请直接观察回答或按用户要求处理。",
                action_key=action_key,
                target_key=target_key,
                desc=desc,
            )

        # --- Guard 1: Outcome-unknown / high-risk actions MUST NOT auto-retry ---
        if action_key in self._unknown_outcome_keys or target_key in self._unknown_outcome_keys:
            return LoopDecision(
                decision="stop",
                reason="outcome_unknown_no_retry",
                cycle_kind="outcome_unknown_no_retry",
                message=f"先前「{desc}」的结果未知，禁止自动重复投递{prog_tail}。请先观察核实当前状态后再告知用户。",
                action_key=action_key,
                target_key=target_key,
                desc=desc,
            )

        # --- Count effective prior dispatches on this target (including in-flight same-batch dispatches!) ---
        in_flight_same_target = sum(1 for _ak, tk, _d in self._pending_batch_dispatches if tk == target_key)
        prior_streak = (self._target_streak_count if self._target_streak_key == target_key else 0) + in_flight_same_target
        prior_total_on_target = self._target_dispatch_counts.get(target_key, 0) + in_flight_same_target

        # --- Guard 2: User-requested exact count (e.g. "连续放大6次" or "改成一次") ---
        scope_ok, scope_why = self._action_matches_policy_scope(tool_name, args, target_key)
        if self.policy.mode == "exact" and self.policy.count is not None:
            if scope_ok:
                used_now = self._exact_used_count + in_flight_same_target
                if used_now >= self.policy.count:
                    return LoopDecision(
                        decision="stop",
                        reason="exact_count_reached",
                        cycle_kind="exact_count_cap",
                        message=f"已按用户要求完成 {self.policy.count} 次「{desc}」，已阻止第 {used_now + 1} 次多余投递{prog_tail}。",
                        action_key=action_key,
                        target_key=target_key,
                        desc=desc,
                    )
            elif scope_why.startswith("direction_mismatch"):
                self._add_forbidden(desc)
                self._intercept_count += 1
                if self._intercept_count < self.max_intercepts:
                    return LoopDecision(
                        decision="intercept",
                        reason="repeated_action_streak",
                        cycle_kind=scope_why,
                        message=(
                            f"⚠️ 方向不匹配：用户要求「{self.policy.action_scope}」，但当前动作「{desc}」方向相反。"
                            "已拦截本次操作，请立刻核对按钮位置后重试。"
                        ),
                        action_key=action_key,
                        target_key=target_key,
                        desc=desc,
                    )
                return LoopDecision(
                    decision="stop",
                    reason="repeated_action_streak",
                    cycle_kind=scope_why,
                    message=f"操作方向与用户要求相反且重复尝试{prog_tail}，已停止。",
                    action_key=action_key,
                    target_key=target_key,
                    desc=desc,
                )

        # --- Guard 3: Consecutive Backtrack Oscillation (`A -> B -> C -> B -> A` + continuing oscillation) ---
        if not (self.policy.mode == "exact" and scope_ok and (self.policy.count or 0) >= 2):
            if self._has_backtrack_abcba(action_key, target_key):
                self._add_forbidden(desc)
                self._intercept_count += 1
                if self._intercept_count < self.max_intercepts:
                    return LoopDecision(
                        decision="intercept",
                        reason="state_backtrack_oscillation",
                        cycle_kind="backtrack_abcba",
                        message=(
                            f"⚠️ 检测到连续原路折返（A→B→C→B→A）：你刚连续推进两步又连续倒退回原点，现在仍企图执行「{desc}」。"
                            "已拦截本次操作，请立即停止来回缩放或切换，核对最新截图中的落点与目标，改换全新路径或直接 `reply_user` 回复用户。"
                        ),
                        action_key=action_key,
                        target_key=target_key,
                        desc=desc,
                    )
                return LoopDecision(
                    decision="stop",
                    reason="state_backtrack_oscillation",
                    cycle_kind="backtrack_abcba",
                    message=f"检测到持续原路折返震荡（{self.forbidden_summary() or desc}）{prog_tail}，已停止以避免无效来回操作。",
                    action_key=action_key,
                    target_key=target_key,
                    desc=desc,
                )

        # --- Guard 4: Graph-complete Visual State-Action Revisit Check ---
        if from_state_id >= 0:
            prev_targets = (self._state_actions.get(from_state_id) or {}).get(action_key) or []
            departed_before = sum(1 for t in prev_targets if t != from_state_id)
            if self.policy.mode == "exact" and scope_ok and (self.policy.count or 0) >= 2:
                repeat_threshold = max(2, int(self.policy.count or 2))
            elif self.policy.mode == "fuzzy" and scope_ok:
                repeat_threshold = 3
            elif self._is_stepper_key_action(action_key):
                repeat_threshold = 2
            else:
                repeat_threshold = 1
            if departed_before >= repeat_threshold:
                self._add_forbidden(desc)
                self._intercept_count += 1
                recent_pair = " ↔ ".join(
                    dict.fromkeys([d for _k, _tk, d, _vc, _oc in self._action_seq[-4:]] + [desc])
                )
                if self._intercept_count < self.max_intercepts:
                    msg = (
                        f"⚠️ 检测到视觉状态循环：你在当前界面（状态 S{from_state_id}）之前已经执行过「{desc}」，"
                        f"画面跳转后又绕回到了相同界面（往复路径：{recent_pair}）。"
                        "已拦截本次重复操作并将该区域加入本轮禁区。"
                        "请立刻放弃先前的方位/路径假设，全局重新检视截图的四个角落和工具栏，"
                        "或用不含方位假设的描述调用 `locate_icon` 重新查找；若确实找不到目标，请调用 `reply_user` 诚实告知用户。"
                    )
                    return LoopDecision(
                        decision="intercept",
                        reason="visual_state_cycle",
                        cycle_kind="state_action_revisit",
                        message=msg,
                        action_key=action_key,
                        target_key=target_key,
                        desc=desc,
                    )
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
                    target_key=target_key,
                    desc=desc,
                )

        # --- Guard 5: Same-Target Monotonic Streak Limit (stops runaway zoom/click/key even without frames!) ---
        # Applies uniformly whether a screen frame is present or headless, and survives read-only calls/tool swaps.
        is_exact_authorized = (self.policy.mode == "exact" and scope_ok and (self.policy.count or 0) >= 2)
        if not is_exact_authorized:
            if self.policy.forbid_repeat:
                intercept_at, hard_stop_at = 1, 2
            elif self.policy.is_visual_qa:
                # Primary acceptance scenario: visual Q&A must inspect & answer, NOT keep zooming/clicking!
                intercept_at, hard_stop_at = 2, 3
            elif self.policy.mode == "fuzzy" and scope_ok:
                intercept_at, hard_stop_at = 5, 7
            else:
                intercept_at = self.default_streak_intercept_at
                hard_stop_at = self.default_streak_hard_stop_at

            effective_repeat = max(prior_streak, prior_total_on_target if target_key in self._target_intercepted_keys else 0)
            if effective_repeat >= hard_stop_at or (target_key in self._target_intercepted_keys and effective_repeat >= intercept_at):
                self._add_forbidden(desc)
                return LoopDecision(
                    decision="stop",
                    reason="repeated_action_streak",
                    cycle_kind="same_action_streak_hard_stop",
                    message=(
                        f"已连续多次重复执行同一操作「{desc}」（累计 {prior_total_on_target} 次）且未换路{prog_tail}，"
                        "为防止误点相反按钮或持续跑偏已自动停止，请核实当前画面。"
                    ),
                    action_key=action_key,
                    target_key=target_key,
                    desc=desc,
                )
            if prior_streak >= intercept_at:
                self._add_forbidden(desc)
                self._target_intercepted_keys.add(target_key)
                self._intercept_count += 1
                if self._intercept_count < self.max_intercepts:
                    qa_extra = "当前是看图核实/提问场景，请优先直接基于最新截图说明可见证据与不确定处，不要继续连续调整视图。" if self.policy.is_visual_qa else ""
                    msg = (
                        f"⚠️ 连续重复操作保护：你已连续 {prior_streak} 次对同一位置/目标执行「{desc}」。"
                        "已拦截本次投递——请立刻核对最新截图中的红十字落点与画面变化方向"
                        "（确认是否点偏到相反按钮，如把 + 点成 −；或是否已满足目标）。"
                        f"{qa_extra}如需更换坐标请先用 `locate_icon` 重新定位，若已可回答请直接 `reply_user`。"
                    )
                    return LoopDecision(
                        decision="intercept",
                        reason="repeated_action_streak",
                        cycle_kind="same_action_streak",
                        message=msg,
                        action_key=action_key,
                        target_key=target_key,
                        desc=desc,
                    )
                return LoopDecision(
                    decision="stop",
                    reason="repeated_action_streak",
                    cycle_kind="same_action_streak_hard_stop",
                    message=f"已连续重复执行「{desc}」且达到拦截上限{prog_tail}，已自动停止，请核实当前画面。",
                    action_key=action_key,
                    target_key=target_key,
                    desc=desc,
                )

        # --- Guard 6: Periodic Multi-Action Cycle Fallback (handles dynamic/video backgrounds & no-frame mocks) ---
        seq_keys = [k for k, _tk, _d, _vc, _oc in self._action_seq] + [ak for ak, _tk, _d in self._pending_batch_dispatches] + [action_key]

        # B1: Zero-visual-change 2-cycle jitter (`A -> B -> A -> B` with no verified visual progress) -> immediate stop
        if (
            not is_exact_authorized
            and self.policy.mode != "fuzzy"
            and len(seq_keys) >= 4
            and seq_keys[-1] == seq_keys[-3]
            and seq_keys[-2] == seq_keys[-4]
            and seq_keys[-1] != seq_keys[-2]
            and len(self._action_seq) >= 3
            and not any(vc for _k, _tk, _d, vc, _oc in self._action_seq[-3:])
        ):
            return LoopDecision(
                decision="stop",
                reason="action_cycle",
                cycle_kind="no_change_ab_cycle",
                message=f"检测到无进展往复操作{prog_tail}，已停止并等待新的指示。",
                action_key=action_key,
                target_key=target_key,
                desc=desc,
            )

        # B2: Multi-step periodic cycle `p in (2, 3, 4)` even when dynamic video/animation defeats visual matching.
        cycles_needed = 3 if (is_exact_authorized or (self.policy.mode == "fuzzy" and scope_ok)) else 2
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
                        target_key=target_key,
                        desc=desc,
                    )
                return LoopDecision(
                    decision="stop",
                    reason="action_period_cycle",
                    cycle_kind=f"period_{period}_cycle",
                    message=f"检测到持续往复循环操作（{self.forbidden_summary() or desc}）{prog_tail}，已停止以避免死循环。",
                    action_key=action_key,
                    target_key=target_key,
                    desc=desc,
                )

        # Non-blocking verification advisory after the 2nd consecutive identical low-risk click
        advisory = ""
        if not is_exact_authorized and prior_streak >= 2:
            advisory = (
                f"（提示：这是第 {prior_streak + 1} 次对同一位置执行「{desc}」，"
                "请务必核对画面中红十字落点与变化方向是否符合预期，不要盲目连点）"
            )
        return LoopDecision(
            "allow",
            advisory=advisory,
            action_key=action_key,
            target_key=target_key,
            desc=desc,
            exact_scope_matched=bool(self.policy.mode == "exact" and scope_ok),
        )

    def mark_dispatched(
        self,
        *,
        action_key: str,
        target_key: str,
        desc: str,
        outcome_unknown: bool = False,
        exact_scope_matched: bool = False,
    ) -> None:
        """Reserve budget immediately when an action is actually dispatched inside a batch."""
        if not action_key:
            return
        tk = target_key or action_key
        if outcome_unknown:
            self._unknown_outcome_keys.add(action_key)
            self._unknown_outcome_keys.add(tk)
        self._pending_batch_dispatches.append((action_key, tk, desc))
        if exact_scope_matched and self.policy.mode == "exact" and self._exact_bound_target is None:
            self._exact_bound_target = tk

    def record_outcome(
        self,
        *,
        step: int,
        from_state_id: int,
        action_key: str,
        desc: str,
        to_state_id: int,
        outcome: str = "dispatched",  # "dispatched" | "confirmed_effect" | "outcome_unknown" | "failed" | "yielded"
        had_visual_change: bool = False,
        target_key: str = "",
        exact_scope_matched: Optional[bool] = None,
    ) -> None:
        """Record the lifecycle outcome of an action (never call for intercepted/unexecuted actions)."""
        if not action_key:
            return
        tk = target_key or self._action_to_target.get(action_key) or action_key
        # Pop matching in-flight marker if present
        for idx, (pak, ptk, _pd) in enumerate(self._pending_batch_dispatches):
            if pak == action_key and ptk == tk:
                self._pending_batch_dispatches.pop(idx)
                break

        if outcome == "outcome_unknown":
            self._unknown_outcome_keys.add(action_key)
            self._unknown_outcome_keys.add(tk)

        # Failed / yielded actions were NOT delivered successfully -> do not advance state path
        if outcome in ("failed", "yielded"):
            return

        # Dispatched or confirmed_effect consumes repeat budget!
        self._action_seq.append((action_key, tk, desc, bool(had_visual_change), outcome))
        self._target_dispatch_counts[tk] = self._target_dispatch_counts.get(tk, 0) + 1
        if tk == self._target_streak_key:
            self._target_streak_count += 1
        else:
            self._target_streak_key = tk
            self._target_streak_count = 1
        if self.policy.mode == "exact" and self.policy.count is not None:
            scope_flag = True if exact_scope_matched is None else bool(exact_scope_matched)
            if scope_flag:
                if self._exact_bound_target is None:
                    self._exact_bound_target = tk
                if tk == self._exact_bound_target:
                    self._exact_used_count += 1

        if from_state_id >= 0 and to_state_id >= 0:
            self._state_actions.setdefault(from_state_id, {}).setdefault(action_key, []).append(to_state_id)
            if from_state_id != to_state_id:
                self._state_transitions.append((int(from_state_id), action_key, tk, int(to_state_id)))
        self._transitions.append({
            "step": int(step),
            "from_state": int(from_state_id),
            "action_key": action_key,
            "target_key": tk,
            "desc": desc,
            "to_state": int(to_state_id),
            "outcome": outcome,
            "had_visual_change": bool(had_visual_change),
        })

    def record_transition(
        self,
        *,
        step: int,
        from_state_id: int,
        action_key: str,
        desc: str,
        to_state_id: int,
        had_visual_change: bool,
        target_key: str = "",
        outcome: str = "",
        exact_scope_matched: Optional[bool] = None,
    ) -> None:
        """Backward-compatible wrapper around `record_outcome`."""
        eff_outcome = outcome or ("confirmed_effect" if had_visual_change else "dispatched")
        self.record_outcome(
            step=step,
            from_state_id=from_state_id,
            action_key=action_key,
            desc=desc,
            to_state_id=to_state_id,
            outcome=eff_outcome,
            had_visual_change=had_visual_change,
            target_key=target_key,
            exact_scope_matched=exact_scope_matched,
        )
