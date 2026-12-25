"""V2 C5 — capture: frames for the model only when the screen changed and settled, at full resolution.

Ported from Freefall's capture gate and frame ring, `src/freefall/capture/gate.py` and `capture/ring.py`
(https://github.com/walidboulanouar/freefall, commit 67d3757, MIT licence; see LICENSES/freefall-MIT.txt),
redesigned for Scout's turn-based loop and its rule of no new dependencies: Freefall uses Pillow; Scout reads and
writes PNG with the standard library alone (`zlib`, `struct`).

**The change test** (Freefall's `ChangeGate`): two frames whose PNG bytes are equal are unchanged, with no decoding.
Otherwise the new frame is decoded *against the previous one* (`decode`: a row whose filtered bytes and whose row
above are the same as before is the same row, copied without work, so a blinking cursor costs a few rows, not the
screen), reduced to a thumbnail (cells of at most `CELL_PX` pixels a side, at least `THUMB` of them, each colour
channel's mean over every pixel; only the bands of rows that changed are summed again) and compared with Freefall's
score reduced to a tile diff: the largest change of one cell's mean in one colour channel (0–255), at or over the
threshold, is a change (`tile_change`; Freefall's whole-frame mean is reported as `score`). Scout departs from
Freefall here on purpose: Freefall's mean misses a small change and relies on a 2 s heartbeat that a turn-based loop
does not have; and cells bounded in pixels keep a small dot visible on a 4K screen. A change that is only a thin
upright bar (`caret_only`: a blinking text caret) is no change while the screen settles (against the frame sent
to the model every change counts: a typed "I" is one).

**Settled.** After an action the screen is captured every `poll_ms` until it stays quiet for `quiet_ms` (no change
by the test above from the frame that began the quiet period: a slow fade, each step below the threshold, does not
settle half way; a small area going back to the very pixels it had before, on the same capture mapping, is a
blinking cursor and does not begin it again), or `settle_ms` has passed (then the newest frame is used and marked unsettled: an animation that
never stops does not stall the task).

**Frames only when changed.** `Capturer.frame()` compares the settled frame with the last one sent to the model: when
it has not changed, the result says so (`Shot.changed` False) and carries the frame sent before, so the caller (C6)
tells the model "the screen did not change" instead of sending the same image again.

**Maximum image quality** (V2.md §7 question 4). By default the frame sent is the backend's own PNG, untouched: the
full screen at full resolution. `SCOUT_COMPUTER_FRAME` (`full`, or a maximum width in pixels) lets a slower engine
take less: the frame is then scaled down by box averages (every source pixel counts; aspect kept; never scaled up)
and its mapping follows (`Shot.mapping`). The element table stays in the backend's own full-resolution pixels,
always (the gate maps the model's points into them, `gate.Situation`); only its listing for the model shows the
rectangles on the frame (`Shot.listing`). The engine's own image cap is a Strata setting outside this repository
(docs/SETUP.md).

**`inspect X Y W H`** (C1's command) crops the region from the full-resolution capture behind the last frame sent,
in the model's coordinate convention on that frame (C2's `Mapping.shot_rect`: clipped to the frame; W or H ≤ 0 or a
start off the frame refused), zooms a small crop by a whole factor (nearest neighbour: no invented detail) and
returns it with its own `Mapping`, so a point found on the crop maps back to the screen (C8).

**The ring** (Freefall's `FrameRing`) keeps the last few frames in memory only; nothing here writes a file.

**Varied setups.** Capture goes through the C2 `Backend` seam (`Backend.capture`): the VM container, local X11, macOS
and Wayland each bring their own `_capture`. A backend that cannot capture, or sends a frame Scout cannot read (any
malformed PNG, one larger than `MAX_SIDE` or `MAX_DECODED` bytes), stops with a `CaptureError` naming the cause and
the fix (`FIXES`, by the seam's error code). Decoding costs least when a backend writes rows with filter None or Sub
(the Average and Paeth filters are undone byte by byte).
"""

from __future__ import annotations

import hashlib
import math
import os
import struct
import threading
import time
import zlib
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping as MappingType

from dotenv import load_dotenv

from ..config import ROOT
from . import commands as c
from . import events as ev
from .backend import Backend, Element, Frame

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
THUMB = (96, 60)                    # the fewest thumbnail cells (Freefall's thumbnail size)
CELL_PX = 20                        # a thumbnail cell is at most this many pixels a side (a small dot at 4K counts)
CARET_MAX_WIDTH = 3                 # a change no wider than this …
CARET_HEIGHT = (8, 64)              # … and this tall is a blinking text caret, not a change (while settling)
BLINK_MAX = (48, 64)                # a change back and forth in an area at most this wide and tall: a blinking
                                    # cursor, which does not stop the screen from settling
MAX_SIDE = 16384                    # a frame's width and height, in pixels, at most
MAX_DECODED = 512 * 1024 * 1024     # a frame's decoded bytes at most (a decompression bomb stops here)
_EPS = 1e-9
_MS_EPS = 1e-6                     # clock slack when quiet_ms or settle_ms falls exactly on a poll


class CaptureError(Exception):
    """Capture failed or was refused; the message names the cause and the fix."""


class Refused(CaptureError):
    """A request that cannot be met as asked (an `inspect` region off the frame, nothing sent yet to inspect)."""


# ===================================================================================================== settings
@dataclass(frozen=True)
class Setting:
    """One capture setting: its field, the environment variable that sets it (None: a constant of this table), its
    default, the parser (the raw text → the value, or ValueError with what is accepted) and what it means."""
    field: str
    env: str | None
    default: Any
    parse: Callable[[str], Any]
    doc: str


MIN_FRAME_WIDTH = 320               # narrower than this, a screen is unreadable
MAX_FRAME_WIDTH = 16384


def _frame_width(text: str) -> int | None:
    t = text.strip().lower()
    if t in ("", "full", "max"):
        return None
    if not t.isascii() or not t.isdigit():
        raise ValueError(f"full (the default: the whole screen at full resolution) or a maximum width in pixels, a "
                         f"whole number from {MIN_FRAME_WIDTH} to {MAX_FRAME_WIDTH}")
    n = int(t)
    if not MIN_FRAME_WIDTH <= n <= MAX_FRAME_WIDTH:
        raise ValueError(f"a maximum width from {MIN_FRAME_WIDTH} to {MAX_FRAME_WIDTH} pixels, or full")
    return n


def _ms(low: int, high: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        t = text.strip()
        if not (t.isascii() and t.isdigit()) or not low <= int(t) <= high:
            raise ValueError(f"milliseconds, a whole number from {low} to {high}")
        return int(t)
    return parse


def _score(text: str) -> float:
    try:
        v = float(text)
    except ValueError:
        v = -1.0
    v = v if math.isfinite(v) else -1.0
    if not 0 < v < 255:
        raise ValueError("a change of one cell's mean in one colour channel, between 0 and 255 (exclusive)")
    return v


def _count(low: int, high: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        t = text.strip()
        if not (t.isascii() and t.isdigit()) or not low <= int(t) <= high:
            raise ValueError(f"a whole number from {low} to {high}")
        return int(t)
    return parse


# How frames are captured: one table. A new setting is one entry (and a field of CaptureSettings).
SETTINGS: tuple[Setting, ...] = (
    Setting("max_width", "SCOUT_COMPUTER_FRAME", None, _frame_width,
            "the frame sent to the model: full (the default, the whole screen at full resolution) or a maximum "
            "width in pixels"),
    Setting("threshold", None, 2.0, _score,
            "how much one thumbnail cell's mean must move in one colour channel (0–255) for a frame to count as "
            "changed (the tile diff; below it, a change of a few faint pixels does not count)"),
    Setting("poll_ms", None, 100, _ms(10, 2000), "how often the screen is captured while it settles"),
    Setting("quiet_ms", None, 300, _ms(0, 10000), "how long the screen must stay unchanged to count as settled"),
    Setting("settle_ms", None, 3000, _ms(0, 60000),
            "the longest wait for the screen to settle; then the newest frame is used, marked unsettled"),
    Setting("ring", None, 8, _count(2, 64), "how many frames the ring keeps in memory"),
    Setting("inspect_edge", None, 768, _count(64, 4096),
            "an inspect crop smaller than this (its long edge, in pixels) is zoomed up towards it"),
    Setting("inspect_zoom", None, 4, _count(1, 8), "the largest whole zoom factor of an inspect crop"),
)


@dataclass(frozen=True)
class CaptureSettings:
    max_width: int | None = None
    threshold: float = 2.0
    poll_ms: int = 100
    quiet_ms: int = 300
    settle_ms: int = 3000
    ring: int = 8
    inspect_edge: int = 768
    inspect_zoom: int = 4

    def __post_init__(self) -> None:
        """Every value within its setting's bounds (the same parser as the environment's): a ValueError naming the
        field and what it accepts."""
        for s in SETTINGS:
            v = getattr(self, s.field)
            try:
                if isinstance(v, bool) or s.parse("full" if v is None else str(v)) != v:
                    raise ValueError("a value of another type")
            except ValueError as e:
                raise ValueError(f"CaptureSettings.{s.field} is {v!r}, which is not {e}") from None

    @classmethod
    def from_env(cls, environ: MappingType[str, str] | None = None) -> "CaptureSettings":
        """The settings from the environment (`.env` read first when `environ` is not given); a bad value is a
        CaptureError naming the variable, the value, what is accepted and the fix."""
        if environ is None:
            load_dotenv(ROOT / ".env", override=False)
            environ = os.environ
        values: dict[str, Any] = {}
        for s in SETTINGS:
            raw = environ.get(s.env) if s.env else None
            if raw is None:
                values[s.field] = s.default
                continue
            try:
                values[s.field] = s.parse(raw)
            except ValueError as e:
                raise CaptureError(f"{s.env} is {raw!r}, which is not {e}. Fix: set {s.env} in .env to one of "
                                   f"those, or remove it for the default ({s.doc}).") from None
        return cls(**values)


# =================================================================================================== PNG codec
@dataclass(frozen=True)
class Image:
    """Decoded 8-bit pixels: `rows` (one bytes object per row, `channels` bytes a pixel: 1 grey, 2 grey and alpha,
    3 RGB, 4 RGBA), never written anywhere."""
    width: int
    height: int
    channels: int
    rows: tuple[bytes, ...] = field(repr=False)

    def crop(self, x: int, y: int, w: int, h: int) -> "Image":
        ch = self.channels
        return Image(w, h, ch, tuple(r[x * ch:(x + w) * ch] for r in self.rows[y:y + h]))

    def zoom(self, k: int) -> "Image":
        """Every pixel as a k×k block (nearest neighbour: nothing invented)."""
        if k == 1:
            return self
        ch = self.channels
        out = []
        for r in self.rows:
            wide = b"".join(r[i:i + ch] * k for i in range(0, len(r), ch))
            out.extend([wide] * k)
        return Image(self.width * k, self.height * k, ch, tuple(out))

    def shrink(self, width: int, height: int) -> "Image":
        """Box averages to width × height (every source pixel counts once; smaller only)."""
        if (width, height) == (self.width, self.height):
            return self
        if width > self.width or height > self.height:
            raise ValueError("shrink makes an image smaller only")
        return Image(width, height, self.channels, tuple(_box(self, width, height, self.channels)))

    def thumbnail(self, size: tuple[int, int] | None = None) -> tuple[float, ...]:
        """The image as a small picture: for each cell of the grid (`grid`), the mean of each colour channel (alpha
        left out) over every pixel of the cell, cell by cell."""
        return tuple(v for band in self.bands(size) for v in band)

    def grid(self, size: tuple[int, int] | None = None) -> tuple[int, int]:
        """The thumbnail's cells across and down: `size`, else at least THUMB and cells of at most CELL_PX pixels."""
        tw, th = size or (max(THUMB[0], -(-self.width // CELL_PX)), max(THUMB[1], -(-self.height // CELL_PX)))
        return min(tw, self.width), min(th, self.height)

    def band_rows(self, size: tuple[int, int] | None = None) -> list[range]:
        _, th = self.grid(size)
        ys = [j * self.height // th for j in range(th + 1)]
        return [range(ys[j], ys[j + 1]) for j in range(th)]

    def bands(self, size: tuple[int, int] | None = None, before: "Image | None" = None,
              old: tuple[tuple[float, ...], ...] | None = None) -> tuple[tuple[float, ...], ...]:
        """The thumbnail band by band (one band per row of cells). With the image `before` it was decoded against
        and that image's bands `old` (same size), a band whose rows are all the same objects as before is taken
        from `old`: only the bands that changed are summed again."""
        tw, _ = self.grid(size)
        ch = self.channels
        colour = ch - 1 if ch in (2, 4) else ch
        xs = [(i * self.width // tw) for i in range(tw + 1)]
        spans = [(xs[i], xs[i + 1]) for i in range(tw)]
        reuse = before is not None and old is not None and (before.width, before.height, before.channels) == (
            self.width, self.height, self.channels) and len(old) == len(self.band_rows(size)) and all(
            len(band) == tw * colour for band in old)
        out: list[tuple[float, ...]] = []
        for j, rows in enumerate(self.band_rows(size)):
            if reuse and all(self.rows[y] is before.rows[y] for y in rows):
                out.append(old[j])
                continue
            sums = [0] * (tw * colour)
            for y in rows:
                row = self.rows[y]
                for k in range(colour):
                    plane = row[k::ch]
                    for i, (a, b) in enumerate(spans):
                        sums[i * colour + k] += sum(plane[a:b])
            n = len(rows)
            out.append(tuple(v / ((spans[i // colour][1] - spans[i // colour][0]) * n) for i, v in enumerate(sums)))
        return tuple(out)


def _box(img: Image, width: int, height: int, ch: int) -> list[bytes]:
    xs = [i * img.width // width for i in range(width + 1)]
    ys = [j * img.height // height for j in range(height + 1)]
    out: list[bytes] = []
    for j in range(height):
        acc = [0] * (width * ch)
        rows = img.rows[ys[j]:ys[j + 1]]
        for row in rows:
            for i in range(width):
                a, b = xs[i] * ch, xs[i + 1] * ch
                seg = row[a:b]
                for k in range(ch):
                    acc[i * ch + k] += sum(seg[k::ch])
        line = bytearray(width * ch)
        for i in range(width):
            n = (xs[i + 1] - xs[i]) * len(rows)
            for k in range(ch):
                line[i * ch + k] = (acc[i * ch + k] + n // 2) // n
        out.append(bytes(line))
    return out


_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}          # PNG colour type → channels as stored


@dataclass(frozen=True)
class Decoded:
    """A decoded frame, and the PNG's filtered rows (what the next frame is decoded against)."""
    image: Image
    filtered: tuple[bytes, ...] = field(repr=False)
    stored: tuple[bytes, ...] = field(repr=False)       # the unfiltered rows as stored (palette indices unexpanded)
    palette: bytes | None = field(default=None, repr=False)
    digest: bytes = b""
    colour: int = 2                                     # the PNG colour type

    def same_shape(self, width: int, height: int, colour: int, palette: bytes | None) -> bool:
        return (self.image.width, self.image.height, self.colour, self.palette) == (width, height, colour, palette)


_SEND_WHOLE = "Fix: the backend must send a whole, valid PNG file."


def _chunks(png: bytes):
    if png[:8] != PNG_SIGNATURE:
        raise CaptureError("the frame is not a PNG. Fix: the backend's _capture must return PNG bytes.")
    i = 8
    while i + 8 <= len(png):
        n, kind = struct.unpack(">I4s", png[i:i + 8])
        if i + 12 + n > len(png):                    # the data or the CRC is cut (an IEND too)
            break
        data = png[i + 8:i + 8 + n]
        yield kind, data
        i += 12 + n
        if kind == b"IEND":
            return
    raise CaptureError(f"the frame's PNG is cut short. {_SEND_WHOLE}")


def _swar_add(a: int, b: int, high: int, low: int) -> int:
    """Byte-wise addition modulo 256 of two little-endian rows held as integers (no carry between bytes)."""
    return ((a & low) + (b & low)) ^ ((a ^ b) & high)


def decode(png: bytes, previous: Decoded | None = None) -> Decoded:
    """The PNG's pixels (8-bit grey, grey+alpha, RGB, RGBA or palette; not interlaced). With `previous` (the frame
    before, of the same width, height, colour type and palette), a row whose filtered bytes and whose row above are
    unchanged is taken from it. Anything malformed is a CaptureError with the fix."""
    try:
        return _decode(png, previous)
    except CaptureError:
        raise
    except (struct.error, ValueError, IndexError, OverflowError, MemoryError) as e:
        raise CaptureError(f"the frame's PNG cannot be read ({type(e).__name__}: {e}). {_SEND_WHOLE}") from None


def _decode(png: bytes, previous: Decoded | None) -> Decoded:
    if not isinstance(png, (bytes, bytearray)):
        raise CaptureError(f"the frame is {type(png).__name__}, not PNG bytes. {_SEND_WHOLE}")
    digest = hashlib.blake2b(png, digest_size=16).digest()
    if previous is not None and previous.digest == digest:
        return previous
    header = palette = None
    idat: list[bytes] = []
    for kind, data in _chunks(png):
        if kind == b"IHDR":
            if len(data) != 13 or header is not None:
                raise CaptureError(f"the frame's PNG header is malformed ({len(data)} bytes, not 13). {_SEND_WHOLE}")
            header = struct.unpack(">IIBBBBB", data)
        elif kind == b"PLTE":
            palette = bytes(data)
        elif kind == b"IDAT":
            idat.append(data)
    if header is None:
        raise CaptureError(f"the frame's PNG has no header. {_SEND_WHOLE}")
    width, height, depth, colour, _, _, interlace = header
    if not (1 <= width <= MAX_SIDE and 1 <= height <= MAX_SIDE):
        raise CaptureError(f"the frame's PNG says {width}x{height} pixels; Scout reads 1 to {MAX_SIDE} a side. Fix: "
                           "the backend must send the screen as it is (a smaller region for a larger screen).")
    if depth != 8 or colour not in _CHANNELS or interlace or (colour == 3 and not palette):
        raise CaptureError(f"the frame is a PNG of bit depth {depth}, colour type {colour}"
                           f"{', interlaced' if interlace else ''}, which Scout does not read. Fix: the backend "
                           "must send 8-bit RGB or RGBA (grey or a palette also work), not interlaced.")
    bpp = _CHANNELS[colour]
    stride = width * bpp
    expected = height * (stride + 1)
    if expected > MAX_DECODED:
        raise CaptureError(f"the frame's PNG would decode to {expected} bytes, more than Scout reads "
                           f"({MAX_DECODED}). Fix: the backend must send a smaller region of the screen.")
    try:
        inflater = zlib.decompressobj()
        raw = inflater.decompress(b"".join(idat), expected + 1)
    except zlib.error as e:
        raise CaptureError(f"the frame's PNG data is damaged ({e}). {_SEND_WHOLE}") from None
    if len(raw) > expected or inflater.unconsumed_tail:
        raise CaptureError(f"the frame's PNG holds more data than its header says. {_SEND_WHOLE}")
    if not inflater.eof:
        raise CaptureError(f"the frame's PNG data stops before its compressed stream ends. {_SEND_WHOLE}")
    if len(raw) < expected:
        raise CaptureError(f"the frame's PNG holds fewer rows than its header says. {_SEND_WHOLE}")
    filtered = tuple(raw[y * (stride + 1):(y + 1) * (stride + 1)] for y in range(height))
    same_shape = previous is not None and previous.same_shape(width, height, colour, palette)
    high = int.from_bytes(b"\x80" * stride, "little")
    low = int.from_bytes(b"\x7f" * stride, "little")
    full = (1 << (8 * stride)) - 1
    rows: list[bytes] = []
    prior = bytes(stride)
    prior_same = True                    # the row above is the same as in `previous`
    for y in range(height):
        f = filtered[y]
        if same_shape and prior_same and f == previous.filtered[y]:
            row = previous.stored[y]
        else:
            row = _unfilter(f[0], f[1:], prior, bpp, stride, high, low, full)
        prior_same = same_shape and row == previous.stored[y]
        rows.append(row)
        prior = row
    stored = tuple(rows)
    if colour == 3:
        colours = [palette[i * 3:i * 3 + 3].ljust(3, b"\0") for i in range(256)]
        pixels = tuple(previous.image.rows[y] if same_shape and stored[y] == previous.stored[y]
                       else b"".join(colours[i] for i in r) for y, r in enumerate(stored))
        return Decoded(Image(width, height, 3, pixels), filtered, stored, palette, digest, colour)
    return Decoded(Image(width, height, bpp, stored), filtered, stored, palette, digest, colour)


def _unfilter(kind: int, f: bytes, prior: bytes, bpp: int, stride: int, high: int, low: int, full: int) -> bytes:
    if kind == 0:
        return bytes(f)
    if kind == 2:                                   # Up
        s = _swar_add(int.from_bytes(f, "little"), int.from_bytes(prior, "little"), high, low)
        return s.to_bytes(stride, "little")
    if kind == 1:                                   # Sub: a prefix sum per channel, in log steps
        s = int.from_bytes(f, "little")
        k = bpp
        while k < stride:
            s = _swar_add(s, (s << (8 * k)) & full, high, low)
            k *= 2
        return s.to_bytes(stride, "little")
    out = bytearray(f)
    if kind == 3:                                   # Average
        for i in range(stride):
            left = out[i - bpp] if i >= bpp else 0
            out[i] = (out[i] + ((left + prior[i]) >> 1)) & 0xFF
        return bytes(out)
    if kind == 4:                                   # Paeth
        for i in range(bpp):
            out[i] = (out[i] + prior[i]) & 0xFF
        for i in range(bpp, stride):
            a, b, cc = out[i - bpp], prior[i], prior[i - bpp]
            pa, pb, pc = abs(b - cc), abs(a - cc), abs(a + b - 2 * cc)
            out[i] = (out[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else cc)) & 0xFF
        return bytes(out)
    raise CaptureError(f"the frame's PNG uses filter type {kind}, which PNG does not define. Fix: the backend must "
                       "send a valid PNG.")


def encode(img: Image, level: int = 6) -> bytes:
    """A lossless PNG of the image, every row with the Sub filter (it suits screens: long runs of one colour)."""
    colour = {1: 0, 2: 4, 3: 2, 4: 6}[img.channels]
    ch = img.channels
    stride = img.width * ch
    high = int.from_bytes(b"\x80" * stride, "little")
    low = int.from_bytes(b"\x7f" * stride, "little")
    parts = []
    for r in img.rows:
        v = int.from_bytes(r, "little")
        shifted = (v << (8 * ch)) & ((1 << (8 * stride)) - 1)
        # r - left, byte-wise modulo 256: r + (256 - left) = r + ~left + 1 per byte
        neg = _swar_add(~shifted & ((1 << (8 * stride)) - 1), int.from_bytes(b"\x01" * stride, "little"), high, low)
        parts.append(b"\x01" + _swar_add(v, neg, high, low).to_bytes(stride, "little"))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", img.width, img.height, 8, colour, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(parts), level)) + chunk(b"IEND", b""))


def diff_score(a: tuple[float, ...] | None, b: tuple[float, ...]) -> float:
    """Freefall's score: the mean absolute difference of two thumbnails, 0–255; 255 with nothing before or a
    thumbnail of another shape. Reported, never decisive (see `tile_change`)."""
    if a is None or len(a) != len(b) or not b:
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(b)


def tile_change(a: tuple[float, ...] | None, b: tuple[float, ...]) -> float:
    """The tile diff: the largest change of one cell's mean in one colour channel, 0–255 (255 with nothing
    before). Freefall decides by the mean over the whole frame and keeps a frame every 2 s anyway (its heartbeat);
    Scout's turn loop has no heartbeat, so a small change (a ticked box, a toast, a button turning green) must count
    on its own: by the cell, and by the channel (a hue that changes at the same brightness counts too)."""
    if a is None or len(a) != len(b) or not b:
        return 255.0
    return max(abs(x - y) for x, y in zip(a, b))


def diff_box(a: Image, b: Image) -> tuple[int, int, int, int] | None:
    """The smallest rectangle (x, y, w, h) holding every pixel that differs between two images of one shape; None
    when none does. Rows are compared whole first (equal rows cost a comparison)."""
    ch = a.channels
    x0 = y0 = None
    x1 = y1 = -1
    for y, (ra, rb) in enumerate(zip(a.rows, b.rows)):
        if ra is rb or ra == rb:
            continue
        d = int.from_bytes(ra, "little") ^ int.from_bytes(rb, "little")
        lo = ((d & -d).bit_length() - 1) // 8 // ch
        hi = (d.bit_length() - 1) // 8 // ch
        x0 = lo if x0 is None else min(x0, lo)
        x1 = max(x1, hi)
        y0 = y if y0 is None else y0
        y1 = y
    if x0 is None or y0 is None:
        return None
    return x0, y0, x1 - x0 + 1, y1 - y0 + 1


def caret_only(box: tuple[int, int, int, int] | None) -> bool:
    """A change that is only a thin upright bar: a text caret blinking (CARET_MAX_WIDTH, CARET_HEIGHT)."""
    return box is not None and box[2] <= CARET_MAX_WIDTH and CARET_HEIGHT[0] <= box[3] <= CARET_HEIGHT[1]


# ======================================================================================================== frames
def _comparable(a: "Grab", b: "Grab") -> bool:
    """Two grabs whose pixels can be compared: both decoded, the same size, channels and capture mapping."""
    return (a.decoded is not None and b.decoded is not None and a.size == b.size
            and a.decoded.image.channels == b.decoded.image.channels
            and (a.frame.region, a.frame.scale) == (b.frame.region, b.frame.scale))


def _small_change(a: "Grab", b: "Grab") -> bool:
    """`a` and `b` differ, within one area at most BLINK_MAX, on the same capture mapping."""
    if not _comparable(a, b):
        return False
    box = diff_box(a.decoded.image, b.decoded.image)
    return box is not None and box[2] <= BLINK_MAX[0] and box[3] <= BLINK_MAX[1]


@dataclass(frozen=True)
class Grab:
    """One capture: the backend's frame, decoded, its thumbnail and when it was taken (the clock's time). A light
    grab (`light`, what the ring keeps) has the frame's PNG and its digest only: no decoded pixels, no thumbnail."""
    frame: Frame = field(repr=False)
    decoded: Decoded | None = field(repr=False)
    thumb: tuple[float, ...] = field(repr=False)
    t: float = 0.0
    bands: tuple[tuple[float, ...], ...] = field(default=(), repr=False)
    digest: bytes = field(default=b"", repr=False)

    def __post_init__(self) -> None:
        if not self.digest and self.decoded is not None:
            object.__setattr__(self, "digest", self.decoded.digest)

    @property
    def size(self) -> tuple[int, int]:
        return self.frame.width, self.frame.height

    def light(self) -> "Grab":
        return self if self.decoded is None else replace(self, decoded=None, thumb=(), bands=())


@dataclass(frozen=True)
class Shot:
    """A frame for the model. `png` and `mapping` are what the model sees (full resolution, or scaled down by
    SCOUT_COMPUTER_FRAME); `source` the full-resolution capture behind it (what `inspect` crops). `changed` False:
    the screen is as it was when the frame before was sent (this is that frame). `settled` False: it was still
    changing when `settle_ms` ran out. `seq` counts the frames kept in the ring."""
    png: bytes = field(repr=False)
    width: int
    height: int
    mapping: ev.Mapping
    source: Grab = field(repr=False)
    changed: bool = True
    settled: bool = True
    score: float = 255.0
    seq: int = 0

    @property
    def scaled(self) -> bool:
        return (self.width, self.height) != self.source.size

    @property
    def capture(self) -> ev.Mapping:
        """The backend capture's mapping (its full-resolution pixels ↔ the screen): what the element table's
        rectangles are in."""
        return self.source.frame.mapping

    def light(self) -> "Shot":
        """This frame as the ring keeps it: the PNG and what describes it, without the decoded pixels."""
        return replace(self, source=self.source.light())

    def display_rect(self, rect: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
        """A rectangle of the element table (the backend's full-resolution pixels) as it shows on this frame."""
        sw, sh = self.source.size
        fx, fy = self.width / sw, self.height / sh
        x, y, w, h = rect
        return round(x * fx), round(y * fy), max(1, round(w * fx)) if w > 0 else 0, max(1, round(h * fy)) if h > 0 else 0

    def listing(self, table: list[Element]) -> list[tuple[Element, tuple[int, int, int, int]]]:
        """The element table for the model's listing: each element as the backend reports it (unchanged: what the
        parser, the gate and the executor use) with its rectangle on this frame (what the model reads)."""
        return [(e, self.display_rect(e.rect)) for e in table]


@dataclass(frozen=True)
class Crop:
    """What `inspect` returns: a PNG of the region at full resolution (zoomed by `zoom`), the region in the frame's
    pixels and in the full-resolution capture's, and the crop's own mapping (crop pixels ↔ the screen)."""
    png: bytes = field(repr=False)
    width: int
    height: int
    zoom: int
    frame_rect: tuple[int, int, int, int]
    source_rect: tuple[int, int, int, int]
    mapping: ev.Mapping
    capture: ev.Mapping                 # the backend capture's mapping: a click found on the crop is judged there


class FrameRing:
    """The last few frames sent, in memory only (Freefall's ring; Scout's loop is synchronous, so readers do not
    wait on it): each as its PNG and what describes it (`Shot.light`), never its decoded pixels; the capturer keeps
    those for the last grab and the last frame sent only. Thread-safe."""

    def __init__(self, size: int = 8):
        self._frames: deque[Shot] = deque(maxlen=size)
        self._lock = threading.Lock()
        self._seq = 0
        self.changes = 0

    def push(self, shot: Shot) -> Shot:
        with self._lock:
            self._seq += 1
            shot = replace(shot, seq=self._seq)
            self._frames.append(shot.light())
            if shot.changed:
                self.changes += 1
            return shot

    def latest(self, n: int = 1) -> list[Shot]:
        with self._lock:
            return list(self._frames)[-n:] if n > 0 else []

    def newest(self) -> Shot | None:
        with self._lock:
            return self._frames[-1] if self._frames else None

    def sent(self) -> Shot | None:
        """The newest frame that was sent as a change (what the model last saw)."""
        with self._lock:
            return next((s for s in reversed(self._frames) if s.changed), None)

    @property
    def seq(self) -> int:
        return self._seq

    def __len__(self) -> int:
        with self._lock:
            return len(self._frames)


# What to do when a backend cannot capture, by the seam's error code (scout/computer/backend.py CODES).
FIXES: dict[str, str] = {
    "timeout": "the desktop did not answer in time: check that it is running and not overloaded, then try again",
    "unsupported": "this backend cannot capture the screen here (no display, or a compositor that refuses screen "
                   "capture, as Wayland without its portal): use a backend that can, or grant screen capture",
    "refused": "the desktop refused the capture: grant Scout screen capture (macOS: Screen Recording in System "
               "Settings; Wayland: the screenshot portal)",
    "gone": "the desktop is gone: start it again (the task's desktop ends with the task)",
    "failed": "check the desktop helper and its display, then try again",
}


class Capturer:
    """Captures through a Backend, decides whether the screen changed and settled, keeps the ring, and crops for
    `inspect`. `clock` and `sleep` are injectable (tests); `timeout` is the seam's per-capture limit."""

    def __init__(self, backend: Backend, settings: CaptureSettings | None = None, *,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 timeout: float = 10.0):
        self.backend = backend
        self.settings = settings or CaptureSettings.from_env()
        self.clock, self.sleep, self.timeout = clock, sleep, timeout
        self.ring = FrameRing(self.settings.ring)
        self._last: Grab | None = None       # the newest grab (what the next is decoded against)
        self.sent: Shot | None = None        # the last frame sent to the model (kept here, not only in the ring)

    # -- one capture
    def grab(self) -> Grab:
        r = self.backend.capture(self.timeout)
        if not r.ok:
            fix = FIXES.get(r.code, FIXES["failed"])
            raise CaptureError(f"{self.backend.name} could not capture the screen: {r.error}. Fix: {fix}.")
        frame: Frame = r.value
        decoded = decode(frame.png, self._last.decoded if self._last else None)
        img = decoded.image
        if (img.width, img.height) != (frame.width, frame.height):
            raise CaptureError(f"{self.backend.name} reported a {frame.width}x{frame.height} frame whose PNG is "
                               f"{img.width}x{img.height}. Fix: the backend's Frame must give the PNG's own size.")
        last = self._last
        if last is not None and decoded is last.decoded:
            bands = last.bands
        else:
            bands = img.bands(None, last.decoded.image if last else None, last.bands if last else None)
        g = Grab(frame, decoded, tuple(v for b in bands for v in b), self.clock(), bands)
        self._last = g
        return g

    def changed(self, a: Grab | None, b: Grab, *, settling: bool = False) -> tuple[bool, float]:
        """Whether `b` differs from `a` by the change test, and the score. A blinking text caret (`caret_only`) is
        no change while `settling`; against the frame sent every change counts (a typed "I" is a change)."""
        if a is None:
            return True, 255.0
        if (a.frame.region, a.frame.scale) != (b.frame.region, b.frame.scale):
            return True, 255.0                         # the same pixels mapped elsewhere: the mapping changed
        if a.digest == b.digest:
            return False, 0.0
        if a.decoded is None or b.decoded is None:
            return True, 255.0                         # nothing to compare: a change (never the ring's frames)
        if a.size != b.size or a.decoded.image.channels != b.decoded.image.channels:
            return True, 255.0
        score = diff_score(a.thumb, b.thumb)
        if tile_change(a.thumb, b.thumb) < self.settings.threshold:
            return False, score
        return not (settling and caret_only(diff_box(a.decoded.image, b.decoded.image))), score

    def settle(self) -> tuple[Grab, bool]:
        """Capture until the screen has been quiet for `quiet_ms`, or `settle_ms` ran out: (newest, settled). A
        small area that goes back to the picture before (a blinking block cursor: A, B, A, B) does not start the
        quiet period again."""
        s = self.settings
        start = self.clock()
        g = anchor = self.grab()                     # the frame that began the quiet period
        before_anchor: Grab | None = None            # the anchor before it, when the two differ in a small area
        polls = 0
        most = s.settle_ms // s.poll_ms + 1          # however the clock behaves, the wait ends
        while True:
            if (g.t - anchor.t) * 1000 >= s.quiet_ms - _MS_EPS:
                return g, True
            if (self.clock() - start) * 1000 >= s.settle_ms - _MS_EPS or polls >= most:
                return g, False
            polls += 1
            self.sleep(s.poll_ms / 1000)
            g = self.grab()
            if self.changed(anchor, g, settling=True)[0] and not self._blinks(anchor, g, before_anchor):
                before_anchor = anchor if _small_change(anchor, g) else None
                anchor = g

    @staticmethod
    def _blinks(anchor: Grab, g: Grab, before_anchor: Grab | None) -> bool:
        """`g` shows the same pixels as the picture before `anchor` (decoded: never the PNG's bytes, which a
        backend may write differently each time), with the same capture mapping, and `g` and `anchor` differ in a
        small area only: a blinking cursor."""
        if before_anchor is None or before_anchor.decoded is None or not _small_change(anchor, g):
            return False
        if not _comparable(before_anchor, g):
            return False
        return diff_box(before_anchor.decoded.image, g.decoded.image) is None

    # -- a frame for the model
    def frame(self, *, force: bool = False, fresh: bool = False) -> Shot:
        """The settled screen as a frame for the model; `changed` False (and the frame sent before) when it is as
        it was then. `force` sends it even so. `fresh` uses current pixels for masking even on a quiet frame."""
        g, settled = self.settle()
        before = self.sent
        changed, score = self.changed(before.source if before else None, g)
        if before is not None and not changed and not force:
            # Masking needs the pixels that belong to the current table even below the change threshold.
            current = self._shot(g, settled, score) if fresh and g.digest != before.source.digest else before
            return self.ring.push(replace(current, changed=False, settled=settled, score=score))
        self.sent = self.ring.push(self._shot(g, settled, score))
        return self.sent

    def look(self) -> Shot:
        """The settled screen as a frame, for Scout's own use (C8 finds a described target on it): not pushed to
        the ring and not counted as sent, so the next `frame()` still compares with what the model saw."""
        g, settled = self.settle()
        return self._shot(g, settled, 255.0)

    def _shot(self, g: Grab, settled: bool, score: float) -> Shot:
        frame, img = g.frame, g.decoded.image
        region = frame.region or (0.0, 0.0, float(frame.width), float(frame.height))
        w, h = fit_width(img.width, img.height, self.settings.max_width)
        if (w, h) == (img.width, img.height):
            png = frame.png                                  # the backend's own PNG, untouched
        else:
            png = encode(img.shrink(w, h))
        return Shot(png, w, h, ev.Mapping(w, h, region, frame.scale), g, True, settled, score)

    # -- inspect
    def inspect(self, rect: c.Rect, shot: Shot | None = None) -> Crop:
        """The region (in the model's convention, on the last frame sent or `shot`) cropped from the
        full-resolution capture behind it, zoomed when small, with its own mapping."""
        shot = shot or self.sent
        if shot is None:
            raise Refused("inspect needs a frame first: nothing has been captured for the model yet")
        try:
            fx, fy, fw, fh = shot.mapping.shot_rect(rect)
        except ev.PlanError as e:
            raise Refused(f"inspect {rect.text()}: {e}") from None
        if shot.source.decoded is None:
            raise Refused("inspect: that frame is no longer kept at full resolution; inspect the last frame sent")
        src = shot.source.decoded.image
        sx_f, sy_f = src.width / shot.width, src.height / shot.height
        x0, y0 = math.floor(fx * sx_f + _EPS), math.floor(fy * sy_f + _EPS)
        x1 = min(src.width, max(x0 + 1, math.ceil((fx + fw) * sx_f - _EPS)))
        y1 = min(src.height, max(y0 + 1, math.ceil((fy + fh) * sy_f - _EPS)))
        cw, ch = x1 - x0, y1 - y0
        if cw <= 0 or ch <= 0:
            raise Refused(f"inspect {rect.text()}: the region is empty once clipped to the frame")
        s = self.settings
        zoom = max(1, min(s.inspect_zoom, s.inspect_edge // max(cw, ch)))
        crop = src.crop(x0, y0, cw, ch).zoom(zoom)
        rx, ry, rw, rh = shot.source.frame.region or (0.0, 0.0, float(src.width), float(src.height))
        ux, uy = rw / src.width, rh / src.height            # event units per full-resolution pixel
        mapping = ev.Mapping(crop.width, crop.height, (rx + x0 * ux, ry + y0 * uy, cw * ux, ch * uy),
                             shot.source.frame.scale)
        return Crop(encode(crop), crop.width, crop.height, zoom, (fx, fy, fw, fh), (x0, y0, cw, ch), mapping,
                    shot.capture)


def fit_width(width: int, height: int, max_width: int | None) -> tuple[int, int]:
    """The frame's size under the setting: unchanged for full or a frame already narrow enough, else max_width
    wide with the aspect kept (Freefall's fit_size, by width; never scaled up)."""
    if max_width is None or width <= max_width:
        return width, height
    return max_width, max(1, round(height * max_width / width))
