#!/usr/bin/env python3
"""Stand-in for `podman` on the "VM" in tests of the disposable desktop (D1).

State lives in $FAKE_PODMAN_DIR: `image` (exists = the image is built; its text is the image's
`scout.desktop.hash` label), `containers/<name>/` (a running container; `run.json` keeps the argv it was started
with, `actions.jsonl` what was done in it, `Downloads/` its downloads). Screenshots are real PNGs whose bytes
change after every action.

V2 C4: `image inspect --format …` prints the label; `build --label scout.desktop.hash=H -t NAME DIR` checks DIR
holds the Containerfile and every file it COPYs, then writes H into `image` and one line into `builds.log`
($FAKE_PODMAN_BUILD_FAIL: the build prints that text on stderr and fails); `exec -i <container> desk-helper` runs
tests/fake_desk_helper.py (the real helper on a fake screen and bus) in the container.
"""
import json
import os
import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(os.environ["FAKE_PODMAN_DIR"])
CONTAINERS = ROOT / "containers"
args = sys.argv[1:]


def png(w: int, h: int, note: str) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"".join(b"\0" + b"\xff" * (w * 3) for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"note\0" + note.encode()) + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b""))


def name_filter() -> str | None:
    for i, a in enumerate(args):
        if a == "--filter" and args[i + 1].startswith("name="):
            return args[i + 1][5:].strip("^$")
    return None


cmd = args[0]
if cmd == "image" and args[1:2] == ["inspect"]:
    if not (ROOT / "image").exists():
        print(f"Error: {args[-1]}: image not known", file=sys.stderr)
        sys.exit(125)
    print((ROOT / "image").read_text().strip() or "<no value>")
    sys.exit(0)
if cmd == "image":
    sys.exit(0 if (ROOT / "image").exists() else 1)
if cmd == "build":
    import re
    label = args[args.index("--label") + 1]
    folder = Path(args[-1])
    with (ROOT / "builds.log").open("a") as log:
        log.write(json.dumps(args[:-1] + [sorted(p.name for p in folder.iterdir())]) + "\n")
    if os.environ.get("FAKE_PODMAN_BUILD_FAIL"):
        print("STEP 2/6: RUN apt-get update", file=sys.stderr)
        print(os.environ["FAKE_PODMAN_BUILD_FAIL"], file=sys.stderr)
        sys.exit(1)
    spec = (folder / "Containerfile").read_text()
    for name in re.findall(r"^COPY\s+(\S+)", spec, re.M):
        if not (folder / name).is_file():
            print(f"Error: COPY {name}: no such file or directory", file=sys.stderr)
            sys.exit(1)
    (ROOT / "image").write_text(label.split("=", 1)[1])
    print("COMMIT scout-desktop")
    sys.exit(0)
if cmd == "ps":
    names = sorted(p.name for p in CONTAINERS.iterdir()) if CONTAINERS.exists() else []
    want = name_filter()
    names = [n for n in names if want is None or n == want]
    print("\n".join(names if "--format" in args else [f"id-{n}" for n in names]))
    sys.exit(0)
if cmd == "run":
    name = args[args.index("--name") + 1]
    d = CONTAINERS / name
    (d / "Downloads").mkdir(parents=True)
    (d / "run.json").write_text(json.dumps(args))
    print(f"id-{name}")
    sys.exit(0)
if cmd == "rm":
    import shutil
    shutil.rmtree(CONTAINERS / args[-1], ignore_errors=True)
    sys.exit(0)
if cmd == "exec":
    i = 1
    while args[i] in ("-i", "-d", "-t"):
        i += 1
    d = CONTAINERS / args[i]
    if not d.is_dir():
        print(f"Error: no container with name or ID {args[i]!r} found", file=sys.stderr)
        sys.exit(125)
    rest = args[i + 1:]
    if rest == ["desk-helper"]:
        helper = Path(__file__).resolve().parent / "fake_desk_helper.py"
        os.execv(sys.executable, [sys.executable, str(helper)])
    log = d / "actions.jsonl"
    done = len(log.read_text().splitlines()) if log.exists() else 0
    if rest[:2] == ["xdotool", "search"]:
        print("4194307")
    elif rest[0] == "import":
        run = json.loads((d / "run.json").read_text())
        geometry = next(a.split("=", 1)[1] for a in run if a.startswith("SCOUT_GEOMETRY="))
        w, h = (int(v) for v in geometry.split("x"))
        sys.stdout.buffer.write(png(w, h, f"after {done} actions"))
    elif rest[0] == "xdotool":
        with log.open("a") as f:
            f.write(json.dumps(rest) + "\n")
    elif rest[0] == "find":
        if rest[1] != "/home/desk/Downloads":
            print(f"find: '{rest[1]}': No such file or directory", file=sys.stderr)
            sys.exit(1)
        for p in sorted((d / "Downloads").iterdir()):
            print(f"{p.name}\t{p.stat().st_size}")
    elif rest[0] == "cat":
        sys.stdout.buffer.write((d / "Downloads" / Path(rest[-1]).name).read_bytes())
    else:
        print(f"fake podman: unknown exec {rest}", file=sys.stderr)
        sys.exit(2)
    sys.exit(0)
print(f"fake podman: unknown command {args}", file=sys.stderr)
sys.exit(2)
