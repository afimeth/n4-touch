#!/usr/bin/python3
# SPDX-License-Identifier: AGPL-3.0-only
"""n4_touch_hud: n4-touch's own pointer dot and its top-center status pill."""
import argparse
import json
import sys
import threading

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLabel, QWidget


class AirHud(QWidget):
    """Frameless click-through pill widget displaying active air-gesture events."""

    event_received = pyqtSignal(str, str, bool)

    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 8, 16, 8)
        layout.setSpacing(8)

        self.icon_lbl = QLabel("")
        self.icon_lbl.setFont(QFont("Sans Serif", 12))
        self.icon_lbl.setStyleSheet("color: #f3f6fc; background: transparent;")

        self.text_lbl = QLabel("n4-touch")
        font = QFont("Sans Serif", 11, QFont.Weight.DemiBold)
        self.text_lbl.setFont(font)
        self.text_lbl.setStyleSheet("color: #f3f6fc; background: transparent;")

        layout.addWidget(self.icon_lbl)
        layout.addWidget(self.text_lbl)

        self.hide_timer = QTimer(self)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.timeout.connect(self.hide)

        self.event_received.connect(self.apply_event)

    def _recenter(self):
        self.adjustSize()
        screen = QApplication.primaryScreen()
        if not screen:
            return
        geo = screen.geometry()
        x = geo.x() + (geo.width() - self.width()) // 2
        y = geo.y() + 14
        self.move(x, y)

    def apply_event(self, label, icon, sticky):
        self.hide_timer.stop()
        if not label:
            self.hide()
            return
        self.icon_lbl.setText(icon)
        self.icon_lbl.setVisible(bool(icon))
        self.text_lbl.setText(label)
        self._recenter()
        self.show()
        if not sticky:
            self.hide_timer.start(1400)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect().adjusted(1, 1, -1, -1)
        path = QPainterPath()
        r = rect.height() / 2.0
        path.addRoundedRect(rect.toRectF(), r, r)
        p.fillPath(path, QColor(15, 17, 23, 215))
        p.setPen(QPen(QColor(255, 255, 255, 45), 1.2))
        p.drawPath(path)


class Dot(QWidget):
    """n4-touch's own pointer: click-through, separate from the mouse cursor."""

    moved = pyqtSignal(int, int)
    state_changed = pyqtSignal(str)
    SIZE = 40
    COLORS = {"idle": QColor(60, 210, 255), "grip": QColor(255, 200, 40), "drag": QColor(255, 110, 40)}

    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.BypassWindowManagerHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.state = "hidden"
        self.target = self.pos_f = None
        self.timer = QTimer(self)
        self.timer.setInterval(8)
        self.timer.timeout.connect(self._step)
        self.moved.connect(self._on_move)
        self.state_changed.connect(self._on_state)

    def _on_move(self, x, y):
        self.target = (x, y)
        if self.pos_f is None:
            self.pos_f = (float(x), float(y))
            self._place()
        self.timer.start()
        if self.state != "hidden" and not self.isVisible():
            self.show()

    def _on_state(self, state):
        self.state = state
        if state == "hidden":
            self.hide()
            self.timer.stop()
            self.pos_f = None
        elif self.pos_f is not None:
            self.show()
        self.update()

    def _step(self):
        """Glide between camera frames (30/s) so motion looks continuous."""
        if self.pos_f is None or self.target is None:
            self.timer.stop()
            return
        dx, dy = self.target[0] - self.pos_f[0], self.target[1] - self.pos_f[1]
        if abs(dx) + abs(dy) < 0.6:
            self.pos_f = (float(self.target[0]), float(self.target[1]))
            self.timer.stop()
        else:
            self.pos_f = (self.pos_f[0] + dx * 0.45, self.pos_f[1] + dy * 0.45)
        self._place()

    def _place(self):
        self.move(round(self.pos_f[0] - self.SIZE / 2), round(self.pos_f[1] - self.SIZE / 2))

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        c = self.rect().toRectF().center()
        col = self.COLORS.get(self.state, self.COLORS["idle"])
        r = {"idle": 9.0, "grip": 7.0, "drag": 12.0}.get(self.state, 9.0)
        p.setPen(QPen(QColor(0, 0, 0, 150), 4.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(c, r, r)
        fill = QColor(col)
        fill.setAlpha(90 if self.state == "idle" else 220)
        p.setPen(QPen(col, 2.5))
        p.setBrush(fill)
        p.drawEllipse(c, r, r)


def _stdin_loop(hud, dot, app):
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except Exception:
                continue
            if "dot" in data:
                dot.moved.emit(*data["dot"])
                continue
            if "state" in data:
                dot.state_changed.emit(str(data["state"]))
                continue
            hud.event_received.emit(
                str(data.get("label", "")),
                str(data.get("icon", "")),
                bool(data.get("sticky", False)),
            )
    finally:
        QTimer.singleShot(0, app.quit)


def main():
    ap = argparse.ArgumentParser(description="n4-touch translucent PyQt6 HUD")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    hud = AirHud()
    dot = Dot()
    if args.self_test:
        hud.apply_event("Drag", "🤏", True)
        app.processEvents()
        assert hud.text_lbl.text() == "Drag"
        hud.apply_event("", "", False)
        print("hud ok", flush=True)
        return 0

    threading.Thread(target=_stdin_loop, args=(hud, dot, app), daemon=True).start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
