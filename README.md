# n4-touch: proof of concept

Control a KDE Plasma (Wayland) desktop with your hand and an ordinary webcam. Close your fist to grab
something, move, and open your hand to drop it.

n4-touch has its own dot on the main screen. Your mouse cursor stays where you left it: the dot borrows it
for a click or a drag, then puts it back. Everything runs locally on the CPU and no image is stored.

| Gesture | Action |
| --- | --- |
| Open hand | Moves the dot |
| Fist or pinch, short | Click |
| Fist or pinch, held | Drag; open the hand to drop |
| Both hands gripping, pulled apart or together | Desktop zoom in or out |
| Wave left or right | Previous or next track |
| Spread palm held for 1.4 s | Minimize the active window |
| Peace sign held for 1.2 s | Close the browser tab (browsers only) |

## Setup

You need KDE Plasma 6 on Wayland with XWayland, Python 3.12, system Python with PyQt6 at `/usr/bin/python3`,
`qdbus6` and [`kdotool`](https://github.com/jinliu/kdotool). `playerctl` (tracks) and `v4l2-ctl` (steady frame
rate in dim light) are optional. Your user must be able to write to `/dev/uinput`.

```sh
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
./get-model.sh
.venv/bin/python n4_touch.py --check-uinput
.venv/bin/python n4_touch.py --hud --preview
```

In the preview window, space pauses and `q` quits. `--idle-sleep 300` exits after five minutes without a hand,
which also frees the camera. `--dry-run` prints gestures without touching the desktop.

The dot stays on the built-in display (`eDP-*`), or on the first output if there is none. To pick another one,
set `N4_TOUCH_OUTPUT`, for example `N4_TOUCH_OUTPUT=DP-1`.

**Stuck zoomed in?** Meta+0 is Plasma's default shortcut for resetting the zoom.

## Second camera (optional)

`--assist http://192.0.2.10:8080/video` adds any MJPEG stream, such as a phone with a webcam app. Use
`--assist-rotate 180` if it is upside down. The second view never moves the dot. It only helps confirm that the
hand is closed, so a drag survives when the main camera loses the hand for a moment. Keep such streams on a
private network.

## How it works

- MediaPipe finds 21 points per hand. The dot follows the palm, so curling the fingers does not move the target.
- A hand has to be seen open before it can grab, and must stay open briefly before it lets go.
- On the development laptop (12th-gen Intel Core i7) it runs at about 28 frames per second with two cameras.

## Tests and limits

`python3 test_n4_touch.py` checks the gesture engine with synthetic hands. It needs no camera or packages.
Clicks, drags and the dot were also tried on a real desktop with two monitors at 100% scale. Two-handed zoom has
only been tested with synthetic hands, and scaled displays are untested. Thresholds were tuned on one person's
hands.

Licensed under AGPL-3.0-only. The hand model is downloaded from Google and has its own license.
