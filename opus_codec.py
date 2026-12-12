import ctypes
import ctypes.util
import os
from typing import Optional

OPUS_APPLICATION_VOIP = 2048
OPUS_APPLICATION_AUDIO = 2049


def _load_libopus() -> ctypes.CDLL:
    candidates = [
        "/opt/homebrew/lib/libopus.0.dylib",
        "/opt/homebrew/lib/libopus.dylib",
        "/usr/local/lib/libopus.0.dylib",
        "/usr/local/lib/libopus.dylib",
        "/data/data/com.termux/files/usr/lib/libopus.so",
        "/data/data/com.termux/files/usr/lib/libopus.so.0",
        "/usr/lib/x86_64-linux-gnu/libopus.so.0",
        "/usr/lib/aarch64-linux-gnu/libopus.so.0",
        "libopus.so.0",
        "libopus.so",
    ]
    found = ctypes.util.find_library("opus")
    if found:
        candidates.append(found)
    for path in candidates:
        if os.path.exists(path) or path == found:
            try:
                return ctypes.CDLL(path)
            except OSError:
                continue
    raise RuntimeError("Không tìm thấy thư viện libopus trên máy Mac.")


_lib = _load_libopus()

# Encoder signatures
_lib.opus_encoder_create.argtypes = [
    ctypes.c_int32,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.POINTER(ctypes.c_int),
]
_lib.opus_encoder_create.restype = ctypes.c_void_p

_lib.opus_encode.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.c_int16),
    ctypes.c_int,
    ctypes.c_char_p,
    ctypes.c_int32,
]
_lib.opus_encode.restype = ctypes.c_int32

_lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
_lib.opus_encoder_destroy.restype = None

# Decoder signatures
_lib.opus_decoder_create.argtypes = [
    ctypes.c_int32,
    ctypes.c_int,
    ctypes.POINTER(ctypes.c_int),
]
_lib.opus_decoder_create.restype = ctypes.c_void_p

_lib.opus_decode.argtypes = [
    ctypes.c_void_p,
    ctypes.c_char_p,
    ctypes.c_int32,
    ctypes.POINTER(ctypes.c_int16),
    ctypes.c_int,
    ctypes.c_int,
]
_lib.opus_decode.restype = ctypes.c_int

_lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
_lib.opus_decoder_destroy.restype = None


class OpusEncoder:
    def __init__(self, sample_rate: int = 16000, channels: int = 1):
        self.sample_rate = sample_rate
        self.channels = channels
        err = ctypes.c_int(0)
        self._enc = _lib.opus_encoder_create(
            sample_rate, channels, OPUS_APPLICATION_VOIP, ctypes.byref(err)
        )
        if not self._enc or err.value != 0:
            raise RuntimeError(f"opus_encoder_create lỗi: {err.value}")
        self._out_buf = ctypes.create_string_buffer(4000)

    def encode(self, pcm_bytes: bytes, frame_size: int) -> bytes:
        pcm_arr = (ctypes.c_int16 * (frame_size * self.channels)).from_buffer_copy(
            pcm_bytes
        )
        n = _lib.opus_encode(
            self._enc, pcm_arr, frame_size, self._out_buf, len(self._out_buf)
        )
        if n < 0:
            raise RuntimeError(f"opus_encode lỗi: {n}")
        return self._out_buf.raw[:n]

    def close(self):
        if getattr(self, "_enc", None):
            _lib.opus_encoder_destroy(self._enc)
            self._enc = None

    def __del__(self):
        self.close()


class OpusDecoder:
    def __init__(self, sample_rate: int = 24000, channels: int = 1):
        self.sample_rate = sample_rate
        self.channels = channels
        err = ctypes.c_int(0)
        self._dec = _lib.opus_decoder_create(
            sample_rate, channels, ctypes.byref(err)
        )
        if not self._dec or err.value != 0:
            raise RuntimeError(f"opus_decoder_create lỗi: {err.value}")
        # Max 120ms frame at 48kHz = 5760 samples
        self._max_samples = int(sample_rate * 0.12)
        self._pcm_buf = (ctypes.c_int16 * (self._max_samples * channels))()

    def decode(self, opus_bytes: bytes, frame_size: Optional[int] = None) -> bytes:
        max_fs = frame_size or self._max_samples
        n = _lib.opus_decode(
            self._dec,
            opus_bytes,
            len(opus_bytes),
            self._pcm_buf,
            max_fs,
            0,
        )
        if n < 0:
            raise RuntimeError(f"opus_decode lỗi: {n}")
        return bytes(memoryview(self._pcm_buf)[: n * self.channels].cast("B"))

    def close(self):
        if getattr(self, "_dec", None):
            _lib.opus_decoder_destroy(self._dec)
            self._dec = None

    def __del__(self):
        self.close()
