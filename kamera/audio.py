"""Microphones: discovery (incl. external / jack-plug detection) and level metering."""
from __future__ import annotations

import json
import math
import re
import shutil
from dataclasses import dataclass

from PySide6.QtCore import QObject, QProcess, QTimer, Signal
from PySide6.QtMultimedia import QAudioDevice, QAudioFormat, QAudioSource, QMediaDevices

from . import native

if native.lib is None:
    import numpy as np

AUTO = "auto"          # prefer an external mic, else the system default
DEFAULT = ""           # whatever the system default is

_EXTERNAL_WORDS = re.compile(r"usb|bluez|bluetooth|headset|headphone|external|line[ -]?in|jack|webcam|\bmic2\b",
                             re.IGNORECASE)


@dataclass
class Mic:
    device: QAudioDevice
    id: str
    name: str
    external: bool
    plugged: bool = True


class MicDirectory(QObject):
    """Lists microphones and notices when they are plugged/unplugged.

    Qt reports devices appearing/disappearing (USB, Bluetooth). A 3.5 mm jack
    usually doesn't create a new device: the port just becomes available. When
    `pactl` is around we poll port availability to catch that too.
    """

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._media = QMediaDevices(self)
        self._media.audioInputsChanged.connect(self._refresh_ports)
        self._ports: dict[str, dict] = {}        # source name -> {"avail":..., "bus":...}
        self._pactl = shutil.which("pactl")
        self._proc: QProcess | None = None
        self._poll = QTimer(self, interval=2500, timeout=self._refresh_ports)
        self._refresh_ports()

    def set_polling(self, on: bool):
        if on and self._pactl and not self._poll.isActive():
            self._poll.start()
        elif not on:
            self._poll.stop()

    def _refresh_ports(self):
        if not self._pactl:
            self.changed.emit()
            return
        if self._proc is not None:
            return
        p = QProcess(self)
        p.finished.connect(lambda *_: self._parse(p))
        self._proc = p
        p.start(self._pactl, ["-f", "json", "list", "sources"])

    def _parse(self, p: QProcess):
        self._proc = None
        out = bytes(p.readAllStandardOutput()).decode(errors="replace")
        p.deleteLater()
        ports = {}
        try:
            for s in json.loads(out):
                name = s.get("name", "")
                active = s.get("active_port")
                avail = next((pt.get("availability") for pt in s.get("ports", [])
                              if pt.get("name") == active), None)
                props = s.get("properties", {})
                ports[name] = {"avail": avail, "bus": props.get("device.bus"),
                               "form": props.get("device.form_factor"), "port": active or ""}
        except (ValueError, TypeError, AttributeError):
            ports = {}
        if ports != self._ports or not self._ports:
            self._ports = ports
            self.changed.emit()

    def mics(self) -> list[Mic]:
        out = []
        for d in QMediaDevices.audioInputs():
            did = bytes(d.id()).decode(errors="replace")
            if did.endswith(".monitor"):
                continue
            info = self._ports.get(did, {})
            avail = info.get("avail")
            external = bool(
                info.get("bus") in ("usb", "bluetooth")
                or info.get("form") in ("headset", "headphone", "webcam", "microphone")
                or _EXTERNAL_WORDS.search(d.description())
                or _EXTERNAL_WORDS.search(did)
                or avail == "available")              # jack-sensed port = plugged-in device
            plugged = avail != "not available"
            out.append(Mic(d, did, d.description(), external, plugged))
        return out

    def resolve(self, choice: str) -> Mic | None:
        mics = self.mics()
        if choice not in (AUTO, DEFAULT):
            m = next((m for m in mics if m.id == choice and m.plugged), None)
            if m:
                return m
            choice = AUTO                             # picked mic is gone: be helpful
        if choice == AUTO:
            ext = [m for m in mics if m.external and m.plugged]
            if ext:
                # prefer USB/Bluetooth over the jack, which is usually the cheapest mic
                ext.sort(key=lambda m: 0 if re.search(r"usb|bluez", m.id, re.I) else 1)
                return ext[0]
        default = QMediaDevices.defaultAudioInput()
        if default.isNull():
            return mics[0] if mics else None
        did = bytes(default.id()).decode(errors="replace")
        return next((m for m in mics if m.id == did), Mic(default, did, default.description(), False))


def level_to_meter(rms: float) -> float:
    """Linear RMS (0..1) -> 0..1 meter on a -60..0 dBFS scale."""
    if rms <= 1e-6:
        return 0.0
    return min(1.0, max(0.0, (20 * math.log10(rms) + 60) / 60))


class MicMonitor(QObject):
    """Reads a microphone and reports its level ~30 times a second."""

    level = Signal(float, float)   # meter (0..1, after gain), peak (0..1, after gain)
    failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.gain = 1.0
        self._src: QAudioSource | None = None
        self._io = None
        self._fmt: QAudioFormat | None = None
        self._rms_acc = 0.0
        self._n_acc = 0
        self._peak = 0.0
        self._tick = QTimer(self, interval=33, timeout=self._emit)
        self.device_id = None

    @property
    def running(self) -> bool:
        return self._src is not None

    def start(self, device: QAudioDevice):
        did = bytes(device.id()).decode(errors="replace")
        if self.running and did == self.device_id:
            return
        self.stop()
        fmt = QAudioFormat()
        fmt.setSampleRate(48000)
        fmt.setChannelCount(1)
        fmt.setSampleFormat(QAudioFormat.SampleFormat.Float)
        if not device.isFormatSupported(fmt):
            fmt = device.preferredFormat()
        self._fmt = fmt
        src = QAudioSource(device, fmt, self)
        src.setBufferSize(4096 * max(1, fmt.bytesPerFrame()))
        io = src.start()
        if io is None:
            self.failed.emit(f"Couldn't open {device.description()}")
            src.deleteLater()
            return
        io.readyRead.connect(self._read)
        self._src, self._io, self.device_id = src, io, did
        self._tick.start()

    def stop(self):
        self._tick.stop()
        if self._src is not None:
            self._src.stop()
            self._src.deleteLater()
        self._src = self._io = None
        self.device_id = None
        self._rms_acc, self._n_acc, self._peak = 0.0, 0, 0.0
        self.level.emit(0.0, 0.0)

    def _read(self):
        if self._io is None:
            return
        data = self._io.readAll().data()
        if not data:
            return
        sf = self._fmt.sampleFormat()
        if native.lib:
            kind = {QAudioFormat.SampleFormat.Float: 0, QAudioFormat.SampleFormat.Int16: 1,
                    QAudioFormat.SampleFormat.Int32: 2}.get(sf, 3)
            n, total, peak = native.level(data, kind)
            if n > 0:
                self._rms_acc += total
                self._n_acc += n
                self._peak = max(self._peak, peak)
            return
        if sf == QAudioFormat.SampleFormat.Float:
            a = np.frombuffer(data, np.float32)
        elif sf == QAudioFormat.SampleFormat.Int16:
            a = np.frombuffer(data, np.int16).astype(np.float32) / 32768.0
        elif sf == QAudioFormat.SampleFormat.Int32:
            a = np.frombuffer(data, np.int32).astype(np.float32) / 2147483648.0
        else:  # UInt8
            a = (np.frombuffer(data, np.uint8).astype(np.float32) - 128.0) / 128.0
        if a.size == 0:
            return
        self._rms_acc += float(np.dot(a, a))
        self._n_acc += a.size
        self._peak = max(self._peak, float(np.abs(a).max()))

    def _emit(self):
        if self._n_acc:
            rms = math.sqrt(self._rms_acc / self._n_acc) * self.gain
            self.level.emit(level_to_meter(rms), min(1.0, self._peak * self.gain))
            self._rms_acc, self._n_acc, self._peak = 0.0, 0, 0.0
