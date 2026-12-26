#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Persistent service protocol/lease failures; fake workers and native process only."""

from collections import deque
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.stems import service, worker as stem_worker
from tools.stems.worker import CHANNELS, HOP, OVERLAP, RATE, STEMS, WINDOW, StemWorker

WORKER_PHASES = ("source_read_ms", "request_ms", "overlap_ms")
NATIVE_PHASES = ("elapsed_ms", "inference_wall_ms", "inference_cpu_ms", "frontend_ms", "graph_ms",
                 "graph_upload_ms", "graph_compute_ms", "graph_readback_ms", "postprocess_ms", "graph_rebuild_ms")


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_source(path, frames):
    numbers = np.arange(frames, dtype=np.int64)
    audio = np.empty((frames, 2), dtype="<f4")
    audio[:, 0] = 2.5 + ((numbers * 7) % 31 - 15) / 64
    audio[:, 1] = -1.75 + ((numbers * 11) % 37 - 18) / 32
    audio.tofile(path)
    return audio


def ready(backend, threads):
    return {"event": "ready", "sample_rate": RATE, "channels": CHANNELS,
            "segment_frames": WINDOW, "stems": list(STEMS), "backend": backend,
            "threads": threads, "revision": "a" * 40, "weight_storage": "f32",
            "fence_wait_mode": "blocking", "pid": 123, "load_ms": 0.1}


class FakeWorker:
    """Only one generated chunk is materialized by poll; controls stay immediate."""
    def __init__(self, runtime, model, *, backend, threads, **options):
        self.model = Path(model)
        self.backend, self.threads, self.options = backend, threads, options
        self.generation = 0
        self.request_id = 0
        self.position = 0
        self.events = deque()
        self.load_calls = self.close_calls = 0
        self.closed = self.active = self.started = False
        self.allow_data = threading.Event()
        self.allow_data.set()
        self.mutate = None
        self.on_close = None
        self.on_load = None
        self.controls = []

    def _begin(self, command, frame):
        pending_runtime = next((event for event in self.events if event["event"] == "runtime_ready"), None)
        self.generation += 1
        self.position = frame
        self.active = command != "cancel"
        self.controls.append((command, frame, self.generation))
        self.events.clear()
        if pending_runtime is not None:
            self.events.append(pending_runtime)
        elif not self.started and self.active:
            self.events.append({"event": "runtime_ready", "generation": self.generation,
                                "model_id": digest(self.model), "runtime": ready(self.backend, self.threads)})
            self.started = True
        if self.active:
            self.events.append({"event": "source_ready", "generation": self.generation,
                                "source_id": self.source_id, "source_frames": len(self.audio),
                                "source_format": "f32le", "mean": 0.1, "std": 2.0})
        self.completed = False
        self.chunk_pending = None
        return self.generation

    def load_f32(self, source, start_frame=0):
        self.load_calls += 1
        self.source = Path(source)
        self.source_id = digest(source)
        self.audio = np.fromfile(source, dtype="<f4").reshape(-1, 2)
        generation = self._begin("load", start_frame)
        if self.on_load:
            self.on_load(self)
        return generation

    def seek(self, frame):
        return self._begin("seek", frame)

    def cancel(self):
        return self._begin("cancel", 0)

    def _changed(self, event):
        if self.mutate:
            self.mutate(event)
        return event

    def poll(self, timeout=0, *, allow_chunk=True):
        if self.events:
            return self._changed(self.events.popleft())
        if not allow_chunk or not self.active or self.closed or not self.allow_data.is_set():
            return None
        if self.chunk_pending is not None:
            result, self.chunk_pending = self.chunk_pending, None
            return self._changed(result)
        if self.position == len(self.audio):
            if self.completed:
                return None
            self.completed = True
            return self._changed({"event": "complete", "generation": self.generation,
                                  "source_id": self.source_id, "frame_start": self.position})
        first = self.position
        count = min(HOP - first % HOP, len(self.audio) - first)
        self.position += count
        self.request_id += 1
        self.chunk_pending = {"event": "chunk", "generation": self.generation,
            "source_id": self.source_id, "source_frames": len(self.audio), "model_id": digest(self.model),
            "source_format": "f32le", "sample_rate": RATE, "channels": CHANNELS, "stems": STEMS,
            "frame_start": first, "window_start_frame": first // HOP * HOP, "frames": count,
            "request_id": self.request_id, "timestamp": time.monotonic(), "ready_at": time.monotonic(),
            "samples": np.stack([self.audio[first:first + count] * np.float32(index + 1) for index in range(4)]),
            "request_ms": 0.1, "hop_service_ms": 0.2, "metrics": {"not_forwarded": "private native details"}}
        return self._changed({"event": "started", "generation": self.generation,
            "source_id": self.source_id, "model_id": digest(self.model), "request_id": self.request_id,
            "window_start_frame": first // HOP * HOP, "preroll": False, "timestamp": time.monotonic()})

    def is_current(self, event):
        return self.active and event.get("generation") == self.generation and event.get("source_id") == self.source_id

    def statistics(self):
        return {"telemetry_dropped": 0, "ready_count": 0, "max_ready": 1, "backend_pid": None}

    def close(self, timeout=2):
        self.close_calls += 1
        if self.on_close:
            self.on_close()
        self.closed = True


class Harness:
    def __init__(self, case, frames=17, configure=None, limits=None, prefill_output=False,
                 worker_factory=FakeWorker, replay=False):
        self.case = case
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.directory = self.root / "service"
        self.source, self.runtime, self.model = (self.root / name for name in ("input.f32", "runtime", "model"))
        self.audio = write_source(self.source, frames)
        self.runtime.write_bytes(b"fake runtime identity\n")
        self.model.write_bytes(b"fake model identity\n")
        self.stop = threading.Event()
        self.factory_created = threading.Event()
        self.workers = []
        self.error = None
        self.result = object()
        self.buffer = bytearray()
        self.events = []
        self.next_id = 1
        self.input_read, self.input_write = os.pipe()
        self.output_read, self.output_write = os.pipe()
        os.set_blocking(self.input_write, False)
        os.set_blocking(self.output_read, False)
        if prefill_output:
            os.set_blocking(self.output_write, False)
            try:
                while True:
                    os.write(self.output_write, b"x" * 4096)
            except BlockingIOError:
                pass

        def factory(*args, **kwargs):
            worker = worker_factory(*args, **kwargs)
            self.workers.append(worker)
            self.factory_created.set()
            if configure:
                configure(worker)
            return worker

        def run():
            try:
                self.result = service.serve_f32(self.source, self.directory, self.runtime, self.model,
                    limits=limits or replace(service.ServiceLimits(), max_seconds=15), stop=self.stop,
                    input_fd=self.input_read, output_fd=self.output_write, _worker_factory=factory, replay=replay)
            except BaseException as error:
                self.error = error
            finally:
                os.close(self.output_write)
                self.output_write = -1

        self.thread = threading.Thread(target=run, daemon=True)
        case.addCleanup(self.cleanup)

    def start(self):
        self.thread.start()
        return self

    def raw(self, wire):
        done = 0
        deadline = time.monotonic() + 5
        while done < len(wire):
            self.case.assertLess(time.monotonic(), deadline, "Service stopped reading bounded commands")
            _, writable, _ = select.select([], [self.input_write], [], 0.05)
            if writable:
                try:
                    done += os.write(self.input_write, wire[done:])
                except BlockingIOError:
                    pass

    def send(self, command, **fields):
        value = {"v": 1, "id": self.next_id, "command": command, **fields}
        self.next_id += 1
        self.raw((json.dumps(value, allow_nan=False) + "\n").encode())
        return value["id"]

    def event(self, kind, *, identifier=None, timeout=5):
        deadline = time.monotonic() + timeout
        while True:
            for index, event in enumerate(self.events):
                if event.get("event") == kind and (identifier is None or event.get("id") == identifier):
                    return self.events.pop(index)
            while b"\n" in self.buffer:
                line, _, rest = self.buffer.partition(b"\n")
                self.buffer = bytearray(rest)
                self.case.assertLessEqual(len(line) + 1, 16384)
                event = json.loads(line, parse_constant=lambda value: self.case.fail("Nonfinite JSON event: " + value))
                self.case.assertIsInstance(event, dict)
                self.case.assertEqual(event.get("v"), 1)
                self.events.append(event)
            if any(event.get("event") == kind and (identifier is None or event.get("id") == identifier) for event in self.events):
                continue
            self.case.assertLess(time.monotonic(), deadline, f"Missing {kind} event; service error={self.error!r}")
            readable, _, _ = select.select([self.output_read], [], [], min(0.05, max(0, deadline - time.monotonic())))
            if readable:
                data = os.read(self.output_read, 8192)
                if not data:
                    self.case.fail(f"Service closed before {kind}; error={self.error!r}; retained events={self.events!r}")
                self.buffer.extend(data)

    def ack(self, chunk):
        return self.send("ack", **{key: chunk[key] for key in ("slot", "sequence", "generation", "source_id", "model_id")})

    def finish(self, error=False, timeout=5):
        self.thread.join(timeout)
        self.case.assertFalse(self.thread.is_alive(), "Service did not finish its bounded shutdown")
        if error:
            self.case.assertIsNotNone(self.error)
        else:
            self.case.assertIsNone(self.error)
            self.case.assertIsNone(self.result)
        return self.error

    def remaining(self):
        self.case.assertFalse(self.thread.is_alive())
        while True:
            data = os.read(self.output_read, 8192)
            if not data:
                break
            self.buffer.extend(data)
        while b"\n" in self.buffer:
            line, _, rest = self.buffer.partition(b"\n")
            self.buffer = bytearray(rest)
            self.case.assertLessEqual(len(line) + 1, 16384)
            event = json.loads(line, parse_constant=lambda value: self.case.fail("Nonfinite terminal JSON: " + value))
            self.case.assertIsInstance(event, dict)
            self.case.assertEqual(event.get("v"), 1)
            self.events.append(event)
        self.case.assertFalse(self.buffer, "Service left a truncated terminal protocol event")
        return self.events

    def close_clean(self):
        identifier = self.send("close")
        self.event("accepted", identifier=identifier)
        closed = self.event("closed")
        self.case.assertTrue(closed["worker_closed"])
        self.finish()
        return closed

    def cleanup(self):
        self.stop.set()
        if self.input_write >= 0:
            os.close(self.input_write)
            self.input_write = -1
        if self.thread.ident:
            self.thread.join(6)
            self.case.assertFalse(self.thread.is_alive(), "A service test left its supervisor thread running")
        for name in ("input_read", "output_read", "output_write"):
            descriptor = getattr(self, name)
            if descriptor >= 0:
                os.close(descriptor)
                setattr(self, name, -1)
        self.temp.cleanup()


class ServiceTest(unittest.TestCase):
    def assert_chunk(self, harness, event, first, count, final):
        self.assertEqual(event["frame_start"], first)
        self.assertEqual(event["window_start_frame"], first // HOP * HOP)
        self.assertEqual(event["frames"], count)
        self.assertEqual(event["final"], final)
        self.assertEqual(event["source_id"], digest(harness.source))
        self.assertEqual(event["model_id"], digest(harness.model))
        self.assertEqual(event["source_frames"], len(harness.audio))
        self.assertEqual((event["source_format"], event["sample_rate"], event["channels"]), ("f32le", RATE, 2))
        self.assertEqual(event["stems"], list(STEMS))
        self.assertIn(event["slot"], (0, 1))
        self.assertEqual(event["file"], f"slot{event['slot']}.f32")
        path = harness.directory / event["file"]
        self.assertTrue(stat.S_ISREG(path.lstat().st_mode))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        expected = np.stack([harness.audio[first:first + count] * np.float32(index + 1) for index in range(4)])
        self.assertEqual(path.read_bytes(), expected.astype("<f4", copy=False).tobytes())
        self.assertEqual(event["bytes"], count * 2 * 4 * 4)
        self.assertEqual(event["sha256"], digest(path))
        self.assertNotIn("metrics", event)
        self.assertNotIn("samples", event)
        self.assertLessEqual(path.stat().st_size, 8255520)
        return path

    def test_chunk_phase_timings_preserve_values_and_omissions(self):
        for selection in ("all", "alternating", "zero", "omitted"):
            with self.subTest(selection=selection):
                expected = {}

                def mutate(event):
                    if event.get("event") != "chunk":
                        return
                    for key in WORKER_PHASES:
                        event.pop(key, None)
                    event["metrics"] = {"not_forwarded": "private native details", "input": "/private/input.f32"}
                    for index, key in enumerate(WORKER_PHASES + NATIVE_PHASES):
                        if selection == "omitted" or (selection == "alternating" and index % 2):
                            continue
                        value = 0.0 if selection == "zero" else index * 0.125
                        wire_key = key if index < len(WORKER_PHASES) else "native_" + key
                        expected[wire_key] = value
                        (event if index < len(WORKER_PHASES) else event["metrics"])[key] = value

                harness = Harness(self, configure=lambda worker: setattr(worker, "mutate", mutate)).start()
                harness.event("ready")
                harness.event("accepted", identifier=harness.send("load", frame=0))
                chunk = harness.event("chunk")
                self.assert_chunk(harness, chunk, 0, 17, True)
                names = WORKER_PHASES + tuple("native_" + key for key in NATIVE_PHASES)
                actual = {key: chunk[key] for key in WORKER_PHASES if key in chunk}
                actual.update(chunk.get("native_timings", {}))
                self.assertEqual(actual, expected)
                self.assertEqual("native_timings" in chunk, any(key.startswith("native_") for key in expected))
                self.assertFalse(any(key in chunk for key in names if key.startswith("native_")))
                self.assertLessEqual(len(chunk), 32)
                self.assertEqual((chunk["generation"], chunk["request_id"], chunk["sequence"]), (1, 1, 1))
                self.assertEqual(chunk["hop_service_ms"], 0.2)
                self.assertNotIn("private", json.dumps(chunk))
                harness.event("accepted", identifier=harness.ack(chunk))
                harness.close_clean()

    def test_cached_inference_wire_timing_has_no_native_phases(self):
        for conflicting in (False, True):
            with self.subTest(conflicting=conflicting):
                def mutate(event):
                    if event.get("event") == "chunk":
                        event.update(inference_reused=True, overlap_ms=.25)
                        if not conflicting:
                            event.pop("request_ms")

                harness = Harness(self, configure=lambda worker: setattr(worker, "mutate", mutate)).start()
                harness.event("ready")
                harness.event("accepted", identifier=harness.send("load", frame=0))
                if conflicting:
                    harness.finish(error=True)
                    self.assertFalse(any(event.get("event") == "chunk" for event in harness.remaining()))
                else:
                    chunk = harness.event("chunk")
                    self.assertIs(chunk["inference_reused"], True)
                    self.assertEqual(chunk["overlap_ms"], .25)
                    self.assertNotIn("native_timings", chunk)
                    self.assertNotIn("request_ms", chunk)
                    harness.event("accepted", identifier=harness.ack(chunk))
                    harness.close_clean()

    def test_cached_preroll_after_replay_requires_cached_predecessor(self):
        for replay in (True, False):
            with self.subTest(replay=replay):
                def mutate(event):
                    if event["event"] == "chunk" and (replay or event["frame_start"]):
                        event.update(inference_reused=True, overlap_ms=.25)
                        event.pop("request_ms")
                        if event["frame_start"]:
                            event["preroll_request_id"] = 3

                harness = Harness(self, frames=HOP + 17,
                                  configure=lambda worker: setattr(worker, "mutate", mutate)).start()
                harness.event("ready")
                harness.event("accepted", identifier=harness.send("load", frame=0))
                first = harness.event("chunk")
                self.assertNotIn("preroll_request_id", first)
                if replay:
                    last = harness.event("chunk")
                    self.assertEqual(last["preroll_request_id"], 3)
                    for chunk in (first, last):
                        harness.event("accepted", identifier=harness.ack(chunk))
                    harness.close_clean()
                else:
                    self.assertIn("invalid cached stem preroll request", str(harness.finish(error=True)))

    def test_cached_preroll_request_is_bound_to_first_overlap_lease(self):
        for frame, predecessor, valid in ((HOP + 17, 2, True),
                                          (HOP + 17, 1, False),
                                          (HOP + OVERLAP, 2, False)):
            with self.subTest(frame=frame, predecessor=predecessor):
                def mutate(event):
                    if event["event"] == "chunk":
                        event.update(inference_reused=True, overlap_ms=.25, preroll_request_id=predecessor)
                        event.pop("request_ms")

                harness = Harness(self, frames=frame + 17,
                                  configure=lambda worker: setattr(worker, "mutate", mutate)).start()
                harness.event("ready")
                harness.event("accepted", identifier=harness.send("load", frame=frame))
                if valid:
                    chunk = harness.event("chunk")
                    self.assert_chunk(harness, chunk, frame, 17, True)
                    self.assertEqual(chunk["preroll_request_id"], predecessor)
                    harness.event("accepted", identifier=harness.ack(chunk))
                    harness.close_clean()
                else:
                    harness.finish(error=True)
                    self.assertFalse(any(event["event"] == "chunk" for event in harness.remaining()))

    def test_invalid_recognized_phase_timings_never_publish(self):
        for key in WORKER_PHASES + ("hop_service_ms",) + NATIVE_PHASES:
            for value in (True, "1", float("nan"), float("inf"), -float("inf"), -0.125):
                with self.subTest(key=key, value=value):
                    def mutate(event):
                        if event.get("event") == "chunk":
                            (event["metrics"] if key in NATIVE_PHASES else event)[key] = value

                    harness = Harness(self, configure=lambda worker: setattr(worker, "mutate", mutate)).start()
                    harness.event("ready")
                    harness.event("accepted", identifier=harness.send("load", frame=0))
                    harness.finish(error=True)
                    self.assertFalse(any(event.get("event") == "chunk" for event in harness.remaining()))
                    self.assertFalse(any(harness.directory.glob("slot*.f32")))
                    self.assertTrue(harness.workers[0].closed)

    def test_native_timing_container_must_be_an_object_when_present(self):
        for value in (None, True, "opaque", []):
            with self.subTest(value=value):
                def mutate(event):
                    if event.get("event") == "chunk":
                        event["metrics"] = value
                harness = Harness(self, configure=lambda worker: setattr(worker, "mutate", mutate)).start()
                harness.event("ready")
                harness.event("accepted", identifier=harness.send("load", frame=0))
                harness.finish(error=True)
                self.assertFalse(any(event.get("event") == "chunk" for event in harness.remaining()))
                self.assertFalse(any(harness.directory.glob("slot*.f32")))

    def test_ready_pins_input_without_inference_and_close_is_explicit(self):
        harness = Harness(self).start()
        initial = harness.event("ready")
        self.assertEqual(initial["generation"], 0)
        self.assertEqual(initial["source"], {"format": "f32le", "sample_rate": RATE, "channels": 2,
            "frames": len(harness.audio), "bytes": harness.source.stat().st_size, "sha256": digest(harness.source)})
        self.assertEqual(initial["model"], {"sha256": digest(harness.model), "bytes": harness.model.stat().st_size})
        self.assertEqual(initial["runtime"], {"sha256": digest(harness.runtime), "bytes": harness.runtime.stat().st_size})
        self.assertEqual(initial["describe"]["service_sha256"], digest(service.__file__))
        self.assertEqual(harness.workers[0].load_calls, 0)
        self.assertEqual(harness.workers[0].options["max_ready"], 1)
        closed = harness.close_clean()
        self.assertEqual(closed["reason"], "close")
        self.assertEqual(closed["outstanding_slots"], 0)
        self.assertTrue(harness.workers[0].closed)
        self.assertFalse((harness.directory / "native").exists())

    def test_exact_trimmed_seek_tail_and_role_major_headroom(self):
        # The trimmed first chunk is contiguous. The tail must use the same
        # role-major wire order even when its storage order differs.
        def column_major_tail(event):
            if event["event"] == "chunk" and event["frame_start"] == HOP:
                event["samples"] = np.asfortranarray(event["samples"])

        harness = Harness(self, HOP + 3, configure=lambda worker: setattr(worker, "mutate", column_major_tail)).start()
        harness.event("ready")
        identifier = harness.send("load", frame=HOP - 2)
        accepted = harness.event("accepted", identifier=identifier)
        self.assertEqual(accepted["frame"], HOP - 2)
        runtime = harness.event("runtime")
        self.assertEqual(runtime["ready"]["weight_storage"], "f32")
        self.assertEqual(runtime["ready"]["fence_wait_mode"], "blocking")
        source = harness.event("source")
        self.assertEqual(source["generation"], accepted["generation"])
        chunks = [harness.event("chunk"), harness.event("chunk")]
        self.assertEqual([chunk["sequence"] for chunk in chunks], [1, 2])
        self.assert_chunk(harness, chunks[0], HOP - 2, 2, False)
        self.assert_chunk(harness, chunks[1], HOP, 3, True)
        for chunk in chunks:
            harness.event("accepted", identifier=harness.ack(chunk))
        complete = harness.event("complete")
        self.assertEqual(complete["frame_start"], HOP + 3)
        self.assertEqual(complete["generation"], accepted["generation"])
        self.assertEqual(complete["telemetry_dropped"], 0)
        harness.close_clean()

    def test_long_worker_error_preserves_failure_after_startup_log(self):
        def fail(event):
            if event["event"] == "started":
                event.update(event="error", message="native stem worker closed its output: " +
                             "device initialized ✓\n" * 100 + "allocation failed")

        harness = Harness(self, configure=lambda worker: setattr(worker, "mutate", fail)).start()
        harness.event("ready")
        harness.event("accepted", identifier=harness.send("load", frame=0))
        message = harness.event("error")["message"]
        harness.finish(error=True)
        self.assertLessEqual(len(message), 1024)
        self.assertTrue(message.startswith("stem service worker failed: native stem worker closed its output"))
        # The bridge keeps the first 1024 bytes of the prefixed UTF-8 error.
        cause = ("Live stem service: " + message).encode()[:1024].decode()
        self.assertTrue(cause.endswith("allocation failed"))
        self.assertFalse(any(event["event"] == "chunk" for event in harness.remaining()))

    def test_full_leases_do_not_hide_a_worker_start_or_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                self._check_full_leases(fail)

    def _check_full_leases(self, fail):
        release = threading.Event()

        class Backend:
            def start(self):
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                if request_id == 3:
                    if not release.wait(8):
                        raise TimeoutError("test did not release the last request")
                    if fail:
                        raise RuntimeError("last inference failed")
                return np.repeat(samples[None], len(STEMS), axis=0), {"elapsed_ms": 1.0}

            def close(self):
                pass

        def factory(*args, **kwargs):
            kwargs["_backend_factory"] = lambda *_: Backend()
            return StemWorker(*args, **kwargs)

        harness = Harness(self, frames=2 * HOP + 17, worker_factory=factory).start()
        self.addCleanup(release.set)
        harness.event("ready")
        harness.event("accepted", identifier=harness.send("load", frame=0))
        held = []
        for request in (1, 2):
            self.assertEqual(harness.event("started")["request_id"], request)
            held.append(harness.event("chunk"))
        self.assertEqual({c["slot"] for c in held}, {0, 1})
        if fail:
            release.set()
            self.assertIn("last inference failed", harness.event("error")["message"])
            self.assertEqual(harness.event("closed")["outstanding_slots"], 2)
            harness.finish(error=True)
        else:
            self.assertEqual(harness.event("started")["request_id"], 3)
            release.set()
        for chunk in held:
            self.assertEqual(digest(harness.directory / chunk["file"]), chunk["sha256"])
        if not fail:
            harness.event("accepted", identifier=harness.ack(held[0]))
            last = harness.event("chunk")
            self.assertEqual((last["frame_start"], last["frames"], last["slot"]), (2 * HOP, 17, held[0]["slot"]))
            self.assertEqual(harness.event("complete")["frame_start"], 2 * HOP + 17)
            for chunk in (held[1], last):
                harness.event("accepted", identifier=harness.ack(chunk))
            self.assertEqual(harness.close_clean()["outstanding_slots"], 0)

    def test_full_leases_survive_cancel_seek_and_old_ack_cannot_free_reuse(self):
        harness = Harness(self, 2 * HOP + 5).start()
        harness.event("ready")
        accepted = harness.event("accepted", identifier=harness.send("load", frame=0))
        first, second = harness.event("chunk"), harness.event("chunk")
        first_path = self.assert_chunk(harness, first, 0, HOP, False)
        second_path = self.assert_chunk(harness, second, HOP, HOP, False)
        old_bytes = {first_path: first_path.read_bytes(), second_path: second_path.read_bytes()}
        cancelled = harness.event("accepted", identifier=harness.send("cancel"))
        sought = harness.event("accepted", identifier=harness.send("seek", frame=11))
        self.assertGreater(sought["generation"], cancelled["generation"])
        self.assertGreater(cancelled["generation"], accepted["generation"])
        self.assertEqual(harness.workers[0].position, 11)
        self.assertIsNone(harness.workers[0].chunk_pending)
        for path, content in old_bytes.items():
            self.assertEqual(path.read_bytes(), content)
        released = harness.event("accepted", identifier=harness.ack(first))
        self.assertEqual(released["generation"], first["generation"])
        self.assertEqual(released["current_generation"], sought["generation"])
        reused = harness.event("chunk")
        self.assertEqual(reused["slot"], first["slot"])
        self.assertGreater(reused["sequence"], second["sequence"])
        self.assertEqual(reused["generation"], sought["generation"])
        new_path = self.assert_chunk(harness, reused, 11, HOP - 11, False)
        new_bytes = new_path.read_bytes()
        self.assertEqual(second_path.read_bytes(), old_bytes[second_path])
        harness.ack(first)  # Same old lease after slot reuse: terminal, no release.
        harness.finish(error=True)
        self.assertEqual(new_path.read_bytes(), new_bytes)
        self.assertEqual(second_path.read_bytes(), old_bytes[second_path])
        self.assertTrue(harness.workers[0].closed)

    def test_ack_bool_values_cannot_alias_live_integer_lease_ids(self):
        for key, value in (("slot", False), ("sequence", True), ("generation", True)):
            with self.subTest(key=key):
                harness = Harness(self).start()
                harness.event("ready")
                harness.event("accepted", identifier=harness.send("load", frame=0))
                chunk = harness.event("chunk")
                path = self.assert_chunk(harness, chunk, 0, 17, True)
                content = path.read_bytes()
                fields = {name: chunk[name] for name in ("slot", "sequence", "generation", "source_id", "model_id")}
                fields[key] = value
                harness.send("ack", **fields)
                harness.finish(error=True)
                self.assertEqual(path.read_bytes(), content)
                self.assertTrue(harness.workers[0].closed)

    def test_controls_continue_during_unavailable_inference_and_eof_has_no_empty_chunk(self):
        harness = Harness(self, 64, configure=lambda worker: worker.allow_data.clear()).start()
        harness.event("ready")
        harness.event("accepted", identifier=harness.send("load", frame=0))
        seek = harness.event("accepted", identifier=harness.send("seek", frame=17))
        cancel = harness.event("accepted", identifier=harness.send("cancel"))
        restart = harness.event("accepted", identifier=harness.send("seek", frame=64))
        self.assertEqual(restart["generation"], seek["generation"] + 2)
        self.assertEqual(cancel["generation"], seek["generation"] + 1)
        harness.workers[0].allow_data.set()
        complete = harness.event("complete")
        self.assertEqual(complete["frame_start"], 64)
        self.assertEqual(complete["generation"], restart["generation"])
        self.assertFalse(any(event.get("event") == "chunk" for event in harness.events))
        self.assertFalse(any(harness.directory.glob("slot*.f32")))
        harness.close_clean()

    def test_batched_latest_seek_preserves_lifetime_runtime_and_only_current_audio(self):
        harness = Harness(self, 64).start()
        harness.event("ready")
        commands = [{"v": 1, "id": 1, "command": "load", "frame": 0},
                    {"v": 1, "id": 2, "command": "seek", "frame": 7},
                    {"v": 1, "id": 3, "command": "seek", "frame": 17}]
        harness.raw(b"".join((json.dumps(command) + "\n").encode() for command in commands))
        for identifier in (1, 2, 3):
            accepted = harness.event("accepted", identifier=identifier)
            self.assertEqual(accepted["generation"], identifier)
        runtime = harness.event("runtime")
        self.assertEqual(runtime["worker_generation"], 1)
        chunk = harness.event("chunk")
        self.assertEqual(chunk["generation"], 3)
        self.assert_chunk(harness, chunk, 17, 47, True)
        harness.next_id = 4
        harness.event("accepted", identifier=harness.ack(chunk))
        harness.close_clean()

    def test_queued_latest_seek_does_not_wait_between_obsolete_events(self):
        class BurstWorker(FakeWorker):
            def seek(self, frame):
                generation = super().seek(frame)
                # The real worker retains old telemetry across a seek.
                self.events.extendleft(({"event": "discarded", "generation": generation - 1},
                                        {"event": "control", "generation": generation}))
                return generation

        harness = Harness(self, 64, worker_factory=BurstWorker)
        waits = []
        step = service._Wire.step

        def observe(wire, timeout):
            if timeout and not wire.output and harness.workers[0].events:
                waits.append(timeout)
            step(wire, timeout)

        with patch.object(service._Wire, "step", observe):
            harness.start()
            harness.event("ready")
            harness.event("accepted", identifier=harness.send("load", frame=0))
            original = harness.event("chunk")
            harness.event("accepted", identifier=harness.send("seek", frame=17))
            current = harness.event("chunk")
            self.assertEqual(current["generation"], 2)
            self.assert_chunk(harness, current, 17, 47, True)
            self.assert_chunk(harness, original, 0, 64, True)
            for chunk in (original, current):
                harness.event("accepted", identifier=harness.ack(chunk))
            harness.close_clean()
        self.assertEqual(waits, [])

    def test_pinned_f32_source_is_not_read_again_before_first_window(self):
        class Backend:
            def start(self):
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                return np.repeat(samples[None], len(STEMS), axis=0), {"elapsed_ms": 1.0}

            def close(self):
                pass

        def worker_factory(*args, **kwargs):
            kwargs["_backend_factory"] = lambda *_: Backend()
            return StemWorker(*args, **kwargs)

        start = HOP + OVERLAP + 9
        harness = Harness(self, frames=start + 14, worker_factory=worker_factory)
        with patch.object(stem_worker, "_open_f32", wraps=stem_worker._open_f32) as open_f32:
            harness.start()
            identity = digest(harness.source)
            self.assertEqual(harness.event("ready")["source"]["sha256"], identity)
            load = harness.event("accepted", identifier=harness.send("load", frame=start))
            chunk = harness.event("chunk")
            self.assertEqual((chunk["generation"], chunk["source_id"], chunk["frame_start"], chunk["frames"]),
                             (load["generation"], identity, start, 14))
            samples = np.fromfile(harness.directory / chunk["file"], dtype="<f4").reshape(len(STEMS), 14, CHANNELS)
            np.testing.assert_allclose(samples, np.broadcast_to(harness.audio[start:], samples.shape), atol=2e-7)
            harness.event("accepted", identifier=harness.ack(chunk))
            self.assertEqual(harness.event("complete")["generation"], load["generation"])
            self.assertEqual(harness.close_clean()["outstanding_slots"], 0)
            open_f32.assert_called_once()

    def test_cold_seek_recovers_after_superseded_native_failure(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        class Backend:
            def __init__(self, failing):
                self.failing = failing
                self.closed = False

            def start(self):
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                if self.failing:
                    entered.set()
                    if not release.wait(4):
                        raise TimeoutError("test did not release obsolete inference")
                    raise RuntimeError("obsolete native inference failed")
                return np.repeat(samples[None], len(STEMS), axis=0), {"elapsed_ms": 1.0}

            def close(self):
                self.closed = True

            def abort(self):
                release.set()

        original, replacement = Backend(True), Backend(False)
        backends = iter((original, replacement))

        def worker_factory(*args, **kwargs):
            kwargs["_backend_factory"] = lambda *_: next(backends)
            return StemWorker(*args, **kwargs)

        harness = Harness(self, frames=31, worker_factory=worker_factory).start()
        harness.event("ready")
        load = harness.event("accepted", identifier=harness.send("load", frame=0))
        first_ready = harness.event("runtime")
        self.assertTrue(entered.wait(3))
        seek = harness.event("accepted", identifier=harness.send("seek", frame=7))
        release.set()
        restarted = harness.event("runtime")
        self.assertEqual(restarted["worker_generation"], seek["generation"])
        self.assertEqual(restarted["replaces_generation"], load["generation"])
        self.assertEqual(restarted["ready"], first_ready["ready"])
        self.assertTrue(original.closed)
        chunk = harness.event("chunk")
        self.assertEqual((chunk["generation"], chunk["frame_start"], chunk["frames"]),
                         (seek["generation"], 7, 24))
        self.assertNotIn("inference_reused", chunk)
        samples = np.fromfile(harness.directory / chunk["file"], dtype="<f4").reshape(4, 24, 2)
        np.testing.assert_allclose(samples, np.broadcast_to(harness.audio[7:], samples.shape), atol=2e-7)
        harness.event("accepted", identifier=harness.ack(chunk))
        self.assertEqual(harness.event("complete")["generation"], seek["generation"])
        self.assertEqual(harness.close_clean()["outstanding_slots"], 0)
        self.assertTrue(replacement.closed)
        self.assertFalse(any(event.get("event") in ("chunk", "error") for event in harness.remaining()))

    def test_obsolete_preroll_fault_keeps_completed_seek_target(self):
        release_target, release_preroll = threading.Event(), threading.Event()

        class Backend:
            def __init__(self, inject_fault=False):
                self.inject_fault = inject_fault
                self.calls = []
                self.closed = False

            def start(self):
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                self.calls.append(request_id)
                if self.inject_fault:
                    release = release_target if request_id == 1 else release_preroll
                    if not release.wait(4):
                        raise TimeoutError("test did not release native inference")
                    if request_id == 2:
                        raise RuntimeError("obsolete preroll failed")
                return np.stack((samples, -samples, samples[:, ::-1], samples * np.float32(0.25))), {
                    "elapsed_ms": 1.0}

            def close(self):
                self.closed = True

            def abort(self):
                release_target.set()
                release_preroll.set()

        def start_service(*backends):
            instances = iter(backends)

            def factory(*args, **kwargs):
                kwargs["_backend_factory"] = lambda *_: next(instances)
                return StemWorker(*args, **kwargs)

            harness = Harness(self, frames=HOP + OVERLAP + 137, worker_factory=factory).start()
            harness.event("ready")
            return harness

        frame = HOP + 37
        reference = start_service(Backend())
        reference.event("accepted", identifier=reference.send("load", frame=frame))
        reference_chunk = reference.event("chunk")
        expected = (reference.directory / reference_chunk["file"]).read_bytes()
        reference.event("accepted", identifier=reference.ack(reference_chunk))
        reference.event("complete")
        reference.close_clean()

        original, replacement = Backend(True), Backend()
        harness = start_service(original, replacement)
        self.addCleanup(original.abort)
        target = harness.event("accepted", identifier=harness.send("load", frame=HOP + OVERLAP))
        initial = harness.event("runtime")
        first_request = harness.event("started")
        self.assertEqual((first_request["generation"], first_request["window_start_frame"]),
                         (target["generation"], HOP))

        obsolete = harness.event("accepted", identifier=harness.send("seek", frame=HOP + 17))
        release_target.set()
        preroll = harness.event("started")
        self.assertEqual((preroll["generation"], preroll["window_start_frame"], preroll["preroll"]),
                         (obsolete["generation"], 0, True))

        current = harness.event("accepted", identifier=harness.send("seek", frame=frame))
        release_preroll.set()
        restarted = harness.event("runtime")
        self.assertEqual((restarted["worker_generation"], restarted["replaces_generation"], restarted["ready"]),
                         (current["generation"], obsolete["generation"], initial["ready"]))
        self.assertTrue(original.closed)

        chunk = harness.event("chunk")
        self.assertEqual((chunk["generation"], chunk["frame_start"], chunk["final"]),
                         (current["generation"], frame, True))
        self.assertEqual((harness.directory / chunk["file"]).read_bytes(), expected)
        self.assertEqual(chunk["sha256"], hashlib.sha256(expected).hexdigest())
        harness.event("accepted", identifier=harness.ack(chunk))
        self.assertEqual(harness.event("complete")["generation"], current["generation"])
        self.assertEqual(harness.close_clean()["outstanding_slots"], 0)
        self.assertTrue(replacement.closed)
        self.assertFalse(any(item["event"] in ("chunk", "error") for item in harness.remaining()))
        self.assertEqual((chunk["request_id"], original.calls, replacement.calls), (1, [1, 2], [3]))

    def test_repeat_seek_serves_completed_obsolete_window_while_native_request_waits(self):
        entered = {index: threading.Event() for index in (2, 3)}
        release = {index: threading.Event() for index in entered}

        class Backend:
            def __init__(self, blocked):
                self.blocked = blocked
                self.calls = []
                self.closed = False

            def start(self):
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                self.calls.append(request_id)
                if self.blocked and request_id in entered:
                    entered[request_id].set()
                    if not release[request_id].wait(6):
                        raise TimeoutError("test did not release native inference")
                return np.stack((samples, -samples, samples[:, ::-1], samples * np.float32(0.25))), {
                    "elapsed_ms": 1.0}

            def close(self):
                self.closed = True

            def abort(self):
                for pending in release.values():
                    pending.set()

        def start_service(backend):
            def worker_factory(*args, **kwargs):
                kwargs["_backend_factory"] = lambda *_: backend
                return StemWorker(*args, **kwargs)

            harness = Harness(self, frames=3 * HOP + 137, worker_factory=worker_factory).start()
            harness.event("ready")
            loaded = harness.event("accepted", identifier=harness.send("load", frame=0))
            harness.event("runtime")
            first = harness.event("chunk")
            self.assertEqual((first["generation"], first["frame_start"], first["frames"]),
                             (loaded["generation"], 0, HOP))
            harness.event("accepted", identifier=harness.ack(first))
            return harness, loaded, first

        offset = HOP + OVERLAP
        reference, _, _ = start_service(Backend(False))
        second = reference.event("chunk")
        self.assertEqual((second["frame_start"], second["frames"]), (HOP, HOP))
        samples = np.fromfile(reference.directory / second["file"], dtype="<f4").reshape(4, HOP, CHANNELS)
        expected = samples[:, OVERLAP:].tobytes()
        reference.event("accepted", identifier=reference.ack(second))
        reference.close_clean()

        backend = Backend(True)
        try:
            harness, loaded, first = start_service(backend)
            self.assertTrue(entered[2].wait(3))
            farther = harness.event("accepted", identifier=harness.send("seek", frame=2 * HOP + OVERLAP))
            release[2].set()
            self.assertTrue(entered[3].wait(3))

            latest = harness.event("accepted", identifier=harness.send("seek", frame=offset))
            chunk = harness.event("chunk", timeout=2)
            self.assertEqual([loaded["generation"], farther["generation"], latest["generation"]],
                             [1, 2, 3])
            self.assertEqual((chunk["generation"], chunk["frame_start"], chunk["frames"]),
                             (latest["generation"], offset, HOP - OVERLAP))
            self.assertEqual((chunk["source_id"], chunk["model_id"]), (first["source_id"], first["model_id"]))
            self.assertGreater(chunk["sequence"], first["sequence"])
            self.assertEqual(chunk["request_id"], 2)
            self.assertTrue(chunk["inference_reused"])
            self.assertNotIn("native_timings", chunk)
            self.assertEqual(backend.calls, [1, 2, 3])
            self.assertFalse(release[3].is_set())
            self.assertEqual((harness.directory / chunk["file"]).read_bytes(), expected)
            self.assertEqual(chunk["sha256"], hashlib.sha256(expected).hexdigest())
            harness.event("accepted", identifier=harness.ack(chunk))
            self.assertEqual(harness.close_clean()["outstanding_slots"], 0)
            self.assertTrue(backend.closed)
        finally:
            backend.abort()

    def test_unrelated_native_fault_does_not_invalidate_published_seek_prefix(self):
        self._obsolete_native_fault_after_published_seek_prefix(3 * HOP + OVERLAP)

    def test_matching_native_fault_does_not_invalidate_published_seek_prefix(self):
        self._obsolete_native_fault_after_published_seek_prefix(2 * HOP + OVERLAP)

    def _obsolete_native_fault_after_published_seek_prefix(self, obsolete_frame):
        entered = {request: threading.Event() for request in (2, 3)}
        release = {request: threading.Event() for request in entered}
        for event in release.values():
            self.addCleanup(event.set)

        class Backend:
            def __init__(self, inject):
                self.inject = inject
                self.calls = []
                self.closed = False

            def start(self):
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                self.calls.append(request_id)
                if self.inject and request_id in entered:
                    entered[request_id].set()
                    if not release[request_id].wait(6):
                        raise TimeoutError("test did not release native request")
                    if request_id == 3:
                        raise RuntimeError("obsolete native successor request failed")
                return np.repeat(samples[None], len(STEMS), axis=0), {"elapsed_ms": 1.0}

            def close(self):
                self.closed = True

            def abort(self):
                for event in release.values():
                    event.set()

        original, replacement = Backend(True), Backend(False)
        backends = iter((original, replacement))

        def factory(*args, **kwargs):
            kwargs["_backend_factory"] = lambda *_: next(backends)
            return StemWorker(*args, **kwargs)

        frames = 3 * HOP + OVERLAP + 137
        offset = HOP + OVERLAP
        harness = Harness(self, frames=frames, worker_factory=factory).start()
        try:
            harness.event("ready")
            harness.event("accepted", identifier=harness.send("load", frame=0))
            initial_runtime = harness.event("runtime")
            harness.event("source")
            first = harness.event("chunk")
            harness.event("accepted", identifier=harness.ack(first))
            self.assertTrue(entered[2].wait(3))

            obsolete = harness.event("accepted", identifier=harness.send("seek", frame=obsolete_frame))
            release[2].set()
            self.assertTrue(entered[3].wait(3))
            self.assertEqual(harness.event("source")["generation"], obsolete["generation"])

            current = harness.event("accepted", identifier=harness.send("seek", frame=offset))
            generation = current["generation"]
            source = harness.event("source")
            prefix = harness.event("chunk")
            self.assertEqual((source["generation"], prefix["generation"], prefix["frame_start"], prefix["frames"]),
                             (generation, generation, offset, HOP - OVERLAP))
            self.assertEqual(prefix["request_id"], 2)
            self.assertTrue(prefix["inference_reused"])
            self.assertFalse(release[3].is_set())

            def verify_samples(chunk, start, end):
                leaf = harness.directory / chunk["file"]
                self.assertEqual(digest(leaf), chunk["sha256"])
                data = np.fromfile(leaf, dtype="<f4")
                samples = data.reshape(len(STEMS), end - start, CHANNELS)
                expected = np.broadcast_to(harness.audio[start:end], samples.shape)
                np.testing.assert_allclose(samples, expected, atol=5e-7, rtol=0)
                return samples

            verify_samples(prefix, offset, 2 * HOP)
            # Keep the prefix lease outstanding across runtime replacement.
            release[3].set()
            restarted = harness.event("runtime")
            self.assertEqual((restarted["worker_generation"], restarted["replaces_generation"]),
                             (generation, obsolete["generation"]))
            self.assertEqual(restarted["ready"], initial_runtime["ready"])
            self.assertTrue(original.closed)
            verify_samples(prefix, offset, 2 * HOP)
            harness.event("accepted", identifier=harness.ack(prefix))
            resumed_digests = {}
            for start, end, request in ((2 * HOP, 3 * HOP, 4), (3 * HOP, frames, 5)):
                chunk = harness.event("chunk")
                self.assertEqual((chunk["generation"], chunk["frame_start"], chunk["request_id"]),
                                 (generation, start, request))
                self.assertNotIn("inference_reused", chunk)
                verify_samples(chunk, start, end)
                resumed_digests[start] = chunk["sha256"]
                harness.event("accepted", identifier=harness.ack(chunk))
            self.assertEqual(harness.event("complete")["generation"], generation)

            # Rewind into the overlap after the replacement is active. The
            # original opening tail and the first cached window are still
            # valid. Compare the already leased suffix by its exact bytes.
            anchor = HOP + OVERLAP // 2
            rewind = harness.event("accepted", identifier=harness.send("seek", frame=anchor))
            self.assertEqual(harness.event("source")["generation"], rewind["generation"])
            for start, end, request in ((anchor, 2 * HOP, 2), (2 * HOP, 3 * HOP, 4), (3 * HOP, frames, 5)):
                chunk = harness.event("chunk")
                self.assertEqual((chunk["generation"], chunk["frame_start"], chunk["request_id"]),
                                 (rewind["generation"], start, request))
                self.assertTrue(chunk["inference_reused"])
                samples = verify_samples(chunk, start, end)
                if start == anchor:
                    suffix = samples[:, offset - anchor:].tobytes()
                    self.assertEqual(hashlib.sha256(suffix).hexdigest(), prefix["sha256"])
                else:
                    self.assertEqual(chunk["sha256"], resumed_digests[start])
                harness.event("accepted", identifier=harness.ack(chunk))
            self.assertEqual(harness.event("complete")["generation"], rewind["generation"])
            self.assertEqual(harness.close_clean()["outstanding_slots"], 0)
            self.assertTrue(replacement.closed)
            self.assertFalse(any(item["event"] in ("source", "error") for item in harness.remaining()))
            self.assertEqual((original.calls, replacement.calls), ([1, 2, 3], [4, 5]))
        finally:
            original.abort()

    def test_finalized_rewind_reuses_exact_leases_beyond_the_weighted_window_cache(self):
        calls = []

        class Backend:
            def start(self):
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                calls.append(request_id)
                return np.repeat(samples[None], len(STEMS), axis=0), {"elapsed_ms": 1.0}

            def close(self):
                pass

        def factory(*args, **kwargs):
            return StemWorker(*args, **(kwargs | {"_backend_factory": lambda *_: Backend()}))

        windows = 13
        frames = windows * HOP - 137
        trim = 17
        target = HOP + trim
        harness = Harness(self, frames=frames, worker_factory=factory).start()
        harness.event("ready")
        load = harness.event("accepted", identifier=harness.send("load", frame=0))
        harness.event("runtime")
        harness.event("source")
        expected = []
        for index in range(windows):
            initial = harness.event("chunk")
            self.assertEqual((initial["generation"], initial["frame_start"], initial["request_id"]),
                             (load["generation"], index * HOP, index + 1))
            path = harness.directory / initial["file"]
            if index == 1:
                samples = np.fromfile(path, dtype="<f4").reshape(len(STEMS), HOP, CHANNELS)
                expected.append(hashlib.sha256(samples[:, trim:].tobytes()).hexdigest())
            elif index > 1:
                expected.append(initial["sha256"])
            harness.event("accepted", identifier=harness.ack(initial))
        self.assertEqual(harness.event("complete")["generation"], load["generation"])

        rewind = harness.event("accepted", identifier=harness.send("seek", frame=target))
        for index, checksum in enumerate(expected, start=1):
            chunk = harness.event("chunk")
            self.assertEqual((chunk["generation"], chunk["frame_start"], chunk["request_id"]),
                             (rewind["generation"], max(target, index * HOP), index + 1))
            self.assertTrue(chunk["inference_reused"])
            self.assertEqual(digest(harness.directory / chunk["file"]), checksum)
            harness.event("accepted", identifier=harness.ack(chunk))
        self.assertEqual(harness.event("complete")["generation"], rewind["generation"])
        self.assertEqual(calls, list(range(1, windows + 1)))

        harness.event("accepted", identifier=harness.send("cancel"))
        restart = harness.event("accepted", identifier=harness.send("seek", frame=target))
        fresh = harness.event("chunk")
        self.assertEqual((fresh["generation"], fresh["frame_start"], fresh["request_id"]),
                         (restart["generation"], target, windows + 2))
        self.assertNotIn("inference_reused", fresh)
        self.assertEqual(digest(harness.directory / fresh["file"]), expected[0])
        tail_start = (windows - 1) * HOP
        jump = harness.event("accepted", identifier=harness.send("seek", frame=tail_start))
        harness.event("accepted", identifier=harness.ack(fresh))
        while True:
            tail = harness.event("chunk")
            harness.event("accepted", identifier=harness.ack(tail))
            if tail["generation"] == jump["generation"]:
                break
        self.assertEqual((tail["frame_start"], tail["sha256"]), (tail_start, expected[-1]))
        self.assertEqual(harness.event("complete")["generation"], jump["generation"])

        back = harness.event("accepted", identifier=harness.send("seek", frame=target))
        cached = harness.event("chunk")
        self.assertEqual((cached["generation"], cached["frame_start"], cached["request_id"]),
                         (back["generation"], target, fresh["request_id"]))
        self.assertTrue(cached["inference_reused"])
        self.assertEqual(digest(harness.directory / cached["file"]), expected[0])
        harness.event("accepted", identifier=harness.ack(cached))
        harness.close_clean()

    def test_rewind_retains_earlier_completed_hops_when_cache_has_room(self):
        calls = []

        class Backend:
            def start(self):
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                calls.append(request_id)
                return np.repeat(samples[None], len(STEMS), axis=0), {}

            def close(self):
                pass

        def factory(*args, **kwargs):
            return StemWorker(*args, **(kwargs | {"_backend_factory": lambda *_: Backend()}))

        windows = 8
        tail = (windows - 1) * HOP
        target = 2 * HOP + 17
        harness = Harness(self, frames=windows * HOP - 137, worker_factory=factory).start()
        harness.event("ready")
        load = harness.event("accepted", identifier=harness.send("load", frame=tail))
        last = harness.event("chunk")
        self.assertEqual((last["generation"], last["frame_start"]), (load["generation"], tail))
        harness.event("accepted", identifier=harness.ack(last))
        self.assertEqual(harness.event("complete")["generation"], load["generation"])

        def rewind():
            control = harness.event("accepted", identifier=harness.send("seek", frame=target))
            received = []
            for index in range(2, windows):
                chunk = harness.event("chunk")
                self.assertEqual((chunk["generation"], chunk["frame_start"]),
                                 (control["generation"], max(target, index * HOP)))
                checksum = digest(harness.directory / chunk["file"])
                self.assertEqual(checksum, chunk["sha256"])
                received.append((chunk["request_id"], checksum))
                harness.event("accepted", identifier=harness.ack(chunk))
            self.assertEqual(harness.event("complete")["generation"], control["generation"])
            return received

        first = rewind()
        self.assertEqual(first[-1], (last["request_id"], last["sha256"]))
        previous_calls = calls.copy()
        second = rewind()
        self.assertEqual([checksum for _, checksum in first], [checksum for _, checksum in second])
        self.assertEqual(calls, previous_calls)
        self.assertEqual(second, first)
        self.assertEqual(harness.close_clean()["outstanding_slots"], 0)

    def test_seek_keeps_verified_pcm_around_earlier_fault_reporting(self):
        for report_queued in (False, True):
            with self.subTest(report_queued=report_queued):
                self._seek_at_earlier_fault_delivery(report_queued)

    def _seek_at_earlier_fault_delivery(self, report_queued):
        begin_fault, fault_received, report_pending, finish_fault = (threading.Event() for _ in range(4))
        start_replacement, allow_replacement = threading.Event(), threading.Event()
        original_calls, replacement_calls = [], []

        class Backend:
            def __init__(self, calls):
                self.calls = calls
                self.closed = False

            def start(self):
                if self.calls is replacement_calls:
                    start_replacement.set()
                    if not allow_replacement.wait(6):
                        raise TimeoutError("test did not release replacement startup")
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                self.calls.append(request_id)
                if request_id == 3:
                    if not begin_fault.wait(6):
                        raise TimeoutError("test did not start the fault")
                    raise RuntimeError("injected failure before seek")
                return np.repeat(samples[None], len(STEMS), axis=0), {"elapsed_ms": 1.0}

            def close(self):
                self.closed = True

            def abort(self):
                begin_fault.set()
                finish_fault.set()
                allow_replacement.set()

        class HoldFaultWorker(StemWorker):
            def _wait_inference(self, *args, **kwargs):
                try:
                    return super()._wait_inference(*args, **kwargs)
                except RuntimeError as error:
                    if str(error) == "injected failure before seek":
                        fault_received.set()
                        if not report_queued and not finish_fault.wait(6):
                            raise TimeoutError("test did not release the already received fault") from error
                    raise

            def _drop_runtime(self, **kwargs):
                if report_queued and fault_received.is_set() and not finish_fault.is_set():
                    report_pending.set()
                    if not finish_fault.wait(6):
                        raise TimeoutError("test did not finish native fault cleanup")
                return super()._drop_runtime(**kwargs)

            def poll(self, timeout=0, *, allow_chunk=True):
                # Delay the service pickup of the queued error so its seek
                # command can reach the worker before it consumes the error.
                if report_queued and fault_received.is_set() and not finish_fault.is_set():
                    return None
                return super().poll(timeout, allow_chunk=allow_chunk)

        original, replacement = Backend(original_calls), Backend(replacement_calls)
        backends = iter((original, replacement))

        def factory(*args, **kwargs):
            return HoldFaultWorker(*args, **(kwargs | {"_backend_factory": lambda *_: next(backends)}))

        frames = 2 * HOP + OVERLAP + 137
        harness = Harness(self, frames=frames, worker_factory=factory).start()
        try:
            harness.event("ready")
            load = harness.event("accepted", identifier=harness.send("load", frame=0))
            setup = harness.event("runtime")
            harness.event("source")
            first = harness.event("chunk")
            harness.event("accepted", identifier=harness.ack(first))
            second = harness.event("chunk")
            self.assertEqual((second["generation"], second["frame_start"], second["request_id"]),
                             (load["generation"], HOP, 2))
            saved = np.fromfile(harness.directory / second["file"], dtype="<f4").reshape(len(STEMS), HOP, CHANNELS)
            self.assertEqual(hashlib.sha256(saved.tobytes()).hexdigest(), second["sha256"])
            harness.event("accepted", identifier=harness.ack(second))
            begin_fault.set()
            barrier = report_pending if report_queued else fault_received
            self.assertTrue(barrier.wait(3))

            frame = HOP + 17
            seek = harness.event("accepted", identifier=harness.send("seek", frame=frame))
            generation = seek["generation"]
            finish_fault.set()

            self.assertEqual(harness.event("source", timeout=2)["generation"], generation)
            replay = harness.event("chunk")
            self.assertEqual((replay["generation"], replay["frame_start"], replay["request_id"]),
                             (generation, frame, second["request_id"]))
            self.assertTrue(replay["inference_reused"])
            self.assertFalse(allow_replacement.is_set())
            self.assertTrue(original.closed)
            leaf = harness.directory / replay["file"]
            expected_bytes = saved[:, 17:].tobytes()
            self.assertEqual(leaf.read_bytes(), expected_bytes)
            self.assertTrue(start_replacement.wait(3))
            allow_replacement.set()
            restarted = harness.event("runtime")
            self.assertEqual((restarted["worker_generation"], restarted["replaces_generation"]),
                             (generation, load["generation"]))
            self.assertEqual(restarted["ready"], setup["ready"])
            self.assertEqual(leaf.read_bytes(), expected_bytes)
            harness.event("accepted", identifier=harness.ack(replay))

            suffix = harness.event("chunk")
            self.assertEqual((suffix["generation"], suffix["frame_start"], suffix["request_id"]),
                             (generation, 2 * HOP, 4))
            samples = np.fromfile(harness.directory / suffix["file"], dtype="<f4").reshape(len(STEMS), -1, CHANNELS)
            expected = np.broadcast_to(harness.audio[2 * HOP:], samples.shape)
            np.testing.assert_allclose(samples, expected, atol=5e-7, rtol=0)
            harness.event("accepted", identifier=harness.ack(suffix))
            self.assertEqual(harness.event("complete")["generation"], generation)
            self.assertEqual(harness.close_clean()["outstanding_slots"], 0)
            self.assertEqual(original_calls, [1, 2, 3])
            self.assertEqual(replacement_calls, [4])
        finally:
            begin_fault.set()
            finish_fault.set()
            allow_replacement.set()

    def test_obsolete_failure_after_cached_completion_keeps_the_rewind_bit_exact(self):
        entered, release, reaped = threading.Event(), threading.Event(), threading.Event()
        restart_entered, restart_release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.addCleanup(restart_release.set)
        last_window = stem_worker._FINALIZED_HOPS + 1
        frames = last_window * HOP + OVERLAP + 137
        obsolete_request = last_window + 2

        class Backend:
            def __init__(self, inject):
                self.inject = inject
                self.calls = []

            def start(self):
                if not self.inject:
                    restart_entered.set()
                    if not restart_release.wait(6):
                        raise TimeoutError("test did not release the replacement startup")
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                self.calls.append(request_id)
                if self.inject and request_id == obsolete_request:
                    entered.set()
                    if not release.wait(6):
                        raise TimeoutError("test did not release the obsolete inference")
                    raise RuntimeError("obsolete request failed after cached completion")
                return np.repeat(samples[None], len(STEMS), axis=0), {"elapsed_ms": 1.0}

            def close(self):
                if self.inject:
                    reaped.set()

            def abort(self):
                release.set()

        original, replacement = Backend(True), Backend(False)
        backends = iter((original, replacement))

        def factory(*args, **kwargs):
            kwargs["_backend_factory"] = lambda *_: next(backends)
            return StemWorker(*args, **kwargs)

        harness = Harness(self, frames=frames, worker_factory=factory).start()
        try:
            harness.event("ready")
            load = harness.event("accepted", identifier=harness.send("load", frame=0))
            initial_runtime = harness.event("runtime")
            harness.event("source")
            expected = {}
            for index in range(last_window + 1):
                chunk = harness.event("chunk")
                self.assertEqual((chunk["generation"], chunk["frame_start"], chunk["request_id"]),
                                 (load["generation"], index * HOP, index + 1))
                if index <= 1 or index >= last_window - 1:
                    samples = np.fromfile(harness.directory / chunk["file"], dtype="<f4")
                    expected[index] = samples.reshape(len(STEMS), chunk["frames"], CHANNELS)
                harness.event("accepted", identifier=harness.ack(chunk))
            self.assertEqual(harness.event("complete")["generation"], load["generation"])

            obsolete = harness.event("accepted", identifier=harness.send("seek", frame=HOP + OVERLAP))
            self.assertTrue(entered.wait(3), "Early window must have left the bounded cache")
            self.assertEqual(harness.event("source")["generation"], obsolete["generation"])
            tail_frame = last_window * HOP + OVERLAP
            tail = harness.event("accepted", identifier=harness.send("seek", frame=tail_frame))
            self.assertEqual(harness.event("source")["generation"], tail["generation"])
            suffix = harness.event("chunk")
            self.assertEqual((suffix["generation"], suffix["frame_start"], suffix["frames"], suffix["request_id"]),
                             (tail["generation"], tail_frame, 137, last_window + 1))
            self.assertTrue(suffix["inference_reused"])
            self.assertEqual((harness.directory / suffix["file"]).read_bytes(),
                             expected[last_window][:, OVERLAP:].tobytes())
            harness.event("accepted", identifier=harness.ack(suffix))
            self.assertEqual(harness.event("complete")["generation"], tail["generation"])
            self.assertFalse(release.is_set())

            release.set()
            self.assertTrue(reaped.wait(3), "Obsolete fault was not retired while the worker was idle")
            trim = OVERLAP // 2
            rewind_start = (last_window - 1) * HOP + trim
            rewind = harness.event("accepted", identifier=harness.send("seek", frame=rewind_start))
            # Leave replacement startup deliberately unavailable until the
            # entire verified rewind and an empty EOF seek have completed.
            self.assertEqual(harness.event("source", timeout=2)["generation"], rewind["generation"])
            replay = []
            for index, skip in ((last_window - 1, trim), (last_window, 0)):
                chunk = harness.event("chunk")
                self.assertEqual((chunk["generation"], chunk["frame_start"]),
                                 (rewind["generation"], index * HOP + skip))
                replay.append((chunk["request_id"], chunk.get("inference_reused")))
                self.assertEqual((harness.directory / chunk["file"]).read_bytes(),
                                 expected[index][:, skip:].tobytes())
                harness.event("accepted", identifier=harness.ack(chunk))
            self.assertEqual(harness.event("complete")["generation"], rewind["generation"])
            eof = harness.event("accepted", identifier=harness.send("seek", frame=frames))
            self.assertEqual(harness.event("source")["generation"], eof["generation"])
            self.assertEqual(harness.event("complete")["generation"], eof["generation"])
            self.assertFalse(restart_entered.is_set(), "Cached replay started a replacement runtime")
            self.assertEqual(replacement.calls, [], "Rewind recomputed verified cached audio")
            self.assertEqual(replay, [(last_window, True), (last_window + 1, True)])

            # The opening window remains cached, with an evicted body next.
            # Its lease must be delivered before the delayed restart completes.
            opening_frame = HOP // 3
            mixed = harness.event("accepted", identifier=harness.send("seek", frame=opening_frame))
            self.assertEqual(harness.event("source")["generation"], mixed["generation"])
            prefix = harness.event("chunk")
            self.assertEqual((prefix["generation"], prefix["frame_start"], prefix["request_id"]),
                             (mixed["generation"], opening_frame, 1))
            self.assertTrue(prefix["inference_reused"])
            self.assertFalse(restart_release.is_set())
            cached_bytes = expected[0][:, opening_frame:].tobytes()
            prefix_file = harness.directory / prefix["file"]
            self.assertEqual(prefix_file.read_bytes(), cached_bytes)
            self.assertTrue(restart_entered.wait(3), "A missing window did not start a replacement")
            restart_release.set()
            restarted = harness.event("runtime")
            self.assertEqual((restarted["worker_generation"], restarted["replaces_generation"]),
                             (mixed["generation"], obsolete["generation"]))
            self.assertEqual(restarted["ready"], initial_runtime["ready"])
            self.assertEqual(prefix_file.read_bytes(), cached_bytes)
            harness.event("accepted", identifier=harness.ack(prefix))
            for index in range(1, last_window + 1):
                chunk = harness.event("chunk")
                self.assertEqual((chunk["generation"], chunk["frame_start"]),
                                 (mixed["generation"], index * HOP))
                if index == 1:
                    self.assertNotIn("inference_reused", chunk)
                    self.assertEqual(chunk["request_id"], obsolete_request + 1)
                    self.assertEqual((harness.directory / chunk["file"]).read_bytes(), expected[1].tobytes())
                harness.event("accepted", identifier=harness.ack(chunk))
            self.assertEqual(harness.event("complete")["generation"], mixed["generation"])
            self.assertEqual(harness.close_clean()["outstanding_slots"], 0)
            self.assertEqual(original.calls, list(range(1, obsolete_request + 1)))
            self.assertEqual(replacement.calls[0], obsolete_request + 1)
            self.assertFalse(any(item["event"] in ("source", "error", "runtime") for item in harness.remaining()))
        finally:
            release.set()
            restart_release.set()

    def test_exact_eof_completes_before_obsolete_native_inference(self):
        self._check_eof_and_tail_seek(finishes_while_idle=False)

    def test_tail_seek_reuses_native_reply_that_completed_while_at_eof(self):
        self._check_eof_and_tail_seek(finishes_while_idle=True)

    def test_eof_rewind_uses_completed_tail_with_full_cache(self):
        entered, release = threading.Event(), threading.Event()
        final_window = stem_worker._SEEK_CACHE_WINDOWS + 1
        frames = final_window * HOP + 64
        rewind_frame = frames - 30 * RATE

        class Backend:
            def __init__(self):
                self.calls = []

            def start(self):
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                self.calls.append(request_id)
                if request_id == final_window + 1:
                    entered.set()
                    if not release.wait(4):
                        raise TimeoutError("test did not release the final window")
                return np.repeat(samples[None], len(STEMS), axis=0), {"elapsed_ms": 1.0}

            def close(self):
                release.set()

            abort = close

        backend = Backend()

        def worker_factory(*args, **kwargs):
            kwargs["_backend_factory"] = lambda *_: backend
            return StemWorker(*args, **kwargs)

        harness = Harness(self, frames=frames, worker_factory=worker_factory).start()
        self.addCleanup(release.set)
        harness.event("ready")
        load = harness.event("accepted", identifier=harness.send("load", frame=0))
        harness.event("source")
        prefix_hashes = {}
        for index in range(final_window):
            chunk = harness.event("chunk")
            self.assertEqual((chunk["generation"], chunk["frame_start"], chunk["request_id"]),
                             (load["generation"], index * HOP, index + 1))
            if index >= rewind_frame // HOP:
                samples = np.fromfile(harness.directory / chunk["file"], dtype="<f4")
                samples = samples.reshape(len(STEMS), chunk["frames"], CHANNELS)
                trim = max(0, rewind_frame - index * HOP)
                prefix_hashes[index] = hashlib.sha256(samples[:, trim:].tobytes()).digest()
            harness.event("accepted", identifier=harness.ack(chunk))
        self.assertTrue(entered.wait(3), "The final window never started")
        eof = harness.event("accepted", identifier=harness.send("seek", frame=frames))
        complete = harness.event("complete", timeout=0.75)
        self.assertEqual((complete["generation"], complete["frame_start"]), (eof["generation"], frames))

        release.set()
        worker, = harness.workers
        with worker._condition:
            self.assertTrue(worker._condition.wait_for(
                lambda: worker.statistics()["discarded_count"] == 1, timeout=3),
                "The final in-flight window did not complete while parked")

        rewind = harness.event("accepted", identifier=harness.send("seek", frame=rewind_frame))
        for index in range(rewind_frame // HOP, final_window + 1):
            chunk = harness.event("chunk")
            start = max(rewind_frame, index * HOP)
            self.assertEqual((chunk["generation"], chunk["frame_start"], chunk["request_id"]),
                             (rewind["generation"], start, index + 1))
            self.assertTrue(chunk["inference_reused"])
            output = harness.directory / chunk["file"]
            if index in prefix_hashes:
                self.assertEqual(hashlib.sha256(output.read_bytes()).digest(), prefix_hashes[index])
            else:
                samples = np.fromfile(output, dtype="<f4")
                samples = samples.reshape(len(STEMS), chunk["frames"], CHANNELS)
                expected = harness.audio[start:]
                np.testing.assert_allclose(samples, np.broadcast_to(expected, samples.shape),
                                           atol=1e-6, rtol=0)
            harness.event("accepted", identifier=harness.ack(chunk))
        self.assertEqual(harness.event("complete")["generation"], rewind["generation"])
        self.assertEqual(backend.calls, list(range(1, final_window + 2)))
        self.assertEqual(harness.close_clean()["outstanding_slots"], 0)

    def _check_eof_and_tail_seek(self, *, finishes_while_idle):
        entered, release = threading.Event(), threading.Event()

        class Backend:
            def __init__(self):
                self.calls = 0
                self.closed = False

            def start(self):
                return ready("vulkan", 2)

            def infer(self, samples, request_id):
                self.calls += 1
                if self.calls == 1:
                    entered.set()
                    if not release.wait(4):
                        raise TimeoutError("test did not release obsolete inference")
                return np.repeat(samples[None], len(STEMS), axis=0), {"elapsed_ms": 1.0}

            def close(self):
                self.closed = True

            def abort(self):
                release.set()

        backend = Backend()

        def worker_factory(*args, **kwargs):
            kwargs["_backend_factory"] = lambda *_: backend
            return StemWorker(*args, **kwargs)

        frames = 64
        harness = Harness(self, frames, worker_factory=worker_factory).start()
        self.addCleanup(release.set)
        harness.event("ready")
        harness.event("accepted", identifier=harness.send("load", frame=0))
        harness.event("runtime")
        self.assertTrue(entered.wait(2))
        eof = harness.event("accepted", identifier=harness.send("seek", frame=frames))
        complete = harness.event("complete", timeout=0.75)
        self.assertEqual((complete["generation"], complete["frame_start"]), (eof["generation"], frames))
        self.assertEqual(backend.calls, 1)
        self.assertFalse(any(harness.directory.glob("slot*.f32")))

        if finishes_while_idle:
            release.set()
            worker, = harness.workers
            with worker._condition:
                self.assertTrue(worker._condition.wait_for(
                    lambda: worker.statistics()["discarded_count"] == 1, timeout=3),
                    "The obsolete native request did not finish while at EOF")

        tail = harness.event("accepted", identifier=harness.send("seek", frame=frames - 1))
        release.set()
        chunk = harness.event("chunk")
        self.assertEqual((chunk["generation"], chunk["frame_start"], chunk["frames"]),
                         (tail["generation"], frames - 1, 1))
        samples = np.fromfile(harness.directory / chunk["file"], dtype="<f4").reshape(4, 1, 2)
        np.testing.assert_allclose(samples, np.broadcast_to(harness.audio[-1:], samples.shape), atol=2e-7)
        self.assertEqual(chunk["request_id"], 1)
        self.assertEqual(backend.calls, 1)
        self.assertEqual(chunk.get("inference_reused", False), finishes_while_idle)
        harness.event("accepted", identifier=harness.ack(chunk))
        self.assertEqual(harness.event("complete")["generation"], tail["generation"])
        if finishes_while_idle:
            harness.event("accepted", identifier=harness.send("cancel"))
            restarted = harness.event("accepted", identifier=harness.send("seek", frame=frames - 1))
            chunk = harness.event("chunk")
            self.assertEqual((chunk["generation"], chunk["request_id"], chunk["frame_start"]),
                             (restarted["generation"], 2, frames - 1))
            self.assertNotIn("inference_reused", chunk)
            self.assertEqual(backend.calls, 2)
            harness.event("accepted", identifier=harness.ack(chunk))
            self.assertEqual(harness.event("complete")["generation"], restarted["generation"])
        self.assertEqual(harness.close_clean()["outstanding_slots"], 0)
        self.assertTrue(backend.closed)

    def test_invalid_current_worker_payloads_never_publish(self):
        def change(kind, key, value):
            return lambda event: event.__setitem__(key, value) if event.get("event") == kind else None
        faults = [change("chunk", key, value) for key, value in (
            ("generation", 999),
            ("source_id", "0" * 64), ("model_id", "0" * 64), ("frame_start", 1),
            ("window_start_frame", 1), ("frames", 16), ("channels", True),
            ("stems", tuple(reversed(STEMS))), ("source_frames", 99),
            ("samples", np.ones((4, 17, 2), dtype=np.float64)),
            ("samples", np.full((4, 17, 2), np.inf, dtype=np.float32)))]
        faults += [change("source_ready", "std", float("nan")),
                   change("runtime_ready", "model_id", "0" * 64)]
        for fault in faults:
            with self.subTest(fault=fault):
                harness = Harness(self, configure=lambda worker: setattr(worker, "mutate", fault)).start()
                harness.event("ready")
                harness.event("accepted", identifier=harness.send("load", frame=0))
                harness.finish(error=True)
                self.assertFalse(any(event.get("event") == "chunk" for event in harness.remaining()))
                self.assertFalse(any(harness.directory.glob("slot*.f32")))
                self.assertTrue(harness.workers[0].closed)

    def test_malformed_json_and_command_values_fail_closed(self):
        commands = [b"[]\n", b"{\"v\":1,\"v\":1,\"id\":1,\"command\":\"close\"}\n",
            b'{"v":1,"id":1,"command":"load","frame":NaN}\n',
            b'{"v":1,"id":true,"command":"close"}\n',
            b'{"v":1,"id":1,"command":"load","frame":true}\n',
            b'{"v":1,"id":1,"command":"load","frame":1.5}\n',
            b'{"v":1,"id":1,"command":"load","frame":-1}\n',
            b'{"v":1,"id":1,"command":"load","frame":18}\n',
            b'{"v":2,"id":1,"command":"close"}\n',
            b'{"v":1,"id":9007199254740992,"command":"close"}\n',
            b'{"v":1,"id":1,"command":"load","frame":0,"path":"/forbidden"}\n',
            b'{"v":1,"id":1,"command":"seek","frame":0}\n',
            b"\xff\n", b"x" * 4097 + b"\n"]
        for wire in commands:
            with self.subTest(wire=wire[:100]):
                harness = Harness(self).start()
                harness.event("ready")
                harness.raw(wire)
                harness.finish(error=True)
                self.assertFalse(any(harness.directory.glob("slot*.f32")))
                self.assertTrue(harness.workers[0].closed)

    def test_partial_eof_duplicate_ids_and_command_flood_are_bounded_failures(self):
        for mode in ("partial", "duplicate", "flood"):
            with self.subTest(mode=mode):
                harness = Harness(self, configure=lambda worker: worker.allow_data.clear()).start()
                harness.event("ready")
                if mode == "partial":
                    harness.raw(b'{"v":1')
                    os.close(harness.input_write)
                    harness.input_write = -1
                elif mode == "duplicate":
                    harness.event("accepted", identifier=harness.send("load", frame=0))
                    harness.raw(b'{"v":1,"id":1,"command":"close"}\n')
                else:
                    harness.raw(b"".join((json.dumps({"v": 1, "id": index, "command": "cancel"}) + "\n").encode()
                                         for index in range(1, 20)))
                harness.finish(error=True)
                self.assertTrue(harness.workers[0].closed)
                self.assertFalse(any(harness.directory.glob("slot*.f32")))

    def test_input_eof_stop_event_and_broken_output_close_the_worker(self):
        for reason in ("eof", "signal", "pipe"):
            with self.subTest(reason=reason):
                harness = Harness(self, configure=lambda worker: worker.allow_data.clear()).start()
                harness.event("ready")
                if reason == "pipe":
                    os.close(harness.output_read)
                    harness.output_read = -1
                    harness.send("load", frame=0)
                    harness.finish(error=True)
                else:
                    if reason == "eof":
                        os.close(harness.input_write)
                        harness.input_write = -1
                    else:
                        harness.stop.set()
                    closed = harness.event("closed")
                    self.assertEqual(closed["reason"], reason)
                    self.assertTrue(closed["worker_closed"])
                    harness.finish()
                self.assertTrue(harness.workers[0].closed)

    def test_blocked_output_still_handles_stop_and_bounds_final_drain(self):
        harness = Harness(self, prefill_output=True).start()
        self.assertTrue(harness.factory_created.wait(5), "Blocked-output fixture did not complete preflight")
        harness.stop.set()
        self.assertIsInstance(harness.finish(error=True, timeout=5), TimeoutError)
        self.assertTrue(harness.workers[0].closed)
        self.assertFalse(any(harness.directory.glob("slot*.f32")))

    def test_slow_reader_control_pressure_hits_bounded_output_queue(self):
        harness = Harness(self).start()
        harness.event("ready")
        worker = harness.workers[0]
        sent = 0
        deadline = time.monotonic() + 8
        # At most four unprocessed commands are submitted at once. Thus any
        # overload comes from retained replies, not the input's eight-line cap.
        while harness.thread.is_alive() and sent < 2000:
            commands = [{"v": 1, "id": sent + index + 1, "command": "cancel"} for index in range(4)]
            harness.raw(b"".join((json.dumps(command) + "\n").encode() for command in commands))
            sent += 4
            while len(worker.controls) < sent and harness.thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.001)
            self.assertLess(time.monotonic(), deadline, "Output pressure did not produce bounded failure")
        error = harness.finish(error=True)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("output backpressure", str(error))
        self.assertLess(sent, 2000)
        self.assertTrue(worker.closed)
        self.assertEqual(worker.load_calls, 0)
        self.assertFalse(any(harness.directory.glob("slot*.f32")))

    def test_replay_storage_requires_the_full_service_reservation(self):
        initial = service.ServiceLimits()
        base = service.reservation_bytes(17 * 8, initial.max_diagnostic_bytes)
        too_small = Harness(self, limits=replace(initial, max_job_bytes=base + service.REPLAY_DISK_BYTES - 1),
                            replay=True).start()
        too_small.finish(error=True)
        self.assertEqual(too_small.workers, [])
        self.assertFalse(too_small.directory.exists())

        limit = replace(initial, max_job_bytes=base + service.REPLAY_DISK_BYTES)
        admitted = Harness(self, limits=limit, replay=True).start()
        self.assertEqual(admitted.event("ready")["reservation_bytes"], limit.max_job_bytes)
        self.assertEqual(admitted.workers[0].options["_replay_directory"], admitted.directory)
        admitted.close_clean()

    def test_owned_paths_and_reservations_reject_before_worker(self):
        for mode in ("source-symlink", "source-fifo", "model-symlink", "runtime-symlink", "directory", "lock-symlink",
                     "budget", "input-limit"):
            with self.subTest(mode=mode):
                limits = replace(service.ServiceLimits(), **({"max_job_bytes": 1} if mode == "budget" else {"max_input_bytes": 8})) if mode in ("budget", "input-limit") else None
                harness = Harness(self, limits=limits)
                sentinel = harness.root / "sentinel"
                sentinel.write_bytes(b"preserve")
                if mode.endswith("symlink") and mode != "lock-symlink":
                    path = {"source-symlink": harness.source, "model-symlink": harness.model,
                            "runtime-symlink": harness.runtime}[mode]
                    path.unlink(); path.symlink_to(sentinel)
                elif mode == "source-fifo":
                    harness.source.unlink(); os.mkfifo(harness.source)
                elif mode == "directory":
                    harness.directory.mkdir(mode=0o700)
                    (harness.directory / "keep").write_bytes(b"keep")
                elif mode == "lock-symlink":
                    (harness.root / ".service.service.lock").symlink_to(sentinel)
                harness.start().finish(error=True)
                self.assertEqual(harness.workers, [])
                if sentinel.exists():
                    self.assertEqual(sentinel.read_bytes(), b"preserve")

    def test_fixed_slot_collision_and_source_change_never_publish(self):
        for mode in ("slot", "source", "model", "runtime"):
            with self.subTest(mode=mode):
                harness = Harness(self).start()
                harness.event("ready")
                if mode == "slot":
                    target = harness.root / "keep"
                    target.write_bytes(b"caller data")
                    (harness.directory / "slot0.f32").symlink_to(target)
                else:
                    path = {"source": harness.source, "model": harness.model, "runtime": harness.runtime}[mode]
                    with path.open("r+b") as stream:
                        stream.write(np.array([123.0], dtype="<f4").tobytes())
                harness.send("load", frame=0)
                harness.finish(error=True)
                if mode == "slot":
                    self.assertEqual(target.read_bytes(), b"caller data")
                    self.assertTrue((harness.directory / "slot0.f32").is_symlink())
                else:
                    self.assertFalse(any(harness.directory.glob("slot*.f32")))

    def test_invalid_limits_are_rejected_before_worker(self):
        for changes in ({"max_seconds": float("nan")}, {"max_seconds": 7201},
                        {"request_timeout": 31}, {"max_diagnostic_bytes": True},
                        {"max_input_bytes": 256 * 1024**2 + 1}, {"max_job_bytes": 0}):
            with self.subTest(changes=changes):
                harness = Harness(self, limits=replace(service.ServiceLimits(), **changes)).start()
                harness.finish(error=True)
                self.assertEqual(harness.workers, [])
                self.assertFalse(harness.directory.exists())

    def test_constructor_failure_with_native_entry_preserves_unproven_owner(self):
        holder = {}
        def construct(worker):
            directory = holder["harness"].directory / "native"
            directory.mkdir()
            (directory / "runtime.stderr").write_bytes(b"partial native owner")
            raise RuntimeError("fake constructor failed")
        harness = Harness(self, configure=construct)
        holder["harness"] = harness
        harness.start()
        error = harness.finish(error=True)
        self.assertEqual(str(error), "fake constructor failed")
        self.assertIn("retain", " ".join(getattr(error, "__notes__", ())).lower())
        self.assertTrue((harness.directory / "native" / "runtime.stderr").exists())
        self.assertTrue(harness.source.exists())
        self.assertEqual(harness.workers[0].close_calls, 0)
        self.assertFalse(any(event.get("event") == "closed" for event in harness.remaining()))


class ServiceNativeLifecycleTest(unittest.TestCase):
    def test_cli_signal_reaps_fake_native_in_inherited_process_group(self):
        self.assert_cli_signal_reaps_native(block_request=False)

    def test_cli_signal_aborts_inflight_native_without_publishing_partial_stems(self):
        self.assert_cli_signal_reaps_native(block_request=True)

    def test_cli_reports_native_exit_error_during_idle_shutdown(self):
        self.assert_cli_signal_reaps_native(block_request=False, quit_exit=42)

    def test_cli_keeps_close_shape_for_callers_without_native_shutdown_capability(self):
        self.assert_cli_signal_reaps_native(block_request=False, report_shutdown=False)

    def assert_cli_signal_reaps_native(self, *, block_request, quit_exit=0, report_shutdown=True):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, model, runtime = (root / name for name in ("input.f32", "model", "runtime.py"))
            write_source(source, 17)
            model.write_bytes(b"bounded fake model")
            runtime.write_text("#!" + sys.executable + "\nBLOCK_REQUEST = " + repr(block_request)
                               + "\nQUIT_EXIT = " + repr(quit_exit) + "\n" + r'''import argparse, json, os, pathlib, signal, sys, time
import numpy as np
p = argparse.ArgumentParser()
p.add_argument('--model'); p.add_argument('--backend'); p.add_argument('--threads', type=int)
a = p.parse_args()
if BLOCK_REQUEST:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
start_ticks = pathlib.Path('/proc/self/stat').read_text().split(') ',1)[1].split()[19]
pathlib.Path(__file__).with_suffix('.pid').write_text(json.dumps({'pid':os.getpid(),'start_ticks':start_ticks}))
print(json.dumps({'event':'ready','sample_rate':44100,'channels':2,'segment_frames':343980,
    'stems':['drums','bass','other','vocals'],'backend':a.backend,'threads':a.threads,
    'revision':'a'*40,'weight_storage':'f32','fence_wait_mode':'blocking','pid':os.getpid()}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if request == {'command': 'quit'}:
        sys.exit(QUIT_EXIT)
    if BLOCK_REQUEST:
        pathlib.Path(__file__).with_suffix('.request').write_text(str(request['id']))
        while True:
            time.sleep(1)
    samples = np.fromfile(request['input'], dtype='<f4').reshape(343980,2)
    np.stack([samples * np.float32(index + 1) for index in range(4)]).astype('<f4').tofile(request['output'])
    print(json.dumps({'event':'result','id':request['id'],'frames':343980,'stems':4}), flush=True)
''')
            runtime.chmod(0o700)
            environment = os.environ.copy()
            environment['PYTHONDONTWRITEBYTECODE'] = '1'
            if report_shutdown:
                environment['CONFLUX_STEM_NATIVE_SHUTDOWN'] = '1'
            else:
                environment.pop('CONFLUX_STEM_NATIVE_SHUTDOWN', None)
            child = subprocess.Popen([sys.executable, '-B', str(Path(service.__file__)), '--input', str(source),
                '--directory', str(root / 'service'), '--runtime', str(runtime), '--model', str(model),
                '--backend', 'cpu', '--threads', '2', '--max-seconds', '15'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True, bufsize=0, env=environment)
            native_pid = None
            buffer = bytearray()
            events = []
            def event(kind):
                deadline = time.monotonic() + 8
                while True:
                    for index, value in enumerate(events):
                        if value.get('event') == kind:
                            return events.pop(index)
                    while b'\n' in buffer:
                        line, _, rest = buffer.partition(b'\n')
                        buffer[:] = rest
                        self.assertLessEqual(len(line) + 1, 16384)
                        events.append(json.loads(line))
                    if any(value.get('event') == kind for value in events):
                        continue
                    self.assertLess(time.monotonic(), deadline, 'Fake-native service did not make bounded progress')
                    readable, _, _ = select.select([child.stdout], [], [], 0.05)
                    if readable:
                        data = os.read(child.stdout.fileno(), 8192)
                        self.assertTrue(data, f'Service exited before {kind}')
                        buffer.extend(data)
            try:
                event('ready')
                wire = b'{"v":1,"id":1,"command":"load","frame":0}\n'
                self.assertEqual(child.stdin.write(wire), len(wire))
                event('accepted')
                event('runtime')
                chunk = None
                if block_request:
                    # The marker is emitted only after consuming the request;
                    # a ready message alone does not prove active inference.
                    until = time.monotonic() + 4
                    while not runtime.with_suffix('.request').exists():
                        self.assertIsNone(child.poll())
                        self.assertLess(time.monotonic(), until, 'Native did not consume the request')
                        time.sleep(.01)
                else:
                    chunk = event('chunk')
                    self.assertEqual(chunk['frames'], 17)
                native_pid = int(json.loads(runtime.with_suffix('.pid').read_text())['pid'])
                self.assertEqual(os.getpgid(native_pid), child.pid,
                                 'Service/native runtime escaped the caller-owned process group')
                os.kill(child.pid, signal.SIGTERM)
                closed = event('closed')
                self.assertEqual(closed['reason'], 'signal')
                self.assertTrue(closed['worker_closed'])
                if report_shutdown:
                    expected = ({'signal': signal.SIGKILL, 'kill_requested': True} if block_request else
                                {'exit_code': quit_exit, 'kill_requested': False})
                    self.assertEqual(closed['native_shutdown'], expected)
                else:
                    self.assertNotIn('native_shutdown', closed)
                self.assertEqual(closed['outstanding_slots'], 0 if block_request else 1)
                self.assertEqual(child.wait(timeout=5), 130)
                with self.assertRaises(ProcessLookupError):
                    os.kill(native_pid, 0)
                self.assertFalse((root / 'service' / 'native').exists())
                if block_request:
                    self.assertFalse(list((root/'service').glob('slot*.f32')),
                                     'An unfinished native request must not publish partial stems')
                    self.assertFalse(any(value.get('event') == 'chunk' for value in events))
                else:
                    self.assertTrue((root / 'service' / chunk['file']).is_file(),
                                    'Close must not silently ACK a caller-held immutable slot')
                self.assertLessEqual(len(child.stderr.read(65537)), 65536)
            finally:
                # Give the real supervisor its normal bounded close/reap path
                # even when an earlier protocol or process-group assertion fails.
                if child.poll() is None:
                    try:
                        child.terminate()
                    except ProcessLookupError:
                        pass
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                # A regression may place the fake native outside that group.
                # Its own fixture marker binds the fallback to this PID's start
                # identity; never kill a later process which reused its number.
                try:
                    marker = json.loads(runtime.with_suffix('.pid').read_text())
                    pid = int(marker['pid'])
                    current = Path(f'/proc/{pid}/stat').read_text().split(') ', 1)[1].split()[19]
                    if pid > 1 and current == marker['start_ticks']:
                        os.kill(pid, signal.SIGKILL)
                except (OSError, ValueError, KeyError, IndexError):
                    pass
                # Test owns this new session, including after its leader exits.
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=5)
                for stream in (child.stdin, child.stdout, child.stderr):
                    stream.close()

    def test_cleanup_failure_retains_native_and_original_protocol_error(self):
        def configure(worker):
            def fail_close():
                native = worker.service_directory / "native"
                native.mkdir(exist_ok=True)
                (native / "runtime.stderr").write_bytes(b"unproven fake native cleanup")
                raise TimeoutError("fake native wait failed")
            worker.on_close = fail_close
        harness = Harness(self, configure=configure).start()
        harness.event("ready")
        harness.workers[0].service_directory = harness.directory
        harness.raw(b'{"v":1,"id":1,"command":"forbidden"}\n')
        error = harness.finish(error=True)
        self.assertNotIsInstance(error, TimeoutError)
        self.assertIn("retain", " ".join(getattr(error, "__notes__", ())).lower())
        self.assertTrue((harness.directory / "native" / "runtime.stderr").exists())
        self.assertTrue(harness.source.exists())
        self.assertFalse(any(event.get("event") == "closed" for event in harness.remaining()))


class PhaseObservationAnalysisTest(unittest.TestCase):
    def summary(self, phases, terminal_records=(), *, hour_request=None, mode="live-stems-hour",
                preroll=False, first_frame=0, previous=None):
        from tools.experiments.run_manual_playback_soak import summarize_live_observations

        setup = {"input_frames": first_frame + 17, "output_frames": 19, "factory_entry_ns": 1,
                 "input_captured_ns": 2, "count_complete_ns": 3, "factory_committed_ns": 4}
        native = {"setup": setup, "controls": [], "load_issued_ns": 5, "first_advance_observed_ns": 7,
                  "observation_counters": {"producer_finished": True, "dropped": 0, "invalid_clock_reads": 0,
                                           "retained": 4, "attempted": 4}}
        rows = [{"type": "setup", "context": setup}]
        kinds = [2, 3, 4]
        start = first_frame
        if previous is not None:
            start -= HOP
            kinds.append(5)
        if hour_request is not None:
            native["mode"] = mode
            kinds.append(11)
        kinds.append(5)
        for ordinal, kind in enumerate(kinds, 1):
            row = {"type": "record", "kind": kind, "ordinal": ordinal, "observed_ns": ordinal * 100,
                   "epoch": 11, "generation": 1, "command_id": 7, "input_first": start, "input_frames": 0,
                   "output_first": 0, "output_frames": 0, "telemetry_dropped_present": False}
            if kind == 11:
                row.update(request_id=hour_request, input_first=0 if preroll else first_frame,
                           worker_preroll=preroll, worker_started_seconds=1000.)
            if kind == 5:
                final = ordinal == len(kinds)
                row.update(input_first=first_frame if final else start, input_frames=17 if final else HOP,
                           final=final, lease_sequence=2 if final and previous is not None else 1,
                           request_id=42 if final else 41, validated_ns=ordinal * 100 + 50,
                           worker_ready_seconds=1000.25, service_published_seconds=1000.375,
                           hop_service_present=True, hop_service_ms=125.0 if final else 1.,
                           **(phases if final else previous))
            rows.append(row)
        for fields in terminal_records:
            ordinal = len(rows)
            rows.append({"type": "record", "kind": 10, "ordinal": ordinal, "observed_ns": ordinal * 100,
                         "epoch": 11, "generation": 1, "input_first": setup["input_frames"],
                         "telemetry_dropped_present": True, "telemetry_dropped": 0, **fields})
        native["observation_counters"].update(attempted=len(rows) - 1, retained=len(rows) - 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            return summarize_live_observations(path, native)

    def test_phase_analysis_preserves_chunk_binding_and_independent_presence(self):
        fields = WORKER_PHASES + tuple("native_" + key for key in NATIVE_PHASES)
        for selection in ("all", "alternating", "zero", "omitted"):
            with self.subTest(selection=selection):
                phases = {key: 0.0 if selection == "zero" else index * .125 for index, key in enumerate(fields)
                          if selection in ("all", "zero") or (selection == "alternating" and index % 2 == 0)}
                result = self.summary(phases)
                self.assertEqual(result["chunk_phases"]["hops"], [{"epoch": 11, "generation": 1,
                    "request_id": 42, "lease_sequence": 1, "input_first": 0, "input_frames": 17,
                    "hop_service_ms": 125.0, **phases}])
                for key in fields:
                    self.assertEqual(result["chunk_phases"]["fields"][key], {
                        "count": int(key in phases), "maximum_ms": phases.get(key),
                        "nearest_rank_p99_ms": phases.get(key), "present_for_all_chunks": key in phases})
                self.assertEqual(result["service_hops"]["strict_target_ms"], 4095)
                self.assertEqual(result["service_hops"]["nearest_rank_p99_ms"], 125.0)

    def test_converter_completion_retains_exact_timestamp_for_hour_workloads(self):
        completion = (
            {"kind": 8, "input_frames": 0},
            {"kind": 9, "input_frames": 0, "output_first": 19, "output_frames": 0,
             "telemetry_dropped_present": False},
            {},
        )
        for mode in ("live-stems-hour", "live-stems-hour-screen", "live-stems"):
            with self.subTest(mode=mode):
                result = self.summary({}, completion, hour_request=42, mode=mode)
                epoch = result["epochs"][11]
                self.assertTrue(epoch["converter_complete"])
                self.assertTrue(result["service_hops"]["complete"])
                if mode == "live-stems":
                    self.assertNotIn("converter_complete_ns", epoch)
                else:
                    self.assertEqual(epoch["converter_complete_ns"], 700)

    def test_hour_hop_attaches_only_its_matching_native_start(self):
        matching = self.summary({}, hour_request=42)["chunk_phases"]["hops"][0]
        self.assertEqual(matching["matching_worker_start_ns"], 400)
        self.assertEqual(matching["validated_ns"], 550)

        other = self.summary({}, hour_request=43)["chunk_phases"]["hops"][0]
        self.assertEqual(other["validated_ns"], 550)
        self.assertNotIn("matching_worker_start_ns", other)

    def test_cached_hop_contributes_to_delivery_only(self):
        result = self.summary({"inference_reused": True, "overlap_ms": .25}, ({},))
        self.assertTrue(result["service_hops"]["complete"])
        self.assertEqual(result["service_hops"]["count"], 1)
        self.assertEqual(result["inferred_service_hops"]["count"], 0)
        self.assertIs(result["chunk_phases"]["hops"][0]["inference_reused"], True)
        with self.assertRaisesRegex(RuntimeError, "Invalid cached stem timing"):
            self.summary({"inference_reused": True, "overlap_ms": .25, "request_ms": 0.})

    def test_cached_target_uses_matching_preroll_for_inference_timing(self):
        for first_frame, preroll, matched in ((HOP + 1, True, True),
                                              (HOP + OVERLAP, True, False),
                                              (2 * HOP + 1, True, False),
                                              (HOP + 1, False, False)):
            with self.subTest(first_frame=first_frame, preroll=preroll):
                # A non-preroll validation record has to start on the model grid.
                options = ({"hour_request": 43, "preroll": True} if preroll else {})
                result = self.summary({"inference_reused": True, "overlap_ms": .25}, ({},),
                                      first_frame=first_frame, **options)
                self.assertTrue(result["service_hops"]["complete"])
                self.assertEqual(result["inferred_service_hops"]["count"], 0)
                self.assertEqual(result["inference_dependent_service_hops"]["count"], int(matched))
                hop = result["chunk_phases"]["hops"][0]
                self.assertEqual(hop.get("matching_preroll_request_id"), 43 if matched else None)

    def test_replay_gap_counts_only_the_hop_waiting_for_overlap(self):
        cached = {"inference_reused": True, "overlap_ms": .25}
        rebuilt = cached | {"preroll_request_id": 43}
        for phases, starts, expected in ((rebuilt, {}, 1), (cached, {"hour_request": 43, "preroll": True}, 1),
                                          (cached, {}, 0)):
            with self.subTest(phases=phases, starts=starts):
                result = self.summary(phases, ({},), first_frame=HOP, previous=cached, **starts)
                self.assertEqual(result["service_hops"]["count"], 2)
                self.assertEqual(result["inferred_service_hops"]["count"], 0)
                dependent = result["inference_dependent_service_hops"]
                self.assertEqual(dependent["count"], expected)
                if expected:
                    self.assertEqual(dependent["nearest_rank_p99_ms"], 125.)
                    self.assertEqual(result["chunk_phases"]["hops"][1]["matching_preroll_request_id"], 43)
        with self.assertRaisesRegex(RuntimeError, "Invalid cached stem preroll request"):
            self.summary(rebuilt, first_frame=HOP, previous={})

    def test_cached_target_binds_predecessor_without_current_generation_start(self):
        cached = {"inference_reused": True, "overlap_ms": .25, "preroll_request_id": 43}
        accepted = self.summary(cached, ({},), first_frame=HOP + 17)
        self.assertTrue(accepted["service_hops"]["complete"])
        self.assertEqual(accepted["inferred_service_hops"]["count"], 0)
        self.assertEqual(accepted["inference_dependent_service_hops"]["count"], 1)
        self.assertEqual(accepted["chunk_phases"]["hops"][0]["matching_preroll_request_id"], 43)

        for frame, overrides in (
                (17, {}), (HOP + OVERLAP, {}), (HOP + 17, {"preroll_request_id": 42}),
                (HOP + 17, {"preroll_request_id": True}), (HOP + 17, {"preroll_request_id": 0})):
            with self.subTest(frame=frame, overrides=overrides):
                with self.assertRaisesRegex(RuntimeError, "Invalid cached stem preroll request"):
                    self.summary(cached | overrides, ({},), first_frame=frame)

    def test_service_metrics_require_terminal_loss_evidence(self):
        for label, terminal_records, complete in (
            ("missing close", (), False),
            ("no loss count on close", ({"telemetry_dropped_present": False},), False),
            ("zero loss on close", ({},), True),
            ("loss on close", ({"telemetry_dropped": 1},), False),
        ):
            with self.subTest(label=label):
                result = self.summary({}, terminal_records)
                self.assertEqual(result["service_metrics_complete"], complete)
                self.assertEqual(result["service_hops"]["complete"], complete)
                self.assertEqual(result["service_hops"]["nearest_rank_p99_ms"], 125.0)

    def test_service_close_rejects_invalid_loss_and_trailing_observations(self):
        for value in (True, -1, "0", None):
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "Invalid service telemetry loss"):
                self.summary({}, ({"telemetry_dropped": value},))
        for trailing in ({}, {"kind": 1, "telemetry_dropped_present": False}):
            with self.subTest(trailing=trailing), self.assertRaisesRegex(RuntimeError, "after stem service close"):
                self.summary({}, ({}, trailing))

    def test_native_shutdown_preserves_clean_error_and_signal_results(self):
        self.assertIsNone(self.summary({}, ({},))["native_shutdown"])
        for shutdown in ({"exit_code": 0, "kill_requested": False},
                         {"exit_code": 42, "kill_requested": False},
                         {"signal": 9, "kill_requested": True}):
            with self.subTest(shutdown=shutdown):
                result = self.summary({}, ({"native_shutdown": shutdown},))
                self.assertEqual(result["native_shutdown"], shutdown)
                self.assertTrue(result["service_metrics_complete"])
        for invalid in ({"signal": 0, "kill_requested": True},
                        {"signal": 9, "exit_code": 0, "kill_requested": False},
                        {"exit_code": 0, "kill_requested": 1}):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(RuntimeError, "native shutdown"):
                self.summary({}, ({"native_shutdown": invalid},))
        with self.assertRaisesRegex(RuntimeError, "Invalid native shutdown observation"):
            self.summary({"native_shutdown": {"signal": 9, "kill_requested": True}})

    def test_phase_analysis_rejects_invalid_optional_scalars(self):
        for value in (None, True, "1", float("nan"), float("inf"), -float("inf"), -.125):
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "Invalid optional phase timing"):
                self.summary({"native_graph_compute_ms": value})


if __name__ == "__main__":
    unittest.main()
