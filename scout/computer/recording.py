"""V2 C6 — masking password fields in desktop frames, and the optional recording of a desktop session.

`masked(png, rects)` paints every password field's rectangle (the element table's, in the frame's pixels) solid
black: what Scout saves and what the recording keeps never show what such a field holds. A frame whose element table
could not be read cannot be masked safely: the caller skips it.

**The recording** (`SCOUT_DESKTOP_RECORD=on`, off by default; V2.md §7 question 5): a low-rate video of the desktop
in the task folder, one frame after each turn and at most one every `MIN_GAP` seconds, written as an animated PNG
(`desktop.apng`, standard library only: no encoder to install). It is never sent to the model or to the library.
Every frame is masked first; a frame whose table could not be read is skipped and the skip is counted. Frames of
another size than the first are skipped too (an APNG keeps one size).
"""

from __future__ import annotations

import os
import struct
import time
import zlib
from pathlib import Path
from typing import Sequence

from .capture import PNG_SIGNATURE, decode, encode, Image

SETTING = "SCOUT_DESKTOP_RECORD"
MIN_GAP = 1.0                      # seconds between two recorded frames, at least
FRAME_MS = 1000                    # how long each frame shows when the recording is played
MAX_FRAMES = 3600                  # a recording keeps at most this many frames


def enabled(environ: dict | None = None) -> bool:
    """SCOUT_DESKTOP_RECORD=on (yes, 1, true too); anything else, or unset, is off (`.env` read first when `environ`
    is not given)."""
    if environ is None:
        from dotenv import load_dotenv
        from ..config import ROOT
        load_dotenv(ROOT / ".env", override=False)
    v = (environ if environ is not None else os.environ).get(SETTING, "")
    return str(v).strip().lower() in ("on", "yes", "1", "true")


def masked(png: bytes, rects: Sequence[tuple[float, float, float, float]]) -> bytes:
    """The PNG with each rectangle (frame pixels) painted black; the bytes unchanged when there is none."""
    rects = [r for r in rects if len(r) == 4 and r[2] > 0 and r[3] > 0]
    if not rects:
        return png
    img = decode(png).image
    ch = img.channels
    rows = [bytearray(r) for r in img.rows]
    black = (b"\x00" * (ch - 1) + b"\xff") if ch in (2, 4) else b"\x00" * ch
    for x, y, w, h in rects:
        x0, y0 = max(0, int(x)), max(0, int(y))
        x1, y1 = min(img.width, int(x + w + 0.999)), min(img.height, int(y + h + 0.999))
        if x1 <= x0 or y1 <= y0:
            continue
        for yy in range(y0, y1):
            rows[yy][x0 * ch:x1 * ch] = black * (x1 - x0)
    return encode(Image(img.width, img.height, ch, tuple(bytes(r) for r in rows)))


def _chunks(png: bytes):
    i = len(PNG_SIGNATURE)
    while i + 8 <= len(png):
        n, kind = struct.unpack(">I4s", png[i:i + 8])
        yield kind, png[i + 8:i + 8 + n]
        i += 12 + n


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def apng(frames: Sequence[bytes], frame_ms: int = FRAME_MS) -> bytes:
    """PNG frames of one size and colour type → one animated PNG."""
    if not frames:
        raise ValueError("an animated PNG needs at least one frame")
    ihdr = next(d for k, d in _chunks(frames[0]) if k == b"IHDR")
    w, h = struct.unpack(">II", ihdr[:8])
    out = [PNG_SIGNATURE, _chunk(b"IHDR", ihdr), _chunk(b"acTL", struct.pack(">II", len(frames), 0))]
    seq = 0
    for n, png in enumerate(frames):
        out.append(_chunk(b"fcTL", struct.pack(">IIIIIHHBB", seq, w, h, 0, 0, frame_ms, 1000, 0, 0)))
        seq += 1
        for kind, data in _chunks(png):
            if kind != b"IDAT":
                continue
            if n == 0:
                out.append(_chunk(b"IDAT", data))
            else:
                out.append(_chunk(b"fdAT", struct.pack(">I", seq) + data))
                seq += 1
    out.append(_chunk(b"IEND", b""))
    return b"".join(out)


class Recorder:
    """Keeps masked frames in the task folder's `recording/` while the desktop is open; `close()` writes
    `desktop.apng` from them and removes them. Never raises into the loop."""

    def __init__(self, folder: Path, clock=time.monotonic):
        self.folder = folder
        self.parts = folder / "recording"
        self.clock = clock
        self.last: float | None = None
        self.size: bytes | None = None
        self.kept = self.skipped = 0
        self.why_skipped: set[str] = set()

    def add(self, png: bytes, password_rects: Sequence[tuple[float, float, float, float]] | None) -> None:
        """One frame: `password_rects` are the password fields on it (frame pixels); None when the table could not be
        read (the frame is skipped: it cannot be masked safely)."""
        if password_rects is None:
            self.skipped += 1
            self.why_skipped.add("the element table could not be read, so password fields could not be masked")
            return
        now = self.clock()
        if (self.last is not None and now - self.last < MIN_GAP) or self.kept >= MAX_FRAMES:
            return
        try:
            frame = masked(png, password_rects)
            ihdr = next(d for k, d in _chunks(frame) if k == b"IHDR")
            if self.size is not None and ihdr != self.size:
                self.skipped += 1
                self.why_skipped.add("the screen changed size")
                return
            self.parts.mkdir(parents=True, exist_ok=True)
            self.kept += 1
            (self.parts / f"{self.kept:05d}.png").write_bytes(frame)
            self.size, self.last = ihdr, now
        except Exception as e:  # noqa: BLE001 - a recording never stops the task
            self.skipped += 1
            self.why_skipped.add(f"a frame could not be written ({type(e).__name__})")

    def close(self) -> dict:
        """Write the recording; what it holds and what was skipped."""
        out: dict = {"frames": self.kept, "skipped": self.skipped, "why_skipped": sorted(self.why_skipped)}
        parts = sorted(self.parts.glob("*.png")) if self.parts.is_dir() else []
        if parts:
            try:
                path = self.folder / "desktop.apng"
                path.write_bytes(apng([p.read_bytes() for p in parts]))
                out["path"] = str(path)
            except Exception as e:  # noqa: BLE001
                out["error"] = f"the recording could not be written: {type(e).__name__}: {e}"[:300]
            for p in parts:
                p.unlink(missing_ok=True)
            try:
                self.parts.rmdir()
            except OSError:
                pass
        return out
