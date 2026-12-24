"""Native library against the numpy/Qt code, on synthetic frames. Never opens a camera or microphone.

    QT_QPA_PLATFORM=offscreen python tests/test_native.py          compare (--filters or --rest: one half)
    QT_QPA_PLATFORM=offscreen python tests/test_native.py --bench  milliseconds per frame, old and new

KAMERA_REF=/path/to/an/older/kamera/checkout compares with that version's code instead of this one's.
"""
import importlib.util
import math
import os
import sys
import time
from itertools import product
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import numpy as np  # noqa: E402
from PySide6.QtCore import QBuffer, QIODevice, QSize  # noqa: E402
from PySide6.QtGui import QGuiApplication, QImage  # noqa: E402
from PySide6.QtMultimedia import QVideoFrame, QVideoFrameFormat  # noqa: E402

app = QGuiApplication([])
from kamera import native, processing  # noqa: E402

assert native.lib, "build the library first (see install.sh)"


def load_reference():
    """The numpy pipeline, imported as its own package with the native library off."""
    base = Path(os.environ.get("KAMERA_REF", ROOT)) / "kamera"
    spec = importlib.util.spec_from_file_location("kamera_ref", base / "__init__.py",
                                                  submodule_search_locations=[str(base)])
    sys.modules["kamera_ref"] = importlib.util.module_from_spec(spec)
    os.environ["KAMERA_NO_NATIVE"] = "1"
    from kamera_ref import filters, processing as p
    del os.environ["KAMERA_NO_NATIVE"]
    return filters, p


rf, rp = load_reference()
Look, F = processing.Look, QVideoFrameFormat.PixelFormat
rng = np.random.default_rng(3)


def scene(w, h):
    """Gradients, hard edges, noise and saturated blocks."""
    y, x = np.mgrid[0:h, 0:w]
    a = np.stack([x * 255 // w, y * 255 // h, (x + y) % 256], 2)
    a[h // 3:h // 2, w // 4:w // 2] = rng.integers(0, 256, (h // 2 - h // 3, w // 2 - w // 4, 3))
    a[h // 2:, : w // 5] = (255, 0, 0)
    a[h // 2:, w // 5: w // 3] = (0, 0, 255)
    return np.clip(a + rng.integers(-4, 5, a.shape), 0, 255).astype(np.uint8)


def rgb32(a, pad=0):
    """QImage::Format_RGB32 with `pad` extra pixels of junk per row."""
    h, w = a.shape[:2]
    b = np.full((h, w + pad, 4), 0x5A, np.uint8)
    b[:, :w, :3] = a[..., ::-1]
    img = QImage(b.data, w, h, (w + pad) * 4, QImage.Format.Format_RGB32)
    img._keep = b
    return img


def arr(img):
    return rp.qimage_to_array(img).astype(np.int16)


def diff(a, b, crop=False):
    if crop:                                   # the old Pixelate could return a slightly smaller picture
        h, w = min(a.shape[0], b.shape[0]), min(a.shape[1], b.shape[1])
        a, b = a[:h, :w], b[:h, :w]
    assert a.shape == b.shape, (a.shape, b.shape)
    return int(abs(a - b).max())


def video_frame(fmt, w, h, data=None):
    f = QVideoFrame(QVideoFrameFormat(QSize(w, h), fmt))
    f.map(QVideoFrame.MapMode.WriteOnly)
    for p in range(f.planeCount()):
        m = np.frombuffer(f.bits(p), np.uint8)
        m[:] = np.resize(data, m.size) if data is not None else np.random.default_rng(p).integers(0, 256, m.size)
    f.unmap()
    return f


def jpeg_bytes(a, q=85):
    b = QBuffer()
    b.open(QIODevice.OpenModeFlag.WriteOnly)
    rgb32(a).save(b, "JPG", q)
    return bytes(b.data())


SIZES = [(1280, 720), (1920, 1080), (3840, 2160)]
ODD = [(1281, 723), (1917, 1079), (333, 251), (17, 9), (3, 3), (1, 1), (5, 1)]
ADJ = dict(brightness=17, contrast=-23, saturation=31, warmth=40, vignette=55)


def compare(part):
    worst = {}

    def note(group, d):
        worst[group] = max(worst.get(group, 0), d)

    assert list(rf.FILTERS) == list(native.FILTER_IDS)
    if part in ("", "filters"):
        compare_filters(note)
    if part in ("", "rest"):
        compare_rest(note)
    for k, v in worst.items():
        print(f"max channel difference {v:3d}  {k}")
    assert max(worst.values()) == 0
    print("ALL EQUAL")


def compare_filters(note):
    for (w, h) in SIZES + ODD:
        a = scene(w, h) if w > 20 else rng.integers(0, 256, (h, w, 3), np.uint8)
        tight, padded = rgb32(a), rgb32(a, 7)
        cell = max(4, w // 80)
        for name in rf.FILTERS:
            if min(w, h) < 9 and name == "Pixelate":
                continue                       # the old code failed on these
            for img, adj in ((tight, {}), (padded, ADJ)):
                if name == "Pixelate" and adj and (h % cell or w % cell):
                    continue                   # the old picture shrank, which moved the vignette
                look = Look(filter=name, mirror=False, **adj)
                got = arr(native.apply(img, look))
                assert got.shape == a.shape
                note(f"filter {name}", diff(got, rp.apply_look_array(a, look).astype(np.int16), name == "Pixelate"))


def compare_rest(note):
    a = scene(320, 200)
    a[:, :256] = np.arange(256, dtype=np.uint8)[None, :, None]
    img = rgb32(a)
    for key, name in product(("brightness", "contrast", "saturation", "warmth", "vignette"), ("None", "Warm", "Comic", "Sepia")):
        for v in range(0 if key == "vignette" else -100, 101):
            look = Look(filter=name, mirror=False, **{key: v})
            note(f"slider {key}, every value", diff(arr(native.apply(img, look)), rp.apply_look_array(a, look).astype(np.int16)))
    for (w, h), m, f, r in product(SIZES[:2] + ODD, (False, True), (False, True), (0, 90, 180, 270)):
        a = scene(w, h) if w > 20 else rng.integers(0, 256, (h, w, 3), np.uint8)
        img, look = rgb32(a, 3), Look(mirror=m, flip=f, rotation=r)
        want = rp.geometry(img, look)
        note("mirror/flip/rotate", diff(arr(native.apply(img, look)), arr(want)))
        look.filter, look.contrast = "Emboss", 20
        note("mirror/flip/rotate + filter", diff(arr(native.apply(img, look)),
                                                 rp.apply_look_array(rp.qimage_to_array(want), look).astype(np.int16)))
    for (w, h) in SIZES + [(1282, 722), (642, 482)]:
        for fmt in (F.Format_YUYV, F.Format_UYVY, F.Format_NV12, F.Format_YUV420P):
            got = native.decode(video_frame(fmt, w, h), False)
            assert got is not None, (fmt, w, h)
            note(f"decode {fmt.name}", diff(arr(got), arr(video_frame(fmt, w, h).toImage())))
    for (w, h) in SIZES + ODD[:3]:
        d = jpeg_bytes(scene(w, h))
        for data, what in ((d, "JPEG"), (d[: len(d) * 2 // 3], "truncated JPEG")):
            for temporary in (False, True):
                got = native.decode(jpeg_frame(data, w, h), temporary)
                note(f"decode {what}", diff(arr(got), arr(QImage.fromData(data, "JPG"))))
    assert native.decode(jpeg_frame(b"not a jpeg" * 50, 64, 48), False) is None

    a, b = (scene(1280, 720) for _ in range(2))
    ga, gb = processing._motion_gray(rgb32(a)), processing._motion_gray(rgb32(np.roll(b, 40, 1)))
    small = rf.gray(rp.qimage_to_array(rgb32(a).scaled(160, 90))).astype(np.int16)
    note("motion grey", diff(np.frombuffer(ga, np.uint8).reshape(90, 160).astype(np.int16), small))
    na, nb = (np.frombuffer(g, np.uint8).astype(np.int16) for g in (ga, gb))
    assert math.isclose(processing.motion_level(ga, gb), float((abs(nb - na) > 28).mean()), abs_tol=1e-12)
    assert processing.motion_level(ga, gb) > 0

    x = (rng.normal(0, .2, 4801)).astype(np.float32)
    for kind, raw, f in ((0, x, x), (1, (x * 32767).clip(-32768, 32767).astype(np.int16), None),
                         (2, (x * 2**30).astype(np.int32), None), (3, (x * 127 + 128).clip(0, 255).astype(np.uint8), None)):
        f = raw if kind == 0 else (raw.astype(np.float32) - (128 if kind == 3 else 0)) / (1, 32768, 2**31, 128)[kind]
        n, s, p = native.level(raw.tobytes(), kind)
        assert n == x.size and math.isclose(s, float(np.dot(f.astype(float), f)), rel_tol=1e-6)
        assert math.isclose(p, float(abs(f).max()), rel_tol=1e-7)
    print("mic level, motion level: equal")


class jpeg_frame:
    """Stands in for a camera's MJPEG QVideoFrame, which cannot be made from Python with chosen bytes."""

    def __init__(self, data, w, h):
        self.data, self.w, self.h = data, w, h

    def pixelFormat(self): return F.Format_Jpeg
    def map(self, _): return True
    def unmap(self): pass
    def mappedBytes(self, _): return len(self.data)
    def bits(self, _): return memoryview(self.data)
    def toImage(self): return QImage.fromData(self.data, "JPG")


# QVideoFrame(frame) makes a second handle on a real frame; pass stand-ins through.
_QVF = QVideoFrame
for mod in (native, rp, processing):
    mod.QVideoFrame = type("QVideoFrameOrStandIn", (), {
        "MapMode": _QVF.MapMode, "__new__": lambda c, f: f if isinstance(f, jpeg_frame) else _QVF(f)})


def bench():
    def pair(f, g, budget=.5):
        """Best time of each, taken in turns, so other work on the machine hits both alike and drops out."""
        f(), g()
        a, b, end = [], [], time.perf_counter() + budget
        while len(a) < 4 or time.perf_counter() < end:
            for fn, t in ((f, a), (g, b), (g, b)):
                s = time.perf_counter()
                fn()
                t.append(time.perf_counter() - s)
        return f"{min(a) * 1e3:>15.1f}{min(b) * 1e3:>7.1f}"

    def old(frame, look):
        img = rp.geometry(rp.decode(frame), look)
        return rp.array_to_qimage(rp.apply_look_array(rp.qimage_to_array(img), look)) if look.needs_pixels() else img

    def filt(img, look):
        return rp.array_to_qimage(rp.apply_look_array(rp.qimage_to_array(img), look))

    print(f"{'ms per frame, best':<28}" + "".join(f"{f'{w}x{h} old':>15}{'new':>7}" for w, h in SIZES))
    a = {s: scene(*s) for s in SIZES}
    rows = {n: Look(filter=n, mirror=False) for n in list(rf.FILTERS)[1:]}
    rows["All five sliders"] = Look(mirror=False, **ADJ)
    for name, look in rows.items():
        print(f"{name:<28}" + "".join(
            pair(lambda: filt(img, look), lambda: native.apply(img, look))
            for img in (rgb32(a[s]) for s in SIZES)), flush=True)
    whole = {"whole: MJPEG+mirror": Look(), "whole: MJPEG+mirror+Warm": Look(filter="Warm"),
             "whole: MJPEG+mirror+Comic+5": Look(filter="Comic", **ADJ),
             "whole: MJPEG+rotate+Sketch": Look(filter="Sketch", rotation=90)}
    for name, look in whole.items():
        fr = [jpeg_frame(jpeg_bytes(a[s]), *s) for s in SIZES]
        print(f"{name:<28}" + "".join(
            pair(lambda: old(f, look), lambda: processing.process(f, look, 1, False)) for f in fr), flush=True)
    vals = []
    for w, h in SIZES:
        def fresh():
            return [video_frame(F.Format_YUYV, w, h) for _ in range(8)]
        for fn in (lambda f: old(f, Look()), lambda f: processing.process(f, Look(), 1, False)):
            t = []
            for f in fresh():
                s = time.perf_counter()
                fn(f)
                t.append(time.perf_counter() - s)
            vals.append(min(t) * 1e3)
    print(f"{'whole: YUYV+mirror':<28}" + "".join(f"{o:>15.1f}{n:>7.1f}" for o, n in zip(vals[::2], vals[1::2])))


bench() if "--bench" in sys.argv else compare(next(iter(sys.argv[1:]), "").lstrip("-"))
