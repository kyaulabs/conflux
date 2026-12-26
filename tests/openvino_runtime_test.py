#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exercise the optional runtime's model and request contracts without its dependencies."""

from contextlib import ExitStack
from hashlib import sha256
from inspect import signature
from io import BytesIO
import json
import os
from pathlib import Path
from runpy import run_path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


RUNTIME = Path(__file__).resolve().parents[1] / "tools/stems/openvino_runtime.py"
MODULE = run_path(str(RUNTIME))


class PackageTest(unittest.TestCase):
    def test_round_trip_and_rejection(self):
        graph, weights = b"model", b"weights"
        pins = {"GRAPH": (len(graph), sha256(graph).hexdigest()),
                "WEIGHTS": (len(weights), sha256(weights).hexdigest())}
        pack_model = MODULE["pack_model"]
        model_bytes = MODULE["model_bytes"]
        with TemporaryDirectory() as directory, patch.dict(pack_model.__globals__, pins):
            root = Path(directory)
            xml, bin_file, packed = (root / name for name in ("model.xml", "model.bin", "model.ovir"))
            xml.write_bytes(graph)
            bin_file.write_bytes(weights)
            pack_model(xml, bin_file, packed)
            self.assertEqual(model_bytes(packed), (graph, weights))
            before = packed.read_bytes()
            with self.assertRaises(FileExistsError):
                pack_model(xml, bin_file, packed)
            self.assertEqual(packed.read_bytes(), before)
            bin_file.write_bytes(b"invalid")
            absent = root / "invalid.ovir"
            with self.assertRaisesRegex(ValueError, "does not match"):
                pack_model(xml, bin_file, absent)
            self.assertFalse(absent.exists())
            packed.write_bytes(before + b"extra")
            with self.assertRaisesRegex(ValueError, "after"):
                model_bytes(packed)

    def test_loads_weights_into_owning_tensor_and_still_checks_the_package(self):
        graph, weights = b"model", b"weights"
        load = MODULE["model_bytes"]
        pins = {"GRAPH": (len(graph), sha256(graph).hexdigest()),
                "WEIGHTS": (len(weights), sha256(weights).hexdigest())}
        tensor = SimpleNamespace(data=bytearray(len(weights)))
        runtime = SimpleNamespace(Type=SimpleNamespace(u8=object()), Tensor=Mock(return_value=tensor))
        with TemporaryDirectory() as directory, patch.dict(load.__globals__, pins):
            packed = Path(directory) / "model.ovir"
            header = MODULE["MAGIC"] + graph
            packed.write_bytes(header + weights)
            self.assertEqual(load(packed, runtime=runtime), (graph, tensor))
            runtime.Tensor.assert_called_once_with(runtime.Type.u8, [len(weights)])
            self.assertEqual(tensor.data, weights)
            for body, error in ((weights[:-1], "ended early"), (b"changes", "does not match"),
                                (weights + b"extra", "after")):
                with self.subTest(error=error):
                    packed.write_bytes(header + body)
                    with self.assertRaisesRegex(ValueError, error):
                        load(packed, runtime=runtime)

    def test_help_and_invalid_backend_with_standard_library_only(self):
        common = [sys.executable, "-S", str(RUNTIME)]
        help = subprocess.run([*common, "--help"], capture_output=True, check=True, text=True, timeout=5)
        self.assertIn("--pack-model", help.stdout)
        self.assertIn("CONFLUX_OPENVINO_CACHE_DIR", help.stdout)
        error = subprocess.run([*common, "--model", "/unused", "--backend", "vulkan", "--threads", "4"],
                               capture_output=True, text=True, timeout=5)
        self.assertEqual(error.returncode, 2)
        self.assertFalse(error.stdout)
        self.assertIn("invalid choice", error.stderr)


class ProtocolTest(unittest.TestCase):
    def test_reader(self):
        read_request = MODULE["read_request"]
        request = {"id": 1, "input": "/input", "output": "/output"}
        self.assertEqual(read_request(BytesIO(json.dumps(request).encode()+b"\n")), request)
        self.assertIsNone(read_request(BytesIO(b'{"command":"quit"}\n')))
        self.assertIsNone(read_request(BytesIO(b"")))
        for invalid in (json.dumps(request).encode(),
                        json.dumps(request | {"input": "relative"}).encode()+b"\n",
                        json.dumps(request | {"id": True}).encode()+b"\n",
                        b" " * (MODULE["REQUEST_LIMIT"]+1) + b"\n"):
            with self.subTest(invalid=invalid[:64]):
                with self.assertRaises(ValueError):
                    read_request(BytesIO(invalid))

    def test_cancel_pipe_binds_messages_to_the_exact_inference_request(self):
        cancellable_infer = MODULE["cancellable_infer"]
        inputs, port = {"audio": object()}, object()
        with ExitStack() as cleanup:
            reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
            cleanup.callback(os.close, reader)
            cleanup.callback(os.close, writer)
            os.write(writer, (1).to_bytes(8, "little"))
            completed = Mock()
            completed.wait_for.side_effect = [False, True]
            self.assertEqual(cancellable_infer(completed, reader, 2, inputs, {"audio": port}),
                             {port: completed.get_tensor.return_value.data})
            completed.cancel.assert_not_called()

            def cancel_during_wait(request_id, *, ready=False):
                def wait(_timeout):
                    os.write(writer, request_id.to_bytes(8, "little"))
                    return ready
                return wait

            cancelled = Mock()
            cancelled.wait_for.side_effect = cancel_during_wait(3)
            cancelled.wait.side_effect = RuntimeError("Infer Request was canceled\n")
            self.assertIsNone(cancellable_infer(cancelled, reader, 3, inputs, {"audio": port}))
            cancelled.start_async.assert_called_once_with(inputs, share_inputs=True)
            cancelled.cancel.assert_called_once_with()
            cancelled.get_tensor.assert_not_called()

            cancelled.wait_for.side_effect = cancel_during_wait(4)
            cancelled.wait.side_effect = RuntimeError("unexpected model error")
            with self.assertRaisesRegex(RuntimeError, "unexpected model error"):
                cancellable_infer(cancelled, reader, 4, inputs, {"audio": port})

            finished = Mock()
            finished.wait_for.side_effect = cancel_during_wait(5, ready=True)
            self.assertIsNone(cancellable_infer(finished, reader, 5, inputs, {"audio": port}))
            finished.cancel.assert_not_called()
            finished.get_tensor.assert_not_called()

            # A late duplicate for request 5 must not discard request 6.
            self.assertEqual(cancellable_infer(finished, reader, 6, inputs, {"audio": port}),
                             {port: finished.get_tensor.return_value.data})
            finished.cancel.assert_not_called()

    def test_cancelled_request_skips_reading_and_transforming_audio(self):
        infer = MODULE["infer"]
        transform, compiled, inference = Mock(), Mock(), Mock()
        request = {"id": 2, "input": "/unused/input", "output": "/unused/output"}
        with ExitStack() as cleanup:
            reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
            cleanup.callback(os.close, reader)
            cleanup.callback(os.close, writer)
            os.write(writer, (1).to_bytes(8, "little") + (2).to_bytes(8, "little"))
            with patch.dict(infer.__globals__, {"send": Mock()}) as runtime:
                infer(transform, compiled, {}, request, (inference, reader))
                runtime["send"].assert_called_once_with(event="cancelled", id=2)
            transform.graph_inputs.assert_not_called()
            transform.graph_output.assert_not_called()
            inference.start_async.assert_not_called()
            compiled.assert_not_called()

    def test_cancelled_request_skips_dispatch_and_the_next_request_runs(self):
        cancellable_infer = MODULE["cancellable_infer"]
        inference, port = Mock(), object()
        inputs = {"audio": object()}
        outputs = {"audio": port}
        with ExitStack() as cleanup:
            reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
            cleanup.callback(os.close, reader)
            cleanup.callback(os.close, writer)
            os.write(writer, (1).to_bytes(8, "little") + (2).to_bytes(8, "little"))
            self.assertIsNone(cancellable_infer(inference, reader, 2, inputs, outputs))
            inference.start_async.assert_not_called()
            inference.cancel.assert_not_called()
            inference.get_tensor.assert_not_called()

            inference.wait_for.return_value = True
            self.assertEqual(cancellable_infer(inference, reader, 3, inputs, outputs),
                             {port: inference.get_tensor.return_value.data})
            inference.start_async.assert_called_once_with(inputs, share_inputs=True)
            inference.cancel.assert_not_called()

    def test_runtime_cache_identity_changes_with_dependencies(self):
        revision = MODULE["runtime_revision"]
        expected = revision("ov1", "np1")
        self.assertRegex(expected, r"^[0-9a-f]{40}$")
        self.assertEqual(expected, revision("ov1", "np1"))
        self.assertNotEqual(expected, revision("ov2", "np1"))
        self.assertNotEqual(expected, revision("ov1", "np2"))


class FrequencyLayoutTest(unittest.TestCase):
    def test_frequency_fold_preserves_values_and_ignores_other_permutations(self):
        try:
            import numpy as np
            import openvino as ov
        except ImportError:
            self.skipTest("Optional OpenVINO runtime is not installed")

        ops = ov.opset13
        channels, bins, frames = 192, 32, MODULE["LANES"]
        shape = [1, channels, bins, frames]
        source = ops.parameter(shape, np.float32)
        outputs = []
        for order in ([0, 2, 1, 3], [0, 2, 3, 1]):
            moved = ops.transpose(source, order)
            outputs.append(ops.reshape(moved, [bins, channels, frames], False))
        graph = ov.Model(outputs, [source])
        MODULE["fold_frequency_bins"](graph, ops)
        self.assertEqual(graph.get_results()[0].input_value(0).get_node().get_type_name(), "Transpose")
        self.assertEqual(graph.get_results()[1].input_value(0).get_node().get_type_name(), "Reshape")

        data = np.arange(np.prod(shape), dtype=np.float32).reshape(shape)
        result = [ov.Tensor(ov.Type.f32, [bins, channels, frames]) for _ in outputs]
        self.assertTrue(graph.evaluate(result, [ov.Tensor(data)]))
        np.testing.assert_array_equal(result[0].data, data[0].swapaxes(0, 1))
        np.testing.assert_array_equal(result[1].data, data[0].transpose(1, 2, 0).reshape(bins, channels, frames))

    def test_pointwise_mix_preserves_batches_and_leaves_temporal_filters_alone(self):
        try:
            import numpy as np
            import openvino as ov
        except ImportError:
            self.skipTest("Optional OpenVINO runtime is not installed")

        ops = ov.opset13
        for channels in (6, 12, 24, 48):
            with self.subTest(channels=channels):
                data = np.arange(2 * channels * 7, dtype=np.float32).reshape(2, channels, 7) % 13
                weights = np.arange(16 * channels * channels, dtype=np.float32).reshape(-1, channels, 1) % 11 - 5
                source = ops.parameter(list(data.shape), np.float32)
                kernel = ops.constant(weights)
                point = ops.convolution(source, kernel, [1], [0], [0], [1])
                stride = ops.convolution(source, kernel, [2], [0], [0], [1])
                padded = ops.convolution(source, kernel, [1], [1], [0], [1])
                graph = ov.Model([point, stride, padded], [source])
                MODULE["expand_pointwise_channels"](graph, ops)
                result, *untouched = [port.input_value(0).get_node() for port in graph.get_results()]
                self.assertEqual(result.get_type_name(), "MatMul")
                self.assertEqual([node.get_type_name() for node in untouched], ["Convolution", "Convolution"])
                expected = weights[:, :, 0] @ data
                output = ov.Tensor(ov.Type.f32, list(expected.shape))
                self.assertTrue(ov.Model([result], [source]).evaluate([output], [ov.Tensor(data)]))
                np.testing.assert_array_equal(output.data, expected)

    def test_gate_affine_keeps_distinct_channel_scales_and_only_splits_channels(self):
        try:
            import numpy as np
            import openvino as ov
        except ImportError:
            self.skipTest("Optional OpenVINO runtime is not installed")

        ops = ov.opset13
        data = np.arange(96 * 8, dtype=np.float32).reshape(1, 96, 8) % 17
        scale = np.arange(96, dtype=np.float32).reshape(1, 96, 1) - 48
        bias = scale[:, ::-1].copy() + 2
        source = ops.parameter(list(data.shape), np.float32)
        offset = ops.add(ops.multiply(source, scale), bias)
        channels = ops.split(offset, 1, 2)
        times = ops.split(offset, 2, 2)
        graph = ov.Model([*channels.outputs(), *times.outputs()], [source])
        MODULE["split_gate_inputs"](graph, ops)
        kinds = [r.input_value(0).get_node().get_type_name() for r in graph.get_results()]
        self.assertEqual(kinds, ["Add", "Add", "Split", "Split"])
        expected = data * scale + bias
        arrays = [*np.split(expected, 2, axis=1), *np.split(expected, 2, axis=2)]
        outputs = [ov.Tensor(ov.Type.f32, list(a.shape)) for a in arrays]
        self.assertTrue(graph.evaluate(outputs, [ov.Tensor(data)]))
        for output, array in zip(outputs, arrays, strict=True):
            np.testing.assert_array_equal(output.data, array)

    def test_gate_filters_keep_padding_and_bias_and_leave_wide_decoder_intact(self):
        try:
            import numpy as np
            import openvino as ov
        except ImportError:
            self.skipTest("Optional OpenVINO runtime is not installed")

        ops = ov.opset13
        core = ov.Core()
        settings = {"INFERENCE_NUM_THREADS": 1, "INFERENCE_PRECISION_HINT": "f32"}
        for spatial in ((1,), (3,), (1, 1), (3, 3)):
            with self.subTest(kernel=spatial):
                shape = [1, 48] + [7] * len(spatial)
                data = np.arange(np.prod(shape), dtype=np.float32).reshape(shape) % 13
                source = ops.parameter(shape, np.float32)
                dims = [96, 48, *spatial]
                weights = np.arange(np.prod(dims), dtype=np.float32).reshape(dims) % 11 - 5
                bias = np.arange(96, dtype=np.float32).reshape(1, 96, *([1] * len(spatial)))
                unit = [1] * len(spatial)
                pads = [size // 2 for size in spatial]
                conv = ops.convolution(source, weights, unit, pads, pads, unit)
                halves = ops.split(ops.add(conv, bias), 1, 2)
                graph = ov.Model(halves.outputs(), [source])
                expected = core.compile_model(graph, "CPU", settings)([data])
                MODULE["split_gate_inputs"](graph, ops)
                actual = core.compile_model(graph, "CPU", settings)([data])
                for i, result in enumerate(graph.get_results()):
                    producer = result.input_value(0).get_node()
                    self.assertEqual(producer.get_type_name(), "Split" if spatial == (3, 3) else "Add")
                    np.testing.assert_array_equal(actual[i], expected[i])


class TransformTest(unittest.TestCase):
    def setUp(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("NumPy is not installed")
        if "out" not in signature(np.fft.rfft).parameters:
            self.skipTest("OpenVINO audio transforms require NumPy's FFT output buffers")
        self.np = np

    def test_seek_during_transforms_discards_partial_work_and_reuses_scratch(self):
        np = self.np
        transform = MODULE["AudioTransform"](np)
        infer = MODULE["infer"]
        inference = Mock()
        inference.wait_for.return_value = True
        outputs = {shape: object() for shape in (MODULE["FREQ_SHAPE"], MODULE["TIME_SHAPE"])}
        tensors = {port: SimpleNamespace(data=np.ones(shape, dtype=np.float32)) for shape, port in outputs.items()}
        inference.get_tensor.side_effect = tensors.__getitem__
        with TemporaryDirectory() as directory, ExitStack() as cleanup:
            reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
            cleanup.callback(os.close, reader)
            cleanup.callback(os.close, writer)
            source = Path(directory) / "input"
            signal = np.zeros((MODULE["FRAMES"], 2), dtype=np.float32)
            signal[0, 0] = 1
            signal.tofile(source)
            send = Mock()
            cleanup.enter_context(patch.dict(infer.__globals__, {"send": send}))

            def run(identifier):
                target = Path(directory) / f"output-{identifier}"
                request = {"id": identifier, "input": source, "output": target}
                infer(transform, None, outputs, request, (inference, reader))
                return target

            for identifier, name in ((1, "rfft"), (2, "irfft")):
                fft = getattr(np.fft, name)

                def interrupt(*args, **kwargs):
                    result = fft(*args, **kwargs)
                    os.write(writer, identifier.to_bytes(8, "little"))
                    return result

                with self.subTest(stage=name), patch.object(np.fft, name, side_effect=interrupt) as called, \
                        patch.object(transform, "stats", wraps=transform.stats) as stats:
                    send.reset_mock()
                    target = run(identifier)
                    self.assertEqual(called.call_count, 1)
                    if name == "rfft":
                        self.assertEqual(stats.call_count, 0)
                        inference.start_async.assert_not_called()
                    self.assertFalse(target.exists())
                    send.assert_called_once_with(event="cancelled", id=identifier)

            signal.fill(0)
            signal.tofile(source)
            target = run(3)
            self.assertEqual(send.call_args.kwargs["event"], "result")
            self.assertEqual(send.call_args.kwargs["id"], 3)
            samples = np.fromfile(target, dtype="<f4").reshape(4, MODULE["FRAMES"], 2)
            self.assertFalse(np.any(samples))

    def test_low_contrast_stereo_keeps_sample_variance_before_rounding(self):
        np = self.np
        transform = MODULE["AudioTransform"](np)
        # The mean lies halfway between two F32 values. Rounding before
        # computing the variance overstates the energy in a quiet difference.
        signal = np.empty((MODULE["FRAMES"], 2), dtype=np.float32)
        signal[:, 0] = .5
        signal[:, 1] = np.nextafter(np.float32(.5), np.float32(1))
        _, (_, _, mean, std) = transform.graph_inputs(signal)
        half_step = float(np.spacing(np.float32(.5))) / 2
        self.assertEqual(mean, np.float32(.5))
        self.assertEqual(std, np.float32(half_step * (signal.size / (signal.size - 1)) ** .5))

    def test_transform_buffers_clear_between_requests(self):
        np = self.np
        transform = MODULE["AudioTransform"](np)
        signal = np.zeros((MODULE["FRAMES"], 2), dtype=np.float32)
        signal[0, 0] = 0.5
        signal[-1, 1] = -0.75
        inputs, normalization = transform.graph_inputs(signal)
        original = {role: samples.copy() for role, samples in inputs.items()}
        original_normalization = tuple(normalization)

        # Reconstruct while the input scratch still contains a nonzero
        # Nyquist bin. Only stem zero should have audio in either channel.
        freq = np.zeros(MODULE["FREQ_SHAPE"], dtype=np.float32)
        time = np.zeros(MODULE["TIME_SHAPE"], dtype=np.float32)
        freq[0, 0, 1, 10] = 1
        freq[0, 1, 2, 11] = -.5
        time[0, 1, 0] = .25
        output = transform.graph_output(freq, time, np.array([0, 1, 0, 1], dtype=np.float32))
        self.assertTrue(np.any(output[0, :, 0]))
        np.testing.assert_array_equal(output[0, :, 1], time[0, 1])
        self.assertFalse(np.any(output[1:]))
        for role, samples in inputs.items():
            np.testing.assert_array_equal(samples, original[role])
        saved = output.copy()

        # Encode the same real and imaginary components with a nonzero
        # mean. Restoring them must not add that mean to the Nyquist bin.
        freq *= 2
        freq -= .5
        freq.flags.writeable = False
        shifted = transform.graph_output(freq, time, np.array([.25, .5, 0, 1], dtype=np.float32))
        np.testing.assert_array_equal(shifted, saved)

        silence, silent_normalization = transform.graph_inputs(np.zeros_like(signal))
        for samples in silence.values():
            self.assertFalse(np.any(samples))
        self.assertTrue(all(value == 0 for value in silent_normalization))
        self.assertFalse(np.any(transform.graph_output(freq, time, silent_normalization)))
        np.testing.assert_array_equal(output, saved)

        repeated, normalization = transform.graph_inputs(signal)
        for role, samples in repeated.items():
            np.testing.assert_array_equal(samples, original[role])
        self.assertEqual(tuple(normalization), original_normalization)


if __name__ == "__main__":
    unittest.main()
