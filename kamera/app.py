"""Kamera main window."""
from __future__ import annotations

import os
import sys
import time
from dataclasses import replace

from PySide6.QtCore import (QElapsedTimer, QDateTime, QPointF, QSettings, QSize, QStandardPaths,
                            Qt, QThread, QTimer, QUrl, Signal, Slot)
from PySide6.QtGui import (QAction, QColor, QDesktopServices, QGuiApplication, QIcon, QImage,
                           QImageWriter, QKeySequence, QPalette, QPixmap, QShortcut)
from PySide6.QtMultimedia import (QAudioInput, QCamera, QCameraDevice, QMediaCaptureSession,
                                  QMediaDevices, QMediaFormat, QMediaRecorder, QVideoFrame,
                                  QVideoFrameFormat, QVideoSink)
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox,
                               QFileDialog, QFormLayout, QFrame, QGridLayout, QGroupBox,
                               QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QMainWindow,
                               QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSlider, QTabWidget,
                               QToolButton, QVBoxLayout, QWidget)

try:  # Qt >= 6.8
    from PySide6.QtMultimedia import QVideoFrameInput
except ImportError:  # pragma: no cover
    QVideoFrameInput = None

from . import __version__
from .audio import AUTO, DEFAULT, MicDirectory, MicMonitor
from .encoders import CODECS, H264Probe
from .filters import FILTERS
from .processing import FramePipeline, Look, Result, filter_thumbnails
from .sounds import Sounds
from .widgets import (PHOTO_EXT, VIDEO_EXT, Gallery, HardwareControls, LevelBar, ShutterButton, Viewer,
                      Viewfinder, thumb_path_for, trash_file)

HERE = os.path.dirname(os.path.abspath(__file__))

SHORTCUTS = [
    ("Space", "Shutter: photo / start-stop recording"),
    ("C", "Take a photo (works while recording too)"),
    ("R", "Start / stop video recording"),
    ("P", "Pause / resume recording"),
    ("Esc", "Cancel countdown · leave fullscreen"),
    ("1 / 2 / 3", "Photo / Video / Time-lapse mode"),
    ("[  ]", "Previous / next filter"),
    ("+  −  0", "Zoom in / out / reset (or mouse wheel, drag to pan)"),
    ("M", "Mirror"),
    ("G", "Rule-of-thirds grid"),
    ("T", "Cycle self-timer"),
    ("A", "Record audio on / off"),
    ("F / F11", "Fullscreen"),
    ("Tab", "Show / hide side panel"),
    ("Ctrl+Shift+C", "Copy current frame to clipboard"),
    ("Ctrl+O", "Open captures folder"),
    ("F1", "This help"),
]


def fmt_label(f) -> str:
    pf = f.pixelFormat()
    name = {QVideoFrameFormat.PixelFormat.Format_Jpeg: "MJPEG",
            QVideoFrameFormat.PixelFormat.Format_YUYV: "YUYV",
            QVideoFrameFormat.PixelFormat.Format_NV12: "NV12"}.get(pf, str(pf).split(".")[-1].replace("Format_", ""))
    r = f.resolution()
    return f"{r.width()}×{r.height()}  ·  {f.maxFrameRate():g} fps  ·  {name}"


def fmt_key(f) -> str:
    r = f.resolution()
    return f"{r.width()}x{r.height()}@{f.maxFrameRate():g}/{int(f.pixelFormat().value)}"


def best_format(formats):
    def score(f):
        r = f.resolution()
        ok = f.maxFrameRate() >= 24 and r.width() <= 1920
        return (ok, r.width() * r.height() if ok else -r.width() * r.height(), f.maxFrameRate(),
                f.pixelFormat() == QVideoFrameFormat.PixelFormat.Format_Jpeg)
    return max(formats, key=score) if formats else None


def shrinkable(cb: QComboBox) -> QComboBox:
    """Let a combo box shrink to the panel instead of forcing it wider."""
    cb.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    cb.setMinimumContentsLength(6)
    return cb


def default_folder() -> str:
    pics = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation) \
        or os.path.expanduser("~/Pictures")
    return os.path.join(pics, "Kamera")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Kamera")
        self.setWindowIcon(QIcon(os.path.join(HERE, "icon.svg")))
        self.settings = QSettings("kamera", "kamera")
        self.sounds = Sounds(self)
        self.look = Look()
        self.mode = "photo"
        self.last_image = QImage()
        self._latest_frame: QVideoFrame | None = None
        self._seq = 0
        self._shown_seq = -1
        self._in_flight = 0
        self._last_preview_t = 0.0
        self._prev_motion = None
        self._fps_frames = 0
        self._fps_t = time.monotonic()
        self._fps = 0.0
        self.camera: QCamera | None = None
        self.recorder: QMediaRecorder | None = None
        self.rec_paused = False
        self._last_motion_shot = 0.0
        self._countdown_left = 0
        self._burst_left = 0

        # --- processing (thread pool, several frames in flight)
        self.pipe = FramePipeline(workers=3)
        self.pipe.done.connect(self._on_result, Qt.ConnectionType.QueuedConnection)
        self._look_snap = Look()

        # --- camera session
        self.session = QMediaCaptureSession(self)
        self.sink = QVideoSink(self)
        self.session.setVideoSink(self.sink)
        self.sink.videoFrameChanged.connect(self._on_frame)
        self.media_devices = QMediaDevices(self)
        self.media_devices.videoInputsChanged.connect(self._devices_changed)
        # microphones: discovery/hotplug + live level metering
        self.mics = MicDirectory(self)
        self._known_mics: set[str] | None = None
        self.mic_mon = MicMonitor(self)
        self.mic_mon.level.connect(self._on_mic_level)
        self.mic_mon.failed.connect(lambda m: self.view.toast(m, 3))

        self.rec_timelapse = False
        self.audio_input = None
        self.rec_mic_id = None
        self._floor = None
        self._floor_dev = None
        self._mic_margin = 0.21
        self._mic_min = 0.23
        self._build_ui()
        self._load_settings()
        self.mics.changed.connect(self._mics_changed)
        self._mics_changed()
        self._shortcuts()
        self._fill_devices(select=self.settings.value("camera/device", "", str))

        self._countdown_timer = QTimer(self, interval=1000, timeout=self._countdown_tick)
        self._burst_timer = QTimer(self, interval=220, timeout=self._burst_tick)
        self._rec_ui_timer = QTimer(self, interval=250, timeout=self._update_rec_ui)
        self._finishing = []
        # find out once (per Qt version) whether hardware H.264 encoding works
        from PySide6 import __version__ as qt_ver
        self._h264_key = f"video/h264_ok/{qt_ver}"
        if self.settings.value(self._h264_key) is None:
            QTimer.singleShot(2500, self._probe_h264)

    def _probe_h264(self):
        self._probe = H264Probe(self)
        self._probe.finished.connect(self._probe_done)
        self._probe.start()

    def _probe_done(self, ok: bool):
        self.settings.setValue(self._h264_key, ok)
        self._probe.deleteLater()

    def _codec(self) -> str:
        c = self.codec_combo.currentData() or "auto"
        if c == "auto":
            c = "h264" if self.settings.value(self._h264_key, False, bool) else "mpeg4"
        return c

    # ================================================================== UI
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(0)
        self.view = Viewfinder()
        self.view.zoomRequested.connect(self._zoom_by)
        self.view.panRequested.connect(self._pan_by)
        self.view.resetZoom.connect(lambda: self._set_zoom(1.0))
        lv.addWidget(self.view, 1)

        # ---- bottom control bar
        bar = QFrame(objectName="bar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(14, 8, 14, 8)

        self.last_thumb = QToolButton(objectName="thumb")
        self.last_thumb.setFixedSize(56, 56)
        self.last_thumb.setIconSize(QSize(52, 52))
        self.last_thumb.setToolTip("Open last capture")
        self.last_thumb.clicked.connect(self._open_last)
        self.gallery_btn = QToolButton(text="Gallery", checkable=True)
        self.gallery_btn.setToolTip("Show / hide the gallery strip")
        self.gallery_btn.toggled.connect(lambda v: self.gallery.setVisible(v))
        bl.addWidget(self.last_thumb)
        bl.addWidget(self.gallery_btn)
        bl.addStretch(1)

        self.mode_group = QButtonGroup(self)
        modes = QHBoxLayout()
        modes.setSpacing(2)
        for i, (key, label) in enumerate((("photo", "Photo"), ("video", "Video"), ("timelapse", "Time-lapse"))):
            b = QPushButton(label, checkable=True, objectName="mode")
            b.setProperty("mode", key)
            b.setToolTip(f"{label} mode ({i + 1})")
            self.mode_group.addButton(b, i)
            modes.addWidget(b)
        self.mode_group.idClicked.connect(lambda i: self._set_mode(("photo", "video", "timelapse")[i]))
        bl.addLayout(modes)
        bl.addSpacing(18)

        self.shutter = ShutterButton()
        self.shutter.clicked.connect(self.shutter_pressed)
        bl.addWidget(self.shutter)

        self.pause_btn = QToolButton(text="⏸", objectName="round")
        self.pause_btn.setToolTip("Pause / resume (P)")
        self.pause_btn.setFixedSize(44, 44)
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.pause_btn.setVisible(False)
        self.snap_btn = QToolButton(text="📷", objectName="round")
        self.snap_btn.setToolTip("Take a photo while recording (C)")
        self.snap_btn.setFixedSize(44, 44)
        self.snap_btn.clicked.connect(lambda: self.take_photo())
        self.snap_btn.setVisible(False)
        bl.addWidget(self.pause_btn)
        bl.addWidget(self.snap_btn)
        bl.addSpacing(18)

        self.timer_btn = QToolButton(objectName="chip")
        self.timer_btn.setToolTip("Self-timer (T)")
        self.timer_btn.clicked.connect(self._cycle_timer)
        bl.addWidget(self.timer_btn)
        self.mic_btn = QToolButton(objectName="chip")
        self.mic_btn.setToolTip("Record audio on/off (A)")
        self.mic_btn.clicked.connect(lambda: self.mic_cb.toggle())
        bl.addWidget(self.mic_btn)
        bl.addStretch(1)

        def tb(text, tip, slot, checkable=False):
            b = QToolButton(text=text, checkable=checkable, objectName="chip")
            b.setToolTip(tip)
            (b.toggled if checkable else b.clicked).connect(slot)
            bl.addWidget(b)
            return b

        self.mirror_btn = tb("⇋ Mirror", "Mirror preview (M)", self._set_mirror, True)
        self.grid_btn = tb("▦ Grid", "Rule-of-thirds grid (G)", self._set_grid, True)
        tb("⛶", "Fullscreen (F11)", self.toggle_fullscreen)
        self.panel_btn = tb("☰", "Show / hide panel (Tab)", self._set_panel, True)
        tb("?", "Keyboard shortcuts (F1)", self.show_help)

        lv.addWidget(bar)
        self.gallery = Gallery()
        self.gallery.openRequested.connect(self.open_viewer)
        lv.addWidget(self.gallery)
        root.addWidget(left, 1)

        # ---- side panel
        self.panel = QTabWidget(objectName="panel")
        self.panel.setFixedWidth(340)
        self.panel.addTab(self._scroll(self._tab_look()), "Look")
        self.panel.addTab(self._scroll(self._tab_camera()), "Camera")
        self.panel.addTab(self._scroll(self._tab_capture()), "Capture")
        root.addWidget(self.panel)
        for cb in self.panel.findChildren(QComboBox):
            shrinkable(cb)
        for w in (self.panel.findChildren(QPushButton) + self.panel.findChildren(QDoubleSpinBox)
                  + self.panel.findChildren(QComboBox)):
            w.setMinimumWidth(0)
            w.setSizePolicy(QSizePolicy.Policy.Ignored, w.sizePolicy().verticalPolicy())

    def _scroll(self, w):
        s = QScrollArea()
        s.setWidgetResizable(True)
        s.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        s.setFrameShape(QFrame.Shape.NoFrame)
        s.setWidget(w)
        return s

    def _slider(self, lo, hi, val, on_change, suffix="", fmt=None):
        fmt = fmt or (lambda v: f"{v}{suffix}")
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        s = QSlider(Qt.Orientation.Horizontal)
        s.setRange(lo, hi)
        s.setValue(val)
        lab = QLabel(fmt(val))
        lab.setMinimumWidth(38)
        lab.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        s.valueChanged.connect(lambda v: (lab.setText(fmt(v)), on_change(v)))
        h.addWidget(s, 1)
        h.addWidget(lab)
        w.slider = s
        return w

    def _tab_look(self):
        w = QWidget()
        v = QVBoxLayout(w)
        g = QGroupBox("Filters")
        gl = QVBoxLayout(g)
        self.filter_list = QListWidget(objectName="filters")
        self.filter_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.filter_list.setIconSize(QSize(88, 50))
        self.filter_list.setGridSize(QSize(98, 78))
        self.filter_list.setMovement(QListWidget.Movement.Static)
        self.filter_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.filter_list.setMinimumHeight(330)
        for name in FILTERS:
            it = QListWidgetItem(name)
            it.setTextAlignment(Qt.AlignmentFlag.AlignHCenter)
            self.filter_list.addItem(it)
        self.filter_list.currentTextChanged.connect(lambda n: n and self._update_look(filter=n))
        gl.addWidget(self.filter_list)
        v.addWidget(g)

        g = QGroupBox("Adjust")
        f = QFormLayout(g)
        self.adj = {}
        for key, label, lo in (("brightness", "Brightness", -100), ("contrast", "Contrast", -100),
                               ("saturation", "Saturation", -100), ("warmth", "Warmth", -100),
                               ("vignette", "Vignette", 0)):
            sw = self._slider(lo, 100, 0, lambda val, k=key: self._update_look(**{k: val}))
            self.adj[key] = sw.slider
            f.addRow(label, sw)
        rb = QPushButton("Reset look")
        rb.clicked.connect(self.reset_look)
        f.addRow(rb)
        v.addWidget(g)

        g = QGroupBox("Framing")
        f = QFormLayout(g)
        self.flip_cb = QCheckBox("Flip upside-down")
        self.flip_cb.toggled.connect(lambda b: self._update_look(flip=b))
        f.addRow(self.flip_cb)
        rot = QPushButton("Rotate 90°")
        rot.clicked.connect(lambda: self._update_look(rotation=(self.look.rotation + 90) % 360))
        f.addRow(rot)
        self.zoom_w = self._slider(10, 40, 10, lambda val: self._set_zoom(val / 10, from_slider=True),
                                   fmt=lambda v: f"{v / 10:.1f}×")
        f.addRow("Zoom", self.zoom_w)
        v.addWidget(g)
        v.addStretch(1)
        return w

    def _tab_camera(self):
        w = QWidget()
        v = QVBoxLayout(w)
        g = QGroupBox("Device")
        f = QFormLayout(g)
        self.dev_combo = QComboBox()
        self.dev_combo.activated.connect(lambda _i: self._device_chosen())
        self.fmt_combo = QComboBox()
        self.fmt_combo.activated.connect(lambda _i: self._format_chosen())
        f.addRow("Camera", self.dev_combo)
        f.addRow("Mode", self.fmt_combo)
        v.addWidget(g)
        g = QGroupBox("Hardware controls")
        gl = QVBoxLayout(g)
        self.hw = HardwareControls()
        gl.addWidget(self.hw)
        v.addWidget(g)
        v.addStretch(1)
        return w

    def _tab_capture(self):
        w = QWidget()
        v = QVBoxLayout(w)

        g = QGroupBox("Photo")
        f = QFormLayout(g)
        self.photo_fmt = QComboBox()
        supported = {bytes(x).decode() for x in QImageWriter.supportedImageFormats()}
        for name, ext in (("JPEG", "jpg"), ("PNG", "png"), ("WebP", "webp")):
            if ext in supported or (ext == "jpg" and "jpeg" in supported):
                self.photo_fmt.addItem(name, ext)
        self.quality = self._slider(50, 100, 92, lambda _v: None, "%")
        self.burst_combo = QComboBox()
        for n in (1, 3, 5, 10):
            self.burst_combo.addItem("Single shot" if n == 1 else f"Burst ×{n}", n)
        self.timer_combo = QComboBox()
        for n in (0, 3, 5, 10):
            self.timer_combo.addItem("Off" if n == 0 else f"{n} s", n)
        self.timer_combo.currentIndexChanged.connect(lambda _i: self._update_timer_btn())
        self.stamp_cb = QCheckBox("Burn date/time into image")
        self.stamp_cb.toggled.connect(lambda b: self._update_look(timestamp=b))
        f.addRow("Format", self.photo_fmt)
        f.addRow("Quality", self.quality)
        f.addRow("Shots", self.burst_combo)
        f.addRow("Self-timer", self.timer_combo)
        f.addRow(self.stamp_cb)
        v.addWidget(g)

        g = QGroupBox("Video")
        f = QFormLayout(g)
        self.mic_cb = QCheckBox("Record audio")
        self.mic_cb.setChecked(True)
        self.mic_cb.toggled.connect(self._mic_toggled)
        self.mic_combo = QComboBox()
        self.mic_combo.setToolTip("Auto picks a plugged-in external mic (jack, USB, Bluetooth) "
                                  "and falls back to the built-in one")
        self._fill_mics()
        self.mic_combo.activated.connect(lambda _i: self._update_mic())
        self.mic_vol = self._slider(0, 100, 100, self._set_mic_volume, "%")
        self.mic_vol.setToolTip("Recording level for the microphone")
        self.mic_sens = self._slider(0, 100, 60, self._set_mic_sens)
        self.mic_sens.setToolTip("How much louder than the background noise a sound must be\n"
                                 "for the mic indicator to pop up. Higher = reacts to quieter sounds.\n"
                                 "The white line on the meter shows the current trigger level.")
        self.mic_bar = LevelBar()
        self.mic_ind_cb = QCheckBox("Show mic indicator on preview")
        self.mic_ind_cb.setChecked(True)
        self.mic_ind_cb.toggled.connect(lambda _b: self._update_mic())
        self.vq_combo = QComboBox()
        for label, q in (("Low", QMediaRecorder.Quality.LowQuality), ("Normal", QMediaRecorder.Quality.NormalQuality),
                         ("High", QMediaRecorder.Quality.HighQuality), ("Very high", QMediaRecorder.Quality.VeryHighQuality)):
            self.vq_combo.addItem(label, q)
        self.vq_combo.setCurrentIndex(2)
        self.tl_spin = QDoubleSpinBox()
        self.tl_spin.setRange(0.2, 600)
        self.tl_spin.setValue(2.0)
        self.tl_spin.setSuffix(" s")
        f.addRow(self.mic_cb)
        f.addRow("Microphone", self.mic_combo)
        f.addRow("Input volume", self.mic_vol)
        f.addRow("Sensitivity", self.mic_sens)
        f.addRow("Level", self.mic_bar)
        f.addRow(self.mic_ind_cb)
        f.addRow("Quality", self.vq_combo)
        self.codec_combo = QComboBox()
        for key, (label, *_rest) in CODECS.items():
            self.codec_combo.addItem(label, key)
        self.codec_combo.setToolTip("Auto uses hardware H.264 when your GPU supports it, otherwise MPEG-4")
        f.addRow("Codec", self.codec_combo)
        f.addRow("Time-lapse every", self.tl_spin)
        if QVideoFrameInput is None:
            f.addRow(QLabel("⚠ Recording needs Qt ≥ 6.8 (pip install -U PySide6)"))
        v.addWidget(g)

        g = QGroupBox("Motion capture")
        f = QFormLayout(g)
        self.motion_cb = QCheckBox("Snap a photo when motion is detected")
        self.motion_cb.toggled.connect(self._set_motion)
        self.motion_sens = self._slider(1, 100, 50, lambda _v: None)
        self.motion_gap = QDoubleSpinBox()
        self.motion_gap.setRange(0.5, 120)
        self.motion_gap.setValue(3)
        self.motion_gap.setSuffix(" s")
        f.addRow(self.motion_cb)
        f.addRow("Sensitivity", self.motion_sens)
        f.addRow("Cooldown", self.motion_gap)
        v.addWidget(g)

        g = QGroupBox("General")
        f = QFormLayout(g)
        self.folder_lbl = QLabel()
        self.folder_lbl.setMinimumWidth(1)
        self.folder_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        fb = QHBoxLayout()
        ch = QPushButton("Change…")
        ch.clicked.connect(self._choose_folder)
        op = QPushButton("Open")
        op.clicked.connect(self.open_folder)
        fb.addWidget(ch)
        fb.addWidget(op)
        self.sound_cb = QCheckBox("Shutter && timer sounds")
        self.sound_cb.setChecked(True)
        self.sound_cb.toggled.connect(lambda b: setattr(self.sounds, "enabled", b))
        self.info_cb = QCheckBox("Show resolution / FPS overlay")
        self.info_cb.setChecked(True)
        self.info_cb.toggled.connect(lambda b: (setattr(self.view, "show_info", b), self.view.update()))
        f.addRow("Save to", self.folder_lbl)
        f.addRow(fb)
        f.addRow(self.sound_cb)
        f.addRow(self.info_cb)
        v.addWidget(g)
        v.addStretch(1)
        return w

    def _shortcuts(self):
        def sc(keys, fn):
            for k in keys if isinstance(keys, (list, tuple)) else [keys]:
                s = QShortcut(QKeySequence(k), self)
                s.setContext(Qt.ShortcutContext.ApplicationShortcut)
                s.activated.connect(fn)

        sc("Space", self.shutter_pressed)
        sc("C", lambda: self.take_photo())
        sc("R", self.toggle_record_shortcut)
        sc("P", self.toggle_pause)
        sc("Escape", self.escape)
        sc("1", lambda: self._set_mode("photo"))
        sc("2", lambda: self._set_mode("video"))
        sc("3", lambda: self._set_mode("timelapse"))
        sc("[", lambda: self._step_filter(-1))
        sc("]", lambda: self._step_filter(1))
        sc(["+", "="], lambda: self._set_zoom(self.look.zoom * 1.25))
        sc("-", lambda: self._set_zoom(self.look.zoom / 1.25))
        sc("0", lambda: self._set_zoom(1.0))
        sc("M", self.mirror_btn.toggle)
        sc("G", self.grid_btn.toggle)
        sc("T", self._cycle_timer)
        sc("A", lambda: self.mic_cb.toggle())
        sc(["F", "F11"], self.toggle_fullscreen)
        sc("Tab", self.panel_btn.toggle)
        sc("Ctrl+Shift+C", self.copy_frame)
        sc("Ctrl+O", self.open_folder)
        sc("F1", self.show_help)
        sc("Ctrl+Q", self.close)

    # ============================================================ settings
    def _load_settings(self):
        s = self.settings
        b = lambda k, d: s.value(k, d, bool)
        i = lambda k, d: s.value(k, d, int)
        self.folder = s.value("folder", default_folder(), str)
        os.makedirs(self.folder, exist_ok=True)
        self._show_folder()
        self.look = Look(filter=s.value("look/filter", "None", str),
                         mirror=b("look/mirror", True), flip=b("look/flip", False),
                         rotation=i("look/rotation", 0), timestamp=b("look/timestamp", False))
        for k in self.adj:
            setattr(self.look, k, i(f"look/{k}", 0))
            self.adj[k].setValue(getattr(self.look, k))
        if self.look.filter not in FILTERS:
            self.look.filter = "None"
        items = self.filter_list.findItems(self.look.filter, Qt.MatchFlag.MatchExactly)
        if items:
            self.filter_list.setCurrentItem(items[0])
        self.mirror_btn.setChecked(self.look.mirror)
        self.flip_cb.setChecked(self.look.flip)
        self.stamp_cb.setChecked(self.look.timestamp)
        self.grid_btn.setChecked(b("grid", False))
        self.view.grid = self.grid_btn.isChecked()
        self._combo_data(self.photo_fmt, s.value("photo/format", "jpg", str))
        self.quality.slider.setValue(i("photo/quality", 92))
        self._combo_data(self.burst_combo, i("photo/burst", 1))
        self._combo_data(self.timer_combo, i("photo/timer", 0))
        self.mic_cb.setChecked(b("video/mic", True))
        self._combo_data(self.mic_combo, s.value("video/microphone", AUTO, str))
        self.mic_vol.slider.setValue(i("video/mic_volume", 100))
        self.mic_sens.slider.setValue(i("video/mic_sens", 60))
        self.mic_ind_cb.setChecked(b("video/mic_indicator", True))
        self._set_mic_sens(self.mic_sens.slider.value())
        self._combo_data(self.vq_combo, QMediaRecorder.Quality(i("video/quality", 3)))
        self.tl_spin.setValue(float(s.value("video/timelapse", 2.0)))
        self._combo_data(self.codec_combo, s.value("video/codec", "auto", str))
        self.motion_sens.slider.setValue(i("motion/sens", 50))
        self.motion_gap.setValue(float(s.value("motion/gap", 3.0)))
        self.sound_cb.setChecked(b("sounds", True))
        self.info_cb.setChecked(b("info", True))
        self.panel_btn.setChecked(b("panel", True))
        self.panel.setVisible(self.panel_btn.isChecked())
        self.panel.setCurrentIndex(i("panel/tab", 0))
        self.gallery_btn.setChecked(b("gallery", True))
        self.gallery.setVisible(self.gallery_btn.isChecked())
        self._set_mode(s.value("mode", "photo", str))
        geo = s.value("geometry")
        if geo:
            self.restoreGeometry(geo)
        else:
            self.resize(1280, 820)
        self._look_snap = replace(self.look)
        self._update_timer_btn()
        self.gallery.load(self.folder)
        self._update_last_thumb()

    def _save_settings(self):
        s = self.settings
        s.setValue("folder", self.folder)
        s.setValue("look/filter", self.look.filter)
        for k in ("brightness", "contrast", "saturation", "warmth", "vignette", "rotation"):
            s.setValue(f"look/{k}", getattr(self.look, k))
        s.setValue("look/mirror", self.look.mirror)
        s.setValue("look/flip", self.look.flip)
        s.setValue("look/timestamp", self.look.timestamp)
        s.setValue("grid", self.grid_btn.isChecked())
        s.setValue("photo/format", self.photo_fmt.currentData())
        s.setValue("photo/quality", self.quality.slider.value())
        s.setValue("photo/burst", self.burst_combo.currentData())
        s.setValue("photo/timer", self.timer_combo.currentData())
        s.setValue("video/mic", self.mic_cb.isChecked())
        s.setValue("video/microphone", self._mic_choice())
        s.setValue("video/mic_volume", self.mic_vol.slider.value())
        s.setValue("video/mic_sens", self.mic_sens.slider.value())
        s.setValue("video/mic_indicator", self.mic_ind_cb.isChecked())
        s.setValue("video/quality", int(self.vq_combo.currentData().value))
        s.setValue("video/timelapse", self.tl_spin.value())
        s.setValue("video/codec", self.codec_combo.currentData())
        s.setValue("motion/sens", self.motion_sens.slider.value())
        s.setValue("motion/gap", self.motion_gap.value())
        s.setValue("sounds", self.sound_cb.isChecked())
        s.setValue("info", self.info_cb.isChecked())
        s.setValue("panel", self.panel_btn.isChecked())
        s.setValue("panel/tab", self.panel.currentIndex())
        s.setValue("gallery", self.gallery_btn.isChecked())
        s.setValue("mode", self.mode)
        s.setValue("geometry", self.saveGeometry())
        dev = self.dev_combo.currentData()
        if dev is not None:
            s.setValue("camera/device", bytes(dev.id()).decode(errors="replace"))
            f = self.fmt_combo.currentData()
            if f is not None:
                s.setValue(f"camera/format/{bytes(dev.id()).decode(errors='replace')}", fmt_key(f))

    @staticmethod
    def _combo_data(combo, value):
        idx = combo.findData(value)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    # ============================================================== camera
    def _fill_devices(self, select: str = ""):
        cams = QMediaDevices.videoInputs()
        self.dev_combo.clear()
        for c in cams:
            self.dev_combo.addItem(c.description(), c)
        if not cams:
            self._stop_camera()
            self.view.image = QImage()
            self.view.message = "No camera found.\nPlug one in — Kamera will pick it up automatically."
            self.view.update()
            self.hw.set_device(None)
            return
        idx = 0
        for i, c in enumerate(cams):
            if bytes(c.id()).decode(errors="replace") == select:
                idx = i
                break
        else:
            for i, c in enumerate(cams):
                if c.isDefault():
                    idx = i
        self.dev_combo.setCurrentIndex(idx)
        self._device_chosen()

    def _devices_changed(self):
        cur = self.dev_combo.currentData()
        cur_id = bytes(cur.id()).decode(errors="replace") if cur is not None else ""
        ids = [bytes(c.id()).decode(errors="replace") for c in QMediaDevices.videoInputs()]
        if cur_id in ids and self.camera is not None:
            # keep running camera; just refresh the list
            self.dev_combo.blockSignals(True)
            self.dev_combo.clear()
            for c in QMediaDevices.videoInputs():
                self.dev_combo.addItem(c.description(), c)
            self.dev_combo.setCurrentIndex(ids.index(cur_id))
            self.dev_combo.blockSignals(False)
            self.view.toast("Camera list updated")
            return
        self.view.toast("Camera changed")
        self._fill_devices(select=cur_id)

    def _device_chosen(self):
        dev: QCameraDevice = self.dev_combo.currentData()
        if dev is None:
            return
        dev_id = bytes(dev.id()).decode(errors="replace")
        formats = list(dev.videoFormats())
        seen = set()
        uniq = []
        for f in formats:
            k = fmt_key(f)
            if k not in seen:
                seen.add(k)
                uniq.append(f)
        uniq.sort(key=lambda f: (f.resolution().width() * f.resolution().height(), f.maxFrameRate(),
                                 f.pixelFormat() == QVideoFrameFormat.PixelFormat.Format_Jpeg), reverse=True)
        self.fmt_combo.clear()
        for f in uniq:
            self.fmt_combo.addItem(fmt_label(f), f)
        want = self.settings.value(f"camera/format/{dev_id}", "", str)
        idx = next((i for i, f in enumerate(uniq) if fmt_key(f) == want), -1)
        if idx < 0:
            b = best_format(uniq)
            idx = uniq.index(b) if b is not None else 0
        self.fmt_combo.setCurrentIndex(idx)
        self._start_camera(dev, self.fmt_combo.currentData())
        self.hw.set_device(dev_id)

    def _format_chosen(self):
        dev = self.dev_combo.currentData()
        if dev is not None:
            self._start_camera(dev, self.fmt_combo.currentData())

    def _stop_camera(self):
        if self.camera is not None:
            self.camera.stop()
            self.session.setCamera(None)
            self.camera.deleteLater()
            self.camera = None

    def _start_camera(self, dev, fmt):
        if self.recorder is not None:
            self.stop_recording()
        self._stop_camera()
        self.view.message = f"Opening {dev.description()}…"
        self.view.update()
        cam = QCamera(dev, self)
        if fmt is not None:
            cam.setCameraFormat(fmt)
        cam.errorOccurred.connect(self._camera_error)
        self.session.setCamera(cam)
        self.camera = cam
        cam.start()

    def _camera_error(self, err, text):
        self.view.image = QImage()
        self.view.message = f"Camera error: {text or err}\n\nIs another app using the camera?"
        self.view.update()

    # ======================================================= frame pipeline
    @Slot(QVideoFrame)
    def _on_frame(self, frame: QVideoFrame):
        if not frame.isValid():
            return
        self._latest_frame = frame      # newer frames replace ones still waiting
        self._pump()

    def _pump(self):
        while self._latest_frame is not None and self._in_flight < self.pipe.workers:
            f, self._latest_frame = self._latest_frame, None
            self._seq += 1
            now = time.monotonic()
            want_preview = (now - self._last_preview_t > 0.8 and self.panel.isVisible()
                            and self.panel.currentIndex() == 0)
            if want_preview:
                self._last_preview_t = now
            self._in_flight += 1
            self.pipe.submit(f, self._look_snap, self._seq, want_preview)

    @Slot(object)
    def _on_result(self, res: Result):
        self._in_flight -= 1
        self._pump()
        if res.seq <= self._shown_seq or res.image.isNull():
            return                      # an older frame finished late: drop it
        self._shown_seq = res.seq
        img = res.image
        self.last_image = img
        self.view.set_image(img)
        if res.preview is not None:
            self._on_base_preview(res.preview)
        if res.motion_gray is not None:
            prev, self._prev_motion = self._prev_motion, res.motion_gray
            if prev is not None and prev.shape == res.motion_gray.shape:
                self._on_motion(float((abs(res.motion_gray - prev) > 28).mean()))
        self._fps_frames += 1
        now = time.monotonic()
        if now - self._fps_t >= 1.0:
            self._fps = self._fps_frames / (now - self._fps_t)
            self._fps_frames, self._fps_t = 0, now
            self.view.info = f"{img.width()}×{img.height()}  ·  {self._fps:.0f} fps"
        if self.recorder is not None:
            self._feed_recorder(img)

    def _on_base_preview(self, img: QImage):
        thumbs = filter_thumbnails(img)
        for i in range(self.filter_list.count()):
            it = self.filter_list.item(i)
            t = thumbs.get(it.text())
            if t is not None:
                it.setIcon(QIcon(QPixmap.fromImage(t)))

    # ================================================================ look
    def _update_look(self, **kw):
        for k, v in kw.items():
            setattr(self.look, k, v)
        self._look_snap = replace(self.look)   # immutable snapshot handed to workers

    def reset_look(self):
        for s in self.adj.values():
            s.setValue(0)
        self.filter_list.setCurrentRow(0)
        self.flip_cb.setChecked(False)
        self._update_look(rotation=0)
        self._set_zoom(1.0)

    def _step_filter(self, d):
        n = self.filter_list.count()
        self.filter_list.setCurrentRow((self.filter_list.currentRow() + d) % n)
        self.view.toast(f"Filter: {self.filter_list.currentItem().text()}", 1.2)

    def _set_zoom(self, z, from_slider=False):
        z = min(max(z, 1.0), 4.0)
        if z <= 1.0:
            self._update_look(zoom=1.0, pan_x=0.5, pan_y=0.5)
        else:
            self._update_look(zoom=z)
        self.view.zoom = z
        self.view.update()
        if not from_slider:
            self.zoom_w.slider.blockSignals(True)
            self.zoom_w.slider.setValue(int(round(z * 10)))
            self.zoom_w.slider.blockSignals(False)

    def _zoom_by(self, factor, focus: QPointF):
        old = self.look.zoom
        new = min(max(old * factor, 1.0), 4.0)
        if new > 1.0 and old > 0:
            # keep the point under the cursor roughly fixed
            fx = self.look.pan_x + (focus.x() - 0.5) / old
            fy = self.look.pan_y + (focus.y() - 0.5) / old
            px = fx - (focus.x() - 0.5) / new
            py = fy - (focus.y() - 0.5) / new
            self._update_look(pan_x=min(max(px, 0), 1), pan_y=min(max(py, 0), 1))
        self._set_zoom(new)

    def _pan_by(self, d: QPointF):
        z = self.look.zoom
        half_w, half_h = 0.5 / z, 0.5 / z
        px = min(max(self.look.pan_x + d.x(), half_w), 1 - half_w)
        py = min(max(self.look.pan_y + d.y(), half_h), 1 - half_h)
        self._update_look(pan_x=px, pan_y=py)

    def _set_mirror(self, b):
        self._update_look(mirror=b)

    def _set_grid(self, b):
        self.view.grid = b
        self.view.update()

    def _set_panel(self, b):
        self.panel.setVisible(b)

    def _set_motion(self, b):
        self._update_look(motion=b)
        self._prev_motion = None
        self.view.motion_armed = b
        self.view.update()

    # ============================================================= capture
    def _set_mode(self, mode):
        if self.recorder is not None:
            return
        self.mode = mode
        idx = ("photo", "video", "timelapse").index(mode)
        self.mode_group.button(idx).setChecked(True)
        self.shutter.set_state(mode, False)
        self.rec_timelapse = False
        self._update_mic()

    def _update_timer_btn(self):
        n = self.timer_combo.currentData() or 0
        self.timer_btn.setText(f"⏱ {n}s" if n else "⏱ Off")

    def _cycle_timer(self):
        self.timer_combo.setCurrentIndex((self.timer_combo.currentIndex() + 1) % self.timer_combo.count())
        self.view.toast(f"Self-timer: {self.timer_combo.currentText()}", 1.2)

    def shutter_pressed(self):
        if self._countdown_left:
            self._cancel_countdown()
            return
        if self.recorder is not None:
            self.stop_recording()
            return
        n = self.timer_combo.currentData() or 0
        if n:
            self._countdown_left = n
            self.view.countdown = n
            self.view.update()
            self.sounds.play("tick")
            self._countdown_timer.start()
        else:
            self._fire()

    def _countdown_tick(self):
        self._countdown_left -= 1
        self.view.countdown = self._countdown_left
        self.view.update()
        if self._countdown_left <= 0:
            self._countdown_timer.stop()
            self._fire()
        else:
            self.sounds.play("tick")

    def _cancel_countdown(self):
        self._countdown_timer.stop()
        self._countdown_left = 0
        self.view.countdown = 0
        self.view.update()
        self.view.toast("Timer cancelled", 1.2)

    def _fire(self):
        if self.mode == "photo":
            n = self.burst_combo.currentData() or 1
            self._burst_left = n - 1
            self.take_photo()
            if self._burst_left > 0:
                self._burst_timer.start()
        else:
            self.start_recording(timelapse=self.mode == "timelapse")

    def _burst_tick(self):
        if self._burst_left <= 0:
            self._burst_timer.stop()
            return
        self._burst_left -= 1
        self.take_photo()

    def _new_path(self, ext: str) -> str:
        os.makedirs(self.folder, exist_ok=True)
        stamp = QDateTime.currentDateTime().toString("yyyyMMdd_HHmmss_zzz")
        return os.path.join(self.folder, f"Kamera_{stamp}.{ext}")

    def take_photo(self, quiet=False):
        img = self.last_image
        if img.isNull():
            self.view.toast("No picture yet — is the camera running?")
            return
        ext = self.photo_fmt.currentData() or "jpg"
        path = self._new_path(ext)
        fmt = {"jpg": "JPEG", "png": "PNG", "webp": "WEBP"}[ext]
        q = self.quality.slider.value() if ext != "png" else -1
        if not img.save(path, fmt, q):
            self.view.toast(f"Couldn't save to {self.folder}")
            return
        if not quiet:
            self.sounds.play("shutter")
        self.view.do_flash()
        self.gallery.add_file(path)
        self._update_last_thumb(path)
        self.view.toast(f"Saved {os.path.basename(path)}", 1.6)

    def copy_frame(self):
        if not self.last_image.isNull():
            QGuiApplication.clipboard().setImage(self.last_image)
            self.view.toast("Frame copied to clipboard", 1.4)

    # ---- motion
    def _on_motion(self, level: float):
        self.view.motion_level = level
        self.view.update()
        if not self.motion_cb.isChecked():
            return
        sens = self.motion_sens.slider.value()
        threshold = 0.2 * (1 - sens / 100) ** 2 + 0.002
        now = time.monotonic()
        if level > threshold and now - self._last_motion_shot > self.motion_gap.value() \
                and self._countdown_left == 0:
            self._last_motion_shot = now
            self.take_photo(quiet=True)

    # ---- recording
    def start_recording(self, timelapse=False):
        if QVideoFrameInput is None:
            QMessageBox.warning(self, "Kamera", "Video recording needs PySide6 6.8 or newer.")
            return
        img = self.last_image
        if img.isNull():
            self.view.toast("No picture yet — is the camera running?")
            return
        w, h = img.width() & ~1, img.height() & ~1
        self.rec_size = QSize(w, h)
        fps = 30.0
        if not timelapse and self.camera is not None:
            fps = max(5.0, min(60.0, self.camera.cameraFormat().maxFrameRate() or 30.0))
        self.rec_fps = fps
        fmt = QVideoFrameFormat(self.rec_size, QVideoFrameFormat.PixelFormat.Format_BGRA8888)
        fmt.setStreamFrameRate(fps)
        self.frame_input = QVideoFrameInput(fmt, self)
        self.rec_session = QMediaCaptureSession(self)
        self.rec_session.setVideoFrameInput(self.frame_input)
        self.audio_input = None
        if self.mic_cb.isChecked() and not timelapse:
            mic = self.mics.resolve(self._mic_choice())
            if mic is not None:
                self.audio_input = QAudioInput(mic.device, self)
                self.audio_input.setVolume(self.mic_vol.slider.value() / 100)
                self.rec_session.setAudioInput(self.audio_input)
                self.rec_mic_id = mic.id
        rec = QMediaRecorder(self)
        self.rec_session.setRecorder(rec)
        self.rec_codec = self._codec()
        _label, container, vcodec, ext = CODECS[self.rec_codec]
        mf = QMediaFormat(container)
        mf.setVideoCodec(vcodec)
        mf.setAudioCodec(QMediaFormat.AudioCodec.AAC)
        rec.setMediaFormat(mf)
        rec.setQuality(self.vq_combo.currentData())
        rec.setVideoResolution(self.rec_size)
        rec.setVideoFrameRate(fps)
        self.rec_path = self._new_path(ext)
        rec.setOutputLocation(QUrl.fromLocalFile(self.rec_path))
        rec.errorOccurred.connect(self._rec_error)
        rec.recorderStateChanged.connect(self._rec_state)
        self._rec_objs = [rec, self.rec_session, self.frame_input, self.audio_input]
        self.recorder = rec
        self.rec_timelapse = timelapse
        self.rec_clock = QElapsedTimer()
        self.rec_clock.start()
        self.rec_paused = False
        self._paused_ms = 0
        self._pause_started = 0
        self._last_ts = -1
        self._tl_count = 0
        self._tl_last = -1e9
        # thumbnail for the gallery
        img.scaled(320, 180, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                   Qt.TransformationMode.SmoothTransformation).save(thumb_path_for(self.rec_path), "JPEG", 85)
        rec.record()
        self.sounds.play("rec_start")
        self.shutter.set_state(self.mode, True)
        self.pause_btn.setVisible(True)
        self.pause_btn.setText("⏸")
        self.snap_btn.setVisible(not timelapse)
        for b in self.mode_group.buttons():
            b.setEnabled(False)
        self.fmt_combo.setEnabled(False)
        self.dev_combo.setEnabled(False)
        self._rec_ui_timer.start()
        self._update_rec_ui()
        self._update_mic()

    def _feed_recorder(self, img: QImage):
        if self.rec_paused or self.recorder is None:
            return
        if self.rec_timelapse:
            now = time.monotonic()
            if now - self._tl_last < self.tl_spin.value():
                return
            self._tl_last = now
            ts = int(self._tl_count * 1_000_000 / self.rec_fps)
            self._tl_count += 1
        else:
            ts = (self.rec_clock.elapsed() - self._paused_ms) * 1000
            if ts <= self._last_ts:
                return
        self._last_ts = ts
        if img.size() != self.rec_size:
            img = img.scaled(self.rec_size, Qt.AspectRatioMode.IgnoreAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        img = img.convertToFormat(QImage.Format.Format_ARGB32)
        vf = QVideoFrame(img)
        vf.setStartTime(ts)
        vf.setEndTime(ts + int(1_000_000 / self.rec_fps))
        self.frame_input.sendVideoFrame(vf)

    def toggle_pause(self):
        if self.recorder is None:
            return
        if self.rec_paused:
            self._paused_ms += self.rec_clock.elapsed() - self._pause_started
            self.rec_paused = False
            self.recorder.record()
            self.pause_btn.setText("⏸")
        else:
            self._pause_started = self.rec_clock.elapsed()
            self.rec_paused = True
            self.recorder.pause()
            self.pause_btn.setText("▶")
        self._update_rec_ui()

    def toggle_record_shortcut(self):
        if self.recorder is not None:
            self.stop_recording()
        else:
            self._set_mode("video")
            self.shutter_pressed()

    def stop_recording(self):
        if self.recorder is None:
            return
        rec = self.recorder
        self.recorder = None
        self._finishing.append(self._rec_objs)
        rec.stop()
        self.sounds.play("rec_stop")
        self._rec_ui_timer.stop()
        self.view.recording_text = ""
        self.view.recording_paused = False
        self.view.update()
        self.shutter.set_state(self.mode, False)
        self.pause_btn.setVisible(False)
        self.snap_btn.setVisible(False)
        for b in self.mode_group.buttons():
            b.setEnabled(True)
        self.fmt_combo.setEnabled(True)
        self.dev_combo.setEnabled(True)
        self._pending_video = self.rec_path
        self.audio_input = None
        self._update_mic()

    def _rec_error(self, _err, text):
        if self.recorder is not None and self.recorder is self.sender():
            if self.rec_codec == "h264":
                self.settings.setValue(self._h264_key, False)   # Auto will use MPEG-4 next time
            self.stop_recording()
        self.view.toast(f"Recording failed: {text}", 5)

    def _rec_state(self, state):
        if state != QMediaRecorder.RecorderState.StoppedState:
            return
        rec = self.sender()
        for objs in list(self._finishing):
            if objs[0] is rec:
                self._finishing.remove(objs)
                for o in objs:
                    if o is not None:
                        o.deleteLater()
        path, self._pending_video = getattr(self, "_pending_video", None), None
        if not path:
            return
        if os.path.exists(path) and os.path.getsize(path) > 0:
            self.gallery.add_file(path)
            self._update_last_thumb(path)
            self.view.toast(f"Saved {os.path.basename(path)}", 2)
        else:
            for p in (path, thumb_path_for(path)):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _update_rec_ui(self):
        if self.recorder is None:
            return
        if self.rec_timelapse:
            secs = self._tl_count / self.rec_fps
            self.view.recording_text = f"TL {self._tl_count} fr · {secs:4.1f}s"
        else:
            ms = self.rec_clock.elapsed() - self._paused_ms
            if self.rec_paused:
                ms = self._pause_started - self._paused_ms
            s = ms // 1000
            self.view.recording_text = f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 \
                else f"{s // 60:02d}:{s % 60:02d}"
        self.view.recording_paused = self.rec_paused
        self.view.update()

    def _fill_mics(self):
        cur = self.mic_combo.currentData() if self.mic_combo.count() else \
            self.settings.value("video/microphone", AUTO, str)
        self.mic_combo.blockSignals(True)
        self.mic_combo.clear()
        self.mic_combo.addItem("Auto (prefer external)", AUTO)
        self.mic_combo.addItem("System default", DEFAULT)
        for m in self.mics.mics():
            label = m.name.replace("Comet Lake PCH-LP cAVS ", "")
            if not m.plugged:
                label += " (unplugged)"
            elif m.external:
                label += "  · external"
            self.mic_combo.addItem(label, m.id)
            self.mic_combo.setItemData(self.mic_combo.count() - 1, m.name, Qt.ItemDataRole.ToolTipRole)
        idx = self.mic_combo.findData(cur)
        self.mic_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.mic_combo.blockSignals(False)

    def _mic_choice(self) -> str:
        c = self.mic_combo.currentData()
        return AUTO if c is None else c

    def _mics_changed(self):
        mics = self.mics.mics()
        plugged = {m.id: m for m in mics if m.plugged}
        before = self._known_mics
        self._known_mics = set(plugged)
        self._fill_mics()
        if before is not None:
            choice = self._mic_choice()
            for mid in self._known_mics - before:
                m = plugged[mid]
                using = choice == AUTO and m.external
                self.view.toast(f"🎙 {self._short(m.name)} connected" + (" — using it" if using else ""), 3)
            for mid in before - self._known_mics:
                self.view.toast("🎙 Microphone disconnected — switched to "
                                + self._short(self.mics.resolve(choice).name if self.mics.resolve(choice) else "none"), 3)
            # keep a recording going on the new mic if its mic vanished
            if self.recorder is not None and getattr(self, "audio_input", None) is not None \
                    and getattr(self, "rec_mic_id", None) not in plugged:
                mic = self.mics.resolve(choice)
                if mic is not None:
                    self.audio_input.setDevice(mic.device)
                    self.rec_mic_id = mic.id
        self._update_mic()

    @staticmethod
    def _short(name: str) -> str:
        return name.replace("Comet Lake PCH-LP cAVS ", "")

    def _update_mic(self):
        """Open the mic for metering only when it matters: video mode with audio
        on, or while recording with audio. Closed otherwise (privacy)."""
        recording_audio = self.recorder is not None and getattr(self, "audio_input", None) is not None
        want = recording_audio or (self.mode == "video" and self.mic_cb.isChecked() and self.recorder is None)
        self.mics.set_polling(self.mode == "video" or self.recorder is not None)
        mic = None
        if want:
            mic = self.mics.resolve(self._mic_choice())
        if mic is not None:
            if recording_audio and self.mic_mon.device_id != getattr(self, "rec_mic_id", None):
                mic = next((m for m in self.mics.mics() if m.id == self.rec_mic_id), mic)
            self.mic_mon.start(mic.device)
        else:
            self.mic_mon.stop()
        show = self.mic_ind_cb.isChecked()
        self.view.mic_live = show and mic is not None
        self.view.mic_name = mic.name if mic else ""
        self.view.mic_pinned = show and self.recorder is not None and not self.rec_timelapse
        self.view.mic_muted = self.recorder is not None and not self.rec_timelapse and not recording_audio
        self.view.set_mic(0.0, 0.0)
        on = self.mic_cb.isChecked()
        self.mic_btn.setText("Mic On" if on else "Mic Off")
        self.mic_btn.setToolTip(f"Record audio: {'on' if on else 'off'} (A)"
                                + (f"\nUsing: {self._short(mic.name)}" if mic else ""))
        self.mic_btn.setVisible(self.mode == "video")
        self.mic_bar.setToolTip(f"Live level of {self._short(mic.name)}" if mic else
                                "Switch to Video mode to see the mic level")

    def _mic_toggled(self, on: bool):
        if self.recorder is None:
            self._update_mic()
            if self.mode == "video":
                self.view.toast("Audio on" if on else "Audio off — videos will be silent", 1.6)

    def _on_mic_level(self, level: float, peak: float):
        # Track the mic's noise floor: falls fast, rises slowly (~4 s), so steady
        # hum/hiss is ignored and only real sound (speech, music) counts as activity.
        dev = self.mic_mon.device_id
        if dev != self._floor_dev:
            self._floor_dev, self._floor = dev, None
        if dev is not None and level > 0:
            if self._floor is None:
                self._floor = level
            elif level < self._floor:
                self._floor += (level - self._floor) * 0.3
            else:
                self._floor += (level - self._floor) * 0.008
        floor = self._floor or 0.0
        t = min(0.97, max(self._mic_min, floor + self._mic_margin))
        self.view.mic_threshold = t
        self.mic_bar.threshold = t
        self.view.set_mic(level, peak)
        self.mic_bar.set_level(level)

    def _set_mic_volume(self, v: int):
        self.mic_mon.gain = v / 100
        if self.recorder is not None and getattr(self, "audio_input", None) is not None:
            self.audio_input.setVolume(v / 100)

    def _set_mic_sens(self, v: int):
        # how far above the background noise a sound must be (meter units; 0.1 = 6 dB)
        # 100 → ~3 dB (reacts to whispers) … 60 → ~11 dB (speech) … 0 → ~27 dB (only loud sounds)
        self._mic_margin = 0.05 + (1 - v / 100) * 0.4
        # and never trigger on near-silence: -51 dBFS at 100 … -39 dBFS at 0
        self._mic_min = 0.15 + (1 - v / 100) * 0.2

    # ============================================================= gallery
    def _update_last_thumb(self, path: str | None = None):
        files = self.gallery.files()
        path = path or (files[0] if files else None)
        self._last_path = path
        if path:
            from .widgets import make_thumb
            self.last_thumb.setIcon(QIcon(make_thumb(path, QSize(52, 52))))
        else:
            self.last_thumb.setIcon(QIcon())

    def _open_last(self):
        if getattr(self, "_last_path", None):
            self.open_viewer(self._last_path)

    def open_viewer(self, path: str):
        files = self.gallery.files()
        if path not in files:
            files.insert(0, path)
        Viewer(files, files.index(path), self).exec()

    def on_file_removed(self, path: str):
        self.gallery.remove_file(path)
        if path.lower().endswith(VIDEO_EXT):
            try:
                os.remove(thumb_path_for(path))
            except OSError:
                pass
        self._update_last_thumb()

    def _show_folder(self):
        home = os.path.expanduser("~")
        text = "~" + self.folder[len(home):] if self.folder.startswith(home) else self.folder
        self.folder_lbl.setText(self.folder_lbl.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, 200))
        self.folder_lbl.setToolTip(self.folder)

    def open_folder(self):
        os.makedirs(self.folder, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(self.folder))

    def _choose_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Save captures to", self.folder)
        if d:
            self.folder = d
            self._show_folder()
            self.gallery.load(d)
            self._update_last_thumb()

    # ================================================================ misc
    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def escape(self):
        if self._countdown_left:
            self._cancel_countdown()
        elif self.isFullScreen():
            self.showNormal()

    def show_help(self):
        rows = "".join(f"<tr><td style='padding:3px 16px 3px 0'><b>{k}</b></td><td>{v}</td></tr>"
                       for k, v in SHORTCUTS)
        QMessageBox.information(
            self, "Kamera shortcuts",
            f"<h3>Kamera {__version__}</h3><table>{rows}</table>"
            f"<p>Mouse wheel zooms, drag pans, double-click resets.<br>"
            f"Captures are saved to <i>{self.folder}</i>.</p>")

    def closeEvent(self, e):
        if self.recorder is not None:
            self.stop_recording()
            # give the muxer a moment to finalise the file
            t = time.monotonic()
            while self._finishing and time.monotonic() - t < 5:
                QApplication.processEvents()
                time.sleep(0.02)
        self._save_settings()
        self.mic_mon.stop()
        self._stop_camera()
        self.pipe.shutdown()
        super().closeEvent(e)


STYLE = """
QMainWindow, QWidget { background: #16171b; color: #e6e6e6; }
QFrame#bar { background: #101114; border-top: 1px solid #24262c; }
QTabWidget#panel::pane { border: none; border-left: 1px solid #24262c; }
QTabBar::tab { background: #16171b; padding: 8px 18px; color: #9a9ca3; border: none; }
QTabBar::tab:selected { color: white; border-bottom: 2px solid #ff5c5c; }
QGroupBox { border: 1px solid #26282e; border-radius: 10px; margin-top: 14px; padding: 10px 8px 8px 8px; }
QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 4px; color: #9a9ca3; }
QPushButton { background: #24262c; border: 1px solid #2f3239; border-radius: 8px; padding: 6px 12px; }
QPushButton:hover { background: #2c2f36; }
QPushButton#mode { border-radius: 14px; padding: 6px 14px; background: transparent; border: none; color: #9a9ca3; }
QPushButton#mode:checked { background: #2a2c33; color: white; }
QPushButton#mode:disabled { color: #555; }
QToolButton#chip { background: transparent; border: 1px solid #2f3239; border-radius: 14px; padding: 5px 10px; }
QToolButton#chip:hover { background: #24262c; }
QToolButton#chip:checked { background: #30323a; border-color: #ff5c5c; }
QToolButton#round { background: #24262c; border-radius: 22px; font-size: 16px; }
QToolButton#thumb { background: #24262c; border: 2px solid #3a3d45; border-radius: 10px; }
QToolButton { background: transparent; border: none; padding: 4px 8px; }
QToolButton:checked { color: #ff8c8c; }
QComboBox, QDoubleSpinBox { background: #22242a; border: 1px solid #2f3239; border-radius: 6px; padding: 4px 8px; }
QListWidget { background: #121316; border: none; }
QListWidget#filters::item { border-radius: 8px; padding: 2px; color: #bbb; }
QListWidget#filters::item:selected { background: #34363e; color: white; }
QListWidget::item:selected { background: #34363e; border-radius: 6px; }
QSlider::groove:horizontal { height: 4px; background: #2f3239; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #ff5c5c; border-radius: 2px; }
QSlider::handle:horizontal { background: white; width: 14px; margin: -6px 0; border-radius: 7px; }
QScrollArea { border: none; }
QCheckBox::indicator { width: 16px; height: 16px; border: 1px solid #555a64; border-radius: 4px; background: #1c1d22; }
QCheckBox::indicator:checked { background: #ff5c5c; border-color: #ff5c5c; image: none; }
QCheckBox::indicator:hover { border-color: #ff8c8c; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 0; }
QScrollBar::handle:vertical { background: #3a3d45; border-radius: 5px; min-height: 24px; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 0; }
QScrollBar::handle:horizontal { background: #3a3d45; border-radius: 5px; min-width: 24px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QToolTip { background: #24262c; color: white; border: 1px solid #3a3d45; }
"""


def setup_app(app: QApplication) -> None:
    app.setApplicationName("Kamera")
    app.setOrganizationName("kamera")
    app.setDesktopFileName("kamera")
    app.setStyle("Fusion")
    pal = app.palette()
    for role, col in ((QPalette.ColorRole.Window, "#16171b"), (QPalette.ColorRole.Base, "#1c1d22"),
                      (QPalette.ColorRole.Text, "#e6e6e6"), (QPalette.ColorRole.WindowText, "#e6e6e6"),
                      (QPalette.ColorRole.Button, "#24262c"), (QPalette.ColorRole.ButtonText, "#e6e6e6"),
                      (QPalette.ColorRole.Highlight, "#ff5c5c"), (QPalette.ColorRole.HighlightedText, "#ffffff")):
        pal.setColor(role, QColor(col))
    app.setPalette(pal)
    app.setStyleSheet(STYLE)


def main():
    os.environ.setdefault("QT_MEDIA_BACKEND", "ffmpeg")
    os.environ.setdefault("QT_LOGGING_RULES", "qt.multimedia.ffmpeg*=false")
    app = QApplication(sys.argv)
    setup_app(app)
    w = MainWindow()
    w.show()
    sys.exit(app.exec())
