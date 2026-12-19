"""Custom widgets: viewfinder, shutter button, gallery, viewer, controls panel."""
from __future__ import annotations

import os
import time

from PySide6.QtCore import (QEasingCurve, QFileInfo, QPointF, QPropertyAnimation, QRectF, QSize,
                            Qt, QTimer, QUrl, Property, Signal)
from PySide6.QtGui import (QAction, QColor, QDesktopServices, QFont, QIcon, QImage, QImageReader,
                           QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QGuiApplication)
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel,
                               QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QSizePolicy,
                               QSlider, QStackedWidget, QStyle, QToolButton, QVBoxLayout, QWidget)

from . import v4l2

ACCENT = QColor("#ff5c5c")
PHOTO_EXT = (".jpg", ".jpeg", ".png", ".webp")
VIDEO_EXT = (".mp4", ".mkv", ".webm", ".mov")


# ---------------------------------------------------------------------------
class Viewfinder(QWidget):
    """Paints the live image plus all HUD overlays."""

    zoomRequested = Signal(float, QPointF)   # wheel delta factor, focus (0..1 of frame)
    panRequested = Signal(QPointF)           # delta in frame fractions
    resetZoom = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(320, 180)
        self.setMouseTracking(True)
        self.image = QImage()
        self.message = "Starting camera…"
        self.grid = False
        self.countdown = 0
        self.recording_text = ""
        self.recording_paused = False
        self.zoom = 1.0
        self.info = ""
        self.show_info = True
        self.motion_armed = False
        self.motion_level = 0.0
        # microphone indicator
        self.mic_level = 0.0          # 0..1 meter
        self.mic_peak = 0.0
        self.mic_threshold = 0.4      # meter level that counts as "sound"
        self.mic_live = False         # mic is open (being monitored)
        self.mic_pinned = False       # always show (e.g. while recording with audio)
        self.mic_muted = False        # recording without audio
        self.mic_name = ""
        self._mic_until = 0.0
        self._mic_hot = 0
        self._mic_opacity = 0.0
        self._clip_until = 0.0
        self._mic_anim = QTimer(self, interval=33, timeout=self._mic_fade)
        self._flash = 0.0
        self._toast = ""
        self._toast_until = 0.0
        self._drag = None
        self._blink = True
        self._blink_timer = QTimer(self, interval=500, timeout=self._toggle_blink)
        self._blink_timer.start()
        self._flash_anim = QPropertyAnimation(self, b"flash", self)
        self._flash_anim.setDuration(320)
        self._flash_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

    def _toggle_blink(self):
        self._blink = not self._blink
        if self.recording_text or self._toast:
            self.update()

    # flash property for the shutter animation
    def _get_flash(self):
        return self._flash

    def _set_flash(self, v):
        self._flash = v
        self.update()

    flash = Property(float, _get_flash, _set_flash)

    def do_flash(self):
        self._flash_anim.stop()
        self._flash_anim.setStartValue(0.85)
        self._flash_anim.setEndValue(0.0)
        self._flash_anim.start()

    def set_mic(self, level: float, peak: float):
        self.mic_level, self.mic_peak = level, peak
        now = time.monotonic()
        self._mic_hot = self._mic_hot + 1 if level >= self.mic_threshold else 0
        if self.mic_live and self._mic_hot >= 2:  # ~66 ms of sound, not a single click
            self._mic_until = now + 1.5       # pop up, linger a moment after sound stops
        if peak >= 0.98:
            self._clip_until = now + 0.8
        if not self._mic_anim.isActive() and (self._mic_wanted() or self._mic_opacity > 0):
            self._mic_anim.start()
        if self._mic_opacity > 0:
            self.update(self._mic_rect().toAlignedRect().adjusted(-2, -2, 2, 2))

    def _mic_wanted(self) -> bool:
        return self.mic_pinned or (self.mic_live and time.monotonic() < self._mic_until)

    def _mic_fade(self):
        target = 1.0 if self._mic_wanted() else 0.0
        step = 0.18 if target > self._mic_opacity else 0.06
        if abs(target - self._mic_opacity) <= step:
            self._mic_opacity = target
            if target == 0.0:
                self._mic_anim.stop()
        else:
            self._mic_opacity += step if target > self._mic_opacity else -step
        self.update(self._mic_rect().toAlignedRect().adjusted(-2, -2, 2, 2))

    def _mic_rect(self) -> QRectF:
        y = 48 if self.motion_armed else 14
        return QRectF(self.width() - 196, y, 182, 30)

    def _paint_mic(self, p: QPainter):
        if self._mic_opacity <= 0.01:
            return
        p.save()
        p.setOpacity(self._mic_opacity)
        r = self._mic_rect()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 160))
        p.drawRoundedRect(r, 15, 15)
        # mic glyph
        cx, cy = r.left() + 20, r.center().y()
        hot = self.mic_live and not self.mic_muted and self.mic_level >= self.mic_threshold
        col = QColor("#7ee08f") if hot else QColor(230, 230, 230)
        if self.mic_muted:
            col = QColor(160, 160, 160)
        p.setBrush(col)
        p.drawRoundedRect(QRectF(cx - 4, cy - 9, 8, 12), 4, 4)
        pen = QPen(col, 1.8)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(QRectF(cx - 7, cy - 6, 14, 12), 200 * 16, 140 * 16)
        p.drawLine(QPointF(cx, cy + 6), QPointF(cx, cy + 9))
        if self.mic_muted:
            p.setPen(QPen(ACCENT, 2.2))
            p.drawLine(QPointF(cx - 8, cy - 9), QPointF(cx + 8, cy + 9))
            p.setPen(QColor(200, 200, 200))
            f = QFont()
            f.setPointSize(9)
            p.setFont(f)
            p.drawText(r.adjusted(36, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter, "Mic off")
            p.restore()
            return
        # level segments
        n = 14
        x0, w = r.left() + 36, r.width() - 50
        seg = w / n
        lit = int(round(self.mic_level * n))
        for i in range(n):
            frac = (i + 1) / n
            if i < lit:
                c = QColor("#5ad17a") if frac < 0.7 else QColor("#ffd34d") if frac < 0.9 else ACCENT
            else:
                c = QColor(255, 255, 255, 40)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(c)
            p.drawRoundedRect(QRectF(x0 + i * seg + 1, cy - 6, seg - 2.5, 12), 1.5, 1.5)
        # sensitivity marker
        mx = x0 + self.mic_threshold * w
        p.setPen(QPen(QColor(255, 255, 255, 150), 1))
        p.drawLine(QPointF(mx, cy - 9), QPointF(mx, cy + 9))
        if time.monotonic() < self._clip_until:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(ACCENT)
            p.drawEllipse(QPointF(r.right() - 9, cy), 4, 4)
        p.restore()

    def toast(self, text: str, secs: float = 2.5):
        self._toast = text
        self._toast_until = time.monotonic() + secs
        QTimer.singleShot(int(secs * 1000) + 50, self.update)
        self.update()

    def set_image(self, img: QImage):
        self.image = img
        self.message = ""
        self.update()

    def image_rect(self) -> QRectF:
        if self.image.isNull():
            return QRectF(self.rect())
        iw, ih = self.image.width(), self.image.height()
        s = min(self.width() / iw, self.height() / ih)
        w, h = iw * s, ih * s
        return QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h)

    def paintEvent(self, _):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0b0b0d"))
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = self.image_rect()
        if not self.image.isNull():
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            p.drawImage(r, self.image)

        if self.grid and not self.image.isNull():
            p.setPen(QPen(QColor(255, 255, 255, 90), 1))
            for i in (1, 2):
                x = r.left() + r.width() * i / 3
                y = r.top() + r.height() * i / 3
                p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
                p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))

        if self.message:
            p.setPen(QColor("#bbbbbb"))
            f = QFont()
            f.setPointSize(14)
            p.setFont(f)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.message)

        # top-left: info / REC
        y = 14
        if self.recording_text:
            pill = QRectF(14, y, 150, 30)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 150))
            p.drawRoundedRect(pill, 15, 15)
            if self.recording_paused:
                p.setBrush(QColor("#ffcc33"))
                p.drawRect(QRectF(26, y + 9, 4, 12))
                p.drawRect(QRectF(33, y + 9, 4, 12))
            elif self._blink:
                p.setBrush(ACCENT)
                p.drawEllipse(QPointF(31, y + 15), 6, 6)
            p.setPen(QColor("white"))
            f = QFont("monospace")
            f.setPointSize(11)
            f.setBold(True)
            p.setFont(f)
            p.drawText(pill.adjusted(30, 0, 0, 0), Qt.AlignmentFlag.AlignVCenter, self.recording_text)
            y += 38
        if self.show_info and self.info and not self.message:
            f = QFont()
            f.setPointSize(9)
            p.setFont(f)
            p.setPen(QColor(255, 255, 255, 170))
            p.drawText(QRectF(16, y, 400, 20), Qt.AlignmentFlag.AlignLeft, self.info)
        if self.motion_armed:
            f = QFont()
            f.setPointSize(9)
            f.setBold(True)
            p.setFont(f)
            lvl = min(1.0, self.motion_level * 8)
            box = QRectF(self.width() - 150, 14, 136, 26)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 150))
            p.drawRoundedRect(box, 13, 13)
            p.setBrush(QColor(80, 220, 120) if lvl < 0.5 else QColor(255, 120, 80))
            p.drawRoundedRect(QRectF(box.left() + 8, box.top() + 18, 120 * lvl, 3), 1.5, 1.5)
            p.setPen(QColor("white"))
            p.drawText(box.adjusted(0, 2, 0, -6), Qt.AlignmentFlag.AlignCenter, "MOTION ARMED")

        self._paint_mic(p)

        if self.zoom > 1.01:
            f = QFont()
            f.setPointSize(11)
            f.setBold(True)
            p.setFont(f)
            box = QRectF(self.width() / 2 - 32, 14, 64, 26)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 150))
            p.drawRoundedRect(box, 13, 13)
            p.setPen(QColor("#ffd34d"))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, f"{self.zoom:.1f}×")

        if self.countdown > 0:
            f = QFont()
            f.setPixelSize(int(min(self.width(), self.height()) * 0.35))
            f.setBold(True)
            p.setFont(f)
            path = QPainterPath()
            text = str(self.countdown)
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(text)
            path.addText(QPointF((self.width() - tw) / 2, (self.height() + fm.ascent() * 0.7) / 2), f, text)
            p.setPen(QPen(QColor(0, 0, 0, 160), 6))
            p.setBrush(QColor(255, 255, 255, 230))
            p.drawPath(path)

        if self._toast and time.monotonic() < self._toast_until:
            f = QFont()
            f.setPointSize(10)
            p.setFont(f)
            fm = p.fontMetrics()
            w = fm.horizontalAdvance(self._toast) + 32
            box = QRectF((self.width() - w) / 2, self.height() - 54, w, 34)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(20, 20, 24, 220))
            p.drawRoundedRect(box, 17, 17)
            p.setPen(QColor("white"))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, self._toast)
        elif self._toast:
            self._toast = ""

        if self._flash > 0.01:
            p.fillRect(self.rect(), QColor(255, 255, 255, int(255 * self._flash)))
        p.end()

    # zoom & pan with mouse
    def _frac(self, pos) -> QPointF:
        r = self.image_rect()
        return QPointF(min(max((pos.x() - r.left()) / max(r.width(), 1), 0), 1),
                       min(max((pos.y() - r.top()) / max(r.height(), 1), 0), 1))

    def wheelEvent(self, e):
        steps = e.angleDelta().y() / 120
        if steps:
            self.zoomRequested.emit(1.15 ** steps, self._frac(e.position()))

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self.zoom > 1.01:
            self._drag = e.position()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        if self._drag is not None:
            r = self.image_rect()
            d = e.position() - self._drag
            self._drag = e.position()
            self.panRequested.emit(QPointF(-d.x() / max(r.width(), 1) / self.zoom,
                                           -d.y() / max(r.height(), 1) / self.zoom))

    def mouseReleaseEvent(self, e):
        self._drag = None
        self.unsetCursor()

    def mouseDoubleClickEvent(self, e):
        self.resetZoom.emit()


# ---------------------------------------------------------------------------
class LevelBar(QWidget):
    """Small horizontal mic meter with a draggable-looking threshold marker."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(14)
        self.setMinimumWidth(60)
        self.level = 0.0
        self.threshold = 0.4

    def set_level(self, v: float):
        self.level = v
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(0, 3, 0, -3)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#2a2c33"))
        p.drawRoundedRect(r, 4, 4)
        hot = self.level >= self.threshold
        p.setBrush(QColor("#5ad17a") if hot else QColor("#8a8f9a"))
        p.drawRoundedRect(QRectF(r.left(), r.top(), r.width() * self.level, r.height()), 4, 4)
        x = r.left() + r.width() * self.threshold
        p.setPen(QPen(QColor("white"), 2))
        p.drawLine(QPointF(x, 0), QPointF(x, self.height()))
        p.end()


# ---------------------------------------------------------------------------
class ShutterButton(QToolButton):
    """Big round shutter. Mode: photo / video / timelapse; active = recording."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(72, 72)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mode = "photo"
        self.active = False
        self._press = 0.0

    def set_state(self, mode: str, active: bool):
        self.mode, self.active = mode, active
        self.setToolTip({"photo": "Take photo (Space)", "video": "Start/stop recording (Space)",
                         "timelapse": "Start/stop time-lapse (Space)"}[mode])
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        c = QPointF(self.width() / 2, self.height() / 2)
        p.setPen(QPen(QColor("white"), 4))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(c, 32, 32)
        down = self.isDown()
        p.setPen(Qt.PenStyle.NoPen)
        if self.mode == "photo":
            p.setBrush(QColor("#dddddd") if down else QColor("white"))
            rr = 23 if down else 26
            p.drawEllipse(c, rr, rr)
        else:
            col = ACCENT if self.mode == "video" else QColor("#ffb648")
            p.setBrush(col.darker(120) if down else col)
            if self.active:
                p.drawRoundedRect(QRectF(c.x() - 13, c.y() - 13, 26, 26), 5, 5)
            else:
                rr = 22 if down else 25
                p.drawEllipse(c, rr, rr)
        p.end()


# ---------------------------------------------------------------------------
def _video_badge(pix: QPixmap) -> QPixmap:
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(0, 0, 0, 140))
    c = QPointF(pix.width() / 2, pix.height() / 2)
    p.drawEllipse(c, 14, 14)
    p.setBrush(QColor("white"))
    path = QPainterPath()
    path.moveTo(c.x() - 4, c.y() - 7)
    path.lineTo(c.x() + 7, c.y())
    path.lineTo(c.x() - 4, c.y() + 7)
    path.closeSubpath()
    p.drawPath(path)
    p.end()
    return pix


def thumb_dir() -> str:
    from PySide6.QtCore import QStandardPaths
    d = os.path.join(QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.CacheLocation), "thumbs")
    os.makedirs(d, exist_ok=True)
    return d


def thumb_path_for(video_path: str) -> str:
    key = f"{os.path.basename(video_path)}"
    return os.path.join(thumb_dir(), key + ".jpg")


def make_thumb(path: str, size=QSize(120, 80)) -> QPixmap:
    pix = QPixmap(size)
    pix.fill(QColor("#222"))
    src = QImage()
    if path.lower().endswith(PHOTO_EXT):
        r = QImageReader(path)
        r.setAutoTransform(True)
        s = r.size()
        if s.isValid():
            r.setScaledSize(s.scaled(size * 2, Qt.AspectRatioMode.KeepAspectRatioByExpanding))
        src = r.read()
    else:
        tp = thumb_path_for(path)
        if os.path.exists(tp):
            src = QImage(tp)
    if not src.isNull():
        scaled = src.scaled(size, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                            Qt.TransformationMode.SmoothTransformation)
        p = QPainter(pix)
        p.drawImage(QPointF((size.width() - scaled.width()) / 2, (size.height() - scaled.height()) / 2), scaled)
        p.end()
    if path.lower().endswith(VIDEO_EXT):
        pix = _video_badge(pix)
    return pix


class Gallery(QListWidget):
    """Horizontal strip of recent captures."""

    openRequested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setViewMode(QListWidget.ViewMode.IconMode)
        self.setFlow(QListWidget.Flow.LeftToRight)
        self.setWrapping(False)
        self.setMovement(QListWidget.Movement.Static)
        self.setIconSize(QSize(120, 80))
        self.setFixedHeight(104)
        self.setSpacing(4)
        self.setHorizontalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)
        self.itemActivated.connect(lambda it: self.openRequested.emit(it.data(Qt.ItemDataRole.UserRole)))
        self.folder = ""
        self._pending: list[str] = []
        self._loader = QTimer(self, interval=0, timeout=self._load_some)

    def files(self) -> list[str]:
        return [self.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.count())]

    def load(self, folder: str):
        self.folder = folder
        self.clear()
        try:
            names = [os.path.join(folder, n) for n in os.listdir(folder)
                     if n.lower().endswith(PHOTO_EXT + VIDEO_EXT)]
        except OSError:
            names = []
        names.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        self._pending = names[:300]
        for path in self._pending:
            it = QListWidgetItem()
            it.setData(Qt.ItemDataRole.UserRole, path)
            it.setToolTip(os.path.basename(path))
            it.setSizeHint(QSize(124, 84))
            self.addItem(it)
        self._next = 0
        self._loader.start()

    def _load_some(self):
        # load thumbnails a few at a time so the UI never stalls
        for _ in range(4):
            if self._next >= self.count():
                self._loader.stop()
                return
            it = self.item(self._next)
            it.setIcon(QIcon(make_thumb(it.data(Qt.ItemDataRole.UserRole))))
            self._next += 1

    def add_file(self, path: str):
        it = QListWidgetItem(QIcon(make_thumb(path)), "")
        it.setData(Qt.ItemDataRole.UserRole, path)
        it.setToolTip(os.path.basename(path))
        it.setSizeHint(QSize(124, 84))
        self.insertItem(0, it)
        if hasattr(self, "_next"):
            self._next += 1
        self.scrollToItem(it)

    def refresh_file(self, path: str):
        for i in range(self.count()):
            it = self.item(i)
            if it.data(Qt.ItemDataRole.UserRole) == path:
                it.setIcon(QIcon(make_thumb(path)))

    def remove_file(self, path: str):
        for i in range(self.count()):
            if self.item(i).data(Qt.ItemDataRole.UserRole) == path:
                self.takeItem(i)
                if hasattr(self, "_next") and i < self._next:
                    self._next -= 1
                return

    def _menu(self, pos):
        it = self.itemAt(pos)
        if not it:
            return
        path = it.data(Qt.ItemDataRole.UserRole)
        m = QMenu(self)
        m.addAction("Open", lambda: self.openRequested.emit(path))
        m.addAction("Open with default app", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(path)))
        m.addAction("Show in folder", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path))))
        if path.lower().endswith(PHOTO_EXT):
            m.addAction("Copy image", lambda: QGuiApplication.clipboard().setImage(QImage(path)))
        m.addAction("Copy path", lambda: QGuiApplication.clipboard().setText(path))
        m.addSeparator()
        m.addAction("Move to trash", lambda: trash_file(self, path))
        m.exec(self.mapToGlobal(pos))


def trash_file(widget: QWidget, path: str) -> bool:
    from PySide6.QtCore import QFile
    ok = QFile.moveToTrash(path)
    if not ok:
        if QMessageBox.question(widget, "Delete", f"Couldn't move to trash.\nDelete {os.path.basename(path)} permanently?") \
                != QMessageBox.StandardButton.Yes:
            return False
        try:
            os.remove(path)
        except OSError:
            return False
    gal = widget if isinstance(widget, Gallery) else widget.findChild(Gallery)
    win = widget.window()
    if hasattr(win, "on_file_removed"):
        win.on_file_removed(path)
    elif gal:
        gal.remove_file(path)
    return True


# ---------------------------------------------------------------------------
class Viewer(QDialog):
    """Built-in viewer for photos and videos with prev/next."""

    def __init__(self, files: list[str], index: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Kamera — Viewer")
        self.resize(1000, 680)
        self.files, self.index = files, index
        self.stack = QStackedWidget()
        self.photo = QLabel(alignment=Qt.AlignmentFlag.AlignCenter)
        self.photo.setMinimumSize(200, 150)
        self.photo.setStyleSheet("background:#0b0b0d;")
        self.video = QVideoWidget()
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.stack.addWidget(self.photo)
        self.stack.addWidget(self.video)

        self.title = QLabel()
        self.title.setStyleSheet("color:#ccc;")
        btn = lambda t, tip, fn: self._btn(t, tip, fn)
        self.prev_b = btn("◀", "Previous (←)", lambda: self.step(-1))
        self.next_b = btn("▶", "Next (→)", lambda: self.step(1))
        self.play_b = btn("⏯", "Play/pause (Space)", self.toggle_play)
        self.seek = QSlider(Qt.Orientation.Horizontal)
        self.seek.sliderMoved.connect(self.player.setPosition)
        self.player.durationChanged.connect(lambda d: self.seek.setRange(0, d))
        self.player.positionChanged.connect(lambda p: (not self.seek.isSliderDown()) and self.seek.setValue(p))
        ext = btn("Open externally", "Open with the default app",
                  lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(self.current())))
        copy = btn("Copy", "Copy image to clipboard", self.copy)
        self.copy_b = copy
        dele = btn("Delete", "Move to trash (Del)", self.delete)

        bar = QHBoxLayout()
        for w in (self.prev_b, self.next_b, self.play_b):
            bar.addWidget(w)
        bar.addWidget(self.seek, 1)
        bar.addWidget(self.title, 1)
        for w in (copy, ext, dele):
            bar.addWidget(w)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 8)
        lay.addWidget(self.stack, 1)
        bar.setContentsMargins(8, 0, 8, 0)
        lay.addLayout(bar)
        self.show_current()

    def _btn(self, text, tip, fn):
        b = QPushButton(text)
        b.setToolTip(tip)
        b.clicked.connect(fn)
        return b

    def current(self) -> str:
        return self.files[self.index]

    def show_current(self):
        self.player.stop()
        if not self.files:
            self.close()
            return
        path = self.current()
        self.title.setText(f"{os.path.basename(path)}   ({self.index + 1}/{len(self.files)})")
        is_video = path.lower().endswith(VIDEO_EXT)
        self.play_b.setVisible(is_video)
        self.seek.setVisible(is_video)
        self.copy_b.setVisible(not is_video)
        self.title.setVisible(True)
        if is_video:
            self.stack.setCurrentWidget(self.video)
            self.player.setSource(QUrl.fromLocalFile(path))
            self.player.play()
        else:
            self.stack.setCurrentWidget(self.photo)
            r = QImageReader(path)
            r.setAutoTransform(True)
            self._img = r.read()
            self._fit()

    def _fit(self):
        if self.stack.currentWidget() is self.photo and getattr(self, "_img", None) is not None \
                and not self._img.isNull():
            self.photo.setPixmap(QPixmap.fromImage(self._img.scaled(
                self.photo.size(), Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation)))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._fit()

    def step(self, d):
        if self.files:
            self.index = (self.index + d) % len(self.files)
            self.show_current()

    def toggle_play(self):
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def copy(self):
        QGuiApplication.clipboard().setImage(QImage(self.current()))

    def delete(self):
        path = self.current()
        self.player.stop()
        self.player.setSource(QUrl())
        if trash_file(self.parent() or self, path):
            self.files.pop(self.index)
            if not self.files:
                self.close()
                return
            self.index %= len(self.files)
            self.show_current()

    def keyPressEvent(self, e):
        k = e.key()
        if k == Qt.Key.Key_Left:
            self.step(-1)
        elif k == Qt.Key.Key_Right:
            self.step(1)
        elif k == Qt.Key.Key_Space:
            self.toggle_play()
        elif k == Qt.Key.Key_Delete:
            self.delete()
        else:
            super().keyPressEvent(e)

    def closeEvent(self, e):
        self.player.stop()
        super().closeEvent(e)


# ---------------------------------------------------------------------------
class HardwareControls(QWidget):
    """Auto-generated UI for the camera's V4L2 controls."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.form = QFormLayout(self)
        self.form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.ctrl: v4l2.Controls | None = None
        self.widgets: dict[int, QWidget] = {}
        self._defaults: dict[int, int] = {}

    def set_device(self, path: str | None):
        while self.form.rowCount():
            self.form.removeRow(0)
        self.widgets.clear()
        if self.ctrl:
            self.ctrl.close()
            self.ctrl = None
        if not path or not path.startswith("/dev/video"):
            self.form.addRow(QLabel("No hardware controls available."))
            return
        try:
            self.ctrl = v4l2.Controls(path)
            controls = self.ctrl.list()
        except OSError:
            controls = []
        if not controls:
            self.form.addRow(QLabel("No hardware controls available."))
            return
        for c in controls:
            self._defaults[c.id] = c.default
            val = self.ctrl.get(c.id)
            val = c.default if val is None else val
            if c.type == v4l2.CTRL_BOOLEAN:
                w = QCheckBox()
                w.setChecked(bool(val))
                w.toggled.connect(lambda v, cid=c.id: self._set(cid, int(v)))
            elif c.type in (v4l2.CTRL_MENU, v4l2.CTRL_INTEGER_MENU):
                w = QComboBox()
                w.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
                w.setMinimumContentsLength(6)
                w.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
                for k, label in c.menu.items():
                    w.addItem(label, k)
                w.setCurrentIndex(max(0, w.findData(val)))
                w.currentIndexChanged.connect(lambda _i, cid=c.id, ww=w: self._set(cid, ww.currentData()))
            elif c.type == v4l2.CTRL_BUTTON:
                w = QPushButton("Trigger")
                w.clicked.connect(lambda _=False, cid=c.id: self._set(cid, 1))
            else:
                w = QWidget()
                h = QHBoxLayout(w)
                h.setContentsMargins(0, 0, 0, 0)
                s = QSlider(Qt.Orientation.Horizontal)
                s.setRange(c.minimum, c.maximum)
                s.setSingleStep(max(1, c.step))
                s.setValue(val)
                lab = QLabel(str(val))
                lab.setMinimumWidth(36)
                lab.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                s.valueChanged.connect(lambda v, cid=c.id, l=lab: (l.setText(str(v)), self._set(cid, v)))
                h.addWidget(s, 1)
                h.addWidget(lab)
                w.slider = s
            w.setEnabled(not c.inactive)
            name = c.name.replace(", ", " · ")
            self.form.addRow(name, w)
            self.widgets[c.id] = w
        reset = QPushButton("Reset to defaults")
        reset.clicked.connect(self.reset)
        self.form.addRow(reset)

    def _set(self, cid: int, value: int):
        if self.ctrl:
            self.ctrl.set(cid, value)
            QTimer.singleShot(80, self._refresh_flags)

    def _refresh_flags(self):
        if not self.ctrl:
            return
        for cid, w in self.widgets.items():
            c = self.ctrl.query(cid)
            if c:
                w.setEnabled(not c.inactive)

    def reset(self):
        if not self.ctrl:
            return
        # auto modes first so manual values are accepted / ignored correctly
        for cid, val in self._defaults.items():
            self.ctrl.set(cid, val)
        path = self.ctrl.path
        self.set_device(path)
