"""Bridge to the Rust library that does the per-pixel work (see native/).

`lib` is None when the library is missing or KAMERA_NO_NATIVE is set. Callers
then use Qt and the numpy code in filters.py, which give the same picture, slower.
"""
from __future__ import annotations

import ctypes as C
import os
import threading

from PySide6.QtGui import QImage
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat

_ABI = 1
_P, _I, _S = C.c_void_p, C.c_int32, C.c_size_t

# same order as filters.FILTERS and `enum Filter` in fx.rs
FILTER_IDS = {n: i for i, n in enumerate((
    "None", "Vivid", "Warm", "Cool", "Vintage", "Soft glow", "Mono", "Noir", "Sepia", "Sketch", "Comic",
    "Thermal", "Posterize", "Edges", "Emboss", "Invert", "Pixelate", "Mirror world"))}


class _Look(C.Structure):
    _fields_ = [(n, _I) for n in ("filter", "brightness", "contrast", "saturation", "warmth", "vignette",
                                  "mirror", "flip", "rotation")]


def _load():
    if os.environ.get("KAMERA_NO_NATIVE"):
        return None
    try:
        lib = C.CDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), "libkamera_core.so"))
        lib.km_abi.restype = _I
        if lib.km_abi() != _ABI:
            raise OSError("libkamera_core.so is from another version")
        for name, res, args in (
                ("km_apply", _I, (_P, _I, _I, _I, _P, _I, _I, _I, C.POINTER(_Look))),
                ("km_jpeg_size", _I, (_P, _S, C.POINTER(_I), C.POINTER(_I))),
                ("km_jpeg_decode", _I, (_P, _S, _P, _I, _I, _I)),
                ("km_yuv", _I, (_I, _P, _I, _P, _I, _P, _I, _I, _P, _I)),
                ("km_gray", _I, (_P, _I, _I, _I, C.c_char_p)),
                ("km_motion", C.c_double, (C.c_char_p, C.c_char_p, _S)),
                ("km_level", C.c_int64, (C.c_char_p, _S, _I, C.POINTER(C.c_double), C.POINTER(C.c_float)))):
            f = getattr(lib, name)
            f.restype, f.argtypes = res, args
        return lib
    except (OSError, AttributeError) as e:
        print("kamera: native library not used, falling back to numpy:", e)
        return None


lib = _load()


class _Buffer(C.Structure):          # Py_buffer
    _fields_ = [("buf", _P), ("obj", C.py_object), ("len", C.c_ssize_t), ("itemsize", C.c_ssize_t),
                ("readonly", C.c_int), ("ndim", C.c_int), ("format", C.c_char_p), ("shape", _P),
                ("strides", _P), ("suboffsets", _P), ("internal", _P)]


_py = C.PyDLL(None)                   # our own handle: C.pythonapi's prototypes are shared by the whole process
_get_buffer = _py.PyObject_GetBuffer
_get_buffer.argtypes, _get_buffer.restype = (C.py_object, C.POINTER(_Buffer), C.c_int), C.c_int
_release_buffer = _py.PyBuffer_Release
_release_buffer.argtypes, _release_buffer.restype = (C.POINTER(_Buffer),), None


def _address(view) -> int:
    """Address behind a (possibly read-only) memoryview. Valid while its owner lives."""
    b = _Buffer()
    _get_buffer(view, C.byref(b), 0)
    try:
        return b.buf
    finally:
        _release_buffer(C.byref(b))


_RGB32 = QImage.Format.Format_RGB32
_local = threading.local()


def _new(w: int, h: int) -> tuple[QImage, int]:
    img = QImage(w, h, _RGB32)
    if img.isNull():
        raise MemoryError(f"no memory for a {w}x{h} frame")
    return img, _address(img.bits())


def _scratch(w: int, h: int) -> tuple[QImage, int]:
    """An image in memory this thread reuses for every frame: it must not outlive the
    frame, but saves the kernel from handing out megabytes of fresh pages each time."""
    s = getattr(_local, "scratch", None)
    if s is None or s[0] != (w, h):
        buf = bytearray(w * h * 4)
        s = _local.scratch = ((w, h), buf, _address(memoryview(buf)))
    return QImage(s[1], w, h, w * 4, _RGB32), s[2]


def apply(img: QImage, look, geometry: bool = True, colour: bool = True) -> QImage:
    """Mirror, flip and rotate (not zoom), then filter and adjust, in one pass."""
    c = _Look(rotation=0)
    if geometry:
        c.mirror, c.flip, c.rotation = look.mirror, look.flip, look.rotation
    if colour:
        c.filter = FILTER_IDS.get(look.filter, 0)
        c.brightness, c.contrast, c.saturation = look.brightness, look.contrast, look.saturation
        c.warmth, c.vignette = look.warmth, look.vignette
    if img.format() != _RGB32:
        img = img.convertToFormat(_RGB32)
    w, h = img.width(), img.height()
    dw, dh = (h, w) if c.rotation in (90, 270) else (w, h)
    out, dst = _new(dw, dh)
    if lib.km_apply(_address(img.constBits()), w, h, img.bytesPerLine(),
                    dst, dw, dh, out.bytesPerLine(), C.byref(c)):
        raise RuntimeError(f"cannot apply {look}")
    return out


_F, _CS = QVideoFrameFormat.PixelFormat, QVideoFrameFormat.ColorSpace
_YUV = {_F.Format_YUYV: 0, _F.Format_UYVY: 1, _F.Format_NV12: 2, _F.Format_YUV420P: 3}


def decode(frame: QVideoFrame, temporary: bool) -> QImage | None:
    """Camera frame -> RGB32 image, or None if Qt has to do it. With `temporary` the
    image is only valid until this thread decodes its next frame."""
    fmt = frame.pixelFormat()
    kind = _YUV.get(fmt)
    if kind is None and fmt != _F.Format_Jpeg:
        return None
    if kind is not None:
        sf = frame.surfaceFormat()
        if (sf.colorSpace() not in (_CS.ColorSpace_Undefined, _CS.ColorSpace_BT601)
                or sf.colorRange() == QVideoFrameFormat.ColorRange.ColorRange_Full
                or sf.isMirrored() or frame.mirrored() or frame.rotation().value
                or sf.viewport().size() != frame.size()):
            return None
    make = _scratch if temporary else _new
    f = QVideoFrame(frame)
    if not f.map(QVideoFrame.MapMode.ReadOnly):
        return None
    try:
        if kind is None:
            n = f.mappedBytes(0)
            if not n:
                return None
            data, w, h = _address(f.bits(0)), _I(), _I()
            if lib.km_jpeg_size(data, n, C.byref(w), C.byref(h)):
                return None
            img, dst = make(w.value, h.value)
            ok = lib.km_jpeg_decode(data, n, dst, w.value, h.value, img.bytesPerLine()) == 0
        else:
            w, h, n = f.width(), f.height(), f.planeCount()
            p = [_address(f.bits(i)) if i < n else None for i in range(3)]
            s = [f.bytesPerLine(i) if i < n else 0 for i in range(3)]
            rows = [h, (h + 1) // 2, (h + 1) // 2]
            if any(f.mappedBytes(i) < s[i] * rows[i] for i in range(n)) or s[1] != (s[2] if kind == 3 else s[1]):
                return None
            img, dst = make(w, h)
            ok = lib.km_yuv(kind, p[0], s[0], p[1], s[1], p[2], w, h, dst, img.bytesPerLine()) == 0
    finally:
        f.unmap()
    return img if ok else None


def gray(img: QImage) -> bytes:
    """Rec.601 luma, one byte per pixel."""
    img = img.convertToFormat(_RGB32)
    w, h = img.width(), img.height()
    out = C.create_string_buffer(w * h)
    if lib.km_gray(_address(img.constBits()), w, h, img.bytesPerLine(), out):
        raise RuntimeError("cannot convert to grey")
    return out.raw


def motion(a: bytes, b: bytes) -> float:
    """Share of pixels that changed noticeably between two grey images."""
    return lib.km_motion(a, b, len(a))


def level(data: bytes, kind: int) -> tuple[int, float, float]:
    """(samples, sum of squares, peak) of raw audio. kind: 0 float, 1 int16, 2 int32, 3 uint8."""
    s, p = C.c_double(), C.c_float()
    return lib.km_level(data, len(data), kind, C.byref(s), C.byref(p)), s.value, p.value
