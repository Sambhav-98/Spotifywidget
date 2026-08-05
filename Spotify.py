"""
Spotify Desktop Widget - minimal edition
Just the album art, sized to the art itself. Playback controls (previous,
play/pause, next) and a close button are invisible by default and fade in
as translucent circular buttons only when the mouse hovers over the widget.

Extras: system tray icon, remembered position/mode/size, progress bar with
click-to-seek, scroll-wheel volume, like/shuffle/repeat controls, right-click
menu with queue peek and device picker, marquee for long titles, and all
Spotify API calls run on a worker thread so the UI never freezes.
"""

import sys
import os
import json
import time
import queue
import webbrowser
import requests
from PyQt5.QtWidgets import (
    QApplication, QWidget, QLabel, QPushButton, QMenu, QMessageBox,
    QGraphicsOpacityEffect, QGraphicsDropShadowEffect, QSystemTrayIcon,
    QLineEdit, QListWidget, QListWidgetItem, QShortcut
)
from PyQt5.QtCore import (
    Qt, QTimer, QPropertyAnimation, QVariantAnimation, QEasingCurve, QRectF,
    QPointF, QRect, QSize, pyqtSignal, QThread, QSharedMemory
)
from PyQt5.QtGui import (
    QPixmap, QFont, QFontMetrics, QPainter, QPainterPath, QColor, QPen,
    QKeySequence, QIcon, QMovie
)

import spotipy
from spotipy.oauth2 import SpotifyPKCE

import config

SCOPE = ("user-read-playback-state user-modify-playback-state "
         "user-read-currently-playing user-library-read user-library-modify")
CORNER_RADIUS = 18
SPOTIFY_GREEN = QColor(30, 215, 96)

PILL_WIDTH = 300
PILL_HEIGHT = 80
PILL_ART_SIZE = 72
PILL_COLLAPSED = 80  # resting pill state: a circle just big enough for the art
PILL_ART_MARGIN = (PILL_HEIGHT - PILL_ART_SIZE) // 2

SIZE_PRESETS = {"Small": 240, "Medium": 320, "Large": 400}

# Polling cadence. Spotify's rate limit is a rolling 30-second window and
# extended quota is out of reach for a personal app, so the widget spends
# as few requests as it can: nothing at all while hidden, a quick cadence
# only while the pointer is on it, and otherwise just often enough to
# notice changes made from another device. Since the progress bar is gone,
# nothing on screen actually changes mid-track - the next interesting
# moment is the track ending, which we can predict from its duration.
POLL_HOVER_MS = 2000       # pointer on the widget: user is looking/about to act
POLL_PLAYING_MS = 5000     # playing: how fast a skip made elsewhere shows up
POLL_IDLE_MS = 20000       # paused or nothing playing: artwork can't change
POLL_ACTION_MS = 600       # just after our own command, to pick up the result
TRACK_END_GUARD_MS = 1200  # aim just past a track's end to catch the new one

# PKCE flow: no client secret needed. The Client ID alone identifies which
# Spotify app is asking - it isn't a credential, so it's safe to ship baked
# into a distributed app. Each user still authenticates with their own
# Spotify account through Spotify's own login page, opened in their default
# system browser - this code never sees anyone's password, only the
# authorization it's granted at the end.
# Built in main() once the app knows whether a login round-trip is needed.
sp = None


# Shown as the artwork whenever there's no track to show - nothing playing,
# or Spotify unreachable. A phenakistoscope disc, so it reads as a record.
IDLE_GIF = "idle.gif"
IDLE_GIF_SCALE = 400  # decode frames at the largest art size, not 1000x1000


def resource_path(name):
    """Locate a bundled data file both when running from source and from a
    PyInstaller onefile exe, which unpacks its data into a temp dir."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


# --------------------------------------------------------------- App data
def app_data_dir():
    """A stable, absolute folder for the token cache and settings -
    independent of whatever directory the app is launched from, so the
    saved login and preferences are always found."""
    d = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "SpotifyWidget")
    os.makedirs(d, exist_ok=True)
    return d


def get_cache_path():
    return os.path.join(app_data_dir(), ".spotify_cache")


def get_settings_path():
    return os.path.join(app_data_dir(), "settings.json")


def load_settings():
    try:
        with open(get_settings_path(), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(d):
    try:
        with open(get_settings_path(), "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception as e:
        print("Settings save error:", e)


# --------------------------------------------------------- Startup toggle
def startup_bat_path():
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                        "Start Menu", "Programs", "Startup", "SpotifyWidget.bat")


def is_startup_enabled():
    return os.path.exists(startup_bat_path())


def set_startup(enabled):
    path = startup_bat_path()
    try:
        if enabled:
            if getattr(sys, "frozen", False):
                cmd = f'start "" "{sys.executable}"'
            else:
                pyw = sys.executable.replace("python.exe", "pythonw.exe")
                cmd = f'start "" "{pyw}" "{os.path.abspath(__file__)}"'
            with open(path, "w") as f:
                f.write("@echo off\n" + cmd + "\n")
        elif os.path.exists(path):
            os.remove(path)
    except Exception as e:
        print("Startup toggle error:", e)


# ------------------------------------------------------------ Pixmap utils
def make_rounded_pixmap(pixmap, radius):
    rounded = QPixmap(pixmap.size())
    rounded.fill(Qt.transparent)
    painter = QPainter(rounded)
    painter.setRenderHint(QPainter.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(0, 0, pixmap.width(), pixmap.height(), radius, radius)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, pixmap)
    painter.end()
    return rounded


def get_average_color(pixmap):
    """Down-sample the artwork to a single pixel to get its average color."""
    img = pixmap.toImage().scaled(1, 1, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return img.pixelColor(0, 0)


def get_region_average_color(pixmap, rect):
    """Average color of a sub-region of a pixmap (e.g. the strip text sits on)."""
    region = pixmap.copy(rect)
    if region.isNull() or region.width() == 0 or region.height() == 0:
        return QColor(20, 20, 20)
    return get_average_color(region)


def relative_luminance(color):
    """WCAG relative luminance, used to decide whether text should be light or dark."""
    def channel(c):
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * channel(color.red()) + 0.7152 * channel(color.green()) + 0.0722 * channel(color.blue())


def make_pill_background(color, width, height):
    """A translucent, artwork-tinted capsule to sit behind the pill's content."""
    tinted = QColor(color).darker(125)
    tinted.setAlpha(195)
    pm = QPixmap(width, height)
    pm.fill(Qt.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    painter.setBrush(tinted)
    painter.drawRoundedRect(0, 0, width, height, height / 2, height / 2)
    painter.end()
    return pm


def make_tray_icon():
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(29, 185, 84))
    p.drawEllipse(4, 4, 56, 56)
    p.setBrush(QColor(255, 255, 255))
    p.drawRoundedRect(18, 22, 28, 5, 2, 2)
    p.drawRoundedRect(18, 31, 22, 5, 2, 2)
    p.drawRoundedRect(18, 40, 16, 5, 2, 2)
    p.end()
    return QIcon(pm)


# ------------------------------------------------------------- Api worker
class ApiWorker(QThread):
    """All Spotify/network calls run here so the UI thread never blocks on
    a slow connection. Jobs are (tag, callable); results come back on the
    main thread via the done/fail signals."""

    done = pyqtSignal(str, object)
    fail = pyqtSignal(str, str, int)  # tag, message, retry-after seconds (0 = none)

    def __init__(self):
        super().__init__()
        self._jobs = queue.Queue()

    @staticmethod
    def _retry_after(exc):
        """Seconds Spotify asked us to wait, from a 429's Retry-After header."""
        if getattr(exc, "http_status", None) != 429:
            return 0
        headers = getattr(exc, "headers", None) or {}
        for key in ("Retry-After", "retry-after"):
            if key in headers:
                try:
                    return max(1, int(float(headers[key])))
                except (TypeError, ValueError):
                    pass
        return 5  # throttled but no header - back off a little anyway

    def run(self):
        while True:
            item = self._jobs.get()
            if item is None:
                return
            tag, fn = item
            try:
                self.done.emit(tag, fn())
            except Exception as e:
                self.fail.emit(tag, str(e), self._retry_after(e))

    def call(self, tag, fn):
        self._jobs.put((tag, fn))

    def shutdown(self):
        self._jobs.put(None)
        self.wait(2000)


# ------------------------------------------------------------ Hover button
class HoverButton(QPushButton):
    """Circular translucent button used for the hover-reveal controls.
    Icons are hand-drawn vector shapes (not unicode glyphs) so there's never
    a colored emoji-font background box behind them. `active` tints the
    icon Spotify-green (used for like/shuffle/repeat state)."""

    def __init__(self, parent, icon_type, size=44):
        super().__init__("", parent)
        self.icon_type = icon_type
        self.active = False
        self.setCursor(Qt.PointingHandCursor)
        self._apply_style(size)

    def _apply_style(self, size):
        self.setFixedSize(size, size)
        self.setStyleSheet(f"""
            QPushButton {{
                background-color: rgba(0, 0, 0, 110);
                border: none;
                border-radius: {size // 2}px;
            }}
            QPushButton:hover {{ background-color: rgba(0, 0, 0, 170); }}
            QPushButton:pressed {{ background-color: rgba(0, 0, 0, 210); }}
        """)

    def set_size(self, size):
        self._apply_style(size)
        self.update()

    def set_icon_type(self, icon_type):
        if icon_type != self.icon_type:
            self.icon_type = icon_type
            self.update()

    def set_active(self, active):
        if active != self.active:
            self.active = active
            self.update()

    def paintEvent(self, event):
        super().paintEvent(event)  # draws the circular translucent background
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        col = QColor(SPOTIFY_GREEN) if self.active else QColor(255, 255, 255)
        painter.setPen(Qt.NoPen)
        painter.setBrush(col)

        w, h = self.width(), self.height()
        cx, cy = w / 2.0, h / 2.0
        s = min(w, h) * 0.24  # base icon scale

        if self.icon_type == "play":
            path = QPainterPath()
            path.moveTo(cx - s * 0.7, cy - s * 1.1)
            path.lineTo(cx - s * 0.7, cy + s * 1.1)
            path.lineTo(cx + s * 1.1, cy)
            path.closeSubpath()
            painter.drawPath(path)

        elif self.icon_type == "pause":
            bar_w = s * 0.6
            gap = s * 0.35
            painter.drawRoundedRect(QRectF(cx - gap - bar_w, cy - s * 1.1, bar_w, s * 2.2), 2, 2)
            painter.drawRoundedRect(QRectF(cx + gap, cy - s * 1.1, bar_w, s * 2.2), 2, 2)

        elif self.icon_type in ("next", "prev"):
            flip = -1 if self.icon_type == "prev" else 1
            tri_w, tri_h = s * 0.85, s * 1.1
            for offset in (-1, 1):
                base_x = cx + flip * offset * tri_w * 0.65
                path = QPainterPath()
                path.moveTo(base_x - flip * tri_w * 0.5, cy - tri_h)
                path.lineTo(base_x - flip * tri_w * 0.5, cy + tri_h)
                path.lineTo(base_x + flip * tri_w * 0.5, cy)
                path.closeSubpath()
                painter.drawPath(path)
            bar_x = cx + flip * (tri_w * 1.35)
            painter.drawRoundedRect(QRectF(bar_x - s * 0.14, cy - tri_h, s * 0.28, tri_h * 2), 1, 1)

        elif self.icon_type == "close":
            pen = QPen(col)
            pen.setWidth(2)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            r = s * 0.75
            painter.drawLine(int(cx - r), int(cy - r), int(cx + r), int(cy + r))
            painter.drawLine(int(cx - r), int(cy + r), int(cx + r), int(cy - r))

        elif self.icon_type == "search":
            pen = QPen(col)
            pen.setWidth(2)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            r = s * 0.55
            gx, gy = cx - s * 0.15, cy - s * 0.15
            painter.drawEllipse(QRectF(gx - r, gy - r, r * 2, r * 2))
            painter.drawLine(QPointF(gx + r * 0.7, gy + r * 0.7), QPointF(cx + s * 0.95, cy + s * 0.95))

        elif self.icon_type == "minimize":
            bar_w, bar_h = s * 1.5, s * 0.32
            painter.drawRoundedRect(QRectF(cx - bar_w / 2, cy - bar_h / 2, bar_w, bar_h), 2, 2)

        elif self.icon_type == "expand":
            pen = QPen(col)
            pen.setWidth(2)
            pen.setCapStyle(Qt.RoundCap)
            painter.setPen(pen)
            r = s * 0.85
            painter.drawLine(int(cx - r), int(cy - r * 0.15), int(cx - r), int(cy - r))
            painter.drawLine(int(cx - r), int(cy - r), int(cx - r * 0.15), int(cy - r))
            painter.drawLine(int(cx + r), int(cy + r * 0.15), int(cx + r), int(cy + r))
            painter.drawLine(int(cx + r), int(cy + r), int(cx + r * 0.15), int(cy + r))

        elif self.icon_type == "heart":
            path = QPainterPath()
            path.moveTo(cx, cy + s * 1.05)
            path.cubicTo(cx - s * 1.6, cy - s * 0.1, cx - s * 0.8, cy - s * 1.2, cx, cy - s * 0.35)
            path.cubicTo(cx + s * 0.8, cy - s * 1.2, cx + s * 1.6, cy - s * 0.1, cx, cy + s * 1.05)
            if self.active:
                painter.setBrush(col)
                painter.setPen(Qt.NoPen)
            else:
                pen = QPen(col)
                pen.setWidth(2)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
            painter.drawPath(path)



# ------------------------------------------------------------- Album art
class AlbumArt(QLabel):
    """Album art label that can slowly rotate its pixmap like a record.
    Only used for the circular pill artwork - spinning a rounded square
    would just look wrong, so full mode leaves the angle at 0."""

    RPM = 6.0  # a lazy, readable spin

    def __init__(self, parent):
        super().__init__(parent)
        self._angle = 0.0
        self._spinning = False
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)

    def set_spinning(self, spinning):
        if spinning == self._spinning:
            return
        self._spinning = spinning
        if spinning:
            self._timer.start(50)  # 20fps is plenty for a slow rotation
        else:
            self._timer.stop()
            self.update()

    def reset_angle(self):
        self._angle = 0.0
        self.update()

    def _tick(self):
        # _spinning guards against a timeout already queued when stop() ran.
        if not self._spinning or not self.isVisible():
            return
        self._angle = (self._angle + self.RPM * 360.0 / 60.0 * 0.05) % 360.0
        self.update()

    def paintEvent(self, event):
        pm = self.pixmap()
        if pm is None or pm.isNull() or self._angle == 0.0:
            super().paintEvent(event)
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        painter.translate(cx, cy)
        painter.rotate(self._angle)
        painter.translate(-pm.width() / 2.0, -pm.height() / 2.0)
        painter.drawPixmap(0, 0, pm)
        painter.end()


# ------------------------------------------------------- Track info label
class TrackInfoLabel(QWidget):
    """Two-line title/artist display, painted as plain text (so titles with
    <, > or & can't break anything). Lines that don't fit slowly bounce-
    scroll (marquee) so long titles are still fully readable."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._title = ""
        self._sub = ""
        self._tcol = QColor("#ffffff")
        self._scol = QColor("#dddddd")
        self._shadow = QColor(0, 0, 0, 230)
        self._tfont = QFont("Segoe UI", 10, QFont.Bold)
        self._sfont = QFont("Segoe UI", 9)
        self._off = [0.0, 0.0]
        self._dir = [1, 1]
        self._pause = [35, 35]
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(40)

    def set_text(self, title, sub):
        if title != self._title or sub != self._sub:
            self._title = title or ""
            self._sub = sub or ""
            self._off = [0.0, 0.0]
            self._dir = [1, 1]
            self._pause = [35, 35]
            self.update()

    def set_colors(self, tcol, scol, shadow):
        self._tcol = QColor(tcol)
        self._scol = QColor(scol)
        self._shadow = QColor(shadow)
        self.update()

    def set_compact(self, compact):
        if compact:
            self._tfont = QFont("Segoe UI", 8, QFont.Bold)
            self._sfont = QFont("Segoe UI", 8)
        else:
            self._tfont = QFont("Segoe UI", 10, QFont.Bold)
            self._sfont = QFont("Segoe UI", 9)
        self._off = [0.0, 0.0]
        self.update()

    def _tick(self):
        if not self.isVisible():
            return
        changed = False
        for i, (text, font) in enumerate(((self._title, self._tfont), (self._sub, self._sfont))):
            tw = QFontMetrics(font).horizontalAdvance(text)
            max_off = tw - self.width() + 4
            if max_off <= 0:
                if self._off[i]:
                    self._off[i] = 0.0
                    changed = True
                continue
            if self._pause[i] > 0:
                self._pause[i] -= 1
                continue
            self._off[i] += 0.7 * self._dir[i]
            if self._off[i] >= max_off:
                self._off[i] = max_off
                self._dir[i] = -1
                self._pause[i] = 35
            elif self._off[i] <= 0:
                self._off[i] = 0.0
                self._dir[i] = 1
                self._pause[i] = 35
            changed = True
        if changed:
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.TextAntialiasing)
        fm_t = QFontMetrics(self._tfont)
        fm_s = QFontMetrics(self._sfont)
        y1 = fm_t.ascent() + 1
        y2 = self.height() - fm_s.descent() - 1
        for text, font, color, off, y in (
            (self._title, self._tfont, self._tcol, self._off[0], y1),
            (self._sub, self._sfont, self._scol, self._off[1], y2),
        ):
            painter.setFont(font)
            x = int(2 - off)
            painter.setPen(self._shadow)
            painter.drawText(x, y + 1, text)
            painter.setPen(color)
            painter.drawText(x, y, text)
        painter.end()


MENU_STYLE = """
QMenu { background-color: #181818; color: #eeeeee; border: 1px solid #333333; padding: 4px; }
QMenu::item { padding: 5px 24px 5px 12px; border-radius: 4px; }
QMenu::item:selected { background-color: #1DB954; color: #000000; }
QMenu::item:disabled { color: #888888; }
QMenu::separator { height: 1px; background: #333333; margin: 4px 8px; }
"""


class CleanSpotifyWidget(QWidget):
    def __init__(self):
        super().__init__()
        settings = load_settings()
        self.art_size = settings.get("art_size", 320)
        if self.art_size not in SIZE_PRESETS.values():
            self.art_size = 320
        self.old_pos = None
        self.current_track_id = None
        self.animations = {}
        self.mode = "full"
        self.raw_art_pixmap = None
        self._really_quit = False
        self._tray_msg_shown = False
        self._playback_pending = False
        self._poll_failures = 0
        self._is_playing = False
        self._is_saved = False
        self._likeable = False
        self._device_id = None
        self._track_url = None
        self._art_url = None
        self.current_volume = 50
        self._queue_menu = None
        self._dev_menu = None
        self._shuffle_on = False
        self._repeat_state = "off"
        self._pill_expanded = False
        self._pill_anim = None
        self._pill_color = QColor(20, 20, 20)
        self._hovered = False
        self._idle_movie = None       # animated artwork used when nothing is on
        self._showing_idle = False
        self._idle_colors_done = False
        self._throttled_until = 0.0   # monotonic deadline from a 429 Retry-After
        self._track_ends_at = None    # monotonic estimate of current track's end
        self._saved_cache = {}        # track id -> liked, so we ask Spotify once

        self.worker = ApiWorker()
        self.worker.done.connect(self._on_api_done)
        self.worker.fail.connect(self._on_api_fail)
        self.worker.start()

        self.init_ui()
        self.init_tray()

        # restore saved position (clamped to a real screen) and mode
        self._apply_saved_geometry(settings)
        if settings.get("mode") == "pill":
            self.enter_pill_mode()

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._save_settings_now)

        self._vol_timer = QTimer(self)
        self._vol_timer.setSingleShot(True)
        self._vol_timer.timeout.connect(self._send_volume)

        self.timer = QTimer(self)
        self.timer.setSingleShot(True)  # reschedules itself at an adaptive interval
        self.timer.timeout.connect(self.poll_playback)
        self.poll_playback()

    # ------------------------------------------------------------------ UI
    def init_ui(self):
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setMouseTracking(True)

        self.bg_panel = QLabel(self)
        self.bg_panel.hide()

        self.album_art = AlbumArt(self)
        self.album_art.setAlignment(Qt.AlignCenter)
        self.album_art.setMouseTracking(True)
        placeholder = QPixmap(320, 320)
        placeholder.fill(QColor(20, 20, 20))
        self.raw_art_pixmap = placeholder

        self.info = TrackInfoLabel(self)
        self.info.set_text("Loading...", "")

        self.close_btn = HoverButton(self, "close", size=28)
        self.close_btn.clicked.connect(self.hide_to_tray)

        self.mode_btn = HoverButton(self, "minimize", size=28)
        self.mode_btn.clicked.connect(self.toggle_mode)

        self.search_btn = HoverButton(self, "search", size=28)
        self.search_btn.clicked.connect(self.open_search)

        self.heart_btn = HoverButton(self, "heart", size=28)
        self.heart_btn.clicked.connect(self.toggle_like)

        self.prev_btn = HoverButton(self, "prev", size=32)
        self.prev_btn.clicked.connect(self.previous_track)

        self.play_btn = HoverButton(self, "play", size=40)
        self.play_btn.clicked.connect(self.toggle_play)

        self.next_btn = HoverButton(self, "next", size=32)
        self.next_btn.clicked.connect(self.next_track)

        self.hover_widgets = [
            self.prev_btn, self.play_btn, self.next_btn, self.close_btn,
            self.mode_btn, self.search_btn, self.heart_btn,
        ]
        self.effects = {}
        for w in self.hover_widgets:
            eff = QGraphicsOpacityEffect(w)
            eff.setOpacity(0.0)
            w.setGraphicsEffect(eff)
            self.effects[w] = eff

        # volume overlay (brief indicator on scroll)
        self.vol_label = QLabel(self)
        self.vol_label.setAlignment(Qt.AlignCenter)
        self.vol_label.setStyleSheet(
            "background-color: rgba(0,0,0,185); color: white;"
            "border-radius: 8px; font-size: 9pt; font-family: 'Segoe UI';"
        )
        self.vol_label.hide()
        self._vol_hide = QTimer(self)
        self._vol_hide.setSingleShot(True)
        self._vol_hide.timeout.connect(self.vol_label.hide)

        # --- Search overlay ---
        self.search_overlay = QWidget(self)
        self.search_overlay.setAttribute(Qt.WA_StyledBackground, True)
        self.search_overlay.setStyleSheet(f"""
            background-color: rgba(8, 8, 8, 250);
            border-radius: {CORNER_RADIUS}px;
        """)
        self.search_overlay.hide()

        self.search_input = QLineEdit(self.search_overlay)
        self.search_input.setPlaceholderText("Search Spotify...")
        self.search_input.setStyleSheet("""
            QLineEdit {
                background-color: rgba(255, 255, 255, 25);
                border: 1px solid rgba(255, 255, 255, 60);
                border-radius: 8px;
                color: white;
                padding: 4px 10px;
                font-size: 10pt;
            }
        """)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        self.search_input.returnPressed.connect(self.perform_search)

        self.search_cancel_btn = HoverButton(self.search_overlay, "close", size=34)
        self.search_cancel_btn.clicked.connect(self.close_search)
        eff = QGraphicsOpacityEffect(self.search_cancel_btn)
        eff.setOpacity(1.0)
        self.search_cancel_btn.setGraphicsEffect(eff)
        self.effects[self.search_cancel_btn] = eff

        self.search_results = QListWidget(self.search_overlay)
        self.search_results.setStyleSheet("""
            QListWidget { background: transparent; border: none; color: white; font-size: 9.5pt; }
            QListWidget::item { padding: 8px 8px; border-radius: 6px; }
            QListWidget::item:hover { background-color: rgba(255, 255, 255, 30); }
            QListWidget::item:selected { background-color: rgba(29, 185, 84, 90); }
        """)
        self.search_results.setTextElideMode(Qt.ElideRight)
        self.search_results.itemClicked.connect(self.play_search_result)
        self.search_results.setContextMenuPolicy(Qt.CustomContextMenu)
        self.search_results.customContextMenuRequested.connect(self._search_result_menu)

        self.search_debounce = QTimer(self)
        self.search_debounce.setSingleShot(True)
        self.search_debounce.timeout.connect(self.perform_search)

        self.search_escape = QShortcut(QKeySequence(Qt.Key_Escape), self.search_overlay)
        self.search_escape.activated.connect(self.close_search)

        self._layout_full()

    def _layout_full(self):
        """Position everything for full-art mode at the current art size."""
        a = self.art_size
        scale = a / 320.0
        self.setFixedSize(a, a)

        self.album_art.setGeometry(0, 0, a, a)
        self.info.setGeometry(16, a - 58, a - 32, 44)
        self.info.set_compact(False)

        self.close_btn.set_size(28)
        self.close_btn.move(a - 40, 12)
        self.mode_btn.set_size(28)
        self.mode_btn.set_icon_type("minimize")
        self.mode_btn.move(a - 76, 12)
        self.search_btn.set_size(28)
        self.search_btn.move(a - 112, 12)
        self.heart_btn.set_size(28)
        self.heart_btn.move(12, 12)

        c = a // 2
        self.prev_btn.set_size(int(32 * scale))
        self.prev_btn.move(int(c - 64 * scale - 16 * scale), int(c - 16 * scale))
        self.play_btn.set_size(int(40 * scale))
        self.play_btn.move(int(c - 20 * scale), int(c - 20 * scale))
        self.next_btn.set_size(int(32 * scale))
        self.next_btn.move(int(c + 64 * scale - 16 * scale), int(c - 16 * scale))

        self.search_overlay.setGeometry(0, 0, a, a)
        self.search_input.setGeometry(16, 16, a - 70, 34)
        self.search_cancel_btn.move(a - 50, 15)
        self.search_results.setGeometry(14, 58, a - 28, a - 72)

    # ------------------------------------------------------------- Search
    def open_search(self):
        if self.mode != "full":
            return
        self.search_overlay.raise_()
        self.search_overlay.show()
        self.search_input.clear()
        self.search_results.clear()
        self.search_input.setFocus()

    def close_search(self):
        self.search_overlay.hide()
        self.search_debounce.stop()

    def _on_search_text_changed(self, text):
        self.search_debounce.stop()
        if text.strip():
            self.search_debounce.start(350)
        else:
            self.search_results.clear()

    def perform_search(self):
        q = self.search_input.text().strip()
        if q:
            self.worker.call("search", lambda q=q: sp.search(q=q, type="track", limit=8))

    def _on_search(self, results):
        tracks = results.get("tracks", {}).get("items", [])
        self.search_results.clear()
        for t in tracks:
            artists = ", ".join(a["name"] for a in t.get("artists", []))
            item = QListWidgetItem(f"{t['name']}  —  {artists}")
            item.setData(Qt.UserRole, t["uri"])
            self.search_results.addItem(item)

    def play_search_result(self, item):
        uri = item.data(Qt.UserRole)
        self._action(lambda u=uri, d=self._device_id: sp.start_playback(device_id=d, uris=[u]))
        self.close_search()

    def _search_result_menu(self, pos):
        item = self.search_results.itemAt(pos)
        if item is None:
            return
        uri = item.data(Qt.UserRole)
        menu = QMenu(self)
        menu.setStyleSheet(MENU_STYLE)
        menu.addAction("Play now", lambda: self.play_search_result(item))
        menu.addAction("Add to queue", lambda: self._action(lambda u=uri: sp.add_to_queue(u)))
        menu.exec_(self.search_results.mapToGlobal(pos))

    # --------------------------------------------------------- Mode switch
    def toggle_mode(self):
        if self.mode == "full":
            self.enter_pill_mode()
        else:
            self.enter_full_mode()
        self._save_timer.start(300)

    def enter_pill_mode(self):
        """Pill mode rests as a small circle showing just the album art;
        hovering it animates a pop-out to the full pill with its controls."""
        self.close_search()
        self.mode = "pill"
        self._pill_expanded = False
        self.setFixedSize(PILL_COLLAPSED, PILL_HEIGHT)

        self.bg_panel.setGeometry(0, 0, PILL_COLLAPSED, PILL_HEIGHT)
        self.bg_panel.lower()
        self.bg_panel.show()
        self.update_pill_background()

        self.album_art.move(PILL_ART_MARGIN, PILL_ART_MARGIN)
        self.album_art.resize(PILL_ART_SIZE, PILL_ART_SIZE)
        self.refresh_art_display()

        # Laid out for the expanded pill; clipped away while collapsed.
        text_x = PILL_ART_MARGIN + PILL_ART_SIZE + 12
        self.info.setGeometry(text_x, 12, 194 - text_x, PILL_HEIGHT - 24)
        self.info.set_compact(True)

        self.play_btn.set_size(34)
        self.play_btn.move(196, PILL_HEIGHT // 2 - 17)

        self.next_btn.set_size(28)
        self.next_btn.move(236, PILL_HEIGHT // 2 - 14)

        self.mode_btn.set_icon_type("expand")
        self.mode_btn.set_size(28)
        self.mode_btn.move(268, PILL_HEIGHT // 2 - 14)

        for w in (self.prev_btn, self.close_btn, self.search_btn, self.heart_btn):
            w.hide()

        for w in self.hover_widgets:
            self.effects[w].setOpacity(0.0)

        self._update_spin()

    def enter_full_mode(self, show_controls=True):
        if self._pill_anim is not None:
            self._pill_anim.stop()
            self._pill_anim = None
        self._pill_expanded = False
        self.mode = "full"
        self.bg_panel.hide()
        self._layout_full()
        self.album_art.move(0, 0)
        self.album_art.resize(self.art_size, self.art_size)
        self.album_art.set_spinning(False)
        self.album_art.reset_angle()
        self.refresh_art_display()

        for w in (self.prev_btn, self.close_btn, self.search_btn, self.heart_btn):
            w.show()

        for w in self.hover_widgets:
            self.effects[w].setOpacity(1.0 if show_controls else 0.0)

    def _animate_pill(self, expand):
        """Grow the collapsed circle into the full pill (or shrink back)."""
        if self._pill_anim is not None:
            self._pill_anim.stop()
        start_w = self.width()
        end_w = PILL_WIDTH if expand else PILL_COLLAPSED
        if start_w == end_w:
            self._pill_expanded = expand
            return

        # Anchor the edge nearest the screen edge so the pill pops out
        # inward instead of growing off-screen.
        screen = QApplication.primaryScreen().geometry()
        anchor_right = (self.x() + start_w / 2) > screen.center().x()
        right_edge = self.x() + start_w

        anim = QVariantAnimation(self)
        anim.setDuration(220)
        anim.setStartValue(start_w)
        anim.setEndValue(end_w)
        anim.setEasingCurve(QEasingCurve.OutCubic)

        def step(value):
            w = int(value)
            self.setFixedSize(w, PILL_HEIGHT)
            if anchor_right:
                self.move(right_edge - w, self.y())
            self.bg_panel.setGeometry(0, 0, w, PILL_HEIGHT)
            self.bg_panel.setPixmap(make_pill_background(self._pill_color, w, PILL_HEIGHT))

        def finished():
            self._pill_expanded = expand
            self._pill_anim = None

        anim.valueChanged.connect(step)
        anim.finished.connect(finished)
        anim.start()
        self._pill_anim = anim

    def set_art_size(self, px):
        if px == self.art_size:
            return
        self.art_size = px
        if self.mode == "full":
            self._layout_full()
            self.refresh_art_display()
        self._save_timer.start(300)

    def refresh_art_display(self, update_colors=True):
        if self.raw_art_pixmap is None:
            return
        if self.mode == "pill":
            size, radius = PILL_ART_SIZE, PILL_ART_SIZE // 2
        else:
            size, radius = self.art_size, CORNER_RADIUS
        scaled = self.raw_art_pixmap.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        x = max(0, (scaled.width() - size) // 2)
        y = max(0, (scaled.height() - size) // 2)
        cropped = scaled.copy(x, y, size, size)
        self.album_art.setPixmap(make_rounded_pixmap(cropped, radius))
        if self.mode == "pill":
            self.update_pill_background()
        if update_colors:
            self.update_text_color(cropped)

    # ---------------------------------------------------- Idle (no track) art
    def _ensure_idle_movie(self):
        """Load the fallback animation once, on first need."""
        if self._idle_movie is None:
            path = resource_path(IDLE_GIF)
            if not os.path.exists(path):
                return None
            movie = QMovie(path)
            if not movie.isValid():
                print("Idle animation could not be loaded:", path)
                return None
            # Decode at art size rather than the source's 1000x1000, so the
            # per-frame rescale below stays cheap.
            movie.setScaledSize(QSize(IDLE_GIF_SCALE, IDLE_GIF_SCALE))
            movie.frameChanged.connect(self._on_idle_frame)
            self._idle_movie = movie
        return self._idle_movie

    def _start_idle_art(self):
        if self._showing_idle:
            return
        movie = self._ensure_idle_movie()
        if movie is None:
            return
        self._showing_idle = True
        self._idle_colors_done = False
        self.current_track_id = None  # so the real art reloads when one returns
        movie.start()

    def _stop_idle_art(self):
        if not self._showing_idle:
            return
        self._showing_idle = False
        if self._idle_movie is not None:
            self._idle_movie.stop()

    def _on_idle_frame(self):
        if not self._showing_idle or self._idle_movie is None:
            return
        frame = self._idle_movie.currentPixmap()
        if frame.isNull():
            return
        self.raw_art_pixmap = frame
        # The disc's colors barely shift between frames, so only work out the
        # readable text color once instead of on every frame.
        self.refresh_art_display(update_colors=not self._idle_colors_done)
        self._idle_colors_done = True

    def _update_spin(self):
        """The art spins only while a track is actually playing in pill mode."""
        self.album_art.set_spinning(self.mode == "pill" and self._is_playing)

    def update_pill_background(self):
        color = get_average_color(self.raw_art_pixmap) if self.raw_art_pixmap else QColor(20, 20, 20)
        self._pill_color = color
        width = self.width() if self.mode == "pill" else PILL_WIDTH
        self.bg_panel.setPixmap(make_pill_background(color, width, PILL_HEIGHT))

    def update_text_color(self, art_pixmap):
        """Pick readable title/subtitle colors based on what's actually behind the text."""
        if self.mode == "pill":
            base = get_average_color(self.raw_art_pixmap) if self.raw_art_pixmap else QColor(20, 20, 20)
            sample_color = QColor(base).darker(125)
        else:
            h = art_pixmap.height()
            strip_h = max(1, int(h * 0.32))
            rect = QRect(0, h - strip_h, art_pixmap.width(), strip_h)
            sample_color = get_region_average_color(art_pixmap, rect)

        if relative_luminance(sample_color) > 0.5:
            self.info.set_colors(QColor("#111111"), QColor("#3a3a3a"), QColor(255, 255, 255, 200))
        else:
            self.info.set_colors(QColor("#ffffff"), QColor("#dddddd"), QColor(0, 0, 0, 220))

    # --------------------------------------------------------- Hover fade
    def _fade(self, widget, target):
        eff = self.effects[widget]
        anim = QPropertyAnimation(eff, b"opacity")
        anim.setDuration(180)
        anim.setStartValue(eff.opacity())
        anim.setEndValue(target)
        anim.setEasingCurve(QEasingCurve.InOutQuad)
        anim.start()
        self.animations[widget] = anim  # keep a reference alive

    def enterEvent(self, event):
        self._hovered = True
        # The user is looking at it now, so make sure what they see is fresh
        # and keep it fresh while they linger.
        self.poll_playback()
        if self.mode == "pill":
            self._animate_pill(True)
        for w in self.hover_widgets:
            self._fade(w, 1.0)

    def leaveEvent(self, event):
        self._hovered = False
        self._schedule_poll()  # drop back to the lazy cadence
        if self.mode == "pill":
            self._animate_pill(False)
        for w in self.hover_widgets:
            self._fade(w, 0.0)

    # --------------------------------------------------------------- Drag
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            window = self.windowHandle()
            if window is not None:
                # Native OS drag: the window manager moves the composited
                # window directly, which stays smooth even in pill mode.
                window.startSystemMove()
                event.accept()
                return
            self.old_pos = event.globalPos()

    def mouseMoveEvent(self, event):
        if self.old_pos:
            delta = event.globalPos() - self.old_pos
            self.move(self.pos() + delta)
            self.old_pos = event.globalPos()

    def mouseReleaseEvent(self, event):
        self.old_pos = None

    def moveEvent(self, event):
        if hasattr(self, "_save_timer"):
            self._save_timer.start(800)
        super().moveEvent(event)

    # Polling follows visibility: a hidden widget shows nothing, so any
    # request it makes is wasted. These also cover the initial show, since
    # the widget isn't visible yet while __init__ runs.
    def showEvent(self, event):
        super().showEvent(event)
        if self._showing_idle and self._idle_movie is not None:
            self._idle_movie.setPaused(False)
        self.poll_playback()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._hovered = False
        self.timer.stop()
        if self._idle_movie is not None:
            self._idle_movie.setPaused(True)  # don't decode frames nobody sees

    # ------------------------------------------------------------- Volume
    def wheelEvent(self, event):
        dy = event.angleDelta().y() or event.angleDelta().x()
        if not dy:
            return
        if event.modifiers() & Qt.ShiftModifier:
            self.next_track() if dy < 0 else self.previous_track()
            return
        steps = 1 if dy > 0 else -1
        self.current_volume = max(0, min(100, self.current_volume + 5 * steps))
        self.vol_label.setText(f"Volume {self.current_volume}%")
        if self.mode == "pill":
            self.vol_label.setGeometry((self.width() - 120) // 2, (self.height() - 28) // 2, 120, 28)
        else:
            self.vol_label.setGeometry((self.width() - 140) // 2, 14, 140, 30)
        self.vol_label.show()
        self.vol_label.raise_()
        self._vol_hide.start(1200)
        self._vol_timer.start(250)  # debounce API spam while scrolling

    def _send_volume(self):
        v = self.current_volume
        self.worker.call("action", lambda v=v: sp.volume(v))

    # ----------------------------------------------------------- Spotify
    def _action(self, fn, poll_delay=POLL_ACTION_MS):
        """Run a playback command on the worker, then re-poll shortly after
        to pick up whatever it changed."""
        self.worker.call("action", fn)
        self._schedule_poll(poll_delay)

    def _next_poll_delay(self):
        """How long to wait before the next playback poll - the whole point
        being to ask Spotify as rarely as the visible state allows."""
        now = time.monotonic()
        if now < self._throttled_until:
            return int((self._throttled_until - now) * 1000)
        if self._hovered:
            return POLL_HOVER_MS
        if not self._is_playing:
            return POLL_IDLE_MS
        # Playing: nothing on screen changes until the track ends, so wait
        # for that if it lands sooner than the routine check.
        delay = POLL_PLAYING_MS
        if self._track_ends_at is not None:
            until_end = int((self._track_ends_at - now) * 1000) + TRACK_END_GUARD_MS
            if 0 < until_end < delay:
                return until_end
        return delay

    def _schedule_poll(self, delay_ms=None):
        """Arm the next poll. Hidden widgets don't poll at all - nobody can
        see the result, so the request would be pure waste."""
        self.timer.stop()
        if self._really_quit or not self.isVisible():
            return
        self.timer.start(max(250, delay_ms if delay_ms is not None else self._next_poll_delay()))

    def poll_playback(self):
        if self._really_quit:
            return
        if not self.isVisible():
            return  # stay silent while hidden to tray
        if self._playback_pending:
            # A request is already in flight. The timer is single-shot, so
            # returning without rearming would stop polling for good - check
            # back shortly instead. Costs nothing: it's a timer, not a call.
            self._schedule_poll(POLL_ACTION_MS)
            return
        if time.monotonic() < self._throttled_until:
            self._schedule_poll()  # still serving a 429 back-off
            return
        self._playback_pending = True
        self.worker.call("playback", lambda: sp.current_playback(additional_types="episode"))

    def _on_api_done(self, tag, data):
        handler = {
            "playback": self._on_playback,
            "art": self._on_art,
            "saved": self._on_saved,
            "queue": self._on_queue,
            "devices": self._on_devices,
            "search": self._on_search,
        }.get(tag)
        if handler:
            handler(data)

    def _on_api_fail(self, tag, msg, retry_after):
        if retry_after:
            # Spotify throttled us: stop asking until it says we may again,
            # otherwise the retries just keep us throttled.
            self._throttled_until = max(self._throttled_until,
                                        time.monotonic() + retry_after)
            reason = "Rate limited" if "QUOTA_EXCEEDED" not in msg else "Daily quota reached"
            self.info.set_text(reason, f"Retrying in {retry_after}s")

        if tag == "playback":
            self._playback_pending = False
            self._poll_failures += 1
            if self._poll_failures == 2 and not retry_after:
                self.info.set_text("Reconnecting...", "Check your internet connection")
                self._start_idle_art()  # Spotify unreachable: no artwork to show
            self._schedule_poll()
        elif tag == "action" and not retry_after:
            self.handle_playback_error(msg)
        print(f"{tag} error:", msg)

    def handle_playback_error(self, msg):
        if "NO_ACTIVE_DEVICE" in msg or "404" in msg:
            self.info.set_text("No active device", "Open Spotify & press play once")
        elif "Restriction violated" in msg:
            self.info.set_text("Command blocked by Spotify", "Try pressing play in Spotify first")

    def _on_playback(self, playback):
        self._playback_pending = False
        self._poll_failures = 0

        if not playback or not playback.get("item"):
            self.info.set_text("Nothing playing", "Open Spotify and hit play")
            self.play_btn.set_icon_type("play")
            self._is_playing = False
            self._likeable = False
            self._track_ends_at = None
            self._update_spin()
            self._start_idle_art()
            self._schedule_poll()
            return

        self._stop_idle_art()  # a real track takes the artwork back

        item = playback["item"]
        device = playback.get("device") or {}
        self._device_id = device.get("id") or self._device_id
        if device.get("volume_percent") is not None and not self._vol_timer.isActive():
            self.current_volume = device["volume_percent"]

        self._is_playing = playback.get("is_playing", False)
        self.play_btn.set_icon_type("pause" if self._is_playing else "play")
        self._update_spin()
        self._shuffle_on = bool(playback.get("shuffle_state"))
        self._repeat_state = playback.get("repeat_state", "off")

        # Remember when this track runs out so the next poll can be aimed
        # at that moment instead of guessing on a fixed interval.
        progress, duration = playback.get("progress_ms"), item.get("duration_ms")
        if self._is_playing and progress is not None and duration:
            self._track_ends_at = time.monotonic() + (duration - progress) / 1000.0
        else:
            self._track_ends_at = None

        item_type = item.get("type", "track")
        if item_type == "episode":
            show = item.get("show", {})
            subtitle = show.get("publisher") or show.get("name", "Podcast")
            images = item.get("images", [])
        else:
            subtitle = ", ".join(a["name"] for a in item.get("artists", []))
            images = item.get("album", {}).get("images", [])

        self.info.set_text(item.get("name", "Unknown"), subtitle)
        self._track_url = item.get("external_urls", {}).get("spotify")
        self._likeable = item_type == "track"

        track_id = item.get("id")
        if track_id and track_id != self.current_track_id:
            self.current_track_id = track_id
            if images:
                url = images[0]["url"]
                self._art_url = url
                self.worker.call("art", lambda u=url: (u, requests.get(u, timeout=5).content))
            if not self._likeable:
                self._is_saved = False
                self.heart_btn.set_active(False)
            elif track_id in self._saved_cache:
                self._is_saved = self._saved_cache[track_id]  # already asked once
                self.heart_btn.set_active(self._is_saved)
            else:
                self.worker.call("saved", lambda t=track_id: (t, sp.current_user_saved_tracks_contains([t])))

        self._schedule_poll()

    def _on_art(self, data):
        url, content = data
        if url != self._art_url:
            return  # stale response for a track we already moved past
        pixmap = QPixmap()
        if pixmap.loadFromData(content) and not pixmap.isNull():
            self.raw_art_pixmap = pixmap
            self.refresh_art_display()

    def _on_saved(self, data):
        track_id, flags = data
        if not flags:
            return
        self._saved_cache[track_id] = flags[0]
        if len(self._saved_cache) > 200:
            self._saved_cache.pop(next(iter(self._saved_cache)))
        if track_id == self.current_track_id:
            self._is_saved = flags[0]
            self.heart_btn.set_active(self._is_saved)

    # ------------------------------------------------------ Player actions
    def toggle_play(self):
        # device_id=None means "whatever Spotify considers active", so the
        # common case costs one request instead of a devices() lookup first.
        if self._is_playing:
            self.play_btn.set_icon_type("play")
            self._action(lambda d=self._device_id: sp.pause_playback(device_id=d))
        else:
            self.play_btn.set_icon_type("pause")
            self._action(lambda d=self._device_id: sp.start_playback(device_id=d))
        self._is_playing = not self._is_playing
        self._track_ends_at = None
        self._update_spin()  # respond immediately, don't wait for the next poll

    def next_track(self):
        self._action(lambda d=self._device_id: sp.next_track(device_id=d))

    def previous_track(self):
        self._action(lambda d=self._device_id: sp.previous_track(device_id=d))

    def toggle_like(self):
        if not self._likeable or not self.current_track_id:
            return
        self._is_saved = not self._is_saved
        self.heart_btn.set_active(self._is_saved)
        tid = self.current_track_id
        self._saved_cache[tid] = self._is_saved  # no need to re-ask later
        if self._is_saved:
            self.worker.call("action", lambda: sp.current_user_saved_tracks_add([tid]))
        else:
            self.worker.call("action", lambda: sp.current_user_saved_tracks_delete([tid]))

    def toggle_shuffle(self):
        self._shuffle_on = not self._shuffle_on
        self._action(lambda s=self._shuffle_on: sp.shuffle(s))

    # ------------------------------------------------------- Context menu
    def contextMenuEvent(self, event):
        menu = QMenu(self)
        menu.setStyleSheet(MENU_STYLE)

        menu.addAction("Pause" if self._is_playing else "Play", self.toggle_play)
        menu.addAction("Previous track", self.previous_track)
        menu.addAction("Next track", self.next_track)
        if self._likeable:
            menu.addAction(
                "Remove from Liked Songs" if self._is_saved else "Save to Liked Songs",
                self.toggle_like)
        menu.addSeparator()

        shuffle_act = menu.addAction("Shuffle")
        shuffle_act.setCheckable(True)
        shuffle_act.setChecked(self._shuffle_on)
        shuffle_act.triggered.connect(self.toggle_shuffle)

        rep_menu = menu.addMenu("Repeat")
        rep_menu.setStyleSheet(MENU_STYLE)
        current_rep = self._repeat_state
        for label, state in (("Off", "off"), ("All", "context"), ("One", "track")):
            act = rep_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(current_rep == state)
            act.triggered.connect(lambda _, s=state: self._set_repeat(s))

        self._queue_menu = menu.addMenu("Up next")
        self._queue_menu.setStyleSheet(MENU_STYLE)
        self._queue_menu.addAction("Loading...").setEnabled(False)
        self._queue_menu.aboutToShow.connect(
            lambda: self.worker.call("queue", lambda: sp.queue()))

        self._dev_menu = menu.addMenu("Play on")
        self._dev_menu.setStyleSheet(MENU_STYLE)
        self._dev_menu.addAction("Loading...").setEnabled(False)
        self._dev_menu.aboutToShow.connect(
            lambda: self.worker.call("devices", lambda: sp.devices()))

        open_act = menu.addAction("Open in Spotify", lambda: webbrowser.open(self._track_url))
        open_act.setEnabled(bool(self._track_url))
        menu.addSeparator()

        size_menu = menu.addMenu("Widget size")
        size_menu.setStyleSheet(MENU_STYLE)
        for label, px in SIZE_PRESETS.items():
            act = size_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(self.art_size == px)
            act.triggered.connect(lambda _, p=px: self.set_art_size(p))

        menu.addAction(
            "Expand widget" if self.mode == "pill" else "Minimize to pill",
            self.toggle_mode)

        startup_act = menu.addAction("Run at startup")
        startup_act.setCheckable(True)
        startup_act.setChecked(is_startup_enabled())
        startup_act.triggered.connect(lambda checked: set_startup(checked))
        menu.addSeparator()

        menu.addAction("Log out...", self.do_logout)
        menu.addAction("Hide to tray", self.hide_to_tray)
        menu.addAction("Quit", self._quit)

        menu.exec_(event.globalPos())
        self._queue_menu = None
        self._dev_menu = None

    def _set_repeat(self, state):
        self._repeat_state = state
        self._action(lambda s=state: sp.repeat(s))

    def _on_queue(self, data):
        menu = self._queue_menu
        if menu is None:
            return
        menu.clear()
        items = (data or {}).get("queue", [])[:3]
        if not items:
            menu.addAction("Queue is empty").setEnabled(False)
            return
        for t in items:
            artists = ", ".join(a["name"] for a in t.get("artists", []))
            label = f"{t.get('name', '?')} — {artists}" if artists else t.get("name", "?")
            if len(label) > 48:
                label = label[:45] + "..."
            menu.addAction(label).setEnabled(False)

    def _on_devices(self, data):
        menu = self._dev_menu
        if menu is None:
            return
        menu.clear()
        devices = (data or {}).get("devices", [])
        if not devices:
            menu.addAction("No devices found").setEnabled(False)
            return
        for d in devices:
            prefix = "● " if d.get("is_active") else "   "
            act = menu.addAction(prefix + d.get("name", "?"))
            act.triggered.connect(
                lambda _, did=d.get("id"): self._action(
                    lambda i=did: sp.transfer_playback(i, force_play=True)))

    # ------------------------------------------------------------- Tray
    def init_tray(self):
        self.tray = QSystemTrayIcon(make_tray_icon(), self)
        self.tray.setToolTip("Spotify Widget")
        menu = QMenu()
        menu.setStyleSheet(MENU_STYLE)
        self._tray_show_act = menu.addAction("Hide widget", self._toggle_visible)
        menu.addAction("Play / Pause", self.toggle_play)
        menu.addAction("Next track", self.next_track)
        menu.addAction("Previous track", self.previous_track)
        menu.addSeparator()
        self._tray_startup_act = menu.addAction("Run at startup")
        self._tray_startup_act.setCheckable(True)
        self._tray_startup_act.triggered.connect(lambda checked: set_startup(checked))
        menu.addSeparator()
        menu.addAction("Log out...", self.do_logout)
        menu.addAction("Quit", self._quit)
        menu.aboutToShow.connect(self._refresh_tray_menu)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _refresh_tray_menu(self):
        self._tray_show_act.setText("Hide widget" if self.isVisible() else "Show widget")
        self._tray_startup_act.setChecked(is_startup_enabled())

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.Trigger:
            self._toggle_visible()

    def _toggle_visible(self):
        if self.isVisible():
            self.hide()
        else:
            self.show()
            self.raise_()

    def hide_to_tray(self):
        self.hide()
        if not self._tray_msg_shown:
            self._tray_msg_shown = True
            self.tray.showMessage(
                "Spotify Widget is still running",
                "Click the tray icon to bring it back, or right-click it to quit.",
                QSystemTrayIcon.Information, 3000)

    # ------------------------------------------------- Session / lifecycle
    def do_logout(self):
        answer = QMessageBox.question(
            self, "Log out",
            "Log out of Spotify?\n\nThe widget will close; the next launch "
            "will ask you to log in again.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        try:
            os.remove(get_cache_path())
        except OSError:
            pass
        self._quit()

    def _apply_saved_geometry(self, settings):
        x, y = settings.get("x"), settings.get("y")
        if x is not None and y is not None:
            rect = QRect(int(x), int(y), self.width(), self.height())
            for screen in QApplication.screens():
                if screen.geometry().intersects(rect):
                    self.move(int(x), int(y))
                    return
        geo = QApplication.primaryScreen().geometry()
        self.move(geo.width() - self.width() - 30, 60)

    def _save_settings_now(self):
        save_settings({
            "x": self.x(), "y": self.y(),
            "mode": self.mode, "art_size": self.art_size,
        })

    def _quit(self):
        self._really_quit = True
        self._save_settings_now()
        self.tray.hide()
        self.worker.shutdown()
        QApplication.quit()

    def closeEvent(self, event):
        if not self._really_quit:
            event.ignore()
            self.hide_to_tray()
        else:
            event.accept()


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)  # closing the widget hides to tray

    # Single-instance guard: a second launch just exits instead of spawning
    # a duplicate widget fighting over the same position.
    global _single_instance
    _single_instance = QSharedMemory("SpotifyWidgetSingleInstance")
    if not _single_instance.create(1):
        print("Spotify Widget is already running.")
        sys.exit(0)

    global sp
    auth_manager = SpotifyPKCE(
        client_id=config.CLIENT_ID,
        redirect_uri=config.REDIRECT_URI,
        scope=SCOPE,
        cache_path=get_cache_path(),
        open_browser=True,
    )
    sp = spotipy.Spotify(auth_manager=auth_manager)

    try:
        session_valid = auth_manager.validate_token(auth_manager.get_cached_token()) is not None
    except Exception as e:
        print("Cached session check failed:", e)
        session_valid = False

    if not session_valid:
        # No usable saved session - open the system's default browser to
        # Spotify's real login page and wait for the redirect back. Only
        # needed once; after this, the cached token covers future launches.
        try:
            auth_manager.get_access_token()
        except Exception as e:
            print("Spotify login failed:", e)
            sys.exit(1)

    widget = CleanSpotifyWidget()
    widget.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
