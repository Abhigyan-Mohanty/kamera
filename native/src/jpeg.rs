//! JPEG frames through the system's libturbojpeg, loaded at run time. It gives the same
//! pixels as Qt's bundled decoder, which is built without SIMD, in about half the time.

use std::cell::RefCell;
use std::ffi::{c_char, c_int, c_uchar, c_ulong, c_void, CStr};
use std::sync::OnceLock;

#[link(name = "dl")]
extern "C" {
    fn dlopen(name: *const c_char, flags: c_int) -> *mut c_void;
    fn dlsym(lib: *mut c_void, name: *const c_char) -> *mut c_void;
}

type Handle = *mut c_void;

struct Api {
    init: unsafe extern "C" fn() -> Handle,
    header: unsafe extern "C" fn(Handle, *const c_uchar, c_ulong, *mut c_int, *mut c_int, *mut c_int, *mut c_int) -> c_int,
    decode: unsafe extern "C" fn(Handle, *const c_uchar, c_ulong, *mut c_uchar, c_int, c_int, c_int, c_int, c_int) -> c_int,
    error_code: unsafe extern "C" fn(Handle) -> c_int,
    destroy: unsafe extern "C" fn(Handle) -> c_int,
}

fn api() -> Option<&'static Api> {
    static A: OnceLock<Option<Api>> = OnceLock::new();
    A.get_or_init(|| unsafe {
        let lib = dlopen(c"libturbojpeg.so.0".as_ptr(), 2 /* RTLD_NOW */);
        if lib.is_null() { return None; }
        let sym = |n: &CStr| { let p = dlsym(lib, n.as_ptr()); (!p.is_null()).then_some(p) };
        // SAFETY: signatures from turbojpeg.h, unchanged since libjpeg-turbo 1.4.
        Some(Api {
            init: std::mem::transmute::<*mut c_void, unsafe extern "C" fn() -> Handle>(sym(c"tjInitDecompress")?),
            header: std::mem::transmute::<*mut c_void, unsafe extern "C" fn(Handle, *const c_uchar, c_ulong, *mut c_int, *mut c_int, *mut c_int, *mut c_int) -> c_int>(sym(c"tjDecompressHeader3")?),
            decode: std::mem::transmute::<*mut c_void, unsafe extern "C" fn(Handle, *const c_uchar, c_ulong, *mut c_uchar, c_int, c_int, c_int, c_int, c_int) -> c_int>(sym(c"tjDecompress2")?),
            error_code: std::mem::transmute::<*mut c_void, unsafe extern "C" fn(Handle) -> c_int>(sym(c"tjGetErrorCode")?),
            destroy: std::mem::transmute::<*mut c_void, unsafe extern "C" fn(Handle) -> c_int>(sym(c"tjDestroy")?),
        })
    }).as_ref()
}

struct Decoder(Handle);
impl Drop for Decoder {
    fn drop(&mut self) { if let Some(a) = api() { unsafe { (a.destroy)(self.0); } } }
}
thread_local!(static DEC: RefCell<Option<Decoder>> = const { RefCell::new(None) });

fn with<R>(f: impl FnOnce(&Api, Handle) -> Option<R>) -> Option<R> {
    let a = api()?;
    DEC.with_borrow_mut(|d| {
        if d.is_none() {
            let h = unsafe { (a.init)() };
            if h.is_null() { return None; }
            *d = Some(Decoder(h));
        }
        f(a, d.as_ref()?.0)
    })
}

/// Size of a YCbCr or grey JPEG; None for anything else (Qt handles those).
pub fn size(data: &[u8]) -> Option<(i32, i32)> {
    with(|a, h| unsafe {
        let (mut w, mut ht, mut sub, mut cs) = (0, 0, 0, 0);
        let r = (a.header)(h, data.as_ptr(), data.len() as c_ulong, &mut w, &mut ht, &mut sub, &mut cs);
        ((r == 0 || (a.error_code)(h) == 0) && w > 0 && ht > 0 && (cs == 1 || cs == 2)).then_some((w, ht))
    })
}

/// Decodes to 0xffRRGGBB pixels. A damaged frame still counts, as it does in Qt.
///
/// # Safety
/// `dst` must hold `h` rows of `stride` bytes, and `size` must have returned (w, h).
pub unsafe fn decode(data: &[u8], dst: *mut u8, w: i32, h: i32, stride: i32) -> bool {
    const BGRX: c_int = 3;
    with(|a, t| {
        let r = (a.decode)(t, data.as_ptr(), data.len() as c_ulong, dst, w, stride, h, BGRX, 0);
        (r == 0 || (a.error_code)(t) == 0).then_some(())
    }).is_some()
}
