#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""n4_touch: air-gesture desktop controller for KDE Plasma on Wayland, using a webcam.

Gestures:
  1 open hand          : moves n4-touch's own dot (main screen only); the mouse cursor stays put
  Fist or pinch, short : click at the dot
  Fist or pinch, held  : drag and drop; open the hand to let go
  2 gripping hands     : pull apart / together = KWin desktop zoom in / out
  Wave left/right      : playerctl previous / next track
  Spread palm, 1.4 s   : minimize active window (via KWin globalaccel)
  Peace sign, 1.2 s    : close browser tab (Ctrl+W, browser window-class guarded)
"""
import argparse
import collections
import concurrent.futures
import fcntl
import json
import math
import os
import pathlib
import re
import signal
import subprocess
import sys
import threading
import time

os.environ.setdefault("KDE_SESSION_VERSION", "6")

RUNTIME = pathlib.Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
PAUSE_FILE = RUNTIME / "n4-touch.paused"
LOG_FILE = RUNTIME / "n4-touch.jsonl"
DEFAULT_MODEL = pathlib.Path(__file__).resolve().parent / "models" / "hand_landmarker.task"
HUD_SCRIPT = pathlib.Path(__file__).resolve().parent / "n4_touch_hud.py"
BROWSER_RE = re.compile(r"(firefox|chromium|chrome|brave|vivaldi|zen|floorp|opera)", re.IGNORECASE)

HAND_CONNECTIONS = (
    (0, 1), (1, 2), (2, 3), (3, 4),
    (0, 5), (5, 6), (6, 7), (7, 8),
    (5, 9), (9, 10), (10, 11), (11, 12),
    (9, 13), (13, 14), (14, 15), (15, 16),
    (13, 17), (0, 17), (17, 18), (18, 19), (19, 20),
)

HUD_MAP = {
    "click": ("Click", "👆", False),
    "drag_start": ("Drag", "🤏", True),
    "drag_end": ("Drop", "✋", False),
    "zoom_in": ("Zoom in", "🔍", False),
    "zoom_out": ("Zoom out", "🔎", False),
    "next_track": ("Next track", "⏭️", False),
    "prev_track": ("Previous track", "⏮️", False),
    "window_hide": ("Window hidden", "🪟", False),
    "close_tab": ("Tab closed", "✖️", False),
    "close_tab_blocked": ("Not a browser", "🛡️", False),
}


def _dist(a, b):
    return math.hypot(a.x - b.x, a.y - b.y)


def _clamp01(v):
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


class _LowPass:
    def __init__(self):
        self.y = None

    def reset(self):
        self.y = None

    def __call__(self, x, alpha):
        if self.y is None:
            self.y = x
        else:
            self.y = alpha * x + (1.0 - alpha) * self.y
        return self.y


class OneEuroFilter:
    """Adaptive low-pass filter for jitter-free yet responsive pointer motion."""

    def __init__(self, min_cutoff=1.2, beta=0.04, d_cutoff=1.0):
        self.min_cutoff = min_cutoff
        self.beta = beta
        self.d_cutoff = d_cutoff
        self._x = _LowPass()
        self._dx = _LowPass()
        self._last_t = None

    @staticmethod
    def _alpha(cutoff, dt):
        tau = 1.0 / (2.0 * math.pi * cutoff)
        return 1.0 / (1.0 + tau / max(dt, 1e-4))

    def reset(self):
        self._x.reset()
        self._dx.reset()
        self._last_t = None

    def filter(self, x, t):
        if self._last_t is None:
            self._last_t = t
            self._dx(0.0, 1.0)
            return self._x(x, 1.0)
        dt = max(t - self._last_t, 1e-4)
        self._last_t = t
        prev = self._x.y if self._x.y is not None else x
        dx = (x - prev) / dt
        edx = self._dx(dx, self._alpha(self.d_cutoff, dt))
        cutoff = self.min_cutoff + self.beta * abs(edx)
        return self._x(x, self._alpha(cutoff, dt))


class AbsPointer:
    """Virtual absolute uinput pointer ('n4-touch pointer') matching KWin Wayland workspace."""

    RANGE = 32767

    def __init__(self):
        from evdev import AbsInfo, UInput, ecodes as e

        self.e = e
        caps = {
            e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT],
            e.EV_ABS: [
                (e.ABS_X, AbsInfo(0, 0, self.RANGE, 0, 0, 0)),
                (e.ABS_Y, AbsInfo(0, 0, self.RANGE, 0, 0, 0)),
            ],
            e.EV_REL: [e.REL_WHEEL],
        }
        self.ui = UInput(caps, name="n4-touch pointer", vendor=0x4E34, product=0x0011, version=1)
        self.last = None
        self.left_down = False
        time.sleep(0.3)

    def move(self, nx, ny):
        e = self.e
        ax = min(self.RANGE, max(0, int(_clamp01(nx) * self.RANGE)))
        ay = min(self.RANGE, max(0, int(_clamp01(ny) * self.RANGE)))
        if (ax, ay) == self.last:
            self.ui.write(e.EV_ABS, e.ABS_X, ax - 1 if ax > 0 else ax + 1)
            self.ui.syn()
        self.ui.write(e.EV_ABS, e.ABS_X, ax)
        self.ui.write(e.EV_ABS, e.ABS_Y, ay)
        self.ui.syn()
        self.last = (ax, ay)

    def left(self, down):
        if down == self.left_down:
            return
        self.ui.write(self.e.EV_KEY, self.e.BTN_LEFT, 1 if down else 0)
        self.ui.syn()
        self.left_down = down

    def click(self):
        self.left(True)
        time.sleep(0.025)
        self.left(False)

    def release_all(self):
        if self.left_down:
            self.left(False)

    def close(self):
        try:
            self.release_all()
            self.ui.close()
        except Exception:
            pass


class KeyDevice:
    """Minimal virtual uinput keyboard ('n4-touch keyboard') for Ctrl+W tab closing."""

    def __init__(self):
        from evdev import UInput, ecodes as e

        self.e = e
        self.ui = UInput(
            {e.EV_KEY: [e.KEY_LEFTCTRL, e.KEY_W]},
            name="n4-touch keyboard",
            vendor=0x4E34,
            product=0x0012,
            version=1,
        )
        self.down = set()
        time.sleep(0.3)

    def key(self, code, down):
        self.ui.write(self.e.EV_KEY, code, 1 if down else 0)
        self.ui.syn()
        (self.down.add if down else self.down.discard)(code)

    def send_ctrl_w(self):
        self.key(self.e.KEY_LEFTCTRL, True)
        time.sleep(0.015)
        self.key(self.e.KEY_W, True)
        time.sleep(0.02)
        self.key(self.e.KEY_W, False)
        time.sleep(0.015)
        self.key(self.e.KEY_LEFTCTRL, False)

    def release_all(self):
        for c in list(self.down):
            self.key(c, False)

    def close(self):
        try:
            self.release_all()
            self.ui.close()
        except Exception:
            pass


class Screen:
    """Main screen's place in the KWin workspace; the absolute pointer spans the whole workspace."""

    def __init__(self, rect=(0, 0, 1920, 1080), workspace=(0, 0, 1920, 1080)):
        self.rect = rect
        self.ws = workspace

    @classmethod
    def detect(cls):
        want = os.environ.get("N4_TOUCH_OUTPUT", "")
        try:
            # Ask KWin itself: KScreen does not list every virtual output, the workspace does include them
            raw = subprocess.run(
                ["qdbus6", "org.kde.KWin", "/KWin", "org.kde.KWin.supportInformation"],
                capture_output=True, text=True, timeout=5,
            ).stdout
            outs = {
                m[1].strip(): tuple(int(v) for v in m.groups()[1:])
                for m in re.finditer(r"^Name: (.+)\n(?:(?!Name:).*\n)*?Geometry: (-?\d+),(-?\d+),(\d+)x(\d+)", raw, re.M)
            }
        except Exception:
            outs = {}
        if not outs:
            return cls()
        name = want if want in outs else next((n for n in outs if n.startswith("eDP")), next(iter(outs)))
        x0, y0 = min(r[0] for r in outs.values()), min(r[1] for r in outs.values())
        x1, y1 = max(r[0] + r[2] for r in outs.values()), max(r[1] + r[3] for r in outs.values())
        return cls(outs[name], (x0, y0, x1 - x0, y1 - y0))

    def pixel(self, nx, ny):
        x, y, w, h = self.rect
        return x + _clamp01(nx) * (w - 1), y + _clamp01(ny) * (h - 1)

    def normalized(self, px, py):
        x, y, w, h = self.ws
        return (px + 0.5 - x) / w, (py + 0.5 - y) / h

    def workspace(self, nx, ny):
        return self.normalized(*self.pixel(nx, ny))


def cursor_position():
    try:
        out = subprocess.run(["kdotool", "getmouselocation"], capture_output=True, text=True, timeout=0.5).stdout
        m = re.search(r"x:(-?\d+) y:(-?\d+)", out)
        return (int(m[1]), int(m[2])) if m else None
    except Exception:
        return None


class DesktopActions:
    """Non-blocking dispatcher for KWin D-Bus shortcuts, playerctl, and browser-guarded Ctrl+W."""

    def __init__(self, pointer=None, keyboard=None, allow_close_tab=True, on_result=None, screen=None, dot=None):
        self.pointer = pointer
        self.screen = screen or Screen()
        self.dot = dot
        self.home = None
        self.at = (0.5, 0.5)
        self.keyboard = keyboard
        self.allow_close_tab = allow_close_tab
        self.on_result = on_result
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)

    def _borrow_cursor(self):
        """The desktop has one cursor: take it to the dot, remember where the mouse left it."""
        self.home = cursor_position()
        self.pointer.move(*self.screen.workspace(*self.at))
        time.sleep(0.02)

    def _return_cursor(self):
        if self.home:
            time.sleep(0.03)
            self.pointer.move(*self.screen.normalized(*self.home))
            self.home = None

    def release(self):
        if self.pointer and self.pointer.left_down:
            self.pointer.left(False)
            self._return_cursor()

    @staticmethod
    def _run_cmd(cmd):
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)

    def _close_tab_guarded(self):
        if not self.allow_close_tab or self.keyboard is None:
            return
        try:
            r = subprocess.run(
                ["kdotool", "getactivewindow", "getwindowclassname"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            wclass = (r.stdout or "").strip()
        except Exception:
            wclass = ""
        if BROWSER_RE.search(wclass):
            self.keyboard.send_ctrl_w()
        elif self.on_result:
            self.on_result({"ev": "close_tab_blocked", "window": wclass or "unknown"})

    def dispatch(self, ev_dict):
        ev = ev_dict["ev"]
        if ev == "move":
            self.at = (ev_dict["x"], ev_dict["y"])
            if self.dot:
                self.dot.dot(*self.screen.pixel(*self.at))
            if self.pointer and self.pointer.left_down:
                self.pointer.move(*self.screen.workspace(*self.at))
        elif ev == "click" and self.pointer:
            self._borrow_cursor()
            self.pointer.click()
            self._return_cursor()
        elif ev == "drag_start" and self.pointer:
            self._borrow_cursor()
            self.pointer.left(True)
            time.sleep(0.02)
        elif ev == "drag_end" and self.pointer:
            self.release()
        elif ev == "zoom_in":
            self.pool.submit(
                self._run_cmd,
                ["qdbus6", "org.kde.kglobalaccel", "/component/kwin", "invokeShortcut", "view_zoom_in"],
            )
        elif ev == "zoom_out":
            self.pool.submit(
                self._run_cmd,
                ["qdbus6", "org.kde.kglobalaccel", "/component/kwin", "invokeShortcut", "view_zoom_out"],
            )
        elif ev == "window_hide":
            self.pool.submit(
                self._run_cmd,
                ["qdbus6", "org.kde.kglobalaccel", "/component/kwin", "invokeShortcut", "Window Minimize"],
            )
        elif ev == "next_track":
            self.pool.submit(self._run_cmd, ["playerctl", "next"])
        elif ev == "prev_track":
            self.pool.submit(self._run_cmd, ["playerctl", "previous"])
        elif ev == "close_tab":
            self.pool.submit(self._close_tab_guarded)

    def close(self):
        self.pool.shutdown(wait=False)


def _dist3(a, b):
    return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)


def _ramp(v, zero, one):
    """0 at `zero`, 1 at `one`, linear in between (works in either direction)."""
    return _clamp01((v - zero) / (one - zero))


def hand_features(world, image):
    """Rotation- and distance-independent hand shape from 3D world landmarks.

    pinch uses image distance, which proved steadier than MediaPipe's depth estimate.
    straight: per finger, tip-to-knuckle distance / finger length (1 = straight, ~0.4 = curled)
    fist / pinch: 0..1 confidence; grip = the stronger of the two.
    """
    straight = []
    for m in (5, 9, 13, 17):
        length = sum(_dist3(world[m + i], world[m + i + 1]) for i in range(3))
        straight.append(_dist3(world[m], world[m + 3]) / max(length, 1e-6))
    palm = max(_dist(image[0], image[9]), 1e-6)
    # The index finger must be curled too, otherwise pointing would count as a fist
    fist = min(
        _ramp(v, GestureEngine.FIST_OPEN, GestureEngine.FIST_CLOSED) for v in (sum(straight) / 4.0, straight[0])
    )
    pinch = _ramp(_dist(image[4], image[8]) / palm, GestureEngine.PINCH_OPEN, GestureEngine.PINCH_CLOSED)
    return {"straight": straight, "fist": fist, "pinch": pinch, "grip": max(fist, pinch)}


class GestureEngine:
    """Pure gesture classifier transforming normalized hand landmarks into desktop events.

    The pointer follows the palm, not the index tip, so curling fingers never moves or freezes it.
    Closing the hand (fist or pinch) grips: a short grip is a click, a longer or moving one a drag.
    """

    # Shape thresholds
    FIST_OPEN = 0.88
    FIST_CLOSED = 0.55
    PINCH_OPEN = 0.69
    PINCH_CLOSED = 0.21
    GRIP_ON = 0.65
    GRIP_OFF = 0.40
    ASSIST_W = 0.25  # second camera only adds confidence; too small to press or hold on its own

    DRAG_HOLD_S = 0.32
    DRAG_MOVE_TH = 0.045
    RELEASE_S = 0.07  # hand must stay open this long, so one bad frame does not drop
    LOST_GRACE_S = 0.40  # keep a drag when the hand vanishes briefly
    LOST_ASSIST_S = 1.20  # longer while the second camera still sees it closed
    ENTRY_S = 0.20
    OFFSET_TAU = 0.35
    DBL_S = 0.60
    DBL_DIST = 0.03

    WAVE_WIN_S = 0.40
    WAVE_DX = 0.34
    WAVE_SAME_GAP = 0.80
    WAVE_RETURN_BLOCK = 1.00

    HOLD_S = {"window_hide": 1.40, "close_tab": 1.20}
    HOLD_STILL = 0.035
    HOLD_COOLDOWN = 2.50

    TWO_SETTLE_S = 0.35
    ZOOM_STEP = 0.10
    ZOOM_COOLDOWN = 0.30

    BOX_X = (0.15, 0.85)
    BOX_Y = (0.30, 0.82)

    def __init__(self, mirror=True):
        self.mirror = mirror
        self.fx = OneEuroFilter(min_cutoff=1.1, beta=7.0, d_cutoff=2.0)
        self.fy = OneEuroFilter(min_cutoff=1.1, beta=7.0, d_cutoff=2.0)
        self.reset()

    def reset(self):
        self.pinched = False  # gripping (fist or pinch)
        self.dragging = False
        self.grip = 0.0
        self.grip_t0 = 0.0
        self.grip_pos = None
        self.open_since = None
        self.last_ptr = None
        self.palm = None
        self.offset = (0.0, 0.0)
        self.offset_t = 0.0
        self.seen_t0 = None
        self.last_seen = None
        self.ready = False
        self.last_click = None
        self.xs = collections.deque()
        self.last_wave_t = -10.0
        self.last_wave_dir = 0
        self.last_hold_t = -10.0
        self._clear_hold()
        self._clear_two()
        self.last_zoom_t = -10.0
        self.fx.reset()
        self.fy.reset()

    def _x(self, raw_x):
        return 1.0 - raw_x if self.mirror else raw_x

    @staticmethod
    def palm_of(lm):
        ids = (0, 5, 9, 13, 17)
        return sum(lm[i].x for i in ids) / 5.0, sum(lm[i].y for i in ids) / 5.0

    def _pointer(self, palm, now):
        (x0, x1), (y0, y1) = self.BOX_X, self.BOX_Y
        sx = _clamp01((self._x(palm[0]) - x0) / (x1 - x0))
        sy = _clamp01((palm[1] - y0) / (y1 - y0))
        return _clamp01(self.fx.filter(sx, now)), _clamp01(self.fy.filter(sy, now))

    def _with_offset(self, p, now):
        k = math.exp(-max(0.0, now - self.offset_t) / self.OFFSET_TAU)
        self.offset_t = now
        self.offset = (self.offset[0] * k, self.offset[1] * k)
        return _clamp01(p[0] + self.offset[0]), _clamp01(p[1] + self.offset[1])

    def _move(self, p, events):
        self.last_ptr = p
        events.append({"ev": "move", "x": p[0], "y": p[1]})

    def _clear_hold(self):
        self.hold_kind = None
        self.hold_since = None
        self.hold_xy = (0.0, 0.0)
        self.hold_armed = True

    def _clear_two(self):
        self.two_since = None
        self.two_anchor = None

    def _drop(self, events):
        if self.dragging:
            events.append({"ev": "drag_end"})
        self.dragging = False
        self.pinched = False
        self.grip_pos = None
        self.open_since = None

    def _hand_gone(self, now, events, assist=None):
        """No usable hand: ride out short gaps while gripping, then let go."""
        gap = now - self.last_seen if self.last_seen is not None else 1e9
        grace = self.LOST_ASSIST_S if assist is not None and assist > self.GRIP_ON else self.LOST_GRACE_S
        if self.pinched and gap < grace:
            return
        self._drop(events)
        if gap >= self.LOST_GRACE_S:
            self.seen_t0 = None
            self.ready = False
            self.palm = None
            self.last_ptr = None
            self.fx.reset()
            self.fy.reset()

    def process(self, hands, now, worlds=None, assist=None):
        """hands: image landmarks, worlds: matching 3D landmarks, assist: other camera's grip or None."""
        events = []
        worlds = worlds or hands
        # Too small = too far away or a false detection
        pairs = [(h, w) for h, w in zip(hands, worlds) if _dist(h[0], h[9]) >= 0.06]
        while self.xs and now - self.xs[0][0] > self.WAVE_WIN_S:
            self.xs.popleft()

        if not pairs:
            self._clear_hold()
            self._clear_two()
            self.xs.clear()
            self._hand_gone(now, events, assist)
            return events

        # Stay on the hand that was already steering
        if self.palm is not None and len(pairs) > 1:
            pairs.sort(key=lambda hw: math.dist(self.palm_of(hw[0]), self.palm))
        if self.pinched and math.dist(self.palm_of(pairs[0][0]), self.palm) > 0.35:
            self._hand_gone(now, events, assist)  # a different hand; do not teleport the drag
            return events

        if len(pairs) >= 2 and not self.pinched:
            self._two_hands(pairs, now, events)
            return events
        self._clear_two()

        lm, world = pairs[0]
        if self.seen_t0 is None:
            self.seen_t0 = now
        self.last_seen = now
        self.palm = self.palm_of(lm)
        feat = hand_features(world, lm)
        grip = feat["grip"]
        if assist is not None:
            grip = min(1.0, grip + self.ASSIST_W * _ramp(assist, 0.5, 1.0))
        self.grip = grip
        ptr = self._pointer(self.palm, now)

        # 1. Grip: click or drag
        if self.pinched:
            self._gripping(ptr, grip, now, events)
            return events
        if not self.ready:
            # A hand must be seen open first; a blurred or resting fist never grabs on entry
            self.ready = grip < self.GRIP_OFF and now - self.seen_t0 >= self.ENTRY_S
        elif grip > self.GRIP_ON:
            self.pinched = True
            self.dragging = False
            self.grip_t0 = now
            self.open_since = None
            self.grip_pos = self.last_ptr or ptr
            if (
                self.last_click
                and now - self.last_click[0] < self.DBL_S
                and math.dist(self.grip_pos, self.last_click[1]) < self.DBL_DIST
            ):
                self.grip_pos = self.last_click[1]  # second click lands on the same pixel
                self._move(self.grip_pos, events)
            self.grip_raw = ptr
            self.xs.clear()
            self._clear_hold()
            return events

        # 2. Static holds, 3. wave
        if self._holds(lm, feat, now, events) or self._wave(feat, now, events):
            return events

        # 4. Pointer. Slow down while the hand is closing so the grip lands where it was aimed.
        if now - self.last_wave_t >= 0.35:
            p = self._with_offset(ptr, now)
            if self.last_ptr is not None and grip > self.GRIP_OFF:
                p = tuple(l + (c - l) * 0.25 for l, c in zip(self.last_ptr, p))
                self.offset = (p[0] - ptr[0], p[1] - ptr[1])
            self._move(p, events)
        return events

    def _gripping(self, ptr, grip, now, events):
        if grip < self.GRIP_OFF:
            if self.open_since is None:
                self.open_since = now
        else:
            self.open_since = None
        if self.open_since is not None:
            # Opening: hold still so letting go does not smear the drop
            if now - self.open_since >= self.RELEASE_S:
                pos = self.last_ptr if self.dragging else self.grip_pos
                if self.dragging:
                    events.append({"ev": "drag_end"})
                else:
                    events.append({"ev": "click"})
                    self.last_click = (now, self.grip_pos)
                self.offset = (pos[0] - ptr[0], pos[1] - ptr[1])
                self.offset_t = now
                self.last_ptr = pos
                self.dragging = False
                self.pinched = False
                self.open_since = None
            return
        if not self.dragging:
            moved = math.dist(ptr, self.grip_raw)
            if now - self.grip_t0 < self.DRAG_HOLD_S and moved <= self.DRAG_MOVE_TH:
                return
            self.dragging = True
            events.append({"ev": "drag_start"})  # pressed at grip_pos, where the hand closed
            self.offset = (self.grip_pos[0] - self.grip_raw[0], self.grip_pos[1] - self.grip_raw[1])
        # During a drag the offset stays fixed: the object keeps its place in the hand
        self._move((_clamp01(ptr[0] + self.offset[0]), _clamp01(ptr[1] + self.offset[1])), events)

    def _two_hands(self, pairs, now, events):
        """Zoom only while BOTH hands grip, like stretching something held in two hands."""
        self._clear_hold()
        self.xs.clear()
        self.last_seen = now
        if self.two_since is None:
            self.two_since = now
        both = all(hand_features(w, h)["grip"] > self.GRIP_ON for h, w in pairs[:2])
        # After zooming, one hand must open again before it can click
        self.ready = False
        if not both or now - self.two_since < self.TWO_SETTLE_S:
            self.two_anchor = None
            return
        span = math.dist(self.palm_of(pairs[0][0]), self.palm_of(pairs[1][0]))
        if self.two_anchor is None:
            self.two_anchor = span
            return
        delta = span - self.two_anchor
        if abs(delta) >= self.ZOOM_STEP and now - self.last_zoom_t >= self.ZOOM_COOLDOWN:
            events.append({"ev": "zoom_in" if delta > 0 else "zoom_out", "span": round(span, 3)})
            self.two_anchor = span
            self.last_zoom_t = now

    def _holds(self, lm, feat, now, events):
        s = feat["straight"]
        size = max(_dist(lm[0], lm[9]), 1e-6)
        kind = None
        if min(s) > 0.90 and _dist(lm[8], lm[20]) / size > 0.95 and _dist(lm[4], lm[5]) / size > 0.55:
            kind = "window_hide"  # deliberately spread palm, not a relaxed open hand
        elif min(s[:2]) > 0.90 and max(s[2:]) < 0.70:
            kind = "close_tab"
        if kind is None:
            self._clear_hold()
            return False
        if kind != self.hold_kind or math.dist(self.palm, self.hold_xy) > self.HOLD_STILL:
            self.hold_kind, self.hold_since, self.hold_xy = kind, now, self.palm
            return False
        held = now - self.hold_since
        if self.hold_armed and held >= self.HOLD_S[kind] and now - self.last_hold_t >= self.HOLD_COOLDOWN:
            events.append({"ev": kind, "held": round(held, 2)})
            self.last_hold_t = now
            self.hold_armed = False
            self.xs.clear()
            return True
        return False

    def _wave(self, feat, now, events):
        if min(feat["straight"]) < 0.88:
            self.xs.clear()
            return False
        self.xs.append((now, self._x(self.palm[0]), self.palm[1]))
        if len(self.xs) < 4:
            return False
        dx = self.xs[-1][1] - self.xs[0][1]
        dy = self.xs[-1][2] - self.xs[0][2]
        if abs(dx) <= self.WAVE_DX or abs(dx) <= 1.6 * abs(dy):
            return False
        dirn = 1 if dx > 0 else -1
        gap = now - self.last_wave_t
        if dirn == -self.last_wave_dir and gap < self.WAVE_RETURN_BLOCK:
            self.xs.clear()
            return False
        if gap < self.WAVE_SAME_GAP:
            return False
        events.append({"ev": "next_track" if dirn > 0 else "prev_track", "dx": round(dx, 3)})
        self.last_wave_t, self.last_wave_dir = now, dirn
        self.xs.clear()
        self._clear_hold()
        return True


class FrameReader:
    """1-slot latest-frame reader thread so inference never lags behind buffered MJPEG frames."""

    def __init__(self, src):
        self.src = int(src) if str(src).isdigit() else src
        self.lock = threading.Condition()
        self.frame = None
        self.seq = 0
        self.stopped = False
        self.cap = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _open(self):
        cap = cv2.VideoCapture(self.src)
        if isinstance(self.src, int):
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            cap.set(cv2.CAP_PROP_FPS, 30)
        # One V4L2 buffer makes the driver drop every second frame; the thread drains, so no lag builds up
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 4 if isinstance(self.src, int) else 1)
        return cap

    def _run(self):
        self.cap = self._open()
        while not self.stopped:
            if self.cap is None or not self.cap.isOpened():
                time.sleep(0.3)
                self.cap = self._open()
                continue
            ok, frm = self.cap.read()
            if not ok or frm is None:
                self.cap.release()
                self.cap = None
                time.sleep(0.2)
                continue
            with self.lock:
                self.frame = frm
                self.seq += 1
                self.lock.notify_all()
        if self.cap is not None:
            self.cap.release()

    def read_latest(self, last_seq, timeout=1.0):
        with self.lock:
            if self.seq == last_seq:
                self.lock.wait(timeout)
            return self.seq, self.frame

    def close(self):
        self.stopped = True
        with self.lock:
            self.lock.notify_all()
        self.thread.join(timeout=1.5)


class HudClient:
    """Pipes compact JSON HUD updates to n4_touch_hud.py."""

    def __init__(self):
        env = dict(os.environ)
        if env.get("WAYLAND_DISPLAY"):
            # Wayland clients cannot place themselves; the dot needs exact coordinates (XWayland)
            env["QT_QPA_PLATFORM"] = "xcb" if env.get("DISPLAY") else "wayland"
        self.proc = subprocess.Popen(
            ["/usr/bin/python3", str(HUD_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            env=env,
        )

    def dot(self, x, y):
        self._write({"dot": [round(x), round(y)]})

    def dot_state(self, state):
        self._write({"state": state})

    def send(self, label, icon="", sticky=False):
        self._write({"label": label, "icon": icon, "sticky": sticky})

    def _write(self, msg):
        if not self.proc or self.proc.poll() is not None:
            return
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except Exception:
            pass

    def close(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=1.5)
            except Exception:
                self.proc.kill()


class AssistCamera:
    """Optional second view, for example a phone. Reports only how closed the hand looks; never moves the dot."""

    FPS = 10
    FRESH_S = 0.25

    def __init__(self, src, rotate, make_landmarker, mp):
        self.reader = FrameReader(src)
        self.rotate = rotate
        self.make = make_landmarker
        self.mp = mp
        self.latest = (-10.0, None)
        self.frames = self.seen = 0
        self.stopped = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        landmarker = self.make(1)
        seq, last_ts = 0, -1
        while not self.stopped:
            t0 = time.monotonic()
            new_seq, frame = self.reader.read_latest(seq, timeout=0.5)
            if frame is None or new_seq == seq:
                continue
            seq = new_seq
            rgb = cv2.cvtColor(_rotate_frame(frame, self.rotate), cv2.COLOR_BGR2RGB)
            last_ts = max(last_ts + 1, int(t0 * 1000))
            res = landmarker.detect_for_video(
                self.mp.Image(image_format=self.mp.ImageFormat.SRGB, data=rgb), last_ts
            )
            self.frames += 1
            if res.hand_landmarks:
                self.seen += 1
                self.latest = (time.monotonic(), hand_features(res.hand_world_landmarks[0], res.hand_landmarks[0])["grip"])
            time.sleep(max(0.0, 1.0 / self.FPS - (time.monotonic() - t0)))

    def grip(self, now):
        t, g = self.latest
        return g if now - t < self.FRESH_S else None

    def close(self):
        self.stopped = True
        self.reader.close()
        self.thread.join(timeout=1.0)


def take_over():
    """One n4-touch at a time: ask a running one to quit, then hold the lock."""
    f = open(RUNTIME / "n4-touch.lock", "a+")
    for i in range(50):
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            f.seek(0)
            f.truncate()
            f.write(str(os.getpid()))
            f.flush()
            return f
        except BlockingIOError:
            if i == 0:
                f.seek(0)
                pid = f.read().strip()
                if pid.isdigit():
                    os.kill(int(pid), signal.SIGTERM)
            time.sleep(0.1)
    return None


def fast_cores():
    """Hybrid CPUs: keep hand tracking off the slow E-cores."""
    try:
        peak = {
            c: int(pathlib.Path(f"/sys/devices/system/cpu/cpu{c}/cpufreq/cpuinfo_max_freq").read_text())
            for c in os.sched_getaffinity(0)
        }
        top = max(peak.values())
        os.sched_setaffinity(0, {c for c, f in peak.items() if f >= 0.9 * top})
    except (OSError, ValueError):
        pass


def steady_framerate(src, on):
    """Webcam: keep 30 fps in dim light instead of letting auto exposure halve it."""
    if str(src).isdigit():
        subprocess.run(
            ["v4l2-ctl", "-d", f"/dev/video{src}", "-c", f"exposure_dynamic_framerate={0 if on else 1}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False,
        )


def _rotate_frame(frame, deg):
    if deg == 90:
        return cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
    if deg == 180:
        return cv2.rotate(frame, cv2.ROTATE_180)
    if deg == 270:
        return cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return frame


def _draw_preview(frame, hands, mirror, engine, status_txt, fps, trail):
    vis = cv2.flip(frame, 1) if mirror else frame.copy()
    h, w = vis.shape[:2]
    (x0, x1), (y0, y1) = engine.BOX_X, engine.BOX_Y
    cv2.rectangle(vis, (int(x0 * w), int(y0 * h)), (int(x1 * w), int(y1 * h)), (80, 140, 255), 1)
    for lm in hands:
        pts = [(int((1.0 - p.x if mirror else p.x) * w), int(p.y * h)) for p in lm]
        for a, b in HAND_CONNECTIONS:
            cv2.line(vis, pts[a], pts[b], (0, 230, 170), 2)
        for i, pt in enumerate(pts):
            col = (0, 140, 255) if i in (4, 8) else (255, 255, 255)
            cv2.circle(vis, pt, 4 if i in (4, 8) else 2, col, -1)
        if engine.pinched:
            mx, my = GestureEngine.palm_of(lm)
            mx = 1.0 - mx if mirror else mx
            cv2.circle(vis, (int(mx * w), int(my * h)), 22, (0, 120, 255) if engine.dragging else (0, 200, 255), 3)
    for idx in range(1, len(trail)):
        p1 = (int(trail[idx - 1][0] * w), int(trail[idx - 1][1] * h))
        p2 = (int(trail[idx][0] * w), int(trail[idx][1] * h))
        cv2.line(vis, p1, p2, (255, 210, 60), 2)
    cv2.rectangle(vis, (0, 0), (w, 28), (18, 20, 28), -1)
    cv2.putText(vis, f"{fps:.1f} fps | {status_txt}", (8, 19), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (235, 240, 250), 1)
    cv2.imshow("n4-touch", vis)


def _log_event(ev_dict):
    try:
        with open(LOG_FILE, "a") as f:
            f.write(json.dumps({"t": round(time.time(), 3), **ev_dict}) + "\n")
    except Exception:
        pass


def check_uinput():
    ptr = AbsPointer()
    kbd = KeyDevice()
    ptr.close()
    kbd.close()
    print(json.dumps({"ok": True, "pointer": "n4-touch pointer", "keyboard": "n4-touch keyboard"}), flush=True)
    return 0


def main():
    ap = argparse.ArgumentParser(description="New4 air-gesture desktop controller")
    ap.add_argument("--src", default=os.environ.get("N4_TOUCH_SRC", "0"), help="camera number or video URL")
    ap.add_argument("--rotate", type=int, default=int(os.environ.get("N4_TOUCH_ROTATE", "0")), choices=(0, 90, 180, 270))
    ap.add_argument("--no-mirror", action="store_true")
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--hud", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--duration", type=float, default=None)
    ap.add_argument("--idle-sleep", type=float, default=float(os.environ.get("N4_TOUCH_IDLE_SLEEP", "0")))
    ap.add_argument("--check-uinput", action="store_true")
    ap.add_argument("--no-close-tab", action="store_true")
    ap.add_argument("--assist", default="", help="second camera URL, only confirms grips")
    ap.add_argument("--assist-rotate", type=int, default=0, choices=(0, 90, 180, 270))
    ap.add_argument("--trace", default="", help="write landmarks (no images) to this JSONL file")
    args = ap.parse_args()

    if args.check_uinput:
        return check_uinput()

    if not DEFAULT_MODEL.exists():
        print("n4-touch: hand model missing, run ./get-model.sh first", file=sys.stderr)
        return 1

    if args.preview and os.environ.get("DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "xcb"

    global cv2
    import cv2
    import mediapipe as mp
    from mediapipe.tasks.python import BaseOptions, vision

    mirror = (os.environ.get("N4_TOUCH_MIRROR", "1") == "1") and not args.no_mirror
    src = "0" if args.src == "webcam" else args.src

    def make_landmarker(num_hands):
        return vision.HandLandmarker.create_from_options(
            vision.HandLandmarkerOptions(
                base_options=BaseOptions(model_asset_path=str(DEFAULT_MODEL)),
                running_mode=vision.RunningMode.VIDEO,
                num_hands=num_hands,
                min_hand_detection_confidence=0.5,
                min_tracking_confidence=0.5,
            )
        )

    if os.environ.get("N4_TOUCH_FAST_CORES", "1") == "1":
        fast_cores()
    lock = None if args.dry_run else take_over()
    if lock is None and not args.dry_run:
        print("n4-touch: another copy is running and did not quit", file=sys.stderr)
        return 1
    landmarker = make_landmarker(2)

    state = {"paused": False, "stop": False}

    def on_sigusr1(_signum, _frame):
        state["paused"] = not state["paused"]

    def on_stop(_signum, _frame):
        state["stop"] = True

    signal.signal(signal.SIGUSR1, on_sigusr1)
    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)

    # The dot is n4-touch's only pointer, so its helper always runs; --hud adds the text pill
    dot = None if args.dry_run else HudClient()
    hud = dot if args.hud else None
    ptr = None if args.dry_run else AbsPointer()
    kbd = None if args.dry_run else KeyDevice()
    actions = None if args.dry_run else DesktopActions(
        pointer=ptr,
        keyboard=kbd,
        allow_close_tab=not args.no_close_tab,
        screen=Screen.detect(),
        dot=dot,
        on_result=lambda r: (
            _log_event(r),
            hud.send(*HUD_MAP[r["ev"]]) if (hud and r["ev"] in HUD_MAP) else None,
        ),
    )

    steady_framerate(src, True)
    reader = FrameReader(src)
    assist = AssistCamera(args.assist, args.assist_rotate, make_landmarker, mp) if args.assist else None
    trace = open(args.trace, "w") if args.trace else None
    dot_state = None
    last_preview = 0.0
    recent = collections.deque(maxlen=30)
    engine = GestureEngine(mirror=mirror)
    trail = collections.deque(maxlen=14)
    infer_ms = []
    frames = 0
    seq = 0
    t0 = time.time()
    prev_paused = False
    last_label = "ARMED"
    last_ts_ms = -1
    last_activity = time.monotonic()
    last_idle_check = last_activity
    idle_check_gap = min(5.0, max(0.5, args.idle_sleep * 0.25)) if args.idle_sleep > 0 else 5.0

    try:
        while not state["stop"]:
            if args.duration is not None and (time.time() - t0) >= args.duration:
                break
            now_m = time.monotonic()
            if args.idle_sleep > 0 and (now_m - last_activity) >= args.idle_sleep and (now_m - last_idle_check) >= idle_check_gap:
                last_idle_check = now_m
                ev_idle = {"ev": "idle_sleep", "idle_s": round(now_m - last_activity, 1)}
                _log_event(ev_idle)
                if hud:
                    hud.send("Sleeping (idle)", "💤", False)
                print(json.dumps({"t": round(time.time(), 3), **ev_idle}), flush=True)
                break
            new_seq, frame = reader.read_latest(seq, timeout=0.5)
            if frame is None or new_seq == seq:
                continue
            seq = new_seq
            if args.rotate:
                frame = _rotate_frame(frame, args.rotate)

            paused = state["paused"] or PAUSE_FILE.exists()
            if paused != prev_paused:
                prev_paused = paused
                if paused:
                    if actions:
                        actions.release()
                    engine.reset()
                    last_label = "PAUSED"
                    if hud:
                        hud.send("PAUSED", "⏸️", True)
                else:
                    last_label = "ARMED"
                    last_activity = time.monotonic()
                    if hud:
                        hud.send("ARMED", "🖐️", False)

            t_inf0 = time.perf_counter()
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            ts_ms = max(last_ts_ms + 1, int(time.monotonic() * 1000))
            last_ts_ms = ts_ms
            res = landmarker.detect_for_video(mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb), ts_ms)
            infer_ms.append((time.perf_counter() - t_inf0) * 1000.0)
            frames += 1

            hands = res.hand_landmarks or []
            if hands:
                last_activity = time.monotonic()
            now_g = time.monotonic()
            recent.append(now_g)
            other = assist.grip(now_g) if assist else None
            if trace and hands:
                trace.write(json.dumps({
                    "t": round(now_g, 3), "assist": other,
                    "img": [[[round(p.x, 4), round(p.y, 4), round(p.z, 4)] for p in h] for h in hands],
                    "world": [[[round(p.x, 4), round(p.y, 4), round(p.z, 4)] for p in h] for h in res.hand_world_landmarks],
                }) + "\n")
            if not paused:
                evs = engine.process(hands, now_g, res.hand_world_landmarks, other)
                for ev in evs:
                    if ev["ev"] == "move":
                        trail.append((ev["x"], ev["y"]))
                    else:
                        _log_event(ev)
                        if args.dry_run:
                            print(json.dumps({"t": round(time.time(), 3), **ev}), flush=True)
                        if ev["ev"] in HUD_MAP:
                            last_label = HUD_MAP[ev["ev"]][0]
                            if hud:
                                hud.send(*HUD_MAP[ev["ev"]])
                    if actions:
                        actions.dispatch(ev)
            else:
                trail.clear()

            if dot:
                state_now = (
                    "hidden" if paused or engine.last_ptr is None
                    else "drag" if engine.dragging else "grip" if engine.pinched else "idle"
                )
                if state_now != dot_state:
                    dot_state = state_now
                    dot.dot_state(state_now)

            # The preview window is slow to refresh; at 10 fps it no longer holds back the pointer
            if args.preview and now_g - last_preview >= 0.1:
                last_preview = now_g
                fps_now = len(recent) / max(now_g - recent[0], 1e-3)
                _draw_preview(frame, hands, mirror, engine, "PAUSED" if paused else last_label, fps_now, trail)
                key = cv2.waitKey(1) & 0xFF
                if key == ord("q"):
                    break
                if key == ord(" "):
                    state["paused"] = not state["paused"]
    finally:
        if actions:
            actions.release()
            actions.close()
        reader.close()
        steady_framerate(src, False)
        if assist:
            assist.close()
        if trace:
            trace.close()
        if ptr:
            ptr.close()
        if kbd:
            kbd.close()
        if dot:
            dot.close()
        if args.preview:
            try:
                cv2.destroyAllWindows()
            except Exception:
                pass

    elapsed = max(time.time() - t0, 1e-3)
    sorted_ms = sorted(infer_ms)
    avg_ms = sum(sorted_ms) / len(sorted_ms) if sorted_ms else 0.0
    p95_ms = sorted_ms[min(len(sorted_ms) - 1, int(0.95 * len(sorted_ms)))] if sorted_ms else 0.0
    print(
        json.dumps(
            {
                "ev": "done",
                "frames": frames,
                "elapsed": round(elapsed, 2),
                "fps": round(frames / elapsed, 1),
                "infer_ms_avg": round(avg_ms, 2),
                "infer_ms_p95": round(p95_ms, 2),
                "assist_frames": assist.frames if assist else 0,
                "assist_seen": assist.seen if assist else 0,
            }
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
