# Browser VM operator guide

Scout runs Brave on a Linux VM and controls it over an SSH tunnel. The VM keeps browser profiles between tasks. You can watch the shared virtual screen and take over for sign-ins or CAPTCHAs from a trusted device on your tailnet.

| Starting point | Next step |
| --- | --- |
| New workstation | Prepare [Python, the private configuration and SSH keys](../../docs/SETUP.md#4-the-workstation-scout-itself). |
| Existing or new libvirt guest with hypervisor access | Follow [managed setup and recovery](../../docs/SETUP.md#57-scout-manages-the-vm-itself-v2-n13). Check the declared domain and storage before repair. |
| Guest you administer yourself | Use the [manual install](../../docs/SETUP.md#5-the-browser-vm) or [headless cloud-init recipe](../../docs/SETUP.md#appendix-a-headless-vm-with-cloud-init). |
| Workstation only | Use [local mode](../../docs/SETUP.md#44-local-mode-no-vm). |

## Install or update

[setup.sh](setup.sh) runs as root **inside the guest**. For a manual install, [stage the files together](../../docs/SETUP.md#54-run-setupsh) from one checkout. Include only Scout’s **public** login key in `authorized_keys`. Keep the private key on the workstation.

```text
browser-vm/
    setup.sh
    scout-browser
    authorized_keys
desktop/
    Containerfile
    desktop-entry
    desk-helper
```

Setup installs OpenSSH, Brave, Tor, a virtual display, the live view and rootless Podman. It adds missing public keys and replaces the [helper](scout-browser). Without the sibling [desktop files](../desktop/), setup warns and skips building the disposable desktop image. Schedule reruns between tasks. A display restart can close windows.

**Restrict tailnet access before publishing the live view.** VNC has no password. Anyone who can reach the view can control signed-in windows. Use ordinary OpenSSH with verified host keys. Setup disables Tailscale SSH and uses Tailscale Serve for HTTPS on port 443. Keep DevTools, VNC (5900), noVNC (6080), Tor (9050) and container proxies on guest loopback. See the [security model](../../docs/SETUP.md#10-security-model).

## Verify from the workstation

Use the repository root and activated Python environment. These are live checks. Pick only routes you intend to use. The browser check visits example.org and prints the exit address for proxied profiles. Keep output private. The VPN check sends a direct request from the guest to an IP echo service for comparison with the VPN exit. Only run it when direct access is authorized. The `--no-down` flag skips tunnel disruption alone.

```bash
python -m scout doctor
python scripts/browser_check.py research         # VM, direct
python scripts/browser_check.py research-tor     # VM, Tor
python scripts/desktop_check.py research         # optional disposable desktop
python scripts/vpn_check.py --no-down            # optional, after PIA setup
```

Look for successful attach and page load, plus a confirmed Tor exit on the Tor profile. Open the printed live-view URL and check that you can see the Brave window. A successful headless smoke test alone does not verify the display or tailnet. See [profiles](../../docs/SETUP.md#6-browser-profiles) and [routes and VPN setup](../../docs/SETUP.md#7-tor-onoff).

## Inspect the guest

In a guest shell as `scout`, check the installed helper and services. The default helper lives in the user’s home. Older installations may still have only the system copy.

```bash
helper="$HOME/.local/bin/scout-browser"
[ -x "$helper" ] || helper=/usr/local/bin/scout-browser
"$helper" version
"$helper" status research
"$helper" desktop-list
systemctl is-active scout-xvfb scout-wm scout-vnc scout-novnc tor
tailscale serve status
ss -lnt
```

A running profile should report `ready: true`. An idle profile can report `running: false`. Profiles live in `~/profiles/`, process records in `~/run/` and launch logs in `~/logs/`. To apply changed flags, first save work and wait for tasks using that profile to finish. Run `"$helper" stop research` in the same shell and repeat the corresponding browser check. Stopping closes that profile’s windows and retains its saved data.

## Recover a failed check

| Symptom | Action |
| --- | --- |
| SSH fails | Check tailnet membership, the configured address, OpenSSH and the login key. For a changed host key, stop and [verify its fingerprint](../../docs/SETUP.md#43-scouts-ssh-key). Preserve managed pins. |
| Browser exits or the port is busy | Inspect the profile’s log and helper status. Check the configured port against other profiles. Keep the profile directory intact. |
| Blank or missing live view | Check the four display units, HTTPS certificates, Serve status and tailnet access rules. Setup can finish after a Serve warning. |
| Desktop rejects `--require-id`, or helper digest differs | Update the helper and desktop files together. Keep the full container ID checks. For parked sessions use `python -m scout handoffs` on the workstation before cleanup. |
| Tor or VPN fails | Check the requested service and credentials. Retry the original route when available. Never add direct access without the user choosing it. |
| Managed upgrade interrupted | Keep the disks, seed, inventory and pending marker. Follow [recovery in §5.7](../../docs/SETUP.md#57-scout-manages-the-vm-itself-v2-n13). |

For a managed guest, start on the workstation with `python -m scout vm status` and `python -m scout vm repair --dry-run`. **Repair can rebuild a VM.** Confirm the target and backups before applying it. For a manual guest, fix the failing layer and rerun the [manual install](../../docs/SETUP.md#54-run-setupsh) when packages, units or deployed files need updating.
