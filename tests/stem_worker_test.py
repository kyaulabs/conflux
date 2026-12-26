#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Behavior tests for the M0 supervisor, requiring neither model nor GPU."""

from concurrent.futures import Future
from contextlib import ExitStack
import gc
import hashlib
import io
import json
import os
import signal
from pathlib import Path
from runpy import run_path
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave
import warnings
import weakref

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.stems.export import _PinnedFile
from tools.stems.worker import (CHANNELS, HOP, OVERLAP, RATE, STEMS, WINDOW,
                                NativeRuntime, StemWorker, _CACHE_PCM_BYTES, _InferenceCancelled, _SEEK_CACHE_WINDOWS)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "benchmarks"))
from stem_worker import Load


def fixture(path, frames, phase=0):
    index = np.arange(frames, dtype=np.int64)
    audio = np.column_stack((((index + phase) % 30001) - 15000,
                             ((index * 7 + phase) % 21001) - 9000)).astype("<i2")
    with wave.open(str(path), "wb") as stream:
        stream.setparams((CHANNELS, 2, RATE, frames, "NONE", "not compressed"))
        stream.writeframes(audio.tobytes())
    return audio.astype(np.float32) / 32768


def separated(samples):
    # Asymmetric stereo, source gains and position-dependent output expose
    # channel/source transposes and incorrect overlap weights or source grids.
    gains = np.arange(1, 5, dtype=np.float32)[:, None, None] / 4
    ramp = np.arange(WINDOW, dtype=np.float32)[None, :, None] / WINDOW
    return (samples[None] * gains + ramp * np.array([0.1, -0.2], dtype=np.float32)).astype(np.float32)


class FakeRuntime:
    def __init__(self, blocked=False, fail=False):
        self.blocked = blocked
        self.fail = fail
        self.condition = threading.Condition()
        self.calls = 0
        self.starts = 0
        self.gate = threading.Semaphore(0)
        self.aborted = False
        self.closed = False

    def start(self):
        self.starts += 1
        return {"event": "ready", "sample_rate": RATE, "channels": CHANNELS,
                "segment_frames": WINDOW, "stems": list(STEMS), "pid": 1}

    def infer(self, samples, request_id):
        with self.condition:
            self.calls += 1
            self.condition.notify_all()
        if self.blocked and not self.gate.acquire(timeout=4):
            raise TimeoutError("test did not release fake inference")
        if self.fail or self.aborted:
            raise RuntimeError("injected runtime fault")
        return separated(samples), {"elapsed_ms": 1.0, "id": request_id}

    def wait_call(self, count):
        with self.condition:
            return self.condition.wait_for(lambda: self.calls >= count, timeout=3)

    def release(self, count=1):
        for _ in range(count):
            self.gate.release()

    def abort(self):
        self.aborted = True
        self.release()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()


class CancellableRuntime(FakeRuntime):
    def __init__(self):
        super().__init__()
        self.cancelled = threading.Event()
        self.acknowledge = threading.Event()
        self.cancelled_ids = []

    def cancel_inference(self, request_id):
        self.cancelled_ids.append(request_id)
        self.cancelled.set()

    def infer(self, samples, request_id):
        if request_id == 1:
            if not self.acknowledge.wait(4) or not self.cancelled.is_set():
                raise RuntimeError("test did not acknowledge obsolete request cancellation")
            raise _InferenceCancelled
        return super().infer(samples, request_id)


class RecordingRuntime(FakeRuntime):
    def __init__(self):
        super().__init__()
        self.inputs = []

    def infer(self, samples, request_id):
        self.inputs.append(samples.copy())
        return super().infer(samples, request_id)


class NativeRuntimeDiagnosticsTest(unittest.TestCase):
    def test_keeps_ready_stderr_when_stdout_reaches_eof_first(self):
        with (tempfile.TemporaryFile() as diagnostic,
              tempfile.TemporaryFile() as stdout,
              tempfile.TemporaryFile() as stderr):
            stderr.write(b"previous diagnostic line\nreconstruction failed\n")
            stderr.seek(0)
            runtime = NativeRuntime.__new__(NativeRuntime)
            runtime.process = SimpleNamespace(stdout=stdout, stderr=stderr)
            runtime.timeout = 5
            runtime.max_stderr_bytes = 22
            runtime._stderr_tail = bytearray()
            runtime.stderr = diagnostic
            runtime.buffer = bytearray()
            runtime.selector = Mock()
            runtime.selector.select.return_value = [(SimpleNamespace(fileobj=stream), 1)
                                                    for stream in (stdout, stderr)]

            with self.assertRaisesRegex(RuntimeError, "reconstruction failed"):
                runtime._receive_bounded()
            diagnostic.seek(0)
            self.assertEqual(diagnostic.read(), b"reconstruction failed\n")
            runtime.selector.select.assert_called_once()


class NativeRuntimeConstructionTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="conflux-native-init-test-")
        self.root = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)

    def test_bundled_openvino_uses_supervisor_python(self):
        installed = self.root / "installed"
        installed.mkdir()
        worker_path = installed / "worker.py"
        worker_path.write_bytes(Path(sys.modules[NativeRuntime.__module__].__file__).read_bytes())
        runtime_type = run_path(str(worker_path))["NativeRuntime"]
        runtime_path = installed / "conflux-stem-runtime-openvino"
        runtime_path.write_text(f"""#!/usr/bin/env python3
import json
import sys
print(json.dumps({{"event": "ready", "sample_rate": {RATE}, "channels": {CHANNELS},
                  "segment_frames": {WINDOW}, "stems": {list(STEMS)!r},
                  "interpreter": sys.executable}}), flush=True)
sys.stdin.readline()
""")
        runtime_path.chmod(0o700)

        system_bin = self.root / "system-bin"
        system_bin.mkdir()
        other_python = system_bin / "python3"
        other_python.write_text("#!/bin/sh\nexit 78\n")
        other_python.chmod(0o700)
        with patch.dict(os.environ, {"PATH": str(system_bin)}):
            runtime = runtime_type(runtime_path, self.root / "model", "cpu", 1, 2)
            try:
                self.assertEqual(runtime.start()["interpreter"], sys.executable)
            finally:
                runtime.close()
        self.assertEqual(runtime.shutdown_result, {"exit_code": 0, "kill_requested": False})

    def resources(self):
        # Keep strong references after the failed constructor, so GC/finalizers
        # cannot hide a missing explicit cleanup in NativeRuntime.__init__.
        real_directory = tempfile.TemporaryDirectory
        created = []
        def make_directory(*args, **kwargs):
            directory = real_directory(*args, dir=self.root, **kwargs)
            created.append(directory)
            self.addCleanup(directory.cleanup)
            return directory
        actions = []
        child = Mock()
        child.stdin, child.stdout = io.BytesIO(), io.BytesIO()
        self.addCleanup(child.stdin.close)
        self.addCleanup(child.stdout.close)
        child.poll.return_value = None
        child.kill.side_effect = lambda: actions.append("kill")
        def wait(*, timeout):
            actions.append("wait")
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 2)
            return -9
        child.wait.side_effect = wait
        launch = Mock(return_value=child)
        return make_directory, created, child, actions, launch

    def assert_files_cleaned(self, created, launch):
        self.assertEqual(len(created), 1)
        self.assertFalse(Path(created[0].name).exists(), "failed startup retained its temporary directory")
        self.assertTrue(launch.call_args.kwargs["stderr"].closed, "failed startup retained its stderr file")

    def assert_child_cleaned(self, child, actions):
        child.kill.assert_called_once_with()
        child.wait.assert_called_once()
        self.assertEqual(actions, ["kill", "wait"], "startup cleanup must terminate and reap the owned child")
        self.assertTrue(child.stdin.closed, "failed startup retained child stdin")
        self.assertTrue(child.stdout.closed, "failed startup retained child stdout")

    def test_selector_creation_failure_reaps_spawned_child_and_closes_resources(self):
        factory, created, child, actions, launch = self.resources()
        original = OSError("injected selector allocation failure")
        with patch("tools.stems.worker.tempfile.TemporaryDirectory", side_effect=factory), \
             patch("tools.stems.worker.subprocess.Popen", launch), \
             patch("tools.stems.worker.selectors.DefaultSelector", side_effect=original) as selector:
            with self.assertRaises(OSError) as caught:
                NativeRuntime("unused-runtime", "unused-model", "cpu", 1, 2)
        self.assertIs(caught.exception, original)
        launch.assert_called_once()
        selector.assert_called_once_with()
        self.assert_child_cleaned(child, actions)
        self.assert_files_cleaned(created, launch)

    def test_selector_registration_failure_reaps_spawned_child_and_closes_selector(self):
        factory, created, child, actions, launch = self.resources()
        original = OSError("injected selector registration failure")
        selector = Mock()
        selector.register.side_effect = original
        with patch("tools.stems.worker.tempfile.TemporaryDirectory", side_effect=factory), \
             patch("tools.stems.worker.subprocess.Popen", launch), \
             patch("tools.stems.worker.selectors.DefaultSelector", return_value=selector):
            with self.assertRaises(OSError) as caught:
                NativeRuntime("unused-runtime", "unused-model", "cpu", 1, 2)
        self.assertIs(caught.exception, original)
        selector.register.assert_called_once()
        self.assertIs(selector.register.call_args.args[0], child.stdout)
        selector.close.assert_called_once_with()
        self.assert_child_cleaned(child, actions)
        self.assert_files_cleaned(created, launch)

    def test_popen_failure_closes_stderr_and_temporary_directory_without_selector(self):
        factory, created, child, actions, launch = self.resources()
        original = OSError("injected process creation failure")
        launch.side_effect = original
        with patch("tools.stems.worker.tempfile.TemporaryDirectory", side_effect=factory), \
             patch("tools.stems.worker.subprocess.Popen", launch), \
             patch("tools.stems.worker.selectors.DefaultSelector") as selector:
            with self.assertRaises(OSError) as caught:
                NativeRuntime("unused-runtime", "unused-model", "cpu", 1, 2)
        self.assertIs(caught.exception, original)
        launch.assert_called_once()
        selector.assert_not_called()
        child.kill.assert_not_called()
        child.wait.assert_not_called()
        self.assertEqual(actions, [])
        self.assert_files_cleaned(created, launch)

    def test_selector_cleanup_failure_preserves_startup_error_and_cleans_other_resources(self):
        factory, created, child, actions, launch = self.resources()
        original = OSError("injected selector registration failure")
        selector = Mock()
        selector.register.side_effect = original
        selector.close.side_effect = OSError("injected selector cleanup failure")
        with patch("tools.stems.worker.tempfile.TemporaryDirectory", side_effect=factory), \
             patch("tools.stems.worker.subprocess.Popen", launch), \
             patch("tools.stems.worker.selectors.DefaultSelector", return_value=selector):
            with self.assertRaises(OSError) as caught:
                NativeRuntime("unused-runtime", "unused-model", "cpu", 1, 2)
        self.assertIs(caught.exception, original)
        selector.register.assert_called_once()
        selector.close.assert_called_once_with()
        self.assert_child_cleaned(child, actions)
        self.assert_files_cleaned(created, launch)


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="conflux-stem-test-")
        self.root = Path(self.directory.name)
        self.model = self.root / "model.gguf"
        self.model.write_bytes(b"fake model identity")
        self.path = self.root / "source.wav"
        self.audio = fixture(self.path, 2 * HOP + 137)
        self.workers = []

    def tearDown(self):
        for worker in self.workers:
            worker.close(timeout=0.05)
        self.directory.cleanup()

    def worker(self, fake=None, *, runtime="fake-runtime", **kwargs):
        fake = fake or FakeRuntime()
        worker = StemWorker(runtime, self.model,
                            _backend_factory=lambda *_: fake, **kwargs)
        self.workers.append(worker)
        return worker, fake

    def event(self, worker, name, generation=None, timeout=4):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            event = worker.poll(0.1)
            if event is not None:
                if event["event"] == "error" and name != "error":
                    self.fail(f"worker error: {event}")
                if event["event"] == name and (generation is None or event["generation"] == generation):
                    return event
        self.fail(f"no {name} event for generation {generation}")

    def test_verified_model_pin_is_reused_and_rejects_replacement(self):
        with ExitStack() as stack:
            model_pin = _PinnedFile(self.model, 1024, stack, None, time.monotonic() + 3)
            worker, backend = self.worker(_model_pin=model_pin)
            try:
                with patch("tools.stems.worker._open_model",
                           side_effect=AssertionError("verified pin must avoid a duplicate model scan")):
                    generation = worker.load(self.path)
                    ready = self.event(worker, "runtime_ready", generation)
                    self.assertEqual(ready["model_id"], hashlib.sha256(self.model.read_bytes()).hexdigest())
                    self.assertEqual(ready["model_id"], model_pin.digest)
            finally:
                worker.close()
            self.assertEqual(backend.starts, 1)
            self.assertTrue(backend.closed)

            replacement = self.root / "replacement.gguf"
            replacement.write_bytes(self.model.read_bytes())
            replacement.replace(self.model)
            worker, backend = self.worker(_model_pin=model_pin)
            try:
                generation = worker.load(self.path)
                failure = self.event(worker, "error", generation)
                self.assertIn("model changed", failure["message"])
                self.assertEqual(backend.starts, 0)
            finally:
                worker.close()

    def test_pinned_model_change_during_native_start_fails_and_closes_backend(self):
        with ExitStack() as stack:
            model_pin = _PinnedFile(self.model, 1024, stack, None, time.monotonic() + 3)

            class ChangingRuntime(FakeRuntime):
                def start(backend):
                    self.model.write_bytes(b"changed during native startup")
                    return super().start()

            worker, backend = self.worker(ChangingRuntime(), _model_pin=model_pin)
            try:
                generation = worker.load(self.path)
                failure = self.event(worker, "error", generation)
                self.assertIn("model changed during runtime loading", failure["message"])
            finally:
                worker.close()
            self.assertEqual(backend.starts, 1)
            self.assertTrue(backend.closed)

    def test_pinned_executable_change_during_start_rejects_backend(self):
        runtime = self.root / "runtime"
        runtime.write_bytes(b"verified executable for the native owner")
        with ExitStack() as stack:
            deadline = time.monotonic() + 3
            model_pin = _PinnedFile(self.model, 1024, stack, None, deadline)
            runtime_pin = _PinnedFile(runtime, 1024, stack, None, deadline)

            class ChangingRuntime(FakeRuntime):
                def start(backend):
                    runtime.write_bytes(b"executable changed during startup")
                    return super().start()

            worker, backend = self.worker(ChangingRuntime(), runtime=runtime,
                                          _model_pin=model_pin, _runtime_pin=runtime_pin)
            try:
                generation = worker.load(self.path)
                failure = self.event(worker, "error", generation)
                self.assertIn("runtime changed during startup", failure["message"])
                self.assertEqual(worker.statistics()["ready_count"], 0)
            finally:
                worker.close()
            self.assertEqual(backend.starts, 1)
            self.assertTrue(backend.closed)

    def collect(self, worker, generation):
        chunks = []
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            item = worker.poll(0.1)
            if item is None or item["generation"] != generation:
                continue
            self.assertNotEqual(item["event"], "error", item)
            if item["event"] == "chunk":
                chunks.append(item)
            if item["event"] == "complete":
                return chunks
        self.fail("worker did not complete")

    def test_coverage_channels_normalization_overlap_and_tail(self):
        worker, fake = self.worker()
        generation = worker.load(self.path)
        source = self.event(worker, "source_ready", generation)
        chunks = self.collect(worker, generation)
        self.assertEqual([item["frame_start"] for item in chunks], [0, HOP, 2 * HOP])
        self.assertEqual([item["frames"] for item in chunks], [HOP, HOP, 137])
        self.assertEqual(fake.starts, 1)
        self.assertEqual(fake.calls, 3)
        audio = np.concatenate([item["samples"] for item in chunks], axis=1)
        self.assertEqual(audio.shape, (4, len(self.audio), 2))
        mean, std = np.float32(source["mean"]), np.float32(source["std"])
        mono = self.audio.astype(np.float64).mean(axis=1)
        self.assertAlmostEqual(float(mean), float(mono.mean()), places=7)
        self.assertAlmostEqual(float(std), float(mono.std(ddof=1)), places=7)
        # Independent scalar oracle at both sides of each overlap/window edge.
        positions = [0, 1, HOP - 1, HOP, HOP + 1, HOP + OVERLAP - 1,
                     HOP + OVERLAP, 2 * HOP - 1, 2 * HOP, len(self.audio) - 1]
        for position in positions:
            expected = np.zeros((4, 2), dtype=np.float64)
            denominator = 0.0
            for start in range(0, position + 1, HOP):
                local = position - start
                if local >= WINDOW:
                    continue
                weight = min(local + 1, WINDOW - local) / (WINDOW // 2)
                normalized = (self.audio[position] - mean) / std
                prediction = normalized[None] * np.arange(1, 5)[:, None] / 4
                prediction += local / WINDOW * np.array([0.1, -0.2])
                expected += prediction * weight
                denominator += weight
            expected = expected / denominator * std + mean
            np.testing.assert_allclose(audio[:, position], expected, atol=2e-7)
        self.assertTrue(all(worker.is_current(chunk) for chunk in chunks))

    def test_f32_matches_pcm16_windows_reconstruction_and_tail(self):
        raw = self.root / "equivalent.f32"
        self.audio.astype("<f4").tofile(raw)
        fake = RecordingRuntime()
        worker, _ = self.worker(fake)
        legacy_generation = worker.load(self.path)
        legacy_source = self.event(worker, "source_ready", legacy_generation)
        legacy = self.collect(worker, legacy_generation)
        legacy_inputs = fake.inputs[:]
        fake.inputs.clear()
        generation = worker.load_f32(raw)
        source = self.event(worker, "source_ready", generation)
        chunks = self.collect(worker, generation)
        self.assertEqual(source["source_format"], "f32le")
        self.assertEqual(source["source_id"], hashlib.sha256(raw.read_bytes()).hexdigest())
        self.assertEqual(source["source_frames"], len(self.audio))
        self.assertEqual((source["mean"], source["std"]), (legacy_source["mean"], legacy_source["std"]))
        self.assertEqual([chunk["frame_start"] for chunk in chunks], [0, HOP, 2 * HOP])
        self.assertEqual([chunk["frames"] for chunk in chunks], [HOP, HOP, 137])
        self.assertEqual(len(fake.inputs), len(legacy_inputs))
        for actual, expected in zip(fake.inputs, legacy_inputs):
            np.testing.assert_array_equal(actual, expected)
        for actual, expected in zip(chunks, legacy):
            self.assertEqual(actual["source_format"], "f32le")
            np.testing.assert_array_equal(actual["samples"], expected["samples"])
        self.assertEqual(fake.starts, 1)

    def test_f32_preserves_headroom_and_single_frame_constant(self):
        values = (self.audio * np.float32(4) + np.float32(1.25)).astype("<f4")
        raw = self.root / "headroom.f32"
        values.tofile(raw)
        fake = RecordingRuntime()
        worker, _ = self.worker(fake)
        generation = worker.load_f32(raw)
        source = self.event(worker, "source_ready", generation)
        chunks = self.collect(worker, generation)
        mono = values.astype(np.float64).mean(axis=1)
        self.assertAlmostEqual(source["mean"], float(mono.mean()), delta=1e-6)
        self.assertAlmostEqual(source["std"], float(mono.std(ddof=1) + 1e-8), delta=1e-6)
        restored = fake.inputs[0] * np.float32(source["std"]) + np.float32(source["mean"])
        np.testing.assert_allclose(restored, values[:WINDOW], rtol=1e-6, atol=2e-6)
        self.assertGreater(float(restored.max()), 1)
        self.assertGreater(float(np.concatenate([chunk["samples"] for chunk in chunks], axis=1).max()), 1)
        raw = self.root / "constant.f32"
        np.full((1, CHANNELS), 3.25, dtype="<f4").tofile(raw)
        generation = worker.load_f32(raw)
        source = self.event(worker, "source_ready", generation)
        chunks = self.collect(worker, generation)
        self.assertEqual(source["mean"], 3.25)
        self.assertEqual(source["std"], float(np.float32(1e-8)))
        self.assertEqual(sum(chunk["frames"] for chunk in chunks), 1)
        np.testing.assert_array_equal(chunks[0]["samples"], np.full((4, 1, CHANNELS), 3.25, dtype=np.float32))
        self.assertTrue(all(np.isfinite(value).all() for value in fake.inputs))

    def test_f32_seeks_reuse_format_statistics_and_exact_grid(self):
        raw = self.root / "seeks.f32"
        self.audio.astype("<f4").tofile(raw)
        worker, fake = self.worker()
        baseline = self.collect(worker, worker.load_f32(raw))
        continuous = np.concatenate([item["samples"] for item in baseline], axis=1)
        for frame in [HOP + 17, 21, 2 * HOP + 7, len(self.audio)]:
            generation = worker.seek(frame)
            source = self.event(worker, "source_ready", generation)
            self.assertTrue(source["reused"])
            self.assertEqual(source["source_format"], "f32le")
            chunks = self.collect(worker, generation)
            if frame == len(self.audio):
                self.assertEqual(chunks, [])
            else:
                self.assertEqual(chunks[0]["frame_start"], frame)
                np.testing.assert_array_equal(np.concatenate([item["samples"] for item in chunks], axis=1),
                                              continuous[:, frame:])
        self.assertEqual(fake.starts, 1)

    def test_f32_cancel_discards_active_result_and_seek_preserves_format(self):
        raw = self.root / "cancel.f32"
        self.audio.astype("<f4").tofile(raw)
        worker, fake = self.worker(FakeRuntime(blocked=True))
        old = worker.load_f32(raw)
        self.assertTrue(fake.wait_call(1))
        cancelled = worker.cancel()
        self.assertGreater(cancelled, old)
        latest = worker.seek(HOP + 7)
        fake.release()
        self.assertEqual(self.event(worker, "discarded", old)["request_id"], 1)
        source = self.event(worker, "source_ready", latest)
        self.assertTrue(source["reused"])
        self.assertEqual(source["source_format"], "f32le")
        self.assertTrue(fake.wait_call(2))
        fake.release(2)
        chunk = self.event(worker, "chunk", latest)
        self.assertEqual(chunk["frame_start"], HOP + 7)
        self.assertEqual(chunk["source_format"], "f32le")
        self.assertEqual(chunk["request_id"], 3)
        self.assertTrue(worker.is_current(chunk))
        worker.cancel()
        self.assertFalse(worker.is_current(chunk))
        fake.release()

    def test_f32_rejects_finite_backend_output_that_overflows_reconstruction(self):
        class HugeFiniteRuntime(FakeRuntime):
            def infer(self, samples, request_id):
                output, metrics = super().infer(samples, request_id)
                output.fill(np.finfo(np.float32).max)
                self.backend_output_finite = bool(np.isfinite(output).all())
                return output, metrics
        raw = self.root / "reconstruction-overflow.f32"
        (self.audio * np.float32(16)).astype("<f4").tofile(raw)
        worker, fake = self.worker(HugeFiniteRuntime())
        # Intentional finite arithmetic overflow must become an error, never a
        # queued chunk. Suppress only this fixture's expected NumPy warning.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            generation = worker.load_f32(raw)
            source = self.event(worker, "source_ready", generation)
            self.assertGreater(source["std"], 1)
            error = self.event(worker, "error", generation)
        self.assertIn("reconstruction contains non-finite samples", error["message"])
        self.assertTrue(fake.backend_output_finite)
        self.assertEqual(fake.calls, 1)
        with worker._condition:
            self.assertEqual(len(worker._chunks), 0)

    def test_f32_rejects_bad_geometry_nonfinite_and_normalization_overflow(self):
        maximum = np.finfo(np.float32).max
        cases = [
            ("empty", b"", "complete stereo frames"),
            ("partial-frame", b"x" * 9, "complete stereo frames"),
            ("nan", np.array([[np.nan, 0]], dtype="<f4").tobytes(), "non-finite samples"),
            ("inf", np.array([[np.inf, 0]], dtype="<f4").tobytes(), "non-finite samples"),
            ("canonical-overflow", np.array([[maximum, maximum], [-maximum, -maximum]], dtype="<f4").tobytes(),
             "normalization"),
            ("window-overflow", np.array([[maximum, -maximum]], dtype="<f4").tobytes(), "normalization"),
        ]
        for name, data, reason in cases:
            with self.subTest(case=name):
                raw = self.root / f"invalid-{name}.f32"
                raw.write_bytes(data)
                worker, fake = self.worker()
                generation = worker.load_f32(raw)
                self.assertIn(reason, self.event(worker, "error", generation)["message"])
                self.assertEqual(fake.calls, 0)
                with worker._condition:
                    self.assertEqual(len(worker._chunks), 0)
                worker.close()

    def test_f32_rejects_nonregular_storage_without_inference(self):
        regular = self.root / "regular.f32"
        np.zeros((1, CHANNELS), dtype="<f4").tofile(regular)
        link = self.root / "linked.f32"
        link.symlink_to(regular)
        fifo = self.root / "fifo.f32"
        os.mkfifo(fifo)
        directory = self.root / "directory.f32"
        directory.mkdir()
        for path in [link, fifo, directory]:
            with self.subTest(path=path.name):
                worker, fake = self.worker()
                generation = worker.load_f32(path)
                self.event(worker, "error", generation)
                self.assertEqual(fake.calls, 0)
                worker.close()

    def test_f32_mutation_invalidates_results_and_seek_reprepares(self):
        raw = self.root / "mutable.f32"
        self.audio.astype("<f4").tofile(raw)
        worker, _ = self.worker(max_ready=1)
        generation = worker.load_f32(raw)
        source = self.event(worker, "source_ready", generation)
        with worker._condition:
            self.assertTrue(worker._condition.wait_for(lambda: len(worker._chunks) == 1, timeout=3))
        (self.audio + np.float32(.125)).astype("<f4").tofile(raw)
        held = self.event(worker, "chunk", generation)
        self.assertIn("changed", self.event(worker, "error", generation)["message"])
        self.assertFalse(worker.is_current(held))
        latest = worker.seek(0)
        updated = self.event(worker, "source_ready", latest)
        self.assertFalse(updated["reused"])
        self.assertEqual(updated["source_format"], "f32le")
        self.assertNotEqual(source["source_id"], updated["source_id"])
        self.assertEqual(sum(chunk["frames"] for chunk in self.collect(worker, latest)), len(self.audio))

    def test_same_path_formats_do_not_share_cached_geometry_or_statistics(self):
        # These unchanged bytes are both a three-frame PCM16 WAV and seven raw
        # float frames. A path/signature-only cache key would reuse wrong geometry.
        path = self.root / "same-path.wav"
        with wave.open(str(path), "wb") as stream:
            stream.setparams((CHANNELS, 2, RATE, 3, "NONE", "not compressed"))
            stream.writeframes(bytes(3 * CHANNELS * 2))
        worker, fake = self.worker()
        generation = worker.load(path)
        legacy = self.event(worker, "source_ready", generation)
        self.assertEqual(sum(chunk["frames"] for chunk in self.collect(worker, generation)), 3)
        generation = worker.load_f32(path)
        raw = self.event(worker, "source_ready", generation)
        self.assertFalse(raw["reused"])
        self.assertEqual(raw["source_id"], legacy["source_id"], "file identity should remain a byte digest")
        self.assertEqual(raw["source_format"], "f32le")
        self.assertEqual(raw["source_frames"], path.stat().st_size // 8)
        self.assertEqual(sum(chunk["frames"] for chunk in self.collect(worker, generation)), raw["source_frames"])
        generation = worker.load(path)
        repeated = self.event(worker, "source_ready", generation)
        self.assertFalse(repeated["reused"])
        self.assertEqual(repeated["source_format"], "wav_pcm16")
        self.assertEqual(sum(chunk["frames"] for chunk in self.collect(worker, generation)), 3)
        self.assertEqual(fake.starts, 1)

    def test_seek_reuses_exact_window_tail_while_new_suffix_is_blocked(self):
        raw = self.root / "seek-tail.f32"
        self.audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([c["samples"] for c in self.collect(reference, reference.load_f32(raw))], axis=1)
        worker, fake = self.worker(FakeRuntime(blocked=True))
        generation = worker.load_f32(raw)
        self.assertTrue(fake.wait_call(1))
        fake.release()
        initial = self.event(worker, "chunk", generation)
        self.assertTrue(fake.wait_call(2))
        frame = HOP - 4704
        seek = worker.seek(frame)
        reused = self.event(worker, "chunk", seek, timeout=1)
        self.assertEqual(fake.calls, 2)
        fake.release()
        continued = self.event(worker, "chunk", seek, timeout=1)
        self.assertEqual(continued["request_id"], 2)
        self.assertEqual(continued["frame_start"], HOP)
        self.assertEqual(continued["metrics"]["id"], 2)
        self.assertNotIn("inference_reused", continued)
        self.assertEqual((reused["frame_start"], reused["frames"]), (frame, 4704))
        self.assertEqual(reused["request_id"], initial["request_id"])
        self.assertIs(reused["inference_reused"], True)
        self.assertNotIn("metrics", reused)
        np.testing.assert_array_equal(reused["samples"], expected[:, frame:HOP])
        self.assertTrue(fake.wait_call(3))
        fake.release()
        suffix = [continued, *self.collect(worker, seek)]
        np.testing.assert_array_equal(np.concatenate([c["samples"] for c in suffix], axis=1), expected[:, HOP:])
        self.assertEqual(fake.calls, 3)

    def test_backward_seek_reuses_three_published_windows_with_an_active_request(self):
        raw = self.root / "backward-seek.f32"
        audio = fixture(self.root / "four-windows.wav", 3 * HOP + 137)
        audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([c["samples"] for c in self.collect(reference, reference.load_f32(raw))], axis=1)

        worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1)
        generation = worker.load_f32(raw)
        published = []
        for call in range(1, 4):
            self.assertTrue(fake.wait_call(call))
            fake.release()
            published.append(self.event(worker, "chunk", generation))
        self.assertTrue(fake.wait_call(4))
        frame = HOP - 4704
        seek = worker.seek(frame)
        replayed = [self.event(worker, "chunk", seek, timeout=1) for _ in published]
        self.assertEqual(fake.calls, 4)
        self.assertEqual(worker.statistics()["inflight"]["request_id"], 4)
        fake.release()
        suffix, = self.collect(worker, seek)
        self.assertEqual(suffix["request_id"], 4)
        self.assertNotIn("inference_reused", suffix)
        self.assertEqual(replayed[0]["frame_start"], frame)
        self.assertEqual([chunk["request_id"] for chunk in replayed],
                         [chunk["request_id"] for chunk in published])
        self.assertTrue(all(chunk["inference_reused"] is True and "metrics" not in chunk for chunk in replayed))
        np.testing.assert_array_equal(np.concatenate([chunk["samples"] for chunk in replayed], axis=1),
                                      expected[:, frame:3 * HOP])

        self.assertEqual(fake.calls, 4)
        np.testing.assert_array_equal(suffix["samples"], expected[:, 3 * HOP:])

        # The first window has aged out of the three recent-window slots.
        # A replay at the converter anchor must still use the original opening.
        opening_anchor = 236082
        revisit = worker.seek(opening_anchor)
        opening = self.event(worker, "chunk", revisit, timeout=1)
        restored = [opening, *self.collect(worker, revisit)]
        self.assertEqual([chunk["request_id"] for chunk in restored], [1, 2, 3, 4])
        self.assertEqual(opening["frame_start"], opening_anchor)
        self.assertTrue(all(chunk["inference_reused"] is True for chunk in restored))
        self.assertEqual(fake.calls, 4)
        np.testing.assert_array_equal(np.concatenate([chunk["samples"] for chunk in restored], axis=1),
                                      expected[:, opening_anchor:])

        # The same retained opening supplies exact-grid preroll, without
        # evicting one of the three useful recent weighted windows.
        restored = self.collect(worker, worker.seek(HOP))
        self.assertEqual([chunk["request_id"] for chunk in restored], [2, 3, 4])
        self.assertTrue(all(chunk["inference_reused"] is True for chunk in restored))
        self.assertEqual(fake.calls, 4)
        np.testing.assert_array_equal(np.concatenate([chunk["samples"] for chunk in restored], axis=1),
                                      expected[:, HOP:])

    def test_cold_seek_only_infers_windows_that_contribute_to_output(self):
        raw = self.root / "cold-seek-overlap-boundary.f32"
        self.audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([chunk["samples"] for chunk in
                                   self.collect(reference, reference.load_f32(raw))], axis=1)

        for frame, first_window in ((HOP + OVERLAP - 1, 0), (HOP + OVERLAP, HOP)):
            with self.subTest(frame=frame):
                worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1)
                opened = worker.load_f32(raw, start_frame=len(self.audio))
                self.assertEqual(self.collect(worker, opened), [])

                seek = worker.seek(frame)
                started = self.event(worker, "started", seek)
                self.assertEqual(started["window_start_frame"], first_window)
                self.assertEqual(started["preroll"], first_window == 0)
                calls_to_target = 2 if first_window == 0 else 1
                fake.release(calls_to_target)
                first = self.event(worker, "chunk", seek)
                self.assertEqual((first["request_id"], first["frame_start"]), (calls_to_target, frame))
                np.testing.assert_array_equal(first["samples"], expected[:, frame:2 * HOP])
                self.assertTrue(fake.wait_call(calls_to_target + 1))

                repeat = worker.seek(frame)
                replayed = self.event(worker, "chunk", repeat, timeout=1)
                self.assertTrue(replayed["inference_reused"])
                self.assertEqual(replayed["request_id"], first["request_id"])
                np.testing.assert_array_equal(replayed["samples"], first["samples"])
                fake.release()
                final, = self.collect(worker, repeat)
                np.testing.assert_array_equal(final["samples"], expected[:, 2 * HOP:])
                self.assertEqual(fake.calls, calls_to_target + 1)

    @staticmethod
    def watch_adopted_request(worker, frame):
        wait_started = Future()
        original_wait = worker._wait_inference

        def timed_wait(command=None, *, adopt=False, **kwargs):
            if (adopt and command is not None and command.start == frame
                    and not wait_started.done()):
                wait_started.set_result(time.monotonic())
            return original_wait(command, adopt=adopt, **kwargs)

        worker._wait_inference = timed_wait
        return wait_started

    def test_cold_seek_service_includes_preroll_in_both_replay_modes(self):
        raw = self.root / "cold-seek-service.f32"
        self.audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([chunk["samples"] for chunk in
                                   self.collect(reference, reference.load_f32(raw))], axis=1)

        for disk in (False, True):
            for adopt in (False, True):
                with self.subTest(disk=disk, adopt=adopt):
                    directory = self.root / f"timed-replay-{adopt}" if disk else None
                    if directory is not None:
                        directory.mkdir()
                    worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1,
                                               _finalized_replay=True, _replay_directory=directory)
                    try:
                        if adopt:
                            opening = worker.load_f32(raw)
                            self.event(worker, "started", opening)
                            self.assertTrue(fake.wait_call(1))
                        else:
                            opened = worker.load_f32(raw, start_frame=len(self.audio))
                            self.assertEqual(self.collect(worker, opened), [])

                        frame = HOP + 17
                        if adopt:
                            wait_started = self.watch_adopted_request(worker, frame)
                        seek = worker.seek(frame)
                        if not adopt:
                            preroll = self.event(worker, "started", seek)
                            self.assertTrue(preroll["preroll"])
                            preroll_started = preroll["timestamp"]
                        else:
                            # Confirm the worker is waiting on the old window
                            # for this seek before allowing it to complete.
                            preroll_started = wait_started.result(timeout=2)
                        fake.release()
                        target = self.event(worker, "started", seek)
                        self.assertEqual(target["window_start_frame"], HOP)
                        self.assertFalse(target["preroll"])
                        fake.release()
                        first = self.event(worker, "chunk", seek)
                        self.assertEqual(first["request_id"], target["request_id"])
                        self.assertGreaterEqual(first["hop_service_ms"],
                                                (first["ready_at"] - preroll_started) * 1000)
                        np.testing.assert_array_equal(first["samples"], expected[:, frame:2 * HOP])
                        fake.release()
                        tail, = self.collect(worker, seek)
                        self.assertLessEqual(tail["hop_service_ms"],
                                             (tail["ready_at"] - first["ready_at"]) * 1000)
                        np.testing.assert_array_equal(tail["samples"], expected[:, 2 * HOP:])
                        self.assertEqual(fake.calls, 3)
                    finally:
                        worker.close()

    def test_repeat_cold_seek_reuses_preroll_while_suffix_is_pending(self):
        raw = self.root / "cold-seek-preroll.f32"
        self.audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([chunk["samples"] for chunk in
                                   self.collect(reference, reference.load_f32(raw))], axis=1)
        worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1)
        start = HOP + 17
        original = worker.load_f32(raw, start_frame=start)
        self.assertTrue(fake.wait_call(1))
        fake.release(2)
        first = self.event(worker, "chunk", original)
        self.assertEqual((first["request_id"], first["frame_start"]), (2, start))
        np.testing.assert_array_equal(first["samples"], expected[:, start:2 * HOP])
        self.assertTrue(fake.wait_call(3))

        target = start + 19
        repeat = worker.seek(target)
        replayed = self.event(worker, "chunk", repeat, timeout=1)
        self.assertEqual((replayed["request_id"], replayed["frame_start"]), (2, target))
        self.assertTrue(replayed["inference_reused"])
        self.assertEqual(fake.calls, 3)
        self.assertEqual(worker.statistics()["inflight"]["request_id"], 3)
        np.testing.assert_array_equal(replayed["samples"], expected[:, target:2 * HOP])

        fake.release()
        remaining, = self.collect(worker, repeat)
        self.assertEqual(remaining["request_id"], 3)
        self.assertNotIn("inference_reused", remaining)
        np.testing.assert_array_equal(remaining["samples"], expected[:, 2 * HOP:])
        self.assertEqual(fake.calls, 3)

    def test_repeat_seek_retains_interior_preroll_when_cache_has_space(self):
        target = 2 * HOP
        tail = 4 * HOP
        raw = self.root / "interior-preroll.f32"
        fixture(self.root / "interior-preroll.wav", tail + 137).astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([chunk["samples"] for chunk in
                                   self.collect(reference, reference.load_f32(raw))], axis=1)
        worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1)

        entered = worker.load_f32(raw, start_frame=target + OVERLAP)
        self.assertTrue(fake.wait_call(1))
        fake.release()
        initial = self.event(worker, "chunk", entered)
        self.assertEqual((initial["request_id"], initial["frame_start"]), (1, target + OVERLAP))
        self.assertTrue(fake.wait_call(2))
        with worker._condition:
            self.assertEqual(list(worker._weighted_windows), [target])

        first = worker.seek(target + 17)
        fake.release()
        preroll = self.event(worker, "started", first)
        self.assertTrue(preroll["preroll"])
        self.assertEqual((preroll["request_id"], preroll["window_start_frame"]), (3, target - HOP))
        self.assertTrue(fake.wait_call(3))
        fake.release()
        first_pass = [self.event(worker, "chunk", first) for _ in range(2)]
        self.assertEqual([chunk["request_id"] for chunk in first_pass], [1, 2])
        np.testing.assert_array_equal(np.concatenate([chunk["samples"] for chunk in first_pass], axis=1),
                                      expected[:, target + 17:tail])
        self.assertTrue(fake.wait_call(4))

        repeat = worker.seek(target + 37)
        replay = [self.event(worker, "chunk", repeat, timeout=1) for _ in range(2)]
        self.assertEqual([chunk["request_id"] for chunk in replay], [1, 2])
        self.assertTrue(all(chunk["inference_reused"] for chunk in replay))
        self.assertEqual(fake.calls, 4)
        self.assertEqual(worker.statistics()["inflight"]["request_id"], 4)
        np.testing.assert_array_equal(np.concatenate([chunk["samples"] for chunk in replay], axis=1),
                                      expected[:, target + 37:tail])
        with worker._condition:
            self.assertEqual(set(worker._weighted_windows), {target - HOP, target, target + HOP})
        fake.release()
        remainder, = self.collect(worker, repeat)
        self.assertEqual(remainder["request_id"], 4)
        np.testing.assert_array_equal(remainder["samples"], expected[:, tail:])
        self.assertEqual(fake.calls, 4)

    def test_repeat_seek_keeps_opening_preroll_with_cached_forward_windows(self):
        capacity = _SEEK_CACHE_WINDOWS
        suffix_frame = (capacity + 1) * HOP
        raw = self.root / "opening-preroll.f32"
        audio = fixture(self.root / "opening-preroll.wav", suffix_frame + 137)
        audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([chunk["samples"] for chunk in
                                   self.collect(reference, reference.load_f32(raw))], axis=1)
        worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1)

        # Starting after the overlap fills all recent slots without the opening.
        original = worker.load_f32(raw, start_frame=HOP + OVERLAP)
        forward = []
        for call in range(1, capacity + 1):
            self.assertTrue(fake.wait_call(call))
            fake.release()
            forward.append(self.event(worker, "chunk", original))
        self.assertTrue(fake.wait_call(capacity + 1))

        first = worker.seek(HOP + 17)
        fake.release()  # Finish the superseded suffix request.
        opening = self.event(worker, "started", first)
        self.assertEqual(opening["window_start_frame"], 0)
        self.assertTrue(opening["preroll"])
        self.assertTrue(fake.wait_call(capacity + 2))
        fake.release()
        first_pass = [self.event(worker, "chunk", first) for _ in forward]
        self.assertEqual([chunk["request_id"] for chunk in first_pass],
                         [chunk["request_id"] for chunk in forward])
        self.assertTrue(fake.wait_call(capacity + 3))

        repeat = worker.seek(HOP + 37)
        replay = [self.event(worker, "chunk", repeat, timeout=1) for _ in forward]
        self.assertEqual([chunk["request_id"] for chunk in replay],
                         [chunk["request_id"] for chunk in forward])
        self.assertTrue(all(chunk["inference_reused"] for chunk in replay))
        self.assertEqual(fake.calls, capacity + 3)

        fake.release()
        tail, = self.collect(worker, repeat)
        self.assertEqual(tail["request_id"], capacity + 3)
        # Comparing these large PCM arrays can outlast the fake runtime's gate.
        # Release the in-flight request before checking the samples.
        np.testing.assert_array_equal(np.concatenate([c["samples"] for c in first_pass], axis=1),
                                      expected[:, HOP + 17:suffix_frame])
        np.testing.assert_array_equal(np.concatenate([c["samples"] for c in replay], axis=1),
                                      expected[:, HOP + 37:suffix_frame])
        np.testing.assert_array_equal(tail["samples"], expected[:, suffix_frame:])
        self.assertEqual(fake.calls, capacity + 3)

    def test_consumed_chunks_are_released_during_inference_and_replay_stays_private(self):
        raw = self.root / "source.f32"
        self.audio.astype("<f4").tofile(raw)
        worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1, _finalized_replay=True)
        generation = worker.load_f32(raw)
        expected = []
        for request in (1, 2):
            fake.release()
            chunk = self.event(worker, "chunk", generation)
            expected.append(chunk["samples"].copy())
            # A consumer may edit its own copy without corrupting a later seek.
            chunk["samples"].fill(0)
            consumed = weakref.ref(chunk["samples"])
            del chunk
            self.assertTrue(fake.wait_call(request + 1))
            gc.collect()
            with self.subTest(request=request):
                self.assertIsNone(consumed())

        fake.release()
        self.collect(worker, generation)
        first, second, _ = self.collect(worker, worker.seek(0))
        np.testing.assert_array_equal(first["samples"], expected[0])
        np.testing.assert_array_equal(second["samples"], expected[1])
        self.assertEqual(fake.calls, 3)

    def test_seek_releases_retired_native_output_before_close(self):
        class TrackingRuntime(FakeRuntime):
            def infer(self, samples, request_id):
                output, metrics = super().infer(samples, request_id)
                if request_id == 1:
                    self.first_output = weakref.ref(output)
                return output, metrics

        raw = self.root / "retired-output.f32"
        self.audio.astype("<f4").tofile(raw)
        for idle in (False, True):
            with self.subTest(idle=idle):
                worker, fake = self.worker(TrackingRuntime(blocked=True), max_ready=1, _finalized_replay=True)
                initial = worker.load_f32(raw)
                self.assertTrue(fake.wait_call(1))
                if idle:
                    # Let the old request finish after the EOF seek completes.
                    self.assertEqual(self.collect(worker, worker.seek(len(self.audio))), [])
                    fake.release()
                    self.event(worker, "discarded", initial)

                # Use the opening window as preroll, then drive the executor
                # to the next request before checking the raw reply's lifetime.
                latest = worker.seek(HOP + 17)
                fake.release(3)
                first, tail = self.collect(worker, latest)
                self.assertEqual((first["request_id"], tail["request_id"]), (2, 3))
                gc.collect()
                self.assertIsNone(fake.first_output())

                replay, _ = self.collect(worker, worker.seek(HOP + 17))
                np.testing.assert_array_equal(replay["samples"], first["samples"])
                self.assertEqual(fake.calls, 3)
                worker.close()

    def test_seek_uses_active_target_window_with_cached_preroll(self):
        raw = self.root / "seek-active-target.f32"
        self.audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([c["samples"] for c in self.collect(reference, reference.load_f32(raw))], axis=1)
        worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1)
        original = worker.load_f32(raw)
        self.assertTrue(fake.wait_call(1))
        fake.release()
        self.event(worker, "chunk", original)
        self.assertTrue(fake.wait_call(2))

        frame = HOP + 17
        latest = worker.seek(frame)
        fake.release()
        chunk = self.event(worker, "chunk", latest, timeout=1)
        self.assertEqual((chunk["request_id"], chunk["frame_start"]), (2, frame))
        self.assertFalse(chunk.get("inference_reused", False))
        np.testing.assert_array_equal(chunk["samples"], expected[:, frame:2 * HOP])
        self.assertTrue(fake.wait_call(3))
        fake.release()
        suffix, = self.collect(worker, latest)
        self.assertEqual(suffix["request_id"], 3)
        np.testing.assert_array_equal(suffix["samples"], expected[:, 2 * HOP:])
        self.assertEqual(fake.calls, 3)

    def test_seek_reuses_reply_received_before_superseded_chunk_is_published(self):
        raw = self.root / "seek-returned-target.f32"
        self.audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([chunk["samples"] for chunk in
                                   self.collect(reference, reference.load_f32(raw))], axis=1)
        worker, fake = self.worker(max_ready=1)
        received = threading.Event()
        resume = threading.Event()
        infer = worker._inference_for_window

        def receive_window(command, source, start, preroll, **options):
            reply = infer(command, source, start, preroll, **options)
            if command.generation == 1 and start == HOP:
                received.set()
                if not resume.wait(timeout=3):
                    raise TimeoutError("test did not resume stem reconstruction")
            return reply

        with patch.object(worker, "_inference_for_window", side_effect=receive_window):
            original = worker.load_f32(raw)
            self.event(worker, "chunk", original)
            try:
                self.assertTrue(received.wait(timeout=3))
                frame = HOP + 17
                latest = worker.seek(frame)
            finally:
                resume.set()
            first, tail = self.collect(worker, latest)

        self.assertEqual((first["request_id"], first["frame_start"]), (2, frame))
        self.assertEqual(first["metrics"]["id"], 2)
        self.assertFalse(first.get("inference_reused", False))
        self.assertEqual((tail["request_id"], fake.calls), (3, 3))
        np.testing.assert_array_equal(np.concatenate([first["samples"], tail["samples"]], axis=1),
                                      expected[:, frame:])

    def test_return_seek_preserves_completed_window_during_superseded_cache_insertion(self):
        raw = self.root / "superseded-cache-insertion.f32"
        audio = fixture(self.root / "superseded-cache-insertion.wav", 3 * HOP + 137)
        audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        continuous = self.collect(reference, reference.load_f32(raw))
        expected = continuous[1]["samples"][:, OVERLAP:]

        for edge in ("before_validation", "during_validation"):
            with self.subTest(edge=edge):
                worker, backend = self.worker(FakeRuntime(blocked=True), max_ready=1)
                try:
                    opened = worker.load_f32(raw)
                    self.assertTrue(backend.wait_call(1))
                    backend.release()
                    self.event(worker, "chunk", opened)
                    self.assertTrue(backend.wait_call(2))

                    entered, resume = threading.Event(), threading.Event()
                    remember = worker._remember_superseded_seek_window
                    isfinite = np.isfinite

                    def wait_for_seek():
                        entered.set()
                        if not resume.wait(3):
                            raise TimeoutError("test did not release obsolete window validation")

                    def during_validation(samples):
                        wait_for_seek()
                        return isfinite(samples)

                    def handoff(command, pending, output):
                        if edge == "before_validation":
                            wait_for_seek()
                            return remember(command, pending, output)
                        with patch("tools.stems.worker.np.isfinite", during_validation):
                            return remember(command, pending, output)

                    with patch.object(worker, "_remember_superseded_seek_window", side_effect=handoff):
                        try:
                            worker.seek(2 * HOP + OVERLAP)
                            backend.release()
                            self.assertTrue(entered.wait(3), "obsolete request did not enter the cache")
                            frame = HOP + OVERLAP
                            generation = worker.seek(frame)
                        finally:
                            resume.set()
                        chunk = self.event(worker, "chunk", generation, timeout=1)

                    self.assertEqual((chunk["request_id"], chunk["frame_start"]), (2, frame))
                    self.assertIs(chunk["inference_reused"], True)
                    np.testing.assert_array_equal(chunk["samples"], expected)
                finally:
                    worker.close(timeout=0.05)

    def test_end_of_file_replay_reuses_last_thirty_seconds_with_overlap(self):
        # Place the replay one frame into a hop and EOF inside the seventh
        # contributing window. The preceding window still contributes audio.
        replay_frame = 5 * HOP + 1
        total_frames = replay_frame + 30 * RATE
        raw = self.root / "replay-suffix.f32"
        audio = fixture(self.root / "replay-suffix.wav", total_frames)
        audio.astype("<f4").tofile(raw)
        worker, backend = self.worker()
        continuous = self.collect(worker, worker.load_f32(raw))
        initial_calls = backend.calls

        chunks = self.collect(worker, worker.seek(replay_frame))

        self.assertEqual(backend.calls, initial_calls)
        self.assertTrue(all(chunk["inference_reused"] for chunk in chunks))
        index, offset = divmod(replay_frame, HOP)
        self.assertEqual([chunk["request_id"] for chunk in chunks],
                         [chunk["request_id"] for chunk in continuous[index:]])
        self.assertEqual(chunks[0]["frame_start"], replay_frame)
        self.assertEqual(chunks[-1]["frame_start"] + chunks[-1]["frames"], total_frames)
        for replayed, expected in zip(chunks, continuous[index:], strict=True):
            np.testing.assert_array_equal(replayed["samples"], expected["samples"][:, offset:])
            offset = 0

    def test_rewind_reuses_evicted_overlap_without_reusing_evicted_target(self):
        target = 4
        raw = self.root / "evicted-overlap.f32"
        fixture(self.root / "evicted-overlap.wav", (target + _SEEK_CACHE_WINDOWS) * HOP).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1)
        continuous = self.collect(worker, worker.load_f32(raw))
        calls = backend.calls
        frame = target * HOP + 17

        replay = self.collect(worker, worker.seek(frame))

        self.assertEqual(backend.calls, calls)
        self.assertTrue(all(chunk["inference_reused"] for chunk in replay))
        self.assertEqual(len(replay), len(continuous) - target)
        for i, chunk in enumerate(replay):
            np.testing.assert_array_equal(chunk["samples"],
                                          continuous[target + i]["samples"][:, 17 if i == 0 else 0:])

        # Only the tail of this window survives. Starting in its own body
        # still requires its model result even after a successful rewind.
        offset = OVERLAP
        in_evicted = self.collect(worker, worker.seek((target - 1) * HOP + offset))
        self.assertEqual(backend.calls, calls + 1)
        self.assertFalse(in_evicted[0].get("inference_reused", False))
        np.testing.assert_array_equal(in_evicted[0]["samples"], continuous[target - 1]["samples"][:, offset:])

        # Replacing the source clears both the full windows and old tails.
        other = self.root / "other.f32"
        fixture(self.root / "other.wav", (target + 1) * HOP, phase=10).astype("<f4").tofile(other)
        before = backend.calls
        from_new_source, = self.collect(worker, worker.load_f32(other, start_frame=frame))
        self.assertEqual(backend.calls, before + 2)
        self.assertNotEqual(from_new_source["source_id"], replay[0]["source_id"])

    def test_midtrack_seek_after_eof_replay_reuses_preceding_overlap(self):
        raw = self.root / "midtrack-after-replay.f32"
        # Keep the target outside the full-window suffix so this exercises
        # an evicted target whose preceding overlap is still retained.
        frames = (_SEEK_CACHE_WINDOWS + 9) * HOP
        fixture(self.root / "midtrack-after-replay.wav", frames).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1)
        continuous = self.collect(worker, worker.load_f32(raw))

        # Master Tempo can replay the retained opening locally and ask the
        # worker for the suffix. Reproduce that history before the next seek.
        for _ in range(2):
            self.collect(worker, worker.seek(236082))
        calls = backend.calls

        target = 1355928
        window, offset = divmod(target, HOP)
        self.assertLess(offset, OVERLAP)
        replay = worker.seek(target)
        first = self.event(worker, "chunk", replay)
        second = self.event(worker, "chunk", replay)

        self.assertEqual(first["request_id"], calls + 1)
        self.assertEqual(second["request_id"], calls + 2)
        self.assertEqual(first["frame_start"], target)
        self.assertEqual(second["frame_start"], (window + 1) * HOP)
        np.testing.assert_array_equal(first["samples"], continuous[window]["samples"][:, offset:])
        np.testing.assert_array_equal(second["samples"], continuous[window + 1]["samples"])

    def test_cold_preroll_is_reused_on_repeat_with_full_window_cache(self):
        target = 3
        raw = self.root / "new-preroll.f32"
        fixture(self.root / "new-preroll.wav", (target + _SEEK_CACHE_WINDOWS) * HOP).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1)
        self.collect(worker, worker.load_f32(raw, start_frame=target * HOP + OVERLAP))
        calls = backend.calls
        frame = target * HOP + 17

        first = self.collect(worker, worker.seek(frame))
        self.assertEqual(backend.calls, calls + 1)
        repeat = self.collect(worker, worker.seek(frame + 1))

        self.assertEqual(backend.calls, calls + 1)
        self.assertEqual(len(repeat), len(first))
        for i, chunk in enumerate(repeat):
            np.testing.assert_array_equal(chunk["samples"], first[i]["samples"][:, 1 if i == 0 else 0:])

    def test_rewind_keeps_completed_reserve_in_full_memory(self):
        from tools.stems.worker import _FINALIZED_HOPS

        target = 3
        raw = self.root / "full-memory-rewind.f32"
        # Exercise a missing successor as well. Saving the preroll must
        # not evict completed audio just beyond that gap.
        cases = ((1, OVERLAP // 2, False), (1, OVERLAP, False),
                 (1, OVERLAP // 2, True), (1, OVERLAP, True), (2, OVERLAP // 2, False))
        for gap, offset, interrupt in cases:
            with self.subTest(gap=gap, offset=offset, interrupt=interrupt):
                count = target + gap + _FINALIZED_HOPS
                np.resize(self.audio, (count * HOP, CHANNELS)).astype("<f4").tofile(raw)
                needed = gap + int(offset < OVERLAP)
                worker, backend = self.worker(FakeRuntime(blocked=True), max_ready=1, _finalized_replay=True)
                backend.release(count)
                initial = worker.load_f32(raw)
                expected = []
                for index in range(count):
                    chunk = self.event(worker, "chunk", initial)
                    if index >= target:
                        trim = offset if index == target else 0
                        expected.append(hashlib.sha256(chunk["samples"][:, trim:].tobytes()).digest())
                self.event(worker, "complete", initial)
                if interrupt:
                    # Finish an obsolete request behind both contributors after
                    # the new rewind has been requested, with every hop slot full.
                    worker.seek(HOP + OVERLAP)
                    self.assertTrue(backend.wait_call(count + 1))
                frame = target * HOP + offset
                # Repeat the two-hop rewind to prove its lead-in survived.
                for requests in ((needed, gap) if gap == 2 else (needed,)):
                    calls = backend.calls
                    replay = worker.seek(frame)
                    backend.release(count)
                    for index, digest in enumerate(expected, target):
                        chunk = self.event(worker, "chunk", replay)
                        self.assertEqual(chunk["frame_start"], max(frame, index * HOP))
                        self.assertEqual(hashlib.sha256(chunk["samples"].tobytes()).digest(), digest)
                    self.event(worker, "complete", replay)
                    self.assertEqual(backend.calls - calls, requests)
                    with worker._condition:
                        self.assertLessEqual(worker._replay_cache_bytes_locked(), _CACHE_PCM_BYTES)
                worker.close()

    def test_return_seek_keeps_active_reply_and_full_replay_suffix(self):
        from tools.stems.worker import _FINALIZED_HOPS

        target = 3
        count = target + 1 + _FINALIZED_HOPS
        raw = self.root / "return-full-rewind.f32"
        np.resize(self.audio, (count * HOP, CHANNELS)).astype("<f4").tofile(raw)
        for offset, remaining in ((OVERLAP // 2, 1), (OVERLAP, 0)):
            with self.subTest(offset=offset):
                worker, backend = self.worker(FakeRuntime(blocked=True), max_ready=1, _finalized_replay=True)
                backend.release(count)
                initial = worker.load_f32(raw)
                for index in range(count):
                    chunk = self.event(worker, "chunk", initial)
                    if index == target:
                        expected = chunk["samples"][:, offset:]
                    elif index == target + 1:
                        successor = chunk
                self.event(worker, "complete", initial)

                frame = target * HOP + offset
                worker.seek(frame)
                self.assertTrue(backend.wait_call(count + 1))
                remember = worker._remember_superseded_seek_window
                returned = []

                def return_during_handoff(*args):
                    returned.append(worker.seek(frame))
                    return remember(*args)

                with patch.object(worker, "_remember_superseded_seek_window", side_effect=return_during_handoff):
                    worker.seek(HOP + OVERLAP)
                    backend.release(count)
                    first = self.event(worker, "chunk")
                self.assertEqual(returned, [first["generation"]])
                np.testing.assert_array_equal(first["samples"], expected)
                following = self.event(worker, "chunk", first["generation"])
                self.assertEqual(following["request_id"], successor["request_id"])
                np.testing.assert_array_equal(following["samples"], successor["samples"])
                self.assertEqual(backend.calls, count + 1 + remaining)
                worker.close()

    def test_opening_preroll_keeps_cached_rewind_successor(self):
        from tools.stems.worker import _FINALIZED_HOPS

        raw = self.root / "opening-rewind.f32"
        count = 2 + _FINALIZED_HOPS
        np.resize(self.audio, (count * HOP, CHANNELS)).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1, _finalized_replay=True)
        offset = OVERLAP // 2
        initial = worker.load_f32(raw, start_frame=2 * HOP + offset)
        first = self.event(worker, "chunk", initial)
        for _ in range(3, count):
            self.event(worker, "chunk", initial)
        self.event(worker, "complete", initial)
        calls = backend.calls

        # Window one was the initial preroll. Only the opening is missing.
        rewind = worker.seek(HOP + offset)
        self.event(worker, "chunk", rewind)
        following = self.event(worker, "chunk", rewind)
        self.assertEqual(following["request_id"], first["request_id"])
        np.testing.assert_array_equal(following["samples"][:, offset:], first["samples"])
        self.assertEqual(backend.calls - calls, 1)
        with worker._condition:
            self.assertLessEqual(worker._replay_cache_bytes_locked(), _CACHE_PCM_BYTES)

    def test_full_window_cache_preserves_target_and_completed_successor(self):
        target = _SEEK_CACHE_WINDOWS + 4
        raw = self.root / "replace-overlap.f32"
        np.resize(self.audio, ((target + 3) * HOP, CHANNELS)).astype("<f4").tofile(raw)
        for replace_target in (False, True):
            with self.subTest(replace_target=replace_target):
                worker, backend = self.worker(max_ready=1, _finalized_replay=True)

                def hold(generation):
                    with worker._condition:
                        self.assertTrue(worker._condition.wait_for(
                            lambda: worker._chunks and worker._chunks[0]["generation"] == generation, timeout=4))
                        return worker._chunks[0]

                hold(worker.load_f32(raw))
                frame = target * HOP + OVERLAP
                late = worker.seek(frame)
                first = self.event(worker, "chunk", late)
                following = hold(late)
                # Fill the weighted slots. The last seek either demotes the target
                # to an overlap or keeps it and displaces a window behind the cursor.
                for index in range(1, _SEEK_CACHE_WINDOWS):
                    hold(worker.seek(index * HOP + OVERLAP))
                last = target + 2 if replace_target else _SEEK_CACHE_WINDOWS
                hold(worker.seek(last * HOP + OVERLAP))
                if replace_target:
                    restored = hold(worker.seek(frame))
                    self.assertNotEqual(restored["request_id"], first["request_id"])
                calls = backend.calls
                repeat = worker.seek(frame if replace_target else frame - 1)
                repeated = self.event(worker, "chunk", repeat)
                next_hop = hold(repeat)
                self.assertEqual(backend.calls - calls, 0 if replace_target else 1)
                self.assertEqual(next_hop["request_id"], following["request_id"])
                np.testing.assert_array_equal(repeated["samples"][:, -first["frames"]:], first["samples"])
                np.testing.assert_array_equal(next_hop["samples"], following["samples"])
                worker.close()

    def test_rewind_keeps_immediate_disk_only_successor(self):
        from tools.stems.worker import _REPLAY_SLOTS

        raw = self.root / "disk-reserve-rewind.f32"
        target = _REPLAY_SLOTS * HOP
        np.resize(self.audio, (2 * target, CHANNELS)).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1, _finalized_replay=True, _replay_directory=self.root)
        # Occupy slot 1 without fetching hop 2. The next range starts with
        # hop 25 in slot 0, the preferred write slot for a rewind to hop 24.
        worker.load_f32(raw, start_frame=HOP + 17)
        with worker._condition:
            self.assertTrue(worker._condition.wait_for(lambda: len(worker._chunks) == 1, timeout=4))
        late = worker.seek(target + HOP)
        expected = self.event(worker, "chunk", late)
        for _ in range(_REPLAY_SLOTS - 2):
            self.event(worker, "chunk", late)
        self.event(worker, "complete", late)
        finalized = worker._finalized_hops
        disk = finalized.disk
        if disk.fd is None:
            self.skipTest("Test filesystem lacks anonymous direct I/O")
        self.assertIsNone(finalized.get(target + HOP, finalized.source))
        self.assertEqual(disk.find(target + HOP).slot, 0)
        calls = backend.calls
        replay = worker.seek(target + OVERLAP // 2)
        self.event(worker, "chunk", replay)
        following = self.event(worker, "chunk", replay)
        self.assertEqual(following["frame_start"], target + HOP)
        np.testing.assert_array_equal(following["samples"], expected["samples"])
        self.assertEqual(backend.calls - calls, 1)
        self.assertEqual(following["request_id"], expected["request_id"])
        self.assertTrue(following["inference_reused"])
        worker.close()
        self.assertIsNone(disk.fd)

    def test_rewind_reuses_completed_hop_when_replacing_its_weighted_audio(self):
        raw = self.root / "rewind-replace-weighted.f32"
        np.resize(self.audio, (36 * HOP - 7, CHANNELS)).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1, _finalized_replay=True)

        def consume_prefix(generation, count):
            chunks = [self.event(worker, "chunk", generation) for _ in range(count - 1)]
            with worker._condition:
                # Observe the last lease without freeing the sole ready slot.
                # The next seek clears it before the worker can decode its successor.
                self.assertTrue(worker._condition.wait_for(
                    lambda: worker._chunks and worker._chunks[0]["generation"] == generation,
                    timeout=4))
                chunks.append(worker._chunks[0])
                self.assertLessEqual(worker._replay_cache_bytes_locked(), _CACHE_PCM_BYTES)
            return chunks

        consume_prefix(worker.load_f32(raw), 28)
        consume_prefix(worker.seek(30 * HOP + 17), 4)
        frame = 27 * HOP + 17
        original = consume_prefix(worker.seek(frame), 4)
        consume_prefix(worker.seek(frame), 4)
        calls = backend.calls
        replay = consume_prefix(worker.seek(frame), 4)

        self.assertEqual(backend.calls, calls)
        self.assertEqual([chunk["frame_start"] for chunk in replay],
                         [frame, 28 * HOP, 29 * HOP, 30 * HOP])
        self.assertTrue(all(chunk["inference_reused"] for chunk in replay))
        for expected, received in zip(original, replay, strict=True):
            np.testing.assert_array_equal(expected["samples"], received["samples"])

    def test_replay_write_overlaps_the_next_demanded_inference(self):
        from tools.stems.worker import _ReplayFile

        raw = self.root / "replay-demand-time.f32"
        np.resize(self.audio, (3 * HOP + 7, CHANNELS)).astype("<f4").tofile(raw)
        native_entered = threading.Event()
        native_may_finish = threading.Event()
        archive_entered = threading.Event()
        archive_may_finish = threading.Event()

        class Runtime(FakeRuntime):
            def infer(self, samples, request_id):
                if request_id == 3:
                    native_entered.set()
                    if not native_may_finish.wait(3):
                        raise TimeoutError("test did not release inference")
                return super().infer(samples, request_id)

        def stall(*_):
            archive_entered.set()
            if not archive_may_finish.wait(3):
                raise TimeoutError("test did not release the replay write")
            return None  # Even a failed optional write must preserve playback.

        worker, _ = self.worker(Runtime(), max_ready=1, _finalized_replay=True,
                                _replay_directory=self.root)
        with patch.object(_ReplayFile, "write", new=stall):
            generation = worker.load_f32(raw)
            first = self.event(worker, "chunk", generation)
            self.assertEqual(first["frame_start"], 0)
            try:
                with worker._condition:
                    self.assertTrue(worker._condition.wait_for(lambda: bool(worker._chunks), timeout=3))
                    self.assertEqual(worker._chunks[0]["frame_start"], HOP)
                self.assertFalse(archive_entered.wait(.1))
                self.assertFalse(native_entered.is_set())
                second = self.event(worker, "chunk", generation)
                self.assertTrue(native_entered.wait(3))
                self.assertTrue(archive_entered.wait(3))
                native_may_finish.set()
                self.assertFalse(archive_may_finish.wait(.1))
                with worker._condition:
                    self.assertFalse(worker._chunks)
            finally:
                native_may_finish.set()
                archive_may_finish.set()
            third = self.event(worker, "chunk", generation)
            self.assertEqual((second["frame_start"], third["frame_start"]), (HOP, 2 * HOP))
            worker.close()

        dequeued_at = second["ready_at"] + second["queue_delay_ms"] / 1000
        service_started = third["ready_at"] - third["hop_service_ms"] / 1000
        self.assertAlmostEqual(service_started, dequeued_at, delta=.005)
        self.assertGreater(third["hop_service_ms"], 95)

    def test_cold_seek_dispatches_before_unrelated_replay_write(self):
        from tools.stems.worker import _ReplayFile

        raw = self.root / "cold-seek-with-replay.f32"
        np.resize(self.audio, (6 * HOP + 11, CHANNELS)).astype("<f4").tofile(raw)
        preroll_dispatched = threading.Event()

        class Runtime(FakeRuntime):
            def infer(self, samples, request_id):
                if request_id == 3:
                    preroll_dispatched.set()
                return super().infer(samples, request_id)

        def write(disk, slot, start, request_id, *payload):
            if start == HOP and not preroll_dispatched.wait(3):
                raise TimeoutError("an unrelated replay write blocked seek preroll")
            return None

        worker, _ = self.worker(Runtime(), max_ready=1, _finalized_replay=True,
                                _replay_directory=self.root)
        with patch.object(_ReplayFile, "write", new=write):
            initial = worker.load_f32(raw)
            self.event(worker, "chunk", initial)
            target = 5 * HOP + 17
            with worker._condition:
                self.assertTrue(worker._condition.wait_for(lambda: bool(worker._chunks), timeout=3))
                self.assertEqual(worker._chunks[0]["frame_start"], HOP)
                seek = worker.seek(target)
            chunk = self.event(worker, "chunk", seek, timeout=6)
            self.assertEqual((chunk["frame_start"], chunk["request_id"]), (target, 4))
            worker.close()

    def test_seek_reuses_staged_hop_before_archive_write(self):
        from tools.stems.worker import _ReplayFile

        raw = self.root / "seek-staged-hop.f32"
        np.resize(self.audio, (3 * HOP + 7, CHANNELS)).astype("<f4").tofile(raw)
        write = _ReplayFile.write

        for evict in (False, True):
            with self.subTest(evict_resident_hop=evict):
                worker, _ = self.worker(max_ready=1, _finalized_replay=True,
                                              _replay_directory=self.root)
                allow_archive = threading.Event()
                entered_archive = threading.Event()
                archived = []

                def delayed_archive(disk, slot, start, request, *payload):
                    if start == HOP:
                        entered_archive.set()
                        if not allow_archive.wait(5):
                            raise TimeoutError("test did not release the replay archive")
                    entry = write(disk, slot, start, request, *payload)
                    if start == HOP:
                        archived.append(entry)
                    return entry

                with patch.object(_ReplayFile, "write", new=delayed_archive):
                    loaded = worker.load_f32(raw)
                    self.event(worker, "chunk", loaded)
                    with worker._condition:
                        self.assertTrue(worker._condition.wait_for(lambda: bool(worker._chunks), timeout=4))
                        ready, = worker._chunks
                        self.assertEqual(ready["frame_start"], HOP)
                        if evict:
                            worker._finalized_hops.evict_earliest()
                        seek = worker.seek(HOP + 17)
                    try:
                        replayed = self.event(worker, "chunk", seek, timeout=1)
                        self.assertEqual(replayed["frame_start"], HOP + 17)
                        self.assertEqual(replayed["request_id"], ready["request_id"])
                        self.assertTrue(replayed["inference_reused"])
                        np.testing.assert_array_equal(replayed["samples"], ready["samples"][:, 17:])
                    finally:
                        allow_archive.set()
                    self.assertTrue(entered_archive.wait(4))
                    self.event(worker, "chunk", seek)
                    worker.close()
                entry, = archived
                self.assertIsNotNone(entry)
                self.assertEqual(entry.request_id, ready["request_id"])
                self.assertIsNone(worker._finalized_hops.disk.fd)

    def test_seek_publishes_cached_successor_before_previous_archive_write(self):
        from tools.stems.worker import _ReplayFile

        raw = self.root / "seek-cached-successor.f32"
        np.resize(self.audio, (3 * HOP, CHANNELS)).astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = self.collect(reference, reference.load_f32(raw))
        reference.close()

        worker, backend = self.worker(max_ready=1, _finalized_replay=True,
                                      _replay_directory=self.root)
        offset = OVERLAP + 17
        initial = worker.load_f32(raw, start_frame=2 * HOP + offset)
        clipped, = self.collect(worker, initial)
        self.assertEqual(backend.calls, 1)

        allow_archive = threading.Event()
        archived = []
        write = _ReplayFile.write

        def delayed_archive(disk, slot, start, request, *payload):
            if start == HOP and not allow_archive.wait(5):
                raise TimeoutError("test did not release the previous replay archive")
            entry = write(disk, slot, start, request, *payload)
            if entry is not None:
                archived.append(entry.start)
            return entry

        with patch.object(_ReplayFile, "write", new=delayed_archive):
            beginning = worker.seek(0)
            self.event(worker, "chunk", beginning)
            with worker._condition:
                self.assertTrue(worker._condition.wait_for(lambda: bool(worker._chunks), timeout=4))
                self.assertEqual(worker._chunks[0]["frame_start"], HOP)
                seek = worker.seek(HOP + offset)
            try:
                first = self.event(worker, "chunk", seek, timeout=1)
                successor = self.event(worker, "chunk", seek, timeout=1)
                self.assertEqual(first["frame_start"], HOP + offset)
                self.assertEqual(successor["frame_start"], 2 * HOP)
                self.assertEqual(successor["request_id"], clipped["request_id"])
                self.assertTrue(first["inference_reused"])
                self.assertTrue(successor["inference_reused"])
                np.testing.assert_array_equal(first["samples"], expected[1]["samples"][:, offset:])
                np.testing.assert_array_equal(successor["samples"], expected[2]["samples"])
            finally:
                allow_archive.set()
            self.event(worker, "complete", seek)
            worker.close()
        self.assertEqual(backend.calls, 3)
        self.assertEqual(archived, [HOP, 2 * HOP])
        self.assertIsNone(worker._finalized_hops.disk.fd)

    def test_seek_publishes_pending_successor_before_previous_archive_write(self):
        from tools.stems.worker import _ReplayFile

        raw = self.root / "seek-pending-successor.f32"
        np.resize(self.audio, (3 * HOP, CHANNELS)).astype("<f4").tofile(raw)
        reference, _ = self.worker()
        _, expected, expected_successor = self.collect(reference, reference.load_f32(raw))
        reference.close()

        worker, backend = self.worker(FakeRuntime(blocked=True), max_ready=1,
                                      _finalized_replay=True, _replay_directory=self.root)
        archive_entered = threading.Event()
        allow_archive = threading.Event()
        write = _ReplayFile.write
        archives = []

        def held_archive(disk, slot, start, request_id, *payload):
            if start == HOP:
                archive_entered.set()
                if not allow_archive.wait(5):
                    raise TimeoutError("test did not release the replay archive")
            entry = write(disk, slot, start, request_id, *payload)
            if entry is not None:
                archives.append(entry.start)
            return entry

        with patch.object(_ReplayFile, "write", new=held_archive):
            worker.load_f32(raw)
            backend.release()
            with worker._condition:
                self.assertTrue(worker._condition.wait_for(lambda: bool(worker._chunks), timeout=4))
                self.assertEqual(worker._chunks[0]["frame_start"], 0)
                warm = worker.seek(HOP + OVERLAP)
            try:
                backend.release()
                clipped = self.event(worker, "chunk", warm)
                self.assertEqual(clipped["frame_start"], HOP + OVERLAP)
                successor = self.event(worker, "started", warm)
                self.assertEqual(successor["window_start_frame"], 2 * HOP)
                self.assertTrue(backend.wait_call(successor["request_id"]))
                with worker._condition:
                    pending = worker._pending_inference.future

                offset = OVERLAP - 17
                seek = worker.seek(HOP + offset)
                first = self.event(worker, "chunk", seek)
                self.assertEqual((first["frame_start"], first["request_id"]), (HOP + offset, clipped["request_id"]))
                np.testing.assert_array_equal(first["samples"], expected["samples"][:, offset:])
                backend.release()
                pending.result(timeout=4)

                following = self.event(worker, "chunk", seek, timeout=1)
                self.assertEqual((following["frame_start"], following["request_id"]),
                                 (2 * HOP, successor["request_id"]))
                np.testing.assert_array_equal(following["samples"], expected_successor["samples"])
                self.assertTrue(archive_entered.wait(4))
                self.assertEqual(archives, [])
            finally:
                allow_archive.set()
                backend.release()
            self.event(worker, "complete", seek)
            worker.close()

        self.assertEqual(backend.calls, 3)
        self.assertEqual(archives, [HOP, 2 * HOP])
        self.assertIsNone(worker._finalized_hops.disk.fd)

    def test_replay_file_recovers_evicted_audio(self):
        raw = self.root / "file-replay.f32"
        np.resize(self.audio, (28 * HOP - 7, CHANNELS)).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1, _finalized_replay=True, _replay_directory=self.root)
        wanted = 8 * HOP
        reference = []
        generation = worker.load_f32(raw)
        while True:
            event = worker.poll(4)
            self.assertIsNotNone(event)
            self.assertNotEqual(event["event"], "error")
            if event["event"] == "chunk" and event["window_start_frame"] in (wanted, wanted + HOP):
                reference.append(event["samples"])
            if event["event"] == "complete":
                break
        self.assertEqual(len(reference), 2)
        finalized = worker._finalized_hops
        disk = finalized.disk
        if disk.fd is None:
            self.skipTest("Test filesystem lacks anonymous direct I/O")
        self.assertIsNone(finalized.get(wanted, finalized.source))
        self.assertIsNotNone(disk.find(wanted))
        self.assertEqual(os.fstat(disk.fd).st_nlink, 0)

        frame = wanted + 17
        calls = backend.calls
        replay = worker.seek(frame)
        first = self.event(worker, "chunk", replay)
        second = self.event(worker, "chunk", replay)
        self.assertEqual(backend.calls, calls)
        self.assertTrue(first["inference_reused"] and second["inference_reused"])
        np.testing.assert_array_equal(first["samples"], reference[0][:, 17:])
        np.testing.assert_array_equal(second["samples"], reference[1])
        self.collect(worker, replay)

        # Corrupt the body only. The independently verified overlap still
        # contributes to a later preroll, while full-hop replay rejects it.
        from tools.stems.worker import _BODY_STRIDE, _REPLAY_ALIGNMENT, _REPLAY_BYTES, _TAIL_STRIDE
        entry = disk.find(wanted)
        expected_overlap = disk.read(entry, overlap_only=True)[2]
        self.assertIsNotNone(expected_overlap)
        tail_offset = _REPLAY_BYTES - (entry.tail_slot + 1) * _TAIL_STRIDE
        body_offset = entry.slot * _BODY_STRIDE
        with memoryview(disk.buffer) as workspace:
            workspace[:_REPLAY_ALIGNMENT] = b"\xa5" * _REPLAY_ALIGNMENT
            self.assertEqual(os.pwritev(disk.fd, [workspace[:_REPLAY_ALIGNMENT]], body_offset), _REPLAY_ALIGNMENT)
        self.assertIsNone(disk.read(entry))
        _, samples, overlap = disk.read(entry, overlap_only=True)
        self.assertIsNone(samples)
        np.testing.assert_array_equal(overlap, expected_overlap)
        with memoryview(disk.buffer) as workspace:
            workspace[:_REPLAY_ALIGNMENT] = b"\x5a" * _REPLAY_ALIGNMENT
            self.assertEqual(os.pwritev(disk.fd, [workspace[:_REPLAY_ALIGNMENT]], tail_offset), _REPLAY_ALIGNMENT)
        self.assertIsNone(disk.read(entry, overlap_only=True))
        replay = worker.seek(frame)
        repaired = self.event(worker, "chunk", replay)
        next_chunk = self.event(worker, "chunk", replay)
        self.assertFalse(repaired.get("inference_reused", False))
        self.assertTrue(next_chunk["inference_reused"])
        self.assertEqual(backend.calls, calls + 1)
        np.testing.assert_array_equal(repaired["samples"], reference[0][:, 17:])
        np.testing.assert_array_equal(next_chunk["samples"], reference[1])

        worker.close()
        self.assertIsNone(disk.fd)
        self.assertEqual(list(self.root.glob("*replay*")), [raw])

    def test_disk_replay_reads_only_the_overlap_needed_for_a_gap(self):
        from tools.stems.worker import _BODY_STRIDE, _FINALIZED_HOPS, _REPLAY_SLOTS, _TAIL_STRIDE

        # Keep three consecutive hops on disk only. The third fails to
        # read, so only the overlap from the second should be needed.
        worker, backend, reference = self._check_whole_track_replay(frames=(_FINALIZED_HOPS + 4) * HOP)
        disk = worker._finalized_hops.disk
        failed_body = disk.find(3 * HOP).slot * _BODY_STRIDE
        preadv = os.preadv
        reads = []

        def short_read(fd, buffers, offset):
            if fd == disk.fd:
                if offset == failed_body:
                    return 0
                if offset >= _REPLAY_SLOTS * _BODY_STRIDE:
                    reads.append(sum(len(buffer) for buffer in buffers))
            return preadv(fd, buffers, offset)

        with patch("tools.stems.worker.os.preadv", new=short_read):
            generation = worker.seek(HOP)
            for expected in reference[1:]:
                chunk = self.event(worker, "chunk", generation)
                self.assertEqual(hashlib.sha256(chunk["samples"].tobytes()).digest(), expected)
            self.event(worker, "complete", generation)
        self.assertEqual(backend.calls, len(reference) + 1)
        self.assertEqual(sum(reads), _TAIL_STRIDE)

    def test_whole_track_replay_uses_distinct_disk_and_memory_hops(self):
        self._check_whole_track_replay()

    def test_rewind_only_computes_the_gap_left_by_a_forward_seek(self):
        # A seek into the overlap at hop 18 also requests hop 17.
        self._check_whole_track_replay(seek=18 * HOP + 17, skipped=3)

    def test_rewind_preserves_the_opening_after_a_seek_past_the_overlap(self):
        # Hop 26 starts without its predecessor. Completing it on rewind
        # should leave room for hop 25 without displacing hop 1 on disk.
        self._check_whole_track_replay(seek=26 * HOP + OVERLAP + 8, skipped=12)

    def test_rewind_keeps_the_last_partial_hop_in_the_overlap_space(self):
        self._check_whole_track_replay(tail_frames=OVERLAP)

    def test_rewind_fills_the_last_gap_and_recovers_a_missing_disk_successor(self):
        worker, backend, reference = self._check_whole_track_replay(
            seek=18 * HOP + 17, skipped=3, tail_frames=OVERLAP)

        # The full replay can omit the tail of hop 17 while hop 18 is on
        # disk. Losing that copy must not change the overlap on playback.
        disk = worker._finalized_hops.disk
        with worker._condition:
            entry = disk.find(18 * HOP)
            self.assertIsNotNone(entry)
            disk.forget(entry)
        replay = worker.seek(17 * HOP)
        for index in range(17, len(reference)):
            chunk = self.event(worker, "chunk", replay)
            self.assertEqual(hashlib.sha256(chunk["samples"].tobytes()).digest(), reference[index])
        self.event(worker, "complete", replay)
        self.assertEqual(backend.calls, len(reference) + 2)

    def test_longer_rewind_reconstructs_a_missing_compact_successor(self):
        # Play 4:30. A full rewind fits only when adjacent disk hops
        # share the space otherwise reserved for their overlap tails.
        worker, backend, reference = self._check_whole_track_replay(frames=270 * RATE)
        disk = worker._finalized_hops.disk
        with worker._condition:
            self.assertIsNone(disk.find(HOP).tail_slot)
            missing = disk.find(2 * HOP)
            self.assertIsNotNone(missing)
            disk.forget(missing)
        generation = worker.seek(HOP)
        for index in range(1, len(reference)):
            chunk = self.event(worker, "chunk", generation)
            self.assertEqual(hashlib.sha256(chunk["samples"].tobytes()).digest(), reference[index])
        self.event(worker, "complete", generation)
        self.assertEqual(backend.calls, len(reference) + 2)

    def _replay_with_missing_successor(self):
        raw = self.root / "clipped-successor.f32"
        np.resize(self.audio, (2 * HOP + OVERLAP + 137, CHANNELS)).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1, _finalized_replay=True)
        reference = self.collect(worker, worker.load_f32(raw))

        # Model a lost replay body. Its predecessor no longer has a tail.
        with worker._condition:
            replay = worker._finalized_hops
            self.assertNotIn(HOP, replay.tails)
            del replay.hops[2 * HOP]
        return worker, backend, reference

    def test_seek_near_pending_successor_keeps_overlap_rebuilt_during_replay(self):
        for frame in (HOP, 2 * HOP + 17):
            with self.subTest(frame=frame):
                worker, backend, reference = self._replay_with_missing_successor()
                calls = backend.calls
                backend.blocked = True
                backend.release()  # Rebuild the overlap, then hold the target.
                replay = worker.seek(HOP)
                first = self.event(worker, "chunk", replay)
                np.testing.assert_array_equal(first["samples"], reference[1]["samples"])
                self.assertTrue(backend.wait_call(calls + 2))

                latest = worker.seek(frame)
                backend.blocked = False
                backend.release()
                chunks = self.collect(worker, latest)
                self.assertEqual(backend.calls, calls + 2)
                self.assertEqual(chunks[-1]["request_id"], calls + 2)
                np.testing.assert_array_equal(np.concatenate([c["samples"] for c in chunks], axis=1),
                                              np.concatenate([c["samples"] for c in reference], axis=1)[:, frame:])
                with worker._condition:
                    self.assertLessEqual(worker._replay_cache_bytes_locked(), _CACHE_PCM_BYTES)
                worker.close()

    def test_rewind_binds_rebuilt_overlap_to_cached_successor(self):
        worker, backend, reference = self._replay_with_missing_successor()
        # A late cue caches the weighted target without its missing overlap.
        clipped, = self.collect(worker, worker.seek(2 * HOP + OVERLAP))
        generation = worker.seek(HOP)
        first = self.event(worker, "chunk", generation)
        self.assertNotIn("preroll_request_id", first)
        rebuilt = self.event(worker, "started", generation)
        self.assertTrue(rebuilt["preroll"])
        self.assertEqual(rebuilt["window_start_frame"], HOP)
        last, = self.collect(worker, generation)
        self.assertEqual(backend.calls, 5)
        np.testing.assert_array_equal(last["samples"], reference[2]["samples"])
        self.assertTrue(last["inference_reused"])
        self.assertEqual(last["request_id"], clipped["request_id"])
        self.assertEqual(last["preroll_request_id"], rebuilt["request_id"])

    def test_rewind_reuses_rebuilt_overlap_while_successor_is_pending(self):
        worker, backend, reference = self._check_whole_track_replay(frames=270 * RATE)
        disk = worker._finalized_hops.disk
        with worker._condition:
            self.assertIsNone(disk.find(HOP).tail_slot)
            disk.forget(disk.find(2 * HOP))

        # Rebuild the missing overlap, then rewind one hop while the
        # successor is still running. Its predecessor's body is on disk.
        calls = backend.calls
        backend.blocked = True
        backend.release()
        worker.seek(2 * HOP)
        self.assertTrue(backend.wait_call(calls + 2))
        generation = worker.seek(HOP)
        first = self.event(worker, "chunk", generation)
        self.assertEqual(hashlib.sha256(first["samples"].tobytes()).digest(), reference[1])
        backend.blocked = False
        backend.release()

        for expected in reference[2:]:
            chunk = self.event(worker, "chunk", generation)
            self.assertEqual(hashlib.sha256(chunk["samples"].tobytes()).digest(), expected)
        self.event(worker, "complete", generation)
        self.assertEqual(backend.calls, calls + 2)
        with worker._condition:
            self.assertLessEqual(worker._replay_cache_bytes_locked(), _CACHE_PCM_BYTES)

    def test_full_rewind_recovers_a_lost_opening_overlap(self):
        worker, backend, reference = self._check_whole_track_replay(frames=48 * HOP)
        disk = worker._finalized_hops.disk
        # The opening body remains pinned. Losing its saved successor
        # requires the opening overlap again for this interior cue.
        with worker._condition:
            disk.forget(disk.find(HOP))
        replay = worker.seek(HOP)
        for expected in reference[1:]:
            chunk = self.event(worker, "chunk", replay)
            self.assertEqual(hashlib.sha256(chunk["samples"].tobytes()).digest(), expected)
        self.event(worker, "complete", replay)
        self.assertEqual(backend.calls, len(reference) + 2)

    def test_rewind_keeps_the_suffix_after_overlap_preroll_at_capacity(self):
        # The seek uses hop 14 for overlap only. It still has a weighted
        # body while the remaining track fills the cache. Replaying that
        # hop must leave the entire suffix available for the next rewind.
        self._check_whole_track_replay(frames=47 * HOP + OVERLAP, seek=15 * HOP + 17)

    def _check_whole_track_replay(self, *, seek=None, skipped=0, tail_frames=None, frames=None):
        from tools.stems.worker import _FINALIZED_HOPS, _REPLAY_SLOTS, REPLAY_DISK_BYTES

        # The opening has its own slot. Finish just short of the last full
        # hop or append a short final hop in the unused overlap space.
        if frames is None:
            frames = (1 + _REPLAY_SLOTS + _FINALIZED_HOPS) * HOP
            frames += tail_frames if tail_frames is not None else -13
        count = (frames + HOP - 1) // HOP
        raw = self.root / "whole-track.f32"
        np.resize(self.audio, (frames, CHANNELS)).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1, _finalized_replay=True, _replay_directory=self.root)

        def play(generation):
            hashes = []
            for index in range(count):
                chunk = self.event(worker, "chunk", generation)
                self.assertEqual(chunk["frame_start"], index * HOP)
                hashes.append(hashlib.sha256(chunk["samples"].tobytes()).digest())
            self.event(worker, "complete", generation)
            return hashes

        opening = worker.load_f32(raw)
        if seek is not None:
            for _ in range(13):
                self.event(worker, "chunk", opening)
            # Keep hop 13 queued so the producer cannot start hop 14.
            with worker._condition:
                self.assertTrue(worker._condition.wait_for(lambda: len(worker._chunks) == 1, timeout=4))
                self.assertEqual(worker._chunks[0]["frame_start"], 13 * HOP)
            late = worker.seek(seek)
            for _ in range(seek // HOP, count):
                self.event(worker, "chunk", late)
            self.event(worker, "complete", late)
            self.assertEqual(backend.calls, count - skipped)
            opening = worker.seek(0)

        reference = play(opening)
        disk = worker._finalized_hops.disk
        if disk.fd is None:
            self.skipTest("Test filesystem lacks anonymous direct I/O")
        self.assertEqual(backend.calls, count)
        self.assertEqual(play(worker.seek(0)), reference)
        self.assertEqual(backend.calls, count)
        with worker._condition:
            if frames <= (1 + _REPLAY_SLOTS + _FINALIZED_HOPS) * HOP + OVERLAP:
                self.assertLessEqual(len(disk.entries), _REPLAY_SLOTS)
            self.assertLessEqual(os.fstat(disk.fd).st_size, REPLAY_DISK_BYTES)
            self.assertLessEqual(worker._replay_cache_bytes_locked(), _CACHE_PCM_BYTES)
        return worker, backend, reference

    def test_interior_rewind_keeps_the_repeated_cue_and_archived_suffix(self):
        from tools.stems.worker import _REPLAY_SLOTS

        raw = self.root / "interior-disk-replay.f32"
        count = 2 * _REPLAY_SLOTS + 1
        np.resize(self.audio, (count * HOP - 13, CHANNELS)).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1, _finalized_replay=True, _replay_directory=self.root)
        generation = worker.load_f32(raw)
        reference = {}
        for index in range(count):
            chunk = self.event(worker, "chunk", generation)
            trim = 17 if index == 1 else 0
            reference[index] = hashlib.sha256(chunk["samples"][:, trim:].tobytes()).digest()
        self.event(worker, "complete", generation)
        disk = worker._finalized_hops.disk
        if disk.fd is None:
            self.skipTest("Test filesystem lacks anonymous direct I/O")

        # The cue maps to the only disk copy of the first archived hop.
        # Repeat half a rotation, then play through the original suffix.
        calls = backend.calls
        cue = HOP + 17
        length = _REPLAY_SLOTS // 2
        first = worker.seek(cue)
        for _ in range(length):
            self.event(worker, "chunk", first)
        with worker._condition:
            self.assertTrue(worker._condition.wait_for(lambda: len(worker._chunks) == 1, timeout=4))

        replay = worker.seek(cue)
        for index in range(1, count):
            chunk = self.event(worker, "chunk", replay)
            self.assertEqual(chunk["frame_start"], max(index * HOP, cue))
            self.assertEqual(hashlib.sha256(chunk["samples"].tobytes()).digest(), reference[index])
            if index <= length or index > _REPLAY_SLOTS:
                self.assertTrue(chunk.get("inference_reused"), f"recomputed hop {index}")
        self.event(worker, "complete", replay)
        self.assertEqual(backend.calls - calls, _REPLAY_SLOTS)
        self.assertLessEqual(len(disk.entries), _REPLAY_SLOTS)
        with worker._condition:
            self.assertLessEqual(worker._replay_cache_bytes_locked(), _CACHE_PCM_BYTES)

    def test_repeated_early_seek_reuses_its_own_disk_range(self):
        raw = self.root / "earlier-disk-replay.f32"
        frames = 75 * HOP
        np.resize(self.audio, (frames, CHANNELS)).astype("<f4").tofile(raw)
        worker, _ = self.worker(max_ready=1, _finalized_replay=True, _replay_directory=self.root)
        self.event(worker, "chunk", worker.load_f32(raw))
        late = worker.seek(45 * HOP + 17)
        self.event(worker, "complete", late, timeout=8)
        if worker._finalized_hops.disk.fd is None:
            self.skipTest("Test filesystem lacks anonymous direct I/O")

        def replay_early(require_reuse):
            start = 3 * HOP + 17
            generation = worker.seek(start)
            hashes = []
            for window in range(3, 24):
                chunk = self.event(worker, "chunk", generation)
                self.assertEqual(chunk["frame_start"], max(start, window * HOP))
                if require_reuse:
                    self.assertTrue(chunk.get("inference_reused", False), f"recomputed early hop {window}")
                hashes.append(hashlib.sha256(chunk["samples"].tobytes()).digest())
            return hashes

        first = replay_early(require_reuse=False)
        self.assertEqual(replay_early(require_reuse=True), first)

    def test_opening_rewind_preserves_future_hop_only_on_disk(self):
        for frame in (0, 17, OVERLAP + 17):
            with self.subTest(frame=frame):
                self._check_opening_rewind_preserves_future_hop(frame)

    def _check_opening_rewind_preserves_future_hop(self, opening_frame):
        from tools.stems.worker import _REPLAY_SLOTS

        target = _REPLAY_SLOTS + 1
        offset = 17
        raw = self.root / "forward-disk-replay.f32"
        frames = (target + _REPLAY_SLOTS) * HOP
        np.resize(self.audio, (frames, CHANNELS)).astype("<f4").tofile(raw)
        worker, _ = self.worker(max_ready=1, _finalized_replay=True, _replay_directory=self.root)
        self.event(worker, "chunk", worker.load_f32(raw))
        late = worker.seek(target * HOP + offset)
        expected = self.event(worker, "chunk", late)["samples"]
        # Drain the forward suffix one hop at a time. This checks progress
        # without imposing an aggregate I/O deadline on the replay fixture.
        for index in range(target + 1, target + _REPLAY_SLOTS):
            chunk = self.event(worker, "chunk", late)
            self.assertEqual((chunk["frame_start"], chunk["frames"]), (index * HOP, HOP))
        self.assertEqual(self.event(worker, "complete", late)["frame_start"], frames)
        finalized = worker._finalized_hops
        disk = finalized.disk
        if disk.fd is None:
            self.skipTest("Test filesystem lacks anonymous direct I/O")
        self.assertEqual(len(disk.entries), _REPLAY_SLOTS)
        self.assertIsNone(finalized.get(target * HOP, finalized.source))
        self.assertIsNotNone(disk.find(target * HOP))

        rewind = worker.seek(opening_frame)
        for index in range(target + 1):
            chunk = self.event(worker, "chunk", rewind)
            self.assertEqual(chunk["frame_start"], max(opening_frame, index * HOP))
        self.assertTrue(chunk.get("inference_reused", False))
        np.testing.assert_array_equal(chunk["samples"][:, offset:], expected)
        with worker._condition:
            self.assertLessEqual(len(disk.entries), _REPLAY_SLOTS)
            self.assertLessEqual(worker._replay_cache_bytes_locked(), _CACHE_PCM_BYTES)
        worker.close()
        self.assertIsNone(disk.fd)

    def test_seek_reuses_disk_preroll_while_successor_is_pending(self):
        raw = self.root / "disk-preroll.f32"
        np.resize(self.audio, (23 * HOP - 7, CHANNELS)).astype("<f4").tofile(raw)
        target = 3 * HOP
        predecessor = target - HOP
        frame = target + 17
        reference, _ = self.worker(max_ready=1)
        reference_seek = reference.load_f32(raw, start_frame=frame)
        expected = self.event(reference, "chunk", reference_seek)
        expected_following = self.event(reference, "chunk", reference_seek)
        reference.close()

        worker, backend = self.worker(max_ready=1, _finalized_replay=True, _replay_directory=self.root)
        initial = worker.load_f32(raw)
        for _ in range(2):
            self.event(worker, "chunk", initial)
        with worker._condition:
            # Leave the predecessor queued so the next model window has not started.
            self.assertTrue(worker._condition.wait_for(lambda: len(worker._chunks) == 1, timeout=4))
            self.assertEqual(worker._chunks[0]["window_start_frame"], predecessor)
        self.collect(worker, worker.seek(5 * HOP + OVERLAP))
        finalized = worker._finalized_hops
        disk = finalized.disk
        if disk.fd is None:
            self.skipTest("Test filesystem lacks anonymous direct I/O")
        self.assertIsNone(finalized.get(predecessor, finalized.source))
        self.assertIsNotNone(disk.find(predecessor))
        self.assertIsNone(disk.find(target))

        backend.blocked = True
        warmed = worker.seek(target + OVERLAP)
        self.assertEqual(self.event(worker, "started", warmed)["window_start_frame"], target)
        backend.release()
        steady = self.event(worker, "chunk", warmed)
        pending = self.event(worker, "started", warmed)
        self.assertEqual(pending["window_start_frame"], target + HOP)
        self.assertTrue(backend.wait_call(pending["request_id"]))
        calls = backend.calls
        preadv = os.preadv
        replay_reads = []

        def record_replay_read(fd, buffers, offset):
            if fd == disk.fd:
                replay_reads.append(sum(len(buffer) for buffer in buffers))
            return preadv(fd, buffers, offset)

        try:
            with patch("tools.stems.worker.os.preadv", new=record_replay_read):
                recovery = worker.seek(frame)
                replay = self.event(worker, "chunk", recovery, timeout=1)
            self.assertEqual(sum(replay_reads), disk._block_length(OVERLAP * len(STEMS) * CHANNELS * 4))
            self.assertEqual(worker.statistics()["inflight"]["request_id"], pending["request_id"])
            self.assertEqual(backend.calls, calls)
            self.assertEqual(replay["request_id"], steady["request_id"])
            self.assertEqual(replay["frame_start"], frame)
            self.assertTrue(replay["inference_reused"])
            np.testing.assert_array_equal(replay["samples"], expected["samples"])
        finally:
            backend.release()
        following = self.event(worker, "chunk", recovery)
        self.assertEqual(following["request_id"], pending["request_id"])
        np.testing.assert_array_equal(following["samples"], expected_following["samples"])

    def test_nearby_rewind_preserves_cached_suffix_after_missing_windows(self):
        target_window = 2
        latest = target_window + _SEEK_CACHE_WINDOWS
        target_frame = target_window * HOP + 1
        raw = self.root / "midtrack-rewind.f32"
        fixture(self.root / "midtrack-rewind.wav", (latest + 2) * HOP).astype("<f4").tofile(raw)
        worker, _ = self.worker(max_ready=1)
        generation = worker.load_f32(raw)
        played = [self.event(worker, "chunk", generation) for _ in range(latest)]
        with worker._condition:
            self.assertTrue(worker._condition.wait_for(lambda: len(worker._chunks) == 1, timeout=4))
            queued = worker._chunks[0]
            self.assertEqual(queued["frame_start"], latest * HOP)
        played.append(queued)

        replay = worker.seek(target_frame)
        for index in range(target_window, latest + 1):
            chunk = self.event(worker, "chunk", replay)
            trim = 1 if index == target_window else 0
            self.assertEqual(chunk["frame_start"], index * HOP + trim)
            np.testing.assert_array_equal(chunk["samples"], played[index]["samples"][:, trim:])
            if index > target_window:
                self.assertTrue(chunk.get("inference_reused"), f"cached replay window {index} was recomputed")
                self.assertEqual(chunk["request_id"], played[index]["request_id"])

    def test_cold_preroll_preserves_suffix_when_rewind_target_is_in_range(self):
        capacity = _SEEK_CACHE_WINDOWS
        target_window = 2
        first_cached = target_window + capacity
        total = (first_cached + capacity - 1) * HOP + OVERLAP + 137
        raw = self.root / "cold-preroll-suffix.f32"
        fixture(self.root / "cold-preroll-suffix.wav", total).astype("<f4").tofile(raw)
        reference, _ = self.worker()
        continuous = self.collect(reference, reference.load_f32(raw))
        worker, backend = self.worker(max_ready=1)
        cached = self.collect(worker, worker.load_f32(raw, start_frame=first_cached * HOP + OVERLAP))
        self.assertEqual(backend.calls, capacity)

        frame = target_window * HOP + 1
        replay = self.collect(worker, worker.seek(frame))

        self.assertEqual(len(replay), len(continuous) - target_window)
        for index, piece in enumerate(replay, target_window):
            trim = 1 if index == target_window else 0
            self.assertEqual(piece["frame_start"], index * HOP + trim)
            np.testing.assert_array_equal(piece["samples"], continuous[index]["samples"][:, trim:])
        retained = replay[-capacity:]
        self.assertEqual([piece["request_id"] for piece in retained],
                         [piece["request_id"] for piece in cached])
        self.assertTrue(all(piece.get("inference_reused") for piece in retained))
        self.assertEqual(backend.calls, 2 * capacity + 1)

    def test_opening_replay_preserves_forward_cache_after_a_long_gap(self):
        capacity = _SEEK_CACHE_WINDOWS
        count = 2 * capacity + 2
        raw = self.root / "opening-replay-full-cache.f32"
        audio = fixture(self.root / "opening-replay-full-cache.wav", count * HOP)
        audio.astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1)
        continuous = self.collect(worker, worker.load_f32(raw))
        self.assertEqual(backend.calls, count)

        replay = self.collect(worker, worker.seek(0))

        self.assertEqual(len(replay), count)
        for index, (piece, initial) in enumerate(zip(replay, continuous, strict=True)):
            self.assertEqual(piece["frame_start"], index * HOP)
            np.testing.assert_array_equal(piece["samples"], initial["samples"])
        retained = [replay[0], *replay[-(capacity - 1):]]
        self.assertTrue(all(piece.get("inference_reused") for piece in retained))
        self.assertEqual([piece["request_id"] for piece in retained],
                         [continuous[0]["request_id"],
                          *[piece["request_id"] for piece in continuous[-(capacity - 1):]]])
        self.assertEqual(backend.calls, 2 * count - capacity)

    def test_long_interior_rewind_retains_forward_windows(self):
        capacity = _SEEK_CACHE_WINDOWS
        target = 2
        count = 2 * capacity + target + 2
        raw = self.root / "interior-long-rewind.f32"
        fixture(self.root / "interior-long-rewind.wav", count * HOP).astype("<f4").tofile(raw)
        worker, backend = self.worker(max_ready=1)
        continuous = self.collect(worker, worker.load_f32(raw))
        calls = backend.calls
        self.assertEqual(calls, count)

        frame = target * HOP + 1
        replayed = self.collect(worker, worker.seek(frame))

        self.assertEqual(len(replayed), count - target)
        for index, chunk in enumerate(replayed, start=target):
            trim = 1 if index == target else 0
            original = continuous[index]
            self.assertEqual(chunk["frame_start"], original["frame_start"] + trim)
            np.testing.assert_array_equal(chunk["samples"], original["samples"][:, trim:])
        for chunk, original in zip(replayed[-(capacity - 1):],
                                   continuous[-(capacity - 1):], strict=True):
            self.assertTrue(chunk.get("inference_reused"), chunk["window_start_frame"])
            self.assertEqual(chunk["request_id"], original["request_id"])
        self.assertEqual(backend.calls, calls + count - target - (capacity - 1) + 1)

    def test_return_seek_can_reuse_completed_window_with_all_cache_slots_full(self):
        capacity = _SEEK_CACHE_WINDOWS
        full_cache = {index * HOP for index in range(1, capacity + 1)}
        raw = self.root / "full-seek-cache.f32"
        audio = fixture(self.root / "full-seek-cache.wav", (capacity + 3) * HOP + OVERLAP + 137)
        audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        continuous = self.collect(reference, reference.load_f32(raw))

        for action in ("return_before_validation", "return_during_validation",
                       "return_for_following_window", "continue_away"):
            with self.subTest(action=action):
                worker, backend = self.worker(FakeRuntime(blocked=True), max_ready=1)
                try:
                    initial = worker.load_f32(raw)
                    for call in range(1, capacity + 2):
                        self.assertTrue(backend.wait_call(call))
                        backend.release()
                        self.event(worker, "chunk", initial)
                    self.assertTrue(backend.wait_call(capacity + 2))
                    with worker._condition:
                        self.assertEqual(set(worker._weighted_windows), full_cache)

                    entered, resume = threading.Event(), threading.Event()
                    remember = worker._remember_superseded_seek_window
                    finite = np.isfinite

                    def pause_validation():
                        entered.set()
                        if not resume.wait(3):
                            raise TimeoutError("test did not release the superseded reply")

                    def wait_during_validation(samples):
                        pause_validation()
                        return finite(samples)

                    def handoff(command, pending, output):
                        if action == "return_during_validation":
                            with patch("tools.stems.worker.np.isfinite", wait_during_validation):
                                return remember(command, pending, output)
                        pause_validation()
                        return remember(command, pending, output)

                    with patch.object(worker, "_remember_superseded_seek_window", side_effect=handoff):
                        try:
                            worker.seek((capacity + 3) * HOP + OVERLAP)
                            backend.release()
                            self.assertTrue(entered.wait(2), "superseded reply did not reach validation")
                            needs_following = action == "return_for_following_window"
                            index = capacity if needs_following else capacity + 1
                            offset = OVERLAP + 37 if needs_following else 0
                            if action != "continue_away":
                                generation = worker.seek(index * HOP + offset)
                        finally:
                            resume.set()
                        if action == "continue_away":
                            self.assertTrue(backend.wait_call(capacity + 3))
                            with worker._condition:
                                self.assertEqual(set(worker._weighted_windows), full_cache)
                            index = 1
                            generation = worker.seek(index * HOP)
                        chunk = self.event(worker, "chunk", generation, timeout=1)

                        if needs_following:
                            # The late return needs more than the clipped first hop.
                            # Both replies can supply it without another inference.
                            following = self.event(worker, "chunk", generation, timeout=1)
                            self.assertEqual((following["request_id"], following["frame_start"]), (capacity + 2, (capacity + 1) * HOP))
                            self.assertIs(following["inference_reused"], True)
                            np.testing.assert_array_equal(following["samples"], continuous[capacity + 1]["samples"])

                    self.assertEqual((chunk["request_id"], chunk["frame_start"]), (index + 1, index * HOP + offset))
                    self.assertIs(chunk["inference_reused"], True)
                    np.testing.assert_array_equal(chunk["samples"], continuous[index]["samples"][:, offset:])
                    if action != "continue_away":
                        with worker._condition:
                            self.assertEqual(set(worker._weighted_windows), (full_cache - {HOP}) | {(capacity + 1) * HOP})
                finally:
                    worker.close(timeout=0.05)

    def test_return_seek_preserves_completed_suffix_with_full_cache(self):
        count = _SEEK_CACHE_WINDOWS + 2
        raw = self.root / "return-seek.f32"
        np.resize(self.audio, (count * HOP, CHANNELS)).astype("<f4").tofile(raw)
        reference, _ = self.worker()
        continuous = self.collect(reference, reference.load_f32(raw))

        worker, backend = self.worker(FakeRuntime(blocked=True), max_ready=1, _finalized_replay=True)
        # Clip each window past its overlap so it occupies a weighted slot.
        # Leave each chunk queued until the next seek to suppress read-ahead.
        initial = worker.load_f32(raw, start_frame=count * HOP)
        self.event(worker, "complete", initial)
        suffix = []
        for index in range(2, count):
            worker.seek(index * HOP + OVERLAP)
            backend.release()
            with worker._condition:
                self.assertTrue(worker._condition.wait_for(lambda: bool(worker._chunks), timeout=3))
                suffix.append(worker._chunks[0]["request_id"])

        rewind = worker.seek(HOP + OVERLAP)
        pending = self.event(worker, "started", rewind)
        offset = OVERLAP + 37
        remember = worker._remember_superseded_seek_window
        returned = []

        def return_during_handoff(*args):
            returned.append(worker.seek(HOP + offset))
            return remember(*args)

        # Seek away while the missing window runs, then back as it arrives.
        with patch.object(worker, "_remember_superseded_seek_window", side_effect=return_during_handoff):
            worker.seek(0)
            backend.release(count)
            first = self.event(worker, "chunk")
        self.assertEqual(returned, [first["generation"]])
        self.assertEqual(first["frame_start"], HOP + offset)
        self.assertEqual(first["request_id"], pending["request_id"])
        np.testing.assert_array_equal(first["samples"], continuous[1]["samples"][:, offset:])
        following = self.collect(worker, first["generation"])
        self.assertEqual([chunk["request_id"] for chunk in following], suffix)
        self.assertEqual(backend.calls, count - 1)
        for chunk, expected in zip(following, continuous[2:], strict=True):
            np.testing.assert_array_equal(chunk["samples"], expected["samples"])
        with worker._condition:
            self.assertLessEqual(worker._replay_cache_bytes_locked(), _CACHE_PCM_BYTES)

    def test_cold_seek_reuses_completed_successor_with_full_cache(self):
        capacity = _SEEK_CACHE_WINDOWS
        target = capacity + 2
        successor = target + 1
        raw = self.root / "cold-seek-successor.f32"
        fixture(self.root / "cold-seek-successor.wav", (successor + 1) * HOP).astype("<f4").tofile(raw)
        reference, _ = self.worker()
        continuous = self.collect(reference, reference.load_f32(raw))

        worker, backend = self.worker(FakeRuntime(blocked=True), max_ready=1)
        initial = worker.load_f32(raw, start_frame=HOP + OVERLAP)
        for call in range(1, capacity + 1):
            self.assertTrue(backend.wait_call(call))
            backend.release()
            self.event(worker, "chunk", initial)
        self.assertTrue(backend.wait_call(capacity + 1))
        with worker._condition:
            self.assertEqual(set(worker._weighted_windows),
                             {index * HOP for index in range(1, capacity + 1)})

        forward = worker.seek(successor * HOP + OVERLAP)
        backend.release()
        pending = self.event(worker, "started", forward)
        self.assertEqual(pending["window_start_frame"], successor * HOP)
        backend.cancel_inference = Mock(side_effect=AssertionError("The immediate successor must be reusable"))

        offset = OVERLAP - 137
        recovery = worker.seek(target * HOP + offset)
        # Leave a permit for the regression's duplicate so the request
        # identity can be compared after playback completes.
        backend.release(4)
        first, following = self.collect(worker, recovery)

        self.assertEqual(first["frame_start"], target * HOP + offset)
        self.assertEqual(following["frame_start"], successor * HOP)
        self.assertEqual(following["request_id"], pending["request_id"])
        self.assertTrue(following.get("inference_reused"))
        self.assertEqual(backend.calls, capacity + 4)
        backend.cancel_inference.assert_not_called()
        np.testing.assert_array_equal(first["samples"], continuous[target]["samples"][:, offset:])
        np.testing.assert_array_equal(following["samples"], continuous[successor]["samples"])
        with worker._condition:
            self.assertLessEqual(len(worker._weighted_windows), capacity)

    def test_cached_rewind_keeps_inflight_successor_of_first_gap_with_full_cache(self):
        self._check_rewind_gap(0)

    def test_cold_rewind_keeps_cached_suffix_after_inflight_successor(self):
        self._check_rewind_gap(HOP)

    def _check_rewind_gap(self, start):
        count = _SEEK_CACHE_WINDOWS + 3
        raw = self.root / "rewind-gap.f32"
        fixture(self.root / "rewind-gap.wav", count * HOP).astype("<f4").tofile(raw)
        worker, backend = self.worker(FakeRuntime(blocked=True), max_ready=1, _finalized_replay=True)

        # Queue the opening and a full suffix of clipped windows. Leave
        # each chunk queued until the next seek to prevent read-ahead.
        def fill_slot():
            backend.release()
            with worker._condition:
                self.assertTrue(worker._condition.wait_for(lambda: bool(worker._chunks), timeout=3))

        worker.load_f32(raw)
        fill_slot()
        for index in range(3, count):
            worker.seek(index * HOP + OVERLAP)
            fill_slot()

        # Window 1 is missing. Window 2 is already running when we rewind.
        forward = worker.seek(2 * HOP + OVERLAP)
        pending = self.event(worker, "started", forward)
        self.assertEqual(pending["window_start_frame"], 2 * HOP)
        rewind = worker.seek(start)
        chunks = []
        if start == 0:
            chunks.append(self.event(worker, "chunk", rewind))
            self.assertTrue(chunks[0]["inference_reused"])
        backend.release(count)
        chunks.extend(self.collect(worker, rewind))
        self.assertEqual(chunks[2 - start // HOP]["request_id"], pending["request_id"])
        self.assertEqual(backend.calls, count)
        with worker._condition:
            self.assertLessEqual(worker._replay_cache_bytes_locked(), _CACHE_PCM_BYTES)

        reference, _ = self.worker(max_ready=1)
        linear = reference.load_f32(raw)
        if start:
            self.event(reference, "chunk", linear)
        self.assertEqual(len(chunks), count - start // HOP)
        for chunk in chunks:
            expected = self.event(reference, "chunk", linear)
            np.testing.assert_array_equal(chunk["samples"], expected["samples"])

    def test_cached_seek_cancels_distant_inference_at_first_cache_miss(self):
        self.check_cached_seek_cancellation((_SEEK_CACHE_WINDOWS + 3) * HOP, 0)

    def test_clipped_cached_seek_prioritizes_the_missing_reserve_hop(self):
        # The last converter cell leaves only 147 raw frames. The next hop
        # fills the reserve without waiting for the one after it.
        self.check_cached_seek_cancellation(2 * HOP, HOP - 147)

    def check_cached_seek_cancellation(self, distant, target):
        class BlockedDistantRuntime(FakeRuntime):
            def __init__(self):
                super().__init__()
                self.cancelled_ids = []
                self.cancelled = threading.Event()
                self.release_distant = threading.Event()

            def cancel_inference(self, request_id):
                self.cancelled_ids.append(request_id)
                self.cancelled.set()
                self.release_distant.set()

            def infer(self, samples, request_id):
                if request_id == 2:
                    if not self.release_distant.wait(4):
                        raise TimeoutError("test did not release the distant request")
                    if request_id in self.cancelled_ids:
                        raise _InferenceCancelled
                return super().infer(samples, request_id)

        raw = self.root / "cached-prefix-distant-inference.f32"
        with raw.open("wb") as stream:
            for _ in range((_SEEK_CACHE_WINDOWS + 6) // 2):
                self.audio.astype("<f4").tofile(stream)

        reference, _ = self.worker(max_ready=1)
        generation = reference.load_f32(raw)
        expected = [self.event(reference, "chunk", generation) for _ in range(2)]
        reference.close()

        worker, fake = self.worker(BlockedDistantRuntime(), max_ready=1)
        # Fill exactly one opening slot before seeking away. Polling would
        # free the slot and allow a pending successor in the original load.
        worker.load_f32(raw)
        with worker._condition:
            self.assertTrue(worker._condition.wait_for(
                lambda: worker.statistics()["ready_count"] == 1, timeout=3))
        far = worker.seek(distant + OVERLAP)
        blocked = self.event(worker, "started", far)
        self.assertEqual((blocked["request_id"], blocked["window_start_frame"]), (2, distant))
        try:
            nearby = worker.seek(target)
            prefix = self.event(worker, "chunk", nearby)
            self.assertTrue(prefix["inference_reused"])
            np.testing.assert_array_equal(prefix["samples"], expected[0]["samples"][:, target:])
            self.assertTrue(fake.cancelled.wait(2), "obsolete work blocked the first cache miss")
            started = self.event(worker, "started", nearby)
            self.assertEqual(started["window_start_frame"], HOP)
            fresh = self.event(worker, "chunk", nearby)
            self.assertEqual(fresh["frame_start"], HOP)
            self.assertEqual(fresh["request_id"], started["request_id"])
            np.testing.assert_array_equal(fresh["samples"], expected[1]["samples"])
            self.assertEqual(fake.cancelled_ids, [blocked["request_id"]])
            self.assertEqual(worker.statistics()["discarded_count"], 1)
        finally:
            fake.release_distant.set()
            worker.close()
        self.assertTrue(fake.closed)
        self.assertFalse(fake.aborted)

    def test_cancel_and_replacement_interrupt_obsolete_work_before_reusing_runtime(self):
        original = self.root / "original.f32"
        replacement = self.root / "replacement.f32"
        self.audio.astype("<f4").tofile(original)
        self.audio[::-1].astype("<f4").tofile(replacement)
        for action, target in (("cancel", original), ("replace", replacement)):
            with self.subTest(action=action):
                worker, fake = self.worker(CancellableRuntime(), max_ready=1)
                old = worker.load_f32(original)
                pending = self.event(worker, "started", old)
                try:
                    if action == "cancel":
                        worker.cancel()
                    else:
                        latest = worker.load_f32(replacement)
                    self.assertTrue(fake.cancelled.wait(1), "obsolete inference still holds the worker")
                    if action == "cancel":
                        latest = worker.seek(0)
                finally:
                    fake.acknowledge.set()

                discarded = self.event(worker, "discarded", old)
                self.assertEqual(fake.cancelled_ids, [pending["request_id"]])
                self.assertEqual(discarded["request_id"], pending["request_id"])
                actual = self.event(worker, "chunk", latest)
                worker.close()
                self.assertEqual(fake.starts, 1)
                self.assertFalse(fake.aborted)
                reference, _ = self.worker(max_ready=1)
                expected = self.event(reference, "chunk", reference.load_f32(target))
                reference.close()
                self.assertEqual(actual["source_id"], expected["source_id"])
                np.testing.assert_array_equal(actual["samples"], expected["samples"])

    def test_cold_seek_retires_only_the_obsolete_request(self):
        raw = self.root / "distant-seek.f32"
        audio = self.audio.astype("<f4")
        with raw.open("wb") as stream:
            for _ in range((_SEEK_CACHE_WINDOWS + 4) // 2):
                audio.tofile(stream)
        forward = (_SEEK_CACHE_WINDOWS + 2) * HOP + 17
        later = (_SEEK_CACHE_WINDOWS + 3) * HOP
        rewind = HOP + 17
        nearby_forward = 3 * HOP + 17
        nearby_later = 4 * HOP
        cases = ((0, forward, forward), (0, forward, 0),
                 (later, rewind, rewind), (later, rewind, later),
                 (0, nearby_forward, nearby_forward), (0, nearby_forward, 0),
                 (nearby_later, rewind, rewind), (nearby_later, rewind, nearby_later))
        for initial, target, final_target in cases:
            with self.subTest(initial=initial, target=target, final_target=final_target):
                reference, _ = self.worker(max_ready=1)
                expected = self.event(reference, "chunk", reference.load_f32(raw, final_target))
                reference.close()
                worker, fake = self.worker(CancellableRuntime(), max_ready=1)
                original = worker.load_f32(raw, initial)
                pending = self.event(worker, "started", original)
                try:
                    latest = worker.seek(target)
                    self.assertTrue(fake.cancelled.wait(3))
                    if final_target != target:
                        # Revisit the old window before the obsolete request retires.
                        latest = worker.seek(final_target)
                finally:
                    fake.acknowledge.set()
                actual = self.event(worker, "chunk", latest)
                self.assertEqual(actual["frame_start"], final_target)
                self.assertNotEqual(actual["request_id"], pending["request_id"])
                np.testing.assert_array_equal(actual["samples"], expected["samples"])
                self.assertEqual(fake.cancelled_ids, [pending["request_id"]])
                self.assertEqual(worker.statistics()["discarded_count"], 1)
                self.assertEqual(fake.starts, 1)
                worker.close()
                self.assertTrue(fake.closed)
                self.assertFalse(fake.aborted)

    def test_seek_retains_active_target_while_filling_missing_preroll(self):
        raw = self.root / "seek-active-target-uncached-preroll.f32"
        self.audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([c["samples"] for c in self.collect(reference, reference.load_f32(raw))], axis=1)
        worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1)
        fake.cancel_inference = Mock(side_effect=AssertionError("matching work must not be cancelled"))
        opened = worker.load_f32(raw, start_frame=len(self.audio))
        self.assertEqual(self.collect(worker, opened), [])

        original = worker.seek(HOP + OVERLAP)
        target = self.event(worker, "started", original)
        self.assertEqual(target["window_start_frame"], HOP)
        self.assertTrue(fake.wait_call(1))

        frame = HOP + 17
        latest = worker.seek(frame)
        fake.release(3)
        overlap = self.event(worker, "started", latest)
        self.assertEqual(overlap["window_start_frame"], 0)
        self.assertTrue(overlap["preroll"])
        first = self.event(worker, "chunk", latest)
        self.assertEqual(first["request_id"], target["request_id"])
        self.assertEqual(first["metrics"]["id"], target["request_id"])
        self.assertFalse(first.get("inference_reused", False))
        self.assertGreaterEqual(first["hop_service_ms"], (first["ready_at"] - overlap["timestamp"]) * 1000)
        tail, = self.collect(worker, latest)
        self.assertEqual([first["frame_start"], tail["frame_start"]], [frame, 2 * HOP])
        np.testing.assert_array_equal(np.concatenate([first["samples"], tail["samples"]], axis=1),
                                      expected[:, frame:])
        self.assertEqual(worker.statistics()["discarded_count"], 0)
        self.assertEqual(fake.calls, 3)

    def test_repeated_cold_seek_uses_parked_target_during_missing_preroll(self):
        raw = self.root / "repeated-cold-target.f32"
        self.audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([chunk["samples"] for chunk in
                                   self.collect(reference, reference.load_f32(raw))], axis=1)
        replacement = self.root / "replacement-cold-target.f32"
        (-self.audio).astype("<f4").tofile(replacement)
        replacement_expected = np.concatenate([chunk["samples"] for chunk in
                                               self.collect(reference, reference.load_f32(replacement))], axis=1)

        cases = (("needs overlap", HOP + 37, 1, 3),
                 ("past overlap", HOP + OVERLAP + 37, 1, 3),
                 ("after opening seek", HOP + OVERLAP + 37, 1, 3),
                 ("after cancellation", HOP + 37, 4, 5),
                 ("after replacement", HOP + 37, 4, 5))
        for description, frame, expected_request, expected_calls in cases:
            with self.subTest(description=description):
                worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1)
                opened = worker.load_f32(raw, start_frame=len(self.audio))
                self.assertEqual(self.collect(worker, opened), [])

                original = worker.seek(HOP + OVERLAP)
                target = self.event(worker, "started", original)
                self.assertEqual((target["request_id"], target["window_start_frame"]), (1, HOP))
                self.assertTrue(fake.wait_call(1))
                first_seek = worker.seek(HOP + 17)
                fake.release()
                overlap = self.event(worker, "started", first_seek)
                self.assertEqual(overlap["window_start_frame"], 0)
                self.assertTrue(overlap["preroll"])
                self.assertTrue(fake.wait_call(2))

                if description == "after cancellation":
                    worker.cancel()
                elif description == "after opening seek":
                    worker.seek(0)
                if description == "after replacement":
                    final_seek = worker.load_f32(replacement, start_frame=frame)
                    final_expected = replacement_expected
                else:
                    final_seek = worker.seek(frame)
                    final_expected = expected
                if frame > HOP + OVERLAP:
                    # The parked target is complete. Require exact audio
                    # before the obsolete preroll is allowed to finish.
                    first = self.event(worker, "chunk", final_seek, timeout=1)
                    self.assertEqual(fake.calls, 2)
                    fake.release(4)
                    tail, = self.collect(worker, final_seek)
                else:
                    fake.release(4)
                    first, tail = self.collect(worker, final_seek)

                self.assertEqual((first["request_id"], first["frame_start"]), (expected_request, frame))
                self.assertEqual(first["metrics"]["id"], expected_request)
                self.assertFalse(first.get("inference_reused", False))
                self.assertEqual((tail["request_id"], fake.calls), (expected_calls, expected_calls))
                np.testing.assert_array_equal(np.concatenate([first["samples"], tail["samples"]], axis=1),
                                              final_expected[:, frame:])
                worker.close()

    def test_return_seek_reuses_target_displaced_by_second_preroll(self):
        raw = self.root / "two-parked-targets.f32"
        frame = 2 * HOP + OVERLAP + 37
        audio = fixture(self.root / "three-model-windows.wav", frame + 2048)
        audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([chunk["samples"] for chunk in
                                   self.collect(reference, reference.load_f32(raw))], axis=1)

        worker, native = self.worker(FakeRuntime(blocked=True), max_ready=1)
        original = worker.load_f32(raw, start_frame=frame)
        target = self.event(worker, "started", original)
        self.assertEqual((target["request_id"], target["window_start_frame"]), (1, 2 * HOP))
        self.assertTrue(native.wait_call(1))

        first_seek = worker.seek(2 * HOP + 37)
        native.release()
        overlap = self.event(worker, "started", first_seek)
        self.assertEqual((overlap["request_id"], overlap["window_start_frame"], overlap["preroll"]),
                         (2, HOP, True))
        self.assertTrue(native.wait_call(2))

        second_seek = worker.seek(HOP + 37)
        native.release()
        opening = self.event(worker, "started", second_seek)
        self.assertEqual((opening["request_id"], opening["window_start_frame"], opening["preroll"]),
                         (3, 0, True))
        self.assertTrue(native.wait_call(3))

        latest = worker.seek(frame)
        # The two later seeks must not make the already completed target
        # wait for unrelated work on the only native inference transport.
        try:
            first = self.event(worker, "chunk", latest, timeout=1)
            self.assertEqual((first["request_id"], first["frame_start"], native.calls), (1, frame, 3))
            self.assertTrue(first["inference_reused"])
            np.testing.assert_array_equal(first["samples"], expected[:, frame:])
        finally:
            native.release(4)
        self.assertEqual(self.collect(worker, latest), [])
        worker.close()

    def test_adjacent_seek_reuses_parked_window_as_overlap_or_successor(self):
        raw = self.root / "adjacent-parked-overlap.f32"
        frames = 3 * HOP + 137
        fixture(self.root / "adjacent.wav", frames).astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([chunk["samples"] for chunk in
                                   self.collect(reference, reference.load_f32(raw))], axis=1)

        # A forward seek needs the completed window as its overlap. A
        # rewind to the preceding converter cell needs it as its next hop.
        for frame, before_parking in ((3 * HOP + 37, False), (3 * HOP + 37, True),
                                      (2 * HOP - 147, False), (2 * HOP - 147, True)):
            with self.subTest(frame=frame, before_parking=before_parking):
                worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1)
                opened = worker.load_f32(raw, start_frame=frames)
                self.assertEqual(self.collect(worker, opened), [])
                original = worker.seek(2 * HOP + OVERLAP)
                parked = self.event(worker, "started", original)
                self.assertEqual((parked["request_id"], parked["window_start_frame"]), (1, 2 * HOP))
                self.assertTrue(fake.wait_call(1))

                old_wait = worker._wait_inference
                reply_received = threading.Event()
                resume = threading.Event()
                adoptions = 0

                def stop_between_reply_and_parking(command=None, **kwargs):
                    nonlocal adoptions
                    result = old_wait(command, **kwargs)
                    if command is not None and command.generation == first_seek and kwargs.get("adopt"):
                        # The producer first waits for the cold seek, then
                        # takes the completed target to make room for preroll.
                        adoptions += 1
                    if before_parking and adoptions == 2 and not reply_received.is_set():
                        reply_received.set()
                        if not resume.wait(3):
                            raise TimeoutError("test did not release completed target")
                    return result

                # Pause the fake NativeRuntime at ownership boundaries, rather
                # than hoping to hit a timing window with a short sleep.
                try:
                    with patch.object(worker, "_wait_inference", stop_between_reply_and_parking):
                        first_seek = worker.seek(2 * HOP + 147)
                        fake.release()
                        if before_parking:
                            self.assertTrue(reply_received.wait(3))
                        else:
                            pending = self.event(worker, "started", first_seek)
                            self.assertEqual((pending["request_id"], pending["window_start_frame"]), (2, HOP))
                            self.assertTrue(pending["preroll"])
                            self.assertTrue(fake.wait_call(2))
                        final = worker.seek(frame)
                        resume.set()
                        fake.release(3)
                        chunks = self.collect(worker, final)
                        if frame < 2 * HOP:
                            self.assertEqual([c["frames"] for c in chunks], [147, HOP, 137])
                            self.assertEqual([c["request_id"] for c in chunks], [2, 1, 3])
                            self.assertEqual(fake.calls, 3)
                        else:
                            expected_calls = 2 if before_parking else 3
                            self.assertEqual([c["request_id"] for c in chunks], [expected_calls])
                            self.assertEqual(fake.calls, expected_calls)
                        self.assertEqual(chunks[0]["frame_start"], frame)
                        actual = np.concatenate([c["samples"] for c in chunks], axis=1)
                        np.testing.assert_array_equal(actual, expected[:, frame:])
                finally:
                    resume.set()
                    worker.close(timeout=.05)

    def test_cached_target_identifies_its_adopted_predecessor(self):
        raw = self.root / "adopted-preroll.f32"
        fixture(self.root / "adopted-preroll.wav", 2 * HOP + OVERLAP + 2048).astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([x["samples"] for x in self.collect(reference, reference.load_f32(raw))], axis=1)

        worker, native = self.worker(FakeRuntime(blocked=True), max_ready=1)
        target_window = 2 * HOP
        cached_frame = target_window + OVERLAP
        target_generation = worker.load_f32(raw, start_frame=cached_frame)
        target = self.event(worker, "started", target_generation)
        self.assertEqual((target["window_start_frame"], target["preroll"]), (target_window, False))
        self.assertTrue(native.wait_call(1))
        native.release()
        cached, = self.collect(worker, target_generation)
        self.assertEqual(cached["request_id"], target["request_id"])
        np.testing.assert_array_equal(cached["samples"], expected[:, cached_frame:])

        prior_generation = worker.seek(HOP + OVERLAP)
        predecessor = self.event(worker, "started", prior_generation)
        self.assertEqual((predecessor["window_start_frame"], predecessor["preroll"]), (HOP, False))
        self.assertTrue(native.wait_call(2))

        waited = threading.Event()
        real_wait = worker._wait_inference

        def observe_wait(command=None, **kwargs):
            if command is not None and command.generation > prior_generation and kwargs.get("adopt") and not waited.is_set():
                self.assertFalse(worker._pending_inference.future.done())
                waited.set()
            return real_wait(command, **kwargs)

        frame = target_window + 17
        with patch.object(worker, "_wait_inference", observe_wait):
            new_generation = worker.seek(frame)
            self.assertTrue(waited.wait(3), "Seek failed to adopt the blocked predecessor")
            native.release()
            first, = self.collect(worker, new_generation)
        self.assertEqual((first["frame_start"], first["request_id"], native.calls),
                         (frame, cached["request_id"], 2))
        self.assertIs(first["inference_reused"], True)
        self.assertEqual(first["preroll_request_id"], predecessor["request_id"])
        np.testing.assert_array_equal(first["samples"], expected[:, frame:])

    def test_seek_uses_active_preroll_before_first_target_chunk(self):
        raw = self.root / "seek-active-preroll.f32"
        self.audio.astype("<f4").tofile(raw)
        reference, _ = self.worker()
        expected = np.concatenate([c["samples"] for c in self.collect(reference, reference.load_f32(raw))], axis=1)
        worker, fake = self.worker(FakeRuntime(blocked=True), max_ready=1)
        worker.load_f32(raw)
        self.assertTrue(fake.wait_call(1))

        frame = HOP + 17
        latest = worker.seek(frame)
        fake.release()
        self.assertTrue(fake.wait_call(2))
        fake.release()
        chunk = self.event(worker, "chunk", latest, timeout=1)
        self.assertEqual((chunk["request_id"], chunk["frame_start"]), (2, frame))
        np.testing.assert_array_equal(chunk["samples"], expected[:, frame:2 * HOP])
        self.assertTrue(fake.wait_call(3))
        fake.release()
        suffix, = self.collect(worker, latest)
        self.assertEqual(suffix["request_id"], 3)
        np.testing.assert_array_equal(suffix["samples"], expected[:, 2 * HOP:])
        self.assertEqual(fake.calls, 3)

    def test_superseded_inference_failure_preserves_cold_seek(self):
        raw = self.root / "cold-seek-fault.f32"
        self.audio.astype("<f4").tofile(raw)
        broken = FakeRuntime(blocked=True, fail=True)
        replacement = FakeRuntime()
        backends = iter((broken, replacement))
        worker = StemWorker("fake-runtime", self.model, _backend_factory=lambda *_: next(backends))
        self.workers.append(worker)

        old = worker.load_f32(raw)
        self.assertTrue(broken.wait_call(1))
        frame = HOP + 17
        wait_started = self.watch_adopted_request(worker, frame)
        latest = worker.seek(frame)
        preroll_started = wait_started.result(timeout=2)
        broken.release()

        failure = self.event(worker, "error")
        self.assertEqual(failure["generation"], old)
        self.assertIn("injected runtime fault", failure["message"])
        chunks = self.collect(worker, latest)
        self.assertEqual(chunks[0]["frame_start"], frame)
        self.assertEqual(chunks[0]["request_id"], 3)  # Prior-grid window then requested window.
        self.assertGreaterEqual(chunks[0]["hop_service_ms"], (chunks[0]["ready_at"] - preroll_started) * 1000)
        self.assertFalse(chunks[0].get("inference_reused", False))
        reference, _ = self.worker()
        continuous = self.collect(reference, reference.load_f32(raw))
        expected = np.concatenate([chunk["samples"] for chunk in continuous], axis=1)
        actual = np.concatenate([chunk["samples"] for chunk in chunks], axis=1)
        np.testing.assert_array_equal(actual, expected[:, frame:])
        self.assertTrue(broken.closed)
        self.assertEqual(replacement.starts, 1)


    def test_cached_seek_fault_marks_active_prefix_stale(self):
        raw = self.root / "cached-seek-fault.f32"
        self.audio.astype("<f4").tofile(raw)
        worker, fake = self.worker(FakeRuntime(blocked=True))
        old = worker.load_f32(raw)
        self.assertTrue(fake.wait_call(1))
        fake.release()
        initial = self.event(worker, "chunk", old)
        self.assertTrue(fake.wait_call(2))

        frame = HOP - 4704
        latest = worker.seek(frame)
        cached = self.event(worker, "chunk", latest, timeout=1)
        self.assertTrue(cached["inference_reused"])
        self.assertTrue(worker.is_current(cached))
        np.testing.assert_array_equal(cached["samples"], initial["samples"][:, frame:])
        fake.fail = True
        fake.release()

        failure = self.event(worker, "error")
        self.assertEqual(failure["generation"], latest)
        self.assertIn("injected runtime fault", failure["message"])
        self.assertFalse(worker.is_current(cached))
        self.assertEqual(fake.calls, 2)

    def test_seek_matches_continuous_grid_and_reuses_model_and_statistics(self):
        worker, fake = self.worker()
        baseline = self.collect(worker, worker.load(self.path))
        continuous = np.concatenate([item["samples"] for item in baseline], axis=1)
        for frame in [HOP + 17, 21, 2 * HOP + 7, len(self.audio)]:
            generation = worker.seek(frame)
            source = self.event(worker, "source_ready", generation)
            self.assertTrue(source["reused"])
            chunks = self.collect(worker, generation)
            if frame == len(self.audio):
                self.assertEqual(chunks, [])
            else:
                self.assertEqual(chunks[0]["frame_start"], frame)
                output = np.concatenate([item["samples"] for item in chunks], axis=1)
                np.testing.assert_array_equal(output, continuous[:, frame:])
        self.assertEqual(fake.starts, 1)

    def test_single_frame_exact_hop_and_short_tail_coverage(self):
        for count in [1, HOP, WINDOW + 1]:
            with self.subTest(frames=count):
                path = self.root / f"short-{count}.wav"
                fixture(path, count)
                worker, _ = self.worker()
                chunks = self.collect(worker, worker.load(path))
                self.assertEqual(sum(chunk["frames"] for chunk in chunks), count)
                self.assertEqual(chunks[0]["frame_start"], 0)
                self.assertEqual(chunks[-1]["frame_start"] + chunks[-1]["frames"], count)
                self.assertTrue(all(np.isfinite(chunk["samples"]).all() for chunk in chunks))
                worker.close()

    def test_active_seek_burst_latest_wins_and_discarded_result(self):
        worker, fake = self.worker(FakeRuntime(blocked=True))
        old = worker.load(self.path)
        self.assertTrue(fake.wait_call(1))
        observed = self.event(worker, "started", old)
        inflight = worker.statistics()["inflight"]
        self.assertEqual(inflight, {key: observed[key] for key in (
            "generation", "request_id", "window_start_frame", "source_id", "timestamp", "preroll")})
        # Observing an active request must not let the consumer change it.
        inflight["generation"] = -1
        self.assertEqual(worker.statistics()["inflight"]["generation"], old)
        started = time.monotonic()
        worker.seek(HOP + 7)
        worker.seek(3)
        latest = worker.seek(2 * HOP + 11)
        self.assertLess(time.monotonic() - started, 0.1)
        fake.release()
        discarded = self.event(worker, "discarded", old)
        self.assertEqual(discarded["request_id"], 1)
        self.assertTrue(fake.wait_call(2))
        fake.release(2)
        chunk = self.event(worker, "chunk", latest)
        self.assertEqual(chunk["frame_start"], 2 * HOP + 11)
        self.assertEqual(fake.calls, 3)  # stale call + exact-grid prior/current.
        self.assertEqual(fake.starts, 1)

    def test_seek_supersedes_window_after_read_before_native_submission(self):
        path = self.root / "direct-submit.f32"
        audio = fixture(self.root / "direct-submit.wav", 2 * HOP + OVERLAP + 137)
        audio.astype("<f4").tofile(path)
        reference, _ = self.worker()
        expected = self.collect(reference, reference.load_f32(path))[-1]["samples"]

        worker, fake = self.worker()
        read_window = worker._read_window
        check = worker._check
        prepared = threading.Event()
        resume = threading.Event()
        after_read = False

        def read(source, start):
            nonlocal after_read
            window = read_window(source, start)
            after_read = start == 0
            return window

        def stop_after_validation(command):
            nonlocal after_read
            check(command)
            if after_read:
                after_read = False
                prepared.set()
                if not resume.wait(3):
                    raise TimeoutError("test did not release prepared window")

        with (patch.object(worker, "_read_window", side_effect=read),
              patch.object(worker, "_check", side_effect=stop_after_validation)):
            worker.load_f32(path)
            try:
                self.assertTrue(prepared.wait(3), "first window never passed validation")
                latest = worker.seek(2 * HOP + OVERLAP)
            finally:
                resume.set()
            chunk, = self.collect(worker, latest)

        self.assertEqual(chunk["frame_start"], 2 * HOP + OVERLAP)
        np.testing.assert_array_equal(chunk["samples"], expected[:, OVERLAP:])
        self.assertEqual(chunk["request_id"], 1)
        self.assertEqual(fake.calls, 1)
        self.assertEqual(worker.statistics()["discarded_count"], 0)

    def test_cancel_running_idle_and_pending_then_seek(self):
        worker, fake = self.worker(FakeRuntime(blocked=True))
        idle = worker.cancel()
        self.assertEqual(fake.calls, 0)
        old = worker.load(self.path)
        self.assertTrue(fake.wait_call(1))
        started = time.monotonic()
        cancelled = worker.cancel()
        self.assertGreater(cancelled, idle)
        self.assertLess(time.monotonic() - started, 0.1)
        fake.release()
        self.event(worker, "discarded", old)
        self.assertIsNone(worker.poll(0.05))
        latest = worker.seek(7)
        self.assertTrue(fake.wait_call(2))
        fake.release()
        chunk = self.event(worker, "chunk", latest)
        self.assertEqual(chunk["frame_start"], 7)
        worker.cancel()  # Also wakes a ready-queue or next-call wait.
        fake.release()
        self.assertFalse(worker.is_current(chunk))

    def test_cancel_pending_seek_does_not_launch_it(self):
        worker, fake = self.worker(FakeRuntime(blocked=True))
        old = worker.load(self.path)
        self.assertTrue(fake.wait_call(1))
        worker.seek(HOP + 9)
        cancelled = worker.cancel()
        fake.release()
        self.event(worker, "discarded", old)
        self.assertIsNone(worker.poll(0.05))
        self.assertEqual(fake.calls, 1)
        stats = worker.statistics()
        self.assertEqual(stats["generation"], cancelled)
        self.assertIsNone(stats["pending_latest_generation"])
        self.assertEqual(stats["discarded_count"], 1)

    def test_source_replacement_rejects_old_source_results(self):
        other = self.root / "other.wav"
        fixture(other, HOP + 19, phase=117)
        worker, fake = self.worker(FakeRuntime(blocked=True))
        old = worker.load(self.path)
        old_source = self.event(worker, "source_ready", old)
        self.assertTrue(fake.wait_call(1))
        latest = worker.load(other, start_frame=8)
        fake.release()
        self.event(worker, "discarded", old)
        source = self.event(worker, "source_ready", latest)
        self.assertNotEqual(source["source_id"], old_source["source_id"])
        self.assertTrue(fake.wait_call(2))
        fake.release()
        chunk = self.event(worker, "chunk", latest)
        self.assertEqual(chunk["source_id"], source["source_id"])
        self.assertEqual(chunk["frame_start"], 8)
        worker.cancel()
        fake.release()

    def test_ready_backpressure_and_close_wakes_producer(self):
        worker, fake = self.worker(max_ready=1)
        generation = worker.load(self.path)
        self.event(worker, "started", generation)
        # Wait on the producer's condition without consuming its queued chunk.
        with worker._condition:
            self.assertTrue(worker._condition.wait_for(lambda: len(worker._chunks) == 1, timeout=3))
        self.assertEqual(fake.calls, 1)
        chunk = self.event(worker, "chunk", generation)
        self.assertEqual(chunk["ready_queue_depth"], 1)
        with worker._condition:
            self.assertTrue(worker._condition.wait_for(lambda: len(worker._chunks) == 1, timeout=3))
        self.assertEqual(fake.calls, 2)
        worker.close(timeout=0.2)
        self.assertFalse(worker._thread.is_alive())
        self.assertTrue(fake.closed)

    def test_completion_cannot_pass_audio_awaiting_a_free_slot(self):
        worker, _ = self.worker(max_ready=1)
        worker.load(self.path, start_frame=2 * HOP)
        with worker._condition:
            self.assertTrue(worker._condition.wait_for(
                lambda: any(e["event"] == "complete" for e in worker._events), timeout=4))
        events = []
        while (event := worker.poll(allow_chunk=False)) is not None:
            events.append(event["event"])
        self.assertIn("started", events)
        self.assertNotIn("complete", events)
        self.assertEqual(worker.statistics()["ready_count"], 1)
        chunk = worker.poll()
        self.assertEqual((chunk["event"], chunk["frame_start"], chunk["frames"]), ("chunk", 2 * HOP, 137))
        self.assertEqual(worker.poll()["event"], "complete")

    def test_queued_and_already_polled_chunks_become_stale_on_cancel(self):
        worker, _ = self.worker()
        generation = worker.load(self.path)
        chunk = self.event(worker, "chunk", generation)
        self.assertTrue(worker.is_current(chunk))
        cancelled = worker.cancel()
        self.assertFalse(worker.is_current(chunk))
        self.event(worker, "control", cancelled)
        for _ in range(5):
            event = worker.poll(0.03)
            self.assertTrue(event is None or event["event"] != "chunk")

    def test_fault_is_reported_and_runtime_can_restart_on_next_control(self):
        failed = FakeRuntime(fail=True)
        working = FakeRuntime()
        choices = iter([failed, working])
        worker = StemWorker("fake-runtime", self.model, _backend_factory=lambda *_: next(choices))
        self.workers.append(worker)
        generation = worker.load(self.path)
        error = self.event(worker, "error", generation)
        self.assertIn("injected runtime fault", error["message"])
        with failed.condition:
            self.assertTrue(failed.condition.wait_for(lambda: failed.closed, timeout=3))
        chunks = self.collect(worker, worker.seek(0))
        self.assertEqual(len(chunks), 3)
        self.assertEqual(working.starts, 1)

    def test_close_cancels_the_active_request_before_aborting(self):
        class CooperativeRuntime(FakeRuntime):
            def __init__(self):
                super().__init__(blocked=True)
                self.cancelled_request = None

            def cancel_inference(self, request_id):
                self.cancelled_request = request_id
                self.release()

            def infer(self, samples, request_id):
                super().infer(samples, request_id)
                if self.cancelled_request == request_id:
                    raise _InferenceCancelled
                raise AssertionError("test produced an uncancelled result")

        worker, runtime = self.worker(CooperativeRuntime(), backend="cpu")
        generation = worker.load(self.path)
        request = self.event(worker, "started", generation)
        self.assertTrue(runtime.wait_call(1))
        worker.close(timeout=0.5)

        self.assertEqual(runtime.cancelled_request, request["request_id"])
        self.assertTrue(runtime.closed)
        self.assertFalse(runtime.aborted)
        discarded = self.event(worker, "discarded", generation)
        self.assertEqual(discarded["request_id"], request["request_id"])
        self.assertIsNone(worker.poll())
        self.assertIsNone(worker.statistics()["inflight"])

    def test_close_aborts_stalled_inference(self):
        worker, fake = self.worker(FakeRuntime(blocked=True))
        worker.load(self.path)
        self.assertTrue(fake.wait_call(1))
        worker.close(timeout=0.01)
        self.assertTrue(fake.aborted)
        self.assertFalse(worker._thread.is_alive())

    def test_bad_source_fails_without_chunks(self):
        bad = self.root / "mono.wav"
        with wave.open(str(bad), "wb") as stream:
            stream.setparams((1, 2, RATE, 1, "NONE", "not compressed"))
            stream.writeframes(b"\0\0")
        worker, fake = self.worker()
        generation = worker.load(bad)
        self.assertIn("stereo", self.event(worker, "error", generation)["message"])
        self.assertEqual(fake.calls, 0)

    def test_source_mutation_invalidates_results_and_seek_reprepares(self):
        worker, _ = self.worker(max_ready=1)
        generation = worker.load(self.path)
        source = self.event(worker, "source_ready", generation)
        with worker._condition:
            self.assertTrue(worker._condition.wait_for(lambda: len(worker._chunks) == 1, timeout=3))
        fixture(self.path, len(self.audio), phase=717)
        held = self.event(worker, "chunk", generation)
        self.assertIn("changed", self.event(worker, "error", generation)["message"])
        self.assertFalse(worker.is_current(held))
        latest = worker.seek(0)
        updated = self.event(worker, "source_ready", latest)
        self.assertFalse(updated["reused"])
        self.assertNotEqual(source["source_id"], updated["source_id"])
        self.assertEqual(len(self.collect(worker, latest)), 3)

    def test_telemetry_and_ready_observations_are_bounded(self):
        worker, _ = self.worker()
        for _ in range(1000):
            worker.cancel()
        stats = worker.statistics()
        self.assertEqual(stats["ready_count"], 0)
        self.assertEqual(stats["telemetry_count"], 256)
        self.assertEqual(stats["telemetry_high_water"], 256)
        self.assertEqual(stats["telemetry_dropped"], 744)
        self.assertEqual(stats["cancel_count"], 1000)

    def test_model_fifo_replacement_before_hash_open_is_rejected_without_backend_start(self):
        # Isolate the real supervisor so even the old blocking Path.open cannot
        # strand this test runner. run(timeout=...) kills AND reaps its child.
        script = r"""
import os
from pathlib import Path
from runpy import run_path
import sys
import time
import unittest
from unittest.mock import Mock, patch
from tools.stems import worker as module

case = unittest.TestCase()
model, source = map(Path, sys.argv[1:])
real_signature = module._signature
replaced = False
def replace_after_capture(path):
    global replaced
    captured = real_signature(path)
    if path == model and not replaced:
        model.unlink()
        os.mkfifo(model)
        replaced = True
    return captured

factory = Mock(side_effect=AssertionError("backend must not start for a replaced model"))
with patch.object(module, "_signature", side_effect=replace_after_capture):
    owner = module.StemWorker("unused-runtime", model, _backend_factory=factory)
    try:
        generation = owner.load(source)
        failure = None
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            event = owner.poll(0.05)
            if event is not None and event["event"] == "error":
                failure = event
                break
        case.assertTrue(replaced)
        case.assertIsNotNone(failure, "model FIFO replacement blocked instead of emitting an error")
        case.assertEqual(failure["generation"], generation)
        case.assertIn("model changed", failure["message"])
        factory.assert_not_called()
        case.assertEqual(owner.statistics()["backend_start_count"], 0)
    finally:
        owner.close(timeout=0.1)
case.assertFalse(owner._thread.is_alive())
factory.assert_not_called()
"""
        try:
            result = subprocess.run(
                [sys.executable, "-B", "-c", script, str(self.model), str(self.path)],
                cwd=Path(__file__).resolve().parents[1], capture_output=True,
                text=True, timeout=10, check=False)
        except subprocess.TimeoutExpired:
            self.fail("model FIFO replacement blocked the supervisor; isolated child was killed and reaped")
        self.assertEqual(result.returncode, 0, result.stderr[-4096:])

    def test_native_protocol_rejects_faults_and_times_out(self):
        # Exercise the actual process transport without a native model/GPU.
        bad_results = {"wrong-id": {"id": 2}, "bool-id": {"id": True}, "float-id": {"id": 1.0},
                       "shape": {"frames": 1}, "float-frames": {"frames": float(WINDOW)},
                       "float-stems": {"stems": float(len(STEMS))}}
        faults = {"timeout": (TimeoutError, "timed out"),
                  "invalid": (json.JSONDecodeError, ".*"),
                  "truncated": (RuntimeError, "output size mismatch"),
                  "eof": (RuntimeError, "closed its output")}
        for mode in [*faults, *bad_results]:
            executable = self.root / f"runtime-{mode}"
            script = f'''#!{sys.executable}
import json, sys, time
print(json.dumps({{"event":"ready","sample_rate":44100,"channels":2,"segment_frames":343980,"stems":{list(STEMS)!r}}}), flush=True)
line = json.loads(sys.stdin.readline())
mode = {mode!r}
if mode == "timeout": time.sleep(5)
elif mode == "invalid": print("not json", flush=True)
elif mode == "eof": sys.exit(1)
else:
    with open(line["output"], "wb") as output:
        output.truncate(3 if mode == "truncated" else {len(STEMS) * WINDOW * CHANNELS * 4})
    reply = {{"event":"result","id":line["id"],"frames":{WINDOW},"stems":{len(STEMS)}}}
    reply.update({bad_results.get(mode, {})!r})
    print(json.dumps(reply), flush=True)
'''
            executable.write_text(script)
            executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
            native = NativeRuntime(executable, self.model, "cpu", 1, 2)
            try:
                native.start()
                if mode == "timeout":
                    native.timeout = 0.2
                error, reason = faults.get(mode, (RuntimeError, "unexpected native stem result"))
                with self.subTest(mode=mode), self.assertRaisesRegex(error, reason):
                    native.infer(np.zeros((WINDOW, 2), dtype=np.float32), 1)
            finally:
                native.close()

    def test_native_rejects_oversized_lines_and_nonfinite_pcm_and_cleans_up(self):
        # Real pipes and files exercise protocol bounds and sample validation,
        # without loading a model. A late invalid sample follows a valid prefix.
        for mode in ("oversized", "nan", "inf"):
            with self.subTest(mode=mode):
                executable = self.root / f"runtime-{mode}"
                executable.write_text(f'''#!{sys.executable}
import json, struct, sys
print(json.dumps({{"event":"ready","sample_rate":44100,"channels":2,"segment_frames":343980,"stems":{list(STEMS)!r}}}), flush=True)
request = json.loads(sys.stdin.readline())
mode = {mode!r}
if mode == "oversized":
    print("x" * 65537, flush=True)
else:
    size = {len(STEMS) * WINDOW * CHANNELS * 4}
    with open(request["output"], "wb") as output:
        output.truncate(size)
        output.seek(size - 4)
        output.write(struct.pack("<f", float(mode)))
    print(json.dumps({{"event":"result","id":request["id"],"frames":343980,"stems":4}}), flush=True)
# Stay alive so NativeRuntime.close must terminate and reap the faulty child.
sys.stdin.readline()
''')
                executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
                native = NativeRuntime(executable, self.model, "cpu", 1, 2)
                runtime_directory = native.root
                try:
                    native.start()
                    reason = "protocol line exceeds limit" if mode == "oversized" else "non-finite samples"
                    with self.assertRaisesRegex(RuntimeError, reason):
                        native.infer(np.zeros((WINDOW, 2), dtype=np.float32), 1)
                finally:
                    native.close()
                self.assertEqual(native.process.returncode, -signal.SIGKILL)
                with self.assertRaises(ChildProcessError):
                    os.waitpid(native.process.pid, os.WNOHANG)
                self.assertTrue(native.process.stdin.closed)
                self.assertTrue(native.process.stdout.closed)
                self.assertTrue(native.stderr.closed)
                self.assertFalse(runtime_directory.exists())

    def test_passive_openmp_is_local_to_vulkan_child_and_can_be_disabled(self):
        executable = self.root / "runtime-environment"
        executable.write_text(f'''#!{sys.executable}
import json, os, sys
keys = ("OMP_WAIT_POLICY", "GOMP_SPINCOUNT")
print(json.dumps({{"event":"ready","sample_rate":44100,"channels":2,"segment_frames":343980,"stems":{list(STEMS)!r},"observed_environment":{{key:os.environ[key] for key in keys if key in os.environ}}}}), flush=True)
sys.stdin.readline()
''')
        executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
        inherited = {"OMP_WAIT_POLICY": "ACTIVE", "GOMP_SPINCOUNT": "123"}
        with patch.dict(os.environ, inherited):
            for backend, passive in [("vulkan", True), ("vulkan", False),
                                     ("cpu", True), ("cpu", False)]:
                with self.subTest(backend=backend, passive_openmp=passive):
                    native = NativeRuntime(executable, self.model, backend, 1, 2,
                                           passive_openmp=passive)
                    try:
                        ready = native.start()
                        expected = ({"OMP_WAIT_POLICY": "PASSIVE", "GOMP_SPINCOUNT": "0"}
                                    if backend == "vulkan" and passive else inherited)
                        self.assertEqual(ready["observed_environment"], expected)
                        self.assertEqual(ready["process_environment"], expected)
                        self.assertEqual({key: os.environ[key] for key in inherited}, inherited)
                    finally:
                        native.close()


class BenchmarkLoadTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="conflux-load-test-")
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def load(self, renderer, mode="both"):
        args = SimpleNamespace(renderer=renderer, load_mode=mode, ui=self.root / "ui",
                               audio_probe=self.root / "audio", quantum=256)
        return Load(args, self.root)

    def test_renderer_environment_is_scoped_to_load_children(self):
        inherited = {"QT_QUICK_BACKEND": "inherited", "QSG_RHI_BACKEND": "metal"}
        with patch.dict(os.environ, inherited):
            for renderer in ("opengl", "vulkan", "software"):
                with self.subTest(renderer=renderer):
                    load = self.load(renderer)
                    child = Mock()
                    child.poll.return_value = None
                    try:
                        with patch("stem_worker.subprocess.Popen", return_value=child) as launch, \
                             patch("stem_worker.time.sleep"):
                            load.start()
                        ui_env, audio_env = [call.kwargs["env"] for call in launch.call_args_list]
                        self.assertEqual(ui_env["QT_QPA_PLATFORM"], "wayland")
                        self.assertEqual(ui_env.get("QT_QUICK_BACKEND"),
                                         "software" if renderer == "software" else None)
                        self.assertNotIn("QT_QUICK_BACKEND", audio_env)
                        for environment in (ui_env, audio_env):
                            self.assertEqual(environment.get("QSG_RHI_BACKEND"),
                                             "vulkan" if renderer == "vulkan" else None)
                        self.assertEqual({key: os.environ[key] for key in inherited}, inherited)
                    finally:
                        for _, _, stdout, stderr, _ in load.children:
                            stdout.close()
                            stderr.close()

    def stopped_ui(self, renderer, report):
        load = self.load(renderer, "ui")
        stdout = (self.root / "ui.json").open("w")
        stdout.write(json.dumps(report))
        stderr = (self.root / "ui.stderr").open("w")
        child = Mock()
        child.wait.return_value = 0
        load.children.append(("ui", child, stdout, stderr, load.commands["ui"]))
        return load.stop()

    def test_ui_report_requires_requested_wayland_renderer_and_success(self):
        for renderer, api in (("opengl", 3), ("vulkan", 5), ("software", 1)):
            report = {"rendered": True, "capture_ok": True, "platform": "wayland",
                      "graphics_api": api}
            with self.subTest(renderer=renderer, report="valid"):
                self.assertEqual(self.stopped_ui(renderer, report)["errors"], [])
            for field, value in (("graphics_api", 5 if api != 5 else 3),
                                 ("platform", "offscreen"), ("rendered", False),
                                 ("capture_ok", False)):
                with self.subTest(renderer=renderer, invalid_field=field):
                    invalid = {**report, field: value}
                    self.assertIn("requested Wayland renderer did not render",
                                  self.stopped_ui(renderer, invalid)["errors"])


if __name__ == "__main__":
    unittest.main()
