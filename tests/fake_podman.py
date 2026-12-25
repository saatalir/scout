#!/usr/bin/env python3
"""Stand-in for `podman` on the "VM" in tests of the disposable desktop (D1).

State lives in $FAKE_PODMAN_DIR: `image` (exists = the scout-desktop image is built; its text is the image's
`scout.desktop.hash` label; another tag T is `image.T`), `containers/<name>/` (a running container; `run.json` keeps the argv it was started
with, `actions.jsonl` what was done in it, `Downloads/` its downloads). Screenshots are real PNGs whose bytes
change after every action.

V2 C4: `image inspect --format …` prints the label; `build --label scout.desktop.hash=H -t NAME DIR` checks DIR
holds the Containerfile and every file it COPYs, then writes H into `image` and one line into `builds.log`
($FAKE_PODMAN_BUILD_FAIL: the build prints that text on stderr and fails); `exec -i <container> desk-helper` runs
tests/fake_desk_helper.py (the real helper on a fake screen and bus) in the container.

V2 N2, the VPN container: `secret ls --format {{.Name}}` lists `secrets/` (each file holds a fake value, never read
by Scout), `secret create NAME -` writes stdin there; `image exists REF` / `pull REF` for any other image than the
desktop's use `pulled.txt` ($FAKE_PODMAN_PULL_FAIL: the pull prints that and fails); `container inspect --format …
NAME` prints `<status>|<label>` (status: the container's `status` file, default running; label: its `--label`);
`healthcheck run NAME` and `logs --tail N NAME` follow $FAKE_VPN_SAYS: ok (healthy; the log says the tunnel is up),
auth (AUTH_FAILED), region (the region is not valid; the container exits), notun (`run` fails on /dev/net/tun),
slow (never up), noip (healthy, no public-address line yet), nohealth (no health check defined; the log decides), late (healthy from the 3rd check on).
Every log names a fake public address, which Scout must never show. `calls.log` gets one line per command.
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


def container_path(key):
    return next((p.parent for p in CONTAINERS.glob("*/cid") if p.read_text() == key), CONTAINERS / key)


cmd = args[0]
ROOT.mkdir(parents=True, exist_ok=True)
with (ROOT / "calls.log").open("a") as _log:
    _log.write(json.dumps(args) + "\n")
VPN_SAYS = os.environ.get("FAKE_VPN_SAYS", "ok")
COUNTRY = os.environ.get("FAKE_VPN_COUNTRY", "Atlantis")      # the country gluetun's public-address line names
VPN_LOGS = {
    "ok": ["[openvpn] TUN/TAP device tun0 opened", "[openvpn] Initialization Sequence Completed",
           f"[ip getter] Public IP address is 203.0.113.77 ({COUNTRY}, Somewhere)", "[healthcheck] healthy!"],
    "late": ["[openvpn] TUN/TAP device tun0 opened", "[openvpn] Initialization Sequence Completed",
             f"[ip getter] Public IP address is 203.0.113.77 ({COUNTRY}, Somewhere)"],
    "auth": [f"[ip getter] Public IP address is 203.0.113.77 ({COUNTRY})",
             "ERROR [openvpn] AUTH: Received control message: AUTH_FAILED", "INFO [openvpn] retrying in 10s"],
    "region": ['ERROR VPN settings: provider settings: server selection: filter choices: region value "Atlantis" is '
               "not valid, choices available are DE Frankfurt, UK London"],
    "slow": ["[openvpn] TCP/UDP: Preparing socket", "[openvpn] Attempting to establish TCP connection with "
             "198.51.100.9:443"],
    "noip": ["[openvpn] TUN/TAP device tun0 opened", "[openvpn] Initialization Sequence Completed",
             "[healthcheck] healthy!"],
    "nohealth": ["[openvpn] Initialization Sequence Completed",
                 f"[ip getter] Public IP address is 203.0.113.77 ({COUNTRY})"],
}
if cmd == "secret" and args[1:2] == ["ls"]:
    d = ROOT / "secrets"
    print("\n".join(sorted(p.name for p in d.iterdir())) if d.is_dir() else "")
    sys.exit(0)
if cmd == "secret" and args[1:2] == ["create"]:
    (ROOT / "secrets").mkdir(exist_ok=True)
    (ROOT / "secrets" / args[2]).write_bytes(sys.stdin.buffer.read())
    sys.exit(0)
if cmd == "image" and args[1:2] == ["exists"] and "gluetun" in args[2]:
    pulled = (ROOT / "pulled.txt").read_text().split() if (ROOT / "pulled.txt").exists() else []
    sys.exit(0 if args[2] in pulled else 1)
if cmd == "pull":
    if os.environ.get("FAKE_PODMAN_PULL_FAIL"):
        print(os.environ["FAKE_PODMAN_PULL_FAIL"], file=sys.stderr)
        sys.exit(125)
    with (ROOT / "pulled.txt").open("a") as f:
        f.write(args[-1] + "\n")
    print("Writing manifest to image destination")
    sys.exit(0)
if cmd == "container" and args[1:2] == ["inspect"]:
    d = CONTAINERS / args[-1]
    if not d.is_dir():
        print(f"Error: no such container {args[-1]}", file=sys.stderr)
        sys.exit(125)
    run = json.loads((d / "run.json").read_text())
    label = next((run[i + 1].split("=", 1)[1] for i, a in enumerate(run) if a == "--label"), "")
    status = (d / "status").read_text().strip() if (d / "status").exists() else "running"
    print(f"{status}|{label}")
    sys.exit(0)
if cmd == "healthcheck":
    d = CONTAINERS / args[-1]
    if VPN_SAYS == "nohealth":
        print(f"Error: container {args[-1]} has no defined healthcheck", file=sys.stderr)
        sys.exit(125)
    n = int((d / "checks").read_text()) + 1 if (d / "checks").exists() else 1
    (d / "checks").write_text(str(n))
    healthy = VPN_SAYS in ("ok", "noip") or (VPN_SAYS == "late" and n >= 3)
    print("healthy" if healthy else "unhealthy")
    sys.exit(0 if healthy else 1)
if cmd == "logs":
    for line in VPN_LOGS.get(VPN_SAYS, []):
        print(f"2026-12-23T10:00:00Z INFO {line}")
    sys.exit(0)
def image_file(tag: str) -> Path:
    return ROOT / ("image" if tag in ("scout-desktop", "localhost/scout-desktop") else f"image.{tag.replace('/', '_')}")


if cmd == "image" and args[1:2] == ["inspect"]:
    if not image_file(args[-1]).exists():
        print(f"Error: {args[-1]}: image not known", file=sys.stderr)
        sys.exit(125)
    print(image_file(args[-1]).read_text().strip() or "<no value>")
    sys.exit(0)
if cmd == "image":
    sys.exit(0 if image_file(args[-1]).exists() else 1)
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
    image_file(args[args.index("-t") + 1]).write_text(label.split("=", 1)[1])
    print("COMMIT " + args[args.index("-t") + 1])
    sys.exit(0)
if cmd == "ps":
    if os.environ.get("FAKE_PODMAN_PS_DELAY"):    # the inventory takes a while: two Scouts read it at once
        import time
        time.sleep(float(os.environ["FAKE_PODMAN_PS_DELAY"]))
    names = sorted(p.name for p in CONTAINERS.iterdir()) if CONTAINERS.exists() else []
    want = name_filter()
    names = [n for n in names if want is None or n == want]
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    if "{{.State}}" in fmt:                       # V2 N2: name|state, each container's `status` file (running)
        def status(n):
            f = CONTAINERS / n / "status"
            return f.read_text().strip() if f.exists() else "running"
        print("\n".join(f"{n}|{status(n)}" for n in names))
        sys.exit(0)
    if "--no-trunc" in args:
        print("\n".join((CONTAINERS / n / "cid").read_text() for n in names))
        sys.exit(0)
    print("\n".join(names if fmt else [f"id-{n}" for n in names]))
    sys.exit(0)
if cmd == "run":
    name = args[args.index("--name") + 1]
    if name.startswith("scout-vpn") and VPN_SAYS == "notun":
        print('Error: crun: error gathering device information while adding custom device "/dev/net/tun": no such '
              "file or directory: OCI runtime attempted to invoke a command that was not found", file=sys.stderr)
        sys.exit(126)
    d = CONTAINERS / name
    (d / "Downloads").mkdir(parents=True)
    (d / "run.json").write_text(json.dumps(args))
    if name.startswith("scout-vpn") and VPN_SAYS == "region":
        (d / "status").write_text("exited")
    cid = os.urandom(32).hex()
    (d / "cid").write_text(cid)
    print(cid)
    sys.exit(0)
if cmd == "rm":
    import shutil
    shutil.rmtree(container_path(args[-1]), ignore_errors=True)
    sys.exit(0)
if cmd == "exec":
    i = 1
    while args[i] in ("-i", "-d", "-t"):
        i += 1
    d = container_path(args[i])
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
