"""The splash screen shown once when the desktop window starts: the MailHub logo with a
circle spinning around it, for a few seconds while the server and the window get ready."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPaintEvent, QPen
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QWidget

from mailhub.web.templating import STATIC_DIR

SIZE = 300  # the window, in px
LOGO = 176  # the logo inside it
RING = 236  # the spinning circle's diameter
SECONDS = 5.0
ORANGE = QColor("#F59E0B")
TRACK = QColor(20, 50, 92, 60)


class Splash(QWidget):
    """A frameless, see-through window in the middle of the screen."""

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.SplashScreen
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowTitle("MailHub")
        self.setFixedSize(SIZE, SIZE)
        self.logo = QSvgRenderer(str(STATIC_DIR / "img" / "logo.svg"), self)
        self.angle = 0
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._turn)
        screen = QGuiApplication.primaryScreen()
        if screen is not None:
            self.move(screen.availableGeometry().center() - self.rect().center())

    def start(self) -> None:
        self.show()
        self.raise_()
        self.timer.start()

    def finish(self) -> None:
        self.timer.stop()
        self.close()

    def _turn(self) -> None:
        self.angle = (self.angle + 6) % 360
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        # A soft white disc behind everything, so it reads on any desktop background.
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 235))
        p.drawEllipse(QRectF(4, 4, SIZE - 8, SIZE - 8))
        ring = QRectF((SIZE - RING) / 2, (SIZE - RING) / 2, RING, RING)
        pen = QPen(TRACK, 10)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(ring)
        pen = QPen(ORANGE, 10)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(ring, -self.angle * 16, 100 * 16)  # a quarter-plus arc going round
        offset = (SIZE - LOGO) / 2
        self.logo.render(p, QRectF(offset, offset, LOGO, LOGO))
        p.end()
