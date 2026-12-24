# Kamera

A smooth, friendly webcam app for Linux. Photos, video with sound, time-lapse,
live filters, and full control of your camera's hardware settings, all in one
window.

It has just **two dependencies**: Qt for Python (`PySide6-Addons`, which pulls in
`PySide6-Essentials`) and `numpy`. The per-pixel work (frame decoding, filters, adjustments,
mirroring, motion and level meters) is a small Rust library in `native/`, which `install.sh`
builds if Rust is installed. Without it Kamera falls back to numpy, with the same results at a
lower speed. You don't need OpenCV, a system ffmpeg,
GStreamer plugins or PortAudio. Qt's own multimedia stack handles the camera,
the microphone and video encoding. Camera hardware controls go straight to the
kernel's V4L2 API from pure Python.

## Features

**Capture**
- **Photo**: JPEG, PNG or WebP, with adjustable quality
- **Self-timer**: 3, 5 or 10 s, with an on-screen countdown and ticks. Press Esc to cancel.
- **Burst**: 3, 5 or 10 shots in quick succession
- **Video**: MP4 with AAC audio, with a choice of microphone and quality. You can **pause and resume**, and **take photos while recording**.
  Kamera checks once whether your GPU can encode H.264 and uses it if so. Otherwise it records MPEG-4,
  which is fast on any CPU. Motion JPEG (MKV) is also available.
- **External microphones**: the default *Auto* mode uses a plugged-in mic (3.5 mm jack, USB, Bluetooth or headset)
  and falls back to the built-in one. Kamera notices plugging and unplugging, including jack sensing via PipeWire/PulseAudio,
  and shows a pop-up naming the mic it switched to. If a mic is unplugged mid-recording, recording continues on the next best mic.
- **Mic indicator**: a live level meter on the preview pops up when the mic hears something and stays visible while recording.
  It shows a muted state when audio is off and a red dot when the input clips. The mic is only opened in Video mode or while recording.
- **Mic settings**: input volume, plus **sensitivity**, which sets how far above the background noise a sound must be before the
  indicator reacts. Kamera tracks each mic's noise floor, so steady hum or hiss doesn't keep it lit.
  A live meter in the settings shows the trigger level.
- **Time-lapse**: one frame every *N* seconds, played back at 30 fps
- **Motion capture**: takes a photo automatically when something moves. Sensitivity and cooldown are adjustable, and a live motion meter shows the current level.
- **Date/time stamp** burned into photos and videos (optional)
- **Copy the current frame** to the clipboard

**Look**
- 17 live filters, with **live thumbnail previews**: Vivid, Warm, Cool, Vintage, Soft glow,
  Mono, Noir, Sepia, Sketch, Comic, Thermal, Posterize, Edges, Emboss, Invert,
  Pixelate, Mirror world
- Brightness, contrast, saturation, warmth and vignette sliders
- Mirror, flip and rotate
- **Digital zoom up to 4×**: zoom with the mouse wheel toward the cursor, drag to pan, double-click to reset
- Rule-of-thirds grid

What you see is what you get. Filters, zoom and stamps are applied to the saved photos and videos too.

**Camera**
- Switch between cameras. Plugging in or unplugging a camera is picked up automatically.
- Choose any resolution, frame rate and pixel format the camera supports. Kamera picks the best one by default.
- **Hardware controls**: Kamera builds controls from whatever your camera exposes through V4L2 (exposure, white balance, focus, gain, power-line frequency and so on), with a one-click reset. It talks to the driver directly, so it doesn't need `v4l2-ctl`.

**Comfort**
- Gallery strip of your captures, plus a built-in viewer for photos and videos (play, step through, copy, delete to trash)
- Dark UI, fullscreen mode, a resolution/FPS overlay, and shutter and timer sounds
- Remembers all your settings, the last camera and mode, and the window layout
- Frames are processed on background threads by native AVX2 code split across CPU cores, so the UI never stutters

## Install

```bash
git clone https://github.com/Abhigyan-Mohanty/kamera.git
cd kamera
./install.sh            # private venv + `kamera` command + app-menu entry
```

Then launch **Kamera** from your app menu, or run `kamera`.
`./install.sh --uninstall` removes it. Your photos are left alone.

### Run without installing

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m kamera
```

To use the native library this way too, build it once:

```bash
(cd native && cargo build --release) && cp native/target/release/libkamera_core.so kamera/
```

`python tests/test_native.py` compares it with the numpy code (`--bench` for speed), and
`python tests/test_app.py` runs the whole window offscreen. Neither touches a camera or
microphone. `KAMERA_NO_NATIVE=1` switches the library off. If `libturbojpeg.so.0` is
installed, MJPEG frames are decoded with it, otherwise by Qt.

Requirements: Linux, Python ≥ 3.9 and a V4L2 webcam. PySide6 6.8 or newer is
needed for video recording. On X11, Qt also needs the `libxcb-cursor0` system
library. `install.sh` handles that for you. Captures go to `~/Pictures/Kamera` by default.

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| Space | Shutter (photo, or start/stop recording) |
| C | Photo (also works while recording) |
| R | Start / stop video |
| P | Pause / resume recording |
| 1 / 2 / 3 | Photo / Video / Time-lapse mode |
| [ / ] | Previous / next filter |
| + / − / 0 | Zoom in / out / reset |
| M / G / T | Mirror / grid / cycle self-timer |
| A | Record audio on / off |
| F or F11 | Fullscreen |
| Tab | Show / hide side panel |
| Ctrl+Shift+C | Copy frame to clipboard |
| Ctrl+O | Open captures folder |
| Esc | Cancel countdown / leave fullscreen |
| F1 | Shortcut help |

## Troubleshooting

- **Qt says `xcb-cursor0 … is needed`**: `install.sh` fetches it for you on Debian/Ubuntu. Otherwise install `libxcb-cursor0` (or `xcb-util-cursor`) with your package manager.
- **Videos are MPEG-4 rather than H.264**: Qt's bundled FFmpeg is LGPL-only, so H.264 needs a GPU encoder (VA-API or NVENC). MPEG-4 plays in VLC, mpv, GNOME Videos and Kamera's viewer.
- **"Camera error … Is another app using the camera?"**: only one app can stream from a webcam at a time. Close the browser tab or video-call app that's using it.
- **No camera listed**: check `ls /dev/video*`, and make sure you're in the `video` group (`groups`).
- **Some hardware controls are greyed out**: they depend on an auto mode. For example, set *Auto Exposure* to *Manual* before changing *Exposure Time*.

## License

MIT
