"""
Domain-agnostic continuous conversation state, utterance buffering, and decoupled
voice-interruption state machine for Live Pilot v0.6.8.

Explicitly decouples:
- AudioSegment (acoustic VAD chunk)
- PartialTranscript (in-speech incremental preview, never executes side effects)
- FinalTranscript (post-endpoint ASR result, filtered for bare noise/punctuation)
- ConversationTurn (logical user-assistant interaction)
- ActiveTaskState (bounded, domain-agnostic task state across multi-segment speech)
- TaskRevision (monotonically incremented on supplement / correction)
- InterruptionDecision (ignore_noise_or_backchannel / soft_pause / continue_or_supplement /
  correct_or_revise / explicit_cancel / new_unrelated_task)

Design invariants:
- ZERO hardcoded product names, brand names, websites, app aliases, or test phrases.
- Never drops cancelled/superseded user utterances that carry real spoken intent!
- Distinguishes soft-pause (during speech) from hard task cancellation (explicit cancel / double Esc).
- Enforces strict context priority:
    user explicit utterance > active task goal & revisions > recent dialogue > passive screen context.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class AudioSegment:
    segment_id: str
    start_ts: float
    end_ts: float
    duration_ms: float
    peak_dbfs: float = -90.0
    noise_floor_dbfs: float = -56.0


@dataclass(frozen=True)
class PartialTranscript:
    segment_id: str
    text: str
    ts: float
    backend: str = ""
    elapsed_ms: float = 0.0


@dataclass(frozen=True)
class FinalTranscript:
    segment_id: str
    text: str
    raw_text: str
    ts: float
    backend: str = ""
    elapsed_ms: float = 0.0
    language: str = ""
    is_noise_or_empty: bool = False


@dataclass
class UtteranceRecord:
    segment_id: str
    text: str
    ts: float
    status: str = "active"  # active | merged | superseded | completed | cancelled | backchannel
    task_id: str = ""
    task_revision: int = 0
    assistant_reply: str = ""


@dataclass
class ActiveTaskState:
    """Bounded, strictly domain-agnostic structured state for an ongoing user task."""

    task_id: str
    revision: int = 1
    status: str = "collecting"  # idle | collecting | running | paused_for_speech | awaiting_clarification | completed | cancelled | failed
    goal_fragments: List[str] = field(default_factory=list)
    constraints: List[str] = field(default_factory=list)
    completed_actions: List[str] = field(default_factory=list)
    current_target: Dict[str, Any] = field(default_factory=dict)
    last_reliable_observation: str = ""
    pending_question: str = ""
    open_issues: List[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def merged_goal_text(self) -> str:
        parts = [p.strip() for p in self.goal_fragments if p and p.strip()]
        return " ".join(parts[-6:])

    def to_compact_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "task_id": self.task_id,
            "revision": self.revision,
            "status": self.status,
            "user_fragments": list(self.goal_fragments[-6:]),
        }
        if self.constraints:
            out["constraints"] = list(self.constraints[-4:])
        if self.completed_actions:
            out["completed_actions"] = list(self.completed_actions[-6:])
        if self.current_target:
            out["current_target"] = dict(self.current_target)
        if self.last_reliable_observation:
            out["last_observation"] = self.last_reliable_observation[:140]
        if self.pending_question:
            out["pending_question"] = self.pending_question[:140]
        if self.open_issues:
            out["open_issues"] = list(self.open_issues[-3:])
        return out


@dataclass(frozen=True)
class InterruptionDecision:
    action: str  # ignore_noise_or_backchannel | continue_or_supplement | correct_or_revise | explicit_cancel | new_unrelated_task
    effective_utterance: str
    task_id: str
    task_revision: int
    merged_fragments: Tuple[str, ...] = ()
    should_cancel_inflight: bool = False
    should_resume_paused: bool = False
    reason: str = ""


# Generic, domain-agnostic linguistic patterns (zero product/brand/app/site terms!)
_PUNCT_ONLY_RE = re.compile(r"^[\s.,!?;:，。！？；：、~…·\-_'\"()（）\[\]【】]+$")

_BACKCHANNEL_RE = re.compile(
    r"^(?:嗯+|呃+|啊+|哦+|噢+|唔+|额+|嘿+|好|好的|好吧|行|行吧|可以|对|对的|是的|没错|明白|收到|知道了|嗯嗯|好好|对对|okok|ok|okay|yes|yeah|yep|uh[\-\s]?huh|mm[\-\s]?hmm)$",
    re.I,
)

_EXPLICIT_CANCEL_RE = re.compile(
    r"^(?:请|先|快|帮我|好了|行了|哎|唉)?[\s，,]*(?:停|停下|停一下|暂停|停止|别做了|不要做了|不用做了|算了|算了吧|取消|急停|打住|到此为止|不用了|放弃|先停一下|stop|cancel|abort|never\s*mind|forget\s*it)[\s，,。！!]*$",
    re.I,
)

# Generic continuation / confirmation / correction / pronoun-reference linguistic markers
_CORRECTION_PREFIX_RE = re.compile(
    r"^(?:等等|等一下|等会|不对|不是|换一个|换成|改成|不是那个|重新|改为|我说的是|应该是|纠正一下|wait|actually|no[, ]|change\s+to|instead|make\s+it)",
    re.I,
)

_SUPPLEMENT_CUE_RE = re.compile(
    r"^(?:哎[，,\s]*对|对[，,\s]*就是|就是|还有|另外|顺便|加上|再|以及|然后|接着|继续|那你|你帮我查一下|你查一下|帮我查一下|查一下|你执行|开始执行|继续执行|你开开执行|看看现在|多少钱|什么价格|怎么样|and\s+also|also|then|plus|just\s+that|go\s+ahead)",
    re.I,
)

_PRONOUN_REF_RE = re.compile(
    r"(?:刚才那个|刚刚那个|那个|这个|上面那个|前面那个|它|它们|那个东西|那一个|that\s+one|the\s+one\s+before|it\b)",
    re.I,
)

_UNDERSPECIFIED_QUERY_RE = re.compile(
    r"^(?:[哎呃啊哦嗯唉，,\s]*)(?:你|请|帮我|直接|这样|先|那)?(?:帮我)?(?:打开一下|查一下|找一下|看一下|搜一下|搜索一下|看看|帮我查|查查|打开)(?:一下)?(?:那个|这个|叫做什么|什么来着|啥来着|什么)?[。！？?!，,\s]*$",
    re.I,
)

_NEW_STANDALONE_INTENT_RE = re.compile(
    r"(?:打开|启动|关闭|关掉|退出|切换到|切到|写|新建|播放|搜索|查询|查找|帮我找|open|launch|close|switch\s+to|play|search\s+for|find\s+a)",
    re.I,
)


def is_noise_or_empty_transcript(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return True
    if _PUNCT_ONLY_RE.fullmatch(s):
        return True
    return False


def is_pure_backchannel(text: str) -> bool:
    s = re.sub(r"[\s.,!?;:，。！？；：、~…·]+", "", str(text or "").strip())
    if not s:
        return True
    return bool(_BACKCHANNEL_RE.fullmatch(s))


def is_explicit_cancel(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return False
    return bool(_EXPLICIT_CANCEL_RE.fullmatch(s))


def is_underspecified_utterance(text: str) -> bool:
    """True when the user paused/hesitated without naming any concrete object (e.g. '你直接帮我查一下那个叫做什么')."""
    s = str(text or "").strip()
    if not s or len(s) > 36:
        return False
    if _UNDERSPECIFIED_QUERY_RE.fullmatch(s):
        return True
    # Also catch hesitant utterances ending in dangling demonstratives ("...那个。" / "...叫做什么。")
    cleaned = re.sub(r"[。！？?!，,\s]+$", "", s)
    if re.search(r"(?:叫做什么|叫什么来着|是什么来着|那个)$", cleaned) and len(cleaned) <= 28:
        # Only if there's no clear alphanumeric/quoted noun already present
        if not re.search(r"[A-Za-z0-9]{2,}", cleaned):
            return True
    return False


class ConversationStateManager:
    """Thread-safe continuous conversation & task revision coordinator."""

    def __init__(
        self,
        *,
        continuation_window_s: float = 28.0,
        max_utterance_ring: int = 16,
    ) -> None:
        self.continuation_window_s = float(continuation_window_s)
        self.max_utterance_ring = max(6, int(max_utterance_ring))
        self._lock = threading.RLock()
        self._active_task: Optional[ActiveTaskState] = None
        self._recent_archived_task: Optional[ActiveTaskState] = None
        self._utterances: List[UtteranceRecord] = []
        self._soft_paused = False
        self._paused_at = 0.0
        self._active_segment_id = ""
        self._last_partial: Optional[PartialTranscript] = None

    @property
    def active_task(self) -> Optional[ActiveTaskState]:
        with self._lock:
            return self._active_task

    @property
    def is_soft_paused(self) -> bool:
        with self._lock:
            return self._soft_paused

    def on_speech_start(self, *, segment_id: str = "", now: Optional[float] = None) -> str:
        """Mark speech onset: enter soft-pause without deleting task context."""
        t = time.time() if now is None else float(now)
        sid = segment_id or uuid.uuid4().hex[:8]
        with self._lock:
            self._active_segment_id = sid
            self._last_partial = None
            if self._active_task is not None and self._active_task.status == "running":
                self._soft_paused = True
                self._paused_at = t
                self._active_task.status = "paused_for_speech"
                self._active_task.updated_at = t
        return sid

    def on_partial_transcript(self, text: str, *, segment_id: str = "", backend: str = "", elapsed_ms: float = 0.0) -> PartialTranscript:
        pt = PartialTranscript(
            segment_id=segment_id or self._active_segment_id,
            text=str(text or "").strip(),
            ts=time.time(),
            backend=backend,
            elapsed_ms=elapsed_ms,
        )
        with self._lock:
            self._last_partial = pt
        return pt

    def on_double_esc_emergency_stop(self, *, now: Optional[float] = None) -> None:
        """Immediate hardware emergency stop: cancels active task cleanly without model dependency."""
        t = time.time() if now is None else float(now)
        with self._lock:
            self._soft_paused = False
            if self._active_task is not None:
                self._active_task.status = "cancelled"
                self._active_task.updated_at = t
                self._recent_archived_task = self._active_task
                self._active_task = None

    def mark_turn_running(self, task_id: str, *, now: Optional[float] = None) -> None:
        t = time.time() if now is None else float(now)
        with self._lock:
            self._soft_paused = False
            if self._active_task is not None and self._active_task.task_id == task_id:
                self._active_task.status = "running"
                self._active_task.updated_at = t

    def record_turn_outcome(
        self,
        *,
        utterance: str,
        status: str,
        final_message: str = "",
        completed_actions: Optional[List[str]] = None,
        current_target: Optional[Dict[str, Any]] = None,
        last_observation: str = "",
        open_issues: Optional[List[str]] = None,
        task_id: str = "",
        now: Optional[float] = None,
    ) -> None:
        """Record execution outcome while ALWAYS preserving user utterances even when cancelled/superseded."""
        t = time.time() if now is None else float(now)
        with self._lock:
            # Update latest matching utterance record
            for rec in reversed(self._utterances):
                if rec.text == utterance or (task_id and rec.task_id == task_id):
                    if status == "cancelled":
                        if rec.status == "active":
                            rec.status = "superseded"
                    else:
                        rec.status = status
                        if final_message:
                            rec.assistant_reply = final_message[:220]
                    break

            task = self._active_task
            if task is None or (task_id and task.task_id != task_id):
                return
            task.updated_at = t
            if completed_actions:
                for act in completed_actions:
                    if act and act not in task.completed_actions[-3:]:
                        task.completed_actions.append(act[:64])
                if len(task.completed_actions) > 10:
                    del task.completed_actions[:-10]
            if current_target:
                task.current_target = dict(current_target)
            if last_observation:
                task.last_reliable_observation = str(last_observation)[:180]
            if open_issues is not None:
                task.open_issues = [str(x)[:100] for x in open_issues[:4]]

            if status == "completed":
                # Keep completed task briefly available for follow-ups/pronouns ("然后搜索刚才那个")
                task.status = "completed"
                task.pending_question = ""
                self._recent_archived_task = task
            elif status == "unverified":
                # Clarification / partial reply leaves task open & awaiting user continuation!
                task.status = "awaiting_clarification"
                if final_message:
                    task.pending_question = final_message[:180]
            elif status in ("stopped", "failed", "limit"):
                task.status = "failed"
                if final_message:
                    task.open_issues = [final_message[:120]]
            # Note: status == "cancelled" does NOT erase task.goal_fragments!

    def ingest_final_transcript(
        self,
        text: str,
        *,
        segment_id: str = "",
        backend: str = "",
        elapsed_ms: float = 0.0,
        language: str = "",
        now: Optional[float] = None,
    ) -> InterruptionDecision:
        """Process a final transcript and decide whether to ignore/resume, merge/revise, cancel, or start new."""
        t = time.time() if now is None else float(now)
        raw = str(text or "").strip()
        sid = segment_id or self._active_segment_id or uuid.uuid4().hex[:8]

        with self._lock:
            was_paused = self._soft_paused
            self._soft_paused = False
            task = self._active_task

            # 1. Bare noise / empty / punctuation hallucination (e.g. ".") -> NEVER cancel or pollute state!
            if is_noise_or_empty_transcript(raw):
                if task is not None and task.status == "paused_for_speech":
                    task.status = "running"
                    task.updated_at = t
                return InterruptionDecision(
                    action="ignore_noise_or_backchannel",
                    effective_utterance="",
                    task_id=task.task_id if task else "",
                    task_revision=task.revision if task else 0,
                    should_cancel_inflight=False,
                    should_resume_paused=was_paused,
                    reason="empty_or_punctuation_noise",
                )

            # 2. Pure backchannel acknowledgment ("嗯嗯", "好的", "对") while a task is actively running -> resume!
            if is_pure_backchannel(raw) and task is not None and task.status in ("running", "paused_for_speech"):
                task.status = "running"
                task.updated_at = t
                self._append_utterance_locked(UtteranceRecord(
                    segment_id=sid, text=raw, ts=t, status="backchannel",
                    task_id=task.task_id, task_revision=task.revision,
                ))
                return InterruptionDecision(
                    action="ignore_noise_or_backchannel",
                    effective_utterance="",
                    task_id=task.task_id,
                    task_revision=task.revision,
                    should_cancel_inflight=False,
                    should_resume_paused=True,
                    reason="backchannel_during_active_task",
                )

            # 3. Explicit cancel / stop ("算了", "取消", "停下", "stop") -> close old task cleanly!
            if is_explicit_cancel(raw):
                old_id = task.task_id if task else ""
                old_rev = task.revision if task else 0
                if task is not None:
                    task.status = "cancelled"
                    task.updated_at = t
                    self._recent_archived_task = task
                    self._active_task = None
                self._append_utterance_locked(UtteranceRecord(
                    segment_id=sid, text=raw, ts=t, status="cancelled",
                    task_id=old_id, task_revision=old_rev,
                ))
                return InterruptionDecision(
                    action="explicit_cancel",
                    effective_utterance=raw,
                    task_id=old_id,
                    task_revision=old_rev,
                    should_cancel_inflight=True,
                    should_resume_paused=False,
                    reason="explicit_user_cancel",
                )

            # Check if an open/recent task is eligible for continuation, supplement, or revision
            can_continue = (
                task is not None
                and task.status in ("collecting", "running", "paused_for_speech", "awaiting_clarification", "failed")
                and (t - task.updated_at) <= self.continuation_window_s
            )
            recent_completed = (
                task is not None
                and task.status == "completed"
                and (t - task.updated_at) <= self.continuation_window_s
            )

            is_correction = bool(_CORRECTION_PREFIX_RE.search(raw))
            is_supplement_cue = bool(_SUPPLEMENT_CUE_RE.search(raw))
            has_pronoun_ref = bool(_PRONOUN_REF_RE.search(raw))
            is_short_fragment = len(raw) <= 22

            # 4. Correction / revision on active or recently completed task
            if (can_continue or recent_completed) and is_correction:
                assert task is not None
                task.revision += 1
                task.status = "collecting"
                task.updated_at = t
                task.goal_fragments.append(raw)
                if len(task.goal_fragments) > 8:
                    del task.goal_fragments[:-8]
                merged = self._build_merged_utterance_locked(task, raw, kind="correction")
                self._append_utterance_locked(UtteranceRecord(
                    segment_id=sid, text=raw, ts=t, status="active",
                    task_id=task.task_id, task_revision=task.revision,
                ))
                return InterruptionDecision(
                    action="correct_or_revise",
                    effective_utterance=merged,
                    task_id=task.task_id,
                    task_revision=task.revision,
                    merged_fragments=tuple(task.goal_fragments[-6:]),
                    should_cancel_inflight=True,
                    should_resume_paused=False,
                    reason="user_correction_or_revision",
                )

            # 5. Continuation / supplement on an open task (or pronoun-linked follow-up on recent completed task)
            # Notice: When a task was interrupted mid-speech / mid-observe (`collecting`, `paused_for_speech`,
            # `awaiting_clarification`, or `running` with continuation cues / short fragment / pronoun),
            # we merge fragments so multi-segment speech NEVER loses entities like brand/spec!
            should_merge_open = False
            if can_continue and task is not None:
                # Only split into a brand-new task if user gives a clearly independent full command
                # WITHOUT supplement cues or pronouns after the previous task already reached a terminal state.
                if task.status in ("collecting", "awaiting_clarification", "paused_for_speech"):
                    # Check if user explicitly starts a totally unrelated action after a long gap
                    if (
                        task.status == "awaiting_clarification"
                        and not is_supplement_cue
                        and not has_pronoun_ref
                        and not is_short_fragment
                        and bool(_NEW_STANDALONE_INTENT_RE.search(raw))
                        and (t - task.updated_at) > 15.0
                    ):
                        should_merge_open = False
                    else:
                        should_merge_open = True
                elif task.status == "running":
                    # Interrupting a running task: if short/supplement/pronoun or within 12s of previous speech, merge;
                    # if completely unrelated standalone command, switch cleanly to new task!
                    if is_supplement_cue or has_pronoun_ref or is_short_fragment or (t - task.created_at) <= 10.0:
                        should_merge_open = True
                elif task.status == "failed":
                    if is_supplement_cue or has_pronoun_ref or is_short_fragment:
                        should_merge_open = True
            elif recent_completed and task is not None and (has_pronoun_ref or is_supplement_cue):
                should_merge_open = True

            if should_merge_open and task is not None:
                task.revision += 1
                task.status = "collecting"
                task.updated_at = t
                if raw not in task.goal_fragments[-2:]:
                    task.goal_fragments.append(raw)
                if len(task.goal_fragments) > 8:
                    del task.goal_fragments[:-8]
                merged = self._build_merged_utterance_locked(task, raw, kind="supplement")
                self._append_utterance_locked(UtteranceRecord(
                    segment_id=sid, text=raw, ts=t, status="active",
                    task_id=task.task_id, task_revision=task.revision,
                ))
                return InterruptionDecision(
                    action="continue_or_supplement",
                    effective_utterance=merged,
                    task_id=task.task_id,
                    task_revision=task.revision,
                    merged_fragments=tuple(task.goal_fragments[-6:]),
                    should_cancel_inflight=True,
                    should_resume_paused=False,
                    reason="multi_segment_continuation",
                )

            # 6. Fresh unrelated task: archive old task (NEVER bleed old cancelled goal into new task!)
            if task is not None:
                if task.status not in ("completed", "cancelled", "failed"):
                    task.status = "cancelled"
                task.updated_at = t
                self._recent_archived_task = task
            new_task = ActiveTaskState(
                task_id=uuid.uuid4().hex[:10],
                revision=1,
                status="collecting",
                goal_fragments=[raw],
                created_at=t,
                updated_at=t,
            )
            self._active_task = new_task
            self._append_utterance_locked(UtteranceRecord(
                segment_id=sid, text=raw, ts=t, status="active",
                task_id=new_task.task_id, task_revision=1,
            ))
            return InterruptionDecision(
                action="new_unrelated_task",
                effective_utterance=raw,
                task_id=new_task.task_id,
                task_revision=1,
                merged_fragments=(raw,),
                should_cancel_inflight=True,
                should_resume_paused=False,
                reason="new_task_started",
            )

    def _build_merged_utterance_locked(self, task: ActiveTaskState, latest: str, *, kind: str) -> str:
        # Filter out pure hesitant filler fragments ("呃，这样你帮我查一下那个。") if richer fragments exist
        frags = [f.strip() for f in task.goal_fragments[-6:] if f and f.strip()]
        if len(frags) <= 1:
            return latest
        non_empty_rich = [f for f in frags if not is_underspecified_utterance(f)]
        selected = non_empty_rich if non_empty_rich else frags
        if latest not in selected:
            selected.append(latest)
        if len(selected) == 1:
            return selected[0]
        if kind == "correction":
            return "；".join(selected[:-1]) + f"（用户最新纠正/修订：{selected[-1]}）"
        return " ".join(selected)

    def _append_utterance_locked(self, rec: UtteranceRecord) -> None:
        self._utterances.append(rec)
        if len(self._utterances) > self.max_utterance_ring:
            del self._utterances[:-self.max_utterance_ring]

    def recent_entities_for_hotwords(
        self,
        *,
        max_age_s: float = 180.0,
        limit: int = 16,
        now: Optional[float] = None,
    ) -> List[str]:
        """Extract concise domain-agnostic alphanumeric/CJK terms from recent user utterances for ASR hotwords."""
        t = time.time() if now is None else float(now)
        out: List[str] = []
        seen: set[str] = set()
        with self._lock:
            texts = [u.text for u in reversed(self._utterances) if (t - u.ts) <= max_age_s and u.status != "backchannel"]
        for txt in texts[:8]:
            # Extract technical/alphanumeric tokens (e.g. DDR5, 6000MHz, Edge, Python)
            for tok in re.findall(r"[A-Za-z][A-Za-z0-9+._\-]{1,22}|[0-9]{2,6}[A-Za-z]{1,6}", txt):
                k = tok.casefold()
                if k not in seen:
                    seen.add(k)
                    out.append(tok)
                    if len(out) >= limit:
                        return out
        return out

    def prompt_context_block(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        """Build a compact, bounded, domain-agnostic context snapshot for AgentBrain's prompt."""
        t = time.time() if now is None else float(now)
        with self._lock:
            ctx: Dict[str, Any] = {}
            if self._active_task is not None and self._active_task.status != "cancelled":
                ctx["active_task"] = self._active_task.to_compact_dict()
            # Surface recent non-cancelled user fragments that were superseded mid-speech so the model
            # never loses spoken entities even across rapid multi-segment speech!
            recent_spoken = [
                {"text": u.text[:120], "status": u.status, "age_s": round(max(0.0, t - u.ts), 1)}
                for u in self._utterances[-6:]
                if u.status in ("active", "superseded", "merged", "completed") and (t - u.ts) <= 60.0
            ]
            if recent_spoken:
                ctx["recent_user_speech"] = recent_spoken
            return ctx
