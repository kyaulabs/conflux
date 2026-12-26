#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Optional CPU runtime for CONFLUX's local stem worker."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
from time import monotonic, process_time_ns


# Intel's HTDemucs v4 IR and its unmodified weights are supplied locally.
# https://huggingface.co/Intel/demucs-openvino
IR_REVISION = "efb3d2bc54f93899b13b72b12c57001e19f09ae2"
MAGIC = b"CONFLUX-OPENVINO-IR1\n"
GRAPH = (1477599, "1557f96f11cf1667beca60679926bf43b393d3ff71eb4b9a625c6a07bc23f4a4")
WEIGHTS = (104552746, "74c4e1ebd68b648ea5a2aabefb65d5c3ba805658037fc97a37b84ce9c72f4eb1")
REQUEST_LIMIT = 65536

FRAMES = 343980
RATE = 44100
HOP = 1024
FFT = 4096
BINS = FFT // 2
LANES = (FRAMES + HOP - 1) // HOP
PAD = 3 * HOP // 2
PADDED = LANES * HOP + 2 * PAD
TOTAL = (LANES + 3) * HOP + FFT
CROP = slice(FFT // 2 + PAD, FFT // 2 + PAD + FRAMES)
SOURCES = ("drums", "bass", "other", "vocals")
FREQ_SHAPE = (1, 16, BINS, LANES)
TIME_SHAPE = (1, 8, FRAMES)


def read_component(stream, pin, *, destination=None):
    size, digest = pin
    if destination is None:
        data = stream.read(size)
    else:
        if len(destination) != size:
            raise ValueError("OpenVINO model package buffer has the wrong extent")
        data = destination
        remaining = destination
        while remaining:
            count = stream.readinto(remaining)
            if not count:
                raise ValueError("OpenVINO model package component ended early")
            remaining = remaining[count:]
    if len(data) != size or sha256(data).hexdigest() != digest:
        raise ValueError("OpenVINO model package component does not match its digest")
    return data


def model_bytes(package, *, runtime=None):
    with package.open("rb") as stream:
        if stream.read(len(MAGIC)) != MAGIC:
            raise ValueError("invalid OpenVINO model package header")
        graph = read_component(stream, GRAPH)
        if runtime is None:
            weights = read_component(stream, WEIGHTS)
        else:
            # Read straight into the owning tensor the model will use.
            weights = runtime.Tensor(runtime.Type.u8, [WEIGHTS[0]])
            read_component(stream, WEIGHTS, destination=memoryview(weights.data))
        if stream.read(1):
            raise ValueError("unexpected data after the OpenVINO model package")
    return graph, weights


def pack_model(graph, weights, package):
    parts = []
    for path, pin in ((graph, GRAPH), (weights, WEIGHTS)):
        with path.open("rb") as stream:
            parts.append(read_component(stream, pin))
            if stream.read(1):
                raise ValueError(f"{path.name} has unexpected data after the pinned component")
    stream = package.open("xb")
    try:
        with stream:
            stream.writelines((MAGIC, *parts))
    except OSError:
        package.unlink(missing_ok=True)
        raise


class AudioTransform:
    def __init__(self, np):
        self.np = np
        self.epsilon = np.float32(1e-5)
        self.window = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(FFT) / FFT)).astype(np.float32)
        window_power = self.window ** 2
        density = np.zeros(TOTAL, dtype=np.float32)
        for frame_index in range(LANES + 4):
            start = frame_index * HOP
            density[start:start + FFT] += window_power
        self.weights = density[CROP]

        # The native worker runs requests serially. Reuse the input workspace
        # after the previous inference and output write have completed.
        self.time_input = np.empty((1, 2, FRAMES), dtype=np.float32)
        self.reflected = np.empty((2, PADDED), dtype=np.float32)
        self.input_windows = np.lib.stride_tricks.sliding_window_view(
            self.reflected, FFT, axis=-1)[:, ::HOP, :]
        # The real and complex FFT buffers are used together. Once both
        # input tensors are packed, normalization can reuse their storage.
        split = self.input_windows.size // 2
        self.scratch = np.empty(split + 2 * LANES * (BINS + 1), dtype=np.float64)
        self.windowed = self.scratch[:split].view(np.float32).reshape(self.input_windows.shape)
        self.spectrum = self.scratch[split:].view(np.complex64).reshape(2, LANES, BINS + 1)
        self.frequency_input = np.empty((1, 4, BINS, LANES), dtype=np.float32)

    def stats(self, values):
        np = self.np
        mean = values.mean(dtype=np.float64)
        deviations = self.scratch[:values.size].reshape(values.shape)
        np.subtract(values, mean, dtype=np.float64, out=deviations)
        np.square(deviations, out=deviations)
        return np.float32(mean), np.float32(np.sqrt(deviations.sum() / (values.size - 1)))

    def graph_inputs(self, source, cancelled=None):
        np = self.np
        if source.shape != (FRAMES, 2) or source.dtype != np.float32 or not np.isfinite(source).all():
            raise ValueError("expected one finite interleaved 7.8-second F32 stereo window")
        planar = self.time_input[0]
        np.copyto(planar, source.T)
        end = PAD + FRAMES
        right_pad = PADDED - end
        self.reflected[:, :PAD] = planar[:, PAD:0:-1]
        self.reflected[:, PAD:end] = planar
        self.reflected[:, end:] = planar[:, -2 : -right_pad - 2 : -1]
        np.multiply(self.input_windows, self.window, out=self.windowed)
        np.fft.rfft(self.windowed, axis=-1, norm="ortho", out=self.spectrum)
        # A seek can arrive during the FFT. The next input replaces the
        # scratch buffers, so no packing or normalization is needed then.
        if cancelled is not None and cancelled():
            return None
        bins = self.spectrum[..., :BINS].transpose(0, 2, 1)
        channels = self.frequency_input.reshape(2, 2, BINS, LANES)
        np.copyto(channels[:, 0], bins.real)
        np.copyto(channels[:, 1], bins.imag)
        if cancelled is not None and cancelled():
            return None
        freq_mean, freq_std = self.stats(self.frequency_input)
        time_mean, time_std = self.stats(self.time_input)
        np.subtract(self.frequency_input, freq_mean, out=self.frequency_input)
        np.divide(self.frequency_input, freq_std + self.epsilon, out=self.frequency_input)
        np.subtract(self.time_input, time_mean, out=self.time_input)
        np.divide(self.time_input, time_std + self.epsilon, out=self.time_input)
        return {"x": self.frequency_input, "xt": self.time_input}, (freq_mean, freq_std, time_mean, time_std)

    def graph_output(self, freq, time, norm, cancelled=None):
        np = self.np
        if (freq.shape != (1, 16, BINS, LANES) or time.shape != (1, 8, FRAMES)
                or freq.dtype != np.float32 or time.dtype != np.float32
                or not np.isfinite(freq).all() or not np.isfinite(time).all()):
            raise ValueError("unexpected or nonfinite model output")
        freq_mean, freq_std, time_mean, time_std = norm
        freq = freq.reshape(4, 2, 2, BINS, LANES)
        time = time.reshape(4, 2, FRAMES)
        output = np.empty((4, FRAMES, 2), dtype=np.float32)
        # The FFT scratch is retired once graph_inputs has copied both inputs.
        bins = self.spectrum
        bins[..., -1] = 0
        inverse = self.windowed
        accumulation = np.empty((2, TOTAL), dtype=np.float32)
        time_pair = self.reflected[:, :FRAMES]
        # Pack the transposed components before scaling. The float view
        # covers both parts of each complex bin and leaves Nyquist at zero.
        block = bins[..., :BINS]
        packed = block.view(np.float32)
        for index, real_imag in enumerate(freq):
            np.copyto(block.real, real_imag[:, 0].transpose(0, 2, 1))
            np.copyto(block.imag, real_imag[:, 1].transpose(0, 2, 1))
            np.multiply(packed, freq_std, out=packed)
            np.add(packed, freq_mean, out=packed)
            np.fft.irfft(bins, n=FFT, axis=-1, norm="ortho", out=inverse)
            np.multiply(inverse, self.window, out=inverse)
            accumulation.fill(0)
            # Each four-frame sum retains ascending frame order. A block's
            # offset-three contribution starts earliest, followed by two through zero.
            for phase in reversed(range(FFT // HOP)):
                start = (2 + phase) * HOP
                # The final two lane-phase positions are represented by padding
                # in stock, with only the output crop passing back to the player.
                end = start + LANES * HOP
                contribution = inverse[..., phase * HOP:(phase + 1) * HOP]
                destination = accumulation[:, start:end].reshape(2, LANES, HOP)
                np.add(destination, contribution, out=destination)
            restored = accumulation[:, CROP]
            np.divide(restored, self.weights, out=restored)
            np.multiply(time[index], time_std, out=time_pair)
            np.add(time_pair, time_mean, out=time_pair)
            np.add(restored, time_pair, out=restored)
            output[index] = restored.T
            if cancelled is not None and cancelled():
                return None
        if not np.isfinite(output).all():
            raise ValueError("nonfinite restored PCM")
        return output


def send(**row):
    print(json.dumps(row, allow_nan=False), flush=True)


def fold_frequency_bins(model, ops):
    # The frequency blocks run a 1D convolution per bin. Keep channels last
    # while dropping the unit batch axis so the CPU plugin can reuse the
    # preceding convolution's layout. Both paths present [bin, channel, time].
    for fold in model.get_ordered_ops():
        if fold.get_type_name() != "Reshape":
            continue
        swap = fold.input_value(0).get_node()
        if swap.get_type_name() != "Transpose":
            continue
        source = swap.input_value(0)
        shape = tuple(source.shape)
        if len(shape) != 4 or shape[0] != 1 or shape[3] != LANES:
            continue
        _, channels, bins, frames = shape
        if (channels, bins) not in ((48, 512), (96, 128), (192, 32)):
            continue
        order = swap.input_value(1).get_node()
        if (order.get_type_name() != "Constant" or order.data.tolist() != [0, 2, 1, 3]
                or tuple(fold.output(0).shape) != (bins, channels, frames)):
            continue
        packed = ops.transpose(source, [0, 2, 3, 1])
        rows = ops.reshape(packed, [bins, frames, channels], False)
        fold.output(0).replace(ops.transpose(rows, [0, 2, 1]).output(0))
    model.validate_nodes_and_infer_types()


def expand_pointwise_channels(model, ops):
    # The residual blocks mix channels independently at every time step.
    # [out, in] @ [batch, in, time] keeps time contiguous for the following
    # normalization, avoiding a pair of layout conversions per expansion.
    for node in model.get_ordered_ops():
        if node.get_type_name() != "Convolution":
            continue
        source, weights = node.input_values()
        shape = tuple(weights.shape)
        if shape not in ((96, 6, 1), (192, 12, 1), (384, 24, 1), (768, 48, 1)):
            continue
        if (list(node.get_strides()) != [1] or list(node.get_dilations()) != [1]
                or list(node.get_pads_begin()) != [0] or list(node.get_pads_end()) != [0]):
            continue
        matrix = ops.reshape(weights, list(shape[:2]), False)
        expanded = ops.matmul(matrix, source, False, False)
        node.output(0).replace(expanded.output(0))
    model.validate_nodes_and_infer_types()


def split_gate_inputs(model, ops):
    # Split on channels before the affine transform, so scaling and bias
    # can run with the gate. For small filters split the constants instead
    # of materializing and copying a double-width convolution result.
    for split in model.get_ordered_ops():
        if split.get_type_name() != "Split" or split.get_output_size() != 2:
            continue
        values, axis = split.input_values()
        add = values.get_node()
        if (axis.get_node().get_type_name() != "Constant" or axis.get_node().data.item() != 1
                or add.get_type_name() != "Add"):
            continue
        value, bias = add.input_values()
        shape = tuple(value.shape)
        if (len(shape) not in (3, 4) or shape[1] not in (96, 192, 384, 768)
                or tuple(bias.shape) != (1, shape[1]) + (1,) * (len(shape) - 2)):
            continue
        producer = value.get_node()
        if producer.get_type_name() == "Multiply":
            source, scale = producer.input_values()
            if len(shape) != 3 or tuple(source.shape) != shape or scale.shape != bias.shape:
                continue
            parts = ops.split(source, axis, 2)
            scales = ops.split(scale, axis, 2)
            halves = [ops.multiply(parts.output(i), scales.output(i)) for i in range(2)]
        elif producer.get_type_name() == "Convolution":
            source, weights = producer.input_values()
            if (tuple(weights.shape)[2:] not in ((1,), (3,), (1, 1))
                    or weights.shape[0] != 2 * weights.shape[1]
                    or str(producer.get_attributes()["auto_pad"]).lower() != "explicit"):
                continue
            kernels = ops.split(weights, 0, 2)
            halves = [ops.convolution(source, kernels.output(i), producer.get_strides(),
                                      producer.get_pads_begin(), producer.get_pads_end(),
                                      producer.get_dilations())
                      for i in range(2)]
        else:
            continue
        offsets = ops.split(bias, axis, 2)
        for i, output in enumerate(split.outputs()):
            output.replace(ops.add(halves[i], offsets.output(i)).output(0))
    model.validate_nodes_and_infer_types()


def compile_cpu(ov, package, threads, cache):
    graph, weights = model_bytes(package, runtime=ov)
    core = ov.Core()
    model = core.read_model(graph, weights)
    fold_frequency_bins(model, ov.opset13)
    expand_pointwise_channels(model, ov.opset13)
    split_gate_inputs(model, ov.opset13)
    settings = {"INFERENCE_NUM_THREADS": threads, "NUM_STREAMS": 1,
                "INFERENCE_PRECISION_HINT": "f32", "PERFORMANCE_HINT": "LATENCY"}
    if cache:
        path = Path(cache)
        if not path.is_absolute() or not path.is_dir() or path.is_symlink():
            raise ValueError("OpenVINO cache must be an existing absolute directory")
        settings["CACHE_DIR"] = cache
    started = monotonic()
    compiled = core.compile_model(model, "CPU", settings)
    if (list(compiled.get_property("EXECUTION_DEVICES")) != ["CPU"]
            or int(compiled.get_property("INFERENCE_NUM_THREADS")) != threads
            or int(compiled.get_property("NUM_STREAMS")) != 1):
        raise RuntimeError("OpenVINO did not honor the CPU inference configuration")
    diagnostic = {"event": "compile_diagnostic", "ms": (monotonic() - started) * 1000,
                  "cache": {"state": "enabled" if cache else "disabled",
                            "loaded": bool(cache and compiled.get_property("LOADED_FROM_CACHE"))}}
    print(json.dumps(diagnostic, allow_nan=False), file=sys.stderr, flush=True)
    return compiled


def read_request(stream):
    raw = stream.readline(REQUEST_LIMIT + 1)
    if not raw:
        return None
    if len(raw) > REQUEST_LIMIT or not raw.endswith(b"\n"):
        raise ValueError("invalid native stem request line")
    request = json.loads(raw)
    if request == {"command": "quit"}:
        return None
    if (not isinstance(request, dict) or set(request) != {"id", "input", "output"}
            or type(request["id"]) is not int
            or not all(isinstance(request[key], str) and Path(request[key]).is_absolute()
                       for key in ("input", "output"))):
        raise ValueError("invalid native stem request")
    return request


def cancellation_requested(cancel_fd, token):
    try:
        # The private pipe uses fixed-size atomic writes, one per request ID.
        while pending := os.read(cancel_fd, 8):
            if pending == token:
                return True
    except BlockingIOError:
        pass
    return False


def cancellable_infer(inference, cancel_fd, request_id, inputs, outputs):
    token = request_id.to_bytes(8, "little")
    # A seek can supersede the request while its input transform is running.
    if cancellation_requested(cancel_fd, token):
        return None
    # AudioTransform keeps the input views unchanged until this request retires.
    inference.start_async(inputs, share_inputs=True)
    while not inference.wait_for(20):
        if cancellation_requested(cancel_fd, token):
            inference.cancel()
            try:
                inference.wait()
            except RuntimeError as error:
                if not str(error).rstrip().endswith("Infer Request was canceled"):
                    raise
            return None
    # A seek can supersede this request during the final successful wait.
    # Skip reconstruction without cancelling an already completed graph.
    if cancellation_requested(cancel_fd, token):
        return None
    return {port: inference.get_tensor(port).data for port in outputs.values()}


def infer(transform, compiled, outputs, request, cancellable=None):
    def cancelled():
        return cancellable is not None and cancellation_requested(cancellable[1], request["id"].to_bytes(8, "little"))

    if cancelled():
        return send(event="cancelled", id=request["id"])
    np = transform.np
    started = monotonic()
    with Path(request["input"]).open("rb") as stream:
        expected = FRAMES * 2 * np.dtype("<f4").itemsize
        raw = stream.read(expected + 1)
    if len(raw) != expected:
        raise ValueError("native stem request has the wrong input extent")
    clip = np.frombuffer(raw, dtype="<f4").reshape(FRAMES, 2)
    inference_cpu_started = process_time_ns()
    inference_started = monotonic()
    transformed = transform.graph_inputs(clip, cancelled)
    if transformed is None:
        return send(event="cancelled", id=request["id"])
    inputs, norm = transformed
    prepared = monotonic()
    # Consume these views before the next request can overwrite them.
    if cancellable is None:
        result = compiled(inputs, share_outputs=True)
    else:
        inference, cancel_fd = cancellable
        result = cancellable_infer(inference, cancel_fd, request["id"], inputs, outputs)
        if result is None:
            return send(event="cancelled", id=request["id"])
    computed = monotonic()
    output = transform.graph_output(result[outputs[FREQ_SHAPE]], result[outputs[TIME_SHAPE]], norm, cancelled)
    if output is None:
        return send(event="cancelled", id=request["id"])
    restored = monotonic()
    inference_cpu_ms = (process_time_ns() - inference_cpu_started) / 1_000_000
    with Path(request["output"]).open("xb") as stream:
        output.astype("<f4", copy=False).tofile(stream)
    send(event="result", id=request["id"], frames=FRAMES, stems=len(SOURCES),
         elapsed_ms=1000 * (monotonic() - started), inference_wall_ms=1000 * (restored - inference_started),
         inference_cpu_ms=inference_cpu_ms, frontend_ms=1000 * (prepared - started),
         graph_ms=1000 * (computed - prepared), postprocess_ms=1000 * (restored - computed))


def runtime_revision(openvino_version, numpy_version):
    # Ready metadata enters the prepared-bank identity. Changing either
    # dependency must start a separate bank even for the same model pins.
    return sha256(f"{IR_REVISION}\0{openvino_version}\0{numpy_version}".encode()).hexdigest()[:40]


def runtime_dependencies():
    try:
        import numpy as np
        import openvino as ov
    except ImportError as error:
        raise RuntimeError("The optional CPU stem runtime requires OpenVINO and NumPy 2") from error
    if int(np.__version__.split(".", 1)[0]) < 2:
        raise RuntimeError("The OpenVINO stem runtime requires NumPy 2 for the FFT output buffer")
    return np, ov


def describe_revision():
    """Identify the bundled CPU runtime without reading or compiling a model."""
    np, ov = runtime_dependencies()
    return runtime_revision(ov.get_version(), np.__version__)


def serve(model, threads, cache):
    np, ov = runtime_dependencies()
    compiled = compile_cpu(ov, model, threads, cache)
    outputs = {tuple(port.shape): port for port in compiled.outputs}
    if set(outputs) != {FREQ_SHAPE, TIME_SHAPE}:
        raise ValueError("OpenVINO stem graph returned unexpected output shapes")
    transform = AudioTransform(np)
    cancellable = None
    if (descriptor := os.environ.get("CONFLUX_OPENVINO_CANCEL_FD")) is not None:
        cancel_fd = int(descriptor)
        if cancel_fd < 3 or not stat.S_ISFIFO(os.fstat(cancel_fd).st_mode) or os.get_blocking(cancel_fd):
            raise ValueError("invalid OpenVINO cancellation pipe")
        cancellable = compiled.create_infer_request(), cancel_fd
    send(event="ready", backend="cpu", threads=threads, sample_rate=RATE, segment_frames=FRAMES, channels=2,
         stems=SOURCES, revision=runtime_revision(ov.get_version(), np.__version__),
         weight_storage="native", fence_wait_mode="blocking", pid=os.getpid())
    while (request := read_request(sys.stdin.buffer)) is not None:
        infer(transform, compiled, outputs, request, cancellable)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=("Supply the Intel/demucs-openvino htdemucs_v4 XML and BIN from revision "
                f"{IR_REVISION} to --pack-model. For playback, use this executable as --stem-runtime, "
                "the resulting package as --stem-model, and --stem-backend cpu. Set "
                "CONFLUX_OPENVINO_CACHE_DIR to an existing absolute directory to reuse compiled models. "
                "The reference comparison used OpenVINO 2026.4.1, NumPy 2.5.5 and four CPU threads."))
    parser.add_argument("--pack-model", nargs=3, type=Path, metavar=("XML", "BIN", "PACKAGE"),
                        help="verify and package two locally supplied model files")
    parser.add_argument("--model", type=Path, help="local model package produced with --pack-model")
    parser.add_argument("--backend", choices=("cpu",))
    parser.add_argument("--threads", type=int)
    args = parser.parse_args()
    runtime_options = (args.model, args.backend, args.threads)
    if args.pack_model is not None:
        if any(value is not None for value in runtime_options):
            parser.error("--pack-model is a separate operation")
        pack_model(*args.pack_model)
        return
    if any(value is None for value in runtime_options) or not 1 <= args.threads <= 64:
        parser.error("runtime requires --model, --backend cpu and --threads between 1 and 64")
    serve(args.model, args.threads, os.environ.get("CONFLUX_OPENVINO_CACHE_DIR"))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
