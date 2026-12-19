"""Pick a video encoder that actually works on this machine.

Qt's bundled FFmpeg is an LGPL build: H.264 is only available through a
hardware encoder (VA-API / NVENC / ...), which may or may not exist. We probe
once in the background by recording a few synthetic frames, cache the answer,
and otherwise fall back to MPEG-4 Part 2 (always available, fast).
"""
from __future__ import annotations

import os
import tempfile

from PySide6.QtCore import QObject, QSize, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtMultimedia import (QMediaCaptureSession, QMediaFormat, QMediaRecorder, QVideoFrame,
                                  QVideoFrameFormat)

try:
    from PySide6.QtMultimedia import QVideoFrameInput
except ImportError:  # pragma: no cover
    QVideoFrameInput = None

# key -> (label, container, codec, extension)
CODECS = {
    "auto": ("Auto", None, None, None),
    "h264": ("H.264 · MP4 (GPU)", QMediaFormat.FileFormat.MPEG4, QMediaFormat.VideoCodec.H264, "mp4"),
    "mpeg4": ("MPEG-4 · MP4", QMediaFormat.FileFormat.MPEG4, QMediaFormat.VideoCodec.MPEG4, "mp4"),
    "mjpeg": ("Motion JPEG · MKV (large)", QMediaFormat.FileFormat.Matroska, QMediaFormat.VideoCodec.MotionJPEG, "mkv"),
}


class H264Probe(QObject):
    finished = Signal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._done = False

    def start(self):
        if QVideoFrameInput is None:
            self._finish(False)
            return
        size = QSize(320, 240)
        fmt = QVideoFrameFormat(size, QVideoFrameFormat.PixelFormat.Format_BGRA8888)
        fmt.setStreamFrameRate(30)
        self.input = QVideoFrameInput(fmt, self)
        self.session = QMediaCaptureSession(self)
        self.session.setVideoFrameInput(self.input)
        self.rec = QMediaRecorder(self)
        self.session.setRecorder(self.rec)
        mf = QMediaFormat(QMediaFormat.FileFormat.MPEG4)
        mf.setVideoCodec(QMediaFormat.VideoCodec.H264)
        self.rec.setMediaFormat(mf)
        fd, self.path = tempfile.mkstemp(prefix="kamera-probe-", suffix=".mp4")
        os.close(fd)
        os.remove(self.path)
        self.rec.setOutputLocation(QUrl.fromLocalFile(self.path))
        self.failed = False
        self.rec.errorOccurred.connect(self._on_error)
        self.rec.recorderStateChanged.connect(self._on_state)
        self.img = QImage(size, QImage.Format.Format_ARGB32)
        self.n = 0
        self.rec.record()
        QTimer.singleShot(30, self._send)
        QTimer.singleShot(30000, lambda: self._finish(False))   # hard timeout

    def _send(self):
        if self._done or self.failed:
            return
        if self.n < 15:
            self.img.fill(QColor.fromHsv(self.n * 20, 200, 200))
            vf = QVideoFrame(self.img)
            vf.setStartTime(self.n * 33333)
            vf.setEndTime((self.n + 1) * 33333)
            if self.input.sendVideoFrame(vf):
                self.n += 1
            QTimer.singleShot(10, self._send)
        else:
            self.rec.stop()

    def _on_error(self, *_):
        self.failed = True

    def _on_state(self, state):
        if state == QMediaRecorder.RecorderState.StoppedState:
            loc = self.rec.actualLocation().toLocalFile() or self.path
            ok = not self.failed and os.path.exists(loc) and os.path.getsize(loc) > 1000
            self._finish(ok)

    def _finish(self, ok: bool):
        if self._done:
            return
        self._done = True
        for p in (getattr(self, "path", ""), ):
            try:
                if p and os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
        self.finished.emit(ok)
