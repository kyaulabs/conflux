#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Experimental M0 supervisor; never call from the audio callback.

One background thread streams stereo 44.1 kHz PCM16 WAV or raw F32LE input to one
persistent native separator. Cancellation invalidates work immediately. A same-source
seek can use an active request for the exact input window. Timeout/close can terminate the child. Output
is bounded, source-major float32 [stem, frame, channel]. NumPy is required only
for this isolated experiment, not the application build.
"""

from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, nullcontext, suppress
from dataclasses import dataclass, replace
import hashlib
import json
import math
import mmap
import os
from pathlib import Path
import selectors
import stat
import subprocess
import sys
import tempfile
import threading
import time
import wave

import numpy as np


RATE = 44100
CHANNELS = 2
WINDOW = 343980
HOP = 257985
OVERLAP = WINDOW - HOP
STEMS = ("drums", "bass", "other", "vocals")
# Keep full windows for EOF replays and deeper mid-track rewinds.
_SEEK_CACHE_WINDOWS = 11
# Keep weighted overlap tails for five evicted windows so a deeper rewind
# can reuse its preroll without keeping additional full model results.
_SEEK_CACHE_OVERLAPS = 5
_WEIGHT = np.concatenate((np.arange(1, WINDOW // 2 + 1, dtype=np.float32),
                          np.arange(WINDOW - WINDOW // 2, 0, -1, dtype=np.float32)))
_WEIGHT /= _WEIGHT.max()
# Match interleaved stereo so each stem uses contiguous multiply and divide
# loops without broadcasting a single weight across each pair of samples.
_WEIGHT = _WEIGHT.repeat(CHANNELS).reshape(WINDOW, CHANNELS)


def _weight_window(output):
    # The tail can outlive the body in the seek cache without pinning its array.
    return (output[:, :HOP] * _WEIGHT[:HOP],
            output[:, HOP:] * _WEIGHT[HOP:])


def _first_contributing_window(frame):
    window, offset = divmod(frame, HOP)
    # The previous window contributes to the first OVERLAP frames of this hop.
    return window - 1 if window and offset < OVERLAP else window


def _window_contributes_to_seek(window, frame):
    return _first_contributing_window(frame) <= window <= frame // HOP


def bundled_openvino_runtime(runtime, backend):
    if backend == "cpu" and runtime is not None:
        path = Path(runtime).resolve()
        if (path.parent == Path(__file__).resolve().parent
                and path.name in ("openvino_runtime.py", "conflux-stem-runtime-openvino")):
            return path
    return None


class _InferenceCancelled(Exception):
    """An obsolete request was cancelled by the same native process."""


class NativeRuntime:
    """Bounded JSONL/raw-file bridge to tools/runtime/htdemucs_segment.cpp."""

    def __init__(self, runtime, model, backend, threads, timeout, *, passive_openmp=True,
                 spool_directory=None, max_stderr_bytes=None, cooperative_cancel=False):
        if (max_stderr_bytes is not None and (type(max_stderr_bytes) is not int
                or not 0 < max_stderr_bytes <= 65536)):
            raise ValueError("invalid native diagnostic byte limit")
        self._fixed_spool = spool_directory is not None
        self._process_reaped = False
        self._kill_requested = False
        self._closed = False
        self._close_failed = False
        self._idle = False
        self._cancel_fd = None
        self._cancel_sent = None
        self.max_stderr_bytes = max_stderr_bytes
        self._stderr_tail = bytearray()
        self.timeout = timeout
        self._cleanup = ExitStack()
        try:
            if spool_directory is None:
                self.directory = tempfile.TemporaryDirectory(prefix="conflux-stem-worker-")
                self._cleanup.callback(self.directory.cleanup)
                self.root = Path(self.directory.name)
            else:
                self.root = Path(spool_directory)
                self.root.mkdir(mode=0o700)
                self._cleanup.callback(self._remove_spool)
            self.stderr = self._cleanup.enter_context((self.root / "runtime.stderr").open("wb"))
            environment = os.environ.copy()
            environment.pop("CONFLUX_OPENVINO_CANCEL_FD", None)
            if backend == "vulkan" and passive_openmp:
                # CPU workers should sleep while the integrated GPU runs. Keep this
                # policy local to the separator; CPU inference inherits the caller.
                environment.update(OMP_WAIT_POLICY="PASSIVE", GOMP_SPINCOUNT="0")
            self.process_environment = {key: environment[key] for key in
                                        ("OMP_WAIT_POLICY", "GOMP_SPINCOUNT") if key in environment}
            command = [str(runtime), "--model", str(model), "--backend", backend,
                       "--threads", str(threads)]
            with ExitStack() as launch:
                inherited = ()
                if bundled_openvino_runtime(runtime, backend) is not None:
                    # The bundled script needs the same Python environment as its supervisor.
                    command = [sys.executable, "-B", *command]
                    if cooperative_cancel:
                        reader, self._cancel_fd = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
                        launch.callback(os.close, reader)
                        self._cleanup.callback(os.close, self._cancel_fd)
                        environment["CONFLUX_OPENVINO_CANCEL_FD"] = str(reader)
                        inherited = (reader,)
                self.process = subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=self.stderr if max_stderr_bytes is None else subprocess.PIPE,
                    bufsize=0, env=environment, pass_fds=inherited)
            if max_stderr_bytes is not None:
                self._cleanup.callback(self.process.stderr.close)
            self._cleanup.callback(self.process.stdout.close)
            self._cleanup.callback(self.process.stdin.close)
            self._cleanup.callback(self._flush_diagnostics)
            self._cleanup.callback(self._close_process)
            self.selector = selectors.DefaultSelector()
            self._cleanup.callback(self.selector.close)
            self.selector.register(self.process.stdout, selectors.EVENT_READ)
            if max_stderr_bytes is not None:
                self.selector.register(self.process.stderr, selectors.EVENT_READ)
            self.buffer = bytearray()
            # Run before closing the selector. The earlier cleanup callbacks
            # still own termination and reaping if this step fails.
            self._cleanup.callback(self._quit_idle)
        except BaseException:
            # Cleanup failures must not replace the original startup error.
            with suppress(Exception):
                self._cleanup.close()
            raise

    def _remove_spool(self):
        if hasattr(self, "process") and not self._process_reaped:
            return  # A failed wait must leave caller-owned native files intact.
        for name in ("input.f32", "output.f32", "runtime.stderr"):
            (self.root / name).unlink(missing_ok=True)
        self.root.rmdir()

    def _retain_stderr(self, data):
        self._stderr_tail.extend(data)
        del self._stderr_tail[:-self.max_stderr_bytes]

    def _flush_diagnostics(self):
        if self.max_stderr_bytes is not None and not self.stderr.closed:
            self.stderr.seek(0)
            self.stderr.write(self._stderr_tail)
            self.stderr.truncate()
            self.stderr.flush()

    def _receive_bounded(self):
        deadline = time.monotonic() + self.timeout
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.abort()
                self._flush_diagnostics()
                raise TimeoutError("native stem request timed out; child terminated")
            ready = self.selector.select(remaining)
            output_closed = False
            # One fixed read per pipe/event: stderr cannot starve stdout or reset
            # the absolute request deadline, even when the child floods stderr.
            for key, _ in ready:
                if time.monotonic() >= deadline:
                    break
                data = os.read(key.fileobj.fileno(), 4096)
                if key.fileobj is self.process.stderr:
                    if data:
                        self._retain_stderr(data)
                    else:
                        self.selector.unregister(key.fileobj)
                elif not data:
                    output_closed = True
                else:
                    self.buffer.extend(data)
                    if len(self.buffer) > 65536:
                        raise RuntimeError("native stem protocol line exceeds limit")
            if output_closed:
                # The same readiness batch can contain the final child error.
                # Read it before reporting EOF, regardless of event order.
                self._flush_diagnostics()
                detail = self._stderr_tail[-4096:].decode(errors="replace")
                raise RuntimeError(f"native stem worker closed its output: {detail}")
        self._flush_diagnostics()
        line, _, remainder = self.buffer.partition(b"\n")
        self.buffer = bytearray(remainder)
        event = json.loads(line)
        if not isinstance(event, dict):
            raise RuntimeError("native stem protocol requires an object")
        return event

    def _receive(self):
        if self.max_stderr_bytes is not None:
            return self._receive_bounded()
        deadline = time.monotonic() + self.timeout
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.selector.select(max(0, remaining)):
                self.abort()
                raise TimeoutError("native stem request timed out; child terminated")
            data = os.read(self.process.stdout.fileno(), 4096)
            if not data:
                self.stderr.flush()
                with (self.root / "runtime.stderr").open("rb") as diagnostic:
                    diagnostic.seek(max(0, os.fstat(diagnostic.fileno()).st_size - 4096))
                    detail = diagnostic.read(4096).decode(errors="replace")
                raise RuntimeError(f"native stem worker closed its output: {detail}")
            self.buffer.extend(data)
            if len(self.buffer) > 65536:
                raise RuntimeError("native stem protocol line exceeds limit")
        line, _, remainder = self.buffer.partition(b"\n")
        self.buffer = bytearray(remainder)
        event = json.loads(line)
        if not isinstance(event, dict):
            raise RuntimeError("native stem protocol requires an object")
        return event

    def start(self):
        ready = self._receive()
        if (ready.get("event") != "ready" or ready.get("sample_rate") != RATE
                or ready.get("channels") != CHANNELS
                or ready.get("segment_frames") != WINDOW
                or ready.get("stems") != list(STEMS)):
            raise RuntimeError(f"unexpected native stem contract: {ready}")
        ready["process_environment"] = dict(self.process_environment)
        self._idle = True
        return ready

    def cancel_inference(self, request_id):
        if self._cancel_fd is None or self._cancel_sent == request_id:
            return
        # Mark the exact request before the runtime can acknowledge the pipe write.
        previous = self._cancel_sent
        self._cancel_sent = request_id
        try:
            os.write(self._cancel_fd, request_id.to_bytes(8, "little"))
        except (BlockingIOError, BrokenPipeError):
            self._cancel_sent = previous

    def infer(self, samples, request_id):
        self._idle = False
        input_path, output_path = self.root / "input.f32", self.root / "output.f32"
        np.asarray(samples, dtype="<f4").tofile(input_path)
        output_path.unlink(missing_ok=True)
        request = {"id": request_id, "input": str(input_path), "output": str(output_path)}
        wire = (json.dumps(request) + "\n").encode()
        if self.process.stdin.write(wire) != len(wire):
            raise RuntimeError("incomplete native stem request write")
        result = self._receive()
        if (self._cancel_sent == request_id
                and result == {"event": "cancelled", "id": request_id}
                and type(result["id"]) is int and not output_path.exists()):
            self._idle = True
            raise _InferenceCancelled
        # JSON true and 1.0 compare equal to request 1 in Python.
        if (result.get("event") != "result"
                or any(type(result.get(key)) is not int for key in ("id", "frames", "stems"))
                or result["id"] != request_id or result["frames"] != WINDOW or result["stems"] != len(STEMS)):
            raise RuntimeError(f"unexpected native stem result: {result}")
        expected = len(STEMS) * WINDOW * CHANNELS
        if output_path.stat().st_size != expected * 4:
            raise RuntimeError("native stem output size mismatch")
        output = np.fromfile(output_path, dtype="<f4").reshape(len(STEMS), WINDOW, CHANNELS)
        if not np.isfinite(output).all():
            raise RuntimeError("native stem output contains non-finite samples")
        self._idle = True
        return output, result

    @property
    def shutdown_result(self):
        if not self._process_reaped:
            return None
        status = self.process.returncode
        result = {"kill_requested": self._kill_requested}
        if status < 0:
            result["signal"] = -status
        else:
            result["exit_code"] = status
        return result

    def abort(self):
        self._idle = False
        self._kill_requested = True
        try:
            self.process.kill()
        except ProcessLookupError:
            pass

    def _quit_idle(self):
        # Only a validated handshake or reply leaves an idle worker.
        if not self._idle or self.process.poll() is not None:
            return
        self._idle = False
        quit_request = b'{"command":"quit"}\n'
        with suppress(OSError, subprocess.TimeoutExpired):
            if self.process.stdin.write(quit_request) != len(quit_request):
                return
            # A final log or reply can fill a pipe before the child exits.
            # Drain both within the same deadline, retaining only bounded stderr.
            deadline = time.monotonic() + 0.5
            while self.selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                for key, _ in self.selector.select(remaining):
                    data = os.read(key.fd, 4096)
                    if not data:
                        self.selector.unregister(key.fileobj)
                    elif key.fileobj is self.process.stderr:
                        self._retain_stderr(data)
            self.process.wait(timeout=max(0, deadline - time.monotonic()))

    def _close_process(self):
        if self.process.poll() is None:
            self.abort()
        self.process.wait(timeout=2)
        self._process_reaped = True

    def close(self):
        if self._closed:
            return
        if self._close_failed:
            # ExitStack is already drained. Retain ownership so a later close can
            # retry kill/wait rather than treating failed reaping as success.
            self._close_process()
            if self._fixed_spool and self.root.exists():
                self._remove_spool()
            self._closed = True
            return
        try:
            self._cleanup.close()
        except BaseException:
            self._close_failed = True
            raise
        self._closed = True


@dataclass(frozen=True)
class _Command:
    generation: int
    path: Path
    start: int
    issued: float
    source_generation: int
    source_format: str = "wav_pcm16"


@dataclass(frozen=True)
class _Source:
    path: Path
    signature: tuple
    identity: str
    frames: int
    mean: np.float32
    std: np.float32
    source_format: str = "wav_pcm16"
    normalization_error: str | None = None


@dataclass(frozen=True)
class _PendingInference:
    command: _Command
    source: _Source
    event: dict
    future: Future
    source_read_ms: float


class _Superseded(Exception):
    pass


def _signature(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _open_f32(path, expected_signature):
    """Open only the captured regular stereo F32LE source; never block on a FIFO."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size % (CHANNELS * 4):
            raise ValueError("F32LE source must be a nonempty regular file of complete stereo frames")
        observed = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if observed != expected_signature:
            raise RuntimeError("stem source changed while opening F32LE input")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        with suppress(OSError):
            os.close(descriptor)
        raise


def _inspect_source(path, signature, source_format, check, *, raw_stream=None):
    """Hash and normalize one source, optionally through its already-pinned descriptor."""
    raw_float = source_format == "f32le"
    digest = hashlib.sha256()
    if not raw_float:
        # A WAV's byte identity also covers headers and non-PCM chunks.
        with path.open("rb") as stream:
            while block := stream.read(1024 * 1024):
                check()
                digest.update(block)
    count, mean, m2 = 0, 0.0, 0.0
    normalization_error = None
    if raw_float:
        opened = nullcontext(raw_stream) if raw_stream is not None else _open_f32(path, signature)
    else:
        opened = wave.open(str(path), "rb")
    with opened as stream:
        if raw_float:
            frames = signature[2] // (CHANNELS * 4)
        else:
            if (stream.getparams()[:3] != (CHANNELS, 2, RATE)
                    or stream.getcomptype() != "NONE" or stream.getnframes() < 1):
                raise ValueError("M0 source must be nonempty stereo 44.1 kHz PCM16 WAV")
            frames = stream.getnframes()
        while count < frames:
            check()
            size = min(65536, frames - count)
            data = stream.read(size * CHANNELS * 4) if raw_float else stream.readframes(size)
            if not data:
                break
            if raw_float:
                if len(data) % (CHANNELS * 4):
                    raise RuntimeError("stem source changed or was truncated during preparation")
                digest.update(data)
                pcm = np.frombuffer(data, dtype="<f4").reshape(-1, CHANNELS)
                # Finish the identity hash so a pinned input still reports invalid samples on load.
                if normalization_error is not None or not np.isfinite(pcm).all():
                    normalization_error = "F32LE source contains non-finite samples"
                    count += pcm.shape[0]
                    continue
                mono = np.add(pcm[:, 0], pcm[:, 1], dtype=np.float64)
                mono *= 0.5
            else:
                pcm = np.frombuffer(data, dtype="<i2").reshape(-1, CHANNELS)
                mono = pcm.astype(np.float64).mean(axis=1) / 32768.0
            size = mono.size
            average = float(mono.mean())
            delta = average - mean
            m2 += float(np.square(mono - average).sum()) + delta * delta * count * size / (count + size)
            mean += delta * size / (count + size)
            count += size
    if count != frames or _signature(path) != signature:
        raise RuntimeError("stem source changed or was truncated during preparation")
    if raw_float:
        with np.errstate(over="ignore", invalid="ignore"):
            canonical_mean = np.float32(mean)
            canonical_std = np.float32(math.sqrt(m2 / max(1, count - 1)) + 1e-8)
        if not np.isfinite(canonical_mean) or not np.isfinite(canonical_std) or canonical_std <= 0:
            normalization_error = normalization_error or "F32LE source normalization is non-finite"
    else:
        canonical_mean = np.float32(mean)
        canonical_std = np.float32(math.sqrt(m2 / max(1, count - 1)) + 1e-8)
    return _Source(path, signature, digest.hexdigest(), frames,
                   canonical_mean, canonical_std, source_format, normalization_error)


def _open_model(path, expected_signature):
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        observed = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if not stat.S_ISREG(info.st_mode) or observed != expected_signature:
            raise RuntimeError("stem model changed while opening identity input")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        with suppress(OSError):
            os.close(descriptor)
        raise


_FINALIZED_HOPS = 16
_CACHE_PCM_BYTES = (((_SEEK_CACHE_WINDOWS + 1) * WINDOW + _SEEK_CACHE_OVERLAPS * OVERLAP)
                    * len(STEMS) * CHANNELS * 4)


_REPLAY_ALIGNMENT = 4096
_REPLAY_TRANSFER_BYTES = 256 * 1024
_REPLAY_SLOTS = 24
_REPLAY_FRAME_BYTES = len(STEMS) * CHANNELS * 4
_REPLAY_STRIDE = (WINDOW * _REPLAY_FRAME_BYTES + _REPLAY_ALIGNMENT - 1) // _REPLAY_ALIGNMENT * _REPLAY_ALIGNMENT
_REPLAY_BYTES = _REPLAY_SLOTS * _REPLAY_STRIDE
REPLAY_DISK_BYTES = _REPLAY_BYTES + _REPLAY_ALIGNMENT
_BODY_STRIDE = (HOP * _REPLAY_FRAME_BYTES + _REPLAY_ALIGNMENT - 1) // _REPLAY_ALIGNMENT * _REPLAY_ALIGNMENT
_TAIL_STRIDE = (OVERLAP * _REPLAY_FRAME_BYTES + _REPLAY_ALIGNMENT - 1) // _REPLAY_ALIGNMENT * _REPLAY_ALIGNMENT
# Retain as many independent seek boundaries as the weighted overlap
# cache plus one for the active range.
_COMPACT_BODIES = (_REPLAY_BYTES - (_SEEK_CACHE_OVERLAPS + 1) * _TAIL_STRIDE) // _BODY_STRIDE


@dataclass(frozen=True)
class _ReplaySlot:
    slot: int
    start: int
    request_id: int
    frames: int
    overlap_digest: bytes | None
    samples_digest: bytes
    tail_slot: int | None


class _ReplayFile:
    """Optional anonymous direct-I/O storage for whole, exact stem hops.

    Bodies grow from the start of the allocation and the independently
    checked overlaps from its end. A saved successor already includes the
    contribution of the preceding overlap.

    The worker condition protects slot metadata. The producer alone opens,
    reads, writes, and closes the file outside that condition.
    """

    def __init__(self, directory):
        self.directory = directory
        self.entries = {}
        self.compact_prefix = False
        self.fd = self.buffer = None
        self.unavailable = False

    def clear(self):
        self.entries.clear()
        self.compact_prefix = False

    def find(self, start):
        return self.entries.get(start)

    def forget(self, entry, *, overlap_only=False):
        if self.entries.get(entry.start) is entry:
            if overlap_only:
                self.entries[entry.start] = replace(entry, tail_slot=None, overlap_digest=None)
            else:
                del self.entries[entry.start]

    def _body_slots(self, source_frames, start, preserve_forward):
        # The opening and a short final hop fit in RAM. Keep the rolling
        # layout when the full track cannot fit across both stores.
        needed = (source_frames - OVERLAP - 1) // HOP - _FINALIZED_HOPS
        if needed == _COMPACT_BODIES + 1 and source_frames <= (1 + _FINALIZED_HOPS + needed) * HOP:
            # One extra body leaves room for only three isolated overlaps.
            # Switch layouts only when the first rotation is complete. A
            # saved successor already contains its predecessor's overlap.
            # Keep the layout after read failures until the source changes.
            if (not self.compact_prefix and preserve_forward and start == (_REPLAY_SLOTS + 1) * HOP
                    and all(frame in self.entries for frame in range(HOP, start, HOP))):
                self.compact_prefix = True
                for entry in self.entries.values():
                    self.forget(entry, overlap_only=True)
            if self.compact_prefix:
                return needed
        if not _REPLAY_SLOTS < needed <= _COMPACT_BODIES:
            return _REPLAY_SLOTS
        if needed == _COMPACT_BODIES:
            # A clipped window may still need its weighted tail. Borrow
            # space for one more body only if no overlap occupies it.
            # A failed read can leave this slot live below capacity.
            extra = needed + 1
            room = (_REPLAY_BYTES - extra * _BODY_STRIDE) // _TAIL_STRIDE
            if any(entry.slot == needed for entry in self.entries.values()):
                return extra
            if len(self.entries) == needed and all(
                    e.tail_slot is None or e.tail_slot < room for e in self.entries.values()):
                return extra
        return _COMPACT_BODIES

    def begin_write(self, start, resident, *, source_frames, preserve_forward):
        if self.unavailable or start in self.entries:
            return None
        slots = self._body_slots(source_frames, start, preserve_forward)
        slot = self._reserve_body(start, resident, source_frames, preserve_forward, slots)
        if slot is None:
            return None
        if slots == _REPLAY_SLOTS:
            return slot, slot

        # Reserve the predecessor's tail for reuse before writing the
        # successor. Failed writes fall back to exact reconstruction.
        previous = self.entries.get(start - HOP)
        if previous is not None and previous.tail_slot is not None:
            self.forget(previous, overlap_only=True)
        if start + HOP in self.entries or start + HOP >= source_frames:
            return slot, None
        occupied = {entry.tail_slot for entry in self.entries.values()}
        capacity = (_REPLAY_BYTES - slots * _BODY_STRIDE) // _TAIL_STRIDE
        return slot, next((i for i in range(capacity) if i not in occupied), None)

    def _reserve_body(self, start, resident, source_frames, preserve_forward, slots):
        preferred = start // HOP % slots
        if len(self.entries) < slots:
            occupied = {entry.slot for entry in self.entries.values()}
            if preferred not in occupied:
                return preferred
            return next(slot for slot in range(slots) if slot not in occupied)
        # A seek can leave holes before the resident suffix. On tracks
        # that fit across both stores and the pinned opening, keep the
        # earlier disk copies. RAM evicts its earliest hop first.
        if source_frames <= (1 + slots + _FINALIZED_HOPS) * HOP + OVERLAP:
            duplicate = max((frame for frame in self.entries if frame in resident), default=None)
            if start in resident and (duplicate is None or start > duplicate):
                return None
            if duplicate is not None:
                return self.entries.pop(duplicate).slot
        # Reserving a slot retires its old entry before the deferred write.
        # On an interior rewind, keep disk-only hops within the next rotation.
        # Distant jumps still use rolling slots to retain the new cue range.
        if not preserve_forward:
            victim = next(frame for frame, entry in self.entries.items() if entry.slot == preferred)
            if start < victim <= start + slots * HOP and victim not in resident:
                # Take a redundant copy from the far end of the suffix so
                # subsequent writes don't immediately overwrite the cue.
                victim = max((frame for frame in self.entries if frame in resident), default=None)
            if victim is not None:
                return self.entries.pop(victim).slot
        for frame, entry in self.entries.items():
            if frame < start or frame in resident:
                del self.entries[frame]
                return entry.slot
        return None

    def remember(self, entry):
        self.entries[entry.start] = entry

    def _open(self):
        allocation = _REPLAY_BYTES
        flags = os.O_TMPFILE | os.O_RDWR | os.O_DIRECT | os.O_CLOEXEC
        fd = os.open(self.directory, flags, 0o600)
        try:
            os.posix_fallocate(fd, 0, allocation)
            info = os.fstat(fd)
            if info.st_nlink or info.st_size != allocation or info.st_blocks * 512 > REPLAY_DISK_BYTES:
                raise OSError("Unbounded live replay allocation")
            self.buffer = mmap.mmap(-1, _REPLAY_TRANSFER_BYTES)
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd

    @staticmethod
    def _block_length(length):
        return (length + _REPLAY_ALIGNMENT - 1) // _REPLAY_ALIGNMENT * _REPLAY_ALIGNMENT

    def _read(self, base, frames, digest):
        total = frames * _REPLAY_FRAME_BYTES
        payload = bytearray(total)
        with memoryview(self.buffer) as workspace:
            for offset in range(0, total, _REPLAY_TRANSFER_BYTES):
                length = min(total - offset, _REPLAY_TRANSFER_BYTES)
                padded = self._block_length(length)
                if os.preadv(self.fd, [workspace[:padded]], base + offset) != padded:
                    return None
                payload[offset:offset + length] = workspace[:length]
        if hashlib.sha256(payload).digest() != digest:
            return None
        samples = np.frombuffer(payload, dtype="<f4").reshape(len(STEMS), frames, CHANNELS)
        samples.setflags(write=False)
        return samples

    def read(self, entry, *, overlap_only=False):
        # An intact successor already includes the weighted overlap.
        # Read and verify only the component needed for this request.
        try:
            if overlap_only:
                if entry.tail_slot is None:
                    return None
                base = _REPLAY_BYTES - (entry.tail_slot + 1) * _TAIL_STRIDE
                tail = self._read(base, OVERLAP, entry.overlap_digest)
                return (entry.request_id, None, tail) if tail is not None else None
            body = self._read(entry.slot * _BODY_STRIDE, entry.frames, entry.samples_digest)
            return (entry.request_id, body, None) if body is not None else None
        except OSError:
            return None

    def _write(self, base, samples):
        digest = hashlib.sha256()
        with memoryview(samples).cast("B") as data, memoryview(self.buffer) as workspace:
            for offset in range(0, len(data), _REPLAY_TRANSFER_BYTES):
                length = min(len(data) - offset, _REPLAY_TRANSFER_BYTES)
                workspace[:length] = data[offset:offset + length]
                digest.update(workspace[:length])
                padded = self._block_length(length)
                workspace[length:padded] = bytes(padded - length)
                if os.pwritev(self.fd, [workspace[:padded]], base + offset) != padded:
                    return None
        return digest.digest()

    def write(self, slots, start, request_id, samples, tail):
        slot, tail_slot = slots
        if self.fd is None:
            try:
                self._open()
            except (AttributeError, OSError):
                return None
        try:
            overlap_digest = None
            if tail_slot is not None:
                base = _REPLAY_BYTES - (tail_slot + 1) * _TAIL_STRIDE
                overlap_digest = self._write(base, tail)
                if overlap_digest is None:
                    return None
            samples_digest = self._write(slot * _BODY_STRIDE, samples)
            if samples_digest is None:
                return None
        except OSError:
            return None
        return _ReplaySlot(slot, start, request_id, samples.shape[1], overlap_digest, samples_digest, tail_slot)

    def close(self):
        if self.fd is not None:
            try:
                self.buffer.close()
            finally:
                fd, self.fd = self.fd, None
                os.close(fd)


class _FinalizedHops:
    """Complete hops with one overlap at the end of each retained range."""

    def __init__(self, replay_directory=None):
        self.hops = {}
        self.tails = {}
        self.source = None
        self.disk = _ReplayFile(replay_directory) if replay_directory is not None else None

    def clear(self):
        self.hops.clear()
        self.tails.clear()
        self.source = None
        if self.disk is not None:
            self.disk.clear()

    def contains(self, start, source):
        return (source is self.source and
                (start in self.hops or (self.disk is not None and self.disk.find(start) is not None)))

    def get(self, start, source):
        if source is not self.source or start not in self.hops:
            return None
        request_id, samples = self.hops[start]
        return request_id, samples, self.tails.get(start)

    def evict_earliest(self):
        start = min(self.hops)
        del self.hops[start]
        self.tails.pop(start, None)

    def add(self, start, source, request_id, samples, tail, *, spare_bytes):
        if self.source is not source:
            self.clear()
        if start in self.hops:
            return False
        # At EOF there is no following hop. A short final hop can use the
        # bytes normally reserved for the overlap of a contiguous suffix.
        limit = _FINALIZED_HOPS
        partial = source.frames % HOP
        last = source.frames - partial
        if 0 < partial <= OVERLAP and (start == last or last in self.hops):
            limit += 1
        keep_tail = start + HOP < source.frames and start + HOP not in self.hops
        if self.hops and start < max(self.hops):
            # Fill unused space on rewind without displacing the retained suffix.
            extra = samples.nbytes + (tail.nbytes if keep_tail else 0)
            prior_tail = self.tails.get(start - HOP)
            if prior_tail is not None:
                extra -= prior_tail.nbytes
            if len(self.hops) >= limit:
                return False
            if extra > spare_bytes:
                # At full disk capacity, prefer removing redundant tails
                # to evicting the only saved copy of an earlier hop.
                if self.disk is None:
                    return False
                if len(self.disk.entries) < _COMPACT_BODIES and any(
                        frame != start and not self.contains(frame, source)
                        for frame in range(HOP, source.frames, HOP)):
                    return False
                redundant = []
                for frame, overlap in self.tails.items():
                    if frame != start - HOP and self.disk.find(frame + HOP) is not None:
                        redundant.append(frame)
                        spare_bytes += overlap.nbytes
                        if extra <= spare_bytes:
                            break
                if extra > spare_bytes:
                    return False
                for frame in redundant:
                    del self.tails[frame]
        samples.setflags(write=False)
        self.source = source
        self.hops[start] = request_id, samples
        self.tails.pop(start - HOP, None)
        if keep_tail:
            self.tails[start] = tail
        if len(self.hops) > limit:
            self.evict_earliest()
        return True


class StemWorker:
    """Asynchronous experiment with one active request and latest-control wins.

    load/seek/cancel return a generation without waiting for inference or source
    I/O. poll filters stale queued chunks. A consumer holding an earlier result
    must call is_current again before scheduling it after any control change.
    max_ready bounds unconsumed audio; telemetry is capped at 256 events and may
    drop its oldest entry. This is a benchmark tool, not a real-time queue.
    """

    def __init__(self, runtime, model, backend="vulkan", threads=4, max_ready=2,
                 request_timeout=30, *, _backend_factory=NativeRuntime, _model_pin=None,
                 _runtime_pin=None, _prepared_source=None, _finalized_replay=False, _replay_directory=None):
        if (backend not in ("cpu", "vulkan") or isinstance(threads, bool)
                or not isinstance(threads, int) or threads < 1 or threads > 64
                or isinstance(max_ready, bool) or not isinstance(max_ready, int)
                or max_ready < 1 or not math.isfinite(request_timeout) or request_timeout <= 0):
            raise ValueError("invalid stem worker configuration")
        self.runtime = Path(runtime).absolute()
        self.model = Path(model).absolute()
        if _model_pin is not None and _model_pin.path != self.model:
            raise ValueError("verified stem model pin must match the runtime model path")
        if _runtime_pin is not None and (_runtime_pin.path != self.runtime or _model_pin is None):
            raise ValueError("verified stem runtime pin requires the exact runtime and a model pin")
        self._model_pin = _model_pin
        self._runtime_pin = _runtime_pin
        self.backend = backend
        self.threads = threads
        self.max_ready = max_ready
        self.request_timeout = request_timeout
        self._factory = _backend_factory
        self._condition = threading.Condition()
        self._generation = 0
        self._source_generation = 0
        self._command = None
        self._path = None
        self._source_format = "wav_pcm16"
        self._source_id = None
        self._requested_start = 0
        self._next_consume = 0
        self._closed = False
        self._events = deque(maxlen=256)
        self._chunks = deque()
        self._queue_room_at = 0.0
        self._ready_high_water = 0
        self._telemetry_high_water = 0
        self._telemetry_dropped = 0
        self._discarded = 0
        self._cancelled = 0
        self._backend_starts = 0
        self._native_shutdown = None
        self._backend_pid = None
        self._processing_generation = 0
        self._inflight = None
        self._pending_inference = None
        self._retained_target = None
        self._deferred_replay = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='conflux-native-stems')
        self._native = None
        self._cleanup_error = None
        self._model_id = None
        self._model_signature = None
        self._cached_source = None
        self._prepared_source = _prepared_source
        self._finalized_hops = _FinalizedHops(_replay_directory) if _finalized_replay else None
        self._opening_weighted_window = None
        self._weighted_windows = OrderedDict()
        self._weighted_overlaps = OrderedDict()
        self._request_id = 0
        self._thread = threading.Thread(target=self._run, name="conflux-stem-worker", daemon=True)
        self._thread.start()

    def _control(self, action, path=None, start=0, source_format=None):
        if isinstance(start, bool) or not isinstance(start, int) or start < 0:
            raise ValueError("frame must be a nonnegative integer")
        with self._condition:
            if self._closed:
                raise RuntimeError("stem worker is closed")
            if path is not None:
                self._path = Path(path).absolute()
                self._source_format = source_format or "wav_pcm16"
            if action != "cancel" and self._path is None:
                raise RuntimeError("load a source before seeking")
            self._generation += 1
            # A completed target can still serve a return seek within this source.
            if action != "seek":
                # A seek can reuse a matching in-flight window. A new load
                # or explicit cancel invalidates the entire source generation.
                self._cancel_pending_locked()
                self._source_generation = self._generation
                if self._finalized_hops is not None:
                    self._finalized_hops.clear()
                self._opening_weighted_window = None
                self._weighted_windows.clear()
                self._weighted_overlaps.clear()
                self._retained_target = None
            if action == "cancel":
                self._cancelled += 1
            now = time.monotonic()
            self._command = None if action == "cancel" else _Command(
                self._generation, self._path, start, now, self._source_generation, self._source_format)
            self._source_id = None
            self._requested_start = start
            self._next_consume = start
            self._chunks.clear()
            self._emit_locked("control", self._generation, command=action,
                              frame_start=start, source_path=str(self._path), timestamp=now)
            self._condition.notify_all()
            return self._generation

    def load(self, path, start_frame=0):
        return self._control("load", path, start_frame, "wav_pcm16")

    def load_f32(self, path, start_frame=0):
        """Load local raw little-endian float32 stereo at 44100 Hz; do not clip headroom."""
        return self._control("load", path, start_frame, "f32le")

    def seek(self, frame):
        return self._control("seek", start=frame)

    def cancel(self):
        return self._control("cancel")

    @property
    def backend_pid(self):
        with self._condition:
            return self._backend_pid

    def statistics(self):
        """Serializable observation for benchmark evidence, never an audio API."""
        with self._condition:
            pending = (self._command.generation if self._command is not None
                       and self._command.generation != self._processing_generation else None)
            return {"generation": self._generation, "ready_count": len(self._chunks),
                    "max_ready": self.max_ready, "ready_high_water": self._ready_high_water,
                    "telemetry_count": len(self._events), "max_telemetry": self._events.maxlen,
                    "telemetry_high_water": self._telemetry_high_water,
                    "telemetry_dropped": self._telemetry_dropped,
                    "pending_latest_generation": pending,
                    "inflight": dict(self._inflight) if self._inflight is not None else None,
                    "discarded_count": self._discarded, "cancel_count": self._cancelled,
                    "backend_start_count": self._backend_starts,
                    "backend_pid": self._backend_pid, "closed": self._closed,
                    "native_shutdown": None if self._native_shutdown is None else dict(self._native_shutdown)}

    def is_current(self, event):
        with self._condition:
            return self._is_current_locked(event)

    def _is_current_locked(self, event):
        return (not self._closed and self._command is not None
                and event.get("generation") == self._generation
                and event.get("source_id") == self._source_id
                and event.get("frame_start", -1) >= self._requested_start)

    def poll(self, timeout=0, *, allow_chunk=True):
        deadline = time.monotonic() + max(0, timeout)
        with self._condition:
            while True:
                while self._chunks and not self._is_current_locked(self._chunks[0]):
                    self._chunks.popleft()
                    self._condition.notify_all()
                if self._events and (not self._chunks
                        or self._events[0]["timestamp"] <= self._chunks[0]["timestamp"]):
                    return self._events.popleft()
                if self._chunks:
                    # A full service can still take earlier telemetry. Leave the
                    # oldest audio in place, so even completion cannot pass it.
                    if not allow_chunk:
                        return None
                    consumed_at = time.monotonic()
                    if len(self._chunks) == self.max_ready:
                        self._queue_room_at = consumed_at
                    event = self._chunks.popleft()
                    self._condition.notify_all()
                    if event["frame_start"] != self._next_consume:
                        raise RuntimeError("noncontiguous stem consumer result")
                    self._next_consume += event["frames"]
                    event["queue_delay_ms"] = (consumed_at - event["ready_at"]) * 1000
                    return event
                remaining = deadline - time.monotonic()
                if self._closed or remaining <= 0:
                    return None
                self._condition.wait(remaining)

    def _cancel_pending_locked(self):
        pending = self._pending_inference
        cancel = getattr(self._native, "cancel_inference", None)
        if cancel is not None and pending is not None and not pending.future.done():
            with suppress(OSError):
                cancel(pending.event["request_id"])

    def close(self, timeout=2):
        if timeout < 0:
            raise ValueError("close timeout must be nonnegative")
        with self._condition:
            self._closed = True
            self._command = None
            self._chunks.clear()
            self._cancel_pending_locked()
            self._condition.notify_all()
        self._thread.join(timeout)
        if self._thread.is_alive():
            with self._condition:
                native = self._native
            if native is not None:
                native.abort()
            self._thread.join(2)
        if self._thread.is_alive():
            raise TimeoutError("stem supervisor did not stop after child termination")
        with self._condition:
            error = self._cleanup_error
        if error is not None:
            self._drop_runtime()  # Retry any retained native owner after join.
            with self._condition:
                if self._native is None:
                    self._cleanup_error = None
            raise error

    def _emit_locked(self, event, generation, **fields):
        item = {"event": event, "generation": generation, "timestamp": time.monotonic(), **fields}
        if len(self._events) == self._events.maxlen:
            self._telemetry_dropped += 1
        self._events.append(item)
        self._telemetry_high_water = max(self._telemetry_high_water, len(self._events))
        if event == "discarded":
            self._discarded += 1
        self._condition.notify_all()

    def _emit(self, event, generation, **fields):
        with self._condition:
            self._emit_locked(event, generation, **fields)

    def _active(self, command):
        with self._condition:
            return not self._closed and self._command == command

    def _check(self, command):
        if not self._active(command):
            raise _Superseded

    def _ensure_runtime(self, command):
        if self._native is not None:
            return
        model_pin, runtime_pin = self._model_pin, self._runtime_pin
        if runtime_pin is not None and not runtime_pin.matches_signature():
            raise RuntimeError("stem runtime changed after verified pinning")
        signature = _signature(self.model)
        if model_pin is not None:
            # The service/exporter has hashed this descriptor and owns it
            # until close. Check both the path and descriptor before reusing it.
            if signature != model_pin.signature or not model_pin.matches_signature():
                raise RuntimeError("stem model changed after verified pinning")
            self._model_id = model_pin.digest
        elif self._model_id is None or signature != self._model_signature:
            with _open_model(self.model, signature) as stream:
                digest = hashlib.sha256()
                remaining = signature[2]
                while remaining:
                    self._check(command)
                    block = stream.read(min(1024 * 1024, remaining))
                    if not block:
                        raise RuntimeError("stem model was truncated during identity hashing")
                    digest.update(block)
                    remaining -= len(block)
                self._model_id = digest.hexdigest()
            if _signature(self.model) != signature:
                raise RuntimeError("stem model changed during identity hashing")
            self._model_signature = signature
        self._check(command)
        native = self._factory(self.runtime, self.model, self.backend, self.threads,
                               self.request_timeout)
        with self._condition:
            self._native = native
            self._native_shutdown = None
        ready = native.start()
        if runtime_pin is not None and not runtime_pin.matches_signature():
            raise RuntimeError("stem runtime changed during startup")
        if (_signature(self.model) != signature
                or (model_pin is not None and not model_pin.matches_signature())):
            raise RuntimeError("stem model changed during runtime loading")
        with self._condition:
            self._backend_starts += 1
            self._backend_pid = ready.get("pid")
        self._emit("runtime_ready", self._generation, model_id=self._model_id, runtime=ready)

    def _drop_runtime(self, *, keep_completed=False):
        # The inference owner may still be consuming a reply after supersession.
        # Close the native transport only after that exchange is finished.
        with suppress(Exception):
            self._wait_inference()
        with self._condition:
            if not keep_completed:
                self._deferred_replay = None
                if self._finalized_hops is not None:
                    self._finalized_hops.clear()
                self._opening_weighted_window = None
                self._weighted_windows.clear()
                self._weighted_overlaps.clear()
                self._retained_target = None
            # A parked reply completed before the obsolete inference failed.
            # Keep it with the other verified PCM across a pinned restart.
            native = self._native
        if native is not None:
            try:
                native.close()
            except Exception as error:
                with self._condition:
                    self._cleanup_error = error
                    self._closed = True
                    self._command = None
                    self._chunks.clear()
                    self._condition.notify_all()
                return False
            with self._condition:
                if self._native is native:
                    self._native_shutdown = getattr(native, "shutdown_result", None)
                    self._native = None
                    self._backend_pid = None
        return True

    def _source(self, command):
        signature = _signature(command.path)
        started = time.monotonic()
        source = next((candidate for candidate in (self._cached_source, self._prepared_source)
                       if candidate is not None and candidate.path == command.path
                       and candidate.signature == signature and candidate.source_format == command.source_format), None)
        reused = source is not None and source is self._cached_source
        if source is None:
            source = _inspect_source(command.path, signature, command.source_format, lambda: self._check(command))
        if source.normalization_error is not None:
            raise ValueError(source.normalization_error)
        self._cached_source = source
        self._check(command)
        with self._condition:
            if self._command != command or self._closed:
                raise _Superseded
            self._source_id = source.identity
            self._emit_locked("source_ready", command.generation, source_id=source.identity,
                              source_frames=source.frames, source_path=str(source.path),
                              source_format=source.source_format,
                              mean=float(source.mean), std=float(source.std), reused=reused,
                              preparation_ms=(time.monotonic() - started) * 1000)
        return source

    def _read_window(self, source, start):
        if _signature(source.path) != source.signature:
            raise RuntimeError("stem source changed after preparation")
        samples = np.zeros((WINDOW, CHANNELS), dtype=np.float32)
        raw_float = source.source_format == "f32le"
        if raw_float:
            with _open_f32(source.path, source.signature) as stream:
                stream.seek(start * CHANNELS * 4)
                data = stream.read(min(WINDOW, source.frames - start) * CHANNELS * 4)
            count = len(data) // (4 * CHANNELS)
        else:
            with wave.open(str(source.path), "rb") as stream:
                stream.setpos(start)
                data = stream.readframes(min(WINDOW, source.frames - start))
            count = len(data) // (2 * CHANNELS)
        if count != min(WINDOW, source.frames - start) or _signature(source.path) != source.signature:
            raise RuntimeError("stem source changed or was truncated while reading")
        # Normalize valid audio before zero-padding, matching the native session.
        if raw_float:
            samples[:count] = np.frombuffer(data, dtype="<f4").reshape(-1, CHANNELS)
            if not np.isfinite(samples[:count]).all():
                raise ValueError("F32LE source contains non-finite samples")
            try:
                with np.errstate(over="raise", invalid="raise", divide="raise"):
                    samples[:count] -= source.mean
                    samples[:count] /= source.std
            except FloatingPointError as error:
                raise ValueError("F32LE source normalization produced non-finite samples") from error
            if not np.isfinite(samples[:count]).all():
                raise ValueError("F32LE source normalization produced non-finite samples")
        else:
            samples[:count] = np.frombuffer(data, dtype="<i2").reshape(-1, CHANNELS).astype(np.float32) / 32768
            samples[:count] -= source.mean
            samples[:count] /= source.std
        return samples

    def _notify_inference(self, _):
        with self._condition:
            self._condition.notify_all()

    def _exchange(self, native, samples, request_id, started):
        output, metrics = native.infer(samples, request_id)
        return output, metrics, (time.monotonic() - started) * 1000

    def _retire_inference_locked(self, request_id):
        pending = self._pending_inference
        if pending is not None and pending.event["request_id"] == request_id:
            self._pending_inference = None
            self._inflight = None
        if self._retained_target is not None and self._retained_target.event["request_id"] == request_id:
            self._retained_target = None

    def _wait_inference(self, command=None, *, adopt=False, keep_pending=False, park_successor=False):
        pending = self._pending_inference
        if pending is None:
            return None
        owner, event, future = pending.command, pending.event, pending.future
        with self._condition:
            while not future.done():
                if command is not None and (self._closed or self._command != command):
                    raise _Superseded
                self._condition.wait()
            if command is not None and (self._closed or self._command != command):
                raise _Superseded
            # The future is complete. Consume the reply without losing its
            # ownership if an exact-window seek interrupts publication.
            try:
                output, metrics, elapsed = future.result()
            except _InferenceCancelled:
                self._retire_inference_locked(event["request_id"])
                if owner == command:
                    raise
                self._emit_locked("discarded", owner.generation, request_id=event["request_id"],
                                  source_id=event["source_id"], window_start_frame=event["window_start_frame"],
                                  request_ms=(time.monotonic() - event["timestamp"]) * 1000)
                return None
            except BaseException:
                self._retire_inference_locked(event["request_id"])
                raise
            if not keep_pending:
                self._retire_inference_locked(event["request_id"])
                # After a cached prefix the next useful window can be
                # several hops past the original seek. A full cache would
                # reject it, so hold it while we fill the gap before it.
                if (park_successor and self._retained_target is None
                        and len(self._weighted_windows) >= _SEEK_CACHE_WINDOWS):
                    self._retained_target = pending
                    return None
        if owner != command and not adopt:
            self._remember_superseded_seek_window(command, pending, output)
            self._emit("discarded", owner.generation, request_id=event["request_id"],
                       source_id=event["source_id"], window_start_frame=event["window_start_frame"],
                       request_ms=elapsed)
            return None
        return output, metrics, elapsed

    def _cancel_unneeded_inference(self, command, pending, *, needed_start=None):
        cancel = getattr(self._native, "cancel_inference", None)
        pending_start = pending.event["window_start_frame"]
        first_start = (_first_contributing_window(command.start) * HOP
                       if needed_start is None else needed_start)
        target_start = command.start // HOP * HOP
        # A clipped cached target can leave the reserve short. Its missing
        # successor completes that reserve without waiting for a later hop.
        # Keep normal read-ahead after a full target or longer cached run.
        if command.start != target_start and first_start == target_start + HOP:
            last_start = first_start
        else:
            last_start = max(target_start, first_start) + HOP
        if (cancel is None or pending.source.source_format != "f32le"
                or pending.command.source_generation != command.source_generation
                or first_start <= pending_start <= last_start):
            return
        with self._condition:
            if self._command == command and not self._closed and not pending.future.done():
                cancel(pending.event["request_id"])

    @staticmethod
    def _matches_window(reply, command, source, start):
        return (reply is not None and source.source_format == "f32le" and reply.source is source
                and reply.command.source_generation == command.source_generation
                and reply.event["window_start_frame"] == start)

    def _retire_obsolete_failure(self, previous, error):
        self._emit("error", previous.generation, message=str(error), source_path=str(previous.path))
        # A verified model and executable can restart without losing
        # completed PCM. The service validates the replacement contract
        # before forwarding post-restart chunks.
        return self._drop_runtime(keep_completed=self._runtime_pin is not None)

    def _inference_for_window(self, command, source, start, preroll):
        retained = self._retained_target
        if self._matches_window(retained, command, source, start):
            self._check(command)
            if _signature(source.path) != source.signature:
                raise RuntimeError("stem source changed during seek preroll")
            output, metrics, elapsed = retained.future.result()
            return output, metrics, elapsed, retained.event["request_id"], retained.source_read_ms

        keep_pending = source.source_format == "f32le"
        pending = self._pending_inference
        matching = self._matches_window(pending, command, source, start)
        # A cached seek prefix can already be playing while an older request
        # finishes. Reuse an exact successful reply, but retire an obsolete
        # failure even when its window matches the new seek's next hop.
        try:
            if pending is not None and not matching and pending.command.generation < command.generation:
                # A cached prefix can move playback beyond the original seek.
                # Retire unrelated work when that prefix reaches its first miss.
                self._cancel_unneeded_inference(command, pending, needed_start=start)
            # A matching reply can supply PCM immediately. Leave the optional
            # write staged until publication or the next required native request.
            successor = start > command.start and self._matches_window(pending, command, source, start + HOP)
            reply = self._wait_inference(command, adopt=matching, keep_pending=matching,
                                         park_successor=successor)
        except _Superseded:
            raise
        except Exception as error:
            # Replacing a matching request after releasing its prefix requires
            # the same verified executable and model.
            if (pending is None or pending.command.generation >= command.generation
                    or (matching and self._runtime_pin is None)):
                raise
            if not self._retire_obsolete_failure(pending.command, error):
                raise _Superseded from error
        else:
            if matching and reply is not None:
                if _signature(source.path) != source.signature:
                    raise RuntimeError("stem source changed during pending inference")
                output, metrics, elapsed = reply
                return output, metrics, elapsed, pending.event["request_id"], pending.source_read_ms
        self._ensure_runtime(command)
        self._check(command)
        read_started = time.monotonic()
        samples = self._read_window(source, start)
        source_read_ms = (time.monotonic() - read_started) * 1000
        self._check(command)
        with self._condition:
            # A control can arrive after the input has been checked. Validate
            # and enqueue under the same lock used to publish that control.
            if self._closed or self._command != command:
                raise _Superseded
            self._request_id += 1
            request_id = self._request_id
            started = time.monotonic()
            event = {"generation": command.generation, "request_id": request_id,
                     "window_start_frame": start, "source_id": source.identity,
                     "timestamp": started, "preroll": preroll}
            future = self._executor.submit(self._exchange, self._native, samples, request_id, started)
            self._inflight = event
            self._pending_inference = _PendingInference(command, source, event, future, source_read_ms)
            self._emit_locked("started", **event)
            future.add_done_callback(self._notify_inference)
        # Do the previous optional write while native inference is in flight.
        # The producer still solely owns the disk file and its I/O buffer.
        self._flush_replay()
        output, metrics, elapsed = self._wait_inference(command, keep_pending=keep_pending)
        return output, metrics, elapsed, request_id, source_read_ms

    def _seek_prefix_status(self, command):
        source = self._cached_source
        if (source is None or command.path != source.path or command.source_format != source.source_format
                or command.start > source.frames or _signature(source.path) != source.signature):
            return False, False
        if command.start == source.frames:
            # No native response can contribute audio to this empty suffix.
            return True, False
        target = command.start // HOP
        cached_prefix = True
        with self._condition:
            finalized = self._finalized_hops
            if finalized is not None and (finalized.contains(target * HOP, source) or
                    self._staged_finalized_locked(finalized, target * HOP, source) is not None):
                return True, False
            for index in range(_first_contributing_window(command.start), target + 1):
                start = index * HOP
                # A completed target may be parked while a now obsolete
                # preroll is still in flight. It can supply this seek directly.
                if (not self._has_cached_contributor_locked(start, source, index < target)
                        and not self._matches_window(self._retained_target, command, source, start)):
                    cached_prefix = False
                    if self._matches_window(self._pending_inference, command, source, start):
                        return False, True
        return cached_prefix, False

    def _weighted_window_locked(self, start, *, preroll=False):
        if start:
            return self._weighted_windows.get(start)
        opening = self._opening_weighted_window
        if preroll and opening is not None and opening[2][1] is None:
            return None
        return opening

    def _weighted_overlap_locked(self, start, source):
        entry = self._weighted_overlaps.get(start)
        if entry is not None and entry[0] is source:
            return entry[1]
        if self._finalized_hops is not None:
            finalized = self._finalized_hops
            complete = self._staged_finalized_locked(finalized, start, source) or finalized.get(start, source)
            if complete is not None:
                return complete[2]
        return None

    def _has_cached_contributor_locked(self, start, source, preroll):
        window = self._weighted_window_locked(start, preroll=preroll)
        if window is not None and window[0] is source:
            return True
        if not preroll:
            return False
        if self._weighted_overlap_locked(start, source) is not None:
            return True
        # The producer validates the disk entry before publishing its overlap.
        finalized = self._finalized_hops
        if finalized is None or finalized.source is not source or finalized.disk is None:
            return False
        entry = finalized.disk.find(start)
        return entry is not None and entry.tail_slot is not None

    def _replay_cache_bytes_locked(self):
        entries = tuple(self._weighted_windows.values())
        if self._opening_weighted_window is not None:
            entries += (self._opening_weighted_window,)
        raw = sum(part.nbytes for _, _, weighted in entries for part in weighted if part is not None)
        raw += sum(tail.nbytes for _, tail in self._weighted_overlaps.values())
        run = self._finalized_hops
        if run is not None:
            raw += sum(samples.nbytes for _, samples in run.hops.values())
            raw += sum(tail.nbytes for tail in run.tails.values())
        return raw

    def _trim_replay_cache_locked(self):
        run = self._finalized_hops
        if run is None:
            return
        while self._replay_cache_bytes_locked() > _CACHE_PCM_BYTES:
            run.evict_earliest()

    def _remember_overlap_locked(self, start, source, overlap):
        self._weighted_overlaps[start] = source, overlap
        self._weighted_overlaps.move_to_end(start)
        if len(self._weighted_overlaps) > _SEEK_CACHE_OVERLAPS:
            self._weighted_overlaps.popitem(last=False)
        self._trim_replay_cache_locked()

    def _evict_window_locked(self, start):
        source, _, (_, overlap) = self._weighted_windows.pop(start)
        self._remember_overlap_locked(start, source, overlap)

    def _remember_window_locked(self, start, source, request_id, weighted, *, playback_start=None):
        entry = (source, request_id, weighted)
        full = start != 0 and len(self._weighted_windows) >= _SEEK_CACHE_WINDOWS
        run = self._finalized_hops
        # Preroll, clipped targets and late replies share the PCM budget.
        # Protect the immediate successor. A preroll only needs its tail,
        # so avoid evicting a later completed suffix for its unused body too.
        first = min(run.hops) if run is not None and run.hops else None
        protect_next = playback_start is not None and first == playback_start + HOP
        preroll = first is not None and start + HOP == playback_start and playback_start < first
        if (protect_next or (preroll and not full)) and self._weighted_window_locked(start) is None:
            spare = _CACHE_PCM_BYTES - self._replay_cache_bytes_locked()
            if start in self._weighted_overlaps:
                spare += self._weighted_overlaps[start][1].nbytes
            if full:
                if spare < weighted[1].nbytes and len(self._weighted_overlaps) < _SEEK_CACHE_OVERLAPS:
                    return
            elif weighted[0].nbytes + weighted[1].nbytes > spare:
                if weighted[1].nbytes <= spare:
                    # A subsequent cue can move back into the preroll. Keep
                    # the full window if trimming its body cost would only
                    # release the oldest duplicate from a full compact file.
                    disk = run.disk
                    duplicate = (disk.find(first) if disk is not None
                                 and len(disk.entries) >= _COMPACT_BODIES else None)
                    if (duplicate is None or protect_next or weighted[0].nbytes > run.hops[first][1].nbytes
                            or (first in run.tails and duplicate.tail_slot is None)):
                        self._remember_overlap_locked(start, source, weighted[1])
                        return
                # With no room for even a tail, prefer a repeatable seek
                # unless it would displace the very next playback hop.
                if protect_next:
                    return
        if playback_start == start + HOP and run is not None and run.contains(start, source):
            # The replay body survived a missing successor. Keep only the
            # rebuilt overlap so a duplicate body cannot evict the suffix.
            self._remember_overlap_locked(start, source, weighted[1])
            return
        self._weighted_overlaps.pop(start, None)
        if start == 0:
            # Cached playback resumes within this first model window. Keep
            # one opening window outside the recent non-opening slots.
            self._opening_weighted_window = entry
            self._trim_replay_cache_locked()
            return
        if full and start not in self._weighted_windows:
            # A nearby rewind can need a few recomputed windows before the
            # retained suffix. Retain that suffix while filling the gap;
            # otherwise every insertion evicts the next reusable window.
            # Preroll supplies only an overlap, so count distance from the seek target.
            first_cached = min(self._weighted_windows)
            if playback_start is None:
                playback_start = start
            if ((start < playback_start and playback_start in self._weighted_windows)
                    or 0 < first_cached - playback_start <= _SEEK_CACHE_WINDOWS * HOP):
                self._remember_overlap_locked(start, source, weighted[1])
                return

        self._weighted_windows[start] = entry
        self._weighted_windows.move_to_end(start)
        if len(self._weighted_windows) > _SEEK_CACHE_WINDOWS:
            evict = next(iter(self._weighted_windows))
            if evict > start:
                # Keep the forward windows that playback will reach. Reuse
                # a slot behind the playback cursor while it fills the gap.
                evict = next((frame for frame in self._weighted_windows if frame < start), evict)
            self._evict_window_locked(evict)
        self._trim_replay_cache_locked()

    def _remember_superseded_seek_window(self, command, pending, output):
        source = pending.source
        start = pending.event["window_start_frame"]
        if (command is None or source.source_format != "f32le" or source is not self._cached_source
                or command.source_generation != pending.command.source_generation):
            return
        with self._condition:
            # The next seek can share this window while validation runs
            # outside the condition lock.
            if (self._closed or self._source_generation != pending.command.source_generation
                    or self._weighted_window_locked(start) is not None):
                return
        if output.shape != (len(STEMS), WINDOW, CHANNELS) or not np.isfinite(output).all():
            return
        weighted = _weight_window(output)
        with self._condition:
            if self._closed or self._source_generation != pending.command.source_generation:
                return
            latest = self._command
            if latest is None:
                return
            target = latest.start // HOP * HOP if latest.start < source.frames else None
            if start and len(self._weighted_windows) >= _SEEK_CACHE_WINDOWS:
                if target is None:
                    # Keep the most recent source windows for a rewind from EOF.
                    evict = min(self._weighted_windows)
                    if start <= evict or source.frames - start > _SEEK_CACHE_WINDOWS * HOP:
                        return
                    self._evict_window_locked(evict)
                else:
                    first = _first_contributing_window(latest.start) * HOP
                    if not first <= start <= target + HOP:
                        return
                    # Hold the successor while filling the gap. With no
                    # slots behind the seek, inserting it would evict
                    # another window that playback is about to reach.
                    if (start == target + HOP and self._retained_target is None
                            and min(self._weighted_windows) >= first):
                        self._retained_target = pending
                        return
                    # A clipped seek needs the next window to fill the reserve.
                    # If it is cached, let normal admission reuse a slot behind
                    # the cursor or park the reply without breaking the suffix.
                    if target + HOP not in self._weighted_windows or self._retained_target is not None:
                        evict = next(window for window in self._weighted_windows
                                     if not first <= window <= target + HOP)
                        self._evict_window_locked(evict)
            # A newer seek can arrive during validation. Protect its reserve
            # even when a weighted slot is free but the byte budget is full.
            self._remember_window_locked(start, source, pending.event["request_id"], weighted,
                                         playback_start=target)
            # Admission can keep only the overlap or decline this reply.
            if start in self._weighted_windows:
                self._weighted_windows.move_to_end(start, last=False)
            elif (self._retained_target is None and target is not None
                  and _window_contributes_to_seek(start // HOP, latest.start)
                  and not self._has_cached_contributor_locked(start, source, start < target)):
                # A return seek can need the reply we just declined. Keep it
                # in the existing handoff slot without displacing a successor.
                self._retained_target = pending

    def _weighted_for_window(self, command, source, start, target_window, preroll, cached):
        if (cached is not None and cached[0] is source
                and _signature(source.path) == source.signature):
            _, request_id, weighted = cached
            return request_id, weighted, time.monotonic(), {"inference_reused": True}
        pending = self._pending_inference
        if (preroll and self._matches_window(pending, command, source, target_window * HOP)
                and self._wait_inference(command, adopt=True, keep_pending=True) is not None):
            # Transfer the completed target under the control lock. If a
            # newer seek won, leave it pending so that seek can still use
            # the reply as its target, overlap or immediate successor.
            with self._condition:
                if self._closed or self._command != command:
                    raise _Superseded
                self._retire_inference_locked(pending.event["request_id"])
                previous_target = self._retained_target
                self._retained_target = pending
            if previous_target is not None and previous_target is not pending:
                # Keep a displaced result within the normal bounded seek cache.
                self._remember_superseded_seek_window(
                    command, previous_target, previous_target.future.result()[0])
            del previous_target
        output, metrics, elapsed, request_id, source_read_ms = self._inference_for_window(
            command, source, start, preroll)
        if output.shape != (len(STEMS), WINDOW, CHANNELS) or not np.isfinite(output).all():
            raise RuntimeError("stem backend returned invalid samples")
        overlap_started = time.monotonic()
        # Fixed source grid, including a zero-padded final window. This avoids
        # the upstream offline session's moving, centered final-window grid.
        weighted = _weight_window(output)
        timings = dict(request_ms=elapsed, metrics=metrics, source_read_ms=source_read_ms)
        return request_id, weighted, overlap_started, timings

    def _staged_finalized_locked(self, finalized, start, source):
        if self._deferred_replay is None or finalized.source is not source:
            return None
        cache, owner, (_, frame, request_id, samples, tail) = self._deferred_replay
        if cache is finalized and owner is source and frame == start:
            return request_id, samples, tail
        return None

    def _read_finalized(self, finalized, start, source, *, overlap_only=False):
        with self._condition:
            complete = self._staged_finalized_locked(finalized, start, source) or finalized.get(start, source)
            if complete is not None and (not overlap_only or complete[2] is not None):
                return complete
            if finalized.source is not source or finalized.disk is None:
                return None
            entry = finalized.disk.find(start)
        if entry is None or (overlap_only and entry.tail_slot is None):
            return None
        complete = finalized.disk.read(entry, overlap_only=overlap_only)
        if complete is None:
            with self._condition:
                finalized.disk.forget(entry, overlap_only=overlap_only)
        return complete

    def _recover_overlap(self, command, finalized, source, index):
        # A gap after a completed hop needs its predecessor's overlap.
        # Recompute only when the saved overlap is missing or damaged.
        start = (index - 1) * HOP
        with self._condition:
            overlap = self._weighted_overlap_locked(start, source)
        if overlap is not None:
            return overlap, None
        prior = self._read_finalized(finalized, start, source, overlap_only=True)
        self._check(command)
        if prior is not None:
            return prior[2], None
        request_id, weighted, _, _ = self._weighted_for_window(
            command, source, start, index, preroll=True, cached=None)
        with self._condition:
            if self._closed or self._command != command:
                raise _Superseded
            self._retire_inference_locked(request_id)
        return weighted[1], request_id

    def _flush_replay(self):
        write = self._deferred_replay
        self._deferred_replay = None
        if write is None:
            return
        finalized, source, (preserve_forward, start, request_id, samples, tail) = write
        with self._condition:
            if self._closed or finalized.source is not source:
                return
            # A clipped successor can become a complete hop while this write
            # waits. Try retaining its predecessor without the overlap tail
            # before choosing which disk copy to replace.
            if (start + HOP in finalized.hops and start not in finalized.hops
                    and start not in self._weighted_windows):
                finalized.add(start, source, request_id, samples, tail,
                              spare_bytes=_CACHE_PCM_BYTES - self._replay_cache_bytes_locked())
            slot = finalized.disk.begin_write(start, finalized.hops, source_frames=source.frames,
                                              preserve_forward=preserve_forward)
            if slot is None:
                return
        entry = finalized.disk.write(slot, start, request_id, samples, tail)
        with self._condition:
            if entry is not None and not self._closed and finalized.source is source:
                finalized.disk.remember(entry)
                # The first saved successor includes the opening overlap.
                # Reclaim it for interrupted rewinds. A damaged successor
                # goes through the same reconstruction as any other gap.
                opening = self._opening_weighted_window
                if (finalized.disk.compact_prefix and opening is not None
                        and opening[2][1] is not None and finalized.disk.find(HOP) is not None):
                    owner, request, (body, _) = opening
                    self._opening_weighted_window = owner, request, (body, None)
            elif entry is None:
                finalized.disk.unavailable = True

    def _produce(self, command, source, retained_service_started=None):
        if command.start >= source.frames:
            self._flush_replay()
            self._check(command)
            self._emit("complete", command.generation, source_id=source.identity,
                       frame_start=command.start)
            return
        target_window = command.start // HOP
        first_window = _first_contributing_window(command.start)
        finalized = self._finalized_hops if source.source_format == "f32le" else None
        # The first published hop owns its cache lookup and any required
        # overlap window. Count adopted work from when this seek waits for it.
        first_service_started = (time.monotonic() if retained_service_started is None
                                 else retained_service_started)
        first_complete = self._read_finalized(finalized, target_window * HOP, source) if finalized is not None else None
        if first_complete is not None:
            first_window = target_window
        previous = None
        preroll_request = None
        next_hop_eligible_at = None
        for index in range(first_window, (source.frames + HOP - 1) // HOP):
            self._check(command)
            preroll = index < target_window
            start = index * HOP
            with self._condition:
                while not preroll and len(self._chunks) >= self.max_ready:
                    if self._closed or self._command != command:
                        raise _Superseded
                    self._condition.wait()
                cached = self._weighted_window_locked(start, preroll=preroll)
                overlap_only = self._weighted_overlap_locked(start, source) if preroll else None
                if index == target_window:
                    service_started = first_service_started
                elif next_hop_eligible_at is not None:
                    # Include scheduler delay once the ready queue has space.
                    service_started = max(next_hop_eligible_at, self._queue_room_at)
                else:
                    service_started = time.monotonic()
            complete = None
            if index == target_window:
                complete = first_complete
                first_complete = None
            elif finalized is not None and (not preroll or overlap_only is None):
                complete = self._read_finalized(finalized, start, source, overlap_only=preroll)
                if preroll and complete is not None:
                    overlap_only, complete = complete[2], None
            self._check(command)
            if overlap_only is not None and _signature(source.path) == source.signature:
                previous = overlap_only
                continue
            completed_hop = None
            if complete is not None and _signature(source.path) == source.signature:
                # Complete replay hops can publish directly, including the
                # PCM staged for the next optional archive write.
                request_id, hop, previous = complete
                overlap_started = time.monotonic()
                timings = {"inference_reused": True}
                weighted = None
            else:
                if index > target_window and previous is None:
                    previous, preroll_request = self._recover_overlap(command, finalized, source, index)
                try:
                    request_id, weighted, overlap_started, timings = self._weighted_for_window(
                        command, source, start, target_window, preroll, cached)
                except _Superseded:
                    # Keep a rebuilt tail only if the new seek uses its window.
                    # The pending successor can then finish without a second preroll.
                    if index > target_window and preroll_request is not None:
                        with self._condition:
                            latest = self._command
                            if (not self._closed and latest is not None
                                    and latest.source_generation == command.source_generation
                                    and latest.start < source.frames
                                    and _window_contributes_to_seek(index - 1, latest.start)):
                                self._remember_overlap_locked(start - HOP, source, previous)
                    raise
                overlap_tail = weighted[1]
                if preroll:
                    previous = overlap_tail
                    if source.source_format == "f32le" and not timings.get("inference_reused", False):
                        preroll_request = request_id
                        with self._condition:
                            if self._closed or self._command != command:
                                raise _Superseded
                            self._remember_window_locked(start, source, request_id, weighted, playback_start=start + HOP)
                            self._retire_inference_locked(request_id)
                    del weighted
                    continue
                valid = min(HOP, source.frames - start)
                # Only a fresh full body can become the replay hop in place.
                # A cached contributor must stay weighted for later seeks.
                finalize = finalized is not None and previous is not None
                if finalize and cached is None and valid == HOP:
                    hop = weighted[0]
                else:
                    hop = weighted[0][:, :valid].copy()
                denominator = _WEIGHT[:valid]
                if previous is not None:
                    denominator = denominator.copy()
                    overlap = min(valid, OVERLAP)
                    hop[:, :overlap] += previous[:, :overlap]
                    denominator[:overlap] += _WEIGHT[HOP:HOP + overlap]
                previous = overlap_tail
                hop /= denominator
                # audio.cpp restores the track-wide mono mean to EACH source.
                hop *= source.std
                hop += source.mean
                if not np.isfinite(hop).all():
                    raise RuntimeError("stem reconstruction contains non-finite samples")
                # A seek past the overlap can render a slice without reconstructing its full hop.
                if finalize:
                    completed_hop = hop
            trim = max(0, command.start - start)
            # Consumers own their samples. Copy only for a clipped view or
            # when replay also needs the reconstructed body.
            if trim or complete is not None or completed_hop is not None:
                hop = hop[:, trim:].copy()
            ready = time.monotonic()
            event = {"event": "chunk", "generation": command.generation,
                     "timestamp": ready, "ready_at": ready, "request_id": request_id,
                     "source_id": source.identity, "source_frames": source.frames,
                     "model_id": self._model_id, "frame_start": start + trim,
                     "source_format": source.source_format,
                     "window_start_frame": start, "frames": hop.shape[1],
                     "sample_rate": RATE, "channels": CHANNELS, "stems": STEMS,
                     "samples": hop, **timings,
                     "overlap_ms": (ready - overlap_started) * 1000,
                     "hop_service_ms": (ready - service_started) * 1000,
                     "control_latency_ms": (ready - command.issued) * 1000}
            # An initial seek or a gap in replay can require fresh overlap
            # even when the target is cached. Charge only this hop.
            if preroll_request is not None and timings.get("inference_reused"):
                event["preroll_request_id"] = preroll_request
            preroll_request = None
            with self._condition:
                if self._closed or self._command != command:
                    raise _Superseded
                if source.source_format == "f32le" and weighted is not None:
                    if completed_hop is not None:
                        # Keep one body per complete hop within the shared budget.
                        # The complete hop replaces any weighted data for
                        # this window, so only its net retained size is new.
                        spare = _CACHE_PCM_BYTES - self._replay_cache_bytes_locked()
                        cached_window = self._weighted_windows.get(start)
                        if cached_window is not None:
                            body, tail = cached_window[2]
                            spare += body.nbytes + tail.nbytes
                        cached_overlap = self._weighted_overlaps.get(start)
                        if cached_overlap is not None:
                            spare += cached_overlap[1].nbytes
                        if finalized.add(start, source, request_id, completed_hop, overlap_tail,
                                         spare_bytes=spare):
                            self._weighted_windows.pop(start, None)
                            self._weighted_overlaps.pop(start, None)
                            self._trim_replay_cache_locked()
                    else:
                        self._remember_window_locked(start, source, request_id, weighted, playback_start=start)
                    self._retire_inference_locked(request_id)
                self._chunks.append(event)
                next_hop_eligible_at = time.monotonic()
                self._ready_high_water = max(self._ready_high_water, len(self._chunks))
                event["ready_queue_depth"] = len(self._chunks)
                self._condition.notify_all()
            # The queue owns the published chunk while the next request runs.
            del event, hop, weighted
            if completed_hop is not None and finalized.disk is not None:
                # A cached successor can complete a seek's playback reserve.
                # Publish it before draining the preceding archive write.
                self._flush_replay()
                with self._condition:
                    if self._closed or finalized.source is not source:
                        raise _Superseded
                    if not finalized.disk.unavailable:
                        self._deferred_replay = (
                            finalized, source, (target_window == 0, start, request_id, completed_hop, overlap_tail))
        self._flush_replay()
        self._check(command)
        self._emit("complete", command.generation, source_id=source.identity,
                   frame_start=source.frames)

    def _run(self):
        processed = 0
        try:
            while True:
                with self._condition:
                    while not self._closed and (self._command is None or self._command.generation == processed):
                        if self._pending_inference is not None and self._pending_inference.future.done():
                            break
                        self._condition.wait()
                    if self._closed:
                        return
                    command = self._command
                    producing = command is not None and command.generation != processed
                    if producing:
                        processed = command.generation
                        self._processing_generation = processed
                    else:
                        recipient = command
                        command = self._pending_inference.command
                        obsolete = command.generation < self._generation
                try:
                    if not producing:
                        # An EOF seek can complete while an older window is
                        # still running. Keep its result for a same-source seek.
                        self._wait_inference(recipient if obsolete else None)
                        continue
                    retained_service_started = None
                    if self._pending_inference is not None:
                        cached_prefix, retain = self._seek_prefix_status(command)
                        if not cached_prefix:
                            # Keep only the owner for error reporting. Holding a
                            # retired future or its reply here pins a full PCM
                            # window throughout playback and subsequent seeks.
                            previous = self._pending_inference.command
                            # Count the wait for a required window even if
                            # its worker fails and we have to request it again.
                            if retain:
                                retained_service_started = time.monotonic()
                            try:
                                # Before a cold seek publishes, a failed old request
                                # still belongs to its original generation. Keep a
                                # successful reply for a contributing missing window.
                                self._cancel_unneeded_inference(command, self._pending_inference)
                                self._wait_inference(command, adopt=retain, keep_pending=retain)
                            except _Superseded:
                                raise
                            except Exception as error:
                                if not self._retire_obsolete_failure(previous, error):
                                    return
                    # A retired native process is unnecessary while verified
                    # PCM can cover this seek. Start it at the first cache miss.
                    cached_replay = (self._native is None and self._runtime_pin is not None
                                     and self._model_id is not None and command.generation != command.source_generation
                                     and self._seek_prefix_status(command)[0])
                    if cached_replay:
                        if not self._runtime_pin.matches_signature() or not self._model_pin.matches_signature():
                            raise RuntimeError("stem runtime or model changed before cached replay")
                    else:
                        self._ensure_runtime(command)
                    self._check(command)
                    source = self._source(command)
                    self._produce(command, source, retained_service_started)
                except _Superseded:
                    with self._condition:
                        latest = self._command
                        if latest is None or latest.source_generation != command.source_generation:
                            self._deferred_replay = None
                    continue
                except Exception as error:
                    # A cached seek can reach EOF before unrelated work fails.
                    # Retire that old runtime without discarding verified PCM.
                    if not producing and obsolete:
                        if not self._retire_obsolete_failure(command, error):
                            return
                        continue
                    with self._condition:
                        # The service may accept a seek before consuming this
                        # error. Keep verified PCM for the same pinned source.
                        keep_completed = (self._runtime_pin is not None
                                          and self._source_generation == command.source_generation)
                        if self._command == command:
                            self._source_id = None
                            self._chunks.clear()
                        self._emit_locked("error", command.generation, message=str(error),
                                          source_path=str(command.path))
                    if not self._drop_runtime(keep_completed=keep_completed):
                        return
        finally:
            try:
                self._drop_runtime()
                self._executor.shutdown(wait=True)
            finally:
                if self._finalized_hops is not None and self._finalized_hops.disk is not None:
                    try:
                        self._finalized_hops.disk.close()
                    except OSError as error:
                        with self._condition:
                            if self._cleanup_error is None:
                                self._cleanup_error = error
