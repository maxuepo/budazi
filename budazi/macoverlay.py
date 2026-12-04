"""macOS version of the floating pill at the bottom of the screen (see overlay.py).

- recording: pulsing red microphone, scrolling microphone level meter, elapsed seconds
- processing: amber microphone + "整理中（重度）…"
- done / cancelled / nothing heard: a short message, then it hides

Frames are drawn with PIL on a background thread, like the Windows pill, and shown in a
borderless NSPanel. The panel is non-activating and ignores the mouse, so it never takes
focus from the app you're dictating into and clicks go straight through it. AppKit may
only be touched from the main thread (where pystray runs the app), so every window call
goes through AppHelper.callAfter.
"""
from __future__ import annotations

import io
import queue
import threading
import time

import AppKit
from PIL import Image, ImageDraw, ImageFont
from PyObjCTools import AppHelper

BG = (31, 35, 41, 245)
FG = (242, 244, 247, 255)
RED, AMBER, GREEN, GREY = "#ff4d4f", "#f5a524", "#3fb950", "#9aa4b2"
N_BARS = 16
W, H = 260, 46   # points
MARGIN = 28      # gap above the Dock (bottom of the screen's visible frame)


def _font(size: int):
    for path in ("/System/Library/Fonts/Hiragino Sans GB.ttc",
                 "/System/Library/Fonts/STHeiti Medium.ttc",
                 "/System/Library/Fonts/Supplemental/Arial Unicode.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _mic(d: ImageDraw.ImageDraw, cx: int, mid: int, u: float, color) -> None:
    """Microphone glyph centred on (cx, mid); u = pixels per point."""
    d.rounded_rectangle((cx - 3.5 * u, mid - 9 * u, cx + 3.5 * u, mid + 3 * u),
                        radius=int(3.5 * u), fill=color)                       # capsule
    r, lw = 6.5 * u, max(1, int(1.6 * u))
    d.arc((cx - r, mid - 1 * u - r, cx + r, mid - 1 * u + r), 0, 180, fill=color, width=lw)
    d.line((cx, mid + 5.5 * u, cx, mid + 8.5 * u), fill=color, width=lw)       # stem
    d.line((cx - 3.5 * u, mid + 8.5 * u, cx + 3.5 * u, mid + 8.5 * u), fill=color, width=lw)


class Overlay:
    def __init__(self, level_fn=lambda: 0.0):
        self.level_fn = level_fn
        self.q: queue.Queue = queue.Queue()
        self.mode, self.label, self.t0, self.hide_at = "hidden", "", 0.0, 0.0
        self.levels = [0.0] * N_BARS
        self.panel = None
        # App() is built before pystray starts the run loop: create the panel once it runs
        AppHelper.callAfter(self._create)
        threading.Thread(target=self._run, daemon=True, name="overlay").start()

    # ---- thread-safe API ----
    def recording(self, label: str = "录音中"):
        self.q.put(("recording", label))

    def processing(self, label: str = "整理中…"):
        self.q.put(("processing", label))

    def flash(self, text: str, color: str = GREEN, seconds: float = 1.0):
        self.q.put(("flash", (text, color, seconds)))

    def hide(self):
        self.q.put(("hide", None))

    # ---- main thread ----
    def _create(self):
        screen = AppKit.NSScreen.mainScreen()
        self.s = s = screen.backingScaleFactor() if screen else 2.0
        self.font = _font(int(15 * s))
        panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            AppKit.NSMakeRect(0, 0, W, H),
            AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
            AppKit.NSBackingStoreBuffered, False)
        panel.setLevel_(AppKit.NSStatusWindowLevel)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        panel.setHasShadow_(False)
        panel.setIgnoresMouseEvents_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setCollectionBehavior_(       # every desktop, and over full-screen apps
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            | AppKit.NSWindowCollectionBehaviorStationary
            | AppKit.NSWindowCollectionBehaviorIgnoresCycle)
        self.view = AppKit.NSImageView.alloc().initWithFrame_(AppKit.NSMakeRect(0, 0, W, H))
        self.view.setImageScaling_(AppKit.NSImageScaleAxesIndependently)
        panel.setContentView_(self.view)
        self.panel = panel  # last: the overlay thread starts drawing once this is set

    def _present(self, png: bytes | None):
        if png is None:
            self.panel.orderOut_(None)
            return
        img = AppKit.NSImage.alloc().initWithData_(AppKit.NSData.dataWithBytes_length_(png, len(png)))
        img.setSize_(AppKit.NSMakeSize(W, H))
        self.view.setImage_(img)
        if not self.panel.isVisible():
            # the screen you're working on (the one with the focused window)
            screen = AppKit.NSScreen.mainScreen() or AppKit.NSScreen.screens()[0]
            f = screen.visibleFrame()
            self.panel.setFrameOrigin_(AppKit.NSMakePoint(
                f.origin.x + (f.size.width - W) / 2, f.origin.y + MARGIN))
            self.panel.orderFrontRegardless()  # show without activating budazi

    # ---- overlay thread ----
    def _run(self):
        while True:
            try:
                self._tick()
            except Exception:  # noqa: BLE001  never let the UI loop die
                pass
            time.sleep(0.033)

    def _frame(self) -> Image.Image:
        s = self.s
        w, h = int(W * s), int(H * s)
        k = 2  # supersample for smooth edges
        img = Image.new("RGBA", (w * k, h * k), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle((0, 0, w * k - 1, h * k - 1), radius=h * k // 2, fill=BG)
        mid, cx = h * k // 2, int(24 * s * k)
        now = time.perf_counter()
        if self.mode == "recording":
            on = int((now - self.t0) * 2) % 2 == 0
            _mic(d, cx, mid, s * k, RED if on else "#a8383a")
            x0 = int(108 * s * k)
            for i, lvl in enumerate(self.levels):
                bh = max(3 * s * k, lvl * 28 * s * k)
                x = x0 + int(i * 6 * s * k)
                d.rounded_rectangle((x, mid - bh / 2, x + 3.5 * s * k, mid + bh / 2),
                                    radius=int(1.7 * s * k), fill=RED)
        elif self.mode == "processing":
            _mic(d, cx, mid, s * k, AMBER)
        elif self.mode == "flash":
            _mic(d, cx, mid, s * k, self.label[1])
        img = img.resize((w, h), Image.LANCZOS)
        d = ImageDraw.Draw(img)
        tx, my = int(42 * s), h // 2
        if self.mode == "recording":
            d.text((tx, my), self.label, font=self.font, fill=FG, anchor="lm")
            d.text((w - int(18 * s), my), f"{int(now - self.t0)}s", font=self.font,
                   fill=GREY, anchor="rm")
        elif self.mode == "processing":
            dots = "•" * (1 + int((now - self.t0) * 3) % 3)
            d.text((tx, my), f"{self.label} {dots}", font=self.font, fill=FG, anchor="lm")
        elif self.mode == "flash":
            d.text((tx, my), self.label[0], font=self.font, fill=FG, anchor="lm")
        return img

    def _hide(self):
        if self.mode != "hidden":
            self.mode = "hidden"
            AppHelper.callAfter(self._present, None)

    def _tick(self):
        if self.panel is None:
            return  # run loop not started yet; requests wait in the queue
        while True:
            try:
                kind, arg = self.q.get_nowait()
            except queue.Empty:
                break
            now = time.perf_counter()
            if kind == "hide":
                self._hide()
            elif kind == "recording":
                if self.mode != "recording":   # switching hold -> hands-free keeps the timer
                    self.t0, self.levels = now, [0.0] * N_BARS
                self.mode, self.label = "recording", arg
            elif kind == "processing":
                self.mode, self.t0, self.label = "processing", now, arg
            elif kind == "flash":
                text, color, secs = arg
                self.mode, self.label, self.hide_at = "flash", (text, color), now + secs
        if self.mode == "flash" and time.perf_counter() > self.hide_at:
            self._hide()
        if self.mode == "hidden":
            return
        if self.mode == "recording":
            # scrolling level meter, newest on the right; sqrt so quiet speech still moves
            self.levels = self.levels[1:] + [min(1.0, (max(self.level_fn(), 0.0) ** 0.5) * 4.5)]
        buf = io.BytesIO()
        self._frame().save(buf, "PNG", compress_level=1)
        AppHelper.callAfter(self._present, buf.getvalue())
