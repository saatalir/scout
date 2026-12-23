# Version 2, Stage 5 — builder brief for N2 (the PIA VPN route)

The orchestrator sends this brief to a builder (Claude Opus, in its own git worktree). [V2-progress.md](V2-progress.md) says where the build stands.

---

You are the builder for package N2 of Version 2 in Online Scout, a local-first web agent in Python. An orchestrator checks your diff and merges it (a second model's review comes later, so make your tests show every claim). Do the work yourself; start no subagents.

## Why

N1 built routes (`scout/routes.py`): a task lists the routes it may use, in order (`tor`, `vpn`, `direct`). The `vpn` route is declared and always unavailable (`VPN_NOT_BUILT`). N2 builds it: PIA (Private Internet Access) on the browser VM, in its own network namespace, reachable only as a proxy on the VM's `127.0.0.1`, used by Scout's HTTP client through an SSH tunnel (as Tor is) and by a `research-vpn` browser profile on the VM. The user approved a second container on the VM (V2.md §7, question 1).

## What the orchestrator checked live on the VM (2026-12-23)

Rootless podman 4.9 (netavark, pasta) on Ubuntu 24.04; `/dev/net/tun` exists with mode 0666 and the kernel's nf_tables modules are loaded, so **no sudo is needed**. The container that works:

```
podman run -d --name scout-vpn --cap-add NET_ADMIN --device /dev/net/tun \
  -p 127.0.0.1:<vm port>:8888 \
  --secret openvpn_user --secret openvpn_password \
  -e VPN_SERVICE_PROVIDER="private internet access" -e VPN_TYPE=openvpn \
  -e HTTPPROXY=on -e HTTPPROXY_LISTENING_ADDRESS=:8888 \
  docker.io/qmcgaw/gluetun@sha256:6de0e8b9654e44b83eb74b78777b5d8acd05d157362bdd990086745a7412a468
```

- The credentials are two **podman secrets of the VM's Scout user**, `openvpn_user` and `openvpn_password` (already created there); gluetun reads them from `/run/secrets/` by default. Scout's code never reads, writes, passes or prints them: it only checks that both names exist (`podman secret ls --format {{.Name}}`).
- With them, OpenVPN connected in ~5 s ("Initialization Sequence Completed"); a request through the proxy left from a PIA server (another country than the VM's own), while the VM's direct requests did not change.
- **Fail closed:** with `tun0` taken down inside the container, requests through the proxy timed out, and the container's own direct requests were blocked (gluetun's firewall). Gluetun's health check restarted the VPN by itself about a minute later, **on another server in another country**: with no region set, every connect picks one at random.
- With wrong credentials the log says `AUTH_FAILED` and gluetun retries every 10 s forever.
- Gluetun's health check logs that ICMP needs `NET_RAW` and falls back to DNS checks: that is fine, do not add `NET_RAW`.
- The container also listens on 8000 (its control server), 9999 (health) and 53 (DNS) inside its own namespace: publish only the proxy, only on `127.0.0.1`.

## Read first

`AGENTS.md` (§3 rules 3, 6, 7, 8, 10, 14; §5 "Add a route"); `scout/routes.py` (the table, `start_check`, `choose`, `browser_profile`, `allows_direct`), `scout/net.py` (`tor_proxy_url`, `_inner`, `RouteTransport`, `http_client`), `scout/browser/hosts.py` (`SSH_OPTS`, `ssh_run`, the tunnels, `helper_start_args` and `--proxy`), `scout/desktop.py` (`image_state`, `ensure_image`: Scout running podman over ssh as the Scout user, with failures named by a table: the pattern to follow), `scout/doctor.py` (the `tor` probe), `config/browsers.yaml` (`research-tor`), `scout/browser/config.py` (`vpn_profile`), `tests/fake_ssh.py`, `tests/fake_podman.py`, `tests/test_v2_n1.py`.

## Hard rules

Work only in your own checkout; no push, no PR; no new Python dependency; tests offline (fake ssh and podman, a local proxy on 127.0.0.1); do not edit `.env`; no machine names, addresses, users or keys in files; never put a PIA credential anywhere (not in a file of the repository, a record, a log, an error, a message to the model, an environment variable or a command line); do not change the installed helper's protocol (`deploy/browser-vm/scout-browser` on the VM is older than the repository's and only an admin can update it: manage the container with plain `podman` over ssh as the Scout user, as `scout/desktop.py` builds the image); old task records must load; every gate stays. Commit early: a WIP commit after each part, at least every 30 minutes.

## What to build

- **`scout/vpn.py`, the VPN container on the VM.** One module, the pattern of `scout/desktop.py`:
  - constants: the container's name (`scout-vpn`), the image **pinned by digest** (above), the proxy's port on the VM's `127.0.0.1` (a named constant that collides with no profile port in `config/browsers.yaml`, `site_profiles.PORT_START`'s range or Tor's 9050), the secret names;
  - `SCOUT_VPN_REGION` (one setting; empty = automatic, said once in the startup note that the exit country changes at every reconnect; set: gluetun's `SERVER_REGIONS`, refused with the fix when it is not a plain region name);
  - `ensure(host)`: the secrets exist (else the fix: the command the person runs on their machine to create each one through ssh from stdin, never with the value on a command line, e.g. `read -rs P && printf %s "$P" | ssh … podman secret create openvpn_password -`), the image is there (else `podman pull` of the pinned digest, said with its time), the container runs with the current configuration (a label holding a hash of the image and the settings; a different label or a stopped container: removed and started again), then waits up to a named limit for the tunnel to be up (gluetun's log line, or `podman healthcheck run scout-vpn`), reading the log for the causes in one table (`FAILURES`: `AUTH_FAILED` → the credentials are wrong, the fix names the two secrets; no tun device; podman missing; the image cannot be pulled; an unknown region); the container stays running between tasks (like the browsers: `stop_on_exit: false`), and `stop(host)` exists for the person and the tests;
  - `state(host)`: running / stopped / missing, healthy or not, the configuration label: cheap, for the route check and the doctor.
- **The route** (`scout/routes.py`): `vpn` becomes `built`: `open` ensures the container (above) and opens an SSH tunnel from a free local port to the VM's proxy port (as `net.tor_proxy_url` does for Tor, with `hosts.SSH_OPTS`), returning `http://127.0.0.1:<local port>`; `check` = the container running and healthy, and the proxy answering through the tunnel (a TCP connect and one `CONNECT` the proxy accepts or refuses: no request to a third-party site in the check). A failed check: the route is not used in that run (N1's rules); with only `vpn` listed the task stops `route-down` with the cause and the fix. **No fallback inside the route:** when the tunnel is down, requests through it fail (the verdicts move the host to the next *listed* route, never to one not listed). `allows_direct` stays as it is (the desktop and the own mailbox go only directly). A `VpnUnavailable(RouteUnavailable)` like `TorUnavailable`.
- **The HTTP client** (`scout/net.py`): an `http://` proxy through `_inner`; hostnames resolved by the proxy (CONNECT carries the name: no DNS from this machine for a vpn request); the vpn route's retries and timeouts in its `Route` entry.
- **The browser profile** `research-vpn` in `config/browsers.yaml` on the VM host: its own port, `proxy: http://127.0.0.1:<the VM's proxy port>` (the browser runs on the VM, so no tunnel), `timezone: UTC`, the same `flags` as `research-tor` (no DNS outside the proxy, WebRTC only through the proxy, no QUIC); `search.vpn_profile: research-vpn` set; the route's `browser` becomes true. A browser on the vpn route is started only after `vpn.ensure`.
- **The doctor** (`scout/doctor.py`): a `vpn` probe, only when vpn is among the routes (as the `tor` probe): the secrets by name, the image, the container's state and health, the proxy through the tunnel; each failure with the cause and the exact fix. Nothing is sent through the tunnel and no secret is read.
- **A live check** `scripts/vpn_check.py` (run by the orchestrator or the person, never by tests), one OK/FAIL line per layer: ssh, the secrets, the image, the container, the tunnel up, the exit address through the proxy differs from the VM's direct one (one request each to a public address-echo service, named as a constant), with the tunnel down (`podman exec scout-vpn ip link set tun0 down`) a request through the proxy fails, then the tunnel comes back within a limit (`--no-down` skips that part); it prints countries, never addresses.
- **Docs**: AGENTS.md (the `scout/vpn.py` row, `routes.py`'s and `net.py`'s rows, rule 10's sentence about vpn, §5 "Add a route" if it changes, §7 `SCOUT_VPN_REGION`), `docs/SETUP.md` (a section: what the person does once: the two secrets, by the stdin command above; what Scout does by itself; the region; that the exit changes at each reconnect unless a region is set; how to check: `scripts/vpn_check.py`, `scout doctor --task`), `.env.example` (`SCOUT_VPN_REGION=`), V2.md's N2 row (State stays for the orchestrator).

## Tests

With `tests/fake_ssh.py` and `tests/fake_podman.py` extended (secrets, pull, run with labels, ps, logs, healthcheck, rm) and a fake HTTP proxy on 127.0.0.1: the route opens, its proxy is used for every vpn request and none goes direct; `ensure` pulls when the image is missing, starts when the container is missing, starts again when its label differs, leaves a healthy current one alone; missing secrets, `AUTH_FAILED`, no tun, a pull failure and a timeout each give their cause and fix, and no secret value appears anywhere (the fakes hold a known fake value: assert it is in no record, log, error or command line); a vpn-only task stops `route-down` when the check fails and never goes direct; `vpn,direct` goes on directly after the vpn fails, `vpn,tor` goes to Tor; a host whose request fails on vpn moves to the next listed route; the browser profile is picked for the vpn route and its flags are there; the doctor probe runs only when vpn is listed; `SCOUT_VPN_REGION` sets `SERVER_REGIONS` and changes the label; `test_the_route_table_is_well_formed` and the N1 tests still pass.

## When you are done

The full suite passes (`SCOUT_TEST_SLOW=2 .venv/bin/python -m pytest -q`, about 12 minutes); the last commit says what was built, what you checked and what is left. Report: the branch, the last commit, the test count, and anything the orchestrator must check live (`scripts/vpn_check.py`, a task with `--routes vpn`).

## Addendum (the user, 2026-12-23, 21:40): Scout chooses the region

"Region should be chosen by Scout as it sees fit." So `SCOUT_VPN_REGION` is only the person's override; otherwise Scout decides, in code and through the model, and says what it chose and why:

- **One region per task, fixed in its record** (a field with a default on `TaskRecord`, an old record loads with none; set when the vpn route is first opened for the task, kept from its first run to its last like the routes), so a resumed task, its sign-ins and its site profiles keep one exit country. Gluetun's reconnects stay inside the region (`SERVER_REGIONS`), so a reconnect changes the server, never the country.
- **`REGION_RULES`, one ordered table** (the first that applies decides; each with its meaning, said in the run's note): `setting` (`SCOUT_VPN_REGION` set), `record` (the task already has one), `asked` (the model asked for one, below), `near` (the default: PIA's region in the VM's own country, else the nearest one by a small built-in table of PIA region names and countries in `scout/vpn.py`; the VM's country is learned once by Scout from one direct request from the VM to the address-echo service and cached in `$SCOUT_HOME/vpn.json`, never in the repository), `any` (when nothing else is known: gluetun's automatic choice, then fixed for the task from the country gluetun reports after the connect).
- **The model may ask for another region** for its task (one tool, or an argument of an existing one, offered only while the task lists vpn): when a page says it is not available in its country, or the task is about one country's content. The change is recorded with its reason and fixed again; at most `MAX_REGION_CHANGES` (a named constant, e.g. 2) per task; an unknown region name is refused with the closest known ones. It never changes the routes, never skips a gate, and is not a way around a block: a site that refuses the VPN is N1's verdict, the next listed route.
- **Several regions at once:** one container per region in use (`scout-vpn-<region slug>`), each its own proxy port on the VM's 127.0.0.1 from a named range that collides with nothing else, at most `MAX_VPN_CONTAINERS` (e.g. 3); a container no live task uses (`liveness`) is removed when another is needed, the least recently used first, never one a live task uses (then the new task waits on its other listed routes or stops `route-down`). The browser profile for the vpn route is derived per region from `research-vpn` (its proxy port is the region's), as site profiles are derived from a base.
- The doctor and `scripts/vpn_check.py` take the region chosen by these rules (`--region` to try another); tests cover each rule, the record keeping its region across a resume, a model's request within and beyond the limit, two tasks in two regions at once, and the container limit.
