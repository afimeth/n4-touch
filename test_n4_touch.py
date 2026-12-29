# SPDX-License-Identifier: AGPL-3.0-only
"""Engine tests with synthetic hands: python test_n4_touch.py (no camera, no input devices)."""
import math
import types
import unittest

import n4_touch as t

P = types.SimpleNamespace


def hand(x=0.5, y=0.55, curl=0.0, pinch=1.0, spread=1.0, size=0.18):
    """curl 0 = straight fingers, 1 = fist; pinch = thumb-index gap / palm size."""
    pts = [None] * 21
    pts[0] = (0.0, 0.45)
    for f, (m, dx) in enumerate(((5, -0.25), (9, -0.08), (13, 0.08), (17, 0.25))):
        bx, by, ang = dx, -0.5 + abs(dx) * 0.4, -math.pi / 2 + dx * 1.1 * spread
        pts[m] = (bx, by)
        for j, seg in enumerate((0.4, 0.28, 0.22)):
            ang += curl * 1.75
            bx, by = bx + seg * math.cos(ang), by + seg * math.sin(ang)
            pts[m + 1 + j] = (bx, by)
    pts[1], pts[2], pts[3] = (-0.2, 0.3), (-0.4, 0.1), (-0.5, -0.1)
    pts[4] = (pts[8][0] - pinch, pts[8][1])
    return [P(x=x + a * size, y=y + b * size, z=0.0) for a, b in pts]


OPEN = dict(curl=0.0, pinch=1.0, spread=0.6)
FIST = dict(curl=1.0, pinch=0.9)
PINCH = dict(curl=0.0, pinch=0.12)


class Run:
    def __init__(self, fps=30):
        self.e, self.now, self.dt, self.ev = t.GestureEngine(mirror=False), 100.0, 1 / fps, []

    def go(self, secs, *hands, to=None, assist=None):
        n = max(1, round(secs / self.dt))
        for i in range(n):
            hs = []
            for h in hands:
                h = dict(h)
                if to:
                    for k, v in to.items():
                        h[k] = h.get(k, 0.5) + (v - h.get(k, 0.5)) * (i + 1) / n
                hs.append(hand(**h))
            for ev in self.e.process(hs, self.now, assist=assist):
                self.ev.append(ev)
            self.now += self.dt
        return self

    def names(self):
        return [e["ev"] for e in self.ev if e["ev"] != "move"]

    def moves(self):
        return [(e["x"], e["y"]) for e in self.ev if e["ev"] == "move"]


class Engine(unittest.TestCase):
    def test_short_fist_and_short_pinch_click(self):
        for shape in (FIST, PINCH):
            r = Run().go(0.5, OPEN).go(0.15, shape).go(0.4, OPEN)
            self.assertEqual(r.names(), ["click"])

    def test_fist_drags_and_lands_where_it_was_carried(self):
        r = Run().go(0.6, dict(OPEN, x=0.35))
        start = r.moves()[-1]
        r.go(0.5, dict(FIST, x=0.35)).go(0.8, dict(FIST, x=0.35), to={"x": 0.6}).go(0.4, dict(FIST, x=0.6))
        end = r.moves()[-1]
        r.go(0.5, dict(OPEN, x=0.6))
        self.assertEqual(r.names(), ["drag_start", "drag_end"])
        self.assertAlmostEqual(end[0] - start[0], 0.25 / 0.7, delta=0.03)
        i = [e["ev"] for e in r.ev].index("drag_end")
        self.assertLess(math.dist(r.moves()[len([e for e in r.ev[:i] if e["ev"] == "move"]) - 1], end), 0.01)

    def test_drag_survives_lost_frames_bad_frame_and_pinch_to_fist(self):
        r = Run().go(0.5, OPEN).go(0.6, PINCH).go(0.25).go(0.3, FIST).go(0.034, OPEN).go(0.3, FIST)
        self.assertEqual(r.names(), ["drag_start"])
        r.go(0.6)
        self.assertEqual(r.names(), ["drag_start", "drag_end"])

    def test_second_camera_keeps_drag_but_not_forever(self):
        r = Run().go(0.5, OPEN).go(0.6, FIST).go(0.9, assist=1.0)
        self.assertEqual(r.names(), ["drag_start"])
        r.go(0.6, assist=1.0)
        self.assertEqual(r.names(), ["drag_start", "drag_end"])

    def test_second_camera_alone_never_presses_or_blocks_release(self):
        self.assertEqual(Run().go(1.0, OPEN, assist=1.0).names(), [])
        r = Run().go(0.5, OPEN).go(0.6, FIST).go(0.4, OPEN, assist=1.0)
        self.assertEqual(r.names(), ["drag_start", "drag_end"])

    def test_second_hand_does_not_drop_the_drag(self):
        r = Run().go(0.5, dict(OPEN, x=0.3)).go(0.6, dict(FIST, x=0.3)).go(0.5, dict(OPEN, x=0.75), dict(FIST, x=0.3))
        self.assertEqual(r.names(), ["drag_start"])

    def test_hand_entering_closed_does_not_grab(self):
        self.assertEqual(Run().go(1.0, FIST).names(), [])

    def test_pointer_follows_with_curled_fingers(self):
        r = Run().go(0.6, dict(curl=0.25, pinch=0.8, x=0.3)).go(1.0, dict(curl=0.25, pinch=0.8, x=0.3), to={"x": 0.6})
        self.assertGreater(r.moves()[-1][0] - r.moves()[10][0], 0.35)
        self.assertEqual(r.names(), [])

    def test_closing_the_hand_does_not_move_the_target(self):
        r = Run().go(0.8, OPEN)
        aim = r.moves()[-1]
        r.go(0.15, OPEN, to=FIST).go(0.4, FIST)
        self.assertLess(math.dist(r.moves()[-1], aim), 0.02)

    def test_two_open_hands_do_nothing_two_grips_zoom(self):
        a, b = dict(OPEN, x=0.35), dict(OPEN, x=0.65)
        r = Run()
        for i in range(30):
            r.go(0.034, dict(a, x=0.4 - i * 0.008), dict(b, x=0.6 + i * 0.008))
        self.assertEqual(r.names(), [])
        for i in range(30):
            r.go(0.034, dict(FIST, x=0.4 - i * 0.008), dict(FIST, x=0.6 + i * 0.008))
        self.assertIn("zoom_in", r.names())
        self.assertEqual(set(r.names()), {"zoom_in"})

    def test_resting_open_hand_does_not_minimize_spread_palm_does(self):
        self.assertEqual(Run().go(3.0, OPEN).names(), [])
        self.assertEqual(Run().go(2.0, dict(OPEN, spread=2.2)).names(), ["window_hide"])

    def test_double_click_hits_the_same_point(self):
        r = Run().go(0.6, OPEN).go(0.12, FIST).go(0.15, dict(OPEN, x=0.505)).go(0.12, dict(FIST, x=0.505)).go(0.3, OPEN)
        self.assertEqual(r.names(), ["click", "click"])
        at, pos = [], None
        for e in r.ev:
            if e["ev"] == "move":
                pos = (e["x"], e["y"])
            elif e["ev"] == "click":
                at.append(pos)
        self.assertLess(math.dist(*at), 0.004)

    def test_screen_stays_on_main_output(self):
        s = t.Screen((0, 0, 1920, 1080), (0, 0, 3840, 1080))
        self.assertLess(s.workspace(1.0, 1.0)[0], 0.5)
        self.assertEqual(s.pixel(2.0, -1.0), (1919, 0))


if __name__ == "__main__":
    unittest.main()
