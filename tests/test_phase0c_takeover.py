import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from live_pilot.backends.race_harness import RaceHarnessBackend, SyntheticWindowObserver
from live_pilot.grounding import LocalFastGrounder
from live_pilot.host import LivePilotHost
from live_pilot.paths import WORK_DIR
from scripts.phase0c_demo import _local_button

BENCH_PATH = WORK_DIR / "benchmark_0a1.py"
if BENCH_PATH.is_file():
    spec = importlib.util.spec_from_file_location("benchmark", BENCH_PATH)
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)


class GroundingReplies(unittest.TestCase):
    def setUp(self):
        self.g = LocalFastGrounder(ocr_worker=Mock())
        self.g.ocr.recognize.return_value = {"ok": False}
        self.g._call_vlm_fallback = Mock()
        self.point = {"x": 110, "y": 260}

    def send(self, reply):
        self.g._call_vlm_fallback.return_value = "```json\n" + json.dumps(reply) + "\n```"
        with patch("live_pilot.grounding.local_grounder.extract_query_from_openai_messages",
                   return_value=("icon", b"test")):
            return self.g.locate_openai({})[:2]

    def test_invalid_replies_never_become_hits(self):
        valid = dict(found=True, confidence=.91, point=self.point)
        bad = [{"found": True}, {"found": "false"}, {"found": True, "point": {"x": -2, "y": 1300}},
               {"found": True, "confidence": .8}, dict(valid, found=1),
               dict(valid, bounds=dict(x=920, y=0, width=90, height=10)),
               dict(valid, bounds=dict(x=0, y=0, width=2, height=0))]
        bad += [dict(valid, confidence=v) for v in (True, "1", None, float("nan"), float("inf"), -1, 1.1)]
        bad += [dict(valid, point={"x": v, "y": 3}) for v in (-2, 1300, False, float("nan"))]
        for reply in bad:
            wire, tier = self.send(reply)
            self.assertEqual((wire["found"], tier), (False, "invalid_vlm"))
        stats = self.g.stats()
        self.assertEqual((stats["invalid_vlm"], stats["misses"], stats["tier2_vlm_hits"]), (len(bad), len(bad), 0))

    def test_threshold_and_clean_miss(self):
        self.assertEqual(self.send({"found": False})[1], "miss")
        self.assertEqual(self.send(dict(found=True, confidence=.549, point=self.point))[1], "low_confidence_vlm")
        self.assertEqual(self.g.stats()["low_confidence_vlm"], 1)
        self.assertEqual(self.g.stats()["invalid_vlm"], 0)
        self.assertEqual(self.g.stats()["misses"], 2)

    def test_point_array_and_bounds(self):
        for geom in (dict(point=self.point), dict(point=[120, 240]),
                     dict(bounds=dict(x=920, y=0, width=80, height=30))):
            wire, tier = self.send(dict(found=True, confidence=.55, **geom))
            self.assertTrue(wire["found"])
            self.assertEqual(tier, "tier2_local_vlm")


class DemoButtons(unittest.TestCase):
    def test_resume_after_owner_switch(self):
        obs = SyntheticWindowObserver(app_name="PilotTest.exe", window_id="hwnd_pilot_1")
        host = LivePilotHost(RaceHarnessBackend(obs), obs)
        a = host.desktop_start_task("a", "one", ["PilotTest.exe"], source="dsh")["task_id"]
        host.desktop_cancel(a)
        b = host.desktop_start_task("b", "two", ["PilotTest.exe"], source="codex")["task_id"]
        self.addCleanup(host.desktop_cancel, b)
        host.local_emergency_stop()
        ui = SimpleNamespace(host=host, _current_task_id=b, _set_feedback=Mock())
        queue, log = [], Mock()
        _local_button(ui, "resume", queue.append, log, Mock())()
        ui._current_task_id = a
        queue.pop()()
        tag, result = log.call_args.args
        self.assertEqual((tag, result["task_id"], result["state"], result["ok"]), ("LOCAL resume", b, "running", True))
        self.assertEqual(result["revision"], host.desktop_get_status(b)["revision"])
        self.assertEqual(host.desktop_get_status(a)["state"], "cancelled")

    def test_approval_bound_at_click_and_error_recorded(self):
        ui = Mock(_current_task_id="B", _current_request_id="b1")
        ui.host.local_resolve_approval.return_value = {"error": "approval_not_found"}
        ui.host.desktop_get_status.return_value = {"state": "paused"}
        queue, log = [], Mock()
        _local_button(ui, "allow", queue.append, log)()
        ui._current_task_id, ui._current_request_id = "C", "c1"
        queue.pop()()
        ui.host.local_resolve_approval.assert_called_once_with("b1", allow=True, task_id="B")
        self.assertEqual(log.call_args.args[1]["error"], "approval_not_found")


@unittest.skipUnless(BENCH_PATH.is_file(), "External benchmark_0a1.py not installed")
class BenchmarkSafety(unittest.TestCase):
    def test_reset_retry_and_reject_stale_state(self):
        spec = {"mode": "draft_list", "seed": 101}
        good = dict(spec, trial_id="t", total_clicks=0)
        with patch("sys.stdout"), patch.object(bench, "http_json", side_effect=[TimeoutError(), good]) as reset:
            bench.reset_pilot(18765, "t", spec)
            self.assertEqual(reset.call_count, 2)
        with patch("sys.stdout"), patch.object(bench, "http_json", return_value=dict(good, seed=102)):
            with self.assertRaises(RuntimeError):
                bench.reset_pilot(18765, "t", spec)

    def test_only_exact_prefix_reused(self):
        rows = bench.build_schedule(["g1", "g4", "g5"], bench.TRIAL_SPECS)
        first = {"trial_id": "g1_default_250ms_t01_two_step_select_preview_s101",
                 "seed": 101, "case": "two_step_select_preview"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(bench, "DATA_ROOT", Path(tmp)):
            d = Path(tmp) / "baseline_test"
            d.mkdir()
            (d / "completed.jsonl").write_text(json.dumps(first), encoding="utf-8")
            self.assertEqual(bench.load_prefix("baseline_test", rows), [first])
            with self.assertRaises(ValueError):
                bench.load_prefix("baseline_test", rows[1:])

    def test_all_six_orders_paired_by_seed(self):
        rows = bench.build_schedule(["g1", "g4", "g5"], bench.TRIAL_SPECS)
        orders = set()
        for i, trial in enumerate(bench.TRIAL_SPECS):
            block = rows[i * 3:i * 3 + 3]
            self.assertEqual({r["seed"] for r in block}, {trial["seed"]})
            order = tuple(r["group"] for r in block)
            self.assertCountEqual(order, ["g1", "g4", "g5"])
            orders.add(order)
        self.assertEqual(len(orders), 6)

    def test_bad_names_or_groups_rejected(self):
        for name in ("../backup.json", "NUL.json", "x.txt", "C:/file.json"):
            with self.assertRaises(ValueError):
                bench.output_path(name, "run")
        for keys in ([], ["g1", "g1"], ["g9"]):
            with self.assertRaises(ValueError):
                bench.build_schedule(keys, bench.TRIAL_SPECS)

    def test_no_overwrite_even_before_key_prompt(self):
        with tempfile.TemporaryDirectory() as root, patch.object(bench, "RESULTS_DIR", Path(root)), \
             patch.object(bench, "read_key") as key, patch.object(bench.subprocess, "Popen") as start, \
             patch("sys.argv", ["bench", "--mode", "baseline", "--out", "old.json"]), patch("sys.stderr"):
            old = Path(root) / "old.json"
            old.write_bytes(b"keep")
            with self.assertRaises(SystemExit):
                bench.main()
            self.assertEqual(old.read_bytes(), b"keep")
            key.assert_not_called()
            start.assert_not_called()

    def test_interleaved_report_and_checkpoints(self):
        def one(**kwargs):
            trial = kwargs["trials"][0]
            return {"group_name": kwargs["group_name"], "min_action_interval": "250ms",
                    "data_dir_file_count": 1, "trials": [{"ok": True, "seed": trial["seed"]}]}

        keys = ["g1", "g4", "g5"]
        schedule = bench.build_schedule(keys, bench.TRIAL_SPECS)
        args = SimpleNamespace(port=18765, workspace_id="test", region="test", prefix=[], resume_from="",
                               model="mock", ollama_port=11434)
        with tempfile.TemporaryDirectory() as root, patch.object(bench.subprocess, "Popen") as start, \
             patch.object(bench, "http_json", return_value={"ok": True, "pid": 101}), \
             patch("live_pilot.grounding.LocalGroundingServer") as server, \
             patch.object(bench, "wait_for_initial_focus"), \
             patch.object(bench, "run_group", side_effect=one) as run, patch("sys.stdout"):
            start.return_value.pid = 101
            start.return_value.poll.return_value = None
            server.return_value.grounder.stats.return_value = {}
            server.return_value.recent_calls = []
            server.return_value.start.return_value = "http://127.0.0.1:9000/v1"
            path = Path(root) / "test.json"
            with path.open("x", encoding="utf-8") as stream:
                bench.run_baseline(args, keys, bench.TRIAL_SPECS, schedule, "", Path(root), stream)
            report = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len((Path(root) / "completed.jsonl").read_text().splitlines()), 18)
            self.assertEqual([c.kwargs["group_name"][:2] for c in run.call_args_list], [s["group"] for s in schedule])
            for group in report["groups"]:
                self.assertEqual([t["seed"] for t in group["trials"]], [t["seed"] for t in bench.TRIAL_SPECS])
                self.assertEqual(report["summary"][group["group_name"]]["success"], "6/6 (100.0%)")

    def test_wrong_foreground_aborts_before_cloud_start(self):
        with tempfile.TemporaryDirectory() as root, patch.object(bench, "SidecarClient") as client, \
             patch.object(bench, "http_json"), patch.object(bench, "reset_pilot"), patch.object(bench.time, "sleep"), patch("sys.stdout"), \
             patch.object(bench, "check_foreground", side_effect=bench.FocusLost):
            sidecar = client.return_value
            sidecar.proc.poll.return_value = None
            sidecar.call.return_value = ({}, 0)
            with self.assertRaises(bench.FocusLost):
                bench.run_group("g1", None, None, 18765, "", "", "", "", bench.TRIAL_SPECS,
                                Path(root), 101, 1)
            self.assertEqual([c.args[0] for c in sidecar.call.call_args_list], ["ping", "window.active"])
            sidecar.proc.kill.assert_called_once()
            sidecar.close.assert_called_once()
