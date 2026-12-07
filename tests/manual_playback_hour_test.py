#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fast admission and evidence regressions; never opens a host audio device."""
import contextlib
import copy
import ast
from datetime import datetime, timedelta, timezone
import errno
import hashlib
import io
import inspect
import os
import json
from pathlib import Path
import shutil
import sys
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.experiments import run_manual_playback_soak as soak
from tools.experiments import private_routing_check as routing


class HourPlaybackTest(unittest.TestCase):
    def controls_fixture(self, functional=False):
        # Independent fixed target table. B starts selected so restoring false
        # unconditionally is a real regression, rather than a passing no-op.
        baseline = {"deck_gains": [.25, 1.], "eq_db": [[0., 0., 0.], [0., 0., 0.]],
                    "crossfader": .5, "cue_selected": [False, True], "master_gain": .25,
                    "cue_gain": 1., "stem_gains": [[1.] * 4, [0.] * 4]}
        snapshot = baseline | {"output_frame": 1000, "source_frames": [0, 10000],
            "source_lengths": [1123201, 14400000], "source_generations": [1, 2], "transport_revisions": [1, 1],
            "cue_frames": [0, 0], "cue_held": [False, False], "cue_preview": [False, False],
            "playing": [True, True], "applied": 10, "last_command_id": 10, "callbacks": 1,
            "invalid_buffers": 0, "rejected": 0, "starved": [0, 0], "read_failure": [False, False]}
        native = {"mode": "live-stems-controls", "passed": True, "cancelled": False, "shutdown_completed": True,
            "functional_only": functional, "host_audio": not functional, "requested_seconds": 10 if functional else 120,
            "ui_mode": "visible", "window_policy": "visible", "manual_controls_complete": True,
            "manual_controls_baseline": copy.deepcopy(snapshot), "manual_controls": [],
            "measurement_intervals_closed": True, "last_recovery_complete": True,
            "configuration": {"backend": "vulkan", "threads": 2},
            "measured_wall_ms": 10000 if functional else 120000, "measurement_begin_output_frame": 1000,
            "measurement_end_output_frame": 481000 if functional else 5761000, "steady_starved_frames": 0,
            "starved_frames_outside_measured_intervals": 0, "invalid_buffers": 0, "rejected_commands": 0,
            "source_read_failures": 0, "execution_deadline_misses": 0, "scene_errors": [], "frames_presented": 100,
            "maximum_gui_heartbeat_gap_ns": 20000000, "maximum_frame_presentation_gap_ns": 20000000,
            "intervals": [{"kind": "steady", "starved_frames": 0}],
            "timing": [{"driver_position_observed": True, "driver_position_discontinuities": 0,
                        "driver_recovery_flags": 0, "graph_quantum_min": 256, "graph_quantum_max": 256}]}
        for deck in range(2):
            targets = (("gain", .125 if deck == 0 else .5), ("gain", baseline["deck_gains"][deck]),
                       ("cross", .25 if deck == 0 else .75), ("cross", .5), ("eq", -6.5), ("eq", 0.),
                       ("cue", not baseline["cue_selected"][deck]), ("cue", baseline["cue_selected"][deck]))
            for step, (action, target) in enumerate(targets):
                index = deck * 8 + step
                due = ((7000 if deck else 500) + step * 100 if functional else
                       (70000 if deck else 10000) + step * 2000)
                before = copy.deepcopy(snapshot)
                before["output_frame"] = 1000 + due * 48
                before["source_frames"] = [(due % 23000) * 48, 10000 + due * 48]
                ack = copy.deepcopy(before)
                if action == "gain": ack["deck_gains"][deck] = target
                elif action == "cross": ack["crossfader"] = target
                elif action == "eq": ack["eq_db"][deck][2] = target
                else: ack["cue_selected"][deck] = target
                ack["output_frame"] += 256; ack["source_frames"] = [x + 256 for x in before["source_frames"]]
                ack["applied"] += 1; ack["last_command_id"] += 1; ack["callbacks"] += 1
                name = {"gain": f"deck{deck}Gain", "cross": "crossfader", "eq": f"deck{deck}EqHI", "cue": f"deck{deck}CueSelect"}[action]
                issued = 1000000000 + due * 1000000
                native["manual_controls"].append({"index": index, "deck": deck, "step": step, "object": name,
                    "due_ms": due, "issued_elapsed_ms": due, "issued_ns": issued, "ack_poll_ns": issued + 20000000,
                    "acknowledged": True, "before": before, "ack": ack, "expected": copy.deepcopy(ack),
                    "expected_command": ack["last_command_id"], "session_before": 0, "session_after": 0,
                    "presented_before": index, "presented_after": index + 1,
                    "ui_value": (.375 if target == -6.5 else .5) if action == "eq" else target})
                snapshot = ack
        observations = {"service_metrics_complete": True, "service_hops": {"complete": True, "count": 21,
                        "nearest_rank_p99_ms": 3012.7}, "kind_counts": {"ChunkValidated": 21},
                        "chunk_phases": {"fields": {key: {"present_for_all_chunks": True, "count": 21}
                                                     for key in soak.LIVE_PHASE_NAMES}}}
        return native, observations

    def test_actual_controls_admission_is_short_visible_only(self):
        _, args = self.cli("--live-stems", "--active-controls")
        self.assertTrue(args.active_controls)
        self.assertEqual(args.seconds, 120)
        for extra in (("--live-stems", "--active-controls", "--background"),
                      ("--live-stems-hour", "--active-controls"), ("--active-controls",)):
            with self.subTest(extra=extra), self.assertRaises(SystemExit): self.cli(*extra)

    def test_expected_runtime_sha256_cli_admission(self):
        digest = "a1" * 32
        _, hour = self.cli("--live-stems-hour", "--expected-runtime-sha256", digest)
        self.assertEqual(hour.expected_runtime_sha256, digest)
        _, legacy = self.cli("--live-stems-hour")
        self.assertIsNone(legacy.expected_runtime_sha256)
        for malformed in ("", "a" * 63, "A" * 64, "g" * 64, "a" * 65):
            with self.subTest(malformed=malformed), self.assertRaises(SystemExit):
                self.cli("--live-stems-hour", "--expected-runtime-sha256", malformed)
        with self.assertRaises(SystemExit):
            self.cli("--expected-runtime-sha256", digest, live_paths=False)

    def test_explicit_master_sink_cli_requires_a_live_mode_and_valid_node_name(self):
        sink = "alsa_output.pci-0000_00_1f.3.HiFi__Speaker__sink"
        _, explicit = self.cli("--live-stems-hour-screen", "--master-sink", sink)
        _, legacy = self.cli("--live-stems-hour-screen")
        self.assertEqual(explicit.master_sink, sink)
        self.assertIsNone(legacy.master_sink)
        for name in ("", "sink with spaces", "/dev/snd", "x" * 256, "sink-é"):
            with self.subTest(name=name), self.assertRaises(SystemExit):
                self.cli("--live-stems-hour-screen", "--master-sink", name)
        with self.assertRaises(SystemExit):
            self.cli("--master-sink", sink, live_paths=False)

    def test_normal_redraw_requires_explicit_short_visible_controls(self):
        _, args = self.cli("--live-stems", "--active-controls", "--normal-redraw")
        self.assertTrue(args.normal_redraw)
        self.assertEqual(args.seconds, 120)
        for extra in (("--normal-redraw",), ("--live-stems", "--normal-redraw"),
                      ("--live-stems-hour", "--active-controls", "--normal-redraw"),
                      ("--live-stems", "--active-controls", "--normal-redraw", "--background"),
                      ("--live-stems", "--active-controls", "--normal-redraw", "--seconds", "180")):
            with self.subTest(extra=extra), self.assertRaises(SystemExit): self.cli(*extra)
        for change in ({"active_controls": False}, {"background": True},
                       {"live_stems_hour": True}, {"seconds": 180}):
            args = SimpleNamespace(normal_redraw=True, active_controls=True,
                                   live_stems_hour=False, background=False, seconds=120)
            for key, value in change.items(): setattr(args, key, value)
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, "Normal redraw"):
                soak.run_live(args)  # Scope admission precedes all binary/asset attributes and file work.

    def test_normal_redraw_evidence_cannot_impersonate_default_stress(self):
        native, observations = self.controls_fixture()
        native.update(mode="live-stems-controls-normal-redraw", forced_redraw_interval_ms=50)
        result = soak.validate_active_controls(native, observations, normal_redraw=True)
        self.assertEqual(result["actions"], 16)
        self.assertFalse(result["qualified"])
        with self.assertRaises(RuntimeError): soak.validate_active_controls(native, observations)
        for cadence in (None, True, "50", 16, 51):
            with self.subTest(cadence=cadence), self.assertRaises(RuntimeError):
                soak.validate_active_controls({**native, "forced_redraw_interval_ms": cadence},
                                              observations, normal_redraw=True)
        disguised = {**native, "mode": "live-stems-controls"}
        with self.assertRaises(RuntimeError): soak.validate_active_controls(disguised, observations)
        for change in ({"steady_starved_frames": 256}, {"last_recovery_complete": False},
                       {"execution_deadline_misses": 1}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                soak.validate_active_controls({**native, **change}, observations, normal_redraw=True)
        late = copy.deepcopy(observations); late["service_hops"]["nearest_rank_p99_ms"] = 4095
        with self.assertRaises(RuntimeError): soak.validate_active_controls(native, late, normal_redraw=True)
        candidate = {"passed": True, "cleanup_proven": True, "mode": native["mode"], "ui_mode": "visible",
                     "native": native, "hour_gates": {"visible_ui_qualification_eligible": True}}
        self.assertFalse(soak.live_qualified(candidate, True))
        native, _ = self.controls_fixture(functional=True)
        native.update(mode="live-stems-controls-normal-redraw", forced_redraw_interval_ms=50)
        self.assertFalse(soak.validate_active_controls(native, functional=True, normal_redraw=True)["qualified"])

    def test_actual_controls_targets_restore_both_decks_and_selected_cue(self):
        native, observations = self.controls_fixture()
        self.assertEqual(soak.validate_active_controls(native, observations)["actions"], 16)
        self.assertTrue(native["manual_controls"][-1]["ack"]["cue_selected"][1])
        native, _ = self.controls_fixture(functional=True)
        result = soak.validate_active_controls(native, functional=True)
        self.assertTrue(result["functional_only"])
        self.assertFalse(result["qualified"])
        with self.assertRaises(RuntimeError): soak.validate_active_controls(native, observations)

    def test_actual_controls_reject_wrong_order_target_clock_ownership_and_missing_ack(self):
        native, observations = self.controls_fixture()
        mutations = (
            lambda x: x["manual_controls"].pop(),
            lambda x: x["manual_controls"][0].update(index=1),
            lambda x: x["manual_controls"][1].update(object="deck1Gain"),
            lambda x: x["manual_controls"][0].update(acknowledged=False),
            lambda x: x["manual_controls"][0]["ack"].update(last_command_id=999),
            lambda x: x["manual_controls"][0]["ack"].update(applied=13),
            lambda x: x["manual_controls"][0]["ack"]["deck_gains"].__setitem__(0, .5),
            lambda x: x["manual_controls"][-1]["ack"]["cue_selected"].__setitem__(1, False),
            lambda x: x["manual_controls"][0]["ack"]["transport_revisions"].__setitem__(0, 9),
            lambda x: x["manual_controls"][0]["ack"]["source_generations"].__setitem__(1, 9),
            lambda x: x["manual_controls"][0]["ack"]["source_frames"].__setitem__(1, 7),
            lambda x: x["manual_controls"][0].update(session_after=1),
            lambda x: x["manual_controls"][0].update(presented_after=0),
            lambda x: x["manual_controls"][0].update(ack_poll_ns=x["manual_controls"][0]["issued_ns"] + 5000000000),
            lambda x: x["manual_controls_baseline"]["stem_gains"][1].__setitem__(0, 1.),
            lambda x: x.update(manual_controls_complete=False),
            lambda x: x.update(cancelled=True), lambda x: x.update(shutdown_completed=False),
            lambda x: x.update(steady_starved_frames=256),
            lambda x: x["intervals"][0].update(kind="manual_controls", starved_frames=256),
            lambda x: x.update(execution_deadline_misses=1),
        )
        for index, mutate in enumerate(mutations):
            invalid = copy.deepcopy(native); mutate(invalid)
            with self.subTest(index=index), self.assertRaises(RuntimeError): soak.validate_active_controls(invalid, observations)

    def test_actual_controls_keep_strict_host_service_loss_phase_and_driver_gates(self):
        native, observations = self.controls_fixture()
        mutations = (lambda x: x["service_hops"].update(nearest_rank_p99_ms=4095),
                     lambda x: x.update(service_metrics_complete=False),
                     lambda x: x["chunk_phases"]["fields"][soak.LIVE_PHASE_NAMES[0]].update(count=20))
        for mutate in mutations:
            invalid = copy.deepcopy(observations); mutate(invalid)
            with self.assertRaises(RuntimeError): soak.validate_active_controls(native, invalid)
        native["timing"][0]["driver_recovery_flags"] = 1
        with self.assertRaises(RuntimeError): soak.validate_active_controls(native, observations)

    def test_private_soak_pin_fails_before_daemon_or_child_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "soak"; path.write_bytes(b"bounded executable fixture\n"); path.chmod(0o700)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(routing.ui_controls_binary(path, digest, True), path)
            for pin, functional in (("0" * 64, True), (digest, False), ("invalid", True)):
                with self.subTest(pin=pin, functional=functional), self.assertRaises(ValueError):
                    routing.ui_controls_binary(path, pin, functional)
            arguments = ["private", "/unused-preparation-check", str(Path(directory) / "out"),
                         "--functional-only", "--ui-controls-soak", str(path), "--soak-sha256", "0" * 64]
            with patch.object(sys, "argv", arguments), patch.object(routing.subprocess, "Popen") as spawn, \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                routing.main()
            spawn.assert_not_called()

    def live_watchdog_run(self, readiness_seconds, child_ages, progress=False, completed_controls=None, hour=False,
                          *, runtime_bytes=b"generated fixture", expected_runtime_sha256=None, expect_launch=True,
                          screen=False, native_ui_root=None, master_sink=None, completed_exit=0,
                          master_sink_present=True, openvino_cpu=False, model_bytes=b"generated fixture"):
        # Run the actual launch/watchdog/cleanup path with generated files and a
        # fake child. No host commands, audio, native process or real wait runs.
        clock = [0.0]; launched = []; polls = []; ready_calls = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "source"
            wrapper = root / "tools/experiments/run_manual_playback_soak.py"
            ui = ("qml/Main.qml", "qml/DeckSurface.qml", "qml/MixerSurface.qml", "qml/DeckButton.qml",
                  "qml/SurfaceKnob.qml", "qml/StereoMeter.qml", "brand/integration/qtquick/ConfluxTheme.qml",
                  "brand/integration/qtquick/qmldir", "brand/assets/logos/conflux-horizontal-dark.svg",
                  "brand/assets/logos/conflux-horizontal-light.svg", "brand/assets/fonts/Barlow-Regular.ttf",
                  "brand/assets/fonts/BarlowCondensed-SemiBold.ttf", "brand/assets/fonts/JetBrainsMono-Regular.ttf")
            names = ("binary", "track_a", "track_b", "python", "exporter", "worker", "service", "runtime", "model",
                     "guard_script", "guard_unit", "readiness_decision")
            assets = {name: root / name for name in names}
            if openvino_cpu:
                assets["runtime"] = root / "openvino_runtime.py"
            for path in [wrapper, *assets.values(), *(root / name for name in ui)]:
                path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(b"generated fixture")
            assets["runtime"].write_bytes(runtime_bytes)
            assets["model"].write_bytes(model_bytes)
            reported_root = str(native_ui_root(root) if native_ui_root else root)
            seconds = 3600 if hour else soak.HOUR_SCREEN_SECONDS if screen else 120
            args = SimpleNamespace(**assets, output=root / "run", seconds=seconds, live_stems_hour=hour,
                live_stems_hour_screen=screen, background=completed_controls is None, active_controls=completed_controls is not None,
                expected_runtime_sha256=expected_runtime_sha256, master_sink=master_sink, openvino_cpu=openvino_cpu)
            proc = root / "proc"; task = proc / "101/task/101"; task.mkdir(parents=True)
            fields = ["S", "1", "101", "101"] + ["0"] * 15 + ["1001"]
            (proc / "101/stat").write_text("101 (fixture) " + " ".join(fields))
            (proc / "101/cmdline").write_bytes(b"fixture\0"); (task / "children").write_text("")
            ages = iter(child_ages); exhausted = [False]
            timing = SimpleNamespace(monotonic=lambda: clock[0], monotonic_ns=lambda: int(clock[0] * 1e9))
            class Pipe(io.BytesIO):
                def fileno(self): return 90
            class Child:
                pid = 101
                returncode = None
                def __init__(self, command, **options):
                    self.stdout = Pipe(); self.stderr = Pipe(); launched.append(clock[0])
                    self.command = command
                    if progress:
                        (args.output / "progress.json").write_text(json.dumps({"monotonic_ns": 17, "phase": "steady"}))
                def poll(self):
                    polls.append(clock[0] - launched[0])
                    if self.returncode is None and (exhausted[0] or (args.output / "stop").exists()):
                        self.returncode = completed_exit if completed_controls is not None else 1
                        (proc / "101/stat").unlink()
                        (args.output / "observations.jsonl").write_text("")
                        native = {
                            "functional_only": False, "host_audio": True, "source_root": reported_root,
                            "ui_mode": "background", "ui_coverage": {"visible_ui_qualification_eligible": False},
                            "mode": "live-stems", "setup": {}, "passed": False, "shutdown_completed": True,
                            "configuration": {"backend": "cpu", "threads": 4} if openvino_cpu else {"backend": "vulkan", "threads": 2}}
                        if completed_controls is not None:
                            native = copy.deepcopy(completed_controls[0])
                            digest = hashlib.sha256(b"generated fixture").hexdigest()
                            native.update(source_root=reported_root, setup={key: digest for key in
                                ("source_sha256", "model_sha256", "runtime_sha256", "service_sha256")})
                            native["setup"]["runtime_sha256"] = hashlib.sha256(runtime_bytes).hexdigest()
                        (args.output / "native-result.json").write_text(json.dumps(native))
                    return self.returncode
                def wait(self, timeout): return self.poll()
            class Selector:
                def register(self, *values): pass
                def get_map(self): return {}
                def select(self, timeout):
                    try: clock[0] = launched[0] + next(ages)
                    except StopIteration: exhausted[0] = True
                    return []
                def close(self): pass
            def readiness(*values, requested_seconds=None):
                self.assertEqual(requested_seconds, 3600 if hour and openvino_cpu else None)
                ready_calls.append(clock[0])
                if len(ready_calls) == 2: clock[0] += readiness_seconds
                return {"pin": {"sha256": "offline-only"}}
            def read_command(command, **options):
                if command[0] == "systemctl": return "ActiveState=active\nMainPID=42\nInvocationID=" + "a" * 32
                self.assertEqual(command, ["pw-dump", "-N"])
                if master_sink is not None and master_sink_present:
                    return json.dumps([
                        {"id": 17, "type": "PipeWire:Interface:Node",
                         "info": {"props": {"media.class": "Audio/Sink", "node.name": master_sink}}},
                        *({"id": port, "type": "PipeWire:Interface:Port",
                           "info": {"direction": "input", "props": {"node.id": 17, "audio.channel": channel,
                                    "format.dsp": "32 bit float mono audio"}}}
                          for port, channel in ((18, "FL"), (19, "FR"))),
                    ])
                return "[]"
            summarize = soak.summarize_live_observations
            thermal_summary = soak.thermal_summary
            popen = Mock(side_effect=Child)
            overrides = (
                patch.object(soak, "__file__", str(wrapper)),
                patch.object(soak, "Path", side_effect=lambda value: proc if value == "/proc" else Path(value)),
                patch.object(soak, "time", timing), patch.object(soak, "live_readiness", side_effect=readiness),
                patch.object(soak, "FLASH_RUNTIME_SHA256", hashlib.sha256(b"generated fixture").hexdigest()),
                patch.object(soak, "FLASH_MODEL_SHA256", hashlib.sha256(b"generated fixture").hexdigest()),
                patch.object(soak, "OPENVINO_MODEL_SHA256", hashlib.sha256(b"generated fixture").hexdigest()),
                patch.object(soak, "read_command", side_effect=read_command),
                patch.object(soak, "process_identity", return_value={"pid": 42, "start_ticks": 1,
                    "command": [str(assets["guard_script"])]}),
                patch.object(soak, "power_state", return_value={"ac_online": True, "lid_open": True}),
                patch.object(soak, "sensor_paths", return_value={}),
                patch.object(soak, "observation", return_value={"temperatures_millidegrees_C": {"fixture": 35000}}),
                patch.object(soak, "summarize_live_observations", side_effect=lambda *values:
                    copy.deepcopy(completed_controls[1]) if completed_controls is not None else summarize(*values)),
                patch.object(soak, "thermal_summary", side_effect=lambda *values:
                    {"generated_fixture": True} if completed_controls is not None else thermal_summary(*values)),
                patch.object(soak.shutil, "disk_usage", return_value=SimpleNamespace(free=10**12)),
                patch.object(soak.subprocess, "Popen", popen),
                patch("selectors.DefaultSelector", Selector), patch.object(soak.os, "set_blocking"),
                patch.object(soak.os, "getpgrp", return_value=999),
                patch.object(soak.os, "killpg", side_effect=ProcessLookupError),
                patch.object(soak.signal, "signal"), contextlib.redirect_stdout(io.StringIO()),
            )
            with contextlib.ExitStack() as stack:
                for override in overrides:
                    stack.enter_context(override)
                code = soak.run_live(args)
            result = json.loads((args.output / "result.json").read_text())
            stop = (args.output / "stop").read_text().strip() if (args.output / "stop").exists() else None
            if expect_launch:
                popen.assert_called_once()
                self.assertTrue(popen.call_args.kwargs["start_new_session"])
                environment = popen.call_args.kwargs["env"]
                self.assertEqual(environment["CONFLUX_TEST_STEM_BACKEND"], "cpu" if openvino_cpu else "vulkan")
                self.assertEqual(environment.get("CONFLUX_OPENVINO_CACHE_DIR"),
                                 str(args.output / "cache/openvino") if openvino_cpu else None)
                self.assertEqual(len(ready_calls), 2)
            else:
                popen.assert_not_called()
                self.assertEqual(len(ready_calls), 2 if master_sink is not None and not master_sink_present else 1)
            self.assertFalse(result["passed"]); self.assertFalse(result["qualified"])
            return code, result, stop, launched[0] if launched else None, polls

    def test_explicit_system_guard_checks_the_active_unit_and_process(self):
        with tempfile.TemporaryDirectory() as area:
            root = Path(area)
            unit = root / "configured-thermal-policy.service"
            script = root / "controller.py"
            unit.write_text("generated unit")
            script.write_text("generated controller")
            active = "ActiveState=active\nMainPID=42\nInvocationID=fixture\n"
            identity = {"pid": 42, "start_ticks": 100, "command": [str(script)]}

            with (
                patch.object(soak, "read_command", return_value=active + f"FragmentPath={unit}") as read,
                patch.object(soak, "process_identity", return_value=identity) as process,
            ):
                policy = soak.guard_identity(script, unit, "system")
                self.assertEqual(read.call_args.args[0][1:4], ["--system", "show", unit.name])
                process.assert_called_once_with(42, 0)
                self.assertEqual(policy["unit"]["path"], str(unit))
                self.assertEqual(policy["process"], identity)

                read.return_value = active + f"FragmentPath={root / 'different.service'}"
                with self.assertRaisesRegex(RuntimeError, "does not match the pinned unit"):
                    soak.guard_identity(script, unit, "system")
                self.assertEqual(process.call_count, 1)

                read.return_value = active
                fallback = soak.guard_identity(script, unit)
                self.assertEqual(read.call_args.args[0][1:4], ["--user", "show", "thermal-guard.service"])
                process.assert_called_with(42, None)
                self.assertEqual(fallback["process"], identity)

    def test_actual_runner_dispatches_the_screen_workload(self):
        _, result, _, _, _ = self.live_watchdog_run(0, [.1], screen=True)
        self.assertEqual(result["command"][1], "--live-stems-hour-screen-background")
        self.assertEqual(result["command"][5], "540")
        self.assertEqual(result["process_history_limits"]["identities"], 4096)
        self.assertEqual(result["wall_budget_seconds"], 720)

    def test_host_runtime_pin_allows_exact_alternate_and_rejects_unbound_runtimes(self):
        runtime = b"new stock runtime fixture"
        expected = hashlib.sha256(runtime).hexdigest()
        native, observations = self.controls_fixture()
        observations["service_hops"]["nearest_rank_p99_ms"] = 4095
        code, result, stop, _, _ = self.live_watchdog_run(0, [.1],
            completed_controls=(native, observations), runtime_bytes=runtime, expected_runtime_sha256=expected)
        self.assertEqual(code, 1)
        self.assertIsNone(stop)
        self.assertEqual(result["expected_runtime_sha256"], expected)
        self.assertEqual(result["native"]["setup"]["runtime_sha256"], expected)
        self.assertEqual(result["pins_before"], result["pins_after"])
        self.assertEqual(result["error"], "Active controls: strict service p99/loss/thirteen-phase gate failed")

        for supplied in (None, "0" * 64):
            with self.subTest(supplied=supplied):
                code, result, stop, _, _ = self.live_watchdog_run(0, [], runtime_bytes=runtime,
                    expected_runtime_sha256=supplied, expect_launch=False)
                self.assertEqual(code, 1)
                self.assertIsNone(stop)
                self.assertNotIn("command", result)
                self.assertEqual(result["error"], "Actual-model host check runtime does not match the expected SHA-256")

    def test_explicit_master_sink_reaches_host_timing_gate_only_with_matching_receipt(self):
        sink = "alsa_output.pci-0000_00_1f.3.HiFi__Speaker__sink"
        native, observations = self.controls_fixture()
        observations["service_hops"]["nearest_rank_p99_ms"] = 4095
        missing_receipt = "Native result did not verify the requested stereo master sink"
        route = {"node_name": sink, "checks": 9, "left_port": "2:4:1:2", "right_port": "3:5:1:2"}
        for reported, error in (
            (route, "Active controls: strict service p99/loss/thirteen-phase gate failed"),
            (None, missing_receipt),
            (route | {"node_name": "default_speaker"}, missing_receipt),
            (route | {"checks": 2}, missing_receipt),
            (route | {"right_port": route["left_port"]}, missing_receipt),
        ):
            with self.subTest(reported=reported):
                code, result, _, _, _ = self.live_watchdog_run(0, [.1],
                    completed_controls=(native | {"master_route": reported}, observations), master_sink=sink)
                self.assertEqual(code, 1)
                self.assertEqual(result["command"][-1], sink)
                self.assertEqual(result["error"], error)

        error = "Requested PipeWire master sink has no available FL/FR pair"
        code, result, _, _, _ = self.live_watchdog_run(0, [.1],
            completed_controls=(native | {"passed": False, "error": error}, observations),
            master_sink=sink, completed_exit=1)
        self.assertEqual(code, 1)
        self.assertEqual(result["native_exit"], 1)
        self.assertEqual(result["error"], error)
        # A sink disappearing after preflight still uses the established owner cleanup rules.
        self.assertFalse(result["cleanup_proven"])

        code, result, _, _, _ = self.live_watchdog_run(0, [], expect_launch=False,
            master_sink=sink, master_sink_present=False)
        self.assertEqual(code, 1)
        self.assertNotIn("command", result)
        self.assertEqual(result["error"], error)
        self.assertTrue(result["cleanup_proven"])
        self.assertTrue(result["owned_cache_removed"])

    def test_packaged_ui_alias_reaches_host_timing_gate(self):
        def compiled_alias(root):
            alias = root.with_name("compiled-source")
            alias.symlink_to(root, target_is_directory=True)
            return alias

        native, observations = self.controls_fixture()
        observations["service_hops"]["nearest_rank_p99_ms"] = 4095
        code, result, stop, _, _ = self.live_watchdog_run(
            0, [.1], completed_controls=(native, observations), native_ui_root=compiled_alias)
        self.assertEqual(code, 1)
        self.assertIsNone(stop)
        self.assertTrue(result.get("pins_unchanged"), result.get("error"))
        self.assertEqual(result["native_exit"], 0)
        self.assertEqual(result["error"], "Active controls: strict service p99/loss/thirteen-phase gate failed")

    def test_unpinned_native_ui_root_fails_before_host_timing_gate(self):
        def different_root(root):
            other = root.with_name("other-source")
            shutil.copytree(root, other)
            return other

        for path in (different_root, lambda root: Path(root.name)):
            with self.subTest(path=path):
                code, result, stop, _, _ = self.live_watchdog_run(
                    0, [.1], completed_controls=self.controls_fixture(), native_ui_root=path)
                self.assertEqual(code, 1)
                self.assertIsNone(stop)
                self.assertNotIn("observations", result)
                self.assertEqual(result["error"], "Native UI source root differs from the pinned runner assets")

    def test_failed_service_target_retains_final_input_guard_and_power_evidence(self):
        native, observations = self.controls_fixture()
        observations["service_hops"]["nearest_rank_p99_ms"] = 4095
        code, result, stop, _, _ = self.live_watchdog_run(0, [.1],
            completed_controls=(native, observations))
        self.assertEqual(code, 1)
        self.assertIsNone(stop)
        self.assertEqual(result["native_exit"], 0)
        self.assertEqual(result["error"], "Active controls: strict service p99/loss/thirteen-phase gate failed")
        self.assertFalse(result["passed"])
        self.assertFalse(result["qualified"])
        self.assertEqual(result["pins_after"], result["pins_before"])
        self.assertTrue(result["pins_unchanged"])
        self.assertEqual(result["guard_after"], result["guard_before"])
        self.assertEqual(result["power_after"], result["power_before"])
        self.assertIn("host_after", result)
        self.assertIn("thermal_summary", result)

    def test_delayed_readiness_does_not_age_new_native_startup(self):
        code, result, stop, launched, polls = self.live_watchdog_run(61, [.1, 30.0])
        self.assertEqual(launched, 61); self.assertIsNone(stop); self.assertIsNone(result["stop_reason"])
        self.assertEqual(code, 1); self.assertIn(30.0, polls)
        self.assertEqual(result["wall_budget_seconds"], 300)
        self.assertGreaterEqual(result["elapsed_seconds"], 91); self.assertTrue(result["within_wall_budget"])

    def test_native_missing_progress_stops_only_after_its_own_thirty_seconds(self):
        code, result, stop, launched, polls = self.live_watchdog_run(61, [.1, 30.0, 30.001])
        self.assertEqual(stop, "Native startup progress missing"); self.assertEqual(result["stop_reason"], stop)
        self.assertEqual(code, 2); self.assertIn(30.0, polls)
        self.assertGreater(polls[-1], 30); self.assertLess(polls[-1], 30.01)
        self.assertEqual(launched, 61)

    def test_original_wall_deadline_still_stops_a_young_native_child(self):
        code, result, stop, launched, _ = self.live_watchdog_run(259, [.1])
        self.assertEqual(launched, 259); self.assertEqual(stop, "Fixed live-run wall budget reached")
        self.assertEqual(code, 2); self.assertEqual(result["wall_budget_seconds"], 300)
        self.assertGreaterEqual(result["elapsed_seconds"], 259.1); self.assertTrue(result["within_wall_budget"])

    def test_steady_progress_ten_second_watchdog_is_unchanged(self):
        code, result, stop, _, _ = self.live_watchdog_run(61, [.1, 10.1, 10.101], progress=True)
        self.assertEqual(stop, "Native live progress unchanged for ten seconds")
        self.assertEqual(code, 2); self.assertEqual(result["stop_reason"], stop)

    def ownership_observer(self, *, hour=False, history_limit=None, command_byte_limit=8 * 1024**2):
        # Exercise the actual nested helpers without starting the runner or a
        # process. Only /proc paths are redirected to this bounded fixture.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        proc = Path(directory.name)
        for pid, parent, group, ticks, children in ((101, 1, 101, 1001, "202"), (202, 101, 202, 2002, "")):
            root = proc / str(pid)
            task = root / "task" / str(pid)
            task.mkdir(parents=True)
            fields = ["S", str(parent), str(group), str(group)] + ["0"] * 15 + [str(ticks)]
            (root / "stat").write_text(f"{pid} (fixture) " + " ".join(fields))
            (root / "cmdline").write_bytes(b"fixture\0")
            (task / "children").write_text(children)
        source = inspect.getsource(soak.run_live)
        names = {"process_record", "same_identity", "record_ownership_loss", "remember_command",
                 "proven_command_snapshots", "remember_owned", "live_owned", "signal_owned"}
        helpers = [ast.get_source_segment(source, node) for node in ast.parse(source).body[0].body
                   if isinstance(node, ast.FunctionDef) and node.name in names]
        self.assertEqual(len(helpers), len(names))
        state = ("owned = {}; observed_groups = set(); command_history = {}; ownership_failures = []\n"
                 f"history_limit = {history_limit if history_limit is not None else 4096 if hour else 64}\n"
                 f"command_byte_limit = {command_byte_limit}; command_history_bytes = 0\n"
                 "ownership_complete = True; ownership_failure_count = 0; ownership_failure_overflow = False\n")
        expose = ("\nreturn remember_owned, live_owned, signal_owned, lambda: {"
                  "'owned': dict(owned), 'ownership_complete': ownership_complete, "
                  "'command_history_bytes': command_history_bytes, "
                  "'ownership_failures': list(ownership_failures), 'ownership_failure_count': ownership_failure_count, "
                  "'ownership_failure_overflow': ownership_failure_overflow}\n")
        namespace = {"os": os, "time": soak.time, "json": json}
        exec("def observer(child, root_identity, Path):\n" + textwrap.indent(
            state + "\n".join(textwrap.dedent(helper) for helper in helpers) + expose, "    "), namespace)
        identity = {"pid": 101, "start_ticks": 1001, "group": 101, "session": 101, "ppid": 1}
        observer = namespace["observer"](SimpleNamespace(pid=101, poll=lambda: 0), identity,
                                          lambda value: proc if value == "/proc" else Path(value))
        return proc, observer

    def write_fixture_child(self, proc, pid):
        task = proc / str(pid) / "task" / str(pid)
        task.mkdir(parents=True)
        fields = ["S", "101", str(pid), str(pid)] + ["0"] * 15 + [str(10000 + pid)]
        (proc / str(pid) / "stat").write_text(f"{pid} (fixture) " + " ".join(fields))
        (proc / str(pid) / "cmdline").write_bytes(b"converter\0")
        (task / "children").write_text("")

    def test_hour_retains_many_exited_children_with_only_two_live(self):
        proc, (remember, live, _, snapshot) = self.ownership_observer(hour=True)
        previous = 202
        for pid in range(202, 292):
            if pid != 202:
                shutil.rmtree(proc / str(previous))
                self.write_fixture_child(proc, pid)
            (proc / "101/task/101/children").write_text(str(pid))
            remember()
            self.assertEqual(set(live()), {101, pid})
            previous = pid
        result = snapshot()
        self.assertEqual(len(result["owned"]), 91)
        self.assertTrue(result["ownership_complete"])
        self.assertEqual(result["ownership_failures"], [])

    def test_actual_runner_selects_bounded_hour_and_unchanged_short_history(self):
        for hour in (False, True):
            with self.subTest(hour=hour):
                _, result, _, _, _ = self.live_watchdog_run(0, [.1], hour=hour)
                self.assertEqual(result["process_history_limits"], {
                    "identities": 4096 if hour else 64, "command_bytes": 8 * 1024**2,
                    "live_processes": 64, "argv_snapshots_per_identity": 8})
                self.assertFalse(result["qualified"])  # Deliberately incomplete native fixture.

    def test_history_limit_failure_keeps_last_proven_child_for_cleanup(self):
        proc, (remember, _, signal_owned, snapshot) = self.ownership_observer(history_limit=1)
        with self.assertRaisesRegex(RuntimeError, "fixed history bound"):
            remember()
        result = snapshot()
        self.assertEqual(set(result["owned"]), {(101, 1001), (202, 2002)})
        self.assertFalse(result["ownership_complete"])
        self.assertEqual(result["ownership_failures"][-1]["reason"], "owned_history_bound")
        with patch.object(os, "killpg") as kill:
            signal_owned(soak.signal.SIGTERM)
        self.assertEqual({row.args[0] for row in kill.call_args_list}, {101, 202})

    def test_command_history_byte_limit_keeps_proven_owner_and_rejects_result(self):
        _, (remember, _, _, snapshot) = self.ownership_observer(command_byte_limit=1)
        with self.assertRaisesRegex(RuntimeError, "fixed byte bound"):
            remember()
        result = snapshot()
        self.assertEqual(set(result["owned"]), {(101, 1001)})
        self.assertFalse(result["ownership_complete"])
        self.assertEqual(result["ownership_failures"][-1]["reason"], "command_history_byte_bound")

    def test_repeated_identical_commands_do_not_exhaust_history_bytes(self):
        _, (remember, _, _, snapshot) = self.ownership_observer(command_byte_limit=1024)
        remember()
        initial = snapshot()["command_history_bytes"]
        for _ in range(100):
            remember()
        self.assertEqual(snapshot()["command_history_bytes"], initial)
        self.assertTrue(snapshot()["ownership_complete"])

    def test_hour_history_does_not_relax_limit_on_retained_live_processes(self):
        proc, (remember, live, _, snapshot) = self.ownership_observer(hour=True)
        remember()
        for pid in range(203, 265):
            self.write_fixture_child(proc, pid)
            (proc / "101/task/101/children").write_text(str(pid))
            remember()
        self.assertEqual(len(live()), 64)
        self.write_fixture_child(proc, 265)
        (proc / "101/task/101/children").write_text("265")
        with self.assertRaisesRegex(RuntimeError, "live population exceeds fixed64"):
            remember()
        self.assertFalse(snapshot()["ownership_complete"])
        self.assertEqual(snapshot()["ownership_failures"][-1]["reason"], "owned_live_bound")

    def test_owned_process_disappearance_preserves_missing_file_evidence(self):
        for parent_read in (False, True):
            outcomes = []
            for error in (FileNotFoundError(errno.ENOENT, "gone"), ProcessLookupError(errno.ESRCH, "gone")):
                with self.subTest(parent_read=parent_read, error=type(error).__name__):
                    proc, (remember, _, _, snapshot) = self.ownership_observer()
                    original = Path.read_text
                    parent_reads = 0
                    def read(path, *args, **kwargs):
                        nonlocal parent_reads
                        if path == proc / "101/stat":
                            parent_reads += 1
                        if path == proc / ("101/stat" if parent_read else "202/stat") and (not parent_read or parent_reads == 3):
                            raise error
                        return original(path, *args, **kwargs)
                    with patch.object(Path, "read_text", read):
                        remember()
                    result = snapshot()
                    self.assertFalse(result["ownership_complete"])
                    self.assertEqual(result["ownership_failure_count"], 1)
                    self.assertFalse(result["ownership_failure_overflow"])
                    failure = result["ownership_failures"][0]
                    self.assertEqual((failure["reason"], failure["pid"]),
                                     ("process_or_parent_disappeared_during_walk", 202))
                    self.assertEqual(failure["parent_proof"],
                                     {"pid": 101, "start_ticks": 1001, "group": 101, "session": 101, "ppid": 1})
                    self.assertEqual(failure["walk_phase"],
                                     "parent_identity_before_walk" if parent_read else "process_identity")
                    if parent_read:
                        self.assertEqual(failure["observed_identity"],
                                         {"pid": 202, "start_ticks": 2002, "group": 202, "session": 202, "ppid": 101})
                    else:
                        self.assertIsNone(failure["observed_identity"])
                    failure.pop("observed_monotonic_ns")
                    outcomes.append((set(result["owned"]), failure))
            if len(outcomes) == 2:
                self.assertEqual(outcomes[0], outcomes[1])

    def test_known_child_vanishing_after_identity_keeps_partial_proof_and_failure(self):
        for known in (False, True):
            with self.subTest(known=known):
                proc, (remember, _, _, snapshot) = self.ownership_observer()
                if known:
                    remember()
                original = Path.read_text
                child_reads = 0
                def read(path, *args, **kwargs):
                    nonlocal child_reads
                    if path == proc / "202/stat":
                        child_reads += 1
                        if child_reads == 2:
                            raise ProcessLookupError(errno.ESRCH, "child exited after task walk")
                    return original(path, *args, **kwargs)
                with patch.object(Path, "read_text", read):
                    remember()
                result = snapshot()
                self.assertFalse(result["ownership_complete"])
                failure = result["ownership_failures"][-1]
                self.assertEqual(failure["walk_phase"], "process_identity_after_walk")
                self.assertEqual(failure["observed_identity"],
                                 {"pid": 202, "start_ticks": 2002, "group": 202, "session": 202, "ppid": 101})
                self.assertEqual((202, 2002) in result["owned"], known)

    def test_exiting_thread_children_matches_missing_file_handling(self):
        for error in (FileNotFoundError(errno.ENOENT, "gone"), ProcessLookupError(errno.ESRCH, "gone")):
            with self.subTest(error=type(error).__name__):
                proc, (remember, _, _, snapshot) = self.ownership_observer()
                original = Path.read_text
                def read(path, *args, **kwargs):
                    if path == proc / "202/task/202/children":
                        raise error
                    return original(path, *args, **kwargs)
                with patch.object(Path, "read_text", read):
                    remember()
                result = snapshot()
                self.assertEqual(set(result["owned"]), {(101, 1001), (202, 2002)})
                self.assertTrue(result["ownership_complete"])
                self.assertEqual(result["ownership_failures"], [])

    def test_live_owned_disappearance_and_replacement_never_signal_replacement(self):
        for error in (FileNotFoundError(errno.ENOENT, "gone"), ProcessLookupError(errno.ESRCH, "gone")):
            with self.subTest(error=type(error).__name__):
                proc, (remember, live, signal_owned, _) = self.ownership_observer()
                remember()
                original = Path.read_text
                def read(path, *args, **kwargs):
                    if path == proc / "202/stat":
                        raise error
                    return original(path, *args, **kwargs)
                with patch.object(Path, "read_text", read), patch.object(os, "getpgrp", return_value=999), \
                        patch.object(os, "killpg") as kill:
                    self.assertEqual(set(live()), {101})
                    signal_owned(soak.signal.SIGTERM)
                    kill.assert_called_once_with(101, soak.signal.SIGTERM)
                path = proc / "202/stat"
                path.write_text(path.read_text().replace("2002", "9999"))
                with patch.object(os, "getpgrp", return_value=999), patch.object(os, "killpg") as kill:
                    self.assertEqual(set(live()), {101})
                    signal_owned(soak.signal.SIGTERM)
                    kill.assert_called_once_with(101, soak.signal.SIGTERM)

    def test_process_observation_permission_and_unrelated_errors_remain_visible(self):
        for stage in ("process", "thread", "live"):
            for error in (PermissionError(errno.EACCES, "denied"), OSError(errno.EIO, "I/O error")):
                with self.subTest(stage=stage, error=type(error).__name__):
                    proc, (remember, live, _, _) = self.ownership_observer()
                    if stage == "live":
                        remember()
                    target = proc / ("202/task/202/children" if stage == "thread" else "202/stat")
                    original = Path.read_text
                    def read(path, *args, **kwargs):
                        if path == target:
                            raise error
                        return original(path, *args, **kwargs)
                    with patch.object(Path, "read_text", read), self.assertRaises(type(error)) as raised:
                        (live if stage == "live" else remember)()
                    self.assertIs(raised.exception, error)

    def cli(self, *extra, live_paths=True):
        arguments = ["soak", "--allow-host-audio", "--binary", "/bin/player", "--track-a", "/a",
                     "--track-b", "/b", "--output", "/evidence"]
        if live_paths:
            for name in ("python", "exporter", "worker", "service", "runtime", "model", "readiness-decision"):
                arguments.extend(("--" + name, "/" + name))
        with patch.object(sys, "argv", arguments + list(extra)), patch.dict(os.environ, {}, clear=True), \
                patch.object(soak, "run_live", return_value=0) as run, contextlib.redirect_stderr(io.StringIO()):
            result = soak.main()
            return result, run.call_args.args[0]

    def test_exclusive_hour_admission_and_short_unchanged(self):
        for arguments, seconds in ((("--live-stems-hour",), 3600), (("--live-stems",), 120),
                                   (("--live-stems", "--seconds", "180"), 180)):
            with self.subTest(arguments=arguments):
                result, args = self.cli(*arguments)
                self.assertEqual((result, args.seconds), (0, seconds))
        for arguments in (("--live-stems-hour", "--live-stems"), ("--live-stems-hour", "--seconds", "3599"),
                          ("--live-stems-hour", "--seconds", "3601"), ("--live-stems", "--seconds", "3600")):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit):
                self.cli(*arguments)

    def test_background_admission_preserves_live_modes_and_duration_bounds(self):
        for mode, seconds in (("--live-stems", 120), ("--live-stems-hour", 3600)):
            with self.subTest(mode=mode):
                _, visible = self.cli(mode)
                result, background = self.cli(mode, "--background")
                self.assertFalse(visible.background)
                self.assertTrue(background.background)
                self.assertEqual((result, background.seconds), (0, seconds))
        for arguments in (("--live-stems", "--seconds", "119"),
                          ("--live-stems", "--seconds", "181"),
                          ("--live-stems-hour", "--seconds", "3599"),
                          ("--live-stems-hour", "--seconds", "3601"),
                          ("--live-stems", "--live-stems-hour")):
            with self.subTest(arguments=arguments), self.assertRaises(SystemExit):
                self.cli("--background", *arguments)
        # No unrelated live-tool options may mask a missing-mode rejection.
        with self.assertRaises(SystemExit):
            self.cli("--background", live_paths=False)

    def test_hour_screen_has_its_own_exact_duration_and_modes(self):
        mode = "--live-stems-hour-screen"
        for extra in ((), ("--background",), ("--expected-runtime-sha256", "a" * 64)):
            with self.subTest(extra=extra):
                result, args = self.cli(mode, *extra)
                self.assertEqual((result, args.seconds), (0, 540))
                self.assertTrue(args.live_stems_hour_screen)
                self.assertFalse(args.live_stems_hour)
        for extra in (("--seconds", "539"), ("--seconds", "541"), ("--seconds", "3600"),
                      ("--live-stems",), ("--live-stems-hour",), ("--active-controls",), ("--normal-redraw",)):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                self.cli(mode, *extra)

    def readiness_record(self):
        return {"schema": 1, "decision": "ready", "ready_for_run": "fixture-run",
                "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
                "human_reply": "Ready for this run", "AC_power": True, "lid_open": True,
                "visible_window": True, "screen_awake": True}

    def readiness(self, record, background=False):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "readiness.json"
            path.write_text(json.dumps(record))
            return soak.live_readiness(path, "fixture-run", background=background)

    def test_background_readiness_requires_explicit_fresh_human_mode_binding(self):
        record = self.readiness_record()
        record.update(ui_mode="background", visible_window=False, screen_awake=False)
        self.assertEqual(self.readiness(record, background=True)["record"], record)
        record.pop("visible_window"); record.pop("screen_awake")
        self.assertEqual(self.readiness(record, background=True)["record"], record)
        for key, value in (("ui_mode", None), ("ui_mode", "visible"), ("ready_for_run", "another-run"),
                           ("decision", "wait"), ("AC_power", False), ("lid_open", False),
                           ("human_reply", ""), ("human_reply", True),
                           ("recorded_at_utc", (datetime.now(timezone.utc) - timedelta(seconds=901)).isoformat()),
                           ("recorded_at_utc", (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat())):
            invalid = dict(record); invalid[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(RuntimeError):
                self.readiness(invalid, background=True)

    def test_visible_readiness_keeps_visible_awake_and_mode_requirements(self):
        record = self.readiness_record()
        self.assertEqual(self.readiness(record)["record"], record)
        for key in ("AC_power", "lid_open", "visible_window", "screen_awake"):
            invalid = dict(record); invalid[key] = False
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                self.readiness(invalid)
        # An explicitly background-only confirmation cannot authorize the
        # visible qualification path, even if incidental window flags are true.
        record["ui_mode"] = "background"
        with self.assertRaises(RuntimeError):
            self.readiness(record)

    def fixture(self, preparation_seconds=75, overlap=False, fresh=False, screen=False,
                *, replay_windows=16):
        rate = 48000
        seconds_requested = soak.HOUR_SCREEN_SECONDS if screen else 3600
        begin = 123456
        finish = begin + seconds_requested * rate
        a_controls = [{"output_begin": begin + 10 * rate, "output_end": begin + 14 * rate}]
        if fresh:
            geometry, replay_period, inferred = {
                16: ((4127760, 4492801), 94, range(1, 16)),
                23: ((5933655, 6458401), 130, range(12, 23)),
                40: ((10319400, 11232001), 236, range(1, 24)),
                64: ((16511040, 17971201), 376, range(1, 35)),
            }[replay_windows]
            first_replay = 147 if screen and replay_windows == 64 else replay_period
            if screen and replay_windows == 64:
                a_controls[0].update(kind="incomplete_generation_seek", target_frame=235 * rate,
                                     incomplete_when_last_drained=True)
            for generation, seconds in enumerate(range(first_replay, seconds_requested, replay_period), 5):
                issue = begin + seconds * rate
                a_controls.append({"kind": "replay_recovery", "previous_generation": generation, "target_frame": 0,
                                   "output_begin": issue, "output_end": issue + rate,
                                   "issued_ns": issue * 1000000000 // rate})
        peers = []
        cursor = preparation_seconds * rate
        anchor = begin
        while anchor + 420 * rate - cursor < finish:
            issue = anchor + 420 * rate - cursor
            settled = issue + 2 * rate
            peers.append({"kind": "peer_rewind", "target_frame": 0, "issued_ns": issue * 1000000000 // rate,
                          "output_begin": issue, "source_before": 420 * rate,
                          "ack_output_frame": issue, "ack_source_frame": 0,
                          "settled_ns": settled * 1000000000 // rate, "output_end": settled,
                          "source_after": 2 * rate})
            anchor, cursor = settled, 2 * rate
        if overlap:
            a_controls.append({"output_begin": peers[0]["output_begin"] - rate,
                               "output_end": peers[0]["output_end"] + rate})
        boundaries = sorted({begin, finish, *(c[k] for c in a_controls + peers for k in ("output_begin", "output_end"))})
        intervals = []
        for first, last in zip(boundaries, boundaries[1:]):
            def active(controls):
                return any(c["output_begin"] <= first and last <= c["output_end"] for c in controls)
            peer = next((c for c in reversed(peers) if c["output_end"] <= first), None)
            source = (peer["source_after"] + first - peer["output_end"]) if peer else preparation_seconds * rate + first - begin
            intervals.append({"output_begin": first, "output_end": last, "frames": last - first,
                              "a_recovery": active(a_controls), "b_recovery": active(peers),
                              "starved_a": 0, "starved_b": 0, "starved_frames": 0,
                              "source_b_begin": source, "source_b_end": source + last - first,
                              "aborted": False, "read_failure_observed": False})
        mode = "live-stems-hour-screen" if screen else "live-stems-hour"
        native = {"mode": mode, "requested_seconds": seconds_requested, "passed": True, "cancelled": False,
                  "host_audio": True, "functional_only": False, "shutdown_completed": True,
                  "setup": {"input_frames": 1031940, "output_frames": 1123201}, "peer": {"frames": 480 * rate},
                  "measurement_begin_output_frame": begin, "measurement_end_output_frame": finish,
                  "measurement_begin_peer_frame": preparation_seconds * rate, "measured_wall_ms": seconds_requested * 1000,
                  "measurement_intervals_closed": True, "last_recovery_complete": True,
                  "controls": a_controls, "peer_controls": peers, "intervals": intervals,
                  "steady_starved_a": 0, "steady_starved_b": 0, "steady_starved_frames": 0,
                  "control_starved_frames": 0, "samples": [{"elapsed_ms": i * 10000, "snapshot_drops": 0} for i in range(seconds_requested // 10)],
                  "scene_errors": [], "frames_presented": 100000, "maximum_frame_presentation_gap_ns": 17000000,
                  "maximum_gui_heartbeat_gap_ns": 11000000, "callbacks": 675000,
                  "invalid_buffers": 0, "source_read_failures": 0, "rejected_commands": 0, "execution_deadline_misses": 0,
                  "timing": [{"callbacks": 675000, "driver_position_observed": True, "driver_position_discontinuities": 0,
                              "driver_recovery_flags": 0, "graph_quantum_min": 256, "graph_quantum_max": 256}]}
        observations = {"kind_counts": {"ChunkValidated": 200}, "service_metrics_complete": True,
                        "service_hops": {**soak.duration_stats([3000] * 199 + [5000]), "complete": True, "at_or_above_target": 1},
                        "chunk_phases": {"fields": {name: {"count": 200, "present_for_all_chunks": True} for name in soak.LIVE_PHASE_NAMES}}}
        if fresh:
            input_frames, output_frames = geometry
            native["setup"] = {"input_frames": input_frames, "output_frames": output_frames}
            epochs = {}
            hops = []
            for control in a_controls[1:]:
                generation = control["previous_generation"] + 1
                issued = control["issued_ns"]
                epochs[generation] = {"generation": generation, "target": 0, "final": True,
                                      "command_ns": issued + 1000000,
                                      "converter_complete_ns": issued + (replay_period - 4) * 1000000000}
                for window in inferred:
                    started = issued + window * 5500000000
                    hops.append({"generation": generation, "input_first": window * 257985,
                                 "input_frames": 257985, "matching_worker_start_ns": started,
                                 "validated_ns": started + 3000000000})
            for request, row in enumerate(hops, 1):
                row["request_id"] = request
            count = len(hops)
            observations.update(kind_counts={"ChunkValidated": count},
                                service_hops={**soak.duration_stats([3000] * count), "complete": True,
                                              "at_or_above_target": 0},
                                inferred_service_hops=soak.duration_stats([3000] * count), epochs=epochs,
                                chunk_phases={"hops": hops, "fields": {key: {"count": count}
                                                                      for key in soak.LIVE_PHASE_NAMES}})
        return native, observations

    def background_fixture(self):
        native, observations = self.fixture()
        native.update(ui_mode="background", frames_presented=0, maximum_frame_presentation_gap_ns=0,
                      ui_coverage={"checks": 360000, "visible_healthy_checks": 0,
                                   "missing_window_checks": 0, "hidden_checks": 360000,
                                   "unexposed_checks": 360000, "stale_frame_checks": 0,
                                   "missing_frame_checks": 360000, "maximum_frame_age_ns": 0,
                                   "any_gap": True, "visible_ui_qualification_eligible": False})
        return native, observations

    def test_background_hour_accepts_absent_or_stale_UI_without_UI_qualification(self):
        native, observations = self.background_fixture()
        result = soak.validate_hour_result(native, observations, background=True)
        self.assertFalse(result["visible_ui_qualification_eligible"])
        self.assertIn("background", result["scope"].lower())
        self.assertEqual((result["peer_rewinds"], result["service_hops"]), (8, 200))
        native.update(frames_presented=1000, maximum_frame_presentation_gap_ns=5000000000)
        native["ui_coverage"].update(missing_frame_checks=0, stale_frame_checks=360000,
                                     maximum_frame_age_ns=5000000000)
        self.assertFalse(soak.validate_hour_result(native, observations, background=True)
                         ["visible_ui_qualification_eligible"])

    def test_hour_UI_modes_and_coverage_cannot_be_relabeled(self):
        native, observations = self.background_fixture()
        with self.assertRaises(RuntimeError):
            soak.validate_hour_result(native, observations)
        for mode in (None, "visible"):
            invalid = copy.deepcopy(native)
            if mode is None:
                invalid.pop("ui_mode")
            else:
                invalid["ui_mode"] = mode
            with self.subTest(mode=mode), self.assertRaises(RuntimeError):
                soak.validate_hour_result(invalid, observations, background=True)
        for key, value in (("visible_ui_qualification_eligible", True), ("checks", 0),
                           ("missing_window_checks", 1),
                           ("hidden_checks", -1), ("unexposed_checks", 360001),
                           ("missing_frame_checks", True), ("maximum_frame_age_ns", -1)):
            invalid = copy.deepcopy(native); invalid["ui_coverage"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(RuntimeError):
                soak.validate_hour_result(invalid, observations, background=True)

    def test_background_preserves_heartbeat_audio_peer_and_service_gates(self):
        native, observations = self.background_fixture()
        for label, mutation in (
                ("heartbeat stalled", lambda n: n.update(maximum_gui_heartbeat_gap_ns=2000000000)),
                ("no callbacks", lambda n: n.update(callbacks=0)),
                ("callback fault", lambda n: n.update(execution_deadline_misses=1)),
                ("driver discontinuity", lambda n: n["timing"][0].update(driver_position_discontinuities=1)),
                ("incomplete shutdown", lambda n: n.update(shutdown_completed=False)),
                ("unfinished recovery", lambda n: n.update(last_recovery_complete=False)),
                ("short measurement", lambda n: n.update(measured_wall_ms=3590000)),
                ("missing peer rewind", lambda n: n["peer_controls"].pop()),
                ("peer starvation hidden by A control", lambda n: next(
                    i for i in n["intervals"] if i["a_recovery"] and not i["b_recovery"]
                ).update(starved_b=256, starved_frames=256))):
            invalid = copy.deepcopy(native); mutation(invalid)
            with self.subTest(label=label), self.assertRaises(RuntimeError):
                soak.validate_hour_result(invalid, observations, background=True)
        for label, mutation in (
                ("service loss", lambda o: o.update(service_metrics_complete=False)),
                ("strict p99 boundary", lambda o: o["service_hops"].update(nearest_rank_p99_ms=4095)),
                ("missing phase", lambda o: o["chunk_phases"]["fields"].pop("native_graph_compute_ms"))):
            invalid = copy.deepcopy(observations); mutation(invalid)
            with self.subTest(label=label), self.assertRaises(RuntimeError):
                soak.validate_hour_result(native, invalid, background=True)

    def test_only_fresh_inference_throughout_the_hour_qualifies(self):
        native, observations = self.fixture()
        gates = soak.validate_hour_result(native, observations)
        self.assertEqual(gates["source_profile"], "short_replay")
        self.assertFalse(soak.live_qualified({"passed": True, "cleanup_proven": True,
                                              "native": native, "hour_gates": gates}, True))
        native, observations = self.fixture(fresh=True)
        gates = soak.validate_hour_result(native, observations)
        self.assertTrue(gates["fresh_inference_sustained"])
        self.assertGreater(gates["completed_replays"], 30)
        self.assertEqual(gates["minimum_fresh_nonopening_windows"], 15)
        for case in ("one_generation", "no_matching_start", "started_before_replay", "validated_after_replay"):
            invalid = copy.deepcopy(observations)
            for row in invalid["chunk_phases"]["hops"]:
                if case == "one_generation":
                    row["generation"] = 6
                elif case == "no_matching_start":
                    row.pop("matching_worker_start_ns")
                elif case == "started_before_replay":
                    row["matching_worker_start_ns"] = 1
                else:
                    row["validated_ns"] += 100000000000
            with self.subTest(case=case), self.assertRaisesRegex(RuntimeError, "lacks sustained fresh inference"):
                soak.validate_hour_result(native, invalid)
        observations["epochs"][6]["final"] = False
        with self.assertRaisesRegex(RuntimeError, "exact command/EOF binding"):
            soak.validate_hour_result(native, observations)

    def test_hour_screen_reuses_fresh_replay_and_timing_checks_without_qualification(self):
        native, observations = self.fixture(fresh=True, screen=True)
        evidence = soak.validate_hour_result(native, observations, screen=True)
        self.assertTrue(evidence["fresh_inference_sustained"])
        self.assertEqual((evidence["completed_replays"], evidence["peer_rewinds"]), (4, 1))
        self.assertFalse(soak.live_qualified({"passed": True, "cleanup_proven": True,
                                             "native": native, "hour_gates": evidence}, True))
        with self.assertRaisesRegex(RuntimeError, "incomplete/non-host hour"):
            soak.validate_hour_result(native, observations)
        legacy, legacy_observations = self.fixture(screen=True)
        with self.assertRaisesRegex(RuntimeError, "changed source/peer geometry"):
            soak.validate_hour_result(legacy, legacy_observations, screen=True)
        observations["inferred_service_hops"]["nearest_rank_p99_ms"] = 4095
        with self.assertRaisesRegex(RuntimeError, "p99"):
            soak.validate_hour_result(native, observations, screen=True)

    def test_disk_replay_screen_requires_the_opening_seek_and_fresh_windows(self):
        native, observations = self.fixture(fresh=True, screen=True, replay_windows=64)
        receipt = soak.validate_hour_result(native, observations, screen=True)
        self.assertEqual(receipt["fresh_nonopening_windows_by_complete_replay"], [34])
        self.assertFalse(soak.live_qualified({"passed": True, "cleanup_proven": True,
                                             "native": native, "hour_gates": receipt}, True))
        seek = native["controls"][0]
        seek["target_frame"] = 280800
        with self.assertRaisesRegex(RuntimeError, "requires its opening seek"):
            soak.validate_hour_result(native, observations, screen=True)
        seek["target_frame"] = 235 * 48000
        hops = [row for row in observations["chunk_phases"]["hops"] if row["generation"] == 6]
        self.assertEqual(len(hops), 34)
        for hop in hops[:3]:
            hop["inference_reused"] = True
        observations["inferred_service_hops"]["count"] -= 3
        for name, phase in observations["chunk_phases"]["fields"].items():
            if name != "overlap_ms":
                phase["count"] -= 3
        with self.assertRaisesRegex(RuntimeError, "lacks sustained fresh inference"):
            soak.validate_hour_result(native, observations, screen=True)

    def test_expanded_replay_requires_eleven_fresh_windows_in_every_complete_pass(self):
        native, observations = self.fixture(fresh=True, screen=True, replay_windows=23)
        receipt = soak.validate_hour_result(native, observations, screen=True)
        self.assertEqual(receipt["fresh_nonopening_windows_by_complete_replay"], [11, 11, 11])
        # One cached output in a complete pass remains a validated hop, but
        # cannot supply the eleventh fresh request required by this fixture.
        hop = next(row for row in observations["chunk_phases"]["hops"] if row["generation"] == 6)
        hop["inference_reused"] = True
        observations["inferred_service_hops"]["count"] -= 1
        for name, phase in observations["chunk_phases"]["fields"].items():
            if name != "overlap_ms":
                phase["count"] -= 1
        with self.assertRaisesRegex(RuntimeError, "lacks sustained fresh inference"):
            soak.validate_hour_result(native, observations, screen=True)
        native["setup"]["output_frames"] -= 1
        with self.assertRaisesRegex(RuntimeError, "changed source/peer geometry"):
            soak.validate_hour_result(native, observations, screen=True)

    def test_extended_replay_does_not_count_cached_hops_as_fresh_work(self):
        native, observations = self.fixture(fresh=True, screen=True, replay_windows=40)
        gates = soak.validate_hour_result(native, observations, screen=True)
        self.assertEqual(gates["fresh_nonopening_windows_by_complete_replay"], [23])
        for hop in observations["chunk_phases"]["hops"][:4]:
            hop["inference_reused"] = True
        observations["inferred_service_hops"]["count"] -= 4
        for name, phase in observations["chunk_phases"]["fields"].items():
            if name != "overlap_ms":
                phase["count"] -= 4
        with self.assertRaisesRegex(RuntimeError, "lacks sustained fresh inference"):
            soak.validate_hour_result(native, observations, screen=True)

    def test_openvino_hour_modes_require_exact_runtime_and_model(self):
        digest = hashlib.sha256(b"generated fixture").hexdigest()
        for mode, seconds in (("--live-stems-hour-screen", 540), ("--live-stems-hour", 3600)):
            with self.subTest(mode=mode):
                _, args = self.cli(mode, "--openvino-cpu", "--expected-runtime-sha256", digest)
                self.assertTrue(args.openvino_cpu)
                self.assertEqual(args.seconds, seconds)
                with self.assertRaises(SystemExit):
                    self.cli(mode, "--openvino-cpu")
        with self.assertRaises(SystemExit):
            self.cli("--live-stems", "--openvino-cpu", "--expected-runtime-sha256", digest)
        for screen in (False, True):
            mode = "live-stems-hour-screen" if screen else "live-stems-hour"
            with self.subTest(screen=screen):
                _, result, _, _, _ = self.live_watchdog_run(0, [.1], hour=not screen, screen=screen,
                    openvino_cpu=True, expected_runtime_sha256=digest)
                self.assertEqual(result["command"][1], "--" + mode + "-background")
                self.assertEqual(result["command"][11:13],
                                 [result["pins_before"][name]["path"] for name in ("runtime", "model")])
            for runtime, model, error in (("0" * 64, b"generated fixture", "runtime does not match"),
                                         (digest, b"wrong input", "exact model for the selected runtime")):
                with self.subTest(screen=screen, error=error):
                    _, result, _, _, _ = self.live_watchdog_run(0, [], hour=not screen, screen=screen,
                        openvino_cpu=True, expected_runtime_sha256=runtime, model_bytes=model, expect_launch=False)
                    self.assertRegex(result["error"], error)

    def test_openvino_controls_require_exact_visible_two_minute_mode(self):
        mode = ("--live-stems", "--active-controls", "--openvino-cpu")
        pin = ("--expected-runtime-sha256", "1" * 64)
        _, args = self.cli(*mode, *pin)
        self.assertEqual(args.seconds, 120)
        for extra in (("--background",), ("--normal-redraw",), ("--seconds", "121")):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                self.cli(*mode, *pin, *extra)
        with self.assertRaises(SystemExit):
            self.cli(*mode)

    def test_openvino_controls_use_cpu_phase_schema_and_strict_tail(self):
        native, observations = self.controls_fixture()
        native["configuration"] = {"backend": "cpu", "threads": 4}
        for key in soak.OPENVINO_ABSENT_PHASES:
            observations["chunk_phases"]["fields"][key] = {"count": 0}
        self.assertEqual(soak.validate_active_controls(native, observations, openvino_cpu=True)["actions"], 16)
        for invalid in (
            {"inferred_service_hops": {"count": 21, "nearest_rank_p99_ms": 4095}},
            {"service_hops": observations["service_hops"] | {"nearest_rank_p99_ms": 4095}},
            {"chunk_phases": {"fields": observations["chunk_phases"]["fields"] |
                              {"native_graph_compute_ms": {"count": 21}}}},
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(RuntimeError, "strict service p99"):
                soak.validate_active_controls(native, observations | invalid, openvino_cpu=True)
        runtime = b"generated OpenVINO fixture"
        digest = hashlib.sha256(runtime).hexdigest()
        _, result, _, _, _ = self.live_watchdog_run(0, [.1], completed_controls=(native, observations),
            runtime_bytes=runtime, expected_runtime_sha256=digest, openvino_cpu=True, completed_exit=1)
        self.assertEqual(result["command"][1], "--live-stems-controls")
        self.assertEqual(result["active_controls"]["actions"], 16)
        self.assertTrue(result["pins_unchanged"])

    def test_openvino_hour_requires_an_hour_readiness_receipt(self):
        with tempfile.TemporaryDirectory() as area:
            path = Path(area) / "ready.json"
            record = self.readiness_record()
            for invalid in (None, 540, 3600.0):
                with self.subTest(duration=invalid):
                    path.write_text(json.dumps(record | {"requested_seconds": invalid}))
                    with self.assertRaisesRegex(RuntimeError, "Fresh readiness"):
                        soak.live_readiness(path, "fixture-run", requested_seconds=3600)
            path.write_text(json.dumps(record | {"requested_seconds": 3600}))
            self.assertEqual(soak.live_readiness(path, "fixture-run", requested_seconds=3600)["record"]["requested_seconds"], 3600)

    def test_openvino_hour_preserves_visible_fresh_latency_gate(self):
        native, observations = self.fixture(fresh=True, replay_windows=40)
        native["configuration"] = {"backend": "cpu", "threads": 4}
        for name in soak.OPENVINO_ABSENT_PHASES:
            observations["chunk_phases"]["fields"][name]["count"] = 0
        result = soak.validate_hour_result(native, observations, openvino_cpu=True)
        receipt = {"passed": True, "cleanup_proven": True, "native": native, "hour_gates": result}
        self.assertTrue(result["fresh_inference_sustained"])
        self.assertTrue(soak.live_qualified(receipt, True))
        self.assertFalse(soak.live_qualified(receipt, False))
        for field in ("inferred_service_hops", "service_hops"):
            with patch.dict(observations[field], nearest_rank_p99_ms=4095), self.assertRaisesRegex(RuntimeError, "p99"):
                soak.validate_hour_result(native, observations, openvino_cpu=True)
        with patch.dict(native["configuration"], threads=2), self.assertRaisesRegex(RuntimeError, "configuration"):
            soak.validate_hour_result(native, observations, openvino_cpu=True)

    def test_openvino_screen_preserves_timing_and_retained_opening_proof(self):
        native, observations = self.fixture(fresh=True, screen=True, replay_windows=40)
        native["configuration"] = {"backend": "cpu", "threads": 4}
        for name in soak.OPENVINO_ABSENT_PHASES:
            observations["chunk_phases"]["fields"][name]["count"] = 0
        control = next(row for row in native["controls"] if row.get("kind") == "replay_recovery")
        control.update(recovered_source_frame=256, recovered_cursor_observed_ns=control["issued_ns"] + 1_000_000)
        opening = observations["epochs"][control["previous_generation"] + 1]
        opening.update(target=soak.RETAINED_OPENING_FRAMES, validated_contiguous=True, converter_complete=True)
        result = soak.validate_hour_result(native, observations, screen=True, openvino_cpu=True)
        self.assertEqual(result["minimum_fresh_nonopening_windows"], 23)
        for invalid in (dict(target=soak.RETAINED_OPENING_FRAMES - 1), dict(validated_contiguous=False),
                        dict(converter_complete=False)):
            with self.subTest(invalid=invalid), patch.dict(opening, invalid), self.assertRaisesRegex(RuntimeError, "exact command/EOF"):
                soak.validate_hour_result(native, observations, screen=True, openvino_cpu=True)
        with patch.dict(control, recovered_source_frame=soak.RETAINED_OPENING_FRAMES + 1), self.assertRaisesRegex(RuntimeError, "exact command/EOF"):
            soak.validate_hour_result(native, observations, screen=True, openvino_cpu=True)
        with patch.dict(native["configuration"], backend="vulkan"), self.assertRaisesRegex(RuntimeError, "configuration"):
            soak.validate_hour_result(native, observations, screen=True, openvino_cpu=True)
        for field in ("inferred_service_hops", "service_hops"):
            with patch.dict(observations[field], nearest_rank_p99_ms=4095), self.assertRaisesRegex(RuntimeError, "p99"):
                soak.validate_hour_result(native, observations, screen=True, openvino_cpu=True)
        phase = observations["chunk_phases"]["fields"]["native_graph_compute_ms"]
        with patch.dict(phase, count=1), self.assertRaisesRegex(RuntimeError, "backend-phase"):
            soak.validate_hour_result(native, observations, screen=True, openvino_cpu=True)

    def test_public_qualification_gate_never_promotes_background_or_missing_cleanup(self):
        native, observations = self.fixture(fresh=True)
        gates = soak.validate_hour_result(native, observations)
        result = {"passed": True, "cleanup_proven": True, "ui_mode": "visible",
                  "native": native, "hour_gates": gates}
        self.assertTrue(soak.live_qualified(result, True))
        self.assertFalse(soak.live_qualified(result, False))
        for key in ("passed", "cleanup_proven", "hour_gates"):
            invalid = copy.deepcopy(result); invalid[key] = False
            with self.subTest(key=key):
                self.assertFalse(soak.live_qualified(invalid, True))
        for location in ("wrapper", "native", "hour_gates"):
            invalid = copy.deepcopy(result)
            if location == "wrapper":
                invalid["ui_mode"] = "background"
            elif location == "native":
                invalid["native"]["ui_mode"] = "background"
            else:
                invalid["hour_gates"]["visible_ui_qualification_eligible"] = False
            with self.subTest(location=location):
                self.assertFalse(soak.live_qualified(invalid, True))
        native, observations = self.background_fixture()
        result.update(ui_mode="background", native=native,
                      hour_gates=soak.validate_hour_result(native, observations, background=True))
        self.assertFalse(soak.live_qualified(result, True, background=True))
        # Changing both labels must not erase the retained non-UI gate marker.
        result["ui_mode"] = result["native"]["ui_mode"] = "visible"
        self.assertFalse(soak.live_qualified(result, True))

    def test_actual_peer_cursor_first_due_after_75_second_preparation(self):
        native, observations = self.fixture()
        result = soak.validate_hour_result(native, observations)
        self.assertEqual(result["peer_rewinds"], 8)
        self.assertEqual((native["peer_controls"][0]["output_begin"] - native["measurement_begin_output_frame"]) / 48000, 345)
        self.assertEqual(result["service_hops_at_or_above_target"], 1)
        native["peer_controls"][0]["output_begin"] += 75 * 48000
        with self.assertRaises(RuntimeError):
            soak.validate_hour_result(native, observations)

    def test_independent_and_overlapping_control_accounting(self):
        native, observations = self.fixture()
        # An A-only recovery cannot hide B starvation.
        a = next(i for i in native["intervals"] if i["a_recovery"] and not i["b_recovery"])
        a.update(starved_b=256, starved_frames=256)
        with self.assertRaises(RuntimeError):
            soak.validate_hour_result(native, observations)
        native, observations = self.fixture()
        # Nor can a B-only rewind hide A starvation.
        b = next(i for i in native["intervals"] if i["b_recovery"] and not i["a_recovery"])
        b.update(starved_a=256, starved_frames=256)
        with self.assertRaises(RuntimeError):
            soak.validate_hour_result(native, observations)
        native, observations = self.fixture(overlap=True)
        # B's due cursor is unchanged when A is already recovering. Both control
        # edges partition the overlap without exempting either steady neighbor.
        overlap = next(i for i in native["intervals"] if i["b_recovery"])
        overlap.update(a_recovery=True, starved_a=256, starved_b=512, starved_frames=768)
        native["control_starved_frames"] = 768
        soak.validate_hour_result(native, observations)
        overlap["a_recovery"] = False
        with self.assertRaises(RuntimeError):
            soak.validate_hour_result(native, observations)

    def test_strict_nearest_rank_gate_all_phases_and_no_loss(self):
        native, observations = self.fixture()
        for values in ([3000] * 197 + [5000] * 3, [4095] * 200):
            invalid = copy.deepcopy(observations)
            invalid["service_hops"].update(soak.duration_stats(values))
            with self.assertRaises(RuntimeError):
                soak.validate_hour_result(native, invalid)
        for key in soak.LIVE_PHASE_NAMES:
            invalid = copy.deepcopy(observations)
            invalid["chunk_phases"]["fields"][key]["count"] -= 1
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                soak.validate_hour_result(native, invalid)
        observations["service_metrics_complete"] = False
        with self.assertRaises(RuntimeError):
            soak.validate_hour_result(native, observations)

    def test_cached_hops_cannot_hide_a_failed_fresh_inference_tail(self):
        native, observations = self.fixture()
        observations["service_hops"].update(soak.duration_stats([1] * 195 + [3000] * 5))
        observations["inferred_service_hops"] = soak.duration_stats([3000] * 5)
        for key in soak.LIVE_PHASE_NAMES:
            if key != "overlap_ms":
                observations["chunk_phases"]["fields"][key].update(count=5, present_for_all_chunks=False)
        soak.validate_hour_result(native, observations)
        observations["service_hops"].update(soak.duration_stats([1] * 195 + [3000] * 4 + [4095]))
        observations["inferred_service_hops"] = soak.duration_stats([3000] * 4 + [4095])
        with self.assertRaises(RuntimeError):
            soak.validate_hour_result(native, observations)

    def test_cached_target_with_late_preroll_fails_inference_timing(self):
        native, observations = self.fixture()
        ordinary = [3000] * 5
        observations["inferred_service_hops"] = soak.duration_stats(ordinary)
        for key, phase in observations["chunk_phases"]["fields"].items():
            if key != "overlap_ms":
                phase.update(count=5, present_for_all_chunks=False)
        for preroll_ms in (4094, 4095):
            with self.subTest(preroll=preroll_ms):
                observations["service_hops"].update(soak.duration_stats([1] * 194 + ordinary + [preroll_ms]))
                observations["inference_dependent_service_hops"] = soak.duration_stats(ordinary + [preroll_ms])
                if preroll_ms < 4095:
                    soak.validate_hour_result(native, observations)
                else:
                    with self.assertRaisesRegex(RuntimeError, "p99"):
                        soak.validate_hour_result(native, observations)

    def test_hour_bounds_and_health_fail_closed(self):
        self.assertEqual(soak.live_evidence_limits(True), (65536, 64 * 1024**2))
        self.assertEqual(soak.live_evidence_limits(False), (16384, 32 * 1024**2))
        self.assertEqual(soak.live_required_free_bytes(3600, True), 3685015552)
        native, observations = self.fixture()
        for mutation in (lambda n: n["samples"].extend([n["samples"][0]] * 3),
                         lambda n: n["setup"].update(output_frames=1123200),
                         lambda n: n["setup"].update(input_frames=1031939),
                         lambda n: n.update(measured_wall_ms=3590000),
                         lambda n: n["timing"][0].update(driver_recovery_flags=1),
                         lambda n: n["timing"][0].update(driver_position_discontinuities=1),
                         lambda n: n["peer_controls"][0].update(settled_ns=n["peer_controls"][0]["issued_ns"] + 1999999999),
                         lambda n: n.update(cancelled=True), lambda n: n.update(shutdown_completed=False)):
            invalid = copy.deepcopy(native); mutation(invalid)
            with self.assertRaises(RuntimeError):
                soak.validate_hour_result(invalid, observations)

    def test_exact_observation_line_byte_and_line_length_bounds(self):
        setup = {"input_frames": 17, "output_frames": 19, "factory_entry_ns": 1,
                 "input_captured_ns": 2, "count_complete_ns": 3, "factory_committed_ns": 4}
        native = {"mode": "live-stems-hour", "setup": setup, "controls": [],
                  "load_issued_ns": 5, "first_advance_observed_ns": 7,
                  "observation_counters": {"producer_finished": True, "dropped": 0,
                                           "invalid_clock_reads": 0, "attempted": 65535, "retained": 65535}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.jsonl"
            with path.open("w") as stream:
                stream.write(json.dumps({"type": "setup", "context": setup}) + "\n")
                for ordinal in range(1, 65536):
                    stream.write(json.dumps({"kind": 1, "ordinal": ordinal, "observed_ns": ordinal,
                                             "telemetry_dropped_present": False}) + "\n")
            soak.summarize_live_observations(path, native)
            with path.open("a") as stream:
                stream.write("{}\n")
            with self.assertRaisesRegex(RuntimeError, "record limit"):
                soak.summarize_live_observations(path, native)
            path.write_bytes(b" " * 4096 + b"\n")
            with self.assertRaisesRegex(RuntimeError, "oversized"):
                soak.summarize_live_observations(path, native)
            with path.open("wb") as stream:
                stream.truncate(64 * 1024**2 + 1)
            with self.assertRaisesRegex(RuntimeError, "exceeds its bound"):
                soak.summarize_live_observations(path, native)


if __name__ == "__main__":
    unittest.main()
