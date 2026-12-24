"""Image filters and adjustments in numpy: the fallback when the native library
(native/src/fx.rs) is missing, and the reference it is tested against.

All functions take and return an RGB uint8 array of shape (h, w, 3).
Most work is done with 256-entry lookup tables and integer maths so a
720p frame stays well inside a 30 fps budget.
"""
from __future__ import annotations

from functools import lru_cache

import numpy as np

_I = np.arange(256, dtype=np.float32)


def _lut(x) -> np.ndarray:
    return np.clip(x, 0, 255).astype(np.uint8)


def apply_luts(a: np.ndarray, r: np.ndarray, g: np.ndarray, b: np.ndarray) -> np.ndarray:
    if r is g and g is b:
        return r[a]
    out = np.empty_like(a)
    out[..., 0] = r[a[..., 0]]
    out[..., 1] = g[a[..., 1]]
    out[..., 2] = b[a[..., 2]]
    return out


def gray(a: np.ndarray) -> np.ndarray:
    """Rec.601 luma as uint8."""
    g = a[..., 0].astype(np.uint16) * 77
    g += a[..., 1].astype(np.uint16) * 150
    g += a[..., 2].astype(np.uint16) * 29
    return (g >> 8).astype(np.uint8)


def _gray_to_rgb(g: np.ndarray, lut3: np.ndarray | None = None) -> np.ndarray:
    if lut3 is None:
        return np.repeat(g[:, :, None], 3, axis=2)
    return lut3[g]


def saturate(a: np.ndarray, amount: float) -> np.ndarray:
    """amount: 1.0 = unchanged, 0 = grey, up to 2 = very colourful."""
    k = np.int16(round(min(max(amount, 0.0), 2.0) * 64))
    g = gray(a).astype(np.int16)[:, :, None]
    d = a.astype(np.int16)
    d -= g
    d *= k
    d >>= 6
    d += g
    np.clip(d, 0, 255, out=d)
    return d.astype(np.uint8)


def _grad(g: np.ndarray) -> np.ndarray:
    """Cheap gradient magnitude (|dx| + |dy|) as int16."""
    g = g.astype(np.int16)
    m = np.zeros_like(g)
    m[:, 1:-1] = np.abs(g[:, 2:] - g[:, :-2])
    m[1:-1, :] += np.abs(g[2:, :] - g[:-2, :])
    return m


# ---- lookup tables ---------------------------------------------------------

_WARM = (_lut(_I * 1.12), _lut(_I * 1.02), _lut(_I * 0.86))
_COOL = (_lut(_I * 0.88), _lut(_I), _lut(_I * 1.15))
_NOIR = _lut((_I - 128) * 1.7 + 118)
_SEPIA = np.stack([_lut(_I * 1.07 + 12), _lut(_I * 0.95 + 4), _lut(_I * 0.74)], axis=1)
_VINTAGE = (_lut((_I * 1.08 + 18) * 0.86 + 22), _lut((_I * 0.98 + 10) * 0.86 + 20),
            _lut((_I * 0.80 + 24) * 0.86 + 20))
_POSTER = _lut((_I // 64) * 85)
_COMIC = _lut((_I // 48) * 48 + 24)
_S = 1 / (1 + np.exp(-(_I - 128) / 32))
_VIVID_CURVE = _lut((_S - _S[0]) / (_S[-1] - _S[0]) * 255 * 0.85 + _I * 0.15)


def _thermal_lut() -> np.ndarray:
    stops = np.array([
        [0, 0, 4], [40, 11, 84], [101, 21, 110], [159, 42, 99],
        [212, 72, 66], [245, 125, 21], [250, 193, 39], [252, 255, 164],
    ], dtype=np.float32)
    x = np.linspace(0, len(stops) - 1, 256)
    lo = np.floor(x).astype(int)
    hi = np.minimum(lo + 1, len(stops) - 1)
    t = (x - lo)[:, None]
    return (stops[lo] * (1 - t) + stops[hi] * t).astype(np.uint8)


_THERMAL = _thermal_lut()


# ---- filters ---------------------------------------------------------------

def f_vivid(a):
    a = saturate(a, 1.45)
    return apply_luts(a, _VIVID_CURVE, _VIVID_CURVE, _VIVID_CURVE)


def f_warm(a):
    return apply_luts(a, *_WARM)


def f_cool(a):
    return apply_luts(a, *_COOL)


def f_vintage(a):
    return apply_luts(saturate(a, 0.75), *_VINTAGE)


def f_mono(a):
    return _gray_to_rgb(gray(a))


def f_noir(a):
    return _gray_to_rgb(_NOIR[gray(a)])


def f_sepia(a):
    return _SEPIA[gray(a)]


def f_thermal(a):
    return _THERMAL[gray(a)]


def f_invert(a):
    return 255 - a


def f_posterize(a):
    return apply_luts(a, _POSTER, _POSTER, _POSTER)


def f_edges(a):
    m = _grad(gray(a))
    return _gray_to_rgb(np.minimum(m * 3, 255).astype(np.uint8))


def f_emboss(a):
    g = gray(a).astype(np.int16)
    out = np.full_like(g, 128)
    out[1:, 1:] = 128 + (g[1:, 1:] - g[:-1, :-1]) * 2
    return _gray_to_rgb(np.clip(out, 0, 255).astype(np.uint8))


def f_sketch(a):
    g = gray(a)
    m = _grad(g)
    ink = np.clip(255 - m * 4, 0, 255).astype(np.uint8)
    paper = (g >> 3) + 224          # very light shading from the original
    return _gray_to_rgb(np.minimum(ink, paper))


def f_comic(a):
    out = apply_luts(saturate(a, 1.3), _COMIC, _COMIC, _COMIC)
    out[_grad(gray(a)) > 60] = 16
    return out


def f_pixelate(a):
    h, w = a.shape[:2]
    s = max(4, w // 80)
    # a last cell cut off before its middle repeats its neighbour, so the size never changes
    ys, xs = (np.arange((n + s - 1) // s).clip(max=max(0, n - s // 2 - 1) // s) * s + s // 2 for n in (h, w))
    small = a[ys.clip(max=h - 1)][:, xs.clip(max=w - 1)]
    big = np.repeat(np.repeat(small, s, axis=0), s, axis=1)
    return np.ascontiguousarray(big[:h, :w])


def f_mirror_world(a):
    w = a.shape[1]
    out = a.copy()
    half = w // 2
    out[:, w - half:] = a[:, :half][:, ::-1]
    return out


def f_softglow(a):
    h, w = a.shape[:2]
    small = a[::8, ::8].astype(np.uint16)
    # 3x3 box blur on the small image (cheap) for a dreamy halo
    p = np.pad(small, ((1, 1), (1, 1), (0, 0)), mode="edge")
    blur = sum(p[y:y + small.shape[0], x:x + small.shape[1]] for y in range(3) for x in range(3)) // 9
    big = np.repeat(np.repeat(blur, 8, axis=0), 8, axis=1)[:h, :w]
    # screen blend at 55%
    inv = (255 - a.astype(np.uint16)) * (255 - ((big * 140) >> 8))
    return (255 - (inv >> 8)).astype(np.uint8)


FILTERS: dict[str, object] = {
    "None": None,
    "Vivid": f_vivid,
    "Warm": f_warm,
    "Cool": f_cool,
    "Vintage": f_vintage,
    "Soft glow": f_softglow,
    "Mono": f_mono,
    "Noir": f_noir,
    "Sepia": f_sepia,
    "Sketch": f_sketch,
    "Comic": f_comic,
    "Thermal": f_thermal,
    "Posterize": f_posterize,
    "Edges": f_edges,
    "Emboss": f_emboss,
    "Invert": f_invert,
    "Pixelate": f_pixelate,
    "Mirror world": f_mirror_world,
}


# ---- adjustments -----------------------------------------------------------

@lru_cache(maxsize=32)
def _adjust_luts(brightness: int, contrast: int, warmth: int):
    x = _I.copy()
    if contrast:
        x = (x - 128.0) * (1.0 + contrast / 100.0) + 128.0
    if brightness:
        x = x + brightness * 1.28
    t = warmth / 100.0
    return (_lut(x * (1 + 0.12 * t)), _lut(x), _lut(x * (1 - 0.15 * t)))


@lru_cache(maxsize=4)
def _vignette_mask(h: int, w: int, strength: int) -> np.ndarray:
    y = (np.arange(h, dtype=np.float32) - h / 2) / (h / 2)
    x = (np.arange(w, dtype=np.float32) - w / 2) / (w / 2)
    d = np.sqrt(y[:, None] ** 2 + x[None, :] ** 2) / np.sqrt(2)
    m = 1.0 - (np.clip(d, 0, 1) ** 2) * (strength / 100.0) * 0.9
    return (m * 256).astype(np.uint16)[:, :, None]


def adjust(a: np.ndarray, brightness: int, contrast: int, saturation: int,
           warmth: int, vignette: int) -> np.ndarray:
    """Values are -100..100 (vignette 0..100). 0 means untouched."""
    if saturation:
        a = saturate(a, 1.0 + saturation / 100.0)
    if brightness or contrast or warmth:
        a = apply_luts(a, *_adjust_luts(brightness, contrast, warmth))
    if vignette:
        h, w = a.shape[:2]
        a = ((a.astype(np.uint16) * _vignette_mask(h, w, vignette)) >> 8).astype(np.uint8)
    return a
