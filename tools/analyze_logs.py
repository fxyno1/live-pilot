"""Quick CLI analyzer for Live Pilot JSONL session logs in ~/.live_pilot/logs/."""

from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

DEFAULT_DIR = Path.home() / ".live_pilot" / "logs"


def load_events(log_dir: Path, date_filter: str = "") -> List[Dict[str, Any]]:
    if not log_dir.is_dir():
        return []
    pattern = f"live-pilot-{date_filter}*.jsonl" if date_filter else "live-pilot-*.jsonl"
    events: List[Dict[str, Any]] = []
    for p in sorted(log_dir.glob(pattern)):
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except Exception:
                continue
    return events


def main() -> None:
    ap = argparse.ArgumentParser(description="Analyze Live Pilot session logs")
    ap.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    ap.add_argument("--date", default="", help="YYYY-MM-DD filter")
    ap.add_argument("--recent", type=int, default=15, help="Show last N user turns")
    args = ap.parse_args()

    events = load_events(args.dir, args.date)
    if not events:
        print(f"暂无日志：{args.dir}")
        return

    turns_in: Dict[str, Dict[str, Any]] = {}
    turns_end: Dict[str, Dict[str, Any]] = {}
    tool_stats: Dict[str, Dict[str, Any]] = collections.defaultdict(lambda: {"calls": 0, "ok": 0, "ms": 0.0, "errors": collections.Counter()})
    vm_total = vm_restored = vm_yielded = 0
    stop_count = 0
    status_cnt: collections.Counter[str] = collections.Counter()
    reason_cnt: collections.Counter[str] = collections.Counter()
    turn_order: List[str] = []

    for ev in events:
        kind = ev.get("event")
        tid = ev.get("turn_id", "")
        data = ev.get("data") or {}
        if kind == "user_input":
            if tid and tid not in turns_in:
                turn_order.append(tid)
            turns_in[tid] = {"ts": ev.get("ts"), **data}
        elif kind == "turn_end":
            turns_end[tid] = {"ts": ev.get("ts"), **data}
            status_cnt[str(data.get("status") or "unknown")] += 1
            reason_cnt[str(data.get("termination_reason") or "")] += 1
        elif kind == "tool_call":
            name = str(data.get("tool") or "?")
            st = tool_stats[name]
            st["calls"] += 1
            if data.get("ok"):
                st["ok"] += 1
            else:
                st["errors"][str(data.get("status") or data.get("error") or "err")[:40]] += 1
            st["ms"] += float(data.get("exec_ms") or 0.0)
        elif kind == "visual_mouse":
            vm_total += 1
            if data.get("restored"):
                vm_restored += 1
            if data.get("yielded"):
                vm_yielded += 1
        elif kind == "emergency_stop":
            stop_count += 1

    print(f"=== Live Pilot 日志分析 ({args.dir}) ===")
    print(f"总事件数: {len(events)} | 总轮次: {len(turns_end)} | 急停次数: {stop_count}")
    if status_cnt:
        print("轮次状态:", dict(status_cnt))
    if reason_cnt:
        print("结束原因 Top5:", reason_cnt.most_common(5))
    if vm_total:
        print(f"视觉鼠标: {vm_total} 次 | 锚点归位: {vm_restored} | 用户让位: {vm_yielded}")

    if tool_stats:
        print("\n--- 工具调用统计 ---")
        for name, st in sorted(tool_stats.items(), key=lambda kv: -kv[1]["calls"]):
            calls = st["calls"]
            rate = (st["ok"] * 100.0 / calls) if calls else 0.0
            avg_ms = (st["ms"] / calls) if calls else 0.0
            err_top = f" | fail={st['errors'].most_common(2)}" if st["errors"] else ""
            print(f"  {name:<20} {calls:4d} 次 | 成功 {rate:5.1f}% | 均耗 {avg_ms:6.1f} ms{err_top}")

    print(f"\n--- 最近 {min(args.recent, len(turn_order))} 条指令 ---")
    for tid in turn_order[-args.recent:]:
        ui = turns_in.get(tid, {})
        te = turns_end.get(tid, {})
        print(
            f"[{ui.get('ts', '?')}] ({ui.get('source', 'text')}) "
            f"{ui.get('utterance', '')}  =>  {te.get('status', 'running')} "
            f"({te.get('steps_count', 0)}步, {te.get('elapsed_ms', 0):.0f}ms, {te.get('termination_reason', '')})"
        )
        if te.get("final_message"):
            print(f"    答复: {str(te['final_message'])[:120]}")


if __name__ == "__main__":
    sys.exit(main() or 0)
