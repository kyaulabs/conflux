#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exercise the optional runtime's model and request contracts without its dependencies."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from inspect import signature
from io import BytesIO
import json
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

    def test_runtime_cache_identity_changes_with_dependencies(self):
        revision = MODULE["runtime_revision"]
        expected = revision("ov1", "np1")
        self.assertRegex(expected, r"^[0-9a-f]{40}$")
        self.assertEqual(expected, revision("ov1", "np1"))
        self.assertNotEqual(expected, revision("ov2", "np1"))
        self.assertNotEqual(expected, revision("ov1", "np2"))


class TransformTest(unittest.TestCase):
    def test_input_buffers_clear_between_requests(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("NumPy is not installed")
        if "out" not in signature(np.fft.rfft).parameters:
            self.skipTest("OpenVINO audio transforms require NumPy's FFT output buffers")

        transform = MODULE["AudioTransform"](np)
        signal = np.zeros((MODULE["FRAMES"], 2), dtype=np.float32)
        signal[0, 0] = 0.5
        signal[-1, 1] = -0.75
        inputs, normalization = transform.graph_inputs(signal)
        original = {role: samples.copy() for role, samples in inputs.items()}
        original_normalization = tuple(normalization)

        silence, silent_normalization = transform.graph_inputs(np.zeros_like(signal))
        for samples in silence.values():
            self.assertFalse(np.any(samples))
        self.assertTrue(all(value == 0 for value in silent_normalization))

        repeated, normalization = transform.graph_inputs(signal)
        for role, samples in repeated.items():
            np.testing.assert_array_equal(samples, original[role])
        self.assertEqual(tuple(normalization), original_normalization)


    def test_parallel_reconstruction_preserves_stereo_stem_order(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("NumPy is not installed")
        if "out" not in signature(np.fft.irfft).parameters:
            self.skipTest("OpenVINO audio transforms require NumPy's FFT output buffers")

        freq = np.zeros(MODULE["FREQ_SHAPE"], dtype=np.float32)
        time = np.zeros(MODULE["TIME_SHAPE"], dtype=np.float32)
        norm = tuple(map(np.float32, (0, 0.5, 0, 0.75)))
        for index in range(4):
            freq[0, 4 * index, index + 1, 0] = 0.5 * (index + 1)
            time[0, 2 * index, 0] = index + 1
            time[0, 2 * index + 1, -1] = -index - 0.5

        serial = MODULE["AudioTransform"](np)
        expected = serial.graph_output(freq, time, norm)
        with ThreadPoolExecutor(max_workers=1) as pool:
            parallel = MODULE["AudioTransform"](np, pool)
            actual = parallel.graph_output(freq, time, norm)
            np.testing.assert_array_equal(actual.view(np.uint32), expected.view(np.uint32))
            self.assertEqual(len(set(actual[:, 0, 0])), 4)
            self.assertEqual(len(set(actual[:, -1, 1])), 4)

            freq.fill(0)
            time.fill(0)
            self.assertFalse(np.any(parallel.graph_output(freq, time, norm)))


if __name__ == "__main__":
    unittest.main()
