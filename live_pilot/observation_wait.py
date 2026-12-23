"""
Phase 1A/1C: Observation Wait, Refresh Freshness Gate & Post-Action Verification for Live Pilot.

Addresses all verified failure modes from Phase 0C and Codex Phase 1A/1B review:
1. Early UI update race (Seed 202): monotonic `obs_seq` baseline captured BEFORE click.
2. Residual "已刷新" banner, WinRT spaced Chinese ("加 载 中 ，"), bare timestamp updates,
   stale identical list after loading overlay, incomplete OCR list (ABCD -> ABC), and older captures.
3. Exact target matching (rejects "已刷新" for "刷新", "草稿 CC" for "草稿 C", "草稿 D" for "草稿 C"),
   region scoping, and duplicate target fail-closed ambiguity.
4. Real PilotTest layout parsing ("刷新列表", "1.  草稿 A    （文档项）", status bar, preview pane)
   plus post-action confirmation waiters for `select_draft` and `open_preview`.
5. Unified `ObservationHub` state lock (`with_state_lock`), non-rollbackable revision authority,
   cross-instance consumed observation tracking, UNKNOWN_IN_FLIGHT freeze latch, and queue-wide
   abort/focus-loss scanning before returning any READY frame.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, TypeVar

from .grounding.local_grounder import match_query_to_ocr_lines

T = TypeVar("T")

_PUNCT_SPACE_RE = re.compile(r'[\s「」『』《》【】\[\]"\'`·•.,，。:：;；!！?？()（）\-_|/\\]+')
_SIMPLE_DRAFT_RE = re.compile(r"^草稿([a-e])$")
_PILOT_DRAFT_ROW_RE = re.compile(r"^(?:([1-5]))?草稿([a-e])(?:文档项)?$")
_STATUS_SELECTED_RE = re.compile(r"当前选中[:：]?(无|草稿([a-e])(?![a-z]))")
_STATUS_PREVIEW_RE = re.compile(r"预览状态[:：]?(已打开|关闭)")
_STATUS_REFRESH_CNT_RE = re.compile(r"列表刷新次数[:：]?(\d+)")
_PREVIEW_DRAFT_RE = re.compile(r"正在预览[:：]?草稿([a-e])(?![a-z])")

_DEFAULT_LOADING_MARKERS = ("加载中", "刷新中", "正在加载", "正在刷新", "loading", "refreshing")
_DEFAULT_REFRESHED_MARKERS = ("已刷新", "刷新完成", "refreshed")


def _now_ms() -> float:
    return time.perf_counter() * 1000.0


def normalize_ocr_text(text: str) -> str:
    """Strip whitespace (including WinRT CJK inter-char spaces) and punctuation, lowercased."""
    return _PUNCT_SPACE_RE.sub("", text or "").lower()


def _line_bbox_px(line: Dict[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    words = line.get("words") or []
    if not words:
        return None
    xs = [float(w["x"]) for w in words]
    ys = [float(w["y"]) for w in words]
    x2s = [float(w["x"]) + float(w["w"]) for w in words]
    y2s = [float(w["y"]) + float(w["h"]) for w in words]
    return min(xs), min(ys), max(x2s), max(y2s)


def _bbox_center_norm(
    bbox_px: Tuple[float, float, float, float],
    img_w: int,
    img_h: int,
) -> Tuple[float, float]:
    cx = (bbox_px[0] + bbox_px[2]) / 2.0
    cy = (bbox_px[1] + bbox_px[3]) / 2.0
    nx = (cx * 1000.0 / img_w) if img_w > 0 else 0.0
    ny = (cy * 1000.0 / img_h) if img_h > 0 else 0.0
    return nx, ny


def _is_in_region_norm(
    line: Dict[str, Any],
    region_norm: Tuple[float, float, float, float],
    img_w: int,
    img_h: int,
) -> bool:
    bbox = _line_bbox_px(line)
    if bbox is None or img_w <= 0 or img_h <= 0:
        return False
    nx, ny = _bbox_center_norm(bbox, img_w, img_h)
    x0, y0, x1, y1 = region_norm
    return x0 <= nx <= x1 and y0 <= ny <= y1


def _is_status_or_header_line(norm: str) -> bool:
    return any(
        tok in norm
        for tok in (
            "当前选中",
            "预览状态",
            "列表刷新次数",
            "预览面板",
            "正在预览",
            "预览已打开",
            "预览未打开",
            "状态已打开",
            "pilottest",
            "模式draftlist",
            "模式canvasonly",
            "纯画布模式",
            "草稿列表",
            "刷新列表",
            "打开预览",
            "关闭预览",
            "已刷新",
            "刷新完成",
        )
    )


def _parse_draft_row_letter(norm: str) -> Tuple[Optional[int], Optional[str]]:
    """
    Parse either synthetic '草稿 A' or real PilotTest '1.  草稿 A    （文档项）'.
    Strictly rejects '草稿 CC', status lines, and arbitrary substrings.
    """
    if _is_status_or_header_line(norm):
        return None, None
    m = _PILOT_DRAFT_ROW_RE.fullmatch(norm)
    if m:
        idx = int(m.group(1)) if m.group(1) else None
        return idx, m.group(2).upper()
    return None, None


@dataclass(frozen=True)
class DraftRow:
    index: Optional[int]
    letter: str
    text: str
    center_y: float
    bbox_px: Optional[Tuple[float, float, float, float]]


@dataclass(frozen=True)
class OcrSignals:
    """Normalized business signals parsed from WinRT OCR lines."""

    compact_lines: Tuple[str, ...]
    full_compact: str
    is_loading: bool
    has_refreshed_marker: bool
    draft_order: Tuple[str, ...]
    draft_rows: Tuple[DraftRow, ...] = ()
    selected_draft: Optional[str] = None  # None=unreadable, ""=explicitly "无", "A".."E"=selected
    preview_open: Optional[bool] = None
    preview_draft: Optional[str] = None
    refresh_count: Optional[int] = None
    raw_line_count: int = 0


def extract_ocr_signals(
    ocr_lines: Sequence[Dict[str, Any]],
    loading_markers: Sequence[str] = _DEFAULT_LOADING_MARKERS,
    refreshed_markers: Sequence[str] = _DEFAULT_REFRESHED_MARKERS,
    *,
    img_w: int = 0,
    img_h: int = 0,
) -> OcrSignals:
    """
    Extract space-insensitive loading, refresh banner, status bar, preview pane, and
    y-ordered draft list from WinRT OCR lines (supports both synthetic and PilotTest layouts).
    """
    compact_lines: List[str] = []
    parsed_entries: List[Tuple[str, Dict[str, Any], Optional[Tuple[float, float, float, float]]]] = []
    has_preview_pane = False
    preview_anchor_x: Optional[float] = None
    preview_anchor_y: Optional[float] = None

    for line in ocr_lines:
        raw = str(line.get("text", "")).strip()
        norm = normalize_ocr_text(raw)
        if not norm:
            continue
        bbox = _line_bbox_px(line)
        compact_lines.append(norm)
        parsed_entries.append((norm, line, bbox))
        if any(tok in norm for tok in ("预览面板", "正在预览", "预览未打开", "预览已打开")):
            has_preview_pane = True
            if bbox is not None:
                if "预览面板" in norm:
                    preview_anchor_x = max(0.0, bbox[0] - 80.0)
                if "正在预览" in norm:
                    preview_anchor_y = bbox[1]

    # Estimate list vs preview column divider when preview pane exists on real PilotTest
    list_max_x: Optional[float] = None
    if has_preview_pane:
        if img_w > 0:
            list_max_x = img_w * 0.62
        if preview_anchor_x is not None and preview_anchor_x > 200.0:
            list_max_x = min(list_max_x, preview_anchor_x) if list_max_x is not None else preview_anchor_x

    draft_rows_unsorted: List[DraftRow] = []
    selected_draft: Optional[str] = None
    preview_open: Optional[bool] = None
    preview_draft: Optional[str] = None
    refresh_count: Optional[int] = None

    for seq_i, (norm, line, bbox) in enumerate(parsed_entries):
        # Status bar fields
        if "当前选中" in norm:
            ms = _STATUS_SELECTED_RE.search(norm)
            if ms:
                if ms.group(1) == "无":
                    selected_draft = ""
                elif ms.group(2):
                    selected_draft = ms.group(2).upper()
        if "预览状态" in norm:
            mp = _STATUS_PREVIEW_RE.search(norm)
            if mp:
                preview_open = (mp.group(1) == "已打开")
        if "列表刷新次数" in norm:
            mr = _STATUS_REFRESH_CNT_RE.search(norm)
            if mr:
                refresh_count = int(mr.group(1))

        # Preview pane text
        if "预览未打开" in norm:
            if preview_open is None:
                preview_open = False
        if "预览已打开" in norm or (has_preview_pane and "状态已打开" in norm):
            if preview_open is None:
                preview_open = True
        if "正在预览" in norm:
            mpd = _PREVIEW_DRAFT_RE.search(norm)
            if mpd:
                preview_draft = mpd.group(1).upper()
                preview_open = True

        # Standalone preview draft line inside right preview pane ("正在预览：" above "草稿 C")
        in_preview_col = False
        if list_max_x is not None and bbox is not None:
            cx = (bbox[0] + bbox[2]) / 2.0
            if cx >= list_max_x:
                in_preview_col = True
        if in_preview_col:
            md_prev = _SIMPLE_DRAFT_RE.fullmatch(norm)
            if md_prev and (preview_anchor_y is None or bbox is None or bbox[1] >= preview_anchor_y - 5.0):
                preview_draft = md_prev.group(1).upper()
            continue

        # Also catch PilotTest preview draft line if bbox missing (synthetic unit test without words)
        if preview_anchor_y is not None or any(t in norm for t in ("正在预览",)):
            pass
        if bbox is None and preview_draft is None and seq_i > 0:
            prev_norm = parsed_entries[seq_i - 1][0]
            if "正在预览" in prev_norm:
                md_prev2 = _SIMPLE_DRAFT_RE.fullmatch(norm)
                if md_prev2:
                    preview_draft = md_prev2.group(1).upper()
                    continue

        # Exclude header/status/footer lines (when image height known, ignore bottom status bar)
        if img_h > 0 and bbox is not None:
            cy = (bbox[1] + bbox[3]) / 2.0
            if cy >= img_h * 0.89 and ("当前选中" in norm or "预览" in norm or "刷新" in norm):
                continue

        row_idx, letter = _parse_draft_row_letter(norm)
        if letter is not None:
            cy = ((bbox[1] + bbox[3]) / 2.0) if bbox is not None else float(seq_i)
            draft_rows_unsorted.append(
                DraftRow(
                    index=row_idx,
                    letter=letter,
                    text=str(line.get("text", "")).strip(),
                    center_y=cy,
                    bbox_px=bbox,
                )
            )

    draft_rows_sorted = tuple(sorted(draft_rows_unsorted, key=lambda r: (r.center_y, r.index or 99)))
    draft_order = tuple(r.letter for r in draft_rows_sorted)

    full_compact = "|".join(compact_lines)
    norm_loading = tuple(normalize_ocr_text(m) for m in loading_markers if normalize_ocr_text(m))
    norm_refreshed = tuple(normalize_ocr_text(m) for m in refreshed_markers if normalize_ocr_text(m))

    is_loading = any(tok in full_compact for tok in norm_loading)
    has_refreshed = any(tok in full_compact for tok in norm_refreshed)
    return OcrSignals(
        compact_lines=tuple(compact_lines),
        full_compact=full_compact,
        is_loading=is_loading,
        has_refreshed_marker=has_refreshed,
        draft_order=draft_order,
        draft_rows=draft_rows_sorted,
        selected_draft=selected_draft,
        preview_open=preview_open,
        preview_draft=preview_draft,
        refresh_count=refresh_count,
        raw_line_count=len(ocr_lines),
    )


def count_matching_lines(query: str, ocr_lines: Sequence[Dict[str, Any]]) -> int:
    """Count distinct OCR lines containing the normalized query."""
    q_norm = normalize_ocr_text(query)
    if not q_norm:
        return 0
    hits = 0
    for line in ocr_lines:
        norm = normalize_ocr_text(str(line.get("text", "")))
        if q_norm in norm:
            hits += 1
    return hits


def _line_matches_target_strictly(q_norm: str, line_norm: str) -> bool:
    """
    Strict target matching that prevents dangerous substring false positives:
    - "刷新" matches ONLY "刷新" (NOT "已刷新" / "列表刷新次数")
    - "刷新列表" matches ONLY "刷新列表"
    - "打开预览" matches ONLY "打开预览"
    - "草稿 C" matches ONLY "草稿c" or PilotTest row "1. 草稿 C （文档项）"
      (NOT "草稿 CC", NOT "草稿 D", NOT "当前选中: 草稿 C")
    """
    if line_norm == q_norm:
        return True
    md = _SIMPLE_DRAFT_RE.fullmatch(q_norm)
    if md:
        _, row_letter = _parse_draft_row_letter(line_norm)
        return row_letter == md.group(1).upper()
    return False


def locate_unique_target(
    query: str,
    ocr_lines: Sequence[Dict[str, Any]],
    img_w: int,
    img_h: int,
    min_confidence: float = 0.72,
    exclude_status_line_duplicates: bool = True,
    *,
    require_exact_match: bool = True,
    allowed_region_norm: Optional[Tuple[float, float, float, float]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """
    Locate `query` inside OCR lines with strict exactness, region scoping, and duplicate rejection.

    Returns (status, payload) where status is "unique" | "ambiguous" | "not_found".
    """
    q_norm = normalize_ocr_text(query)
    if not q_norm or not ocr_lines or img_w <= 0 or img_h <= 0:
        return "not_found", {"found": False, "confidence": 0.0, "label": "", "reason": "empty_input"}

    candidate_lines: List[Dict[str, Any]] = []
    if allowed_region_norm is not None:
        for line in ocr_lines:
            if _is_in_region_norm(line, allowed_region_norm, img_w, img_h):
                candidate_lines.append(line)
    else:
        candidate_lines = list(ocr_lines)

    if not candidate_lines:
        return "not_found", {"found": False, "confidence": 0.0, "label": "", "reason": "no_lines_in_allowed_region"}

    # Detect preview pane boundary to prevent "草稿 C" inside preview pane from competing/aliasing list items
    if allowed_region_norm is None and _SIMPLE_DRAFT_RE.fullmatch(q_norm):
        has_preview = any(
            any(tok in normalize_ocr_text(str(l.get("text", ""))) for tok in ("预览面板", "正在预览", "预览未打开"))
            for l in candidate_lines
        )
        if has_preview:
            preview_x: float = img_w * 0.62
            for l in candidate_lines:
                if "预览面板" in normalize_ocr_text(str(l.get("text", ""))):
                    bb = _line_bbox_px(l)
                    if bb is not None and bb[0] > 200.0:
                        preview_x = min(preview_x, bb[0] - 40.0)
            filtered: List[Dict[str, Any]] = []
            for l in candidate_lines:
                bb = _line_bbox_px(l)
                if bb is None:
                    filtered.append(l)
                    continue
                if ((bb[0] + bb[2]) / 2.0) < preview_x:
                    filtered.append(l)
            candidate_lines = filtered

    if require_exact_match:
        exact_matches: List[Dict[str, Any]] = []
        for line in candidate_lines:
            norm = normalize_ocr_text(str(line.get("text", "")))
            if not norm:
                continue
            if _line_matches_target_strictly(q_norm, norm):
                exact_matches.append(line)

        if len(exact_matches) >= 2:
            return "ambiguous", {
                "found": False,
                "confidence": 0.0,
                "label": "",
                "reason": f"duplicate_target_lines:{len(exact_matches)}",
                "duplicate_count": len(exact_matches),
                "match_kind": "exact",
            }
        if len(exact_matches) == 0:
            return "not_found", {
                "found": False,
                "confidence": 0.0,
                "label": "",
                "reason": "exact_target_not_visible",
            }

        target_line = exact_matches[0]
        matched = match_query_to_ocr_lines(
            query=query,
            lines=[target_line],
            img_w=img_w,
            img_h=img_h,
            min_confidence=min_confidence,
        )
        if not matched.get("found"):
            return "not_found", {**matched, "found": False, "reason": "exact_line_below_confidence"}
        return "unique", matched

    # Legacy substring mode (explicit opt-in only)
    full_exact_lines: List[Dict[str, Any]] = []
    substring_lines: List[Dict[str, Any]] = []
    for line in candidate_lines:
        norm = normalize_ocr_text(str(line.get("text", "")))
        if not norm:
            continue
        if norm == q_norm:
            full_exact_lines.append(line)
        elif q_norm in norm:
            if exclude_status_line_duplicates and len(norm) >= 12 and (len(q_norm) / max(1, len(norm))) < 0.45:
                continue
            substring_lines.append(line)

    if len(full_exact_lines) >= 2:
        return "ambiguous", {
            "found": False,
            "confidence": 0.0,
            "label": "",
            "reason": f"duplicate_target_lines:{len(full_exact_lines)}",
            "duplicate_count": len(full_exact_lines),
            "match_kind": "exact",
        }
    if len(full_exact_lines) == 0 and len(substring_lines) >= 2:
        return "ambiguous", {
            "found": False,
            "confidence": 0.0,
            "label": "",
            "reason": f"duplicate_target_lines:{len(substring_lines)}",
            "duplicate_count": len(substring_lines),
            "match_kind": "substring",
        }

    matched = match_query_to_ocr_lines(
        query=query,
        lines=list(candidate_lines),
        img_w=img_w,
        img_h=img_h,
        min_confidence=min_confidence,
    )
    if matched.get("found"):
        if len(full_exact_lines) == 1 and normalize_ocr_text(str(matched.get("label", ""))) != q_norm:
            return "ambiguous", {**matched, "found": False, "reason": "exact_target_outscored_by_substring"}
        return "unique", matched
    if matched.get("label") and 0.0 < float(matched.get("confidence", 0.0)) < min_confidence:
        return "ambiguous", {**matched, "reason": "below_min_confidence_or_ambiguous"}
    return "not_found", {**matched, "reason": "target_not_visible"}


class WaitStatus(str, Enum):
    READY = "ready"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    FOCUS_LOST = "focus_lost"
    WINDOW_CHANGED = "window_changed"
    STALE_REVISION = "stale_revision"
    EMERGENCY_STOP = "emergency_stop"
    AMBIGUOUS = "ambiguous"
    WRONG_TARGET = "wrong_target"
    FROZEN = "frozen"


@dataclass(frozen=True)
class ObservationRecord:
    """Single immutable observation pushed into ObservationHub with monotonic seq."""

    seq: int
    ts_ms: float
    window_id: str
    task_id: str
    revision: int
    frame_id: str
    img_w: int = 0
    img_h: int = 0
    is_foreground: bool = True
    ocr_lines: Tuple[Dict[str, Any], ...] = ()
    request_id: str = ""
    content_version: Optional[int] = None
    content_available: bool = True
    ui_order: Optional[Tuple[str, ...]] = None
    loading_override: Optional[bool] = None
    refreshed_override: Optional[bool] = None
    frame_fingerprint: str = ""
    pid: Optional[int] = None
    hwnd: Optional[int] = None
    capture_ts_ms: Optional[float] = None
    capture_seq: Optional[int] = None
    source: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def signals(self) -> OcrSignals:
        return extract_ocr_signals(self.ocr_lines, img_w=self.img_w, img_h=self.img_h)

    @property
    def effective_order(self) -> Tuple[str, ...]:
        if self.ui_order is not None:
            return tuple(self.ui_order)
        return self.signals.draft_order

    @property
    def effective_is_loading(self) -> bool:
        if self.loading_override is not None:
            return bool(self.loading_override)
        return self.signals.is_loading

    @property
    def effective_has_refreshed_marker(self) -> bool:
        if self.refreshed_override is not None:
            return bool(self.refreshed_override)
        return self.signals.has_refreshed_marker

    @property
    def effective_selected_draft(self) -> Optional[str]:
        return self.signals.selected_draft

    @property
    def effective_preview_open(self) -> Optional[bool]:
        return self.signals.preview_open

    @property
    def effective_preview_draft(self) -> Optional[str]:
        return self.signals.preview_draft

    @property
    def effective_refresh_count(self) -> Optional[int]:
        return self.signals.refresh_count


@dataclass(frozen=True)
class RefreshBaseline:
    """Captured BEFORE issuing an action so early changes are never missed."""

    seq: int
    ts_ms: float
    task_id: str
    revision: int
    window_id: str
    frame_id: str
    list_order: Tuple[str, ...]
    had_refreshed_marker: bool
    content_version: Optional[int] = None
    frame_fingerprint: str = ""
    action_id: str = ""
    request_id: str = ""
    capture_ts_ms: float = 0.0
    capture_seq: Optional[int] = None
    refresh_count: Optional[int] = None
    selected_draft: Optional[str] = None
    preview_open: Optional[bool] = None
    preview_draft: Optional[str] = None
    pid: Optional[int] = None
    hwnd: Optional[int] = None


@dataclass(frozen=True)
class RefreshWaitResult:
    status: WaitStatus
    evidence_kind: str
    observation: Optional[ObservationRecord]
    target_match: Optional[Dict[str, Any]]
    wait_ms: float
    extra_wait_after_ready_ms: Optional[float]
    loading_seen: bool
    observations_inspected: int
    reason: str
    last_seen_seq: int = 0

    @property
    def ok(self) -> bool:
        return self.status is WaitStatus.READY


class ObservationHub:
    """
    Thread-safe observation stream with strictly monotonic `seq` numbers and unified commit lock.

    All mutations (`set_active_context`, `cancel_revision`, `trigger_emergency_stop`, `publish`,
    `freeze_unknown_in_flight`, and `LocalStepExecutor` final commit verification) serialize
    under `self._cond`.
    """

    def __init__(self, max_history: int = 256) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._seq = 0
        self._history: List[ObservationRecord] = []
        self._max_history = max(16, int(max_history))
        self._active_task_id: str = ""
        self._active_revision: int = 0
        self._active_window_id: str = ""
        self._bound_pid: Optional[int] = None
        self._bound_hwnd: Optional[int] = None
        self._cancelled_revisions: set[Tuple[str, int]] = set()
        self._consumed_obs_seqs: set[int] = set()
        self._used_approval_tokens: set[str] = set()
        self._emergency_stopped: bool = False
        self._emergency_reason: str = ""
        self._frozen_reason: str = ""

    def with_state_lock(self, fn: Callable[[], T]) -> T:
        """Run a fast atomic critical section serialized with all hub state mutations."""
        with self._cond:
            return fn()

    def set_active_context(
        self,
        task_id: str,
        revision: int,
        window_id: str = "",
        *,
        pid: Optional[int] = None,
        hwnd: Optional[int] = None,
    ) -> bool:
        """
        Update active context monotonically.
        Returns False (without modifying state) if attempting to roll back revision
        or rebind PID/HWND to a different process/window for the same task_id.
        """
        with self._cond:
            if self._active_task_id == task_id:
                if revision < self._active_revision:
                    return False
                if self._bound_pid is not None and pid is not None and int(pid) != self._bound_pid:
                    return False
                if self._bound_hwnd is not None and hwnd is not None and int(hwnd) != self._bound_hwnd:
                    return False
            self._active_task_id = task_id
            self._active_revision = int(revision)
            if window_id:
                self._active_window_id = window_id
            if pid is not None:
                self._bound_pid = int(pid)
            if hwnd is not None:
                self._bound_hwnd = int(hwnd)
            self._cond.notify_all()
            return True

    def active_binding_locked(self) -> Tuple[Optional[int], Optional[int]]:
        return self._bound_pid, self._bound_hwnd

    def active_context(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "task_id": self._active_task_id,
                "revision": self._active_revision,
                "window_id": self._active_window_id,
                "pid": self._bound_pid,
                "hwnd": self._bound_hwnd,
                "frozen_reason": self._frozen_reason,
                "emergency_stopped": self._emergency_stopped,
            }

    def cancel_revision(self, task_id: str, revision: int) -> None:
        with self._cond:
            self._cancelled_revisions.add((task_id, revision))
            self._cond.notify_all()

    def trigger_emergency_stop(self, reason: str = "double_esc") -> None:
        with self._cond:
            self._emergency_stopped = True
            self._emergency_reason = reason
            self._cond.notify_all()

    def clear_emergency_stop(self) -> None:
        with self._cond:
            self._emergency_stopped = False
            self._emergency_reason = ""
            self._cond.notify_all()

    def freeze_unknown_in_flight(self, reason: str) -> None:
        with self._cond:
            self._frozen_reason = reason or "unknown_in_flight"
            self._cond.notify_all()

    def clear_unknown_in_flight(self) -> None:
        with self._cond:
            self._frozen_reason = ""
            self._cond.notify_all()

    def is_frozen(self) -> bool:
        with self._lock:
            return bool(self._frozen_reason)

    def mark_observation_consumed_locked(self, seq: int) -> None:
        self._consumed_obs_seqs.add(int(seq))

    def is_observation_consumed_locked(self, seq: int) -> bool:
        return int(seq) in self._consumed_obs_seqs

    def mark_approval_token_used_locked(self, token: str) -> None:
        self._used_approval_tokens.add(token)

    def is_approval_token_used_locked(self, token: str) -> bool:
        return token in self._used_approval_tokens

    def is_aborted(self, task_id: str, revision: int, window_id: str = "") -> Optional[WaitStatus]:
        with self._lock:
            return self._abort_status_locked(task_id, revision, window_id)

    def _abort_status_locked(self, task_id: str, revision: int, window_id: str = "") -> Optional[WaitStatus]:
        if self._frozen_reason:
            return WaitStatus.FROZEN
        if self._emergency_stopped:
            return WaitStatus.EMERGENCY_STOP
        if (task_id, revision) in self._cancelled_revisions:
            return WaitStatus.CANCELLED
        if self._active_task_id and self._active_task_id != task_id:
            return WaitStatus.STALE_REVISION
        if self._active_revision and self._active_revision != revision:
            return WaitStatus.STALE_REVISION
        if window_id and self._active_window_id and self._active_window_id != window_id:
            return WaitStatus.WINDOW_CHANGED
        return None

    def latest_locked(self) -> Optional[ObservationRecord]:
        return self._history[-1] if self._history else None

    def latest(self) -> Optional[ObservationRecord]:
        with self._lock:
            return self.latest_locked()

    def publish(
        self,
        *,
        window_id: str,
        task_id: str,
        revision: int,
        frame_id: str,
        img_w: int = 0,
        img_h: int = 0,
        is_foreground: bool = True,
        ocr_lines: Sequence[Dict[str, Any]] = (),
        request_id: str = "",
        content_version: Optional[int] = None,
        content_available: bool = True,
        ui_order: Optional[Sequence[str]] = None,
        loading_override: Optional[bool] = None,
        refreshed_override: Optional[bool] = None,
        frame_fingerprint: str = "",
        ts_ms: Optional[float] = None,
        pid: Optional[int] = None,
        hwnd: Optional[int] = None,
        capture_ts_ms: Optional[float] = None,
        capture_seq: Optional[int] = None,
        source: str = "",
        meta: Optional[Dict[str, Any]] = None,
    ) -> ObservationRecord:
        with self._cond:
            self._seq += 1
            rec = ObservationRecord(
                seq=self._seq,
                ts_ms=_now_ms() if ts_ms is None else float(ts_ms),
                window_id=window_id,
                task_id=task_id,
                revision=revision,
                frame_id=frame_id,
                img_w=int(img_w),
                img_h=int(img_h),
                is_foreground=bool(is_foreground),
                ocr_lines=tuple(dict(x) for x in ocr_lines),
                request_id=request_id,
                content_version=content_version,
                content_available=bool(content_available),
                ui_order=tuple(ui_order) if ui_order is not None else None,
                loading_override=loading_override,
                refreshed_override=refreshed_override,
                frame_fingerprint=frame_fingerprint,
                pid=pid,
                hwnd=hwnd,
                capture_ts_ms=float(capture_ts_ms) if capture_ts_ms is not None else None,
                capture_seq=int(capture_seq) if capture_seq is not None else None,
                source=source,
                meta=dict(meta or {}),
            )
            self._history.append(rec)
            if len(self._history) > self._max_history:
                self._history = self._history[-self._max_history :]
            self._cond.notify_all()
            return rec

    def capture_refresh_baseline(
        self,
        obs: ObservationRecord,
        *,
        action_id: str = "",
        request_id: str = "",
    ) -> RefreshBaseline:
        """Freeze the pre-click observation before releasing an action."""
        sigs = obs.signals
        return RefreshBaseline(
            seq=obs.seq,
            ts_ms=obs.ts_ms,
            task_id=obs.task_id,
            revision=obs.revision,
            window_id=obs.window_id,
            frame_id=obs.frame_id,
            list_order=obs.effective_order,
            had_refreshed_marker=obs.effective_has_refreshed_marker,
            content_version=obs.content_version,
            frame_fingerprint=obs.frame_fingerprint,
            action_id=action_id,
            request_id=request_id,
            capture_ts_ms=(obs.capture_ts_ms if obs.capture_ts_ms is not None else obs.ts_ms),
            capture_seq=obs.capture_seq,
            refresh_count=sigs.refresh_count,
            selected_draft=sigs.selected_draft,
            preview_open=sigs.preview_open,
            preview_draft=sigs.preview_draft,
            pid=obs.pid,
            hwnd=obs.hwnd,
        )

    def _check_obs_context_abort(
        self,
        rec: ObservationRecord,
        baseline: RefreshBaseline,
    ) -> Optional[Tuple[WaitStatus, str]]:
        if rec.task_id != baseline.task_id or rec.revision != baseline.revision:
            return WaitStatus.STALE_REVISION, f"obs_revision_mismatch:{rec.task_id}@{rec.revision}"
        if not rec.is_foreground:
            return WaitStatus.FOCUS_LOST, "target_window_lost_focus"
        if rec.window_id != baseline.window_id:
            return WaitStatus.WINDOW_CHANGED, f"window_changed:{baseline.window_id}->{rec.window_id}"
        trusted_pid = self._bound_pid if self._bound_pid is not None else baseline.pid
        trusted_hwnd = self._bound_hwnd if self._bound_hwnd is not None else baseline.hwnd
        if trusted_pid is not None:
            if rec.pid is None or int(rec.pid) != int(trusted_pid):
                return WaitStatus.WINDOW_CHANGED, f"pid_mismatch:{rec.pid}!={trusted_pid}"
        if trusted_hwnd is not None:
            if rec.hwnd is None or int(rec.hwnd) != int(trusted_hwnd):
                return WaitStatus.WINDOW_CHANGED, f"hwnd_mismatch:{rec.hwnd}!={trusted_hwnd}"
        return None

    def _scan_queue_aborts_locked(
        self,
        records: Sequence[ObservationRecord],
        baseline: RefreshBaseline,
    ) -> Optional[Tuple[WaitStatus, str, ObservationRecord]]:
        for rec in records:
            chk = self._check_obs_context_abort(rec, baseline)
            if chk is not None:
                return chk[0], chk[1], rec
        return None

    def _is_older_or_unrelated_capture(
        self,
        rec: ObservationRecord,
        baseline: RefreshBaseline,
        expected_req: str,
    ) -> Tuple[bool, str]:
        if expected_req and rec.request_id != expected_req:
            return True, f"awaiting_request_id:{expected_req}"
        if baseline.capture_seq is not None and rec.capture_seq is not None and rec.capture_seq <= baseline.capture_seq:
            return True, "stale_capture_seq"
        if rec.capture_ts_ms is not None and baseline.capture_ts_ms > 0 and rec.capture_ts_ms < baseline.capture_ts_ms:
            return True, "capture_older_than_baseline"
        # If caller supplied a distinct unrelated request_id AND an older ts_ms (like probes.py `older_capture`)
        if not expected_req and rec.request_id and rec.ts_ms < baseline.ts_ms:
            return True, "unrelated_older_capture"
        return False, ""

    def wait_for_refresh_ready(
        self,
        baseline: RefreshBaseline,
        *,
        target_query: str = "",
        timeout_ms: float = 3000.0,
        min_confidence: float = 0.72,
        require_request_id: str = "",
        allowed_region_norm: Optional[Tuple[float, float, float, float]] = None,
        on_check: Optional[Callable[[ObservationRecord], None]] = None,
    ) -> RefreshWaitResult:
        """Wait until THIS refresh action produces fresh, complete, non-loading UI evidence."""
        t_start = _now_ms()
        deadline = t_start + max(0.0, float(timeout_ms))
        cursor_seq = baseline.seq
        loading_seen = False
        inspected = 0
        last_obs: Optional[ObservationRecord] = None
        last_reason = "no_observation_after_baseline"
        expected_req = require_request_id or baseline.request_id

        with self._cond:
            while True:
                abort = self._abort_status_locked(baseline.task_id, baseline.revision, baseline.window_id)
                if abort is not None:
                    return RefreshWaitResult(
                        status=abort,
                        evidence_kind=abort.value,
                        observation=last_obs,
                        target_match=None,
                        wait_ms=round(_now_ms() - t_start, 3),
                        extra_wait_after_ready_ms=None,
                        loading_seen=loading_seen,
                        observations_inspected=inspected,
                        reason=f"aborted:{abort.value}",
                        last_seen_seq=cursor_seq,
                    )

                pending = [rec for rec in self._history if rec.seq > cursor_seq]
                # Scan ALL queued observations first so a later focus-loss/window-swap cannot be masked
                # by an earlier READY frame still sitting in the buffer.
                queued_abort = self._scan_queue_aborts_locked(pending, baseline)
                if queued_abort is not None:
                    q_status, q_reason, q_rec = queued_abort
                    return RefreshWaitResult(
                        status=q_status,
                        evidence_kind=q_status.value,
                        observation=q_rec,
                        target_match=None,
                        wait_ms=round(_now_ms() - t_start, 3),
                        extra_wait_after_ready_ms=None,
                        loading_seen=loading_seen,
                        observations_inspected=inspected + len(pending),
                        reason=q_reason,
                        last_seen_seq=pending[-1].seq,
                    )

                for rec in pending:
                    cursor_seq = rec.seq
                    inspected += 1
                    last_obs = rec
                    if on_check is not None:
                        on_check(rec)

                    # 1. Capture/request-ID freshness checks (never accept older unrelated captures!)
                    bad_cap, bad_reason = self._is_older_or_unrelated_capture(rec, baseline, expected_req)
                    if bad_cap:
                        last_reason = bad_reason
                        continue

                    # 2. Require new frame_id or correlated request_id
                    is_new_frame_id = bool(rec.frame_id and rec.frame_id != baseline.frame_id)
                    is_new_req_corr = bool(expected_req and rec.request_id == expected_req)
                    if not (is_new_frame_id or is_new_req_corr):
                        last_reason = "same_frame_id_as_baseline"
                        continue

                    # 3. Loading overlay & content availability
                    if rec.effective_is_loading:
                        loading_seen = True
                        last_reason = "loading_in_progress"
                        continue
                    if not rec.content_available:
                        last_reason = "content_not_available"
                        continue

                    # 4. Full draft-set integrity (duplicate rows fail closed as AMBIGUOUS; missing rows reject as incomplete)
                    order_now = rec.effective_order
                    if baseline.list_order and order_now:
                        if len(set(order_now)) != len(order_now):
                            if target_query:
                                d_stat, d_pay = locate_unique_target(
                                    target_query,
                                    rec.ocr_lines,
                                    rec.img_w,
                                    rec.img_h,
                                    min_confidence=min_confidence,
                                    require_exact_match=True,
                                    allowed_region_norm=allowed_region_norm,
                                )
                                if d_stat == "ambiguous":
                                    return RefreshWaitResult(
                                        status=WaitStatus.AMBIGUOUS,
                                        evidence_kind="duplicate_rows_detected",
                                        observation=rec,
                                        target_match=d_pay,
                                        wait_ms=round(_now_ms() - t_start, 3),
                                        extra_wait_after_ready_ms=None,
                                        loading_seen=loading_seen,
                                        observations_inspected=inspected,
                                        reason=str(d_pay.get("reason", "ambiguous_target")),
                                        last_seen_seq=cursor_seq,
                                    )
                            last_reason = "incomplete_or_mismatched_draft_set"
                            continue
                        if len(order_now) != len(baseline.list_order) or set(order_now) != set(baseline.list_order):
                            last_reason = "incomplete_or_mismatched_draft_set"
                            continue

                    # 5. Positive refresh completion evidence (NO bare loading->same-old-content fallback!)
                    order_changed = bool(order_now) and (order_now != baseline.list_order)
                    content_ver_bumped = (
                        rec.content_version is not None
                        and (baseline.content_version is None or rec.content_version > baseline.content_version)
                    )
                    rc_now = rec.effective_refresh_count
                    refresh_count_bumped = (
                        rc_now is not None
                        and baseline.refresh_count is not None
                        and rc_now > baseline.refresh_count
                    )
                    new_refreshed_banner = (
                        (not baseline.had_refreshed_marker)
                        and rec.effective_has_refreshed_marker
                        and bool(order_now)
                        and (
                            bool(rec.frame_fingerprint) and rec.frame_fingerprint != baseline.frame_fingerprint
                            if baseline.frame_fingerprint
                            else True
                        )
                    )

                    evidence_kind = ""
                    if order_changed:
                        evidence_kind = "list_order_changed"
                    elif refresh_count_bumped:
                        evidence_kind = "refresh_count_bumped"
                    elif content_ver_bumped:
                        evidence_kind = "content_version_bumped"
                    elif new_refreshed_banner:
                        evidence_kind = "new_refreshed_banner"
                    else:
                        if loading_seen and order_now == baseline.list_order and order_now:
                            last_reason = "stale_content_after_loading_without_new_evidence"
                        elif baseline.had_refreshed_marker and rec.effective_has_refreshed_marker:
                            last_reason = "residual_refreshed_marker_without_new_evidence"
                        elif order_now == baseline.list_order and order_now:
                            last_reason = "list_unchanged_without_completion_evidence"
                        else:
                            last_reason = "awaiting_refresh_completion_evidence"
                        continue

                    # 6. Optional target uniqueness verification on the fresh observation
                    target_match: Optional[Dict[str, Any]] = None
                    if target_query:
                        if not rec.ocr_lines:
                            last_reason = "missing_ocr_lines_for_target"
                            continue
                        t_status, t_payload = locate_unique_target(
                            target_query,
                            rec.ocr_lines,
                            rec.img_w,
                            rec.img_h,
                            min_confidence=min_confidence,
                            require_exact_match=True,
                            allowed_region_norm=allowed_region_norm,
                        )
                        if t_status == "ambiguous":
                            return RefreshWaitResult(
                                status=WaitStatus.AMBIGUOUS,
                                evidence_kind=evidence_kind,
                                observation=rec,
                                target_match=t_payload,
                                wait_ms=round(_now_ms() - t_start, 3),
                                extra_wait_after_ready_ms=round(max(0.0, _now_ms() - max(t_start, rec.ts_ms)), 3),
                                loading_seen=loading_seen,
                                observations_inspected=inspected,
                                reason=str(t_payload.get("reason", "ambiguous_target")),
                                last_seen_seq=cursor_seq,
                            )
                        if t_status != "unique":
                            last_reason = f"target_not_ready:{target_query}"
                            continue
                        target_match = t_payload

                    # Only accept `rec` as READY if it is not already superseded by a newer incompatible state
                    now_ms = _now_ms()
                    extra_ms = max(0.0, now_ms - max(t_start, rec.ts_ms))
                    return RefreshWaitResult(
                        status=WaitStatus.READY,
                        evidence_kind=evidence_kind,
                        observation=rec,
                        target_match=target_match,
                        wait_ms=round(now_ms - t_start, 3),
                        extra_wait_after_ready_ms=round(extra_ms, 3),
                        loading_seen=loading_seen,
                        observations_inspected=inspected,
                        reason="refresh_verified",
                        last_seen_seq=cursor_seq,
                    )

                remaining_ms = deadline - _now_ms()
                if remaining_ms <= 0:
                    return RefreshWaitResult(
                        status=WaitStatus.TIMEOUT,
                        evidence_kind="none",
                        observation=last_obs,
                        target_match=None,
                        wait_ms=round(_now_ms() - t_start, 3),
                        extra_wait_after_ready_ms=None,
                        loading_seen=loading_seen,
                        observations_inspected=inspected,
                        reason=f"timeout:{last_reason}",
                        last_seen_seq=cursor_seq,
                    )
                self._cond.wait(timeout=remaining_ms / 1000.0)

    def _evaluate_selection_multi_evidence(
        self,
        rec: ObservationRecord,
        expected_draft: str,
        *,
        expected_row_1based: Optional[int],
        pre_select_order: Tuple[str, ...],
    ) -> Tuple[str, str]:
        """
        Corroborate selection when bold-font OCR fails (e.g. WinRT reads bold 'C' as '（')
        WITHOUT globally aliasing '（' -> 'C'.
        Returns (decision, detail) where decision in {"confirmed", "wrong", "wait"}.
        """
        ev = rec.meta.get("selection_evidence")
        if not isinstance(ev, dict):
            return "wait", "no_visual_selection_evidence"
        if not expected_row_1based or not pre_select_order:
            return "wait", "missing_pre_select_row_anchor"

        blue_row = ev.get("blue_selected_row_1based")
        blue_ambig = bool(ev.get("blue_ambiguous", False))
        blue_ratios = ev.get("blue_row_ratios")
        if isinstance(blue_ratios, dict):
            if len(blue_ratios) != len(pre_select_order):
                return "wait", f"blue_row_count_mismatch:{len(blue_ratios)}!={len(pre_select_order)}"
            high_rows = [int(k) for k, v in blue_ratios.items() if float(v) >= 0.50]
            if len(high_rows) >= 2:
                return "wait", "multiple_blue_highlighted_rows"
            if len(high_rows) == 0:
                return "wait", "no_blue_highlighted_row"
            if blue_row is None or int(blue_row) != high_rows[0]:
                return "wait", "blue_row_evidence_inconsistent"
        if blue_ambig:
            return "wait", "multiple_blue_highlighted_rows"
        if blue_row is None:
            return "wait", "no_blue_highlighted_row"
        if int(blue_row) != int(expected_row_1based):
            return "wrong", f"blue_row_mismatch:{blue_row}!={expected_row_1based}"

        # Strict guard: EVERY unselected row (N-1 of N!) MUST be OCR-readable and match its exact
        # pre-click slot (prevents false pass when e.g. rows 4 and 5 are BOTH unreadable and swapped!).
        readable_rows = rec.signals.draft_rows
        seen_indices: set[int] = set()
        seen_letters: set[str] = set()
        matched_other_rows = 0
        for row in readable_rows:
            if row.index is None or not (1 <= row.index <= len(pre_select_order)):
                continue
            if row.index in seen_indices or row.letter in seen_letters:
                return "wrong", f"duplicate_row_or_letter:{row.index}:{row.letter}"
            seen_indices.add(row.index)
            seen_letters.add(row.letter)
            expected_letter_at_idx = pre_select_order[row.index - 1]
            if row.letter != expected_letter_at_idx:
                return "wrong", f"list_order_conflict_at_row_{row.index}:{row.letter}!={expected_letter_at_idx}"
            if row.index != expected_row_1based:
                matched_other_rows += 1

        required_other_rows = len(pre_select_order) - 1
        if required_other_rows < 1 or matched_other_rows != required_other_rows:
            return "wait", f"incomplete_unselected_row_anchors:{matched_other_rows}/{required_other_rows}"

        return "confirmed", f"multi_evidence_row_{expected_row_1based}_anchors_{matched_other_rows}"

    def wait_for_selection_confirmed(
        self,
        baseline: RefreshBaseline,
        expected_draft: str,
        *,
        timeout_ms: float = 2000.0,
        require_request_id: str = "",
        expected_row_1based: Optional[int] = None,
        pre_select_order: Optional[Tuple[str, ...]] = None,
    ) -> RefreshWaitResult:
        """
        Wait for post-select evidence confirming `expected_draft` (e.g. 'C') is selected.
        Uses primary status-bar OCR when readable, and falls back to strict multi-evidence
        (unique blue row highlight + pre-click row anchor + intact unselected rows) when OCR
        drops/confuses a bold glyph. Contradictions ALWAYS fail closed as WRONG_TARGET.
        """
        exp = expected_draft.strip().upper().replace("草稿", "").strip()
        anchor_order = tuple(pre_select_order) if pre_select_order is not None else baseline.list_order
        if expected_row_1based is None and exp in anchor_order:
            expected_row_1based = anchor_order.index(exp) + 1
        t_start = _now_ms()
        deadline = t_start + max(0.0, float(timeout_ms))
        cursor_seq = baseline.seq
        inspected = 0
        last_obs: Optional[ObservationRecord] = None
        last_reason = "awaiting_selection_confirmation"
        expected_req = require_request_id or baseline.request_id

        with self._cond:
            while True:
                abort = self._abort_status_locked(baseline.task_id, baseline.revision, baseline.window_id)
                if abort is not None:
                    return RefreshWaitResult(
                        status=abort,
                        evidence_kind=abort.value,
                        observation=last_obs,
                        target_match=None,
                        wait_ms=round(_now_ms() - t_start, 3),
                        extra_wait_after_ready_ms=None,
                        loading_seen=False,
                        observations_inspected=inspected,
                        reason=f"aborted:{abort.value}",
                        last_seen_seq=cursor_seq,
                    )

                pending = [rec for rec in self._history if rec.seq > cursor_seq]
                queued_abort = self._scan_queue_aborts_locked(pending, baseline)
                if queued_abort is not None:
                    q_status, q_reason, q_rec = queued_abort
                    return RefreshWaitResult(
                        status=q_status,
                        evidence_kind=q_status.value,
                        observation=q_rec,
                        target_match=None,
                        wait_ms=round(_now_ms() - t_start, 3),
                        extra_wait_after_ready_ms=None,
                        loading_seen=False,
                        observations_inspected=inspected + len(pending),
                        reason=q_reason,
                        last_seen_seq=pending[-1].seq,
                    )

                for rec in pending:
                    cursor_seq = rec.seq
                    inspected += 1
                    last_obs = rec

                    bad_cap, bad_reason = self._is_older_or_unrelated_capture(rec, baseline, expected_req)
                    if bad_cap:
                        last_reason = bad_reason
                        continue
                    if rec.effective_is_loading or not rec.content_available:
                        last_reason = "loading_or_unavailable"
                        continue

                    sel = rec.effective_selected_draft
                    ev_dec, ev_detail = self._evaluate_selection_multi_evidence(
                        rec,
                        exp,
                        expected_row_1based=expected_row_1based,
                        pre_select_order=anchor_order,
                    )
                    if sel is not None and sel != "":
                        if sel != exp:
                            return RefreshWaitResult(
                                status=WaitStatus.WRONG_TARGET,
                                evidence_kind="wrong_selected_draft",
                                observation=rec,
                                target_match=None,
                                wait_ms=round(_now_ms() - t_start, 3),
                                extra_wait_after_ready_ms=None,
                                loading_seen=False,
                                observations_inspected=inspected,
                                reason=f"wrong_selected_draft:{sel}!={exp}",
                                last_seen_seq=cursor_seq,
                            )
                        if ev_dec == "wrong":
                            return RefreshWaitResult(
                                status=WaitStatus.WRONG_TARGET,
                                evidence_kind="selection_evidence_contradiction",
                                observation=rec,
                                target_match=None,
                                wait_ms=round(_now_ms() - t_start, 3),
                                extra_wait_after_ready_ms=None,
                                loading_seen=False,
                                observations_inspected=inspected,
                                reason=f"ocr_blue_contradiction:{ev_detail}",
                                last_seen_seq=cursor_seq,
                            )
                        return RefreshWaitResult(
                            status=WaitStatus.READY,
                            evidence_kind="selection_confirmed",
                            observation=rec,
                            target_match=None,
                            wait_ms=round(_now_ms() - t_start, 3),
                            extra_wait_after_ready_ms=round(max(0.0, _now_ms() - max(t_start, rec.ts_ms)), 3),
                            loading_seen=False,
                            observations_inspected=inspected,
                            reason=f"selected_draft:{exp}",
                            last_seen_seq=cursor_seq,
                        )

                    # Primary status bar OCR unreadable (e.g. bold 'C' -> '（') -> allow ONLY strict multi-evidence!
                    if sel == "":
                        last_reason = "awaiting_selection_confirmation"
                        continue
                    if ev_dec == "wrong":
                        return RefreshWaitResult(
                            status=WaitStatus.WRONG_TARGET,
                            evidence_kind="selection_evidence_contradiction",
                            observation=rec,
                            target_match=None,
                            wait_ms=round(_now_ms() - t_start, 3),
                            extra_wait_after_ready_ms=None,
                            loading_seen=False,
                            observations_inspected=inspected,
                            reason=ev_detail,
                            last_seen_seq=cursor_seq,
                        )
                    if ev_dec == "confirmed":
                        return RefreshWaitResult(
                            status=WaitStatus.READY,
                            evidence_kind="selection_confirmed_multi_evidence",
                            observation=rec,
                            target_match=None,
                            wait_ms=round(_now_ms() - t_start, 3),
                            extra_wait_after_ready_ms=round(max(0.0, _now_ms() - max(t_start, rec.ts_ms)), 3),
                            loading_seen=False,
                            observations_inspected=inspected,
                            reason=f"selected_draft:{exp}({ev_detail})",
                            last_seen_seq=cursor_seq,
                        )
                    last_reason = f"awaiting_selection_confirmation:{ev_detail}"

                remaining_ms = deadline - _now_ms()
                if remaining_ms <= 0:
                    return RefreshWaitResult(
                        status=WaitStatus.TIMEOUT,
                        evidence_kind="none",
                        observation=last_obs,
                        target_match=None,
                        wait_ms=round(_now_ms() - t_start, 3),
                        extra_wait_after_ready_ms=None,
                        loading_seen=False,
                        observations_inspected=inspected,
                        reason=f"timeout:{last_reason}",
                        last_seen_seq=cursor_seq,
                    )
                self._cond.wait(timeout=remaining_ms / 1000.0)

    def wait_for_preview_confirmed(
        self,
        baseline: RefreshBaseline,
        expected_draft: str = "",
        *,
        timeout_ms: float = 2000.0,
        require_request_id: str = "",
        expected_row_1based: Optional[int] = None,
        pre_select_order: Optional[Tuple[str, ...]] = None,
    ) -> RefreshWaitResult:
        """Wait for post-preview evidence confirming preview is open for `expected_draft`."""
        exp = expected_draft.strip().upper().replace("草稿", "").strip()
        anchor_order = tuple(pre_select_order) if pre_select_order is not None else baseline.list_order
        if expected_row_1based is None and exp in anchor_order:
            expected_row_1based = anchor_order.index(exp) + 1
        t_start = _now_ms()
        deadline = t_start + max(0.0, float(timeout_ms))
        cursor_seq = baseline.seq
        inspected = 0
        last_obs: Optional[ObservationRecord] = None
        last_reason = "awaiting_preview_confirmation"
        expected_req = require_request_id or baseline.request_id

        with self._cond:
            while True:
                abort = self._abort_status_locked(baseline.task_id, baseline.revision, baseline.window_id)
                if abort is not None:
                    return RefreshWaitResult(
                        status=abort,
                        evidence_kind=abort.value,
                        observation=last_obs,
                        target_match=None,
                        wait_ms=round(_now_ms() - t_start, 3),
                        extra_wait_after_ready_ms=None,
                        loading_seen=False,
                        observations_inspected=inspected,
                        reason=f"aborted:{abort.value}",
                        last_seen_seq=cursor_seq,
                    )

                pending = [rec for rec in self._history if rec.seq > cursor_seq]
                queued_abort = self._scan_queue_aborts_locked(pending, baseline)
                if queued_abort is not None:
                    q_status, q_reason, q_rec = queued_abort
                    return RefreshWaitResult(
                        status=q_status,
                        evidence_kind=q_status.value,
                        observation=q_rec,
                        target_match=None,
                        wait_ms=round(_now_ms() - t_start, 3),
                        extra_wait_after_ready_ms=None,
                        loading_seen=False,
                        observations_inspected=inspected + len(pending),
                        reason=q_reason,
                        last_seen_seq=pending[-1].seq,
                    )

                for rec in pending:
                    cursor_seq = rec.seq
                    inspected += 1
                    last_obs = rec

                    bad_cap, bad_reason = self._is_older_or_unrelated_capture(rec, baseline, expected_req)
                    if bad_cap:
                        last_reason = bad_reason
                        continue
                    if rec.effective_is_loading or not rec.content_available:
                        last_reason = "loading_or_unavailable"
                        continue

                    prev_open = rec.effective_preview_open
                    prev_draft = rec.effective_preview_draft
                    sel = rec.effective_selected_draft
                    if exp and sel is not None and sel != exp:
                        return RefreshWaitResult(
                            status=WaitStatus.WRONG_TARGET,
                            evidence_kind="wrong_selected_draft",
                            observation=rec,
                            target_match=None,
                            wait_ms=round(_now_ms() - t_start, 3),
                            extra_wait_after_ready_ms=None,
                            loading_seen=False,
                            observations_inspected=inspected,
                            reason=f"wrong_selected_draft:{sel}!={exp}",
                            last_seen_seq=cursor_seq,
                        )
                    if exp and prev_draft and prev_draft != exp:
                        return RefreshWaitResult(
                            status=WaitStatus.WRONG_TARGET,
                            evidence_kind="wrong_preview_draft",
                            observation=rec,
                            target_match=None,
                            wait_ms=round(_now_ms() - t_start, 3),
                            extra_wait_after_ready_ms=None,
                            loading_seen=False,
                            observations_inspected=inspected,
                            reason=f"wrong_preview_draft:{prev_draft}!={exp}",
                            last_seen_seq=cursor_seq,
                        )
                    if prev_open is True and (not exp or prev_draft == exp):
                        if exp:
                            ev_dec_p, ev_detail_p = self._evaluate_selection_multi_evidence(
                                rec,
                                exp,
                                expected_row_1based=expected_row_1based,
                                pre_select_order=anchor_order,
                            )
                            if ev_dec_p == "wrong":
                                return RefreshWaitResult(
                                    status=WaitStatus.WRONG_TARGET,
                                    evidence_kind="preview_evidence_contradiction",
                                    observation=rec,
                                    target_match=None,
                                    wait_ms=round(_now_ms() - t_start, 3),
                                    extra_wait_after_ready_ms=None,
                                    loading_seen=False,
                                    observations_inspected=inspected,
                                    reason=ev_detail_p,
                                    last_seen_seq=cursor_seq,
                                )
                        return RefreshWaitResult(
                            status=WaitStatus.READY,
                            evidence_kind="preview_confirmed",
                            observation=rec,
                            target_match=None,
                            wait_ms=round(_now_ms() - t_start, 3),
                            extra_wait_after_ready_ms=round(max(0.0, _now_ms() - max(t_start, rec.ts_ms)), 3),
                            loading_seen=False,
                            observations_inspected=inspected,
                            reason=f"preview_opened:{prev_draft or exp or 'unknown'}",
                            last_seen_seq=cursor_seq,
                        )
                    if prev_open is True and exp and prev_draft is None:
                        ev_dec, ev_detail = self._evaluate_selection_multi_evidence(
                            rec,
                            exp,
                            expected_row_1based=expected_row_1based,
                            pre_select_order=anchor_order,
                        )
                        if ev_dec == "wrong":
                            return RefreshWaitResult(
                                status=WaitStatus.WRONG_TARGET,
                                evidence_kind="preview_evidence_contradiction",
                                observation=rec,
                                target_match=None,
                                wait_ms=round(_now_ms() - t_start, 3),
                                extra_wait_after_ready_ms=None,
                                loading_seen=False,
                                observations_inspected=inspected,
                                reason=ev_detail,
                                last_seen_seq=cursor_seq,
                            )
                        if ev_dec == "confirmed":
                            return RefreshWaitResult(
                                status=WaitStatus.READY,
                                evidence_kind="preview_confirmed_multi_evidence",
                                observation=rec,
                                target_match=None,
                                wait_ms=round(_now_ms() - t_start, 3),
                                extra_wait_after_ready_ms=round(max(0.0, _now_ms() - max(t_start, rec.ts_ms)), 3),
                                loading_seen=False,
                                observations_inspected=inspected,
                                reason=f"preview_opened:{exp}({ev_detail})",
                                last_seen_seq=cursor_seq,
                            )
                    last_reason = "awaiting_preview_confirmation"

                remaining_ms = deadline - _now_ms()
                if remaining_ms <= 0:
                    return RefreshWaitResult(
                        status=WaitStatus.TIMEOUT,
                        evidence_kind="none",
                        observation=last_obs,
                        target_match=None,
                        wait_ms=round(_now_ms() - t_start, 3),
                        extra_wait_after_ready_ms=None,
                        loading_seen=False,
                        observations_inspected=inspected,
                        reason=f"timeout:{last_reason}",
                        last_seen_seq=cursor_seq,
                    )
                self._cond.wait(timeout=remaining_ms / 1000.0)
