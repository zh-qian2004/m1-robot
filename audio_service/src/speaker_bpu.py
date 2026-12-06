"""CAM++ inference through the D-Robotics X5 vendor runtime."""
from __future__ import annotations

import ctypes as ct
import math
import os
import time
from pathlib import Path

import numpy as np


class _SystemMemory(ct.Structure):
    _fields_ = [("physical", ct.c_uint64), ("virtual", ct.c_void_p), ("size", ct.c_uint32)]


class _Shape(ct.Structure):
    _fields_ = [("dimensions", ct.c_int32 * 8), ("rank", ct.c_int32)]


class _Shift(ct.Structure):
    _fields_ = [("length", ct.c_int32), ("data", ct.POINTER(ct.c_uint8))]


class _Scale(ct.Structure):
    _fields_ = [
        ("length", ct.c_int32), ("data", ct.POINTER(ct.c_float)),
        ("zero_length", ct.c_int32), ("zero_data", ct.POINTER(ct.c_int8)),
    ]


class _Properties(ct.Structure):
    _fields_ = [
        ("valid", _Shape), ("aligned", _Shape), ("layout", ct.c_int32),
        ("type", ct.c_int32), ("shift", _Shift), ("scale", _Scale),
        ("quantization", ct.c_int32), ("quantization_axis", ct.c_int32),
        ("aligned_bytes", ct.c_int32), ("stride", ct.c_int32 * 8),
    ]


class _Tensor(ct.Structure):
    _fields_ = [("memory", _SystemMemory * 4), ("properties", _Properties)]


class _Control(ct.Structure):
    _fields_ = [
        ("bpu", ct.c_int32), ("dsp", ct.c_int32), ("priority", ct.c_int32),
        ("more", ct.c_int32), ("custom_id", ct.c_int64),
        ("reserved1", ct.c_int32), ("reserved2", ct.c_int32),
    ]


_HANDLE = ct.c_void_p
_F32 = 13  # HB_DNN_TENSOR_TYPE_F32
_CACHE_INVALIDATE = 1
_CACHE_CLEAN = 2
_FUNCTION_ARGS = {
    "hbDNNInitializeFromFiles": [ct.POINTER(_HANDLE), ct.POINTER(ct.c_char_p), ct.c_int32],
    "hbDNNGetModelNameList": [ct.POINTER(ct.POINTER(ct.c_char_p)), ct.POINTER(ct.c_int32), _HANDLE],
    "hbDNNGetModelHandle": [ct.POINTER(_HANDLE), _HANDLE, ct.c_char_p],
    "hbDNNGetInputCount": [ct.POINTER(ct.c_int32), _HANDLE],
    "hbDNNGetOutputCount": [ct.POINTER(ct.c_int32), _HANDLE],
    "hbDNNGetInputTensorProperties": [ct.POINTER(_Properties), _HANDLE, ct.c_int32],
    "hbDNNGetOutputTensorProperties": [ct.POINTER(_Properties), _HANDLE, ct.c_int32],
    "hbSysAllocCachedMem": [ct.POINTER(_SystemMemory), ct.c_uint32],
    "hbSysFlushMem": [ct.POINTER(_SystemMemory), ct.c_int32],
    "hbSysFreeMem": [ct.POINTER(_SystemMemory)],
    "hbDNNInfer": [ct.POINTER(_HANDLE), ct.POINTER(ct.POINTER(_Tensor)), ct.POINTER(_Tensor), _HANDLE, ct.POINTER(_Control)],
    "hbDNNWaitTaskDone": [_HANDLE, ct.c_int32],
    "hbDNNReleaseTask": [_HANDLE],
    "hbDNNRelease": [_HANDLE],
}


def _shape(shape: _Shape) -> tuple[int, ...]:
    if not 1 <= shape.rank <= len(shape.dimensions):
        raise RuntimeError(f"invalid X5 tensor rank {shape.rank}")
    result = tuple(shape.dimensions[:shape.rank])
    if any(size <= 0 for size in result):
        raise RuntimeError(f"invalid X5 tensor shape {result}")
    return result


class X5CampPlusSpeakerProvider:
    name = "x5_bpu_campplus"
    dimension = 192
    min_audio_ms = 500

    def __init__(self, model_path: Path):
        self.model_path = Path(model_path)
        self._pack = _HANDLE()
        self._model = _HANDLE()
        self._input = _Tensor()
        self._output = _Tensor()

    def _call(self, operation, *arguments):
        result = getattr(self._lib, operation)(*arguments)
        if result:
            raise RuntimeError(f"{operation} failed with X5 runtime code {result}")

    def _allocate(self, tensor: _Tensor, direction: str) -> np.ndarray:
        count = ct.c_int32()
        self._call(f"hbDNNGet{direction}Count", ct.byref(count), self._model)
        if count.value != 1:
            raise RuntimeError(f"CAM++ requires exactly one {direction.lower()} tensor")
        properties = tensor.properties
        self._call(f"hbDNNGet{direction}TensorProperties", ct.byref(properties), self._model, 0)
        shape = _shape(properties.valid)
        if properties.type != _F32 or properties.aligned_bytes < math.prod(shape) * 4:
            raise RuntimeError(f"unexpected CAM++ {direction.lower()} type or buffer size")
        memory = tensor.memory[0]
        self._call("hbSysAllocCachedMem", ct.byref(memory), properties.aligned_bytes)
        ct.memset(memory.virtual, 0, memory.size)
        buffer = (ct.c_uint8 * memory.size).from_address(memory.virtual)
        strides = tuple(properties.stride[:len(shape)])
        if not all(stride > 0 for stride in strides):
            aligned = _shape(properties.aligned) if properties.aligned.rank else shape
            strides = tuple(math.prod(aligned[axis + 1:]) * 4 for axis in range(len(aligned)))
        return np.ndarray(shape, dtype=np.float32, buffer=buffer, strides=strides)

    def load(self) -> dict:
        started = time.perf_counter()
        if not self.model_path.is_file():
            raise FileNotFoundError(self.model_path)
        import kaldi_native_fbank as knf

        self._fbank_module = knf
        self._fbank_options = knf.FbankOptions()
        self._fbank_options.frame_opts.dither = 0
        self._fbank_options.frame_opts.snip_edges = False
        self._fbank_options.mel_opts.num_bins = 80
        self._fbank_options.mel_opts.high_freq = -400.0
        self._lib = ct.CDLL("libdnn.so")
        for name, arguments in _FUNCTION_ARGS.items():
            function = getattr(self._lib, name)
            function.argtypes = arguments
            function.restype = ct.c_int32
        self._lib.hbDNNGetVersion.restype = ct.c_char_p
        version = self._lib.hbDNNGetVersion().decode()

        try:
            paths = (ct.c_char_p * 1)(os.fsencode(self.model_path))
            self._call("hbDNNInitializeFromFiles", ct.byref(self._pack), paths, len(paths))
            names = ct.POINTER(ct.c_char_p)()
            count = ct.c_int32()
            self._call("hbDNNGetModelNameList", ct.byref(names), ct.byref(count), self._pack)
            if count.value != 1:
                raise RuntimeError("CAM++ requires exactly one X5 model")
            self._call("hbDNNGetModelHandle", ct.byref(self._model), self._pack, names[0])
            self._input_array = self._allocate(self._input, "Input")
            self._output_array = self._allocate(self._output, "Output")
            if self._input_array.shape != (1, 1, 80, 200) or self._output_array.size != self.dimension:
                raise RuntimeError(
                    f"unexpected X5 CAM++ shapes {self._input_array.shape} / {self._output_array.shape}"
                )
        except Exception:
            self.close()
            raise

        return {
            "provider": self.name, "dimension": self.dimension,
            "model_path": str(self.model_path), "runtime_version": version,
            "load_ms": round((time.perf_counter() - started) * 1000, 3),
        }

    def _infer(self, features: np.ndarray) -> np.ndarray:
        if not self._model:
            raise RuntimeError("X5 CAM++ model is not loaded")
        np.copyto(self._input_array, features, casting="no")
        self._call("hbSysFlushMem", ct.byref(self._input.memory[0]), _CACHE_CLEAN)
        task = _HANDLE()
        output = ct.pointer(self._output)
        control = _Control()  # Vendor defaults: any core, lowest priority.
        try:
            self._call("hbDNNInfer", ct.byref(task), ct.byref(output), ct.byref(self._input),
                       self._model, ct.byref(control))
            self._call("hbDNNWaitTaskDone", task, 3000)
            self._call("hbSysFlushMem", ct.byref(self._output.memory[0]), _CACHE_INVALIDATE)
            return self._output_array.flatten()
        finally:
            if task:
                self._call("hbDNNReleaseTask", task)

    def embed(self, pcm: bytes, sample_rate: int = 16000) -> list[float]:
        if sample_rate != 16000:
            raise ValueError("X5 CAM++ expects 16 kHz mono audio")
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        if samples.size * 1000 < sample_rate * self.min_audio_ms:
            raise ValueError(f"speaker audio must contain at least {self.min_audio_ms} ms")
        fbank = self._fbank_module.OnlineFbank(self._fbank_options)
        fbank.accept_waveform(sample_rate, samples)
        fbank.input_finished()
        frames = fbank.num_frames_ready
        start = max(0, (frames - 200) // 2)
        features = np.stack([fbank.get_frame(i) for i in range(start, min(start + 200, frames))])
        if features.shape[0] < 200:
            features = np.tile(features, (math.ceil(200 / features.shape[0]), 1))[:200]
        features -= features.mean(axis=0, keepdims=True)
        vector = self._infer(features.T[None, None])
        norm = np.linalg.norm(vector)
        if not np.isfinite(norm) or norm <= 1e-12:
            raise ValueError("X5 CAM++ returned an invalid speaker embedding")
        return (vector / norm).tolist()

    def close(self) -> None:
        for tensor in (self._input, self._output):
            if tensor.memory[0].virtual:
                self._call("hbSysFreeMem", ct.byref(tensor.memory[0]))
                tensor.memory[0] = _SystemMemory()
        if self._pack:
            self._call("hbDNNRelease", self._pack)
            self._pack = _HANDLE()
            self._model = _HANDLE()
