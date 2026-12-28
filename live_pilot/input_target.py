"""
Unified input target profile, deterministic 5-state readback classification, and
generic structural recipient-transition rules for Live Pilot v0.6.8.

Design principles:
- Strictly domain-agnostic: zero hardcoded website, browser brand, or test-string rules.
- Preserves strict anti-cross-window and anti-password-field guarantees.
- Separates legitimate same-window UI input focus convergence (container -> inner edit,
  browser fake search box -> real edit/omnibox, verified post-write autocomplete popup)
  from true cross-window or unrelated-field focus drift.
- Separates deterministic `no_op_unchanged` (zero side-effect, safe to try next backend)
  from true `outcome_unknown` (corrupted/partial/unreadable write, MUST freeze and stop).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple


_EDITABLE_CONTROL_TYPES = frozenset((
    "ControlType.Edit",
    "ControlType.ComboBox",
    "ControlType.Document",
))

_CONTAINER_CONTROL_TYPES = frozenset((
    "ControlType.Group",
    "ControlType.Pane",
    "ControlType.Document",
    "ControlType.Custom",
    "ControlType.Hyperlink",
    "ControlType.Button",
    "ControlType.Text",
    "ControlType.ComboBox",
))

_AUTOCOMPLETE_POPUP_TYPES = frozenset((
    "ControlType.List",
    "ControlType.ListItem",
    "ControlType.ComboBox",
    "ControlType.Edit",
    "ControlType.Pane",
    "ControlType.Group",
    "ControlType.Menu",
    "ControlType.MenuItem",
))

_NATIVE_EDIT_CLASSES = ("edit", "richedit", "scintilla", "tcustomedit", "tedit")


def strip_invisible_format_chars(text: str) -> str:
    """Remove Unicode format characters (category 'Cf', e.g. Edge's '\\u200b' zero-width space)."""
    if not text:
        return ""
    return "".join(ch for ch in str(text) if unicodedata.category(ch) != "Cf")


@dataclass(frozen=True)
class InputTargetProfile:
    fg_hwnd: int = 0
    focus_hwnd: int = 0
    caret_hwnd: int = 0
    pid: int = 0
    uia_id: str = ""
    runtime_id: str = ""
    parent_runtime_id: str = ""
    automation_id: str = ""
    control_type: str = ""
    class_name: str = ""
    name: str = ""
    bounds: Optional[Tuple[int, int, int, int]] = None
    is_password: bool = False
    is_readonly: bool = False
    editable: bool = False
    has_value_pattern: bool = False
    has_text_pattern: bool = False
    value_len: int = -1

    @property
    def is_editable_control(self) -> bool:
        return (not self.is_password) and (not self.is_readonly) and (
            self.editable or self.control_type in _EDITABLE_CONTROL_TYPES
        )

    @property
    def is_native_child_edit(self) -> bool:
        if self.focus_hwnd <= 0 or self.focus_hwnd == self.fg_hwnd:
            return False
        cls_lc = self.class_name.strip().lower()
        return any(k in cls_lc for k in _NATIVE_EDIT_CLASSES)

    def to_sanitized_dict(self) -> Dict[str, Any]:
        return {
            "fg_hwnd": self.fg_hwnd,
            "focus_hwnd": self.focus_hwnd,
            "pid": self.pid,
            "control_type": self.control_type,
            "class_name": self.class_name[:48],
            "automation_id": self.automation_id[:48],
            "editable": self.editable,
            "is_password": self.is_password,
            "is_readonly": self.is_readonly,
            "has_value_pattern": self.has_value_pattern,
            "has_text_pattern": self.has_text_pattern,
            "bounds": list(self.bounds) if self.bounds else None,
            "value_len": self.value_len,
        }


def profile_from_recipient(rec: Optional[Dict[str, Any]]) -> InputTargetProfile:
    if not isinstance(rec, dict):
        return InputTargetProfile()
    meta = rec.get("uia_meta") if isinstance(rec.get("uia_meta"), dict) else {}
    raw_b = meta.get("bounds")
    bounds: Optional[Tuple[int, int, int, int]] = None
    if isinstance(raw_b, (list, tuple)) and len(raw_b) == 4:
        try:
            bounds = (int(raw_b[0]), int(raw_b[1]), int(raw_b[2]), int(raw_b[3]))
        except (TypeError, ValueError):
            bounds = None
    return InputTargetProfile(
        fg_hwnd=int(rec.get("fg_hwnd") or 0),
        focus_hwnd=int(rec.get("focus_hwnd") or 0),
        caret_hwnd=int(rec.get("caret_hwnd") or 0),
        pid=int(meta.get("pid") or rec.get("fg_pid") or 0),
        uia_id=str(rec.get("uia_id") or ""),
        runtime_id=str(meta.get("runtime_id") or ""),
        parent_runtime_id=str(meta.get("parent_runtime_id") or ""),
        automation_id=str(meta.get("automation_id") or ""),
        control_type=str(meta.get("control_type") or ""),
        class_name=str(meta.get("class_name") or ""),
        name=str(meta.get("name") or "")[:64],
        bounds=bounds,
        is_password=bool(meta.get("is_password", False)),
        is_readonly=bool(meta.get("is_readonly", False)),
        editable=bool(meta.get("editable", False)),
        has_value_pattern=bool(meta.get("has_value_pattern", False)),
        has_text_pattern=bool(meta.get("has_text_pattern", False)),
        value_len=int(meta.get("value_len")) if isinstance(meta.get("value_len"), int) else -1,
    )


def _point_in_bounds(xy: Optional[Tuple[int, int]], bounds: Optional[Tuple[int, int, int, int]], pad: int = 16) -> bool:
    if not xy or not bounds or len(xy) != 2 or len(bounds) != 4:
        return False
    x, y = int(xy[0]), int(xy[1])
    x0, y0, x1, y1 = bounds
    return (x0 - pad) <= x <= (x1 + pad) and (y0 - pad) <= y <= (y1 + pad)


def _bounds_overlap_or_adjacent(
    a: Optional[Tuple[int, int, int, int]],
    b: Optional[Tuple[int, int, int, int]],
    *,
    pad_x: int = 40,
    pad_y: int = 240,
) -> bool:
    if not a or not b:
        return False
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    return not (bx1 < ax0 - pad_x or bx0 > ax1 + pad_x or by1 < ay0 - pad_y or by0 > ay1 + pad_y)


def _bounds_overlap_tight(
    a: Optional[Tuple[int, int, int, int]],
    b: Optional[Tuple[int, int, int, int]],
    *,
    pad: int = 24,
) -> bool:
    if not a or not b:
        return False
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    return not (bx1 < ax0 - pad or bx0 > ax1 + pad or by1 < ay0 - pad or by0 > ay1 + pad)


def check_recipient_transition(
    before_rec: Dict[str, Any],
    after_rec: Dict[str, Any],
    *,
    phase: str = "pre_write",  # pre_write | during_write | post_write
    click_xy: Optional[Tuple[int, int]] = None,
    write_verified: bool = False,
) -> Tuple[bool, str]:
    """Evaluate whether a focus/UIA identity transition between `before_rec` and `after_rec` is safe.

    Returns `(allowed, reason)`:
    - Always REJECTS cross-window, cross-process, password-field, or distant unrelated box drift.
    - Allows exact identity match AND bounded generic browser/UI structural transitions:
      1. Chromium outer-frame -> embedded-render-host promotion with identical UIA id.
      2. `pre_write` container/placeholder -> editable inner control in same `(fg_hwnd, pid)` covering
         `click_xy` or overlapping `before.bounds`.
      3. `pre_write` browser page/NTP search box -> same-window top bar `Edit`/`ComboBox` right after click
         (when `before` was a non-editable page container/fakebox and `after` is a wide editable top bar).
      4. `post_write` verified write followed by same-window autocomplete/suggestion popup (`same parent_runtime_id`
         or adjacent/overlapping bounds, non-password).
    """
    b = profile_from_recipient(before_rec)
    a = profile_from_recipient(after_rec)

    # Hard invariants — NEVER relax!
    if a.is_password:
        return (False, "password_field_entered")
    if b.fg_hwnd and a.fg_hwnd != b.fg_hwnd:
        return (False, "fg_hwnd_changed")
    if b.pid and a.pid and a.pid != b.pid:
        return (False, "pid_changed")

    # Fast exact match path (preserves 100% of strict existing checks)
    exact_uia = (not b.uia_id) or (bool(a.uia_id) and a.uia_id == b.uia_id)
    if exact_uia:
        if b.focus_hwnd and a.focus_hwnd != b.focus_hwnd:
            is_same_host_promo = (
                bool(b.uia_id)
                and a.uia_id == b.uia_id
                and b.fg_hwnd > 0
                and a.fg_hwnd == b.fg_hwnd
                and b.focus_hwnd == b.fg_hwnd
                and f"|rt:42.{a.focus_hwnd}." in a.uia_id
            )
            if not is_same_host_promo:
                return (False, "focus_hwnd_changed")
        if b.caret_hwnd and a.caret_hwnd and a.caret_hwnd != b.caret_hwnd:
            return (False, "caret_hwnd_changed")
        return (True, "exact_match")

    if not a.uia_id:
        return (False, "recipient_unverifiable")

    # Never allow arbitrary UIA change during character-by-character typing (prevents JS `input` -> B.focus() spill!)
    if phase == "during_write":
        return (False, "uia_element_changed")

    # Same top-level window + same process guaranteed here
    same_window = (b.fg_hwnd > 0 and a.fg_hwnd == b.fg_hwnd) and (not b.pid or not a.pid or a.pid == b.pid)
    if not same_window:
        return (False, "uia_element_changed")

    if phase == "pre_write":
        # Transition 1: Clicked a container/placeholder/button/document and focus converged onto an editable
        # inner control at the exact clicked location or tightly overlapping bounds!
        if a.is_editable_control:
            if _point_in_bounds(click_xy, a.bounds, pad=20) or _bounds_overlap_tight(b.bounds, a.bounds, pad=24):
                return (True, "same_region_edit_mounted")
            # Transition 2: Clicked a browser page container / non-editable fake search box (`before` is container
            # or uneditable element inside the same window) and browser immediately redirected focus to its
            # native top address/search `Edit`/`ComboBox` (e.g. Edge/Chrome New Tab fakebox -> Omnibox).
            if (
                click_xy is not None
                and b.control_type in _CONTAINER_CONTROL_TYPES
                and not b.editable
                and a.control_type in ("ControlType.Edit", "ControlType.ComboBox")
                and a.bounds is not None
                and (a.bounds[2] - a.bounds[0]) >= 180
                and (a.bounds[3] - a.bounds[1]) <= 90
                and a.bounds[1] <= 240
            ):
                return (True, "container_to_window_searchbar")
        return (False, "uia_element_changed")

    if phase == "post_write":
        # ONLY allow post-write structural transition when write was ALREADY verified on target A!
        # Never allow transition to an unrelated second Edit box at a different screen position (JS A->B focus theft)!
        if not write_verified:
            return (False, "uia_element_changed")
        same_parent = bool(b.parent_runtime_id and a.parent_runtime_id and b.parent_runtime_id == a.parent_runtime_id)
        same_aid = bool(b.automation_id and a.automation_id and b.automation_id == a.automation_id)
        # Remounted same input (same automation_id or tight bounds overlap)
        if a.is_editable_control and (same_aid or _bounds_overlap_tight(b.bounds, a.bounds, pad=20)):
            return (True, "post_write_same_input_remount")
        # Autocomplete / suggestion dropdown opened adjacent to the input box (never a distant separate Edit!)
        if (
            a.control_type in _AUTOCOMPLETE_POPUP_TYPES
            and a.control_type != "ControlType.Edit"
            and (same_parent or _bounds_overlap_or_adjacent(b.bounds, a.bounds))
        ):
            return (True, "post_write_suggestion_popup")
        return (False, "uia_element_changed")

    return (False, "uia_element_changed")


def _normalize_for_readback(s: str) -> str:
    s = strip_invisible_format_chars(s).strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _normalize_url_like(s: str) -> str:
    s = _normalize_for_readback(s).lower()
    s = re.sub(r"^https?://", "", s)
    s = s.rstrip("/")
    return s


def classify_readback_match(
    expected: str,
    actual: str,
    existing: str,
    *,
    read_err: bool = False,
) -> Dict[str, Any]:
    """Deterministic 5-state classification of UIA post-write readback (sanitized; never leaks text).

    States:
    1. `exact_verified`               -> ok=True,  outcome_unknown=False
    2. `normalized_verified`          -> ok=True,  outcome_unknown=False
    3. `autocomplete_verified`        -> ok=True,  outcome_unknown=False, has_autocomplete_suffix=True
    4. `no_op_unchanged`              -> ok=False, outcome_unknown=False (safe to try next backend!)
    5. `value_corrupted_or_unreadable`-> ok=False, outcome_unknown=True  (MUST stop; never retry!)
    """
    exp = str(expected or "")
    act = str(actual or "")
    prev = str(existing or "")

    base = {
        "expected_len": len(exp),
        "before_len": len(prev),
        "after_len": len(act),
        "has_autocomplete_suffix": False,
    }

    if read_err:
        return {**base, "match_kind": "value_corrupted_or_unreadable", "verified": False, "outcome_unknown": True}

    if act == exp:
        return {**base, "match_kind": "exact_verified", "verified": True, "outcome_unknown": False}

    # Check whitespace / invisible-char / URL scheme+trailing-slash normalization
    norm_exp = _normalize_for_readback(exp)
    norm_act = _normalize_for_readback(act)
    if norm_exp and norm_act == norm_exp:
        return {**base, "match_kind": "normalized_verified", "verified": True, "outcome_unknown": False}

    if norm_exp and ("." in norm_exp or "://" in norm_exp) and _normalize_url_like(act) == _normalize_url_like(exp):
        return {**base, "match_kind": "normalized_verified", "verified": True, "outcome_unknown": False}

    # Inline autocomplete suffix in browser address/search bars (actual strictly starts with expected)
    if norm_exp and len(norm_act) > len(norm_exp) and norm_act.lower().startswith(norm_exp.lower()):
        return {
            **base,
            "match_kind": "autocomplete_verified",
            "verified": True,
            "outcome_unknown": False,
            "has_autocomplete_suffix": True,
        }

    # Deterministic no-op: readback succeeded cleanly AND value is identical to pre-write value!
    if act == prev:
        return {**base, "match_kind": "no_op_unchanged", "verified": False, "outcome_unknown": False}

    # Partial / unexpected / dirty mutation -> MUST freeze and never retry blindly!
    return {**base, "match_kind": "value_corrupted_or_unreadable", "verified": False, "outcome_unknown": True}
