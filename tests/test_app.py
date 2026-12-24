"""Runs the whole window offscreen on synthetic frames, with the real cameras and microphones hidden.

    python tests/test_app.py            native library
    KAMERA_NO_NATIVE=1 python tests/test_app.py   numpy fallback

Prints a hash of every saved photo: both runs must print the same ones."""
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path

home = tempfile.TemporaryDirectory(prefix="kamera-test-")
os.environ.update(QT_QPA_PLATFORM="offscreen", QT_MEDIA_BACKEND="ffmpeg", HOME=home.name, XDG_CONFIG_HOME=home.name + "/config",
                  XDG_CACHE_HOME=home.name + "/cache", XDG_DATA_HOME=home.name + "/data")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import numpy as np  # noqa: E402
from PySide6.QtCore import QBuffer, QIODevice, QSettings, QSize, qVersion  # noqa: E402
from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtMultimedia import QAudioDevice, QMediaDevices, QVideoFrame, QVideoFrameFormat  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from kamera import app as kapp, audio, native  # noqa: E402


class NoDevices(QMediaDevices):
    videoInputs = staticmethod(lambda: [])
    audioInputs = staticmethod(lambda: [])
    defaultAudioInput = staticmethod(lambda: QAudioDevice())


kapp.QMediaDevices = audio.QMediaDevices = NoDevices
W, H = 1280, 720
P = QVideoFrameFormat.PixelFormat


def yuyv(n):
    f = QVideoFrame(QVideoFrameFormat(QSize(W, H), P.Format_YUYV))
    f.map(QVideoFrame.MapMode.WriteOnly)
    b = np.frombuffer(f.bits(0), np.uint8).reshape(H, -1)
    x = np.arange(b.shape[1])
    b[:] = (x // 9 + np.arange(H)[:, None] // 3 + n * 5) % 220 + 16
    b[100:300, (n * 40) % 1800:(n * 40) % 1800 + 500] = 235
    f.unmap()
    return f


def mjpeg(n):
    """A real Format_Jpeg frame, as a webcam delivers it."""
    a = np.zeros((H, W, 4), np.uint8)
    a[..., 0], a[..., 1], a[..., 2] = np.arange(W) // 6, np.arange(H)[:, None] // 3, (np.arange(W) + n * 9) % 256
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    QImage(a.data, W, H, W * 4, QImage.Format.Format_RGB32).save(buf, "JPG", 90)
    d = np.frombuffer(bytes(buf.data()), np.uint8)
    f = QVideoFrame(QVideoFrameFormat(QSize(W, H), P.Format_Jpeg))
    assert f.map(QVideoFrame.MapMode.WriteOnly) and f.mappedBytes(0) >= d.size, "Qt cannot build JPEG frames"
    np.frombuffer(f.bits(0), np.uint8)[: d.size] = d
    f.unmap()
    return f


qt = QApplication([])
kapp.setup_app(qt)
shots = Path(home.name, "shots")
shots.mkdir()
s = QSettings("kamera", "kamera")
s.setValue("folder", str(shots))
s.setValue("photo/format", "png")
s.setValue("video/mic", False)
s.setValue("sounds", False)
s.setValue(f"video/h264_ok/{qVersion()}", False)      # skip the GPU encoder probe: it can crash inside Qt
s.sync()
w = kapp.MainWindow()
w.resize(1300, 800)
w.show()
print("native library:", bool(native.lib), "| numpy loaded by the app:", hasattr(audio, "np"))


def spin(cond, secs=10):
    end = time.monotonic() + secs
    while not cond():
        assert time.monotonic() < end, "timed out"
        qt.processEvents()
        time.sleep(.002)


def push(frame):
    before = w._shown_seq
    w._on_frame(frame)
    spin(lambda: w._shown_seq > before and w._in_flight == 0)
    assert not w.last_image.isNull()


def photo(name):
    old = set(shots.glob("*.png"))
    w.take_photo()
    spin(lambda: any(p.stat().st_size for p in set(shots.glob("*.png")) - old))
    time.sleep(.05)
    img = QImage(str((set(shots.glob("*.png")) - old).pop())).convertToFormat(QImage.Format.Format_RGB888)
    print(f"{hashlib.sha1(bytes(img.constBits())).hexdigest()[:12]}  {img.width()}x{img.height()}  {name}", flush=True)


make = {"yuyv": yuyv, "mjpeg": mjpeg}
for i in range(w.filter_list.count()):
    w.filter_list.setCurrentRow(i)
    kind = ("yuyv", "mjpeg")[i % 2]
    push(make[kind](i))
    photo(f"{kind} {w.look.filter}")
for name, kw in (("sliders", dict(filter="Vivid", brightness=10, contrast=20, saturation=-30, warmth=25, vignette=60)),
                 ("zoomed", dict(zoom=2.5, pan_x=.3, pan_y=.8)), ("rotated", dict(rotation=90, flip=True)),
                 ("plain, nothing on", dict(filter="None", brightness=0, contrast=0, saturation=0, warmth=0, vignette=0,
                                            zoom=1.0, rotation=0, flip=False, mirror=False))):
    w._update_look(**kw)
    for kind in make:
        push(make[kind](3))
        photo(f"{kind} {name}")
w._update_look(filter="Warm", mirror=True, timestamp=True)
w._set_motion(True)
levels = []
for n in range(6):
    push(yuyv(n))
    levels.append(round(w.view.motion_level, 4))
print("motion levels", levels)
assert max(levels) > 0 and not w.filter_list.item(1).icon().isNull()
w._set_motion(False)
w.mic_cb.setChecked(False)
w.start_recording()
t0 = time.monotonic()
n = 0
while time.monotonic() - t0 < 2:
    w._on_frame((yuyv, mjpeg)[n % 2](n))
    n += 1
    qt.processEvents()
    time.sleep(.01)
rec = Path(w.rec_path)
w.stop_recording()
spin(lambda: w.recorder is None and rec.exists() and rec.stat().st_size > 20_000)
print("recorded", rec.suffix, rec.stat().st_size > 20_000)
t = time.perf_counter()
for _ in range(20):
    w.view.repaint()
print(f"preview repaint {(time.perf_counter() - t) * 50:.1f} ms at {w.view.width()}x{w.view.height()}")
w.close()
spin(lambda: True)
print("APP OK", flush=True)
home.cleanup()
os._exit(0)
