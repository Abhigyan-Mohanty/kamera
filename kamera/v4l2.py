"""Minimal pure-Python V4L2 helpers (no v4l2-ctl needed).

Enumerates capture devices, their pixel formats / frame sizes / frame rates,
and exposes the hardware controls (brightness, exposure, focus, ...) through
ioctl calls on the device node.
"""
from __future__ import annotations

import fcntl
import glob
import os
import struct
from dataclasses import dataclass, field

# ---- ioctl request numbers -------------------------------------------------

def _ioc(direction: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord("V") << 8) | nr

_IOR, _IOWR = 2, 3

VIDIOC_QUERYCAP = _ioc(_IOR, 0, 104)
VIDIOC_ENUM_FMT = _ioc(_IOWR, 2, 64)
VIDIOC_G_CTRL = _ioc(_IOWR, 27, 8)
VIDIOC_S_CTRL = _ioc(_IOWR, 28, 8)
VIDIOC_QUERYCTRL = _ioc(_IOWR, 36, 68)
VIDIOC_QUERYMENU = _ioc(_IOWR, 37, 44)
VIDIOC_ENUM_FRAMESIZES = _ioc(_IOWR, 74, 44)
VIDIOC_ENUM_FRAMEINTERVALS = _ioc(_IOWR, 75, 52)

V4L2_CAP_VIDEO_CAPTURE = 0x00000001
V4L2_CAP_DEVICE_CAPS = 0x80000000
V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_CTRL_FLAG_NEXT_CTRL = 0x80000000

CTRL_INTEGER, CTRL_BOOLEAN, CTRL_MENU, CTRL_BUTTON = 1, 2, 3, 4
CTRL_CLASS, CTRL_INTEGER_MENU = 6, 9
FLAG_DISABLED, FLAG_READ_ONLY, FLAG_INACTIVE = 0x1, 0x4, 0x10


def fourcc_str(code: int) -> str:
    return "".join(chr((code >> (8 * i)) & 0xFF) for i in range(4)).strip()


def _cstr(raw: bytes) -> str:
    return raw.split(b"\0", 1)[0].decode(errors="replace")


@dataclass
class Mode:
    fourcc: str
    width: int
    height: int
    fps: float

    def label(self) -> str:
        return f"{self.width}×{self.height} @ {self.fps:g} fps ({self.fourcc})"

    def key(self) -> str:
        return f"{self.fourcc}:{self.width}x{self.height}@{self.fps:g}"


@dataclass
class Device:
    path: str
    name: str
    modes: list[Mode] = field(default_factory=list)

    @property
    def index(self) -> int:
        return int(self.path.replace("/dev/video", ""))

    def best_mode(self) -> Mode | None:
        """Largest resolution up to 1080p that still runs at >= 24 fps."""
        if not self.modes:
            return None
        good = [m for m in self.modes if m.fps >= 24 and m.width <= 1920]
        pool = good or self.modes
        return max(pool, key=lambda m: (m.width * m.height, m.fps, m.fourcc == "MJPG"))


@dataclass
class Control:
    id: int
    name: str
    type: int
    minimum: int
    maximum: int
    step: int
    default: int
    flags: int
    menu: dict[int, str] = field(default_factory=dict)

    @property
    def inactive(self) -> bool:
        return bool(self.flags & (FLAG_INACTIVE | FLAG_READ_ONLY))


def _open(path: str) -> int:
    return os.open(path, os.O_RDWR | os.O_NONBLOCK)


def _enum_modes(fd: int) -> list[Mode]:
    modes: list[Mode] = []
    fi = 0
    while True:
        buf = bytearray(struct.pack("III32sII12x", fi, V4L2_BUF_TYPE_VIDEO_CAPTURE, 0, b"", 0, 0))
        try:
            fcntl.ioctl(fd, VIDIOC_ENUM_FMT, buf, True)
        except OSError:
            break
        pixfmt = struct.unpack_from("I", buf, 44)[0]
        si = 0
        while True:
            sbuf = bytearray(struct.pack("III24x8x", si, pixfmt, 0))
            try:
                fcntl.ioctl(fd, VIDIOC_ENUM_FRAMESIZES, sbuf, True)
            except OSError:
                break
            stype = struct.unpack_from("I", sbuf, 8)[0]
            if stype != 1:  # only discrete sizes (what UVC webcams report)
                break
            w, h = struct.unpack_from("II", sbuf, 12)
            ii = 0
            rates: set[float] = set()
            while True:
                ibuf = bytearray(struct.pack("IIIII24x8x", ii, pixfmt, w, h, 0))
                try:
                    fcntl.ioctl(fd, VIDIOC_ENUM_FRAMEINTERVALS, ibuf, True)
                except OSError:
                    break
                itype = struct.unpack_from("I", ibuf, 16)[0]
                num, den = struct.unpack_from("II", ibuf, 20)
                if num:
                    rates.add(round(den / num, 2))
                if itype != 1:
                    break
                ii += 1
            for r in sorted(rates or {30.0}, reverse=True):
                modes.append(Mode(fourcc_str(pixfmt), w, h, r))
            si += 1
        fi += 1
    return modes


def list_devices() -> list[Device]:
    devices: list[Device] = []
    for path in sorted(glob.glob("/dev/video*"), key=lambda p: int(p[10:]) if p[10:].isdigit() else 999):
        if not path[10:].isdigit():
            continue
        try:
            fd = _open(path)
        except OSError:
            continue
        try:
            buf = bytearray(104)
            fcntl.ioctl(fd, VIDIOC_QUERYCAP, buf, True)
            card = _cstr(buf[16:48])
            caps, dcaps = struct.unpack_from("II", buf, 84)
            effective = dcaps if caps & V4L2_CAP_DEVICE_CAPS else caps
            if not effective & V4L2_CAP_VIDEO_CAPTURE:
                continue  # metadata / output node
            modes = _enum_modes(fd)
            if not modes:
                continue
            devices.append(Device(path, card or path, modes))
        except OSError:
            continue
        finally:
            os.close(fd)
    return devices


class Controls:
    """Hardware controls of a device; keeps its own fd open."""

    def __init__(self, path: str):
        self.path = path
        self.fd = _open(path)

    def close(self) -> None:
        try:
            os.close(self.fd)
        except OSError:
            pass

    def query(self, cid: int) -> Control | None:
        buf = bytearray(struct.pack("II32siiiiI8x", cid, 0, b"", 0, 0, 0, 0, 0))
        try:
            fcntl.ioctl(self.fd, VIDIOC_QUERYCTRL, buf, True)
        except OSError:
            return None
        return self._parse(buf)

    def _parse(self, buf: bytearray) -> Control:
        cid, ctype = struct.unpack_from("II", buf, 0)
        name = _cstr(buf[8:40])
        mn, mx, step, default, flags = struct.unpack_from("iiiiI", buf, 40)
        c = Control(cid, name, ctype, mn, mx, step, default, flags)
        if ctype in (CTRL_MENU, CTRL_INTEGER_MENU):
            for i in range(mn, mx + 1):
                mbuf = bytearray(struct.pack("=II32sI", cid, i, b"", 0))
                try:
                    fcntl.ioctl(self.fd, VIDIOC_QUERYMENU, mbuf, True)
                except OSError:
                    continue
                if ctype == CTRL_MENU:
                    c.menu[i] = _cstr(mbuf[8:40])
                else:
                    c.menu[i] = str(struct.unpack_from("=q", mbuf, 8)[0])
        return c

    def list(self) -> list[Control]:
        out: list[Control] = []
        cid = V4L2_CTRL_FLAG_NEXT_CTRL
        while True:
            buf = bytearray(struct.pack("II32siiiiI8x", cid, 0, b"", 0, 0, 0, 0, 0))
            try:
                fcntl.ioctl(self.fd, VIDIOC_QUERYCTRL, buf, True)
            except OSError:
                break
            c = self._parse(buf)
            cid = c.id | V4L2_CTRL_FLAG_NEXT_CTRL
            if c.flags & FLAG_DISABLED or c.type in (CTRL_CLASS,):
                continue
            if c.type not in (CTRL_INTEGER, CTRL_BOOLEAN, CTRL_MENU, CTRL_INTEGER_MENU, CTRL_BUTTON):
                continue
            out.append(c)
        return out

    def get(self, cid: int) -> int | None:
        buf = bytearray(struct.pack("Ii", cid, 0))
        try:
            fcntl.ioctl(self.fd, VIDIOC_G_CTRL, buf, True)
        except OSError:
            return None
        return struct.unpack_from("i", buf, 4)[0]

    def set(self, cid: int, value: int) -> bool:
        buf = bytearray(struct.pack("Ii", cid, int(value)))
        try:
            fcntl.ioctl(self.fd, VIDIOC_S_CTRL, buf, True)
            return True
        except OSError:
            return False
