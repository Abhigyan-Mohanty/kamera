//! C ABI used by kamera/native.py. Every function returns 0 (or a value) on success and a
//! negative number if it cannot do the job, in which case the caller falls back to Qt/numpy.

mod fx;
mod jpeg;
#[rustfmt::skip]
mod tables;

use fx::{Dst, Look, Src, Yuv};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::slice::from_raw_parts;

const BAD: i32 = -1;

fn guard(f: impl FnOnce() -> bool) -> i32 {
    match catch_unwind(AssertUnwindSafe(f)) { Ok(true) => 0, _ => BAD }
}

fn image(p: *const u8, w: i32, h: i32, stride: i32) -> Option<Src> {
    let ok = !p.is_null() && p as usize % 4 == 0 && stride % 4 == 0 && w > 0 && h > 0 && stride as i64 >= w as i64 * 4;
    ok.then(|| Src { p: p.cast(), w: w as usize, h: h as usize, stride: stride as usize / 4 })
}
fn target(p: *mut u8, w: i32, h: i32, stride: i32) -> Option<Dst> {
    image(p, w, h, stride).map(|s| Dst { p: p.cast(), w: s.w, h: s.h, stride: s.stride })
}

/// Bumped whenever a signature below changes.
#[no_mangle]
pub extern "C" fn km_abi() -> i32 { 1 }

/// # Safety
/// `src` and `dst` are RGB32 images of the given sizes that do not overlap.
#[no_mangle]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn km_apply(src: *const u8, w: i32, h: i32, stride: i32,
                                  dst: *mut u8, dw: i32, dh: i32, dstride: i32, look: *const Look) -> i32 {
    guard(|| match (image(src, w, h, stride), target(dst, dw, dh, dstride)) {
        (Some(s), Some(d)) => fx::apply(s, d, &*look),
        _ => false,
    })
}

/// # Safety
/// `data` is `len` readable bytes.
#[no_mangle]
pub unsafe extern "C" fn km_jpeg_size(data: *const u8, len: usize, w: *mut i32, h: *mut i32) -> i32 {
    guard(|| jpeg::size(from_raw_parts(data, len)).map(|s| (*w, *h) = s).is_some())
}

/// # Safety
/// `dst` is an RGB32 image of the size km_jpeg_size gave for the same data.
#[no_mangle]
pub unsafe extern "C" fn km_jpeg_decode(data: *const u8, len: usize, dst: *mut u8, w: i32, h: i32, stride: i32) -> i32 {
    guard(|| target(dst, w, h, stride).is_some() && jpeg::decode(from_raw_parts(data, len), dst, w, h, stride))
}

/// Raw camera frame to RGB32. `kind`: 0 YUYV, 1 UYVY, 2 NV12, 3 YUV420P (I420).
///
/// # Safety
/// The planes hold a full frame at the given strides; `dst` is a w x h RGB32 image.
#[no_mangle]
#[allow(clippy::too_many_arguments)]
pub unsafe extern "C" fn km_yuv(kind: i32, p0: *const u8, s0: i32, p1: *const u8, s1: i32, p2: *const u8,
                                w: i32, h: i32, dst: *mut u8, dstride: i32) -> i32 {
    guard(|| {
        let Some(d) = target(dst, w, h, dstride) else { return false };
        let (a, b) = (s0 as usize, s1 as usize);
        let short = if kind < 2 { s0 < 2 * w } else { s0 < w || h % 2 != 0 || p1.is_null() || s1 < if kind == 2 { w } else { w / 2 } };
        if w % 2 != 0 || p0.is_null() || short { return false; }
        let packed = |y: usize, u: usize| Yuv { y: p0.add(y), y_stride: a, y_step: 2, u: p0.add(u), v: p0.add(u + 2),
                                                c_stride: a, c_step: 4, half: false };
        fx::yuv(match kind {
            0 => packed(0, 1),
            1 => packed(1, 0),
            2 => Yuv { y: p0, y_stride: a, y_step: 1, u: p1, v: p1.add(1), c_stride: b, c_step: 2, half: true },
            3 if !p2.is_null() => Yuv { y: p0, y_stride: a, y_step: 1, u: p1, v: p2, c_stride: b, c_step: 1, half: true },
            _ => return false,
        }, d);
        true
    })
}

/// # Safety
/// `src` is an RGB32 image, `dst` has w * h bytes.
#[no_mangle]
pub unsafe extern "C" fn km_gray(src: *const u8, w: i32, h: i32, stride: i32, dst: *mut u8) -> i32 {
    guard(|| image(src, w, h, stride).map(|s| fx::gray(s, std::slice::from_raw_parts_mut(dst, s.w * s.h))).is_some())
}

/// # Safety
/// `a` and `b` are `n` bytes each.
#[no_mangle]
pub unsafe extern "C" fn km_motion(a: *const u8, b: *const u8, n: usize) -> f64 {
    fx::motion(from_raw_parts(a, n), from_raw_parts(b, n))
}

/// Sum of squares and peak of audio samples scaled to -1..1. `kind`: 0 f32, 1 i16, 2 i32, 3 u8.
/// Returns the number of samples.
///
/// # Safety
/// `data` is `len` readable bytes.
#[no_mangle]
pub unsafe extern "C" fn km_level(data: *const u8, len: usize, kind: i32, sum: *mut f64, peak: *mut f32) -> i64 {
    let d = from_raw_parts(data, len);
    fn run<const N: usize>(d: &[u8], f: impl Fn([u8; N]) -> f32) -> (f64, f32, i64) {
        let (mut s, mut p) = (0.0, 0.0f32);
        for c in d.chunks_exact(N) {
            let v = f(c.try_into().unwrap_or([0; N]));
            s += v as f64 * v as f64;
            p = p.max(v.abs());
        }
        (s, p, (d.len() / N) as i64)
    }
    let (s, p, n) = match kind {
        0 => run(d, f32::from_ne_bytes),
        1 => run(d, |b| i16::from_ne_bytes(b) as f32 / 32768.0),
        2 => run(d, |b| i32::from_ne_bytes(b) as f32 / 2147483648.0),
        3 => run(d, |[b]| (b as f32 - 128.0) / 128.0),
        _ => return BAD as i64,
    };
    (*sum, *peak) = (s, p);
    n
}
