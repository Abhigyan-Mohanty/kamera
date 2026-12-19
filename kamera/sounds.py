"""Tiny UI sounds, synthesised once into the cache dir (stdlib + Qt only)."""
from __future__ import annotations

import math
import os
import random
import struct
import wave

from PySide6.QtCore import QStandardPaths, QUrl
from PySide6.QtMultimedia import QSoundEffect

RATE = 44100


def _write(path: str, samples: list[float]) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1, min(1, s)) * 30000)) for s in samples))


def _tone(freqs, dur, vol=0.35):
    n = int(RATE * dur)
    out = []
    for i in range(n):
        t = i / RATE
        env = min(1.0, i / 300) * (1 - i / n) ** 2
        out.append(vol * env * sum(math.sin(2 * math.pi * f * t) for f in freqs) / len(freqs))
    return out


def _shutter():
    rnd = random.Random(7)
    out = []
    for burst, gap in ((0.022, 0.045), (0.03, 0.0)):
        n = int(RATE * burst)
        out += [0.7 * rnd.uniform(-1, 1) * (1 - i / n) ** 3 for i in range(n)]
        out += [0.0] * int(RATE * gap)
    return out


SOUNDS = {
    "shutter": _shutter,
    "tick": lambda: _tone([1320], 0.07, 0.3),
    "rec_start": lambda: _tone([660], 0.09) + _tone([990], 0.14),
    "rec_stop": lambda: _tone([990], 0.09) + _tone([660], 0.14),
}


class Sounds:
    def __init__(self, parent=None):
        base = os.path.join(QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.CacheLocation), "sounds")
        os.makedirs(base, exist_ok=True)
        self.enabled = True
        self._fx: dict[str, QSoundEffect] = {}
        for name, gen in SOUNDS.items():
            path = os.path.join(base, f"{name}.wav")
            if not os.path.exists(path):
                _write(path, gen())
            fx = QSoundEffect(parent)
            fx.setSource(QUrl.fromLocalFile(path))
            fx.setVolume(0.6)
            self._fx[name] = fx

    def play(self, name: str) -> None:
        if self.enabled and name in self._fx:
            self._fx[name].play()
