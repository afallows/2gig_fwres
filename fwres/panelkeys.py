"""The panel's faceplate: speaker, glass, and the two round keys below it.

Shapes, colours and left/right positions are measured from the GC2 front view
in the user guide: Emergency (pale blue ring, plus sign) under the left part of
the screen, Home (green ring, house) under the right part, and the small
shield / flame / cross marks printed below Emergency.  Tk has no antialiasing,
so the keys are rasterised here from their outlines, standard library only.
"""
import base64
import tkinter as tk

PLATE = "#f0f1f5"
EDGE = "#d3d6e0"
GREEN, BLUE = (0x97, 0xCF, 0x43), (0xB2, 0xCF, 0xF2)
RIM = (0x8C, 0x90, 0xA2)
OFF = (0xD6, 0xD7, 0xDE)
MARK = (0xC3, 0xC7, 0xD2)

#: key centre, as a fraction of the screen's width
AT = {"emergency": 0.176, "home": 0.837}

# Outlines in units of the key's radius, y down, origin at the key's centre.
_HOUSE = [[(-.48, -.10), (0, -.42), (.48, -.10)],
          [(-.245, -.06), (-.245, .445), (.24, .445), (.24, -.25)]]
_PLUS = [[(-.237, 0), (.237, 0)], [(0, -.237), (0, .237)]]
_MARKS = [
    [(-.588, 1.187), (-.67, 1.214), (-.75, 1.2), (-.77, 1.224), (-.734, 1.303),
     (-.786, 1.43), (-.765, 1.51), (-.656, 1.562), (-.588, 1.617),
     (-.52, 1.562), (-.411, 1.51), (-.39, 1.43), (-.442, 1.303),
     (-.406, 1.224), (-.426, 1.2), (-.506, 1.214), (-.588, 1.187)],
    [(-.12, 1.607), (-.18, 1.545), (-.195, 1.46), (-.145, 1.39), (-.14, 1.303),
     (-.084, 1.372), (-.09, 1.269), (-.012, 1.138), (-.028, 1.217),
     (.062, 1.372), (.118, 1.262), (.118, 1.372), (.158, 1.466),
     (.139, 1.562), (.056, 1.614)],
    [(-.053, 1.607), (-.09, 1.534), (-.077, 1.459), (-.046, 1.493),
     (-.015, 1.39), (.025, 1.51), (.046, 1.476), (.065, 1.545), (.046, 1.607)],
    [(.514, 1.19), (.65, 1.19), (.65, 1.331), (.793, 1.331), (.793, 1.476),
     (.65, 1.476), (.65, 1.62), (.514, 1.62), (.514, 1.476), (.359, 1.476),
     (.359, 1.331), (.514, 1.331), (.514, 1.19)]]


def _segments(paths):
    return [(a, b) for p in paths for a, b in zip(p, p[1:])]


def _dist(x, y, seg, square=False):
    """Distance to a segment; `square` measures to a square-ended bar."""
    (ax, ay), (bx, by) = seg
    dx, dy = bx - ax, by - ay
    n = (dx * dx + dy * dy) ** .5
    if square:
        along = abs(((x - ax) * dx + (y - ay) * dy) / n - n / 2) - n / 2
        across = abs((x - ax) * dy - (y - ay) * dx) / n
        return max(along, across)
    t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / (n * n)))
    return ((x - ax - t * dx) ** 2 + (y - ay - t * dy) ** 2) ** .5


def _hex(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def _mix(a, b, t):
    return tuple(p + (q - p) * t for p, q in zip(a, b))


def draw_key(kind, r, state="up"):
    """(size, size, rgba) of one key; state is up, over, down or off."""
    size = 2 * r + 13                        # room for the glow
    mid, plate = (size - 1) / 2, _hex(PLATE)
    ink = OFF if state == "off" else GREEN if kind == "home" else BLUE
    inner = .90 if kind == "home" else .845
    half = .046 if kind == "home" else .08
    segs = _segments(_HOUSE if kind == "home" else _PLUS)
    face = {"up": _mix((0xEB, 0xEC, 0xF2), ink, .03), "over": (255, 255, 255),
            "down": _mix((255, 255, 255), ink, .42), "off": plate}[state]
    glow = {"up": .22, "over": .45, "down": .75, "off": 0}[state]
    cover = lambda d: max(0.0, min(1.0, .5 - d * r))       # d < 0 is inside
    out = bytearray()
    for py in range(size):
        for px in range(size):
            x, y = (px - mid) / r, (py - mid) / r
            q = (x * x + y * y) ** .5
            c = plate
            if q > .95 and glow:
                c = _mix(c, ink, glow * max(0.0, 1 - (q - .97) * r / 6) ** 2)
            c = _mix(c, RIM if state != "off" else ink, .75 * cover(q - 1))
            c = _mix(c, ink, cover(q - .975))
            c = _mix(c, face, cover(q - inner))
            if q < .62:
                c = _mix(c, ink, max(cover(
                    _dist(x, y, s, kind != "home") - half) for s in segs))
            out += bytes(int(v + .5) for v in c) + b"\xff"
    return size, size, bytes(out)


def draw_marks(r):
    """(w, h, rgba, y offset) of the marks printed under Emergency."""
    w, top, h = int(1.7 * r) | 1, 1.1 * r, int(.6 * r)
    segs, plate, out = _segments(_MARKS), _hex(PLATE), bytearray()
    for py in range(h):
        for px in range(w):
            x, y = (px - w // 2) / r, (py + top) / r
            d = min(_dist(x, y, s) for s in segs) * r
            out += bytes(int(v + .5) for v in
                         _mix(plate, MARK, max(0.0, min(1.0, 1.15 - d)))) + b"\xff"
    return w, h, bytes(out), top


class PanelKeys(tk.Canvas):
    """`on_key(name, pressed)` on mouse down and up over a key."""

    def __init__(self, master, width, to_png, on_key, enabled=True, radius=None):
        r = self.radius = radius or max(24, int(width * .045))
        self.cy = r + 10
        super().__init__(master, width=width, height=int(self.cy + 1.7 * r),
                         bg=PLATE, highlightthickness=0, bd=0)
        self._on_key, self._enabled, self._held, self._over = (
            on_key, enabled, None, None)
        img = lambda w, h, px: tk.PhotoImage(
            master=self, data=base64.b64encode(to_png((w, h, px))))
        self.at = {k: int(width * f) for k, f in AT.items()}
        self._img, self._item = {}, {}
        for k, x in self.at.items():
            for s in (("up", "over", "down") if enabled else ("off",)):
                self._img[k, s] = img(*draw_key(k, r, s))
            self._item[k] = self.create_image(
                x, self.cy, image=self._img[k, "up" if enabled else "off"])
        w, h, px, top = draw_marks(r)
        self._img["marks"] = img(w, h, px)
        self.create_image(self.at["emergency"], self.cy + top, anchor="n",
                          image=self._img["marks"])
        if enabled:
            self.bind("<Button-1>", self._down)
            self.bind("<ButtonRelease-1>", self._up)
            self.bind("<Motion>", lambda e: self._hover(self.key_at(e.x, e.y)))
            self.bind("<Leave>", lambda _e: self._hover(None))

    def key_at(self, x, y):
        for k, cx in self.at.items():
            if (x - cx) ** 2 + (y - self.cy) ** 2 <= self.radius ** 2:
                return k
        return None

    def _paint(self):
        for k, item in self._item.items():
            self.itemconfigure(item, image=self._img[
                k, "down" if k == self._held else
                "over" if k == self._over else "up"])

    def _hover(self, k):
        if k != self._over:
            self._over = k
            self.configure(cursor="hand2" if k else "")
            self._paint()

    def _down(self, ev):
        k = self.key_at(ev.x, ev.y)
        if k and not self._held:
            self._held = k
            self._paint()
            self._on_key(k, True)

    def _up(self, _ev):
        k, self._held = self._held, None
        if k:
            self._paint()
            self._on_key(k, False)


# The speaker's holes: one quarter of them, as {x: [y, ...]} from its centre,
# measured from the same picture.  The other three quarters mirror it.
_HOLES = {
    0: (0, 11.5, 23, 34.5, 46, 57.5, 69, 80.5, 92, 103.5, 115),
    12: (5.5, 20.2, 32.8, 45, 57.1), 14.4: (67.8, 80, 91.8, 103.4, 115.2),
    22.5: (11.3, 26.5),
    26.5: (0, 40.1, 53.1, 64.8, 77.1, 88.7, 101.1, 113), 33.7: (17.3,),
    37: (6.1, 33, 46.7), 41.5: (59.3, 71.5, 85, 97.5, 110, 122),
    44.8: (23.2,), 48.2: (12, 38.6), 52: (0, 51.4, 65.3, 78.7, 91.8, 105.1),
    55.1: (29, 117.3), 62: (6.3, 18, 41.7, 57.3),
    65.4: (71.5, 85.8, 99.5, 112.1), 69.7: (30.7,), 73.1: (19.1, 47.4, 62.4),
    77.1: (6.4, 77.8, 91.9, 105.6), 80.8: (37,), 84.1: (24.8, 53.3),
    87.3: (12.8, 68.3, 84.3), 90.8: (0, 42.3, 98.5),
    95.9: (30.7, 58.7, 74.6), 100.7: (6, 19, 48.3, 90.1),
    104.8: (64.8, 102.5), 108.8: (37, 80.3), 112.9: (12.8, 24.8, 54.3, 93.3),
    116.6: (0, 70.5), 119.9: (42.5,), 124.1: (30.7, 59.4, 83.4),
    127.5: (6.4, 19), 131.5: (48.7, 72.8), 136.4: (37, 61.5),
    139.9: (0, 12.7, 24.9), 143.3: (50.1, 78.3), 148.9: (37.9, 67.3),
    152.8: (0, 12.7, 24.8), 155.8: (55.5,), 161: (43.4,), 164.6: (19, 31.4),
    168: (6.4,)}

BEZEL, CORNER, PAD = 13, 42, 15        # the silver rim; its outer radius; margin


def speaker_holes():
    return sorted({(i * x, j * y) for x, ys in _HOLES.items() for y in ys
                   for i in (1, -1) for j in (1, -1)})


def _dot(r):
    n = int(2 * r) + 3
    m, plate, out = (n - 1) / 2, _hex(PLATE), bytearray()
    for y in range(n):
        for x in range(n):
            q = ((x - m) ** 2 + (y - m) ** 2) ** .5
            out += bytes(int(v + .5) for v in _mix(
                plate, (0x12, 0x12, 0x16), max(0., min(1., r + .5 - q)))) + b"\xff"
    return n, n, bytes(out)


def _rim(depth, ny):
    """Colour of the rim `depth` px in, facing up (ny = -1), aside or down."""
    t = max(0., min(1., depth / BEZEL))
    side = _mix((0xDC, 0xDC, 0xDE), (0xEC, 0xEC, 0xEE), t)
    if ny < 0:
        return _mix(side, _mix((0x94, 0x95, 0x97), (0xBC, 0xBD, 0xBF), t), ny * ny)
    return _mix(side, _mix((0x80, 0x84, 0x90), (0xAE, 0xB1, 0xB8), t), ny * ny)


class PanelFace(tk.Canvas):
    """The whole front.  Put the glass (`w` x `h`) and the keys on it as
    children with `place_parts`; `speaker(False)` narrows it by leaving the
    speaker out, for windows too small for all of it."""

    def __init__(self, master, w, h, to_png, back="#f0f0f0"):
        super().__init__(master, highlightthickness=0, bd=0, bg=back)
        self.w, self.h, self._png, self._parts = w, h, to_png, None
        self._back, self._shown, self._imgs = _rgb(self, back), None, []
        self._made = {}

    def width_with(self, speaker):
        return (2 * (BEZEL + PAD) + self.w + 6
                + (int(self.w * .30) + PAD if speaker else 0))

    def place_parts(self, glass, keys):
        self._parts = glass, keys
        self.speaker(True)

    def _image(self, key, make):
        if key not in self._made:
            w, h, px = make()
            self._made[key] = tk.PhotoImage(
                master=self, data=base64.b64encode(self._png((w, h, px))))
        return self._made[key]

    def _corner(self, right, low):
        n, plate, out = CORNER, _hex(PLATE), bytearray()
        for py in range(n):
            for px in range(n):
                x = px + .5 if right else n - px - .5
                y = py + .5 if low else n - py - .5
                q = (x * x + y * y) ** .5 or 1.
                d = n - q                        # px in from the outer edge
                c = _mix(self._back, _rim(d, (y if low else -y) / q),
                         max(0., min(1., d + .5)))
                line = max(0., 1 - abs(d - BEZEL))      # seam around the face
                c = _mix(c, plate, max(0., min(1., d - BEZEL + .5)))
                c = _mix(c, (0xA4, 0xA7, 0xB0), .6 * line)
                out += bytes(int(v + .5) for v in c) + b"\xff"
        return n, n, bytes(out)

    def speaker(self, shown):
        if shown == self._shown:
            return
        self._shown = shown
        glass, keys = self._parts
        W, n = self.width_with(shown), CORNER
        x0 = W - BEZEL - PAD - 3 - self.w          # the glass
        y0 = BEZEL + PAD + 1
        H = y0 + self.h + 6 + int(keys["height"]) + BEZEL + 5
        self.delete("all")
        self.configure(width=W, height=H)
        self.create_rectangle(0, 0, W, H, fill=PLATE, outline="")
        for d in range(BEZEL + 1):
            up, side, down = ("#%02x%02x%02x" % tuple(int(v + .5) for v in (
                _rim(d + .5, k) if d < BEZEL else (0xC2, 0xC4, 0xCC)))
                for k in (-1, 0, 1))
            self.create_line(n, d, W - n, d, fill=up)
            self.create_line(n, H - 1 - d, W - n, H - 1 - d, fill=down)
            self.create_line(d, n, d, H - n, fill=side)
            self.create_line(W - 1 - d, n, W - 1 - d, H - n, fill=side)
        for right in (0, 1):
            for low in (0, 1):
                self.create_image(right * (W - n), low * (H - n), anchor="nw",
                                  image=self._image((right, low),
                                                    lambda: self._corner(right, low)))
        a, b, c, d = x0 - 6, y0 - 6, x0 + self.w + 6, y0 + self.h + 6
        self.create_polygon(a, b + 6, a, b, a + 6, b, c - 6, b, c, b, c, b + 6,
                            c, d - 6, c, d, c - 6, d, a + 6, d, a, d, a, d - 6,
                            smooth=True, fill="#d5d7e2", outline="#c6c8d4")
        self.create_window(x0 - 1, y0 - 1, anchor="nw", window=glass)
        self.create_window(x0, d + 1, anchor="nw", window=keys)
        mic = self._image("mic", lambda: _dot(3.2))
        self.create_image(W - BEZEL - 16, d + int(keys["height"]) * .62, image=mic)
        if shown:
            wide = self.w * .30
            k = wide / 2 / 181
            cx, cy = BEZEL + PAD + wide / 2, y0 + self.h / 2
            dot = self._image("dot", lambda: _dot(max(1.3, 3.5 * k)))
            for x, y in speaker_holes():
                self.create_image(round(cx + x * k), round(cy + y * k * 1.06), image=dot)


def _rgb(widget, colour):
    return tuple(v >> 8 for v in widget.winfo_rgb(colour))
