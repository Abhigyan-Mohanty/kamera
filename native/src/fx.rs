//! Filters, adjustments, mirror/flip/rotate and YUV conversion on 32-bit pixels
//! (0xffRRGGBB, i.e. QImage::Format_RGB32). Results equal the numpy versions in
//! kamera/filters.py bit for bit.
//!
//! Every output row is produced start to finish while it sits in L1 cache, so a
//! frame crosses main memory once however many effects are on. Rows are split
//! over a small thread pool. The loops are written so LLVM vectorises them; each
//! is compiled for AVX2 and for the baseline CPU and picked at run time.

use crate::tables as t;
use rayon::prelude::*;
use std::sync::{Arc, Mutex, OnceLock};

const OPAQUE: u32 = 0xff00_0000;

#[repr(C)]
#[derive(Clone, Copy, Default)]
pub struct Look {
    pub filter: i32,
    pub brightness: i32,
    pub contrast: i32,
    pub saturation: i32,
    pub warmth: i32,
    pub vignette: i32,
    pub mirror: i32,
    pub flip: i32,
    pub rotation: i32,
}

/// Order of `FILTERS` in kamera/filters.py.
#[derive(Clone, Copy, PartialEq, Debug)]
#[repr(i32)]
enum Filter {
    None, Vivid, Warm, Cool, Vintage, SoftGlow, Mono, Noir, Sepia, Sketch, Comic, Thermal,
    Posterize, Edges, Emboss, Invert, Pixelate, MirrorWorld,
}

impl Filter {
    fn from_id(i: i32) -> Option<Filter> {
        use Filter::*;
        [None, Vivid, Warm, Cool, Vintage, SoftGlow, Mono, Noir, Sepia, Sketch, Comic, Thermal,
         Posterize, Edges, Emboss, Invert, Pixelate, MirrorWorld].get(usize::try_from(i).ok()?).copied()
    }
}

/// An image in memory that outlives the call. Strides are in pixels.
#[derive(Clone, Copy)]
pub struct Src { pub p: *const u32, pub w: usize, pub h: usize, pub stride: usize }
#[derive(Clone, Copy)]
pub struct Dst { pub p: *mut u32, pub w: usize, pub h: usize, pub stride: usize }
unsafe impl Send for Src {}
unsafe impl Sync for Src {}
unsafe impl Send for Dst {}
unsafe impl Sync for Dst {}

impl Src {
    #[inline(always)]
    fn row(&self, y: usize) -> &[u32] {
        assert!(y < self.h);
        unsafe { std::slice::from_raw_parts(self.p.add(y * self.stride), self.w) }
    }
}
impl Dst {
    /// Caller must not hold two overlapping rows: each row belongs to one task.
    #[inline(always)]
    #[allow(clippy::mut_from_ref)]
    unsafe fn row(&self, y: usize) -> &mut [u32] {
        assert!(y < self.h);
        std::slice::from_raw_parts_mut(self.p.add(y * self.stride), self.w)
    }
    /// x and y must be inside the image, and the pixel must belong to the calling task.
    #[inline(always)]
    unsafe fn put(&self, x: usize, y: usize, c: u32) { *self.p.add(y * self.stride + x) = c; }
}

/// Source seen through mirror/flip.
#[derive(Clone, Copy)]
struct View { s: Src, mirror: bool, flip: bool }

impl View {
    #[inline(always)]
    fn src_row(&self, y: usize) -> &[u32] {
        self.s.row(if self.flip { self.s.h - 1 - y } else { y })
    }
    #[inline(always)]
    fn load<'a>(&'a self, y: usize, tmp: &'a mut [u32]) -> &'a [u32] {
        let r = self.src_row(y);
        if !self.mirror { return r; }
        reverse(r, tmp);
        tmp
    }
    #[inline(always)]
    fn px(&self, x: usize, y: usize) -> u32 {
        self.src_row(y)[if self.mirror { self.s.w - 1 - x } else { x }]
    }
}

fn pool() -> &'static rayon::ThreadPool {
    static P: OnceLock<rayon::ThreadPool> = OnceLock::new();
    P.get_or_init(|| {
        let n = std::thread::available_parallelism().map_or(2, |n| n.get()).min(4);
        rayon::ThreadPoolBuilder::new().num_threads(n)
            .thread_name(|i| format!("kamera-px{i}")).build().expect("thread pool")
    })
}

/// Runs `f(y0, y1)` over all rows, in parallel when the frame is big enough to pay for it.
fn strips(w: usize, h: usize, f: impl Fn(usize, usize) + Sync) {
    if w * h < 120_000 { return f(0, h); }
    let n = 16.min(h);
    pool().install(|| (0..n).into_par_iter().for_each(|i| f(h * i / n, h * (i + 1) / n)));
}

fn avx2() -> bool {
    #[cfg(target_arch = "x86_64")]
    {
        // KAMERA_NO_AVX2 lets the tests cover the plain build too.
        static A: OnceLock<bool> = OnceLock::new();
        *A.get_or_init(|| std::is_x86_feature_detected!("avx2") && std::env::var_os("KAMERA_NO_AVX2").is_none())
    }
    #[cfg(not(target_arch = "x86_64"))]
    { false }
}

/// Defines `$name` as a run-time choice between an AVX2 build and a plain build of `$body`.
macro_rules! dispatch {
    ($name:ident, $body:ident, ($($a:ident: $ty:ty),*)) => {
        #[allow(clippy::too_many_arguments)]
        fn $name($($a: $ty),*) {
            #[cfg(target_arch = "x86_64")]
            {
                #[target_feature(enable = "avx2")]
                #[allow(clippy::too_many_arguments)]
                unsafe fn fast($($a: $ty),*) { $body::<true>($($a),*) }
                if avx2() { return unsafe { fast($($a),*) }; }
            }
            $body::<false>($($a),*)
        }
    };
}

// ---- row kernels -------------------------------------------------------------

#[inline(always)]
fn ch(p: u32) -> (u32, u32, u32) { ((p >> 16) & 255, (p >> 8) & 255, p & 255) }

#[inline(always)]
fn gray1(p: u32) -> u32 {
    let (r, g, b) = ch(p);
    (r * 77 + g * 150 + b * 29) >> 8
}

#[inline(always)]
fn reverse(s: &[u32], d: &mut [u32]) {
    for (d, s) in d.iter_mut().zip(s.iter().rev()) { *d = *s | OPAQUE; }
}

#[inline(always)]
fn gray_row(s: &[u32], d: &mut [u8]) {
    for (d, &p) in d.iter_mut().zip(s) { *d = gray1(p) as u8; }
}

#[inline(always)]
fn sat1(p: u32, k: i32) -> u32 {
    let (r, g, b) = ch(p);
    let y = gray1(p) as i32;
    let f = |c: u32| ((((c as i32 - y) * k) >> 6) + y).clamp(0, 255) as u32;
    OPAQUE | f(r) << 16 | f(g) << 8 | f(b)
}

#[inline(always)]
fn saturate_row<const V: bool>(s: &[u32], d: &mut [u32], k: i32) {
    let mut i = 0;
    #[cfg(target_arch = "x86_64")]
    if V {
        use std::arch::x86_64::*;
        let n = s.len().min(d.len());
        // SAFETY: V is only true inside the AVX2 build; i + 8 <= n.
        unsafe {
            let (z, lo) = (_mm256_setzero_si256(), _mm256_set1_epi32(0x00ff_00ff));
            let (w_br, w_g) = (_mm256_set1_epi32(77 << 16 | 29), _mm256_set1_epi32(150));
            let (kk, op) = (_mm256_set1_epi16(k as i16), _mm256_set1_epi32(OPAQUE as i32));
            while i + 8 <= n {
                let p = _mm256_loadu_si256(s.as_ptr().add(i).cast());
                let g = _mm256_and_si256(_mm256_srli_epi32(p, 8), _mm256_set1_epi32(255));
                let y = _mm256_srli_epi32(_mm256_add_epi32(
                    _mm256_madd_epi16(_mm256_and_si256(p, lo), w_br), _mm256_madd_epi16(g, w_g)), 8);
                let y = _mm256_or_si256(y, _mm256_slli_epi32(y, 16));
                let (yl, yh) = (_mm256_unpacklo_epi32(y, y), _mm256_unpackhi_epi32(y, y));
                let f = |c, y| _mm256_add_epi16(
                    _mm256_srai_epi16(_mm256_mullo_epi16(_mm256_sub_epi16(c, y), kk), 6), y);
                let o = _mm256_packus_epi16(f(_mm256_unpacklo_epi8(p, z), yl), f(_mm256_unpackhi_epi8(p, z), yh));
                _mm256_storeu_si256(d.as_mut_ptr().add(i).cast(), _mm256_or_si256(o, op));
                i += 8;
            }
        }
    }
    for (d, &p) in d[i..].iter_mut().zip(&s[i..]) { *d = sat1(p, k); }
}

/// One 256-entry table per channel, already shifted into place. `b` carries the alpha.
#[derive(Clone)]
struct Luts { r: [u32; 256], g: [u32; 256], b: [u32; 256] }

impl Luts {
    fn new(l: &[[u8; 256]; 3]) -> Luts {
        Luts { r: std::array::from_fn(|i| (l[0][i] as u32) << 16),
               g: std::array::from_fn(|i| (l[1][i] as u32) << 8),
               b: std::array::from_fn(|i| l[2][i] as u32 | OPAQUE) }
    }
    /// `self`, then `next`.
    fn then(&self, next: &Luts) -> Luts {
        Luts { r: std::array::from_fn(|i| next.r[(self.r[i] >> 16) as usize]),
               g: std::array::from_fn(|i| next.g[(self.g[i] >> 8) as usize]),
               b: std::array::from_fn(|i| next.b[(self.b[i] & 255) as usize]) }
    }
    #[inline(always)]
    fn px(&self, p: u32) -> u32 {
        let (r, g, b) = ch(p);
        self.r[r as usize] | self.g[g as usize] | self.b[b as usize]
    }
}

#[inline(always)]
fn lut_row<const V: bool>(s: &[u32], d: &mut [u32], l: &Luts) {
    let mut i = 0;
    #[cfg(target_arch = "x86_64")]
    if V {
        use std::arch::x86_64::*;
        let n = s.len().min(d.len());
        // SAFETY: as above; every index is masked to 0..=255.
        unsafe {
            let m = _mm256_set1_epi32(255);
            while i + 8 <= n {
                let p = _mm256_loadu_si256(s.as_ptr().add(i).cast());
                let r = _mm256_i32gather_epi32::<4>(l.r.as_ptr().cast(), _mm256_and_si256(_mm256_srli_epi32(p, 16), m));
                let g = _mm256_i32gather_epi32::<4>(l.g.as_ptr().cast(), _mm256_and_si256(_mm256_srli_epi32(p, 8), m));
                let b = _mm256_i32gather_epi32::<4>(l.b.as_ptr().cast(), _mm256_and_si256(p, m));
                _mm256_storeu_si256(d.as_mut_ptr().add(i).cast(), _mm256_or_si256(_mm256_or_si256(r, g), b));
                i += 8;
            }
        }
    }
    for (d, &p) in d[i..].iter_mut().zip(&s[i..]) { *d = l.px(p); }
}

#[inline(always)]
fn table_row(v: &[u8], d: &mut [u32], tab: &[u32; 256]) {
    for (d, &g) in d.iter_mut().zip(v) { *d = tab[g as usize]; }
}

/// |dx| + |dy| of the grey image; dx is 0 in the first and last column, dy in the first and last row.
#[inline(always)]
fn grad_row(up: Option<&[u8]>, g: &[u8], down: Option<&[u8]>, m: &mut [u16]) {
    let w = g.len();
    m.fill(0);
    if w > 2 {
        for ((m, a), b) in m[1..w - 1].iter_mut().zip(&g[..w - 2]).zip(&g[2..]) { *m = a.abs_diff(*b) as u16; }
    }
    if let (Some(u), Some(d)) = (up, down) {
        for ((m, a), b) in m.iter_mut().zip(u).zip(d) { *m += a.abs_diff(*b) as u16; }
    }
}

// ---- plan for one frame --------------------------------------------------------

struct Plan {
    filter: Filter,
    /// Saturation and tables applied directly to the pixels.
    sat1: Option<i32>,
    lut1: Option<Luts>,
    /// For filters whose result depends on one grey value: value -> finished pixel (before vignette).
    table: Option<Box<[u32; 256]>>,
    /// Adjustments after the filter, when they could not be folded into the above.
    sat2: Option<i32>,
    lut2: Option<Luts>,
    vignette: Option<Arc<Vec<u16>>>,
    /// Soft glow: the blurred 1/8 image, as the multiplier of the screen blend. Pixelate: the cells.
    small: Vec<u32>,
    small_w: usize,
    cell: usize,
}

fn sat_k(amount: f64) -> i32 { (amount.clamp(0.0, 2.0) * 64.0).round_ties_even() as i32 }

fn adjust_luts(brightness: i32, contrast: i32, warmth: i32) -> Luts {
    let q = |v: f32| v.clamp(0.0, 255.0) as u8;
    let t = warmth as f64 / 100.0;
    let mut l = [[0u8; 256]; 3];
    for i in 0..256 {
        let mut x = i as f32;
        if contrast != 0 { x = (x - 128.0) * ((1.0 + contrast as f64 / 100.0) as f32) + 128.0; }
        if brightness != 0 { x += (brightness as f64 * 1.28) as f32; }
        l[0][i] = q(x * ((1.0 + 0.12 * t) as f32));
        l[1][i] = q(x);
        l[2][i] = q(x * ((1.0 - 0.15 * t) as f32));
    }
    Luts::new(&l)
}

type Mask = ((usize, usize, i32), Arc<Vec<u16>>);

fn vignette_mask(w: usize, h: usize, strength: i32) -> Arc<Vec<u16>> {
    static CACHE: Mutex<Vec<Mask>> = Mutex::new(Vec::new());
    let key = (w, h, strength);
    let mut c = CACHE.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(i) = c.iter().position(|e| e.0 == key) {
        let e = c.remove(i);
        c.push(e);
        return c[c.len() - 1].1.clone();
    }
    let mut m = vec![0u16; w * h];
    let axis = |n: usize| -> Vec<f32> {
        let c = (n as f64 / 2.0) as f32;
        (0..n).map(|i| { let v = (i as f32 - c) / c; v * v }).collect()
    };
    let (xx, yy, k) = (axis(w), axis(h), strength as f64 / 100.0);
    let p = m.as_mut_ptr() as usize;
    strips(w, h, |y0, y1| for y in y0..y1 {
        // SAFETY: rows are disjoint between tasks and inside the vector.
        let row = unsafe { std::slice::from_raw_parts_mut((p as *mut u16).add(y * w), w) };
        for (o, x) in row.iter_mut().zip(&xx) {
            let d = ((yy[y] + x).sqrt() as f64 / std::f64::consts::SQRT_2).clamp(0.0, 1.0);
            *o = ((1.0 - d * d * k * 0.9) * 256.0) as u16;
        }
    });
    let m = Arc::new(m);
    if c.len() >= 4 { c.remove(0); }
    c.push((key, m.clone()));
    m
}

impl Plan {
    fn new(k: &Look, v: &View) -> Option<Plan> {
        use Filter::*;
        let (w, h) = (v.s.w, v.s.h);
        let filter = Filter::from_id(k.filter)?;
        let mut p = Plan { filter, sat1: Option::None, lut1: Option::None, table: Option::None,
            sat2: (k.saturation != 0).then(|| sat_k(1.0 + k.saturation as f64 / 100.0)),
            lut2: (k.brightness != 0 || k.contrast != 0 || k.warmth != 0)
                .then(|| adjust_luts(k.brightness, k.contrast, k.warmth)),
            vignette: (k.vignette != 0).then(|| vignette_mask(w, h, k.vignette)),
            small: Vec::new(), small_w: 0, cell: 0 };
        let grey: [[u8; 256]; 3] = [std::array::from_fn(|i| i as u8); 3];
        let mut table = |l: &[[u8; 256]; 3]| {
            let l = Luts::new(l);
            let (s, a) = (p.sat2.take(), p.lut2.take());
            Some(Box::new(std::array::from_fn(|i| {
                let mut c = l.r[i] | l.g[i] | l.b[i];
                if let Some(k) = s { c = sat1(c, k); }
                a.as_ref().map_or(c, |a| a.px(c))
            })))
        };
        match filter {
            Mono | Sketch | Edges | Emboss => p.table = table(&grey),
            Noir => p.table = table(&t::NOIR),
            Sepia => p.table = table(&t::SEPIA),
            Thermal => p.table = table(&t::THERMAL),
            Vivid => { p.sat1 = Some(sat_k(1.45)); p.lut1 = Some(Luts::new(&t::VIVID)); }
            Vintage => { p.sat1 = Some(sat_k(0.75)); p.lut1 = Some(Luts::new(&t::VINTAGE)); }
            Comic => { p.sat1 = Some(sat_k(1.3)); p.lut1 = Some(Luts::new(&t::COMIC)); }
            Warm => p.lut1 = Some(Luts::new(&t::WARM)),
            Cool => p.lut1 = Some(Luts::new(&t::COOL)),
            Posterize => p.lut1 = Some(Luts::new(&t::POSTER)),
            Pixelate => {
                // Sample the middle of every cell; a last cell cut off before its middle repeats its neighbour.
                let c = (w / 80).max(4);
                let at = |i: usize, n: usize| (i * c + c / 2).min(n - 1);
                let last = |n: usize| if n > c / 2 { (n - c / 2 - 1) / c } else { 0 };
                p.cell = c;
                p.small_w = w.div_ceil(c);
                for y in 0..h.div_ceil(c) {
                    for x in 0..p.small_w {
                        p.small.push(v.px(at(x.min(last(w)), w), at(y.min(last(h)), h)) | OPAQUE);
                    }
                }
            }
            SoftGlow => p.glow(v),
            None | Invert | MirrorWorld => {}
        }
        if filter != Comic && p.sat2.is_none() {
            if let (Some(a), Some(b)) = (&p.lut1, &p.lut2) {
                p.lut1 = Some(a.then(b));
                p.lut2 = Option::None;
            }
        }
        Some(p)
    }

    /// 3x3 box blur of every 8th pixel, stored as 255 - blur * 140 / 256 per channel.
    fn glow(&mut self, v: &View) {
        let (sw, sh) = (v.s.w.div_ceil(8), v.s.h.div_ceil(8));
        let small: Vec<u32> = (0..sh).flat_map(|y| (0..sw).map(move |x| (x, y)))
            .map(|(x, y)| v.px(x * 8, y * 8)).collect();
        self.small_w = sw;
        self.small = (0..sw * sh).map(|i| {
            let (x, y) = (i % sw, i / sw);
            let mut s = [0u32; 3];
            for yy in [y.saturating_sub(1), y, (y + 1).min(sh - 1)] {
                for xx in [x.saturating_sub(1), x, (x + 1).min(sw - 1)] {
                    let (r, g, b) = ch(small[yy * sw + xx]);
                    s[0] += r; s[1] += g; s[2] += b;
                }
            }
            let f = |c: u32| 255 - ((c / 9 * 140) >> 8);
            f(s[0]) << 16 | f(s[1]) << 8 | f(s[2])
        }).collect();
    }
}

fn expand(small: &[u32], out: &mut [u32], cell: usize) {
    for (o, &c) in out.chunks_mut(cell).zip(small) { o.fill(c); }
}

dispatch!(render, render_body, (v: &View, p: &Plan, d: Dst, y0: usize, y1: usize));

#[inline(always)]
fn render_body<const V: bool>(v: &View, p: &Plan, d: Dst, y0: usize, y1: usize) {
    use Filter::*;
    let (w, h) = (v.s.w, v.s.h);
    let mut tmp = vec![0u32; w];
    let edges = matches!(p.filter, Sketch | Comic | Edges | Emboss);
    let mut g = [vec![0u8; w], vec![0u8; w], vec![0u8; w]];       // grey rows y-1, y, y+1
    let mut m = vec![0u16; w];
    let mut val = vec![0u8; w];
    let mut wide = if p.small.is_empty() { Vec::new() } else { vec![0u32; w] };
    let mut wide_y = usize::MAX;
    if edges {
        if y0 > 0 { gray_row(v.load(y0 - 1, &mut tmp), &mut g[0]); }
        gray_row(v.load(y0, &mut tmp), &mut g[1]);
    }
    for y in y0..y1 {
        // SAFETY: strips do not overlap, so this row belongs to this call alone.
        let out = unsafe { d.row(y) };
        if edges {
            if y + 1 < h { gray_row(v.load(y + 1, &mut tmp), &mut g[2]); }
            if p.filter != Emboss {
                let mid = y > 0 && y + 1 < h;
                grad_row(mid.then_some(&g[0][..]), &g[1], mid.then_some(&g[2][..]), &mut m);
            }
        }
        match p.filter {
            None => {
                let s = v.load(y, &mut tmp);
                if let Some(k) = p.sat2 { saturate_row::<V>(s, out, k); }
                else if let Some(l) = &p.lut2 { lut_row::<V>(s, out, l); }
                else { for (o, s) in out.iter_mut().zip(s) { *o = *s | OPAQUE; } }
            }
            Vivid | Warm | Cool | Vintage | Posterize | Comic => {
                let s = v.load(y, &mut tmp);
                let l = p.lut1.as_ref().expect("table");
                if let Some(k) = p.sat1 { saturate_row::<V>(s, out, k); lut_in_place::<V>(out, l); }
                else { lut_row::<V>(s, out, l); }
                if p.filter == Comic {
                    for (o, &m) in out.iter_mut().zip(&m) { if m > 60 { *o = 0xff10_1010; } }
                }
            }
            Mono | Noir | Sepia | Thermal => {
                gray_row(v.load(y, &mut tmp), &mut val);
                table_row(&val, out, p.table.as_ref().expect("table"));
            }
            Edges => {
                for (o, &m) in val.iter_mut().zip(&m) { *o = (m * 3).min(255) as u8; }
                table_row(&val, out, p.table.as_ref().expect("table"));
            }
            Sketch => {
                for ((o, &m), &g) in val.iter_mut().zip(&m).zip(&g[1]) {
                    *o = (255 - (m * 4).min(255)).min((g >> 3) as u16 + 224) as u8;
                }
                table_row(&val, out, p.table.as_ref().expect("table"));
            }
            Emboss => {
                val.fill(128);
                if y > 0 {
                    for ((o, &a), &b) in val[1..].iter_mut().zip(&g[1][1..]).zip(&g[0][..w - 1]) {
                        *o = (128 + (a as i16 - b as i16) * 2).clamp(0, 255) as u8;
                    }
                }
                table_row(&val, out, p.table.as_ref().expect("table"));
            }
            Invert => for (o, &s) in out.iter_mut().zip(v.load(y, &mut tmp)) { *o = !s | OPAQUE; },
            MirrorWorld => {
                let s = v.load(y, &mut tmp);
                for (o, s) in out.iter_mut().zip(s) { *o = *s | OPAQUE; }
                let half = w / 2;
                reverse(&s[..half], &mut out[w - half..]);
            }
            Pixelate => {
                if wide_y != y / p.cell {
                    wide_y = y / p.cell;
                    expand(&p.small[wide_y * p.small_w..][..p.small_w], &mut wide, p.cell);
                }
                out.copy_from_slice(&wide);
            }
            SoftGlow => {
                if wide_y != y / 8 {
                    wide_y = y / 8;
                    expand(&p.small[wide_y * p.small_w..][..p.small_w], &mut wide, 8);
                }
                let s = v.load(y, &mut tmp);
                // SAFETY: plain bytes of equally long u32 slices.
                let (sb, bb, ob) = unsafe { (bytes(s), bytes(&wide),
                    std::slice::from_raw_parts_mut(out.as_mut_ptr().cast::<u8>(), w * 4)) };
                for ((o, &a), &b) in ob.iter_mut().zip(sb).zip(bb) {
                    *o = 255 - (((255 - a) as u16 * b as u16) >> 8) as u8;
                }
                for o in out.iter_mut() { *o |= OPAQUE; }
            }
        }
        if edges { g.rotate_left(1); }

        if let Some(k) = p.sat2.filter(|_| p.filter != None) { sat_in_place::<V>(out, k); }
        if let Some(l) = p.lut2.as_ref().filter(|_| p.filter != None || p.sat2.is_some()) { lut_in_place::<V>(out, l); }
        if let Some(mask) = &p.vignette {
            for (o, &m) in out.iter_mut().zip(&mask[y * w..][..w]) {
                let (m, c) = (m as u32, *o);
                *o = OPAQUE | (((c & 0x00ff_00ff) * m) >> 8 & 0x00ff_00ff) | (((c >> 8 & 255) * m) & 0xff00);
            }
        }
    }
}

unsafe fn bytes(s: &[u32]) -> &[u8] { std::slice::from_raw_parts(s.as_ptr().cast(), s.len() * 4) }

/// In-place variants: work in small blocks through a stack buffer, so no slice is aliased.
#[inline(always)]
fn sat_in_place<const V: bool>(d: &mut [u32], k: i32) {
    let mut b = [0u32; 256];
    for c in d.chunks_mut(256) {
        b[..c.len()].copy_from_slice(c);
        saturate_row::<V>(&b[..c.len()], c, k);
    }
}
#[inline(always)]
fn lut_in_place<const V: bool>(d: &mut [u32], l: &Luts) {
    let mut b = [0u32; 256];
    for c in d.chunks_mut(256) {
        b[..c.len()].copy_from_slice(c);
        lut_row::<V>(&b[..c.len()], c, l);
    }
}

/// Mirror/flip, then a clockwise quarter turn (or three), 16 output rows at a time.
fn rotate(v: &View, cw: bool, d: Dst) {
    let (w, h) = (v.s.w, v.s.h);                  // d is h wide and w tall
    strips(h, w, |y0, y1| {
        let mut y = y0;
        while y < y1 {
            let n = 16.min(y1 - y);
            for x in 0..h {
                let s = v.src_row(if cw { h - 1 - x } else { x });
                for k in 0..n {
                    let sx = if cw { y + k } else { w - 1 - y - k };
                    let c = s[if v.mirror { w - 1 - sx } else { sx }];
                    // SAFETY: (x, y + k) is inside d and belongs to this strip.
                    unsafe { d.put(x, y + k, c | OPAQUE); }
                }
            }
            y += n;
        }
    });
}

/// Geometry, filter and adjustments. False if the look or the sizes make no sense.
pub fn apply(s: Src, d: Dst, k: &Look) -> bool {
    let mut v = View { s, mirror: k.mirror != 0, flip: k.flip != 0 };
    let turn = k.rotation.rem_euclid(360);
    if turn == 180 { v.mirror = !v.mirror; v.flip = !v.flip; }
    let quarter = turn == 90 || turn == 270;
    if turn % 90 != 0 || (d.w, d.h) != (if quarter { (s.h, s.w) } else { (s.w, s.h) }) { return false; }
    let mut turned = Vec::new();
    if quarter {
        if k.filter == 0 && k.brightness | k.contrast | k.saturation | k.warmth | k.vignette == 0 {
            rotate(&v, turn == 90, d);
            return true;
        }
        turned.reserve_exact(s.w * s.h);
        let p: *mut u32 = turned.as_mut_ptr();
        rotate(&v, turn == 90, Dst { p, w: s.h, h: s.w, stride: s.h });
        v = View { s: Src { p, w: s.h, h: s.w, stride: s.h }, mirror: false, flip: false };
    }
    let Some(plan) = Plan::new(k, &v) else { return false };
    strips(d.w, d.h, |y0, y1| render(&v, &plan, d, y0, y1));
    true
}

// ---- small helpers -----------------------------------------------------------------

dispatch!(gray_px, gray_px_body, (s: &[u32], d: &mut [u8]));
#[inline(always)]
fn gray_px_body<const V: bool>(s: &[u32], d: &mut [u8]) { gray_row(s, d) }

pub fn gray(s: Src, d: &mut [u8]) {
    for (y, d) in d.chunks_exact_mut(s.w).enumerate() { gray_px(s.row(y), d); }
}

/// Share of pixels that changed by more than 28 grey levels.
pub fn motion(a: &[u8], b: &[u8]) -> f64 {
    let n: usize = a.iter().zip(b).map(|(a, b)| (a.abs_diff(*b) > 28) as usize).sum();
    n as f64 / a.len().max(1) as f64
}

// ---- YUV -----------------------------------------------------------------------------

/// Two planes' worth of layout, enough for the formats webcams send. Same integer maths as Qt's CPU converter.
#[derive(Clone, Copy)]
pub struct Yuv {
    pub y: *const u8, pub y_stride: usize, pub y_step: usize,
    pub u: *const u8, pub v: *const u8, pub c_stride: usize, pub c_step: usize,
    /// Chroma rows are shared by 2 luma rows (4:2:0).
    pub half: bool,
}
unsafe impl Send for Yuv {}
unsafe impl Sync for Yuv {}

dispatch!(yuv_rows, yuv_body, (s: Yuv, d: Dst, y0: usize, y1: usize));

#[inline(always)]
fn yuv_body<const V: bool>(s: Yuv, d: Dst, y0: usize, y1: usize) {
    let n = d.w / 2;
    // Planar scratch, so the maths below is a plain loop over arrays.
    let (mut yy, mut uu, mut vv) = (vec![0u8; d.w], vec![0u8; n], vec![0u8; n]);
    let (mut rr, mut gg, mut bb) = (vec![0i32; d.w], vec![0i32; d.w], vec![0i32; d.w]);
    for y in y0..y1 {
        // SAFETY: the caller checked that the planes cover d.w x d.h; rows of d are this strip's own.
        let (yr, ur, vr, out) = unsafe {
            let c = (if s.half { y / 2 } else { y }) * s.c_stride;
            (std::slice::from_raw_parts(s.y.add(y * s.y_stride), (d.w - 1) * s.y_step + 1),
             std::slice::from_raw_parts(s.u.add(c), (n - 1) * s.c_step + 1),
             std::slice::from_raw_parts(s.v.add(c), (n - 1) * s.c_step + 1), d.row(y))
        };
        gather(yr, s.y_step, &mut yy);
        gather(ur, s.c_step, &mut uu);
        gather(vr, s.c_step, &mut vv);
        for i in 0..n {
            let (u, v) = (uu[i] as i32 - 128, vv[i] as i32 - 128);
            let (r, g, b) = (409 * v + 128, 100 * u + 208 * v + 128, 516 * u + 128);
            rr[2 * i] = r; rr[2 * i + 1] = r;
            gg[2 * i] = g; gg[2 * i + 1] = g;
            bb[2 * i] = b; bb[2 * i + 1] = b;
        }
        for ((((o, &y), &r), &g), &b) in out.iter_mut().zip(&yy).zip(&rr).zip(&gg).zip(&bb) {
            let y = (y as i32 - 16) * 298;
            let q = |v: i32| (v >> 8).clamp(0, 255) as u32;
            *o = OPAQUE | q(y + r) << 16 | q(y - g) << 8 | q(y + b);
        }
    }
}

#[inline(always)]
fn gather(s: &[u8], step: usize, d: &mut [u8]) {
    match step {
        1 => d.copy_from_slice(&s[..d.len()]),
        2 => for (d, s) in d.iter_mut().zip(s.chunks(2)) { *d = s[0]; },
        _ => for (d, s) in d.iter_mut().zip(s.chunks(4)) { *d = s[0]; },
    }
}

pub fn yuv(s: Yuv, d: Dst) { strips(d.w, d.h, |y0, y1| yuv_rows(s, d, y0, y1)); }
