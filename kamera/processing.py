"""Frame pipeline: runs off the GUI thread so the preview stays smooth."""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from PySide6.QtCore import QDateTime, QObject, QPointF, QRect, Qt, Signal, Slot
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QTransform
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat

from . import native

if native.lib is None:
    import numpy as np

    from . import filters


@dataclass
class Look:
    filter: str = "None"
    brightness: int = 0
    contrast: int = 0
    saturation: int = 0
    warmth: int = 0
    vignette: int = 0
    mirror: bool = True
    flip: bool = False
    rotation: int = 0          # 0, 90, 180, 270
    zoom: float = 1.0          # 1.0 .. 4.0
    pan_x: float = 0.5         # zoom centre, 0..1 of the frame
    pan_y: float = 0.5
    timestamp: bool = False
    motion: bool = False

    def needs_pixels(self) -> bool:
        return bool(native.FILTER_IDS.get(self.filter) or self.brightness or self.contrast
                    or self.saturation or self.warmth or self.vignette)


def qimage_to_array(img: QImage) -> np.ndarray:
    img = img.convertToFormat(QImage.Format.Format_RGB888)
    w, h = img.width(), img.height()
    buf = np.frombuffer(img.constBits(), np.uint8, count=img.sizeInBytes())
    return buf.reshape(h, img.bytesPerLine())[:, : w * 3].reshape(h, w, 3).copy()


def array_to_qimage(a: np.ndarray) -> QImage:
    a = np.ascontiguousarray(a)
    h, w = a.shape[:2]
    return QImage(a.data, w, h, 3 * w, QImage.Format.Format_RGB888).copy()


_POOL = ThreadPoolExecutor(max_workers=min(6, os.cpu_count() or 2), thread_name_prefix="kamera-fx")
_WORKERS = min(6, os.cpu_count() or 2)
_GLOBAL_ONLY = {"Pixelate", "Soft glow", "Mirror world"}   # need the whole frame
_OVERLAP = 2                                               # rows, for gradient-based filters


def _run(a: np.ndarray, look: Look, vignette: bool) -> np.ndarray:
    fn = filters.FILTERS.get(look.filter)
    if fn:
        a = fn(a)
    if look.brightness or look.contrast or look.saturation or look.warmth or (vignette and look.vignette):
        a = filters.adjust(a, look.brightness, look.contrast, look.saturation,
                           look.warmth, look.vignette if vignette else 0)
    return a


def apply_look_array(a: np.ndarray, look: Look) -> np.ndarray:
    """Filter + adjust. Large frames are split into strips and processed on
    several cores at once (numpy releases the GIL)."""
    h = a.shape[0]
    n = _WORKERS
    if n < 2 or a.size < 400_000 or look.filter in _GLOBAL_ONLY:
        return _run(a, look, True)
    bounds = [(h * i // n, h * (i + 1) // n) for i in range(n)]

    def job(b):
        y0, y1 = b
        s0, s1 = max(0, y0 - _OVERLAP), min(h, y1 + _OVERLAP)
        out = _run(a[s0:s1], look, False)
        return out[y0 - s0: y0 - s0 + (y1 - y0)]

    out = np.concatenate(list(_POOL.map(job, bounds)), axis=0)
    if look.vignette:
        out = filters.adjust(out, 0, 0, 0, 0, look.vignette)
    return out


def zoomed(img: QImage, look: Look) -> QImage:
    """Zoom/pan. Qt's smooth scaler is native and threaded already."""
    if look.zoom > 1.001:
        w, h = img.width(), img.height()
        cw, ch = int(w / look.zoom), int(h / look.zoom)
        cx = min(max(look.pan_x * w, cw / 2), w - cw / 2)
        cy = min(max(look.pan_y * h, ch / 2), h - ch / 2)
        img = img.copy(QRect(int(cx - cw / 2), int(cy - ch / 2), cw, ch)).scaled(
            w, h, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    return img


def geometry(img: QImage, look: Look) -> QImage:
    """Zoom/pan, mirror/flip and rotate."""
    img = zoomed(img, look)
    if look.mirror or look.flip:
        if hasattr(img, "flipped"):
            o = Qt.Orientation(0)
            if look.mirror:
                o |= Qt.Orientation.Horizontal
            if look.flip:
                o |= Qt.Orientation.Vertical
            img = img.flipped(o)
        else:
            img = img.mirrored(look.mirror, look.flip)
    if look.rotation:
        img = img.transformed(QTransform().rotate(look.rotation))
    return img


def stamp(img: QImage) -> QImage:
    img = img.convertToFormat(QImage.Format.Format_RGB32)
    text = QDateTime.currentDateTime().toString("yyyy-MM-dd  HH:mm:ss")
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    f = QFont("monospace")
    f.setPixelSize(max(14, img.height() // 28))
    f.setBold(True)
    p.setFont(f)
    m = img.height() // 40
    r = img.rect().adjusted(m, m, -m, -m)
    p.setPen(QColor(0, 0, 0, 170))
    p.drawText(r.translated(2, 2), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom, text)
    p.setPen(QColor(255, 210, 80))
    p.drawText(r, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom, text)
    p.end()
    return img


def decode(frame: QVideoFrame) -> QImage:
    """Camera frame -> QImage. MJPEG frames are decoded straight from the
    mapped bytes (much faster than QVideoFrame.toImage)."""
    if frame.pixelFormat() == QVideoFrameFormat.PixelFormat.Format_Jpeg:
        f = QVideoFrame(frame)
        if f.map(QVideoFrame.MapMode.ReadOnly):
            try:
                n = f.mappedBytes(0)
                data = bytes(f.bits(0)[:n]) if n else b""
            finally:
                f.unmap()
            img = QImage.fromData(data, "JPG")
            if not img.isNull():
                return img
    return frame.toImage()


@dataclass
class Result:
    seq: int
    image: QImage
    preview: QImage | None = None      # small un-filtered frame for filter thumbnails
    motion_gray: object | None = None  # small grey frame, for motion_level()


def _preview(img: QImage) -> QImage:
    return img.scaled(128, 72, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                      Qt.TransformationMode.SmoothTransformation)


def _motion_gray(img: QImage):
    small = img.scaled(160, 90, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.FastTransformation)
    if native.lib:
        return native.gray(small)
    return filters.gray(qimage_to_array(small)).astype(np.int16)


def motion_level(prev, cur) -> float:
    """Share of the picture that changed between two `motion_gray` frames."""
    if native.lib:
        return native.motion(prev, cur) if len(prev) == len(cur) else 0.0
    return float((abs(cur - prev) > 28).mean()) if prev.shape == cur.shape else 0.0


def process(frame: QVideoFrame, look: Look, seq: int, want_preview: bool) -> Result:
    if native.lib:
        return _process_native(frame, look, seq, want_preview)
    img = decode(frame)
    if img.isNull():
        return Result(seq, QImage())
    return _process_qt(img, look, seq, want_preview)


def _process_native(frame, look, seq, want_preview) -> Result:
    turned = look.mirror or look.flip or look.rotation
    colour = look.needs_pixels()
    # The decoded frame may live in reused memory as long as a later step copies it.
    img = native.decode(frame, temporary=bool(turned or colour or look.zoom > 1.001))
    if img is None:
        img = decode(frame)
        if img.isNull():
            return Result(seq, QImage())
    img = zoomed(img, look)
    res = Result(seq, img)
    if want_preview or look.motion:       # these need the frame turned but not coloured
        if turned:
            img, turned = native.apply(img, look, colour=False), None
        if want_preview:
            res.preview = _preview(img)
        if look.motion:
            res.motion_gray = _motion_gray(img)
    if turned or colour:
        img = native.apply(img, look, geometry=bool(turned), colour=colour)
    if look.timestamp:
        img = stamp(img)
    res.image = img
    return res


def _process_qt(img, look, seq, want_preview) -> Result:
    img = geometry(img, look)
    res = Result(seq, img)
    if want_preview:
        res.preview = _preview(img)
    if look.motion:
        res.motion_gray = _motion_gray(img)
    if look.needs_pixels():
        img = array_to_qimage(apply_look_array(qimage_to_array(img), look))
    if look.timestamp:
        img = stamp(img)
    res.image = img
    return res


class FramePipeline(QObject):
    """Processes camera frames on a small thread pool so decode + filters of
    several frames overlap. The GUI thread keeps at most `workers` frames in
    flight and shows results in order (stale ones are dropped)."""

    done = Signal(object)   # Result

    def __init__(self, workers: int = 3):
        super().__init__()
        self.workers = workers
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="kamera-frame")

    def submit(self, frame: QVideoFrame, look: Look, seq: int, want_preview: bool) -> None:
        self._pool.submit(self._job, frame, look, seq, want_preview)

    def _job(self, frame, look, seq, want_preview):
        try:
            self.done.emit(process(frame, look, seq, want_preview))
        except Exception as e:  # never let a bad frame kill the pipeline
            print("kamera: frame error:", e)
            self.done.emit(Result(seq, QImage()))

    def shutdown(self):
        self._pool.shutdown(wait=True, cancel_futures=True)


def filter_thumbnails(base: QImage) -> dict[str, QImage]:
    if native.lib:
        base = base.convertToFormat(QImage.Format.Format_RGB32)
        return {n: native.apply(base, Look(filter=n), geometry=False) for n in native.FILTER_IDS}
    a = qimage_to_array(base)
    out = {}
    for name, fn in filters.FILTERS.items():
        out[name] = array_to_qimage(fn(a) if fn else a)
    return out
