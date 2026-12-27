"""CLI analyzer & before/after benchmark comparer for Live Pilot JSONL session logs."""

from __future__ import annotations

import argparse
import collections
import json
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_DIR = Path.home() / ".live_pilot" / "logs"


def load_events_from_path(path: Path, date_filter: str = "") -> List[Dict[str, Any]]:
    if path.is_file():
        files = [path]
    elif path.is_dir():
        pattern = f"live-pilot-{date_filter}*.jsonl" if date_filter else "live-pilot-*.jsonl"
        files = sorted(path.glob(pattern))
    else:
        return []
    events: List[Dict[str, Any]] = []
    for p in files:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except Exception:
                continue
    return events


def summarize_events(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    turns_in: Dict[str, Dict[str, Any]] = {}
    turns_end: Dict[str, Dict[str, Any]] = {}
    turn_order: List[str] = []
    turn_key_seen: set[str] = set()
    turn_llm_ms: Dict[str, float] = collections.defaultdict(float)
    turn_model_calls: Dict[str, int] = collections.defaultdict(int)
    turn_reused_conn: Dict[str, int] = collections.defaultdict(int)
    turn_obs_ms: Dict[str, float] = collections.defaultdict(float)
    turn_obs_llm_ms: Dict[str, float] = collections.defaultdict(float)
    turn_wfc_llm_ms: Dict[str, float] = collections.defaultdict(float)
    turn_wfc_exec_ms: Dict[str, float] = collections.defaultdict(float)
    turn_auto_obs_ms: Dict[str, float] = collections.defaultdict(float)
    turn_inline_wait_ms: Dict[str, float] = collections.defaultdict(float)
    turn_prompt_tokens: Dict[str, List[int]] = collections.defaultdict(list)
    turn_cached_tokens: Dict[str, int] = collections.defaultdict(int)
    step_tools_by_turn_step: Dict[tuple[str, int], List[str]] = collections.defaultdict(list)
    # Deduplicate model_call strictly by (session_id, turn_id, request_id) with legacy fallback
    model_calls_by_key: Dict[tuple[str, ...], Dict[str, Any]] = {}
    seen_tool_keys: set[tuple[str, str, str]] = set()
    total_atomic_actions = 0
    turn_verifications: Dict[str, bool] = {}
    planned_tools_total = 0
    skipped_events_count = 0
    intercepted_count = 0
    recovery_events_count = 0
    wfc_count = 0
    wfc_exec_ms = 0.0
    inline_wait_total_ms = 0.0
    init_obs_ms = 0.0
    ocr_parallel_ms = 0.0
    keep_alive_reused = 0
    unique_llm_calls = 0

    tool_stats: Dict[str, Dict[str, Any]] = collections.defaultdict(
        lambda: {"calls": 0, "ok": 0, "ms": 0.0, "errors": collections.Counter()}
    )
    vm_total = vm_restored = vm_yielded = 0
    stop_count = 0
    auto_obs_count = 0
    auto_obs_ms_total = 0.0
    ocr_cache_hits = 0
    ocr_total = 0
    input_nack_count = 0
    status_cnt: collections.Counter[str] = collections.Counter()
    reason_cnt: collections.Counter[str] = collections.Counter()

    # Determine whether turn_id ever collides across distinct session_ids so single-session
    # callers keep plain `turn_id` keys while cross-session merges never overwrite each other.
    tids_to_sessions: Dict[str, set[str]] = collections.defaultdict(set)
    for ev in events:
        if not isinstance(ev, dict):
            continue
        _tid = str(ev.get("turn_id") or "")
        if _tid:
            tids_to_sessions[_tid].add(str(ev.get("session_id") or ""))
    colliding_tids = {t for t, sids in tids_to_sessions.items() if len(sids) > 1}

    def _turn_key(ev: Dict[str, Any]) -> str:
        _sid = str(ev.get("session_id") or "")
        _tid = str(ev.get("turn_id") or "")
        if _tid in colliding_tids:
            return f"{_sid}:{_tid}"
        return _tid

    def _ensure_turn_order(tk: str) -> None:
        if tk and tk not in turn_key_seen:
            turn_key_seen.add(tk)
            turn_order.append(tk)

    for ev in events:
        if not isinstance(ev, dict):
            continue
        kind = ev.get("event")
        sid = str(ev.get("session_id") or "")
        raw_tid = str(ev.get("turn_id") or "")
        tid = _turn_key(ev)
        data = ev.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        if kind == "user_input":
            _ensure_turn_order(tid)
            turns_in[tid] = {"ts": ev.get("ts"), "session_id": sid, "turn_id": raw_tid, **data}
        elif kind == "turn_end":
            _ensure_turn_order(tid)
            is_dup_turn_end = tid in turns_end
            turns_end[tid] = {"ts": ev.get("ts"), "session_id": sid, "turn_id": raw_tid, **data}
            if not is_dup_turn_end:
                status_cnt[str(data.get("status") or "unknown")] += 1
                reason_cnt[str(data.get("termination_reason") or "")] += 1
            if "verified_success" in data:
                turn_verifications[tid] = bool(data.get("verified_success"))
            elif "evidence_verified" in data:
                turn_verifications[tid] = bool(data.get("evidence_verified"))
        elif kind == "turn_verify":
            _ensure_turn_order(tid)
            turn_verifications[tid] = bool(data.get("verified_success") or data.get("passed"))
        elif kind == "model_call":
            _ensure_turn_order(tid)
            req_id = str(data.get("request_id") or "").strip()
            step_num = int(data.get("step") or 0)
            if req_id:
                mc_key: tuple[str, ...] = (sid, raw_tid, req_id)
            else:
                # Legacy logs without request_id: include (session_id, turn_id, step, ts)
                mc_key = (sid, raw_tid, f"__legacy_step_{step_num}", str(ev.get("ts") or ""))
            llm_ms = float(data.get("llm_ms") or 0.0)
            pt = int(data.get("prompt_tokens") or 0)
            ct = int(data.get("cached_tokens") or 0)
            t_names = [str(x) for x in (data.get("tool_names") or []) if x]
            t_cnt = int(data.get("tool_calls_count") or len(t_names))
            reused = bool(data.get("reused_conn"))
            attempt = int(data.get("attempt") or 1)
            prev = model_calls_by_key.get(mc_key)
            if prev is None:
                model_calls_by_key[mc_key] = {
                    "tid": tid,
                    "step": step_num,
                    "llm_ms": llm_ms,
                    "prompt_tokens": pt,
                    "cached_tokens": ct,
                    "tool_calls_count": t_cnt,
                    "tool_names": t_names,
                    "reused_conn": reused,
                    "attempt": attempt,
                }
            else:
                # Same (session_id, turn_id, request_id) re-emitted (duplicate or retry echo):
                # keep single record, filling missing fields if the newer attempt carries richer data.
                if prev["llm_ms"] <= 0.0 and llm_ms > 0.0:
                    prev["llm_ms"] = llm_ms
                if prev["prompt_tokens"] <= 0 and pt > 0:
                    prev["prompt_tokens"] = pt
                if ct > prev.get("cached_tokens", 0):
                    prev["cached_tokens"] = ct
                if not prev["tool_names"] and t_names:
                    prev["tool_names"] = t_names
                if prev["tool_calls_count"] <= 0 and t_cnt > 0:
                    prev["tool_calls_count"] = t_cnt
                if not prev["reused_conn"] and reused:
                    prev["reused_conn"] = reused
                if attempt > prev["attempt"]:
                    prev["attempt"] = attempt
        elif kind == "tool_skipped":
            _ensure_turn_order(tid)
            skipped_events_count += 1
        elif kind == "initial_observe":
            _ensure_turn_order(tid)
            init_obs_ms += float(data.get("elapsed_ms") or 0.0)
            ocr_parallel_ms += float(data.get("ocr_ms") or 0.0)
        elif kind == "tool_call":
            _ensure_turn_order(tid)
            cmd_id = str(data.get("command_id") or "").strip()
            if cmd_id:
                tc_dedup_key = (sid, raw_tid, cmd_id)
                if tc_dedup_key in seen_tool_keys:
                    continue
                seen_tool_keys.add(tc_dedup_key)
            name = str(data.get("tool") or "?")
            step = int(data.get("step") or 0)
            st_code = str(data.get("status") or "")
            step_tools_by_turn_step[(tid, step)].append(name)
            st = tool_stats[name]
            st["calls"] += 1
            total_atomic_actions += int(data.get("atomic_actions_count") or 1)
            if data.get("ok"):
                st["ok"] += 1
            else:
                st["errors"][str(st_code or data.get("error") or "err")[:40]] += 1
            if st_code == "input_nack":
                input_nack_count += 1
            if st_code == "intercepted_for_recovery":
                intercepted_count += 1
                recovery_events_count += 1
            elif st_code in ("skipped_no_new_evidence", "loop_prevented"):
                intercepted_count += 1
            ems = float(data.get("exec_ms") or 0.0)
            st["ms"] += ems
            if name == "wait_for_change":
                wfc_count += 1
                wfc_exec_ms += ems
                turn_wfc_exec_ms[tid] += ems
            if name == "observe_screen":
                turn_obs_ms[tid] += ems
                ocr_total += 1
                if data.get("ocr_cache_hit"):
                    ocr_cache_hits += 1
        elif kind == "auto_observe":
            _ensure_turn_order(tid)
            auto_obs_count += 1
            ams = float(data.get("elapsed_ms") or 0.0)
            iwms = float(data.get("inline_waited_ms") or 0.0)
            auto_obs_ms_total += ams
            inline_wait_total_ms += iwms
            ocr_parallel_ms += float(data.get("ocr_ms") or 0.0)
            turn_auto_obs_ms[tid] += ams
            turn_inline_wait_ms[tid] += iwms
        elif kind == "visual_mouse":
            vm_total += 1
            if data.get("restored"):
                vm_restored += 1
            if data.get("yielded"):
                vm_yielded += 1
        elif kind == "emergency_stop":
            stop_count += 1

    # Aggregate deduplicated model calls AFTER scanning all events so out-of-order logs
    # produce identical per-turn and batch totals.
    total_llm_ms = 0.0
    total_obs_llm_ms = 0.0
    total_wfc_llm_ms = 0.0
    for mc in model_calls_by_key.values():
        tk = mc["tid"]
        lms = mc["llm_ms"]
        unique_llm_calls += 1
        turn_model_calls[tk] += 1
        turn_llm_ms[tk] += lms
        total_llm_ms += lms
        if mc["prompt_tokens"] > 0:
            turn_prompt_tokens[tk].append(mc["prompt_tokens"])
        if mc.get("cached_tokens", 0) > 0:
            turn_cached_tokens[tk] += int(mc["cached_tokens"])
        planned_tools_total += mc["tool_calls_count"]
        if mc["reused_conn"]:
            keep_alive_reused += 1
            turn_reused_conn[tk] += 1
        tnames = mc["tool_names"] or step_tools_by_turn_step.get((tk, mc["step"]), [])
        if tnames and all(n == "observe_screen" for n in tnames):
            total_obs_llm_ms += lms
            turn_obs_llm_ms[tk] += lms
        if tnames and all(n == "wait_for_change" for n in tnames):
            total_wfc_llm_ms += lms
            turn_wfc_llm_ms[tk] += lms

    total_tool_calls = sum(st["calls"] for st in tool_stats.values())
    total_delivered = max(0, total_tool_calls - input_nack_count - intercepted_count)
    total_model_calls = unique_llm_calls
    completed_llm_ms = sum(turn_llm_ms.get(tk, 0.0) for tk in turns_end)
    obs_calls = tool_stats["observe_screen"]["calls"] if "observe_screen" in tool_stats else 0
    obs_ratio = (obs_calls * 100.0 / total_tool_calls) if total_tool_calls else 0.0

    completed_ms = [float(te.get("elapsed_ms") or 0.0) for te in turns_end.values() if te.get("status") == "completed"]
    completed_steps = [int(te.get("steps_count") or 0) for te in turns_end.values() if te.get("status") == "completed"]
    verified_passed_turns = sum(1 for tk, v in turn_verifications.items() if v and tk in turns_end)
    unverified_completed_turns = sum(
        1 for tk, te in turns_end.items() if te.get("status") == "completed" and not turn_verifications.get(tk, False)
    )
    first_action_list = [float(te.get("first_action_ms") or 0.0) for te in turns_end.values() if float(te.get("first_action_ms") or 0.0) > 0]
    all_turn_ms = sum(float(te.get("elapsed_ms") or 0.0) for te in turns_end.values())
    peak_pts = [max(v) for v in turn_prompt_tokens.values() if v]
    first_pts = [v[0] for v in turn_prompt_tokens.values() if v]
    total_prompt_tokens = sum(sum(v) for v in turn_prompt_tokens.values())
    total_cached_tokens = sum(turn_cached_tokens.values())
    prompt_cache_hit_pct = round((total_cached_tokens * 100.0 / total_prompt_tokens), 1) if total_prompt_tokens else 0.0
    hwnd_changes = sum(1 for ev in events if isinstance(ev, dict) and ev.get("event") == "auto_observe" and (ev.get("data") or {}).get("hwnd_changed"))
    title_changes = sum(1 for ev in events if isinstance(ev, dict) and ev.get("event") == "auto_observe" and (ev.get("data") or {}).get("title_changed"))
    focus_changes = sum(1 for ev in events if isinstance(ev, dict) and ev.get("event") == "auto_observe" and (ev.get("data") or {}).get("focus_changed"))

    per_turn_summary: Dict[str, Dict[str, Any]] = {}
    for tk in turn_order:
        pts_t = turn_prompt_tokens.get(tk, [])
        te_t = turns_end.get(tk, {})
        per_turn_summary[tk] = {
            "status": str(te_t.get("status") or "running"),
            "verified_success": turn_verifications.get(tk),
            "model_calls": int(turn_model_calls.get(tk, 0)),
            "llm_ms": round(turn_llm_ms.get(tk, 0.0), 1),
            "prompt_tokens": sum(pts_t),
            "cached_tokens": int(turn_cached_tokens.get(tk, 0)),
            "reused_conn": int(turn_reused_conn.get(tk, 0)),
            "obs_llm_ms": round(turn_obs_llm_ms.get(tk, 0.0), 1),
            "wfc_llm_ms": round(turn_wfc_llm_ms.get(tk, 0.0), 1),
            "wfc_exec_ms": round(turn_wfc_exec_ms.get(tk, 0.0), 1),
            "inline_wait_ms": round(turn_inline_wait_ms.get(tk, 0.0), 1),
            "auto_obs_ms": round(turn_auto_obs_ms.get(tk, 0.0), 1),
        }

    return {
        "total_events": len(events),
        "total_turns": len(turns_end),
        "completed_turns": status_cnt.get("completed", 0),
        "verified_passed_turns": verified_passed_turns,
        "unverified_completed_turns": unverified_completed_turns,
        "stop_count": stop_count,
        "status_cnt": dict(status_cnt),
        "reason_top5": reason_cnt.most_common(5),
        "total_model_calls": total_model_calls,
        "planned_tools_total": planned_tools_total,
        "total_tool_calls": total_tool_calls,
        "delivered_tools": total_delivered,
        "total_atomic_actions": total_atomic_actions,
        "skipped_events": skipped_events_count,
        "intercepted_clicks": intercepted_count,
        "recovery_attempts": recovery_events_count,
        "wfc_count": wfc_count,
        "wfc_exec_ms": round(wfc_exec_ms, 1),
        "wfc_llm_ms": round(total_wfc_llm_ms, 1),
        "inline_wait_total_ms": round(inline_wait_total_ms, 1),
        "init_obs_ms": round(init_obs_ms, 1),
        "ocr_parallel_ms": round(ocr_parallel_ms, 1),
        "keep_alive_reused": keep_alive_reused,
        "observe_calls": obs_calls,
        "observe_ratio_pct": round(obs_ratio, 1),
        "observe_avg_ms": round(tool_stats["observe_screen"]["ms"] / obs_calls, 1) if obs_calls else 0.0,
        "ocr_cache_hits": ocr_cache_hits,
        "ocr_cache_hit_pct": round((ocr_cache_hits * 100.0 / ocr_total), 1) if ocr_total else 0.0,
        "auto_observe_count": auto_obs_count,
        "auto_observe_avg_ms": round(auto_obs_ms_total / auto_obs_count, 1) if auto_obs_count else 0.0,
        "auto_observe_total_ms": round(auto_obs_ms_total, 1),
        "input_nack_count": input_nack_count,
        "hwnd_changes": hwnd_changes,
        "title_changes": title_changes,
        "focus_changes": focus_changes,
        "total_turn_ms": round(all_turn_ms, 1),
        "total_llm_ms": round(total_llm_ms, 1),
        "completed_llm_ms": round(completed_llm_ms, 1),
        "llm_share_pct": round((completed_llm_ms * 100.0 / all_turn_ms), 1) if all_turn_ms else 0.0,
        "obs_llm_ms": round(total_obs_llm_ms, 1),
        "wfc_exec_ms": round(wfc_exec_ms, 1),
        "wfc_llm_ms": round(total_wfc_llm_ms, 1),
        "init_obs_ms": round(init_obs_ms, 1),
        "inline_wait_total_ms": round(inline_wait_total_ms, 1),
        "ocr_parallel_ms": round(ocr_parallel_ms, 1),
        "keep_alive_reused": keep_alive_reused,
        "verified_passed_turns": verified_passed_turns,
        "p50_completed_ms": round(statistics.median(completed_ms), 1) if completed_ms else 0.0,
        "avg_completed_steps": round(statistics.mean(completed_steps), 2) if completed_steps else 0.0,
        "avg_first_action_ms": round(statistics.mean(first_action_list), 1) if first_action_list else 0.0,
        "avg_first_prompt_tokens": round(statistics.mean(first_pts), 1) if first_pts else 0.0,
        "max_prompt_tokens": max(peak_pts) if peak_pts else 0,
        "total_prompt_tokens": total_prompt_tokens,
        "total_cached_tokens": total_cached_tokens,
        "prompt_cache_hit_pct": prompt_cache_hit_pct,
        "vm_total": vm_total,
        "vm_restored": vm_restored,
        "vm_yielded": vm_yielded,
        "tool_stats": tool_stats,
        "turns_in": turns_in,
        "turns_end": turns_end,
        "turn_order": turn_order,
        "turn_llm_ms": turn_llm_ms,
        "turn_obs_ms": turn_obs_ms,
        "turn_obs_llm_ms": turn_obs_llm_ms,
        "turn_wfc_llm_ms": turn_wfc_llm_ms,
        "turn_wfc_exec_ms": turn_wfc_exec_ms,
        "turn_auto_obs_ms": turn_auto_obs_ms,
        "turn_inline_wait_ms": turn_inline_wait_ms,
        "turn_prompt_tokens": turn_prompt_tokens,
        "per_turn": per_turn_summary,
    }


def print_single_report(s: Dict[str, Any], label: str, recent: int, turn_filter: str = "") -> None:
    print(f"=== Live Pilot 日志分析 ({label}) ===")
    print(
        f"总事件: {s['total_events']} | 总轮次: {s['total_turns']} | 急停: {s['stop_count']} | "
        f"LLM 耗时占比: {s['llm_share_pct']}% ({s['total_llm_ms']/1000:.2f}s / {s['total_turn_ms']/1000:.2f}s)"
    )
    print(
        f"显式 observe_screen: {s['observe_calls']}/{s['total_tool_calls']} ({s['observe_ratio_pct']}%, 均耗 {s['observe_avg_ms']}ms, "
        f"触发 LLM {s['obs_llm_ms']/1000:.2f}s) | OCR 缓存命中: {s['ocr_cache_hits']} ({s['ocr_cache_hit_pct']}%)"
    )
    print(
        f"自动回传 auto_observe: {s['auto_observe_count']} 次 (均耗 {s['auto_observe_avg_ms']}ms, 累计含重叠 {s['auto_observe_total_ms']/1000:.2f}s, "
        f"其中 inline_wait {s['inline_wait_total_ms']/1000:.2f}s, 并行 OCR {s['ocr_parallel_ms']/1000:.2f}s) | "
        f"wait_for_change: exec {s['wfc_exec_ms']/1000:.2f}s / 配对 LLM {s['wfc_llm_ms']/1000:.2f}s | "
        f"首帧 init_obs {s['init_obs_ms']/1000:.2f}s | keep_alive 复用 {s['keep_alive_reused']}/{s['total_model_calls']} | "
        f"过期拦截 input_nack: {s['input_nack_count']} 次 | "
        f"已核验完成: {s['verified_passed_turns']}/{s['total_turns']} | "
        f"上下文变更: hwnd={s['hwnd_changes']} title={s['title_changes']} focus={s['focus_changes']}"
    )
    print(
        f"请求/工具/底层动作: {s['total_model_calls']} / {s['total_tool_calls']} / {s['total_atomic_actions']} | "
        f"首动作均耗: {s['avg_first_action_ms']}ms | "
        f"Prompt Tokens: 首轮均 {s['avg_first_prompt_tokens']} / 峰值 {s['max_prompt_tokens']} / 累计 {s['total_prompt_tokens']} | "
        f"KV缓存命中: {s['total_cached_tokens']} ({s['prompt_cache_hit_pct']}%)"
    )
    if s["status_cnt"]:
        print("轮次状态:", s["status_cnt"])
    if s["reason_top5"]:
        print("结束原因 Top5:", s["reason_top5"])
    if s["vm_total"]:
        print(f"视觉鼠标: {s['vm_total']} 次 | 锚点归位: {s['vm_restored']} | 用户让位: {s['vm_yielded']}")

    if turn_filter:
        tid = turn_filter
        ui = s["turns_in"].get(tid, {})
        te = s["turns_end"].get(tid, {})
        pts = s["turn_prompt_tokens"].get(tid, [])
        print(f"\n--- 单轮拆解 turn_id={tid} ---")
        print(f"指令 ({ui.get('source','?')}): {ui.get('utterance','')}")
        print(
            f"状态: {te.get('status')} ({te.get('termination_reason')}) | 步数: {te.get('steps_count')} | "
            f"总耗时: {float(te.get('elapsed_ms') or 0)/1000:.2f}s"
        )
        print(
            f"  模型累计: {s['turn_llm_ms'].get(tid,0)/1000:.2f}s (其中请求 observe_screen: {s['turn_obs_llm_ms'].get(tid,0)/1000:.2f}s) | "
            f"显式观察执行: {s['turn_obs_ms'].get(tid,0)/1000:.2f}s | 自动回传执行: {s['turn_auto_obs_ms'].get(tid,0)/1000:.2f}s"
        )
        if pts:
            print(f"  Prompt Tokens: 首轮 {pts[0]} -> 末轮 {pts[-1]} (峰值 {max(pts)}, 共 {len(pts)} 次 LLM 请求)")
        return

    if s["tool_stats"]:
        print("\n--- 工具调用统计 ---")
        for name, st in sorted(s["tool_stats"].items(), key=lambda kv: -kv[1]["calls"]):
            calls = st["calls"]
            rate = (st["ok"] * 100.0 / calls) if calls else 0.0
            avg_ms = (st["ms"] / calls) if calls else 0.0
            err_top = f" | fail={st['errors'].most_common(2)}" if st["errors"] else ""
            print(f"  {name:<20} {calls:4d} 次 | 成功 {rate:5.1f}% | 均耗 {avg_ms:6.1f} ms{err_top}")

    print(f"\n--- 最近 {min(recent, len(s['turn_order']))} 条指令 ---")
    for tid in s["turn_order"][-recent:]:
        ui = s["turns_in"].get(tid, {})
        te = s["turns_end"].get(tid, {})
        pts = s["turn_prompt_tokens"].get(tid, [])
        pt_str = f", pt={pts[0]}->{pts[-1]}" if pts else ""
        print(
            f"[{ui.get('ts', '?')}] ({ui.get('source', 'text')}) tid={tid} "
            f"{ui.get('utterance', '')}  =>  {te.get('status', 'running')} "
            f"({te.get('steps_count', 0)}步, {te.get('elapsed_ms', 0):.0f}ms{pt_str}, {te.get('termination_reason', '')})"
        )
        if te.get("final_message"):
            print(f"    答复: {str(te['final_message'])[:120]}")


def print_compare_table(before: Dict[str, Any], after: Dict[str, Any], b_name: str, a_name: str) -> None:
    print(f"## Live Pilot 性能对比（{b_name} vs {a_name}）\n")
    rows = [
        ("总轮次（成功）", f"{before['total_turns']} ({before['completed_turns']})", f"{after['total_turns']} ({after['completed_turns']})"),
        ("完成任务 P50 耗时", f"{before['p50_completed_ms']/1000:.2f} s", f"{after['p50_completed_ms']/1000:.2f} s"),
        ("完成任务平均步数", f"{before['avg_completed_steps']:.2f} 步", f"{after['avg_completed_steps']:.2f} 步"),
        ("显式 observe_screen 占比", f"{before['observe_calls']}/{before['total_tool_calls']} ({before['observe_ratio_pct']}%)", f"{after['observe_calls']}/{after['total_tool_calls']} ({after['observe_ratio_pct']}%)"),
        ("observe_screen 均耗", f"{before['observe_avg_ms']:.1f} ms", f"{after['observe_avg_ms']:.1f} ms"),
        ("OCR 缓存命中率", f"{before['ocr_cache_hits']} ({before['ocr_cache_hit_pct']}%)", f"{after['ocr_cache_hits']} ({after['ocr_cache_hit_pct']}%)"),
        ("自动回传 auto_observe", f"{before['auto_observe_count']} 次 ({before['auto_observe_avg_ms']:.1f} ms)", f"{after['auto_observe_count']} 次 ({after['auto_observe_avg_ms']:.1f} ms)"),
        ("过期坐标拦截 input_nack", f"{before['input_nack_count']} 次", f"{after['input_nack_count']} 次"),
        ("LLM 耗时占总耗时比", f"{before['llm_share_pct']}%", f"{after['llm_share_pct']}%"),
        ("Prompt Tokens 峰值", f"{before['max_prompt_tokens']}", f"{after['max_prompt_tokens']}"),
        ("视觉鼠标归位 / 让位", f"{before['vm_restored']}/{before['vm_total']} (让位 {before['vm_yielded']})", f"{after['vm_restored']}/{after['vm_total']} (让位 {after['vm_yielded']})"),
    ]
    print("| 指标 | 优化前 | 优化后 |")
    print("|---|---:|---:|")
    for k, v0, v1 in rows:
        print(f"| {k} | {v0} | {v1} |")


def main() -> None:
    ap = argparse.ArgumentParser(description="Analyze & compare Live Pilot session logs")
    ap.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    ap.add_argument("--date", default="", help="YYYY-MM-DD filter")
    ap.add_argument("--recent", type=int, default=15, help="Show last N user turns")
    ap.add_argument("--turn", default="", help="Detailed breakdown for a single turn_id")
    ap.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"), help="Compare two JSONL log files or directories")
    args = ap.parse_args()

    if args.compare:
        b_path, a_path = Path(args.compare[0]), Path(args.compare[1])
        sb = summarize_events(load_events_from_path(b_path))
        sa = summarize_events(load_events_from_path(a_path))
        print_compare_table(sb, sa, b_path.name, a_path.name)
        return

    events = load_events_from_path(args.dir, args.date)
    if not events:
        print(f"暂无日志：{args.dir}")
        return
    s = summarize_events(events)
    print_single_report(s, str(args.dir), args.recent, turn_filter=args.turn)


if __name__ == "__main__":
    sys.exit(main() or 0)
