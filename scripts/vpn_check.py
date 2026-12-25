#!/usr/bin/env python3
"""V2 N2 live check of the vpn route on the browser VM (needs the VM and PIA; run by the person or the orchestrator,
never by the tests).

    python scripts/vpn_check.py [--no-down] [--region NAME]

One OK / FAIL line per layer, in order, so the first failure names the broken layer:

1. ssh: the VM answers with Scout's key (hosts.SSH_OPTS);
2. the secrets: both podman secrets exist for the VM's Scout user (by name; their values are never read);
3. the image: the pinned gluetun image is there (pulled when it is not);
4. the region: the one Scout's rules choose (scout/vpn.py REGION_RULES; with no task: the setting, else the VM's own
   country or the nearest one), or `--region`; then its container: running with the current configuration (started
   when it is not; `ensure`);
5. the tunnel: up (gluetun's health check, or its log);
6. the exit: one request through the proxy (this machine → the SSH tunnel → the container) and one directly from
   the VM, each to `ECHO_URL`, a public address-echo service: the two addresses must differ. Only the countries
   are printed, never an address;
7. fail closed (skipped with `--no-down`): with the tunnel taken down inside the container (`ip link set tun0
   down`), a request through the proxy must fail; then gluetun must bring it back within `BACK_SECONDS`, in the same
   country (a region's reconnects stay in the region; the automatic one may change country).
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from scout import vpn  # noqa: E402
from scout.browser import hosts  # noqa: E402

ECHO_URL = "https://ipinfo.io/json"     # answers {"ip": …, "country": …}; one request per side, nothing else
REQUEST_SECONDS = 20.0
DOWN_SECONDS = 15.0                     # a request through the proxy with the tunnel down must fail within this
BACK_SECONDS = 180.0                    # gluetun's own health check brings the tunnel back (about a minute live)
failures: list[str] = []


def line(ok: bool, layer: str, detail: str = "") -> bool:
    print(f"{'OK  ' if ok else 'FAIL'} {layer}" + (f": {detail}" if detail else ""), flush=True)
    if not ok:
        failures.append(layer)
    return ok


def ssh(host, argv: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run(["ssh", *hosts.SSH_OPTS, *host.ssh_opts, "--", host.target, shlex.join(argv)],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)


def through_proxy(url: str) -> dict:
    with httpx.Client(proxy=url, timeout=REQUEST_SECONDS) as c:
        r = c.get(ECHO_URL)
        r.raise_for_status()
        return r.json()


def from_the_vm(host) -> dict:
    code = ("import json,sys,urllib.request;"
            f"print(urllib.request.urlopen({ECHO_URL!r}, timeout={REQUEST_SECONDS:g}).read().decode())")
    r = ssh(host, ["python3", "-c", code], timeout=REQUEST_SECONDS + 15)
    if r.returncode != 0:
        raise RuntimeError(f"the VM's direct request failed (exit {r.returncode})")
    return json.loads(r.stdout.decode())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--no-down", action="store_true", help="skip taking the tunnel down (layer 7)")
    ap.add_argument("--region", default=None, help="a PIA region to try (default: the one Scout's rules choose)")
    a = ap.parse_args()
    try:
        host = vpn.vpn_host()
    except vpn.VpnError as e:
        line(False, "config", str(e))
        return 1
    r = ssh(host, ["true"], timeout=30)
    if not line(r.returncode == 0, "ssh", host.target if r.returncode == 0
                else r.stderr.decode(errors="replace").strip()[-200:]):
        return 1
    try:
        st = vpn.state(host)
    except vpn.VpnError as e:
        line(False, "podman", str(e))
        return 1
    if not line(not st.missing_secrets, "secrets", "both podman secrets exist (names only)" if not st.missing_secrets
                else vpn.secret_fix(host, st.missing_secrets)):
        return 1
    try:
        if not st.image:
            vpn.pull(host, print)
        line(True, "image", vpn.IMAGE.split("@")[0] + " (pinned by digest)")
        if a.region and not vpn.canonical(a.region):
            line(False, "region", f"{a.region!r} is no region the pinned gluetun image knows (scout/vpn.py "
                 f"REGION_ORDER); closest: {', '.join(vpn.closest(a.region))}")
            return 1
        choice = vpn.Choice(vpn.canonical(a.region), "asked", "--region") if a.region else vpn.choose(None, host)
        region = choice.region
        line(True, "region", choice.said())
        done = vpn.ensure(host, region, print)
        line(True, "container", f"{vpn.container_name(region)}: {done}")
        st = vpn.state(host, region=region, with_log=True)
        if not line(st.up, "tunnel", st.shown()):
            return 1
    except vpn.VpnError as e:
        line(False, "container", str(e))
        return 1
    try:
        with vpn.proxy_url(host, vpn.port_for(region)) as url:
            mine, vms = through_proxy(url), from_the_vm(host)
            differs = bool(mine.get("ip")) and mine.get("ip") != vms.get("ip")
            if not line(differs, "exit", f"through the VPN: {mine.get('country', '?')}; the VM directly: "
                        f"{vms.get('country', '?')}" + ("" if differs else " (the same address: NOT through PIA)")):
                return 1
            if a.no_down:
                print("skip fail-closed (--no-down)")
                return 0 if not failures else 1
            r = ssh(host, ["podman", "exec", vpn.container_name(region), "ip", "link", "set", "tun0", "down"])
            if not line(r.returncode == 0, "tunnel down", "tun0 taken down inside the container" if r.returncode == 0
                        else r.stderr.decode(errors="replace").strip()[-200:]):
                return 1
            began = time.monotonic()
            try:
                with httpx.Client(proxy=url, timeout=DOWN_SECONDS) as c:
                    c.get(ECHO_URL)
                leaked = True
            except httpx.HTTPError:
                leaked = False
            if not line(not leaked, "fail closed", f"the request through the proxy failed after "
                        f"{time.monotonic() - began:.0f} s" if not leaked else "a request got through with the "
                        "tunnel down"):
                return 1
            end = time.monotonic() + BACK_SECONDS
            back = None
            while time.monotonic() < end:
                time.sleep(5)
                try:
                    if vpn.state(host, region=region, with_log=True).up:
                        back = through_proxy(url)
                        break
                except (vpn.VpnError, httpx.HTTPError, ValueError):
                    continue
            same = back is not None and (region is None or back.get("country") == mine.get("country"))
            line(same, "back", (f"the tunnel came back after {time.monotonic() - began:.0f} s; exit now "
                                f"{back.get('country', '?')}" + ("" if same else " (another country than before)"))
                 if back else f"not back within {BACK_SECONDS:.0f} s")
    except (vpn.VpnError, httpx.HTTPError, RuntimeError, ValueError) as e:
        line(False, "exit", f"{type(e).__name__}: {str(e)[:200]}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
