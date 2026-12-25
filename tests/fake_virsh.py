#!/usr/bin/env python3
"""Stand-in for the hypervisor's commands in tests of V2 N13 (scout/vms.py), one script under several names:
`virsh` (domains, volumes, QEMU's guest agent), `virt-customize`, `sudo`, `cloud-localds` / `genisoimage` / `mkisofs`
/ `xorriso` (a seed is a JSON file of its files), `curl` (files from $FAKE_CURL_DIR) and `sha256sum`. A test puts the
names it wants on PATH (a missing tool is a missing link).

State lives in $FAKE_VIRSH_DIR:
- domains/<name>.json: state (running / shut off / paused), memory_kib, current_kib, vcpus, channel (the agent's
  virtio channel), disks [{target, device, source ("pool/volume" or a path), serial}], autostart;
  `shutdown_hangs` makes a clean shutdown never finish (destroy is needed).
- pools/<pool>/<volume>: the volumes. An OS disk holds the guest as JSON (the "guest"): agent, agent_enabled,
  packages, services, users {name: {uid, gid, keys}}, hostkey (a public key line), setup ("none", "done 0 <hash>"),
  setup_runs [{hash, names, authorized_keys}], home {path: text} while /home is on the OS disk, firstboot (a fresh copy
  of the base image: cloud-init runs at its first start), boots ("ok" / "hang"), files {path: base64} (put by the
  agent). A data disk holds {formatted, home, user [name, uid, gid], tailscale}.
- calls.log: one JSON line per command (argv[0] and its arguments).

The guest agent answers only while the domain runs, has its channel and the guest has qemu-guest-agent installed and
enabled (and boots). `guest-exec` runs Scout's guest scripts by the name on their first line (`# scout-guest: <name>`),
acting on the JSON above. $FAKE_SETUP_FAIL: setup.sh ends with exit 1. $FAKE_MOVE_FAIL: the copy of /home differs.
$FAKE_VIRT_CUSTOMIZE=denied: virt-customize fails unless run through sudo. $FAKE_SUDO=yes: `sudo -n` works.

`ssh_gate(host, argv)` is what tests/fake_ssh.py asks for a host named in $FAKE_VIRSH_ADDRESSES ("domain=host,…"):
the domain runs, an ssh server, strict host-key checking (the files of -o UserKnownHostsFile, a path under ~/.ssh/
standing for $FAKE_SSH_USER_KNOWN), Scout's key in the user's authorized keys; else the text OpenSSH prints.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tarfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(os.environ.get("FAKE_VIRSH_DIR", "/nonexistent-fake-virsh"))
DOMAINS = ROOT / "domains"
POOLS = ROOT / "pools"
SETUP_PACKAGES = ["xvfb", "fluxbox", "x11vnc", "novnc", "websockify", "tor", "podman", "brave-browser",
                  "openssh-server"]
SETUP_SERVICES = ["scout-xvfb", "scout-wm", "scout-vnc", "scout-novnc", "tor"]


# -- state --------------------------------------------------------------------------------------------------------

def dom_path(name: str) -> Path:
    return DOMAINS / f"{name}.json"


def load_dom(name: str) -> dict | None:
    p = dom_path(name)
    return json.loads(p.read_text()) if p.exists() else None


def save_dom(name: str, d: dict) -> None:
    DOMAINS.mkdir(parents=True, exist_ok=True)
    dom_path(name).write_text(json.dumps(d, indent=1))


def vol_file(source: str) -> Path:
    if source.startswith("/"):
        return Path(source)
    pool, _, vol = source.partition("/")
    return POOLS / pool / vol


def load_json(p: Path) -> dict:
    try:
        text = p.read_text()
    except OSError:
        return {}
    try:
        return json.loads(text) if text.strip() else {}
    except ValueError:
        return {}


def os_disk(d: dict) -> Path | None:
    disk = next((x for x in d["disks"] if x["device"] == "disk" and x.get("serial") != "scout-data"), None)
    return vol_file(disk["source"]) if disk else None


def data_disk(d: dict) -> Path | None:
    disk = next((x for x in d["disks"] if x.get("serial") == "scout-data"), None)
    return vol_file(disk["source"]) if disk else None


def guest_of(d: dict) -> tuple[Path, dict]:
    p = os_disk(d)
    return p, load_json(p) if p else {}


def die(msg: str, code: int = 1) -> None:
    print(msg, file=sys.stderr)
    sys.exit(code)


def agent_up(d: dict, g: dict) -> bool:
    return (d.get("state") == "running" and d.get("channel") and g.get("agent") and g.get("agent_enabled")
            and g.get("boots", "ok") == "ok")


# -- cloud-init at a first boot -----------------------------------------------------------------------------------

def first_boot(name: str, d: dict) -> None:
    gp, g = guest_of(d)
    if not g.get("firstboot"):
        return
    seed = next((x for x in d["disks"] if x["device"] == "cdrom" and x.get("source")), None)
    if seed is None:
        return
    import yaml
    files = load_json(vol_file(seed["source"]))
    ud = yaml.safe_load(files.get("user-data", "").split("\n", 1)[1] if files.get("user-data", "").startswith(
        "#cloud-config") else "{}") or {}
    g["firstboot"] = False
    g["seen_user_data"] = sorted(ud)
    keys = ud.get("ssh_keys") or {}
    if keys.get("ed25519_public"):
        g["hostkey"] = " ".join(keys["ed25519_public"].split()[:2])
    dp = data_disk(d)
    data = load_json(dp) if dp else {}
    users = g.setdefault("users", {})
    if data.get("formatted") and data.get("user"):              # bootcmd: the data disk's user, with its uid
        u, uid, gid = data["user"]
        users[u] = {"uid": uid, "gid": gid, "keys": []}
        g["home_on_data"] = True
        g.pop("home", None)
    for u in ud.get("users") or []:
        entry = users.setdefault(u["name"], {"uid": 1000, "gid": 1000, "keys": []})
        entry["keys"] = sorted(set(entry["keys"]) | set(u.get("ssh_authorized_keys") or []))
    g["packages"] = sorted(set(g.get("packages") or []) | set(ud.get("packages") or []))
    if "qemu-guest-agent" in g["packages"]:
        g["agent"] = g["agent_enabled"] = True
    if data.get("tailscale"):
        g["tailscale"] = data["tailscale"]
    g["cloud_init"] = os.environ.get("FAKE_CLOUD_INIT", "done")
    gp.write_text(json.dumps(g, indent=1))


# -- virsh ------------------------------------------------------------------------------------------------------

def dom_xml(name: str, d: dict) -> str:
    disks = ""
    for x in d["disks"]:
        src = x.get("source", "")
        if not src:
            s = ""
        elif src.startswith("/"):
            s = f"<source file='{src}'/>"
        else:
            pool, _, vol = src.partition("/")
            s = f"<source pool='{pool}' volume='{vol}'/>"
        serial = f"<serial>{x['serial']}</serial>" if x.get("serial") else ""
        disks += f"<disk type='file' device='{x['device']}'>{s}<target dev='{x['target']}'/>{serial}</disk>"
    chan = "<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel>" if d.get(
        "channel") else ""
    return (f"<domain type='kvm'><name>{name}</name><memory unit='KiB'>{d['memory_kib']}</memory>"
            f"<currentMemory unit='KiB'>{d['current_kib']}</currentMemory><vcpu>{d['vcpus']}</vcpu>"
            f"<devices>{disks}{chan}</devices></domain>")


def parse_xml(text: str) -> tuple[str, dict]:
    root = ET.fromstring(text)
    disks = []
    for x in root.findall("./devices/disk"):
        src = x.find("source")
        source = ""
        if src is not None:
            source = src.get("file") or (f"{src.get('pool')}/{src.get('volume')}" if src.get("volume") else "")
        serial = x.find("serial")
        disks.append({"target": x.find("target").get("dev"), "device": x.get("device", "disk"), "source": source,
                      "serial": (serial.text or "") if serial is not None else ""})
    chan = any(c.find("target").get("name") == "org.qemu.guest_agent.0" for c in root.findall("./devices/channel"))
    mem = int(root.find("memory").text)
    cur = root.find("currentMemory")
    return root.find("name").text, {"state": "shut off", "memory_kib": mem,
                                    "current_kib": int(cur.text) if cur is not None else mem,
                                    "vcpus": int(root.find("vcpu").text), "channel": chan, "disks": disks,
                                    "autostart": False}


def opt(args: list[str], name: str) -> str | None:
    return args[args.index(name) + 1] if name in args else None


def positional(args: list[str]) -> list[str]:
    out, skip = [], False
    valued = {"--pool", "--format", "--timeout", "--driver", "--subdriver", "--targetbus", "--serial", "--file"}
    for a in args:
        if skip:
            skip = False
            continue
        if a in valued:
            skip = True
            continue
        if a.startswith("--"):
            continue
        out.append(a)
    return out


def virsh(args: list[str]) -> None:
    if args[:1] == ["-c"]:
        args = args[2:]
    cmd, rest = args[0], args[1:]
    if cmd == os.getenv("FAKE_FAIL_ONCE") and not (ROOT / "failed").exists():
        (ROOT / "failed").touch()
        die("injected failure")
    pos = positional(rest)
    if cmd == "list":
        print("\n".join(sorted(p.stem for p in DOMAINS.glob("*.json"))) if DOMAINS.exists() else "")
        return
    if cmd == "qemu-agent-command":
        return agent(pos[0], json.loads(pos[1]))
    if cmd.startswith("vol-"):
        return volume(cmd, rest, pos)
    if cmd == "define":
        name, d = parse_xml(Path(opt(rest, "--file") or pos[0]).read_text())
        old = load_dom(name)
        if old:
            d["state"] = old["state"]
        save_dom(name, d)
        print(f"Domain '{name}' defined")
        return
    name = pos[0]
    d = load_dom(name)
    if d is None:
        die(f"error: failed to get domain '{name}'")
    if cmd == "domstate":
        print(d["state"])
    elif cmd == "dumpxml":
        print(dom_xml(name, d if "--inactive" in rest else dict(d, disks=d.get("live_disks", d["disks"]))))
    elif cmd == "start":
        if d["state"] == "running":
            die("error: Domain is already active")
        for x in d["disks"]:                  # live, 2026-12-24: a pool/volume disk of a new domain stayed root's
            if x.get("source") and not x["source"].startswith("/"):
                die(f"error: Failed to start domain '{name}'\nerror: internal error: qemu unexpectedly closed the "
                    f"monitor: Could not open '{x['source']}': Permission denied")
        d["state"] = "running"
        save_dom(name, d)
        first_boot(name, d)
    elif cmd == "resume":
        d["state"] = "running"
        save_dom(name, d)
    elif cmd == "shutdown":
        if not d.get("shutdown_hangs"):
            d["state"] = "shut off"
            save_dom(name, d)
    elif cmd == "destroy":
        d["state"] = "shut off"
        save_dom(name, d)
    elif cmd in ("setmaxmem", "setmem"):
        if d["state"] == "running" and "--config" not in rest:
            die("error: cannot change a running domain's memory here")
        d["memory_kib" if cmd == "setmaxmem" else "current_kib"] = int(pos[1])
        save_dom(name, d)
    elif cmd == "setvcpus":
        d["vcpus"] = int(pos[1])
        save_dom(name, d)
    elif cmd == "undefine":
        dom_path(name).unlink()
    elif cmd == "autostart":
        d["autostart"] = True
        save_dom(name, d)
    elif cmd == "attach-disk":
        src, target = pos[1], pos[2]
        d["disks"].append({"target": target, "device": "disk", "source": src, "serial": opt(rest, "--serial") or ""})
        save_dom(name, d)
    elif cmd == "attach-device":
        if "guest_agent" in Path(opt(rest, "--file")).read_text():
            d["channel"] = True
        save_dom(name, d)
    elif cmd == "change-media":
        for x in d["disks"]:
            if x["target"] == pos[1]:
                x["source"] = ""
        save_dom(name, d)
    else:
        die(f"fake virsh: unknown command {cmd}", 2)


def volume(cmd: str, rest: list[str], pos: list[str]) -> None:
    pool = opt(rest, "--pool") or (pos[0] if cmd == "vol-create-as" else "default")
    folder = POOLS / pool
    folder.mkdir(parents=True, exist_ok=True)
    if cmd == "vol-list":
        if "--name" in rest:                                  # virsh 12 has none (only list and pool-list do)
            die("error: command 'vol-list' doesn't support option --name")
        print(" Name   Path\n" + "-" * 30)
        for v in sorted(folder.iterdir()):
            print(f" {v.name}   {v}")
        print()
        return
    name = pos[1] if cmd == "vol-create-as" else pos[0]
    p = folder / name
    if cmd == "vol-info":
        if not p.exists():
            die(f"error: failed to get vol '{name}'")
        print(f"Name: {name}")
    elif cmd == "vol-path":
        if not p.exists():
            die(f"error: failed to get vol '{name}'")
        print(p)
    elif cmd == "vol-create-as":
        if p.exists():
            die(f"error: storage volume '{name}' exists already")
        p.write_text("")
    elif cmd == "vol-download":
        shutil.copyfile(p, pos[1])
    elif cmd == "vol-upload":
        shutil.copyfile(pos[1], p)
    elif cmd == "vol-clone":
        shutil.copyfile(folder / pos[0], folder / pos[1])
    elif cmd == "vol-resize":
        pass
    elif cmd == "vol-delete":
        p.unlink(missing_ok=True)
    else:
        die(f"fake virsh: unknown {cmd}", 2)


# -- the guest agent ----------------------------------------------------------------------------------------------

def agent(name: str, command: dict) -> None:
    d = load_dom(name)
    if d is None:
        die(f"error: failed to get domain '{name}'")
    gp, g = guest_of(d)
    if d["state"] != "running":
        die("error: Requested operation is not valid: domain is not running")
    if not d.get("channel"):
        die("error: argument unsupported: QEMU guest agent is not configured")
    if not agent_up(d, g):
        die("error: Guest agent is not responding: QEMU guest agent is not connected")
    what = command["execute"]
    if what == "guest-ping":
        print(json.dumps({"return": {}}))
        return
    execs = ROOT / "exec"
    execs.mkdir(parents=True, exist_ok=True)
    if what == "guest-exec":
        a = command["arguments"]
        script, args = a["arg"][1], a["arg"][3:]
        data = base64.b64decode(a.get("input-data") or "")
        op = script.splitlines()[0].removeprefix("# scout-guest: ").strip()
        with (ROOT / "guest.log").open("a") as log:
            log.write(json.dumps({"domain": name, "op": op, "args": args, "stdin": len(data)}) + "\n")
        code, out, err = GUEST_OPS[op](name, d, gp, g, args, data)
        pid = len(list(execs.iterdir())) + 1
        (execs / f"{pid}.json").write_text(json.dumps({"exited": True, "exitcode": code,
                                                       "out-data": base64.b64encode(out.encode()).decode(),
                                                       "err-data": base64.b64encode(err.encode()).decode()}))
        print(json.dumps({"return": {"pid": pid}}))
    elif what == "guest-exec-status":
        print(json.dumps({"return": json.loads((execs / f"{command['arguments']['pid']}.json").read_text())}))
    else:
        die(f"fake agent: unknown {what}", 2)


def save_guest(gp: Path, g: dict) -> None:
    gp.write_text(json.dumps(g, indent=1))


def op_facts(name, d, gp, g, args, data):
    u, key = args[0], args[1]
    out = []
    user = g.get("users", {}).get(u)
    out.append(f"user={'yes' if user else 'no'}")
    out.append(f"authorized={'yes' if user and any(key in k for k in user['keys']) else 'no'}")
    for p in SETUP_PACKAGES:
        out.append(f"package={p}={'yes' if p in (g.get('packages') or []) else 'no'}")
    for s in SETUP_SERVICES:
        out.append(f"service={s}={(g.get('services') or {}).get(s, 'inactive')}")
    dp = data_disk(d)
    data = load_json(dp) if dp else {}
    if g.get("home_on_data") and data.get("complete") and not g.get("bad_mount"):
        out.append("verified=yes")
    if g.get("moving"):
        out.append("moving=yes")
    out.append(f"home_source={'/dev/vdb[/home]' if g.get('home_on_data') else '/dev/vda1'}")
    out.append(f"data_label={'/dev/vdb' if dp and data.get('formatted') else ''}")
    out.append(f"data_disk={'/dev/vdb' if dp else ''}")
    out.append(f"hostkey={g.get('hostkey', '')}")
    out.append(f"setup={g.get('setup', 'none')}")
    out.append(f"cloud_init={g.get('cloud_init', 'done')}")
    for addr in g.get("listen") or ["127.0.0.1:5900", "127.0.0.1:6080", "127.0.0.1:9050", "0.0.0.0:22"]:
        out.append(f"listen={addr}")
    return 0, "\n".join(out) + "\n", ""


def op_put(name, d, gp, g, args, data):
    dest, part, sha, mode = args
    files = g.setdefault("files", {})
    tmp = dest + ".scout-part"
    old = base64.b64decode(files.get(tmp, "")) if part != "first" else b""
    files[tmp] = base64.b64encode(old + data).decode()
    if sha != "-":
        whole = base64.b64decode(files.pop(tmp))
        if hashlib.sha256(whole).hexdigest() != sha:
            save_guest(gp, g)
            return 3, "", "the copy's sha256 differs\n"
        files[dest] = base64.b64encode(whole).decode()
    save_guest(gp, g)
    return 0, "", ""


def op_install_key(name, d, gp, g, args, data):
    u, key = args
    user = g.setdefault("users", {}).setdefault(u, {"uid": 1000, "gid": 1000, "keys": []})
    if key not in user["keys"]:
        user["keys"].append(key)
    save_guest(gp, g)
    return 0, "installed\n", ""


def op_setup_start(name, d, gp, g, args, data):
    want = args[0]
    tar_b = base64.b64decode(g.get("files", {}).get("/var/lib/scout-setup/incoming.tar", ""))
    if hashlib.sha256(tar_b).hexdigest() != want:
        return 3, "", "the setup files' sha256 differs\n"
    with tarfile.open(fileobj=io.BytesIO(tar_b)) as tar:
        names = sorted(tar.getnames())
        keys = tar.extractfile("browser-vm/authorized_keys").read().decode()
    g.setdefault("setup_runs", []).append({"hash": want, "names": names, "authorized_keys": keys})
    failed = bool(os.environ.get("FAKE_SETUP_FAIL"))
    if not failed:
        g["packages"] = sorted(set(g.get("packages") or []) | set(SETUP_PACKAGES))
        g["services"] = {s: "active" for s in SETUP_SERVICES}
        for line in keys.splitlines():
            if line.strip():
                op_install_key(name, d, gp, g, ["scout", line.strip()], b"")
    g["setup"] = f"done {1 if failed else 0} {want}"
    save_guest(gp, g)
    return 0, "started\n", ""


def op_setup_status(name, d, gp, g, args, data):
    log = "log:password=short123\n" if os.environ.get("FAKE_SETUP_FAIL") else "log:== Done\n"
    return 0, f"setup={g.get('setup', 'none')}\n{log}", ""


def op_move_home(name, d, gp, g, args, data):
    dp = data_disk(d)
    if dp is None:
        return 3, "", "no data disk (virtio serial scout-data) in the VM\n"
    if not data.decode().startswith("#!/bin/sh\n# scout-data-disk"):
        return 2, "", "the mount script did not come on stdin\n"
    if g.get("home_on_data"):
        return 0, "already\n", ""
    if os.environ.get("FAKE_MOVE_FAIL"):
        return 4, "", "the copy of /home/scout differs from it: nothing was switched\n"
    u = args[0]
    user = g.get("users", {}).get(u, {"uid": 1000, "gid": 1000})
    disk = load_json(dp)
    if args[1] == "resume" and dp.stat().st_size and not disk.get("complete"):
        return 4, "", "nonblank disk"
    disk.update({"complete": True, "formatted": True, "home": g.pop("home", {}), "user": [u, user["uid"], user["gid"]],
                 "tailscale": g.get("tailscale", "")})
    dp.write_text(json.dumps(disk, indent=1))
    g["home_on_data"] = True
    save_guest(gp, g)
    return 0, "moved\n", ""


def op_cloud_init_wait(name, d, gp, g, args, data):
    return 0, f"cloud_init={g.get('cloud_init', 'done')}\n", ""


GUEST_OPS = {"facts": op_facts, "put": op_put, "install-key": op_install_key, "setup-start": op_setup_start,
             "setup-status": op_setup_status, "move-home": op_move_home, "cloud-init-wait": op_cloud_init_wait}


# -- ssh into a fake VM (tests/fake_ssh.py) -------------------------------------------------------------------------

def ssh_gate(host: str, argv: list[str]) -> str | None:
    """None: the connection is let through; else what OpenSSH would print."""
    if not os.environ.get("FAKE_VIRSH_DIR"):
        return None
    pairs = dict(p.split("=", 1) for p in os.environ.get("FAKE_VIRSH_ADDRESSES", "").split(",") if "=" in p)
    domain = next((dname for dname, h in pairs.items() if h == host), None)
    if domain is None:
        return None
    d = load_dom(domain)
    if d is None or d["state"] != "running":
        return f"ssh: connect to host {host} port 22: No route to host"
    _, g = guest_of(d)
    if g.get("boots", "ok") != "ok":
        return f"ssh: connect to host {host} port 22: Operation timed out"
    if "openssh-server" not in (g.get("packages") or []):
        return f"ssh: connect to host {host} port 22: Connection refused"
    presented = g.get("hostkey", "")
    user_known = os.environ.get("FAKE_SSH_USER_KNOWN", "")
    files = [user_known]
    for i, a in enumerate(argv):
        if a == "-o" and argv[i + 1].startswith("UserKnownHostsFile="):
            files = []
            for f in argv[i + 1].split("=", 1)[1].split():
                f = f.strip('"')
                files.append(user_known if f.startswith("~/.ssh/") else f)
    keys = []
    for f in files:
        try:
            lines = Path(f).read_text().splitlines() if f else []
        except OSError:
            lines = []
        for line in lines:
            parts = line.split()
            if len(parts) >= 3 and host in parts[0].split(","):
                keys.append(f"{parts[1]} {parts[2]}")
    if presented and presented not in keys:
        if keys:
            fp = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(presented.split()[1] + "==="))
                                              .digest()).decode().rstrip("=")
            return ("@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@\n"
                    "@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @\n"
                    f"The fingerprint for the ED25519 key sent by the remote host is\n{fp}.\n"
                    f"Host key for {host} has changed and you have requested strict checking.\n"
                    "Host key verification failed.")
        return (f"No ED25519 host key is known for {host} and you have requested strict checking.\n"
                "Host key verification failed.")
    target_user = next((a for a in argv if "@" in a and not a.startswith("-")), "scout@x").split("@")[0]
    ident = opt(argv, "-i")
    pub = ""
    if ident:
        try:
            pub = " ".join(Path(ident + ".pub").read_text().split()[:2])
        except OSError:
            pub = ""
    user = (g.get("users") or {}).get(target_user)
    if not user or not any(pub and pub in k for k in user["keys"]):
        return f"{target_user}@{host}: Permission denied (publickey)."
    return None


# -- the other tools ------------------------------------------------------------------------------------------------

def main() -> None:
    me, args = Path(sys.argv[0]).name, sys.argv[1:]
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / "calls.log").open("a") as log:
        log.write(json.dumps([me, *args]) + "\n")
    if me == "stat":
        st = Path(args[-1]).stat()
        print(f"{st.st_dev}:{st.st_ino}:{st.st_birthtime if hasattr(st, 'st_birthtime') else 1}")
        return
    if me == "virsh":
        return virsh(args)
    if me == "sudo":
        if args[:1] != ["-n"]:
            die("sudo: a terminal is required", 1)
        if os.environ.get("FAKE_SUDO") != "yes":
            die("sudo: a password is required", 1)
        if args[1:] == ["true"]:
            return
        os.environ["FAKE_UNDER_SUDO"] = "1"
        sys.argv = [args[1], *args[2:]]
        return main()
    if me == "virt-customize":
        path = Path(args[args.index("-a") + 1])
        if os.environ.get("FAKE_VIRT_CUSTOMIZE") == "denied" and not os.environ.get("FAKE_UNDER_SUDO"):
            die(f"virt-customize: error: could not open disk {path}: Permission denied")
        for p in DOMAINS.glob("*.json"):
            d = json.loads(p.read_text())
            if d["state"] == "running" and os_disk(d) == path:
                die("virt-customize: error: the disk is in use by a running guest")
        g = load_json(path)
        if "--install" in args and "qemu-guest-agent" in args[args.index("--install") + 1]:
            g.setdefault("packages", []).append("qemu-guest-agent")
            g["agent"] = g["agent_enabled"] = True
        path.write_text(json.dumps(g, indent=1))
        return
    if me in ("cloud-localds", "genisoimage", "mkisofs", "xorriso"):
        out = args[0] if me == "cloud-localds" else args[args.index("-output") + 1]
        names = [a for a in args if a in ("user-data", "meta-data")]
        Path(out).write_text(json.dumps({n: Path(n).read_text() for n in names}))
        return
    if me == "curl":
        out, url = args[args.index("-o") + 1], args[-1]
        src = Path(os.environ.get("FAKE_CURL_DIR", "/nonexistent")) / url.rsplit("/", 1)[-1]
        if not src.exists():
            die("curl: (22) The requested URL returned error: 404", 22)
        shutil.copyfile(src, out)
        return
    if me == "sha256sum":
        for f in args:
            print(f"{hashlib.sha256(Path(f).read_bytes()).hexdigest()}  {f}")
        return
    die(f"fake hypervisor: unknown command {me}", 2)


if __name__ == "__main__":
    main()
