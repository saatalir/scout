# Online Scout — Setup Guide

This guide builds a working Online Scout installation from scratch. It also explains why each part is set up the way it is, so you can change the setup without breaking it.

The guide is written for both people and coding agents:

- Every step says what it changes, how to verify it, and what failure looks like.
- Machine-specific values are **placeholders** that you fill in `.env` (§4.2). Nothing in the repository names a real host, network, user or address.

| Placeholder | Meaning | Where it is set |
| --- | --- | --- |
| `<strata-host>` | The machine that serves the model (Strata) | `STRATA_BASE_URL` |
| `<tailnet>` | Your Tailscale tailnet DNS suffix, e.g. `your-tailnet.ts.net` | `SCOUT_TAILNET` |
| `<browser-vm>` | Tailnet name of the browser VM | `SCOUT_VM_HOST` |
| `<vm-admin>` | Your admin (sudo) user on the browser VM | used only during setup |
| `<strata-key>` | The API key Strata was started with | `STRATA_API_KEY` |

---

## Contents

1. [Architecture](#1-architecture)
2. [Prerequisites](#2-prerequisites)
3. [The model server (Strata)](#3-the-model-server-strata)
4. [The workstation (Scout itself)](#4-the-workstation-scout-itself)
5. [The browser VM](#5-the-browser-vm)
6. [Browser profiles](#6-browser-profiles)
7. [Tor on/off](#7-tor-onoff)
8. [Verification, step by step](#8-verification-step-by-step)
9. [Reference results](#9-reference-results)
10. [Security model](#10-security-model)
11. [Troubleshooting](#11-troubleshooting)
12. [Day-to-day operations](#12-day-to-day-operations)
13. [Known limits and open items](#13-known-limits-and-open-items)
14. [Appendix A: headless VM with cloud-init](#appendix-a-headless-vm-with-cloud-init)
15. [Appendix B: optional LiteLLM role routing](#appendix-b-optional-litellm-role-routing)

---

## 1. Architecture

Choose the parts you need before provisioning anything.

| Goal | Minimum setup | Next steps |
| --- | --- | --- |
| Check a fresh download offline after installing dependencies | Python and the dev extra. The full suite also uses Playwright Chromium. | §4.1 |
| Check an existing model service | Python and an accessible Chat Completions endpoint | §3, §4.1–4.2, §8 step 1 |
| Run a local browser task | Above plus a graphical session with Brave | §4.4 and §8. Skip the VM and SSH setup. |
| Isolate browsing, use the VPN route or run a disposable desktop | A Linux browser VM and SSH access | §4.3, §§5–8 |

The diagram shows the original deployment. The model service and browser host are independent.

```
                    Tailscale tailnet (<tailnet>) — nothing is exposed to the internet
 ┌──────────────────────────┐
 │ Workstation (macOS)      │   HTTPS + API key        ┌───────────────────────────────────────────┐
 │                          │ ───────────────────────▶ │ <strata-host>  (Linux, KVM)               │
 │  Scout (Python 3.12)     │                          │   Strata → qwen3.8-flash-next (/v1)       │
 │  · scout/llm.py          │                          │   libvirt (virt-manager / Cockpit)        │
 │  · scout/browser/        │                          │                                           │
 │  · scout/tools/search.py │   SSH (Scout's own key)  │   ┌─────────────────────────────────────┐ │
 │                          │ ───────────────────────▶ │   │ VM <browser-vm> (Ubuntu 24.04)      │ │
 │                          │   SSH tunnel → CDP port  │   │  scout-browser helper               │ │
 │                          │ ═══════════════════════▶ │   │  Brave on Xvfb :99 (one per profile)│ │
 │                          │                          │   │  tor (127.0.0.1:9050)               │ │
 └──────────────────────────┘                          │   │  noVNC live view (tailscale serve)  │ │
            ▲                                          │   └─────────────────────────────────────┘ │
            │ https://<browser-vm>.<tailnet>/vnc.html  └───────────────────────────────────────────┘
          you (watch, sign in, solve a CAPTCHA)
```

In this deployment the work is divided as follows.

| Machine | Job | Why it is separate |
| --- | --- | --- |
| **Workstation** | Runs Scout's code: agents, tools, evals, tests. | Holds the task records, library and optional vault. Local mode also keeps browser sessions here. |
| **`<strata-host>`** | Runs Strata (the model server) and hosts the browser VM. | It has the RAM and cores. The model and its expert cache sit in memory here. |
| **Browser VM** | Runs Brave, one window per profile, on a virtual screen. | Sign-ins, cookies and any risk from browsing stay inside a disposable VM. The model host and the workstation stay clean. |

The browser VM does not have to live on the model host. It can use a separate host reachable over SSH with the helper and browser stack from §5.

### Design decisions

| Decision | Reason |
| --- | --- |
| Agents ask for a **role** (`planner`, `browser`, `vision`, `extractor`), never a model. | The model behind a role is decided in one place (`scout/models.py`, or the LiteLLM template) without code changes. |
| The direct client picks one listed model for all roles (§12). | Scout probes its abilities. An empty listing or a planner that cannot call tools blocks startup. The measurements in `evals/strata_pin.json` are advisory. |
| **Search uses no API keys.** It goes through a real browser: DuckDuckGo, then Brave Search, then Google. | No accounts or quotas. The next engine is used only when the current one is blocked or returns too few results. |
| **Scout never bypasses a CAPTCHA.** | A blocked engine is recorded and skipped. If every engine is blocked, the search returns `needs_human` with the live-view link. |
| **Browsers keep their state** (one data directory per profile). | A site you sign into once stays signed in for later tasks. |
| **Routes are a per-task choice, asked first by default** (`SCOUT_TOR=ask`; V2 N1: `SCOUT_ROUTES`). | The user decides for each task which routes its requests may take (Tor, a VPN from N2, direct) and in which order; Scout never takes a route that is not listed. |
| **Debugging ports bind to the VM's loopback only.** | Whoever reaches a DevTools port fully controls that browser. Scout reaches it only through an SSH tunnel. |
| **Tailscale links the reference machines.** | Task routes govern web access. The model client separately connects to the configured endpoint, even for Tor-only tasks. |

---

## 2. Prerequisites

| Item | Requirement | Notes |
| --- | --- | --- |
| Workstation | macOS or Linux, Python ≥ 3.11 with venv and pip, or [uv](https://docs.astral.sh/uv/). | Python 3.12 is the reference version. Keep the whole source tree. |
| Model service for tasks | The API in §3. | A workstation using an existing endpoint needs no GPU or Strata installation. |
| Local browsing only | A graphical session and Brave (§4.4). | Playwright Chromium is a separate install for testing. |
| Reference network only | Tailscale on the participating hosts. Enable MagicDNS and HTTPS certificates for the published services. | A loopback model server and local Brave need neither a tailnet nor SSH. |
| Browser VM only | SSH client on the workstation, Ubuntu 24.04 guest with at least 2 vCPU, 4 GB RAM and 20 GB disk. | Reference VM used 4 vCPU, 8 GB RAM and 50 GB disk. KVM and libvirt are for hosting or managing the guest. |

**RAM budget.** When sharing a Linux host with inference, check the available column in `free -g` with the model warm. Leave headroom for both workloads.

---

## 3. The model server (Strata)

Strata is one option. [STRATA.md](STRATA.md) documents the reference deployment. For an existing OpenAI-compatible service, use the same `STRATA_*` settings even when there is no Strata software anywhere in the installation.

| Interface | What Scout uses |
| --- | --- |
| Base URL | The API prefix including `/v1`, for example `http://127.0.0.1:8080/v1` on this machine or `https://models.example.org/v1` on a trusted remote service. Keep paths such as `/models` and `/chat/completions` out of this value. |
| Authentication | The OpenAI client sends a bearer token. Use the endpoint's key. On an unauthenticated loopback server that tolerates a dummy token, `none` is a literal placeholder. |
| `GET /v1/models` | Return a nonempty OpenAI model list such as `{"object":"list","data":[{"id":"my-model","object":"model"}]}`. Even an explicit model ID needs discovery. |
| `POST /v1/chat/completions` | Accept messages, `model`, `temperature`, `max_tokens` and function tools. Return assistant text or structured `message.tool_calls` with IDs, names and JSON argument strings. Support follow-up tool messages. A Responses-only endpoint or text imitating a tool call is insufficient. |
| Images and evals | Vision uses `image_url` with inline base64 PNG data. Text and tool tasks can work without images. A text-only backend cannot supply visual checks. The speed eval additionally uses streaming and prompts up to roughly 24k tokens. |
| Optional metadata | Scout checks output limits and engine details including `/props` and `/health`. Missing Strata metadata can prevent a fingerprint comparison without preventing chat. See §4.2 for budgets. |

**Which router to use.** Choose `SCOUT_ROUTER=direct` for one model service **including a gateway** that exposes actual model IDs. Point `STRATA_BASE_URL` at that service and use its key. To follow the loaded model, use `STRATA_MODEL=auto`. For a preferred ID, copy it exactly from `python -m scout models`. An explicit ID is a preference. If the gateway marks it inactive and another active, Scout selects an active model. If the gateway gives no load state, requesting a listed ID may load it. When model identity matters, restrict the endpoint's offerings and check the reported choice (§12).

Use `SCOUT_ROUTER=litellm` only with a proxy exposing Scout's role names ([Appendix B](#appendix-b-optional-litellm-role-routing)). Both router modes are independent of `SCOUT_ROUTES` and `SCOUT_WHERE`. Choose a service trusted with task content, including page text, tool results and potentially screenshots. Check its logging and any upstream routing before using private material.

---

## 4. The workstation (Scout itself)

### 4.1 Python environment

Use a [Git clone](REBUILD.md#2-recreate-the-code-environment) for verification. A source ZIP supports installation and CLI use. The repository audit test requires `git ls-files`, so both pytest commands require a checkout with Git metadata.

```bash
# Start in the cloned or unpacked directory containing pyproject.toml and scout/.
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m scout --help
python -m pytest -q -m "not browser"
```

With uv, substitute `uv venv --python 3.12 .venv` and `uv pip install -e '.[dev]'` for the creation and install commands. Activate the environment in each new shell. Keep running from this directory so the scripts, configuration, playbooks and eval fixtures remain available. A runtime-only install can use `-e .` without pytest. There is no console script required. Use `python -m scout`.

For the full offline suite and rendering vision fixtures, first download the browser matching the installed Playwright version. On Linux systems missing browser libraries, use `python -m playwright install --with-deps chromium` with permission to install OS packages.

```bash
python -m playwright install chromium
python -m pytest -q
```

Installation may need network access. The tests use fakes, local servers and temporary state. No model key, browser VM or private configuration is needed.

### 4.2 `.env`

From the source root, create a private copy once. This also applies to a download without Git metadata.

```bash
if [ ! -e .env ]; then
  (umask 077 && cp .env.example .env)
fi
chmod 600 .env
```

Edit the file as data in a private editor. Scout loads the root `.env` with python-dotenv. Variables already exported in the process win, including empty values. Start a fresh process after changing settings. Keep secrets out of command arguments, chat, logs and version control. The example contains placeholders and differs from the code defaults. In particular, without a setting the direct client uses `http://strata-box:8080/v1` and `auto`. Set the URL explicitly.

For example, to use **an already running unauthenticated loopback server and local Brave**, replace the corresponding lines in the copy with these values. Adapt the port and authentication to the service. This does not start a server.

```dotenv
SCOUT_ROUTER=direct
STRATA_BASE_URL=http://127.0.0.1:8080/v1
STRATA_API_KEY=none
STRATA_MODEL=auto
SCOUT_WHERE=local
SCOUT_TOR=ask
SCOUT_ROUTES=
SCOUT_APPROVALS=ask
```

For a private remote gateway change the URL and key together. For VM browsing set `SCOUT_WHERE=vm` and complete §4.3 and §5. Leave unrelated optional fields at their example values. Check the effective settings without printing keys or private URLs.

```bash
python - <<'PYTHON'
from scout.config import load_settings
from scout.browser.config import load_browser_config
s = load_settings()
print("router", s.router, "timeout", s.request_timeout, "seconds")
print("browser location", load_browser_config().search.where)
PYTHON
```

| Variable | Example | Purpose |
| --- | --- | --- |
| `STRATA_BASE_URL`, `STRATA_API_KEY`, `STRATA_MODEL` | See §3 | Direct endpoint, bearer token and model preference. |
| `SCOUT_ROUTER` | `direct` | Direct model IDs by default, or `litellm` for role aliases. |
| `SCOUT_REQUEST_TIMEOUT` | `300` | Model request timeout in seconds. Wait for cold starts to finish before testing. |
| `SCOUT_WHERE`, `SCOUT_DESKTOP` | `vm`, `vm` | Browser and desktop choices are separate. A local browser requires no permission to control your desktop. |
| `SCOUT_APPROVALS`, `SCOUT_AUTO_APPROVE_DOMAINS` | `auto`, empty | Default auto approval has no domain restriction. Consider `ask` for attended work. Review §12 and the sign-up defaults in §4.7 before the first task. |
| `SCOUT_RIGOR` | `quick` | Default for new tasks. Also `standard` and `thorough`. |
| `SCOUT_TASKS_DIR`, `SCOUT_LIBRARY_DIR` | empty | Default to `tasks/` and `library-inbox/` in this checkout. Use private absolute paths outside it to retain data across fresh downloads. |
| `SCOUT_PLAYBOOKS_DIR` | empty | Defaults to the included `playbooks/`. An override replaces that directory. |
| `SCOUT_VM_HOST` | `browser-vm` | The browser VM's tailnet name (or 100.x address). |
| `SCOUT_TAILNET` | `your-tailnet.ts.net` | Used to build the live-view URL. |
| `SCOUT_VM_USER` | `scout` | The VM user that runs browsers (created by `setup.sh`). |
| `SCOUT_SSH_KEY` | `~/.ssh/scout_ed25519` | Scout's own SSH key (§4.3). |
| `SCOUT_TIMEZONE` | `UTC` | The time zone non-Tor browsers report. Tor profiles always use UTC. |
| `SCOUT_TOR` | `ask` | `ask` / `on` / `off` / `prefer` (tor, then direct); the short form of `SCOUT_ROUTES`; see §7. |
| `SCOUT_ROUTES` | (empty) | V2 N1: the routes of a new task, in order, from `tor`, `vpn` (N2), `direct` (e.g. `tor,direct`); empty = `SCOUT_TOR`; see §7.3. |
| `SCOUT_VPN_REGION` | (empty) | V2 N2: your override of the vpn route's PIA region (one name, e.g. `DE Frankfurt`); empty = Scout chooses one per task and keeps it; see §7.4. |
| `SCOUT_SCRUB_PLACES` | `Springfield,Ohio` | Place names to remove from captured search pages (§8 step 6). |
| `SCOUT_SCRUB_REGIONS` | `US` | ISO country codes to remove from captured pages. |
| `SCOUT_VISION_COORDS` | (empty) | How the vision role gives a position on a screenshot: `grid` or `pixels` (below); empty = probed once per model (V2 N10), else `grid`. |
| `SCOUT_COMPUTER_FRAME` | `full` | The desktop frame sent to the model: `full` (the whole screen at full resolution) or a maximum width in pixels (below). |
| `SCOUT_DESKTOP_RECORD` | `off` | `on`: a low-rate video of the desktop (`desktop.apng`) in the task folder, password fields masked; never sent to the model or the library (§13, "Using the desktop"). |
| `SCOUT_MAX_TOKENS` | `max` | How long a model answer may be: `max` (the model's own maximum) or a number of at least 512 (below). |
| `SCOUT_HOME` | `~/.online-scout` | Scout's own folder for personal files: the vault and the site profiles (§4.5, §6.1). Never inside the repository. |
| `SCOUT_VAULT_FILE` | (empty) | The vault file; empty = `$SCOUT_HOME/vault`. |
| `SCOUT_VAULT_KEY` | (empty) | Only on a host with no OS keyring: the vault key (§4.5). |
| `SCOUT_SITE_PROFILES_FILE` | (empty) | The site profiles; empty = `$SCOUT_HOME/site-profiles.yaml` (§6.1). |
| `SCOUT_SHADOW_LIBRARY_HOSTS` | (empty) | V2 F3: sites whose files are recorded as from a shadow library (comma-separated domains, subdomains included). The repository lists none (§12, "Proof from the file"). |
| `SCOUT_PUBLISHER_HOSTS`, `SCOUT_REPOSITORY_HOSTS`, `SCOUT_PREPRINT_HOSTS` | (empty) | V2 F3: more sites of those source classes, beside the built-in lists; your lists come first. |

`config/browsers.yaml` reads these with `${VAR:-default}`, so the committed config holds no machine details. `.env` is in `.gitignore`; never commit it.

**Vision coordinates (`SCOUT_VISION_COORDS`).** When a vision tool clicks or types, the vision role says where the target is. With `grid` (the default) Scout asks for the centre on a 0–1000 grid on both axes ((0, 0) top left, (1000, 1000) bottom right), does not state the screenshot's size, and converts the answer to pixels itself (`px = round(x · (width − 1) / 1000)`, the same for y). With `pixels` Scout states the size and reads the answer as pixels. A value outside the range is a miss and nothing is clicked. Many vision models (Qwen-VL builds among them) are trained on the grid and answer on it even when asked for pixels, which is why `grid` is the default. With the setting empty (V2 N10), Scout asks each new model once to point at a black square on a small picture in each convention and keeps the first it answers right (else `grid`); `python -m scout models` shows the result. Set it to override the probe, for instance after `python -m evals.run --suites vision --repeats 3` with each value showed which one's point cases pass. In the browser, when the element under the converted point and the model's answer both carry a label, they must agree (one of the element's names; opposite words such as accept/reject never agree), or the action is a miss (`scout/vision.py`, `labels_agree`). Any other value is refused when Scout starts.

**Desktop frames (`SCOUT_COMPUTER_FRAME`) and the engine's image cap.** On a desktop (V2 computer use, `scout/computer/capture.py`) Scout sends the model a frame only when the screen changed and then stayed still for a moment (300 ms, waiting at most 3 s); an unchanged screen is reported as unchanged instead of being sent again. By the user's decision the frame is the backend's own screenshot, untouched: the full screen at full resolution. Set `SCOUT_COMPUTER_FRAME` to a width in pixels (320 to 16384) to send a smaller frame to a slower engine; Scout scales it down itself (box averages, aspect kept, never up) and maps clicks to it; the element table keeps the desktop's own full-resolution coordinates (only its listing for the model shows them on the smaller frame), so a click is always judged on the element it lands on. `inspect X Y W H` always crops from the full-resolution capture. Any other value stops the run with the fix.

What the model finally sees also depends on the engine's image reader (`strata-vision`, started by `strata launch` from the preset; docs/STRATA.md §4.3). It caps the image tokens of one picture: at 300 tokens a 1280×800 screen reaches the model at about 672×416 (2.3 s on the CPU); at about 1,000 tokens it arrives at full size (9.1 s on the CPU), measured on the engine on 2026-12-17. For full quality, raise that cap in the Strata preset: find the image-token option with `strata-vision --help` on the server, set it to at least the tokens a full screen needs, restart with `strata launch`, and run `python -m evals.run --suites vision --repeats 3` to check accuracy and time. Move the reader to a GPU when the engine allows it, since the time grows with the cap. This is a Strata setting; nothing in this repository changes the engine.

**Answer length (`SCOUT_MAX_TOKENS`).** The default is an automatic ceiling. With `max` every model call may use the ceiling, read once per run for the served model: an explicit output limit the server reports (the `/v1/models` entry, llama.cpp-style `/props` and `/health`, LiteLLM's `/model/info`; when it reports several, the smallest), else `DEFAULT_MAX_TOKENS` (65536); in either case never more than the runtime context length when the server reports one. A context length alone never sets the ceiling: it holds the prompt and the answer together. For example, a 262144-token context with no separate output limit gives a ceiling of 65536. The startup check of `run` and `resume` says which applies. To cap answers, set a number, e.g. `SCOUT_MAX_TOKENS=16384`: every call then gets at most that (and never more than the ceiling). Below 512 is refused (the model reasons first, rule 2), and so is an explicit `max_tokens` below 512 in code. A path the server answers with 404, 405 or 501 counts as "nothing reported"; any other error (busy, loading, rate-limited, a refused key) or no answer leaves the ceiling unknown for now: the run uses 65536 without caching it and asks again after a minute (`UNREACHABLE_SECONDS`), so a model that is down does not also wait on these requests at every try. A server that refuses a budget is asked once more, read only by the phrasing of its error: a context-length error that states the context and the prompt's size (vLLM, OpenAI, llama.cpp) gets the room the prompt leaves, for that call only (under 512: the error stands); an output limit ("max_tokens must be <= N", "at most N", "less than or equal to N", "the maximum … is N", "exceeds the maximum of N", "limit of N"; N may be written 8,192), with the budget named in the same sentence part before it and no rate, batch, request count or time next to it, is used and kept as the ceiling for the run; any other refusal that names the budget gets half, for that call only. The startup check prints the value that works, and says when the server stated no limit (then set `SCOUT_MAX_TOKENS` to the value it printed). **Timeouts.** A long answer at a large budget can outlast `SCOUT_REQUEST_TIMEOUT` (300 s; at ~84 tok/s that is ~25000 tokens). A planner turn that times out is retried by Q2's schedule (30, 60, 120 s), and each retry asks for less: what the server can decode within the request timeout (the fastest speed measured in this run, else 40 tok/s, `DEFAULT_TOKENS_PER_SECOND`) × 0.8, at most half the last budget, never below 4096. The long answer then ends cut off by the length limit instead of timing out again, and the turn goes on; the reduced budget is in the trace (`model_error.retry_max_tokens`). Once such a retry has finished where the larger budget timed out, every later turn of that run starts at what decodes within the request timeout at the speed measured so far × 0.85 (never below 4096, recomputed each turn, so an early estimate does not stick), and does not grow past it; a run that never timed out is never capped this way, and nothing of it is saved (a resumed run starts uncapped). To keep every answer within the timeout from the start, set `SCOUT_MAX_TOKENS` (e.g. 20000) or raise `SCOUT_REQUEST_TIMEOUT`. Per call kind, the budgets are one table, `BUDGETS` in `scout/budgets.py`; the vision eval keeps its own 2048 (`EVAL_TOKENS` in `evals/suites/vision.py`) so its results stay comparable.

### 4.3 Scout's SSH key

Skip this section for local browsing. For a manually provisioned VM, create the key before §5, install its public half in §5.4 and verify the host before connecting. Reuse an existing dedicated key if present. Never overwrite it.

Scout logs in to the browser VM with **its own dedicated key**, never with a password or with your personal keys:

```bash
mkdir -p ~/.ssh
ssh-keygen -t ed25519 -N "" -C "scout" -f ~/.ssh/scout_ed25519
```

Scout passes `-i <key> -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes` (and the host after `--`), so SSH never falls back to other keys or a password prompt, and never accepts a host key it does not already know, whatever `~/.ssh/config` says (`StrictHostKeyChecking no` or `accept-new` there change nothing for Scout). A problem shows up as an immediate, readable error rather than a run that hangs.

**A new VM's host key is added by you, once, after comparing fingerprints.** On the VM's own console (not over the network), print its key's fingerprint:

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

On this machine, see what the network presents and compare the two `SHA256:` values:

```bash
ssh-keyscan -t ed25519 -- <browser-vm> | ssh-keygen -lf -
```

Only if they are the same, connect once by hand and answer `yes` (`ssh -i ~/.ssh/scout_ed25519 -- scout@<browser-vm> true`); that writes the key into `~/.ssh/known_hosts`, and Scout's runs use it from then on. After a reinstall (a changed key), remove the old one first with `ssh-keygen -R <browser-vm>`, only after the same comparison. `python -m scout doctor` prints these commands with the real names (§11.1).

**A VM Scout manages (§5.7) needs none of this.** When no key at all is known for it, Scout reads its host key through the guest agent (the hypervisor's channel, which already controls the VM) and records it; when Scout rebuilds it, Scout generates the VM's host key itself and records it before the first boot. Both go into Scout's own `$SCOUT_HOME/known_hosts`, which is the sole source of trusted keys for a pinned address. Scout also passes the `@revoked` entries from the default user and system known-hosts files. It never changes your files. A key that changed in any other way still stops Scout, as above.

---

### 4.4 Local mode (no VM)

`SCOUT_WHERE=local` in `.env` (or `python -m scout run --where local …` for one task) runs every browser
operation on this machine instead of the browser VM. Nothing else changes: the same tools, gates, retries, task
record and library. The default is `vm`.

| | VM (`vm`) | This machine (`local`) |
| --- | --- | --- |
| Browsers | Brave on the VM over SSH (`research`, `research-tor`) | Brave here, in a visible window (`local-research`, `local-research-tor`); data in `~/.scout/profiles/` |
| Tor | The VM's tor service | A tor service here: `brew install tor && brew services start tor`. If it is not running, a task with Tor on stops; it never falls back to direct |
| Disposable desktop | Yes (rootless podman) | No: `desktop_open` says so and the task continues in the browser, where the vision tools still work |
| Hand-off (sign-ins, bot checks) | The noVNC live view | The Brave window on your screen |

Install Brave separately in the usual macOS Applications folder or make `brave-browser` or `brave` available on PATH on Linux. Use a graphical session with ports 9311 and 9312 reserved for Scout. The default local profiles persist between runs. The VPN route requires the VM. Local desktop access is a separate opt-in (§4.8–4.9).

What local mode gives up: pages run on your own network (they can reach your LAN and services on this machine);
sites see your address when Tor is off; downloads land here (still verified before the library); and on macOS local
profiles use a mock keychain. Treat the saved cookies and sign-ins as sensitive files without Keychain protection.
Sign in to sites you care about in the VM profiles instead.

Live check (2026-11-18, macOS, Brave): `browser_check.py local-research` (start, attach, page load) and a
DuckDuckGo search through `local-research` passed; an agent task with `--where local --no-tor` opened two
python.org pages in the local Brave, downloaded and verified a 12 MB zip and saved two library items (done in 8
steps, 14 claims verified); `desktop_open` refuses with the local-mode message. Tor through a local tor service
was not tried (no tor installed here).

### 4.5 The vault (site credentials)

Scout keeps the credentials of the sites it may sign in to in one encrypted file on this machine, the vault
(`$SCOUT_HOME/vault`, or `SCOUT_VAULT_FILE`; `SCOUT_HOME` defaults to `~/.online-scout`, mode 0700). The sign-in and sign-up tools use the vault (§4.6–4.7). Scout fills passwords in code and keeps them out of tool replies.

**Add a site.** The password is asked twice, without echo; with `--otp` the one-time-code seed is asked too (the
base32 key a site shows under "can't scan the code? enter it by hand"). A secret is never given as an argument or
an environment variable.

```bash
python -m scout vault add mybank --domain mybank.example --user me@mail.example [--otp] [--notes "…"]
python -m scout vault add mybank --domain mybank.example --domain mybank-login.example --user me --replace
python -m scout vault list            # site names and their domains only
python -m scout vault remove mybank
```

Each domain is kept as you type it (lower case, without a trailing dot; an international name such as
`münchen.example` in its ASCII form `xn--mnchen-3ya.example`), never widened. A page matches an entry when its host
is one of the entry's domains or a subdomain of one: `--domain mybank.example` covers `www.mybank.example` and
`accounts.mybank.example`; `--domain accounts.mybank.example` covers only that host and its subdomains. Only `http`
and `https` pages match, and never an address with a user name or a backslash before the host
(`https://evil.example\@mybank.example/`). A look-alike (`mybank.example.evil.net`, `myb4nk.example`) or a
neighbour under the same suffix (`evil.com.uy` for `mybank.com.uy`) never matches. Refused as domains: a single
label (except `localhost`), a public suffix by itself (`com`, `co.uk`, `github.io`), an IP address other than a
loopback one. A domain belongs to one entry only; a subdomain of it may have its own entry, which is then the
more specific match. Adding a site that is already there asks first; `--replace` skips the question.

**Where the key lives.** The file is AES-256-GCM with a random 32-byte key. The key comes from the first of these
that has one:

1. `SCOUT_VAULT_KEY`: the key as URL-safe base64, exactly as printed below (for a host with no keyring);
2. the OS keyring (macOS Keychain, Secret Service on Linux): service `online-scout`, account `vault-key`.

The first `vault add` makes the key and stores it in the OS keyring. Keep a copy somewhere safe (a password
manager): without the key the vault cannot be opened. Scout fails closed: when the vault file exists and no key is
found, or the key does not match, or the file was changed, it stops with an error and reads and writes nothing. It
never makes a new key for an existing file.

**A host with no OS keyring** (a headless Linux box): make a key and put it in `.env` (git-ignored), then add
sites as usual:

```bash
python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
# .env:  SCOUT_VAULT_KEY=<the printed key>
```

Anyone who can read `.env` can then open the vault, so keep `.env` private (mode 0600). To move the vault to
another machine, copy the file and supply the same key there (keyring entry or `SCOUT_VAULT_KEY`).

### 4.6 Signing in (`sign_in`)

When a task reaches the sign-in page of a site that is in the vault, the agent calls `sign_in` (with the entry's
name, or with none: the entry for the page's own domain). Scout's code does the rest; the model only learns
"signed in", or "not signed in" with the reason and what to do next. The tool omits credentials and notes. A site may still display an account name on later pages.

**What Scout defends against (the threat model).** The vault entry's own site is trusted with the credentials it
was given: a script on that site can read a field Scout filled, and Scout does not try to stop that. Scout defends
against three things: (1) typing or sending the credentials to any other site; (2) a secret reaching anything Scout
records or shows to the model; (3) a false outcome (reporting signed in when it is not, or failed when it is).
The guard is strict while a sign-in runs and light afterwards, so ordinary research after a sign-in is not slowed
or blocked.

1. **The domain check.** The page's real address (after redirects) must be on one of the entry's domains or a
   subdomain of one (the vault's rule, §4.5), over `https`; plain `http` only on a loopback host (`127.0.0.1`,
   `localhost`, a name under `.localhost`). The same holds for a frame that holds the form and for the address the
   form submits to. A look-alike, another site, a frame of another site or a form that posts elsewhere is refused
   before anything is typed, and kept as a denial hint (`sign-in-domain`). The check is made again at the moment of
   typing and of submitting, on the live page: just before each field is filled and before the submit, the page's
   address, the frame's address and where and how the form submits are read again (a page's own script can change
   them while Scout types, even from the user-name field), and each field is filled in the very page where Scout
   found it (a page a script navigated to is never typed into). A form (or its button, or the page's `<base>`) that
   opens its answer in another tab or window (`target="_blank"`, a window name, `_top`, `_parent`) is refused
   before anything is typed: a new tab is not watched the way Scout's own page is. From the first `sign_in` to the
   end of the task, a
   request from the browser that carries the password, a code or the seed to any other site (in its address, its
   body or any header, as typed or encoded in any way: percent-encoded once or twice, with `+` for spaces, as HTML
   entities or JSON escapes) is blocked, on every page and after every move to another site profile; so is each
   hop of a redirect (a site that answers the sign-in with a redirect to another site never gets the password
   there); so is a WebSocket whose address carries one. The browser itself
   sends every request: Scout never fetches one in its place (that would leave from your workstation, outside the
   VM and Tor). While a sign-in runs the guard is strict: a request to another site whose body Scout cannot read (a
   stream, a file part the browser leaves out) is blocked too, and a blocked request stops the sign-in. Afterwards
   it is light: such a body goes (an ordinary upload to another site), and only a request that does carry a secret
   is blocked and kept as a denial hint (`sign-in-domain`); when Scout cannot judge a request at all, it is blocked
   when it goes to another site. The guard watches Scout's own tabs and the tabs they open, never the tabs you had
   open in the browser. When a sign-in fails or is refused, the fields Scout filled are emptied at once, so a
   script of the page has nothing left to send.
2. **The site profile.** The browser moves to the site profile for the site (§6.1), so the sign-in is kept for
   later tasks. When there is none, Scout makes one for the entry's domains, named after the entry, based on the
   profile the task runs in, and says so (`state.site_profiles_made`). A task never leaves its Tor choice: when the
   only site profile for the site goes the other way, the sign-in is refused with the reason (add one for the
   task's route with `python -m scout profile add … --base research-tor`, or the reverse).
3. **The fields and steps.** Scout finds the user-name field, the password field and the form's submit button
   (`FIELD_RULES`, `SUBMIT_RULES` in `scout/signin.py`), and follows a sign-in in several steps (user name, Next,
   password; a one-time code), up to four submits. A form is submitted by its own button, or, when it has none,
   by the form itself with its own method and address (never by Enter, which would use a hidden default button);
   a form with any button (visible or not) that submits elsewhere or by GET is refused before anything is typed.
   A form with two password fields or a "new password" field
   (sign-up, password change), or two password fields outside any form, is not a sign-in and is refused. A sign-in
   form that would send the password or code by GET (no `method="post"`: the password would land in the address,
   where histories and logs keep it) is refused before anything is typed; a page whose script signs in without a
   form is fine.
4. **One-time codes.** A code step is a field marked `autocomplete="one-time-code"`, or named for a one-time
   code (otp, 2FA, MFA, passcode, verification code, security code, authentication code, authenticator (app) code,
   auth code, sign-in code, two-step, two-factor, 6-digit code, SMS code, Google Authenticator: never a bare "code",
   "token" or "verification"), and Scout types a code only into such a field when it is the only input of its form
   (a search box, a hidden field or a "remember this device" checkbox beside it do not count). A postal code, a
   promo code or a card's security code on the account page is not one. A code asked in several boxes (one digit
   each) is never typed: the task stops in a hand-off. With a seed in the entry (`vault add --otp`), Scout computes
   the current code and enters it. Without one, the task stops in a hand-off: *enter the code sent to you*
   (`python -m scout handoffs`, §12 "Running tasks"), with the page where to enter it; resume the task when done.
5. **CAPTCHAs and bot checks** are never solved: a page that shows one, before or during the sign-in, ends the task
   in a hand-off to you, at that page.
6. **Approvals.** The submit goes through the approval gate as a sign-in, which needs no approval in any mode. A
   sign-in form on a payment or identity page still asks you: a card or identity field anywhere on the page counts,
   in the page itself or in any of its frames (a sign-in form in a frame of a checkout page asks you). When Scout
   cannot read what is on the page, it does not sign in there. A vault entry whose name reads like a payment word
   (for example one with "pay" in it, as in `paypal`) makes every sign-in with it ask you as well: the approval
   gate reads the summary, which names the entry, and a payment word there means the person decides. That is on
   purpose (it fails closed); in `deny` mode or with no terminal such a sign-in is refused. Give such an entry
   another name (`vault add` under a new name, then `vault remove` the old one) if you want it to sign in
   unattended.
7. **The outcome.** Signed in: the password and one-time-code fields are gone and no error shows. Not signed in:
   the page shows an error, or Scout cannot confirm it. Judging is conservative: a field on the page after the
   submit that is a code field (by `autocomplete="one-time-code"` or the code wording above, in a form of its own or
   not) is never a success: it is a hand-off for the code when the entry has no seed or the field is not one Scout
   types into, else "could not confirm". Error words count only while a password or code field is still there,
   inside an alert box (`role="alert"` or `aria-live="assertive"`), inside an error or alert element (by its class
   or id) while a password or code field is there, or as a sign-in phrase such as "login failed", "incorrect
   password" or "account locked" anywhere: a dashboard that says "0 failed builds", or an informational box
   (`alert-info`, `alert-success`, `notice`...) that says "invalid", is a success. A
   failed sign-in is not retried in the same task: the next
   `sign_in` for that site is refused with the first reason, and `scout show` lists the hint (check the entry with
   `python -m scout vault add <site> --replace`, or sign in yourself through a hand-off). Anything that stops a
   sign-in after something was submitted (the page moved off the site, a later field could not be filled, the click
   failed) counts as that one failed attempt.

**What you see.** A note for each step on the terminal (`sign-in to mybank: signed-in`, a site profile made, a
move), and in the record only the site, the outcome and the reason (`state.sign_ins`). The credentials never enter
the task record, `events.jsonl`, the evidence, a page listing or a screenshot: every screenshot masks password,
one-time-code and user-name fields, and any field Scout filled; on a sign-in page (one with a password field, or a
page of a site `sign_in` used in the task) also e-mail fields and fields named for a user, login, e-mail, code,
2FA or verification, and the page listing shows only whether they are filled.

A site may still show them again by itself: the user name in a greeting, the password in the address it redirects
to, the code in a field. So the task keeps the secrets it used (the user name, the password, every code it
computed, the seed) in memory only, and replaces them with `[secret]` in everything written into the task folder or
the library (the task record each time it is saved, the trace, the evidence, the `--log` file, the playbook trace,
a campaign's archived transcripts and notes, library items) and in everything sent to the model (every role: the
planner, the report checks, the vision role, the sub-agents). Each secret is found in any mixture of encodings in
one pass (each character as itself, percent-encoded once or more, `+` for a space, an HTML entity, a JSON escape).
Only text is replaced, never the record's structure: its id, status, pause reason, approval mode, slot, Tor
choice, files, a step's tool and the messages' roles and call ids stay as they are; everything else is text, at any
depth (the approvals list in the state, a tool's arguments and results, a library item's extras), whatever its key
is called. A sub-agent of the task browses with the same guard and hides the same fields. A resumed task reads
them again from the vault for the sites it signed in to, and the request guard with them. A user name is replaced
only when it is distinctive (at least six characters, with something other than letters in it, such as an e-mail
address) and only as a whole word; a plain word such as `john` is left alone (it would blot out ordinary text). A
downloaded file is kept as it was fetched. Text a page draws is still in its pixels: a screenshot of a page that
prints your password in its text shows it there.

They do reach the browser profile like any sign-in (the site's own cookies, and whatever the browser itself keeps);
keep site profiles on the VM or under `SCOUT_HOME`.

**The limits that remain.** The entry's own site, and any script it runs, can read what Scout fills in (by the
threat model above). What is sent over an open WebSocket is not read, and a WebSocket a worker opens is not seen
(its requests are still watched). A tab opened with no link to Scout's page (not by Scout and not from one of its tabs) gets only the
browser-wide guard, which does not see redirect hops. After a sign-in, a body the browser does not let Scout read
(a stream, a file part left out) goes to other sites: it can only carry a secret if a script of the trusted site
put it there. A secret a page draws is still in a screenshot's pixels.

### 4.7 Signing up (`sign_up`)

`sign_up(site)` makes one account on a site, so a task can carry on where a site needs one. The model
only asks for it; Scout's own code makes a mailbox, fills the form, submits it, reads the confirmation link from
the mail and opens it. The model gets `signed_up: true`, or `false` with the reason and what to do next; never the
address, the password, the mailbox's credentials or the link.

**Where it may sign up.** On every site except the ones you exclude (empty by default):

```bash
SCOUT_SIGNUP_EXCLUDE=bank.example,mail.example.org     # in .env; their subdomains too
```

An excluded site is refused before anything is typed and before any mailbox is made, whether it is the site named
or the page the browser is on (`sign_up("bank.example")` on `accounts.bank.example` is refused when
`accounts.bank.example` is listed), and so is a form, or any of its submit buttons (hidden or not), that submits
to one. An excluded subdomain of the site is never reached later either: a page that moved there (a redirect, the
page after the submit), a confirmation link on it or one that redirects there, and any request carrying the new
password or the link's token to it (a 307 redirect, a script) is aborted by the request guard. A value that is not a domain stops every
sign-up with the setting and the fix. `scout show` lists the hint ("remove the site from `SCOUT_SIGNUP_EXCLUDE`").
`SCOUT_SIGNUP_DOMAINS`, the earlier allowlist, is retired: when it is still set, `run` and `resume` print a note
that it has no effect.

The page must be on the named site (the same domain rule as `sign_in`: https, plain http only on a loopback host;
the form, its frame and where it submits are checked again at the moment of each fill and of the submit). A page,
form or link off the site is a different refusal (`signup-domain`): open the site's own sign-up page instead.

**The mailbox.** `SCOUT_SIGNUP_MAILBOX`:

- `mailtm` (the default): a fresh temporary address from mail.tm's API, through Scout's HTTP client: with the
  task's Tor choice on, through Tor or not at all.
- `own`: your own mailbox. Mark its vault entry once (the password is asked with `getpass`; an app password if your
  provider asks for one):

  ```bash
  python -m scout vault add mail --domain mail.example.org --user you@example.org --mailbox-imap imap.example.org
  ```

  It is read over IMAP with TLS (port 993 unless you give `host:port`), INBOX read-only, and only messages that
  arrive after the sign-up count. IMAP cannot go through Tor, so with Tor on `own` is refused, never used directly.

Scout waits up to 5 minutes for the confirmation message, reading the mailbox every 10 seconds. Only a link on the
site's own domains (or their subdomains) that passes the `sign_in` domain rule (https, plain http only on a
loopback host) is opened, in the browser and in the site's profile; a link to anywhere else, or one that says
unsubscribe, cancel, delete or "not me" in any of its texts or its address, is never followed. Scout reports
`confirmed` only when it is sure: a link that does not open, a server error or a page that still asks for a code
is `unconfirmed` (a hand-off naming the mailbox); a 4xx answer or an error on the page is `failed`. A mailbox
answer Scout cannot read fully (a message without an id, an empty message, an IMAP command that fails) is an error
with the cause and the fix, never a message skipped.

**What stays with you.** A CAPTCHA, a required field Scout cannot fill truthfully (a name, a birth date, a phone
number, an address, a choice, anything else), a page that asks for payment details or an identity document, and a
terms box end in a structured hand-off before anything is submitted. Scout never invents personal data. To let
Scout tick a terms box, set `SCOUT_SIGNUP_ACCEPT_TERMS=yes`. A terms box is one that names terms, conditions,
privacy, a policy, a EULA or rules (a bare "I agree" is not); marketing, newsletter, age and residency boxes never
are: a required one is handed to you, an optional one stays unticked. The submit itself goes through the approval gate as a
`sign-up` (like any irreversible action: `auto` approves it within `SCOUT_AUTO_APPROVE_DOMAINS`, `ask` asks you,
`deny` denies it).

**The credentials.** The password is generated (24 characters, mixed). Before the form is submitted, the account
goes into the vault as an entry named after the site (`vault list` shows it with `sign-up pending`), with the
mailbox's own credentials; after the confirmation the mark is cleared and `sign_in` uses it like any entry. If the
site turns the sign-up down, the entry stays, marked `failed`. If the vault cannot be updated after the submit, the
outcome and the notice say so (the entry keeps its `pending` mark). Every value is filled by code, never recorded,
and scrubbed from everything Scout records or shows the model (§4.6), the address included; with `own`, your
mailbox's password is watched by the request guard too.

**One account per site.** The register `$SCOUT_HOME/signups.json` (beside the vault) keeps one entry per site
with its outcome and date: `confirmed`, `rejected-address`, `captcha`, `needs-person`, `unconfirmed`, `failed`, or
`pending` while one runs. Scout refuses to sign up again on a site with a vault entry ("use `sign_in`") or with
any register entry but a failure before anything was submitted, and never makes a second account to get around a
rejection, a limit or a ban. For this rule a site is broad: two domains are one site when one is the other or a
subdomain of it, or when they share a registrable domain (`www.example.org` and `accounts.example.org`), and every
entry of the site counts (any one that blocks, blocks). Under a hosting suffix where every subdomain has its own
owner (`MULTI_LABEL_SUFFIXES` in `scout/independence.py`: a blog platform's `alice.blogspot.com` and
`bob.blogspot.com`, `*.github.io` and the like), each subdomain is a separate site: an account on one never blocks
another. Your own mailbox's vault entry counts as well: Scout does not sign up on a site that shares its
registrable domain (with `mail.example.org` marked, `forum.example.org` is refused; the refusal says why and does
not point to `sign_in`). Credentials keep the exact rule of §4.6. Scout never clears the register:

```bash
python -m scout signups list                 # every site, its outcome and date
python -m scout signups mail example.org     # an unconfirmed sign-up: the mailbox's address and its site links
python -m scout signups remove example.org   # only when the site has no account from Scout
```

A register that cannot be read stops every sign-up, with the file and the fix.

**The live check.** The tests never call mail.tm. Before relying on it, run once (it makes one throwaway address,
reads its empty inbox and deletes it; one OK / FAIL line per layer):

```bash
python scripts/mailbox_check.py            # --tor: through Tor
```

### 4.8 Your own Linux desktop (V2 C11)

By default a task's desktop is the disposable container on the VM. `python -m scout run --desktop local --app gedit
"…"` (or `SCOUT_DESKTOP=local` in `.env` for new tasks) lets the task use **your own X11 session on this machine**
instead, for a step that needs one of your apps. Your files, accounts and other apps are there, so Scout is held
much tighter than on the VM. The task keeps its choice: `resume --desktop` and `--app` must match the record.

**What it can do.** Work in one app, the one it is bound to: `--app <name>` (the app's name as its windows give it,
case and a trailing `.app` ignored: `gedit`, `firefox`), or, without `--app`, the window in front when the model
opens the desktop, after you confirm it on the terminal ("Bind to it?"). The binding is to that app's process by
its pid and its start time, so a later process that reuses the pid is never taken for it. Scout then:

- sees only that app's windows: everything else in its screenshots is black (a window of another app on top of it
  too), and only that app's windows and titles are reported to the model;
- lists only that app's elements (over the accessibility bus), and only those you could see;
- acts only while the app is running, shows a window and is the app in front; otherwise every acting line is
  refused with the reason (bring the app to the front and Scout goes on; if it was closed, the model closes and
  opens the desktop again, which binds again);
- by default acts **through accessibility only** (pressing a button's action, focusing a field, inserting text
  into it): no real mouse or keyboard events. `SCOUT_COMPUTER_DRIVE=yes` in `.env` lets it post real pointer and
  keyboard events too (XTest), only at points inside the app's visible windows; a line that needs them without the
  setting is refused with that fix;
- with real events, checks before every one that the app is still bound and in front, clicks or scrolls only where
  the pointer really is (if it moved since Scout put it there, the line is refused), and types only while the X
  input focus is the app's own and the field with the focus is one you can see and not a password field. The window
  manager's and the X server's own shortcuts (Super, alone or in any chord; alt+tab; ctrl+alt+…; alt+F1–F12;
  alt+space) are refused before any key goes down;
- tells which app owns a window by the X server's own account (the X-Resource extension, built into Xorg), never by
  what an app claims about itself; a screenshot taken while a window appeared or vanished is all black.

**Mouse holds and typing on X11 and macOS.** With real input enabled, Scout checks for a blank spot in the
visible part of the bound app before asking you to approve a `hold mouse`. If it cannot find one, it refuses the
hold. If you decline the release, Scout looks again for a blank spot inside the app to release the button.
If the app changes and covers every blank spot, Scout still has to release the button. It warns that the
release may have activated a control. Check the screen before retrying. Prefer a single click or drag when possible.
Scout checks the keyboard focus before every character, so if the app moves focus to a password field mid-word,
Scout stops before sending the next character.

If you run Scout inside **tmux**, the tmux session must be attached: Scout asks tmux which terminals show it and
never binds to them (detached, or inside GNU screen, which cannot say, Scout does not use your desktop).

**What it never does there.** Open anything (`open` is refused: it would start another app), act in another app,
use the vision tools, type a password, solve a CAPTCHA. With the task's Tor choice on it is not opened at all (as on
the VM: what the app sends would not go through Tor). Every gate of the VM desktop still applies (§12, "What the
desktop gate asks"), and since this desktop is not disposable, Return on a terminal line Scout cannot fully know,
or on a fully known line that destroys work or stops the machine (`rm -rf src`, `git reset --hard`, `shutdown`),
asks you in every mode (deny mode: refused).

**You come first.** Scout listens (only listens) to your keyboard and mouse through XInput2. Any key, click or
scroll of yours, or a single pointer move, pauses it at once: what it holds is let go, the line it was on is
refused, and it goes on once you have been idle for 5 seconds (`person.IDLE_SECONDS`); a turn that came while you
worked runs none of its lines (they were written for the screen before you touched it) and the model gets the
screen as it is. **Press Escape twice within a second to stop the run** (the same clean stop as `scout stop`:
status `stopped`, "stopped by the person at the keyboard"; `resume` continues it). Scout's own events come from the
X server's XTest device and count as Scout's only when Scout has just posted them: input from a remote-control tool
that also uses XTest (a VNC server, for one) counts as yours. Without the input monitor Scout does not use your desktop at
all, and if the monitor dies mid-run the run stops.

**Packages** (Debian/Ubuntu): `sudo apt install python3-xlib python3-gi gir1.2-atspi-2.0 at-spi2-core`. Scout's
virtualenv sees them only when it was made with `--system-site-packages` (`python3 -m venv --system-site-packages
.venv`); otherwise `pip install python-xlib PyGObject` in it (PyGObject builds against the system's
`libgirepository1.0-dev` and `libcairo2-dev`). The session must be **X11** (Xorg): on a Wayland session Scout says
so and stops (Wayland, through the desktop portals, is C13, later); at the login screen choose an "Xorg" or "X11"
session. Accessibility must be on: GNOME, KDE, Xfce and MATE run at-spi2; on GNOME `gsettings set
org.gnome.desktop.interface toolkit-accessibility true` makes every app expose its tree.

**Checks.** `python -m scout doctor --desktop local` checks the session (X11, not Wayland), the X display, the
accessibility bus, the input monitor and `SCOUT_COMPUTER_DRIVE`, without binding or posting anything; a task with
`--desktop local` runs the same check at startup (a note). The live check, in your session (it starts the GTK
fixture, `deploy/desktop/fixture_app.py`, and asks you to move the mouse, bring another window to the front and
press Escape twice): `python scripts/local_desktop_check.py` (add `--drive` to check real events too).

### 4.9 Your own Mac (V2 C12)

On a Mac, `--desktop local` uses **your Mac** (Scout picks the backend by platform: `scout/computer/local.py`). It is
the same contract as your own Linux desktop (§4.8), with what macOS needs on top.

**Install the macOS extra** in Scout's virtualenv (PyObjC; it is not a required dependency, so nothing else needs
it): `pip install -e '.[mac]'` (it brings `pyobjc-framework-Quartz`, `-ApplicationServices`, `-Cocoa` and, on
macOS 14 and later, `-ScreenCaptureKit`). Without it Scout says so and does not use your Mac.

**Grant three permissions** to the app you run Scout from (Terminal, iTerm, your IDE: macOS gives a terminal's
permissions to every command run in it), in System Settings > Privacy & Security:

| Permission | Pane | What it is for |
| --- | --- | --- |
| Accessibility | Accessibility | the element table, pressing and typing into elements, and (with `SCOUT_COMPUTER_DRIVE=yes`) posting events |
| Screen Recording | Screen & System Audio Recording (Screen Recording before macOS 15) | the frames of the app Scout works in, and the windows' titles |
| Input Monitoring | Input Monitoring | your own keyboard and mouse pausing Scout, and Escape twice stopping it |

Turn the app on in each pane, then quit and reopen it. Scout only reads whether they are granted (by the preflight
calls, which show no prompt) and **never asks macOS for one**; without all three it does not use your Mac and says
which is missing, where to grant it, and the `open "x-apple.systempreferences:…"` command that opens that pane.

**What it does.** As on Linux: it works in one app, by `--app <name>` (`TextEdit`, `Safari`; the name in the menu
bar, or its bundle id, case ignored) or the window in front, which you confirm. The binding is to that app's
process by pid and start time (to the microsecond). Its frames are made from **that app's windows only** (another
app's pixels are never even read: ScreenCaptureKit with a filter of its windows, or Quartz's window capture), with
everything else black; while the app is in front its own menus in the menu bar are shown and listed too (press a
menu's title, then the item), never the Apple menu (Shut Down, Log Out, System Settings are not the app's). It acts
through accessibility only by default (`AXPress`, focus, inserting text); `SCOUT_COMPUTER_DRIVE=yes` lets it post
real Quartz events too, only inside the app's windows, each tagged as Scout's so the input monitor never takes them
for yours. Keys go to the app's own process only, and only while it is in front with its focused window on the
main display; macOS's own shortcuts (Spotlight, cmd+tab, Force Quit, lock, log out, Mission Control,
screenshots, input sources, ctrl+F1–F12, F11) are refused before any key goes down. Positions are in points and frames in your display's pixels (2 per point on a Retina display); only the
main display is used. The app you run Scout in is never bound (Terminal, iTerm, your IDE: found by its bundle and
by `TERM_PROGRAM`; when a terminal names itself but its app cannot be found, as from a detached server, Scout does not
use your Mac), and a password field (`AXSecureTextField`) is flagged and never read.

**You come first.** A listen-only event tap (it never blocks or changes an event) sees your keyboard and mouse: your
input pauses Scout at once until you have been idle for 5 seconds; **Escape twice within a second stops the run**.
Without the tap (no Input Monitoring) Scout does not use your Mac, and if the tap dies mid-run, or macOS disables it
for good, the run stops. Scout checks that the tap really hears the keyboard. While **Secure Event Input** is on (a
password field has the focus somewhere, or an app keeps it on, such as Terminal's "Secure Keyboard Entry"), macOS
hides the keyboard from every tap, so Escape could go unheard: Scout does not act until it is off.

**Checks.** `python -m scout doctor --desktop local` checks macOS, the extra, each permission (every missing one
named, with its pane), the tap and `SCOUT_COMPUTER_DRIVE`, without binding, capturing or posting anything. **The
live check**, on your Mac, from the app that has the three permissions:

```bash
pip install -e '.[mac]'
python -m scout doctor --desktop local        # every line OK (grant what it names first)
python scripts/mac_desktop_check.py           # says what it will do and asks; add --drive to check real events
```

It opens a temporary text file in TextEdit, binds to TextEdit, checks the frame (nothing outside TextEdit shown),
the element table, typing by element, a real click refused (with `--drive`: one inside allowed, one outside
refused), then a dialog with a hidden answer (its password field flagged, its text in nothing that came back; press
Cancel), then asks you to move the mouse, bring another app to the front and press Escape twice. Afterwards close
TextEdit's window yourself (Don't Save); the temporary file is deleted. `--no-person` and `--no-password` skip those
steps.

## 5. The browser VM

Choose one installation path. For a libvirt guest that Scout will manage, start at [§5.7](#57-scout-manages-the-vm-itself-v2-n13). For a guest you administer yourself, follow §§5.1–5.6. For later checks and upgrades, keep the [operator guide](../deploy/browser-vm/README.md) handy.

If an agent is helping, give it the intended path, the declared VM name and the checks you want. Keep private keys, tailnet login links, VPN values and browser data out of chat and Git. Review the target, downtime and recovery copies before authorizing a repair or rebuild.

### 5.1 Create the VM

Use a dedicated Ubuntu 24.04 guest on a host you control. The shipped libvirt declaration uses x86-64, 2 vCPUs, 8 GiB RAM, a 20 GiB OS disk and the default NAT network. Allow extra space for persistent profiles, container images and backups. Managed installations add a 40 GiB data volume.

- **Installer** — Use virt-manager or Cockpit and create a sudo-capable admin account separate from `scout`. A desktop is optional. Brave uses Xvfb on display `:99`.
- **Cloud image** — [Appendix A](#appendix-a-headless-vm-with-cloud-init) creates a key-only admin login and a guest-agent channel.

For a manual guest, leave the hypervisor settings empty or set `SCOUT_VM_MANAGE=off`. Set `SCOUT_WHERE=vm`, `SCOUT_VM_HOST` to the guest’s short tailnet name and `SCOUT_TAILNET` to the tailnet DNS suffix in the workstation’s private `.env`. Keep `SCOUT_VM_USER=scout` with the supplied installer. Its paths and services use that account.

### 5.2 Join the tailnet

In the guest, install Tailscale if needed, then join. Replace the example hostname with the short name from §5.1.

```bash
curl -fsSL https://tailscale.com/install.sh -o tailscale-install.sh
# Review the installer before running it.
sudo sh tailscale-install.sh
sudo tailscale up --hostname=browser-vm
tailscale status
```

Complete the login privately and approve the device if required. Leave Tailscale SSH off. Scout uses OpenSSH with unattended key login. Enable HTTPS certificates and restrict tailnet access to the VM **before setup**. The live view grants control of every window on that display without a VNC password. Setup uses the guest’s HTTPS port 443 for Serve.

### 5.3 Open SSH and install the admin key

On the guest console, ensure the SSH server is running and obtain the fingerprint.

```bash
sudo apt update && sudo apt install -y openssh-server
sudo systemctl enable --now ssh
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

On the workstation, use your own admin key for bootstrap. Keep Scout’s everyday key separate from sudo access. These Bash variables are examples for §§5.3–5.4. Replace them with your own values. For Appendix A, use the admin key already installed by cloud-init and skip `ssh-copy-id`.

```bash
VM=browser-vm
ADMIN=vm-admin
ADMIN_KEY="$HOME/.ssh/id_ed25519"
SCOUT_KEY="$HOME/.ssh/scout_ed25519"
ssh-keyscan -t ed25519 -- "$VM" | ssh-keygen -lf -
```

Compare with the console as in §4.3. Only proceed on a match. If password login is unavailable, install the admin public key through the console. Confirm the same fingerprint on the first connection.

```bash
ssh-copy-id -i "$ADMIN_KEY.pub" "$ADMIN@$VM"
ssh -i "$ADMIN_KEY" -o IdentitiesOnly=yes -- "$ADMIN@$VM" true
```

### 5.4 Run `setup.sh`

From the repository root in the same **workstation Bash shell**, copy the five deployment files and Scout’s public key to a private, fresh directory on the guest. The sibling directory layout matters for the desktop build. On reruns, wait for active tasks to finish first.

```bash
(
  set -eu
  admin_opts=(-i "$ADMIN_KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes)
  target="$ADMIN@$VM"
  stage=$(ssh "${admin_opts[@]}" -- "$target" 'mktemp -d /tmp/scout-install.XXXXXXXX')
  [[ $stage =~ ^/tmp/scout-install[.][[:alnum:]]{8}$ ]] || exit 1
  ssh "${admin_opts[@]}" -- "$target" "mkdir '$stage/browser-vm' '$stage/desktop'"
  scp "${admin_opts[@]}" deploy/browser-vm/{setup.sh,scout-browser} "$target:$stage/browser-vm/"
  scp "${admin_opts[@]}" deploy/desktop/{Containerfile,desktop-entry,desk-helper} "$target:$stage/desktop/"
  scp "${admin_opts[@]}" "$SCOUT_KEY.pub" "$target:$stage/browser-vm/authorized_keys"
  ssh -t "${admin_opts[@]}" -- "$target" "sudo bash '$stage/browser-vm/setup.sh'"
  ssh "${admin_opts[@]}" -- "$target" "rm -r -- '$stage'"
)
```

On failure, inspect the output and the staging directory as the admin. Correct the cause and repeat the block. The [installer](../deploy/browser-vm/setup.sh) runs as root and can be rerun.

| Step | What it does | Why |
| --- | --- | --- |
| Packages | Installs OpenSSH, `xvfb fluxbox x11vnc novnc websockify tor`, Noto and Liberation fonts. | A virtual screen, a window manager, the live view, Tor, and fonts so pages (including Greek and CJK) render correctly. |
| Brave | Adds Brave's signed apt repository and installs `brave-browser`. Skipped if Brave is already installed. | Brave is the default browser. |
| `scout` user | Creates the user with `~/profiles`, `~/run` and `~/logs`, and appends missing public keys from `authorized_keys`. | Browsers run unprivileged and separate from the admin account. |
| Helper | Installs the helper into `scout`'s own `~/.local/bin/scout-browser` and makes `/usr/local/bin/scout-browser` a link to it. | Starts, stops and reports profiles; its output is JSON so Scout can parse it. It runs as `scout`, so Scout updates it over its everyday ssh, without root (§5.7). |
| systemd | Adds `scout-xvfb` (`:99`, 1920×1080), `scout-wm`, `scout-vnc` (loopback `:5900`) and `scout-novnc` (loopback `:6080`), and enables `tor`. | These services start on boot. The view and Tor stay on loopback. |
| Tailscale | Runs `tailscale set --ssh=false` and `tailscale serve --bg --https=443 http://127.0.0.1:6080`. | Publishes the live view to the tailnet only, over HTTPS. |
| Desktop | Installs Podman, slirp4netns and uidmap, sets subordinate IDs and lingering, builds `scout-desktop` as `scout` when the sibling files are present. | Disposable sessions run without root. |
| Smoke tests | Starts and stops headless Brave on port 9399 with a temporary home. If the image exists, starts and stops a disposable desktop by container ID. | Tests launch and cleanup on the guest. |

Look for `ready: true`, successful stops and `Done`. Check for warnings about missing desktop files, Tailscale or Serve even if setup exits successfully. Verify the printed live-view URL from a trusted device. In the workstation shell, check the normal guest login and then the intended route with the [operator checks](../deploy/browser-vm/README.md#verify-from-the-workstation).

```bash
ssh -i "$SCOUT_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes \
  -- "scout@$VM" '.local/bin/scout-browser version'
```

### 5.5 The helper (`scout-browser`)

The helper runs on the VM as `scout`. Scout calls it over SSH:

```text
scout-browser start <profile> --port N [--browser brave] [--window W,H] [--locale L] [--timezone TZ]
                              [--proxy URL] [--extension DIR]... [--flag=--switch]... [--headless]
scout-browser stop <profile>
scout-browser status [profile]
scout-browser version
scout-browser desktop-list
```

| Property | Detail |
| --- | --- |
| Profile names | Must match `^[a-z0-9][a-z0-9_-]{0,39}$`. A profile's data lives in `/home/scout/profiles/<name>`. |
| Idempotent `start` | If the profile is already running on that port, the helper reports `already_running` and leaves it alone. |
| Launch | `--remote-debugging-address=127.0.0.1`, `DISPLAY=:99`, in its own process group, so `stop` cleans up every child process. |
| Output | One JSON object per call: `{"ok": true, …}` or `{"ok": false, "error": …}`. |

**Compatibility.** For `scout-browser` and `/usr/local/bin/scout-browser`, Scout prefers an executable `~/.local/bin/scout-browser`, falling back to the configured helper. A custom path is used as given. Check the effective copy with `version` (SHA-256, Podman and image availability) and `python -m scout doctor`. A manual update uses §5.4. The desktop image has a separate content hash and Scout can rebuild it on demand.

Desktop starts use `--require-id` so an old helper rejects the request before launch. Subsequent operations require the original full `--container-id`. If an old helper rejects these flags, upgrade it. For a parked desktop, use `python -m scout handoffs` and preserve downloads before release. A stopped container loses its contents.

### 5.6 How Scout attaches

When code calls `open_browser("research")`:

1. Scout runs the helper's `start` over SSH with the profile's settings.
2. Scout opens a tunnel: `ssh -N -L 127.0.0.1:<free local port>:127.0.0.1:<profile port>`.
3. Playwright connects with `connect_over_cdp` and works in the profile's default context, so saved sign-ins apply.
4. When the task ends, Scout closes **only the tabs it opened**, disconnects and closes the tunnel. The browser keeps running (`stop_on_exit: false`), so the next task starts warm.

### 5.7 Scout manages the VM itself (V2 N13)

Use this path only for a trusted hypervisor. Libvirt access gives the management account extensive control over guests, including root commands through QEMU’s guest agent. Scout only targets declared domains. Review [config/vms.yaml](../config/vms.yaml) and [config/browsers.yaml](../config/browsers.yaml) together. The CLI name `browser-vm` selects the declaration. `SCOUT_VM_DOMAIN` names the libvirt domain and also affects the default data volume name. `SCOUT_VM_HOST` is the guest’s SSH address.

**Prepare the hypervisor.** Use a dedicated key on the workstation. Skip generation if it already exists. Transfer only the public half to the hypervisor admin over a trusted channel.

```bash
ssh-keygen -t ed25519 -N "" -C scout-hypervisor -f ~/.ssh/scout_hypervisor_ed25519
```

On the hypervisor as admin, for a new account with the copied public key in the current directory:

```bash
HV_USER=scout-hv
sudo useradd --create-home --user-group --groups libvirt --shell /bin/bash "$HV_USER"
sudo install -d -m 700 -o "$HV_USER" -g "$HV_USER" "/home/$HV_USER/.ssh"
sudo install -m 600 -o "$HV_USER" -g "$HV_USER" scout_hypervisor_ed25519.pub "/home/$HV_USER/.ssh/authorized_keys"
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
```

For an existing account, append the key without replacing other entries. Use ordinary OpenSSH. If Tailscale SSH occupies port 22, configure a separate key-only OpenSSH listener and an SSH alias with its host and port. Keep your existing admin access. Verify the host fingerprint as in §4.3 on the actual port. From the workstation, connect once manually and verify the pool, NAT network and domain list.

```bash
ssh -i ~/.ssh/scout_hypervisor_ed25519 -o IdentitiesOnly=yes -- scout-hv@hypervisor \
  'virsh -c qemu:///system list --all && virsh -c qemu:///system pool-info default && virsh -c qemu:///system net-info default'
```

For rebuilds the hypervisor needs `virsh`, `curl`, `sha256sum`, GNU `stat`, `tar` and one of `cloud-localds`, `genisoimage`, `mkisofs` or `xorriso`. Verify that the pool and network are active. Optional `virt-customize` (guestfs-tools) can install the agent offline. Scout tries it directly, then via `sudo -n` if available.

**Start in report mode.** Set these examples in the workstation’s private `.env` alongside the guest settings in §5.1 and key from §4.3. Use your actual SSH alias, account and domain. For a different URI or pool set `SCOUT_LIBVIRT_URI` or `SCOUT_LIBVIRT_POOL`. A private alternate declaration can be selected with `SCOUT_VMS_FILE`.

```dotenv
SCOUT_VM_MANAGE=report
SCOUT_HYPERVISOR_HOST=hypervisor
SCOUT_HYPERVISOR_USER=scout-hv
SCOUT_HYPERVISOR_KEY=~/.ssh/scout_hypervisor_ed25519
SCOUT_VM_DOMAIN=browser-vm
```

```bash
python -m scout vm status browser-vm
python -m scout vm repair browser-vm --dry-run
```

Read each `OK`, `DRIFT` or `UNKNOWN` result. If an expected domain appears missing, check the URI, pool and domain spelling before continuing. A dry run can only plan from current evidence. **Explicit repair can rebuild even in report mode.** Back up the VM disks and private Scout state, save open work and arrange downtime. When ready, run `python -m scout vm repair browser-vm`. Recheck status, doctor and the [browser checks](../deploy/browser-vm/README.md#verify-from-the-workstation). Switch to `auto` if you want startup repairs. `off` disables the VM commands too.

**What repair can change.** Scout repeats checks after each action. When guest-agent recovery fails, Scout skips its fallback rebuild if SSH still works and there is no data disk. An explicit rebuild can still replace it. If the guest agent works, Scout first attempts to migrate its home. If it cannot reach the agent and no data volume exists, the replacement starts empty.

| Check | Repair (each idempotent) |
| --- | --- |
| The domain exists and runs | Starts it. Gone: rebuilds it (below) |
| Memory and vCPUs as declared | Shuts it down (2 minutes, then a hard stop), sets them, starts it |
| Guest agent | Try the installed agent, add a missing virtio channel and restart, then try offline installation with `virt-customize`. Rebuild is the last option when allowed. |
| The VM's host key | None known: read through the agent and recorded in Scout's own known_hosts (§4.3). A changed key stops: Scout never accepts it |
| ssh as `scout` with Scout's key, the key in `authorized_keys` | Installs the key as root through the agent |
| The helper's sha256 | Installs the repository's helper into `scout`'s `~/.local/bin` over Scout's everyday ssh (no root) |
| `/home/scout` on the data disk | Once: makes and attaches the data disk, stops `scout`'s processes, copies `/home/scout` and the tailnet's state there, checks paths, sizes, modes, owners and symlinks, saves the subordinate UID and GID ranges and mounts both copies over the originals. The OS disk keeps the originals |
| `setup.sh`'s packages and services, from this repository's files | Copies `deploy/browser-vm/` and `deploy/desktop/` with Scout's public key as `authorized_keys` (the files of §5.4, checked by their sha256 there) and runs `setup.sh` as root through the agent |
| Scout's ports on the VM's loopback only (rule 6) | Reported, never changed by itself |

**Deliberate rebuild.** Use `python -m scout vm rebuild browser-vm` only when replacing the OS is the goal. Ordinary `vm repair` can also rebuild a missing domain or fall back to a rebuild during agent recovery. Check available space for another OS disk, the base image and temporary verification copies. The pool must expose file identities and birth times to the hypervisor user through GNU `stat`.

1. Verify the pinned image by SHA-256 on download, after upload and on cache reuse. Scout stages a new OS disk and a private cloud-init seed. It retains older OS disks and generated host keys for recovery.
2. Scout installs a new host key from `$SCOUT_HOME/vm-keys/` and records its public key before first boot. Cloud-init provisions the `scout` account, public login key, guest agent and Tailscale. A completed data volume preserves the browser data, rootless Podman secrets and tailnet state. Site profile definitions remain on the workstation. Custom OS changes and a manual admin login do not carry over.
3. After successful cloud-init and mount checks, repair can run setup through the agent. Verify `vm status` again. A new data volume needs tailnet enrollment and any required PIA secrets. Check the actual tailnet name against `SCOUT_VM_HOST`.

**First enrollment without an admin login.** A fresh managed guest has locked passwords. Use the trusted hypervisor’s guest agent to run `tailscale up` as root. For example, on the hypervisor with the default domain and URI, request a short timeout so the login URL is returned for private use. Replace the hostname and domain as appropriate.

```bash
virsh -c qemu:///system qemu-agent-command browser-vm \
  '{"execute":"guest-exec","arguments":{"path":"/usr/bin/tailscale","arg":["up","--hostname=browser-vm","--timeout=10s"],"capture-output":true}}'
```

Use the returned numeric PID below. Repeat the status request if it reports `exited: false`. Once it exits, decode the captured output locally on the hypervisor. The URL can appear on stderr even when the command times out.

```bash
PID=1234  # replace with the returned PID
virsh -c qemu:///system qemu-agent-command browser-vm \
  "{\"execute\":\"guest-exec-status\",\"arguments\":{\"pid\":$PID}}" |
  python3 -c 'import base64,json,sys
r=json.load(sys.stdin)["return"]
print("exited:", r["exited"])
for k in ("out-data","err-data"):
    print(base64.b64decode(r.get(k, "")).decode(errors="replace"))'
```

Complete login and device approval, then check Serve as in §5.2. If setup finished with a Serve warning, run `tailscale serve --bg --https=443 http://127.0.0.1:6080` as guest root (the same guest-exec request with `"arg":["serve","--bg","--https=443","http://127.0.0.1:6080"]`). Verify the live view independently of VM status.

**Interrupted switch.**
Before shutdown Scout stages the new OS and saves the previous domain XML, power state and host-key pin
in the private `$SCOUT_HOME/vms.json` inventory. If the switch is interrupted, run `python -m scout vm repair`.
Scout checks the replacement disks and restores the previous definition and pin before removing the seed.
If recovery cannot be verified, keep the inventory, pending marker, disks and seed together for inspection.
If the replacement is still running and its guest agent is unavailable, inspect it at the hypervisor console.
Wait for cloud-init, setup and disk migration to finish. Restore guest-agent access or shut the guest down
cleanly and confirm it is off before rerunning `python -m scout vm repair`. Never force a power-off or
remove the pending marker. Rollback never escalates a slow clean shutdown to a power cut.
After a verified boot, a cleanup failure alone leaves the new VM in place.
The build requires successful cloud-init and both mounts. Only the uniquely named seed recorded in
`$SCOUT_HOME/vms.json` is removed, after checking ownership and live and persistent domain references.
A failed cleanup is reported and retried by `vm repair`. Treat a retained seed as private key material.

**Migration and recovery.** Both live and persistent definitions must point at the declared pool volume.
Only a disk created for the move can be formatted. Scout records the creation intent and then the new
volume’s file identity under `initializing` in `vms.json`. After interruption it defers attachment until
cloud-init finishes on a new build. Before retrying formatting it checks the recorded identity and verifies
every logical byte is zero. A disk already labelled `scout-data` follows the existing migration checks.
If creation stopped before identity recording, inspect and preserve the uncertain disk. Once confirmed
detached, move it aside in the pool and refresh the pool before retrying repair. If a recorded disk was
replaced, restore the original after preserving both copies. A completed move has a `complete` marker on the disk,
verified home and Tailscale bind sources and matching subordinate ID ranges. Scout can finish a staged switch
if the originals still match. An older installation with both binds intact can record its mappings with
`vm repair`. If a backup from an interrupted older migration exists, or Scout cannot verify both copies,
keep both disks and inspect them before continuing. An attached disk alone never proves a move finished.
An unreachable guest with an attached disk needs its guest agent restored before a rebuild. A missing domain
can boot from a completed data disk. On a fresh build Scout creates and attaches the data disk only after
cloud-init succeeds. Retry a failed image fetch with `vm repair`. If an earlier attempt left an unverified
volume, preserve it and check its contents before moving it aside or restoring a completed disk. Scout
never assumes a previously recorded volume is blank. With no data disk and no reachable guest a rebuild starts fresh, keeping
the old OS volume for recovery. Rejoin the tailnet and restore the PIA secrets (§7.4) if needed.

**Concurrent use.** Task registration holds a shared browser VM lease until the run ends. Disruptive repairs
take it exclusively. If a repair timed out while guest work continued, run `python -m scout vm repair` to
check that the work ended before starting another task. Failed setup reports its exit code. The detailed
log stays in the VM at `/var/lib/scout-setup/setup.log` (root only).

**Limits.** Scout defers disruptive changes while tasks are live. Starting a guest, installing a key and updating the helper can proceed. Coordinate other workstations separately. Review `$SCOUT_HOME/vms.log` for actions, reasons, durations and outcomes. Keep that file, `vms.json`, `vm-keys/`, `known_hosts` and any `vm-*.pending` marker private.

**When it runs.** In `auto` (the default), a failed or warning VM probe at task startup can trigger repairs within a 15-minute budget. Scout reruns probes after successful repairs. An interactive startup needing a rebuild pauses with `route-down`. Explicit repair or an unattended session can rebuild. `python -m scout doctor` reports drift under `vm-manage`. For an agent reading results, `python -m scout vm status --json` and `python -m scout vm repair --dry-run --json` provide structured output.

---

## 6. Browser profiles

[config/browsers.yaml](../config/browsers.yaml) defines hosts, launch settings and search defaults. The default browser is visible Brave at 1280×800, locale `en-US`, timezone `SCOUT_TIMEZONE` or UTC. The search order is DuckDuckGo, Brave Search, then Google, aiming for ten results with up to three pages per engine and pauses of two to five seconds.

| Profile | Where it runs | DevTools port | Route |
| --- | --- | --- | --- |
| `research` | VM | 9301 | Direct from the guest |
| `research-tor` | VM | 9302 | Guest Tor SOCKS on 9050 |
| `research-vpn` | VM | 9303 | Automatic VPN base, proxy 9110. Tasks use regional derivatives (§7.4). |
| `local-research` | Workstation | 9311 | Direct |
| `local-research-tor` | Workstation | 9312 | Workstation Tor SOCKS on 9050 |
| `local-test` | Workstation | Dynamic | Headless Chromium, stops on exit |

`SCOUT_WHERE=vm` selects the guest pair. `local` selects the workstation pair. An explicit profile in the diagnostic script selects that profile even if the configured location differs.

**Rules the loader enforces.** A mistake fails at load time with a `ConfigError` that names it.

- Every `ssh` host has a non-empty address.
- Every profile points at a known host.
- The browser is `brave`, `chrome` or `chromium`.
- No two profiles on the same host share a port.
- The window size is `[W, H]`.
- Every search engine name is known.
- `search.tor` is `ask`, `on`, `off` or `prefer`, and `on` requires a `tor_profile`.

**Adding a profile:** use one profile per account or site group, each with its own port. A running profile keeps the settings it started with. Stop it to apply changes (§12).

**Signing in to a site for a profile:**

1. Run `python scripts/browser_check.py <profile>`. The profile keeps running afterwards.
2. Open `https://<browser-vm>.<tailnet>/vnc.html`, find that profile's Brave window, and sign in as usual.
3. The session is saved in `/home/scout/profiles/<profile>` on the VM.

### 6.1 Site profiles

A site profile is a persistent browser profile for the sites you sign in to (V2 S1): a sign-in made in one task is
still there in the next, and sites with their own profile do not share cookies. Site profiles are personal, so
they are not in `config/browsers.yaml`: they live in `$SCOUT_HOME/site-profiles.yaml`
(`SCOUT_SITE_PROFILES_FILE` overrides it). `load_browser_config()` merges them in, so they work like any profile.

```bash
python -m scout profile add mybank --site mybank.example --site mybank-login.example --base research
python -m scout profile list
# Later, to remove the definition and keep the data:
# python -m scout profile remove mybank
```

- A site profile is a copy of its **base** profile (proxy, flags, locale, host…) with its own name, its own port
  (the first free one from 9400 on that host) and its own data. The base defaults to the non-Tor profile of the
  current `where` pair (`research`, or `local-research` with `SCOUT_WHERE=local`). A site profile based on a Tor
  profile (`--base research-tor`) goes through Tor.
- **Data:** on the VM the helper keeps it in `~/profiles/<name>` (one folder per profile, as for every profile);
  on this machine in `$SCOUT_HOME/site-profiles/<name>` (mode 0700), never in the repository. A site profile based
  on `local-test` stops its browser at the end of a task and keeps its data.
- **Sites** use the vault’s domain normalization (§4.5). A site includes its subdomains over HTTP or HTTPS. The most specific match wins. Direct, Tor and each VPN region can have separate profiles for the same site.
- The site-profiles file is checked when it is read (names, sites, base, ports 1024–65535): a mistake stops with
  an error that names the file and the profile.

**When a task uses one.**

- **Automatically:** when a task opens a page (`browser_open`) on a site of a site profile, its browser moves to
  that profile: Scout's tabs in the previous profile are closed (your own tabs are left alone), the tool result
  says so, and the record notes the move (`state.profile_moves`, an event `profile_move` in `events.jsonl`).
  It moves only to a site profile on the same host as the task's browser (a task never changes where its browser
  runs). Sub-agents do not move: they use the parent's profile (its slot, or where it has moved). A resumed task
  opens its browser in the site profile it last moved to, while that still exists and goes its route; otherwise in
  the default profile, with a note.
- **By hand:** `python -m scout run --slot mybank "…"` uses that site profile for the whole task. The slot is fixed
  per task, like the Tor choice: on `resume`, `--slot` equal to the record is ignored with a note, a different one
  is an error, and an older record without one takes it.
- **Routes** — A move keeps the browser’s host, route and VPN region. If the only matching profile uses another route, the browser stays put and Scout records the reason. Create a separate profile with the appropriate base, such as `--base research-tor`. A slot must name an existing site profile on a listed route. A fixed slot also keeps its VPN region.

**Signing in once:** put the site in the vault and let a task sign in (`sign_in`, §4.6): it moves to the site
profile (or makes one) first. Or start the site profile and sign in through the live view (on the VM) or the browser
window (local), as for any profile: `python scripts/browser_check.py mybank`. Or let a task hand the sign-in to you:
the task is then already in the site profile, and the sign-in stays there for the next task.

---

## 7. Tor on/off

### 7.1 The switch

For a task, explicit `--routes`, `--tor` or `--no-tor` wins, followed by `SCOUT_ROUTES`, then `SCOUT_TOR`. The user chooses once. A resumed task keeps the recorded list. Agents must ask when no choice is available and must preserve the order and allowed routes.

| `SCOUT_TOR` | Task routes |
| --- | --- |
| `ask` (default) | Ask once before starting. Without a terminal, supply an explicit choice. |
| `on` | Tor only |
| `off` | Direct only |
| `prefer` | Tor, then direct if allowed by the fallback rules in §7.3 |

**Standalone web_search and browser_check.py** select one profile. They do not implement a task’s ordered fallback. Without an explicit profile or Tor flag, `prefer` selects Tor first and only for that check. An explicit profile overrides the switch.

These are independent examples for an async caller. Supply an async `ask_user` callback or a configured profile where indicated.

```python
from scout.tools.search import web_search, TorChoiceRequired

await web_search("query", tor=True)          # through Tor
await web_search("query", tor=False)         # direct
await web_search("query", ask=ask_user)      # SCOUT_TOR=ask: calls ask_user() -> bool before searching
await web_search("query")                    # SCOUT_TOR=ask and no ask: raises TorChoiceRequired
await web_search("query", profile="jobs")    # an explicit profile overrides the Tor choice
```

`SearchOutcome.tor` identifies a configured Tor profile. Verify the exit separately below.

On the command line:

```bash
python scripts/browser_check.py --search "q"           # asks "Search through Tor? [y/N]" when SCOUT_TOR=ask
python scripts/browser_check.py --tor --search "q"     # Tor on
python scripts/browser_check.py --no-tor --search "q"  # Tor off
```

In `ask` mode without a terminal, explicit profile or Tor flag, the check exits with code 2.

### 7.2 What the Tor profile does

The `research-tor` profile configures Brave to proxy web requests through the VM’s Tor service.

| Protection | How it is achieved |
| --- | --- |
| Traffic exits through Tor | `--proxy-server=socks5://127.0.0.1:9050`. Tor listens on the VM's loopback only. |
| DNS resolution | `--host-resolver-rules="MAP * ~NOTFOUND , EXCLUDE 127.0.0.1"`: Brave cannot resolve names locally, so every hostname is resolved by the Tor exit. |
| WebRTC policy | `--force-webrtc-ip-handling-policy=disable_non_proxied_udp` (and the older spelling of the same switch). |
| Disable QUIC | `--disable-quic`. |
| Less distinctive | Time zone `UTC`, as Tor Browser does. |

For a proxied profile, `browser_check.py` asks `check.torproject.org` and prints the exit address. It requires a confirmed Tor exit only for proxies containing `:9050`. Keep that output private. Use the dedicated VPN check in §7.4 for PIA.

**What it hides and what it doesn't:**

- It hides the VM's public IP address from the sites visited and from the search engines.
- It is **not** Tor Browser. Brave's fingerprint isn't uniform across users, and a site can still recognise repeat visits from the same profile.
- For stronger separation, wipe the profile between tasks (§12).
- Never sign in to personal accounts in the Tor profile.

**Why not Brave's "Private window with Tor"?** It is a menu feature that automation (CDP) cannot open or drive reliably. The system `tor` service uses the same Tor network and gives Scout full control.

### 7.3 Routes (V2 N1), route notes (N3) and API recipes (N11)

A task may list more than one route, in the order to try them: `SCOUT_ROUTES=tor,direct` (or `run --routes tor,direct`). `SCOUT_TOR` is its short form: `on` = `tor` only, `off` = `direct` only, `prefer` = `tor,direct`, `ask` = Scout asks once per task "Routes for this task, in the order to try them" (an empty answer or `n` = direct, `y` = tor). The routes are kept in the task's record from its first run to its last: `resume --routes …` (or `--tor`/`--no-tor`) must match it. A record written before N1 (`"tor": true/false`) loads as `tor` / `direct`.

| Route | How a request leaves | Its check when a run starts |
| --- | --- | --- |
| `tor` | SOCKS5 with remote DNS over an SSH tunnel to the tor service of the Tor profile's host | The SOCKS5 greeting through the tunnel (as `scout doctor`); nothing is sent through it |
| `vpn` | V2 N2: an HTTP proxy (the host name in CONNECT: nothing resolved here) over an SSH tunnel to the VPN container on the VM, which leaves only through PIA (§7.4) | The container ensured (started or pulled when needed, its tunnel up), then one CONNECT through the SSH tunnel to the proxy's own loopback; nothing reaches another site |
| `direct` | HTTP tools leave from the workstation. A direct browser leaves from its own host. | Nothing to open: always available |

**How a route is chosen.** Scout opens the listed routes that passed their checks and uses the first one that works for each host. A connection failure or an explicit refusal of Tor or VPN exits can move a GET, HEAD or OPTIONS request to the next listed route. An ambiguous refusal, a bot challenge or a legal restriction stops fallback. A 429 pauses the host across routes for its Retry-After period, or 60 seconds when none is given. A 503 with Retry-After keeps its maintenance delay. An explicit `retry-leads --early` can recheck that outage while a 429 still blocks requests. On direct-only tasks an explicit subscriber-only document counts toward the two-file refusal limit. A bot challenge still stops the host. Scout never automatically retries a POST or follows a redirect that would repeat its body.

The task keeps route verdicts in `route_verdicts`. Success lasts six hours and a failure normally lasts 30 minutes. On a Tor connection error Scout checks the SOCKS listener again to distinguish a lost tunnel from an unreachable destination. With only Tor listed, tunnel loss pauses the task as `waiting` with reason `route-down`. Resume it when Tor is back. Lead replay checks previously unavailable routes again and preserves current host verdicts.

A fixed `--slot` may use any route the task lists. The browser stays on the slot’s route and VPN region. If that route fails its startup check, Scout pauses and checks it again on resume. The HTTP tools retain the task’s original route order.

**The browser** normally uses the first listed route with a profile and a successful check (`research-tor`, a regional derivative of `research-vpn`, or `research`). With `SCOUT_WHERE=local` there is no vpn browser profile (the VPN runs on the VM only): the browser takes the next listed route, and the tools' HTTP still goes through the VM's VPN. **The desktop container and your own mailbox (IMAP)** can only go directly: they are used only when the task lists `direct`.

**Route notes (N3).** When a run ends, what it learned about each host (the route that worked or failed there, a 429's requested spacing, paths that were not there, hosts that refused files) is kept in `$SCOUT_HOME/route-notes.json`, with a confidence that halves with time (a failed route after 3 days, a working one after 14) and is dropped below 0.2. A later task that meets the host (a search result, a page, a download) gets those notes as a hint for the model; a note about a route the task does not list is shown as not usable. Notes are advisory. A historical wait never blocks a new task. Refusals keep their observation time across saves and continuations. Scout removes registered secrets before shortening text and omits notes with sensitive host or path keys.

```bash
python -m scout routes show                 # every host's notes, with confidence and age
python -m scout routes show example.org     # one host
python -m scout routes forget example.org   # remove a host's notes
```

**API recipes (N11).** Many pages (catalogues, dataset portals, search pages that build themselves in the browser) load
their data from a JSON API behind the page. While Scout's browser shows a page, the JSON calls of Scout's own tabs are
kept in memory (never your own tabs; cookies, `Authorization` and token-like fields dropped at once; nothing written).
When the model calls `api_query`, the extractor role proposes a recipe (the endpoint, what each parameter means, where
the results are); Scout checks it against what was captured, then verifies it: the values the page used must give the
items the page shows, and the next page (or another sort) must give a different answer. A verified recipe is then
replayed on the task's routes. Verification and replay use **GET only**. Direct requests carry no cookies or
authentication and stop at the first response, including redirects. A 401 on a call that originally carried
credentials can trigger a same-origin request inside Scout's own page. Both paths reject redirects. Bot checks
and refusals stop API use of the host for the task. Rate limits expire after the current wait.
Capture and replay accept up to 16,000,000 decoded bytes per answer. Scout reads identity responses with a
bounded Content-Length through Playwright. For compressed, chunked or unknown-length fetch and XHR GETs,
Scout counts Chromium's decoded bytes and reads the completed answer from the bounded inspector buffer only
when it fits. Missing headers, failed loads, evicted bodies and size mismatches are skipped. Passive capture
makes no extra request. Each runner keeps at most two listing observers, detaching the oldest as popups open.
Scout hints at `api_query` only for eligible GETs returning lists of objects. The hint precedes long page listings
so it survives clipping. On dynamic listings Scout allows up to three seconds for requests and rendering
on open and after a sort action. Visible sort controls and a short preview precede the full element list.
Scout prioritizes sorting widgets over repeated links. A radio can take its visible label from an
unambiguous adjacent label even when the page has no matching radio ID. After a sort, Scout waits for
a changed listing and a fresh matching response before suggesting an API query.
While a sort is pending, use `browser_read` to refresh the page. Scout refuses API replay
until the sort settles. It checks the first five results in order, or all results for a shorter answer.
For ranked results, choose the requested order with the page's own control first. Use `browser_read` if
the page is still loading. Then call `api_query` without parameters to keep the filters and sort of the
latest matching request, even when an earlier request finishes later. Use the returned `next_parameters`
for further pages. For a report-only ranking, Scout is prompted to finish after verification and the required
rigor checks. Explicit requests to file items still apply. Learning and parameter-free replay on a captured
listing both check the leading items in order, preferring visible identifiers over titles. Scout skips
prefetched pages whose items do not match and retains the recipe if no capture matches. A changed set of request
fields requires fresh verification.
Replay reads a bounded stream and keeps rate-limit headers even for oversized answers.
Scout keeps captures with their original
document and reuses the values from one matching listing request before applying explicit parameter changes.
The step summary shows whether Scout learned or reused a recipe and whether it ran directly or in the page.
Verified recipes are kept per site in
`$SCOUT_HOME/api-recipes.json` (templates only: never your search terms), and one that worked in two tasks is offered
to the model when its site comes up; a recipe that stops fitting the site is dropped and learnt again. Nothing to set.

```bash
python -m scout recipes list                  # every recipe, by site, with its confidence and the tasks it worked in
python -m scout recipes show example.org      # one site's recipes in full
python -m scout recipes forget example.org    # remove them (learnt again from the site's pages)
```

### 7.4 The vpn route: PIA on the browser VM (V2 N2)

The `vpn` route sends a task's requests through PIA (Private Internet Access). PIA runs on the browser VM in
containers of its own (gluetun, rootless podman, the image pinned by digest), one per region in use
(`scout-vpn-<region>`), each in its own network namespace and reachable only as an HTTP proxy on the VM's
`127.0.0.1`. The automatic proxy uses port 9110. [scout/vpn.py](../scout/vpn.py) reserves 9111–9198 and 7110–7399 for regional proxies, 9211–9298 and 7410–7699 for their DevTools ports. Scout’s tools reach the proxy through SSH. The guest browser uses it directly in a profile derived from `research-vpn`. The VPN flags also remove Chromium’s implicit loopback bypass.

**Create the two Podman secrets once.** Use a private, interactive workstation terminal in the repository root with the Python environment active. This example uses Scout’s configured SSH target, including any managed pin. Check the printed target before typing your PIA username (`p` followed by digits) and password. Each value goes to Podman over SSH stdin. Never paste credentials into chat or put them in `.env`.

```bash
python - <<'PYTHON'
import getpass, subprocess, warnings
from scout import vpn
from scout.browser import hosts

warnings.simplefilter("error", getpass.GetPassWarning)
host = vpn.vpn_host()
print("Guest:", host.target)
ssh = ["ssh", *hosts.SSH_OPTS, *host.ssh_opts, "--", host.target]
subprocess.run([*ssh, "podman secret ls"], check=True, stdin=subprocess.DEVNULL)
for name in ("openvpn_user", "openvpn_password"):
    value = getpass.getpass(name + ": ")
    if not value:
        raise SystemExit("Empty value, stopping")
    subprocess.run([*ssh, "podman secret create " + name + " -"], input=value.encode(), check=True)
    del value
PYTHON
```

If one name already exists, create only the missing one by editing the tuple. To rotate a value, first finish tasks and stop and remove affected VPN containers. As the guest’s `scout` user, remove only the intended secret (for example `podman secret rm openvpn_password`) and recreate it before the next task. Scout’s normal VPN checks inspect secret names. Gluetun reads the mounted values inside its container.

**What Scout does by itself.** At the start of a run that lists `vpn` (and before a browser on that route starts),
Scout chooses the task's region (below) and checks its container: the image is pulled when it is missing (about a
minute, said with its time), the container is started when it is missing, stopped or runs another configuration
(its label is a hash of the image and the settings), and Scout waits up to 90 s for the tunnel. Containers stay
running between tasks; at most 3 run at once: when another region is needed, one no live task uses is removed (a
stopped one first, then the least recently used), never one a live task uses (the new task then goes by its other
listed routes, or waits with `route-down`). A failure is
named with its cause and fix: wrong credentials (`AUTH_FAILED`), no TUN device, podman missing, the image not
downloadable, an unknown region. With the vpn alone, a vpn that cannot be used stops the task (`waiting`,
`route-down`); with `vpn,direct` (or `vpn,tor`) the run goes on by the next listed route, and says so.

**Fail closed.** When the tunnel drops, gluetun's firewall blocks the container's own traffic: requests through the
proxy fail, and the host moves only to the task's next *listed* route (never to one it does not list). Gluetun's
health check reconnects by itself, usually within a minute or two.

**The region: Scout chooses it.** Each task gets one region, kept in its record from its first run to its last, so a
resumed task, its sign-ins and its site profiles keep one exit country; gluetun's reconnects stay inside the region
(a reconnect changes the server, never the country). The run's start says which region and why. The rules, the first
that applies deciding: your `SCOUT_VPN_REGION` (one PIA region name, e.g. `SCOUT_VPN_REGION="DE Frankfurt"`: your
override, it always wins; any of the 215 names the pinned gluetun image knows, case ignored, else it is refused with
the closest names); the task's own region; the region of the task's `--slot` (a site profile based on one region's
profile); a region the model asked for before the route first opened; PIA's region in the VM's own country, else the
nearest one (Scout learns the VM's country once, by one request from the VM to an address-echo service; only the
country and a rounded position are kept, in `$SCOUT_HOME/vpn.json`, never in a task's record: it says "chosen by
proximity"); else gluetun's automatic choice connects once, and the country it reports gives the task's region, whose
own container is then used (a task never runs on the automatic container, whose country changes at each reconnect).
Every region has its own two ports on the VM, for good. **The model may ask for another region** (the tool
`vpn_region`, only in a task that lists vpn, never in a sub-agent): when a page says it is not available in the
current country, or the task is about one country's content; at most 2 changes a task, each recorded with its reason,
and counted only once the new region's container is up. If the task already has a VPN browser, Scout opens a
guarded tab in the new profile before closing the old session. If the switch fails, Scout keeps the old session and releases
any reservation it acquired solely for the failed switch. A region change is never a way around a site that
refuses the VPN: a 403, 429 or 451 to the vpn browser marks the host, the browser does not open it again on the vpn in
any region, including on a redirect. A VPN refusal can move HTTP tools to another listed route. Bot challenges, 451s and active waits stop
fallback. The shipped VPN profile sends loopback page requests through the proxy too. Restart existing VPN browsers
to pick up the new launch flag. At most 3 VPN containers run on the VM.
Scout starts one at a time there (a lock on the VM, for every Scout process) and never removes one a live task or
another Scout process is using. Each client holds a shared lock on the VM over SSH for each container in use.
This also protects tasks whose clients have separate Scout homes. Closing the connection releases the lock.

**How to check.** Both variants send a direct request from the guest to an IP echo service to compare with the VPN exit. Skip this check unless direct access is authorized. Start with `--no-down`. The full test deliberately drops the tunnel. Reserve it for an idle guest.

```bash
python scripts/vpn_check.py --no-down
python scripts/vpn_check.py --no-down --region "UK London"
python -m scout doctor --task "${TASK_ID:?set TASK_ID to a VPN task ID}"
# Optional full test on an idle VM
# python scripts/vpn_check.py
```

The check reports countries and compares the VPN exit with the VM’s own address. The full test also takes down `tun0`, verifies a request fails and checks recovery in the same country. To inspect containers on the guest as `scout`, use `podman ps -a`. Only after confirming a VPN container is idle, stop it and remove it by its exact name. Scout recreates it when needed.

---

## 8. Verification, step by step

Start with the offline checks in §4.1. The other checks below contact live services. Choose only the ones appropriate to your deployment and approved routes. Keep diagnostics private as they can include hostnames, addresses, public key comments and model replies.

| # | Command in the activated environment | What to check |
| --- | --- | --- |
| 1 | `python -m scout models --json`, then `python scripts/check_connection.py` | Confirm the server and selected model or proxy aliases. Expect reachable, models, chat, tool calling and image input to pass on a multimodal service. See below for exceptions. |
| 2 | `python -m pytest -q` | Optional full offline regression suite with Chromium. |
| 3 | `python -m scout doctor --where vm` or `python -m scout doctor --where local` | Inspect the planner abilities and the selected browser host. A VM also needs working SSH and the helper. Open its private live view from §5 to confirm access. |
| 4 | `python scripts/browser_check.py local-research` or `python scripts/browser_check.py research` | **Direct browsing** on the workstation or VM respectively. Expect start, attach and a page load from example.org. |
| 5 | `python scripts/browser_check.py --no-tor --search "Python documentation"` | **Direct search** using the configured browser location. Look for actual results. |
| 6 | `python scripts/browser_check.py research --capture` | **Maintainers only**. Overwrites scrubbed search fixtures using the direct VM profile. Skip on a fresh install. |
| 7 | `python scripts/browser_check.py --tor --search "Python documentation"` | With Tor installed on the selected host, expect `Tor exit: yes`. A search block can still follow. |
| 8 | `python -m evals.run --repeats 3` | Optional model benchmark. Read each verdict in `results/<timestamp>/summary.md`. A completed report can exit 0 with failing suites. |

**Interpreting the checks.** The models command reads the list and cached results. Doctor and task startup can make model calls to probe missing abilities. The connection script's unauthenticated root request accepts any HTTP status. Its three inference checks request 512 tokens each. Inspect the returned text and tool name. A failed image check gives exit 1 even if text and tools work. A separate `FAIL strata pin` alone does not affect the exit code. The comparison needs Strata metadata and a previously measured model.

An explicit browser profile wins over the script's Tor flags. The check script does not implement a task's ordered routes. For Tor-only use, skip direct checks and use step 7. Check the printed search and capture results even when the script exits 0. For a deliberate capture, configure `SCOUT_SCRUB_PLACES` and `SCOUT_SCRUB_REGIONS` first, inspect every changed file (including `*_blocked.html`) and rerun pytest before sharing anything.

**First task.** For an approved direct connection with local Brave, try a bounded public read in a fresh profile without accounts. For the VM change `--where local` to `--where vm`. For Tor only change `--routes direct` to `--routes tor`.

```bash
python -m scout run --where local --routes direct --approvals deny --max-steps 8 --task-minutes 5 \
  "Read https://example.org/ and report the page heading and source URL."
```

Use `python -m scout show <id>` with the printed task ID. Check the recorded tools and the report against the page. A task may use HTTP without opening Brave, which is why the browser test is separate. A waiting task has a pause reason (§12). The `deny` mode still allows network reads, local writes and eligible vaulted sign-ins.

---

## 9. Reference results

These historical measurements describe one deployment. Use the current eval report and thresholds to assess another build.

### Model: eval gate

Model `qwen3.8-flash-next-unsloth-ud-q4_k_xl`, `direct` routing, 3 repeats, 932 s wall time.

| Suite | Cases | Pass rate | Median latency | Threshold | Verdict |
| --- | --- | --- | --- | --- | --- |
| tool_calling | 27 | 100% | 9.1 s | ≥ 90% | PASS |
| extraction | 9 | 100% (score 1.00) | 9.2 s | score ≥ 0.90 | PASS |
| agent_loop | 6 | 100% (score 1.00, 7 steps avg.) | 45.2 s | ≥ 80%, score ≥ 0.90 | PASS |
| vision | 21 | 100% | 9.7 s | ≥ 70% | PASS |
| speed | 9 | 100% | 11.1 s | first token ≤ 8 s, decode ≥ 15 tok/s | PASS |

All four roles passed on the reference server.

Speed in detail. These are first runs; repeats of an identical prompt are served from Strata's prompt cache.

| Prompt | Time to first token | Decode |
| --- | --- | --- |
| Short | 0.2–1.7 s | ~36 tok/s |
| 8k tokens (new) | 9.8 s | ~26 tok/s |
| 24k tokens (new) | 21.6 s | ~36 tok/s |
| 8k / 24k (cached) | ~0.3 s | ~26 / ~35 tok/s |

An earlier run, before a vision update on Strata, scored 86% on vision and took 2659 s.

### Browsers

| Check | Result |
| --- | --- |
| Start + attach through the SSH tunnel | 0.9–1.8 s (Brave, Chrome/157) |
| Page load | 0.1 s warm; ~25 s on a profile's first run |
| Live view | HTTP 200, tailnet only |
| DuckDuckGo | 10 results per page, not blocked |
| Brave Search | 18 results per page, not blocked |
| Google | 6 results over 2 pages, cookie consent declined automatically, redirect links resolved |
| Full chain (asked for 25) | 25 results in 8 s (DuckDuckGo 14 + Brave 11); Google not needed |
| Tor: exit address | A confirmed Tor exit, different from the VM's own address |
| Tor: WebRTC | No address candidates, no leak |
| Tor: engines | DuckDuckGo 10 results, Brave Search 19, Google blocked by a CAPTCHA and skipped |
| Tor: ask mode | The prompt appeared, the answer "y" selected the Tor profile, and the search ran through a Tor exit |

---

## 10. Security model

| Surface | Exposure | Control |
| --- | --- | --- |
| Model API | Reference deployment uses tailnet HTTPS. Other endpoints follow your configuration. | Keep tokens private and check upstream data handling. Task routes do not proxy inference. |
| Brave DevTools ports (9301, 9302, …) | VM loopback only | Reachable only through Scout's SSH tunnel. Whoever holds this port fully controls that browser. |
| VNC `:5900` / noVNC `:6080` | VM loopback only | Published by `tailscale serve` to the tailnet, over HTTPS. **VNC has no password**, so anyone on the tailnet can see and use the browsers. Keep the tailnet to your own devices, or restrict the VM with Tailscale ACLs. |
| SSH to the VM | Tailnet (and the libvirt NAT network) | Key-only for `scout`. Scout's key is used for nothing else. |
| Tor SOCKS `:9050` | VM loopback only | Only the VM's own processes can use it. |
| The vault (`$SCOUT_HOME/vault`) | This machine only, outside the repository | AES-256-GCM, mode 0600; the key in the OS keyring (or `SCOUT_VAULT_KEY` in the private `.env`). Nothing prints a secret; `vault list` shows site names and domains only (§4.5). |
| Committed test fixtures | Public, with the repository | Scrubbed: no scripts, session tokens, coordinates, IP addresses, or configured place names and region codes. A test enforces this. |

**Choices made on purpose:**

- The `scout` user has no sudo and no password.
- Manual installation uses an administrator. Managed provisioning uses the separate hypervisor configuration in §5.7.
- Only dedicated sign-in and sign-up tools fill site passwords (§4.6–4.7). A CAPTCHA needs a person.
- Search engines are told to **reject** non-essential cookies (Google's "Reject all").

---

## 11. Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Import error or missing command | Wrong interpreter or incomplete installation | Activate §4.1's environment in the source root. Check `python -V` and rerun the editable install. |
| Chromium executable missing | Browser binaries are separate from the Python package | Run `python -m playwright install chromium` in the same environment. For local live tasks install Brave too. |
| DNS error or connection refused | Wrong endpoint, service stopped or private network down | Check the router and effective base URL, listener and any required tailnet. Loopback always means the machine running the client. |
| HTTP 401/403 | Key refused | Check exported overrides and the appropriate key. With LiteLLM, the proxy master key and the upstream key are separate. |
| HTTP 404, HTML instead of a list, or no models | Wrong prefix, unsupported discovery or no model loaded | Check §3 and inspect `python -m scout models --json`. Use a Chat Completions endpoint with a model listing. |
| No tool call or unsupported parameters | Incompatible chat template or API | Check support for tools, `max_tokens` and `temperature`. Configure a compatible backend, then refresh cached abilities (§12). |
| Empty answer with `finish_reason=length` | Reasoning consumed the answer budget | Adjust the engine's reasoning settings or model. Increasing the global ceiling cannot enlarge the connection script's fixed 512-token check. |
| Context overflow | The prompt and answer do not fit together | Set a smaller `SCOUT_MAX_TOKENS` (at least 512) or use a larger runtime context. A smaller output budget cannot fit a prompt already over the limit. |
| A note says "STRATA_MODEL=… is not served: this run uses …" | The Strata variant changed, or a gateway loaded another model | Nothing for the run (it uses the model served). To keep it, set `STRATA_MODEL` to the id the note names (`python -m scout models` lists them) |
| `ssh …` hangs, printing "Tailscale SSH requires an additional check" | Tailscale SSH is on for that machine | On the VM, run `sudo tailscale set --ssh=false` (Scout uses OpenSSH). On other hosts, open the link and approve. |
| `Permission denied (publickey)` as `scout` | `authorized_keys` was not installed | Rerun §5.4 with `deploy/browser-vm/authorized_keys` in place |
| `Connection refused` on port 22 | No SSH server (Desktop install) | `sudo apt install -y openssh-server` |
| `Host key verification failed` | First connection, or the VM was rebuilt | Stop and compare fingerprints through the trusted channel in §4.3 before changing any trust entry |
| `ConfigError: … needs an address` | `SCOUT_VM_HOST` is empty | Set it in `.env` |
| `TorChoiceRequired` | `SCOUT_TOR=ask` and nobody answered | Pass `tor=True/False` or an `ask` callback, or use `--tor` / `--no-tor` |
| `browser_check`: start fails with "profile name" | The name breaks the helper's rule | Lowercase letters, digits, `-` and `_`; at most 40 characters |
| `browser_check`: the tunnel times out | Port clash, or Brave crashed on start | `ssh … scout@<browser-vm> 'scout-browser status; tail ~/logs/<profile>.log'` |
| Search: one engine returns 0 results and is not blocked | The engine changed its markup | Run step 6 (`--capture`), inspect the saved page, update that engine's selectors in `scout/tools/search.py`, then run `pytest` |
| Search: `needs_human` | Every engine showed a bot check | Open the live view, solve the check in that profile's window, and retry |
| Google: 0 results | Its cookie consent wasn't dismissed | `Google.prepare()` clicks "Reject all"; check the capture for a new button label |
| Tor check: "Tor exit: no" | `tor` is down or still bootstrapping | `systemctl status tor` on the VM; wait about 30 s after it starts |
| `test_fixtures_are_scrubbed` fails | A capture still contains location or session data | Set `SCOUT_SCRUB_PLACES` / `SCOUT_SCRUB_REGIONS`, then recapture or rerun `scrub_html` on the file |
| The live view does not load | `tailscale serve` is missing, or HTTPS certificates are off | Turn on HTTPS certificates in the admin console, then rerun `setup.sh` |
| Strata slows down when the VM is busy | Memory pressure on `<strata-host>` | `free -g`; keep VMs within the available RAM |

### 11.1 When something moved (`scout doctor`)

Machines change under Scout: the model server moves host or port or serves another model, the VM is reinstalled
(a new host key, Scout's key no longer authorized) or renamed, a Tailscale is logged out, the helper on the VM is
older than the repository's. `.env` still names the old values. Run:

```bash
python -m scout doctor            # one line per probe: OK, WARN, FAIL or SKIP, the cause and the exact fix
python -m scout doctor --json     # the same, for agents
python -m scout doctor --tor      # also the Tor route (or --task <id>: that task's choice; --where vm|local)
```

It exits 0 when nothing FAILs. Model probes can take up to 60 seconds per call with the usual settings. It can issue inference requests and cache model abilities locally. It leaves `.env`, host trust, keys and route choices unchanged and does not read vault entries. Every
command it prints is quoted for the shell (a value from the setup, such as a key comment, can never run as a
command when you paste it).
`run` and `resume` run the same probes for the model server before the first step (a failure stops the run with
its fix); the pin and the browser host are printed as notes. The browser host and its alternates get 10 seconds in
all there (`doctor.STARTUP_VM_SECONDS`), so a VM that is down never holds up for long a run that needs no browser;
`scout doctor` itself has no such cap.

| What `scout doctor` reports | What to do |
| --- | --- |
| `model-server`: nothing listens, no route, the name does not resolve, a timeout | Start the configured server or correct its URL (`STRATA_BASE_URL` or `LITELLM_BASE_URL`). If it may be in one of a few places, list them in `STRATA_BASE_URL_ALTERNATES` (below) |
| `model-server`/`tailscale`: Tailscale logged out, or the host offline in the tailnet | Sign in (`tailscale up` or the app) on this machine; start the host, or `sudo tailscale up` on its console |
| `api-key`: the server refused the key (401/403) | Set `STRATA_API_KEY` (or `LITELLM_API_KEY`) to the key the server was started with |
| `model`: WARN, another model is used | `STRATA_MODEL` is not served (or is `auto`): the line names the model the run uses and why (the gateway's loaded one, the only one, one a gate was measured on, else the first) and `STRATA_MODEL=<it>` to keep it. A run goes on with it (V2 N10) |
| `model`: WARN, "measured on X, running Y" | The gates were measured on another model. A note, never a gate: rerun `python -m evals.run --repeats 3` and the task gates to measure Y (a passed gate pins it, beside X's) |
| `model`: FAIL, lists no models | Load a model in Strata, or point `STRATA_BASE_URL` at a server that has one |
| `abilities`: FAIL, the model does not call tools | Scout's planner works only through tool calls: load a model (and chat template) that supports them, or set `STRATA_MODEL` to one the server serves. `python -m scout models --forget <id>` makes Scout probe that model again |
| `abilities`: WARN, a probe fell back | The model did not answer a probe (still loading?): the run goes on with the fallback named, and the probe is asked again next time |
| `answer-budget`: "model not loaded" | Load the model in Strata, or set `STRATA_MODEL` to one it serves |
| `strata-pin`: WARN, fields changed (context, slots, template) | The engine differs from the one the last gate on this model passed on. A run works; results are not comparable until the gates are rerun |
| `vm-name`: the name does not resolve | Set `SCOUT_VM_HOST` to the VM's name or address now (`tailscale status` lists the tailnet) |
| `vm-ssh`: a changed host key, with the expected and the presented fingerprints | Check the key on the VM's own console (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`). Only if it matches the presented one: `ssh-keygen -R <host>`, then connect once by hand (the line is printed). If it does not match, do not connect. No alternate is ever tried after a changed key |
| `vm-ssh`: no key is known for the host | Compare the console's fingerprint with `ssh-keyscan -t ed25519 <host> \| ssh-keygen -lf -`; only if they match, connect once by hand |
| `vm-ssh`: Permission denied (publickey) | The line prints Scout's public key and the command that adds it to `authorized_keys` on the VM (or put it in `deploy/browser-vm/authorized_keys` and rerun §5.4) |
| `vm-helper`: missing, older (no `version` command) or another sha256 | Copy `deploy/browser-vm/` to the VM and rerun `setup.sh` (§5.4; the command is printed) |
| `desktop`: podman missing | Rerun `setup.sh`; nothing was started to find out |
| `desktop`: the `scout-desktop` image missing or older than `deploy/desktop/` ("will be built on first use") | Nothing: the first `desktop_open` builds it as the Scout user, without sudo (§13, "The desktop image"); the doctor never builds |
| `tor`: SKIP | The Tor choice is off or `ask`; `--tor` or `--task <id>` checks it. The choice is never changed |
| `tor`: FAIL | The line names the host the route really goes through (the alternate in use, the VM, or this machine for `SCOUT_WHERE=local`): `systemctl status tor` on the VM, or start tor on this machine. A task with Tor on stops until it answers; it never falls back to direct. SKIP when that host did not connect (`vm-ssh`) |
| `local-browser` (`SCOUT_WHERE=local`) | Install the browser named, or free the port named |
| `tailscale`: SKIP | No `tailscale` command on this machine: the tailnet checks are skipped (a setup without Tailscale needs none) |
| `tailscale`: WARN, timed out or exited with an unknown text | Run `tailscale status` by hand; the tailnet's state is unknown, so it is never reported OK |
| `settings`: a URL is not a model server URL | A bad port, a space, a line break or another control character in `STRATA_BASE_URL` (or `LITELLM_BASE_URL`): fix the variable named |
| `vm-name`/`vm-ssh`: the address is not a host name | `SCOUT_VM_HOST` (or the host's address in the browser config) holds something ssh could read as an option or worse (a leading `-`, a space, `;`): ssh is not called; set it to the VM's name or address |
| `scout-home`: not a folder, or its mode | FAIL when `SCOUT_HOME` is a file; WARN when Scout itself lacks read, write or enter on it, or others have any access: `chmod 700` as printed |
| `scout-home`, `vault`: mode or key source | `chmod` as printed; set `SCOUT_VAULT_KEY` or unlock the keyring (§4.5) |
| `vm-manage`: WARN, drift on a VM Scout manages | Nothing in `auto`: the next task's start repairs it. Now: `python -m scout vm repair` (`--dry-run` first to see the plan; §5.7) |
| `vm-manage`: SKIP, no hypervisor | Scout cannot repair the VM itself until the one-time step of §5.7 |

**Alternates.** Use only model endpoints you trust with the same API key and task data. A different model on the primary can also trigger a search for the configured ID. `STRATA_BASE_URL_ALTERNATES` (with `SCOUT_ROUTER=direct`) and
`SCOUT_VM_HOST_ALTERNATES` are comma lists, empty by default. When the configured value fails, Scout tries them in
order; the first that passes the same checks (the model server: answers, accepts the key, serves `STRATA_MODEL`, else
the first that serves any model, with the model it serves;
the VM: ssh in batch mode with Scout's key and strict host-key checking, and the helper answering) is used for that
run only, and the run says which (`note: this run uses …; .env is unchanged`). An alternate that connects but fails a
later check is named with why, and not used: the run keeps the configured value, and `vm-ssh` reports the configured
host's failure. Set the value in `.env` once the move is for good. A changed host key is never an alternative: it
stops. Nothing here changes routing, keys or the Tor choice. With `SCOUT_ROUTER=litellm`, `STRATA_BASE_URL_ALTERNATES`
is not used, and `model-server` says so whenever it is set.

---

## 12. Day-to-day operations

```bash
# Replace browser-vm and the key path if needed. Verify the host first (§4.3).
ssh -i ~/.ssh/scout_ed25519 -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -- scout@browser-vm scout-browser status

# Stop an idle profile to apply new settings or free memory. This keeps its data.
ssh -i ~/.ssh/scout_ed25519 -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -- scout@browser-vm scout-browser stop research

# Start a profile and leave it running (for example, to sign in through the live view)
python scripts/browser_check.py research

# After changing deploy/browser-vm/*: with the hypervisor set up (§5.7) Scout reruns setup.sh by itself; else §5.4
python -m scout vm status

# VM lifecycle on the host (or use Cockpit → Virtual machines, or virt-manager)
virsh -c qemu:///system list --all
virsh -c qemu:///system shutdown <vm-name>
virsh -c qemu:///system start <vm-name>
```

**When to re-run checks:**

| When | Run |
| --- | --- |
| Model service or settings changed | Step 1, then step 8 |
| Searches look wrong | Step 6, then `pytest` |
| Before relying on Tor | Step 7 |

### Running tasks

```bash
python -m scout run --no-tor --approvals ask "…"   # Tor and the approval mode are stored in the task record
python -m scout resume <id>                         # keeps the record's Tor choice and approval mode
python -m scout resume <id> --no-tor                # a flag equal to the record is ignored with a note;
                                                    # a different value exits with status 2 and names the record's value
```

**Coordinated research (V2.1, live tests pending).** Add `--team` to `run` to let workers coordinate on a bounded
board. `resume` and supervised restarts keep the recorded choice. Inspect it offline with
`python -m scout team TASK_ID --json`. In either mode, Scout checks the budget before each action and counts
deferred candidates as unverified and unfiled. See the [operating guide](V21.md) for a fixed-budget comparison.

**Approvals (S4).** A task's approval mode is its own, from its first run to its last: `--approvals` on `run`,
else `SCOUT_APPROVALS`, else `auto`. The record keeps it, a flag on `resume` cannot change it, and changing
`SCOUT_APPROVALS` later changes nothing for a task already started (attended or unattended): start a new task for
another mode. What an action is decides before the mode:

| Class | What it is | `auto` | `ask` | `deny` |
| --- | --- | --- | --- | --- |
| `payment` | pay, buy, checkout, order, PayPal, bank transfer, donate, billing, card data (`cc-*` fields, card number, security code, expiry), an amount on the button ("Confirm €49.00"); German, French, Spanish, Italian, Greek, Portuguese and Dutch words too (in the summary, the element's names, the form's names or fields); and anything but a pure field interaction on a payment page (see below) | the person | the person | denied |
| `identity` | a passport, an identity card or government ID, a driving licence, a residence permit, a tax id, a national insurance or social security number, biometrics, a selfie, "verify your identity" (and the same in the languages above); and anything but a pure field interaction on an identity page | the person | the person | denied |
| `sign-in` | signing in on a vaulted site (declared by the `sign_in` tool) | no approval | no approval | no approval |
| `no-change` | the submit button of a form whose method attribute says `get` (on the button's `formmethod` or the form; an absent attribute is not enough), with no script (inline, set as a DOM property, or htmx) and no `javascript:` action, no password, file, text area or editable area, submitting to the page's own origin (scheme, host and port), and no name of the button or form, and nothing in the action URL's path and query, that says send, post, delete, apply, submit, register, confirm, log out or the like, in any of the languages above ("order" in the query sorts: `order=asc`, `orderby`, `sort_order` do not count; in the path it does) | no approval | no approval | no approval |
| `irreversible` | everything else | Scout approves (within `SCOUT_AUTO_APPROVE_DOMAINS`) | the person | denied |

"The person" is asked on the terminal; without one (an unattended run) the action is denied. Words are matched
after normalising (camelCase split, `_ - / .` as spaces, accents folded), so `cardNumber`, `billing_address` and
`/api/delete_account` count. `click_submit` reads the button's names and its form's facts from the page itself;
the vision tools pass every name of the target and the enclosing form's names, fields and action URL, but never
its method, so nothing they do counts as changing nothing. A payment or identity action reaches the person whatever
is clicked: `browser_click` on a plain button ("Complete payment" outside any form), `browser_download`, a vision
click, Enter, Space or a typed line break.
The words are not the only line: a page that holds a card field anywhere (a `cc-*` autocomplete, a card number,
security code, expiry, IBAN or card holder field), an identity-document field (a passport or ID number, a national
id; a date of birth beside an identity-document field; a photo or file upload named as an identity document, such
as "Upload your passport" or "Proof of identity"; a selfie) or a frame of a payment provider (Stripe, PayPal, Adyen,
Braintree, Square, Klarna, Checkout.com, Mollie) is a payment or identity page, and there every click, submit,
Enter, Space or line break goes to the person, whatever the button says ("Continue", "Next"), also with the focus
on the page itself (no field focused). A bare "document number" (a patent office's search, an invoice) and a plain
"Upload document" are not identity fields. Fields are found in open shadow roots and same-origin frames too (with
their `aria-labelledby` targets), and frames at any depth, as the browser loads them (a frame whose address
redirects to a payment provider, or one inside another site's frame, counts).
Only the page's controls and frames count, never its text: an article about payments is no payment page.
A field (a checkbox, a radio, a text box, a dropdown) that carries no script of its own commits nothing when
clicked, so it is judged by its own names only, on any page: ticking "Mushrooms" in an order form needs no
approval, a box labelled "I authorise the payment" asks. A field with its own script (an `onchange` that submits
the form, htmx) is judged like a button, with its form and its page; so is choosing in a dropdown with such a
script (`browser_select`). Scout never reads a field's value for any of this: only names, labels (never the text
of a field or an editable area inside a label) and a button's own caption (an image button by its alt text). A playbook step whose click is denied stops the playbook.
With `SCOUT_AUTO_APPROVE_DOMAINS`, an auto approval needs both the page and the site the form submits to on the
list (for the vision tools too). `request_approval` names the page the browser is on now (not on the desktop). Every decision is in the record
(`state.approvals`: the action, the URL, approved or not, by whom, the class) and logged as a `request_approval`
step. Scout checks the remaining budget and stop requests again before sending input. If time runs out while
you answer or Scout checks the screen, your answer stays in the record and the tool reports why it stopped.
An approval alone does not establish that the action ran.

`SCOUT_AUTO_APPROVE_PAYMENTS` is retired: when it is still set, `run` and `resume` print a note.
A record made before Version 2 stored these values has none: `--tor`/`--no-tor` and `--approvals` on `resume` then
set them, but only when the run starts, so a run that is refused or skipped fixes nothing. Such a task with no Tor
choice is always skipped by `resume --unattended`: run it once by hand, and Scout asks the Tor question (or takes
`--tor`/`--no-tor`) before anything is written. Calling `Scout` directly without a policy
follows the same rule: the record's mode, else (an older record) `SCOUT_APPROVALS`.

**Startup check.** Before the first step, `run` and `resume` (also `--unattended`) ask the model server for its
model list. It must answer and list a model (with `SCOUT_ROUTER=litellm` the proxy must list the role `planner`).
In direct mode, when it does not list `STRATA_MODEL`, the run uses the model Scout picks (below) and says so; that model's abilities
are then probed (once per model), and a model that calls no tools stops the run. If the server does not answer or
lists nothing, Scout exits with status 1, the URL it tried and the `.env` variable to fix; a key is never printed, also not when the server echoes it. A failed check
on `run` leaves no task record; on `resume` the record's status is not touched (an unattended campaign session
notes in its record why it was skipped). Campaign values (`--session`, `--until`, `--max-sessions`) are checked
before the record is made as well.

**Picking the model** (V2 N10, `scout/models.py`). Scout runs whatever model the engine serves, in this order (the
first rule that applies decides). A listed `STRATA_MODEL` wins unless the gateway explicitly marks it inactive
while another model is loaded. This avoids evicting the loaded model. Otherwise Scout picks the gateway’s active
entry, else the only model listed; else a model the passed gates were measured on
(`evals/strata_pin.json`), if listed; else the first listed, with a note. `STRATA_MODEL=auto` follows the same
order. The pick is used for that run only (in Scout's own process; `.env` is never written) and every role uses it.
The gateway can signal load state with boolean `active`, `loaded` or `running`, or known `status` or `state` words such as `loaded` and `inactive` (also nested under `value`). When the model goes away during a run,
Scout excludes the rejected model even if still listed and probes up to three candidates without switching
inside a probe. Every role moves together after the checks pass. The planner rebuilds the request with the new
image support, coordinates and output limit. If a model changes during a vision lookup and the replacement
reads images, Scout rebuilds the question once and interprets the answer in the same convention it asked for.
When nothing is served, the task pauses (`model-timeout`) and `resume` continues it.

What each model can do is probed once and kept in `$SCOUT_HOME/models.json`: whether it calls tools (without them
Scout cannot run), reads images (a separate vision role can describe frames to a text-only planner), which vision position
convention it answers right (only while `SCOUT_VISION_COORDS` is unset: the setting wins), its answer limit and
context length (as the token budget finds them), whether it reasons before answering, and the engine's slots. A
new or changed engine fingerprint or a different server URL triggers fresh probes. A truncated reply or unrelated
HTTP error leaves the ability uncached. Scout uses its fallback for this run and asks again next
time. `python -m scout models` lists what the server serves (the active entry and the model a run would use marked)
and the cached abilities, probe time and engine fingerprint for each; `--json` for agents; `--forget <id>` probes that model again before its next run.

The model benchmark (`evals.run`) writes a report and leaves the pin alone. The task runner (`evals.phase_tasks`) can update tracked `evals/strata_pin.json` after a passed gate with a fingerprint, at least three repeats and exactly one model used. Review changes and keep raw results private. The model benchmark's metadata includes the host and endpoint.

**G5 task gate.** Run `python -m evals.phase_tasks --phase 7 --phase-only --repeats 3`. All five tasks must
run once in each repeat, with at least three repeats and an overall phase-7 pass rate of at least 85%.
A shorter run or a skipped task still produces a summary, exits with status 1 and leaves the pins alone.

The sign-in task uses a temporary local browser configuration and vault. Its browsers stop on release.
The download checks compare the filed bytes and published hash source with the fixture, check its request
log for the interrupted transfer, range retry, hash lookups and refusals, and read the report for the named
failures. The lead retry must close the original lead and link it to the filed item without a model call.
The desktop task needs the VM. It waits for the app's ready signal and reads its recorded presses before
removing the desktop.

**Unattended runs** (`resume --unattended`, used by schedules) first decide what needs no model: a task that is
finished, waits for a person, is already running, or whose last run was on another host is skipped with exit
status 0, and nothing taken from a flag or the setting (the approval mode, the Tor choice) is written for a run that did not start (a campaign notes the reason in its
record, except while another run of it is live: that run owns the record). Only then is the model server asked.

**Pause reasons.** A task that stops short of finishing records why in `pause_reason`; `show` prints it:

| Reason | Status | What happened | Next |
| --- | --- | --- | --- |
| `model-timeout` | `waiting` | The model did not answer: a timed-out turn is retried in place 3 times (waits of 30, 60, 120 s; after the time box only a closing turn, once), an unreachable server for up to 10 minutes. The two do not add up: a timeout is retried on that one schedule only | `resume`; `resume --unattended` also resumes it |
| `handoff` | `needs_human` | Scout handed the task to a person (sign-in, CAPTCHA, a file to get) | Do what it asked, then `resume` by hand; `--unattended` never resumes it. A hand-off that expects a file closes when the file is dropped and passes (below): the task is then `paused` and any resume carries on |
| `step-cap` / `wall` | `partial` or `failed` | The step or time budget ran out; the report says what is done | `resume` for more steps |
| `approval` | `paused` | Stopped (Ctrl-C) while an action waited at the approval gate | `resume` asks again |
| `session-end` | `paused` | A campaign session's time box ended | The next session: `resume --session …` |
| `no-progress` | `partial` or `failed` | V2 N12: the no-progress guard asked for the finish because the last steps found nothing new, and the report says a part is short (or no finish came) | Give it a source to read, or rephrase, in a new task; `complete` refuses it (the same sources would give the same) |

The reason is cleared when the task runs again.

**Hand-offs (S6).** `hand_to_human` is structured: beside the reason, the exact URL (from the browser when the
model gives none), the click path, the price if any, and the file expected (kind, title, an identifier such as a
DOI, arXiv id or ISBN, and the edition, each optional). Each hand-off has an id, `<task id>-h<n>`, and is kept in
the record (`handoffs`: open or closed, when made and closed, how it closed, what was saved); the report, `show`
and `list` show them.

A hand-off that expects a file gets a drop folder at once: `<library inbox>/human-drop/<hand-off id>/` (a file put
directly in `human-drop/` whose name begins with the hand-off id counts too). Put the file there, then run:

```bash
python -m scout handoffs            # checks the drop folders of open hand-offs, then lists those still open
python -m scout handoffs <id>       # one task
python -m scout handoffs <id>-h2    # one hand-off
```

`resume` checks the task's own drop folders before its run starts (a campaign session first takes its session
lock). The check holds a per-task lock (`<task folder>/.task.lock`), asks again inside it whether the task runs,
and reads the record again, so two checks never file one file twice or write back an old record. `resume` holds
the same lock while it makes the task live: it asks the model server (and the Tor question) first, then, inside
the lock, reads the record again, checks the drop folders once more, saves the record and writes `run.json`. So a
hand-off that `scout handoffs` closed meanwhile stays closed, and a check that comes later sees the run and leaves
the record alone; a resume that finds the task running stops. Nothing watches the folders in the background,
and a task that runs live is left alone (`handoffs` says so). A dropped file passes the same checks as a download
(kind, size, a PDF's structure and its title; the named edition against the file's own text). One that passes is
filed in the library (deduplicated), leaves the drop folder, joins the task's items and closes the hand-off as
`file`; when no other hand-off of the task is open, a task that waited for a person becomes `paused`, its next run
is told once which file arrived, and an unattended campaign no longer skips it. One that fails is moved to
`human-drop/<hand-off id>/refused/` with a `.reason.txt` beside it, never deleted, and the hand-off stays open.
Hidden files and downloads still being written (`.crdownload`, `.part`) are left alone. A copy the person repaired
elsewhere goes in `human-drop/<hand-off id>/reconstructed/` (V2 F4): the same checks, and the item is marked
`integrity: reconstructed, not verified`. An e-book or office file
is checked as the ZIP archive it is (`.epub`, `.docx`… keep their names), and a long file name keeps its extension.
When the hand-off's page is already another item's source in the library (one shop page, two books), the new item
keeps that page as `handoff_url` instead of `source_url`, so it is not taken for the other item (also with one
title, when the ISBN or the edition differs). A hand-off that
expects no file (a sign-in, a CAPTCHA) closes as `resume` when the person resumes the task; a resume while only a
file is awaited tells the run the file has not arrived.

**Is it running?** A run writes `run.json` in its task folder (pid, the process's start time, host, command) and
removes it when it ends, also on an error or Ctrl-C. A live pid whose start time differs is a reused pid, not the
run.

```bash
python -m scout status <id>          # live | finished | died on launch | died mid-step | unknown (other host)
python -m scout status               # every task that says running or has a run.json
python -m scout status --live        # exit 0 when a run is live on this host (prints the ids); use it, not pgrep
python -m scout status <id> --fix    # a stale `running` record becomes `paused` (refused while the run is live)
```

`list` marks a record that says `running` with no live process. `resume` refuses a task whose run is live, and
one whose `run.json` was written on another host (it names the host; if that run has ended, remove the file and
resume again); `--unattended` skips both. A research sub-agent writes its own `run.json` while its parent's
process runs it, so it shows as live, not dead. The start time is read with the time zone fixed, so a shell, cron
and launchd read the same process the same way.

**Stopping a run from outside.** `python -m scout stop <id> [--reason "…"] [--grace SECONDS]` ends a live run of
the task on this machine, cleanly (V2 C10). It finds the run by its `run.json` (the pid and its start time, so a
reused pid is never taken for it), writes `tasks/<id>/stop.json` (who, when, why, and which run it is for) and
waits for the run to end. The run reads that file between steps, around each model call and in the waits between
model retries, every quarter second while a tool runs, and while sub-agents run. A desktop turn in flight is ended
at once: every key and button it holds is let go. A model call in flight is waited for until it answers or its own
timeout (`SCOUT_REQUEST_TIMEOUT`) and is never retried after the stop. Then the desktop is removed (one kept for a
hand-off too), each sub-agent is stopped through its stop flag (its own record ends `stopped`, its items are kept),
and the record is saved with status `stopped`, pause reason `stopped`, and `state.stopped` saying who, when, why
and where the run saw it. `scout stop` never kills a process outright: if the run has not ended after the grace
period (60 s by default), it sends SIGTERM to that exact process, checked again by pid and start time just before,
and says so; the run takes SIGTERM as the same clean stop. A task that is not running is refused with its status, a
run on another host with the host to stop it from. A stop file older than the run (left from an earlier one) never
stops it and is removed when a run starts. `python -m scout resume <id>` continues a stopped task; an unattended
(scheduled) session skips it, since a person stopped it.

**Jobs: a run that outlives your shell (V2 N7).** `python -m scout job start [limits] run "…" --routes direct …`
(or `… resume <id> …`) starts the run detached, in its own session, and returns at once with the job's id: closing
the terminal, the agent session or the shell that launched it does not end it. The command is checked as `run` or
`resume` would read it before anything starts (a bad flag is an error now, not at a restart), and its routes must
be given or set (`SCOUT_ROUTES`, `SCOUT_TOR`): a job has no terminal to ask on, and approvals that would ask the
person are denied. A `resume` job runs `--unattended` from its first attempt (a task waiting for a person is
skipped, never resumed), and a task on your own desktop (`--desktop local`) is refused: Scout acts there only while
you can see it. Scout checks the desktop at launch and again in the child. It saves the approval mode before
the supervisor learns the task ID. A pending approval waits for you even after a crash. The job's record and log are in `$SCOUT_HOME/jobs/` (`<job>.json`, `<job>.log`; never in the
repository). Its limits:

| Option | Default | What it does |
| --- | --- | --- |
| `--deadline` | `3h` | the hard deadline from the job's start (`90m`, `1h30m`, `2d` …, at most 7 days): the run is asked to stop through `scout stop`'s file, gets `--grace` to stop cleanly, and then its whole process tree is killed (SIGTERM, then SIGKILL): every process seen under it while it ran, checked by pid and start time, so a reused pid is never killed; no attempt starts after the deadline, and each run gets the time left as its own limit, so it writes its report before |
| `--attempts` | `3` | at most this many runs, the first included |
| `--backoff`, `--backoff-cap` | `1m`, `15m` | the wait before the next attempt, doubled each time up to the cap |
| `--grace` | `60s` | how long the run has to stop cleanly at the deadline or on `job stop` |

A run that died (its record still says running, or it made none: a crash, a kill, a failed startup check) or that
paused for an outage (`model-timeout`, `route-down`) is started again as `resume <task> --unattended`, never as a
second new task, with the options of the first command that are not fixed per task (`--max-steps`, `--where`,
`--log`, `--rigor`, `--task-minutes`, `--session`). A run that ended done, failed, stopped, short of steps or time
(`scout complete` continues it), or waiting for a person (a hand-off, an approval) is never started again: the job
ends with it. `python -m scout job list` shows every job (its state, attempts, task, deadline; `supervisor-gone`
when its supervisor no longer runs). `python -m scout job stop <job> [--reason "…"] [--grace S]` is `scout stop`
plus the tree: no attempt starts again, the run is stopped cleanly, then whatever is left of its tree is killed; it
works when the supervisor itself is gone. Stop the job on the host that started it. The stop request names
the exact run ID, so a later resume is unaffected. After a crash or outage, the supervisor ends any surviving children
before the next attempt or the end of the job, even if a killed retry left the previous outage in the record.
Scout never starts a job itself (rule 18): `job start` inside a job is refused.

**The engine budget (V2 N8).** Every model call of every run and sub-agent on this machine takes one of the
engine's slots first, through one locked file (`$SCOUT_HOME/engine.json`), so the engine never gets more requests
at once than it can answer. How many: `SCOUT_ENGINE_SLOTS` (a number), else what Strata's fingerprint reports at the
startup check (`/props`, `total_slots`), else 1. While the engine is in use, a conflicting override is refused.
Resumes queue before startup probes. Cached abilities need no slot. The wait includes acquiring the file lock.
If the lock is busy when a call completes, Scout returns the answer and leaves a release marker in
`$SCOUT_HOME`. The next process to read the engine state consumes the marker and frees the slot.
Two runs share the slots evenly (the run served least recently goes
first, however many sub-agents it has). A call that waits longer than `SCOUT_ENGINE_WAIT` (900 s) pauses its task as
for a model timeout (status `waiting`, pause reason `model-timeout`; `resume` continues). A `resume` while as many
runs as slots are on the engine queues for it (in turn, at most `SCOUT_ENGINE_QUEUE`, 3600 s; unattended it is then
skipped and tried next time); a new `run` you start is never queued. The time a run loses to the engine (waiting
for a slot, planner turns slower than 45 s, the waits after a timed-out turn) is added back to its time budget, up
to twice the budget; `--task-minutes N` on `run` or `resume` is your own budget for that run and never stretches,
and a campaign session uses the shorter of that budget and `--session`. A job also limits each attempt to
the remaining time after reserving time for shutdown. Sub-agents run as many at once as keep the slots busy
while parts work their tools (from the measured turn latency and tool time; 2 before anything is measured, at most 4).

**The no-progress guard (V2 N12).** A model that trusts its memory over its sources can keep searching for an
answer the sources do not give (narrower and narrower phrases, guessed URLs, the same page again). After each step
Scout records in code what it added that the task had not seen (`scout/progress.py`, `NOVELTY`): a page read (by
final URL and text; new text at a page read before counts), search results (by URL), papers (DOI or arXiv id; the
title only for a record with neither), a verified file, a library item, a changed desktop screen; a download that
resumes counts. A page read again, a search with no results or only seen
results, a 404, a refused call or the same answer again add nothing: a *stale step*. Typing, a step that waits for a
person and a sign-in are not counted. Then (`GUARD_RULES`, thresholds as named constants there):

| When | What Scout does |
| --- | --- |
| 4 stale steps in a row, or 8 of the last 10 | Once: tells the model what it has found, that the last steps found nothing new, and to report what the sources say (and where it differs from what it expected) or try a clearly different source |
| After that nudge and 3 more steps: 8 stale in a row (fewer if every step since the nudge was stale), or 9 of the last 12 | "Finish now": the next turns offer only `finish`, `save_to_library` (to file what was found) and `hand_to_human`; a finish whose report marks a part `[partial]` or `[not done]` ends `partial` (pause reason `no-progress`), the targets without an outcome become leads; no finish within 3 turns: Scout writes the closing report as at the step cap (partial when the task found something, else failed). A hand-off a person finished lifts "finish now" when the task resumes |
| Rigor `thorough` | Where the finish would come, the thoroughness rules not met are named instead (RG3 first); a finish they send back lifts "finish now" at once |
| A campaign session | "Finish now" ends the session (notes, then paused); each session starts its counts afresh and keeps what was seen |
| Two different URLs on a host that no page, search result, redirect, target or the objective showed answered 404 or 410 | Further unseen URLs on that host are refused for the task ("use the site's links or its search"); the dead paths (of the URL that answered, after redirects) go into the route notes (N3) |
| A host answered 429 (the host that answered, after redirects) | No call goes there for its Retry-After (N1's verdict, else the answer's Retry-After header or words, else 60 s; at most an hour); the task goes on with other sources, nothing waits in a tool; the spacing goes into the route notes; calls refused meanwhile do not count as repeats (R4) |
| A search that is a near copy of an earlier one that found nothing new | What it brings decides: new results are progress; when it brings nothing new, its answer says it was a near copy |

Each stale step is marked in the step log (`[no progress: why]`) and the trace (`progress` events), each guard
action too (`[guard]` lines, `guard` events); `scout show` counts them. A sub-agent counts its own steps. No safety
gate reads the guard.

**A log to follow.** `run` and `resume` take `--log FILE`: one line per step (time, task id, step, tool, ok/ERR,
seconds, arguments, result), appended and flushed to disk as each step is recorded, so `tail -f FILE` follows the
run. `task.json` and `events.jsonl` stay the record; the log is only a view.

**Scratch.** Each task's temporary files live in `tasks/<id>/scratch/`, never in the system temp folder: a
temporary local browser profile (with its log) and the file a browser download
is copied through. The download of a remote browser is saved on the VM (`/tmp/scout-downloads`) before Scout
copies it back. A download in progress waits there too (`scratch/downloads/`, below).

**Downloads resume (V2 F1).** `download_file` (and `save_to_library` with a `url`) fetch a file in ranged parts of
at most 8 MB, each answer checked exactly (the status, the `Content-Range`, the length). The bytes so far and what
is known of them (hashes of the requested and final URLs and validators, length and byte count) are kept in
`tasks/<id>/scratch/downloads/`, so a large file that does not fit in one step's time limit ends its step cleanly
with `partial` and how far it got; the model calls the same tool again (the repeat rule lets it), and the next step,
or a resumed task, continues from there. A resumed part asks for the 4 KB before it again, which must be the same.
A change of final URL, validator, length or overlapping bytes starts the download again from zero. Combining parts
requires a stable strong `ETag` or a whole-file digest that matches the result. Two versions may share a
`Last-Modified` timestamp, so Scout uses it only to detect changes. Without a strong tag or digest Scout
requests the whole file. Old plaintext partial records restart on first use. A host that ignores ranges,
or serves a wrong one, gets one whole-file request instead, which must fit in the step (it cannot be resumed). When
the source publishes a hash (the `sha256` the model passes from the page the link came from, a `Digest` or
`Repr-Digest` header, a whole response’s `Content-Digest`, or a `<file>.sha256` beside the final URL), the finished file must match it; a published hash that
matches is recorded with the item (`hash_published_by`). Then the file passes the same checks as every download.
The same code runs from the command line, with no time limit; an interrupted run continues when run again (the
partial bytes wait in `DIR/.scout-fetch/`):

```bash
python -m scout fetch <url> [--sha256 HEX] [--out DIR] [--kind pdf|zip|csv|json|any] [--title "…"] [--tor | --no-tor]
```

It prints `OK <path> (…)` or `FAIL <why>` (exit 0 or 1); with `SCOUT_TOR=ask` and no flag it asks on the terminal.

**One step from URL to library (V2 F2).** `save_to_library` with a `url` downloads, verifies and files in one
step. The file waits only in `scratch/filing/` while it is filed, and goes into the library only verified. Filing is
atomic: an item is written into `<library>/.scout-staging/` first and renamed into place when complete, then indexed.
Scout processes share the library lock. If a process exits between the rename and the end of the index write,
the next lookup or save uses `.scout-pending.json` to finish indexing that folder before checking for duplicates.
For an attachment, the same record lets Scout finish indexing the file and hash if the Markdown was replaced,
or discard the unpublished copy if it was not. A timed-out step cannot start publishing later. If publication
has already started when the deadline or stop grace expires, Scout returns the confirmed result when available.
Otherwise it reports `publication: unknown`. The write may still finish. Check the library before retrying.
The proof may finish later.
For a paper with a DOI or arXiv id, free copies are tried before the publisher: arXiv, Europe PMC's
rendered PDF (`?pdf=render`), the open-access locations OpenAlex lists, then the URL asked (first when it is a free
archive's), OpenAlex's other locations and the PDF links of the landing page. A host that refuses twice in a task
(401, 402, 403, 407, 451, or an HTML page instead of the file) is not asked again in that task, also after a resume,
and the tool says so (`skipped`). This applies to redirect destinations too. A missing file (404) is not a refusal.
When a step runs out of time between locations, the next identical call starts with the next location.

**Re-download before repair (V2 F4).** A finished file without its trailer (a PDF without `%%EOF`, a ZIP without
its end record) is asked once for the bytes after it. The same validators and part digest checks apply to those bytes.
A location with no matching continuation is `truncated`, and the next location is
tried. Scout never repairs a file. When every location serves it cut off, the tool says so and suggests a hand-off:
a copy a person repaired elsewhere goes into the hand-off's drop folder under `reconstructed/`, passes the same
checks, and is filed with `integrity: reconstructed, not verified` even when attached to existing metadata.

**The report is checked against the files.** When a task finishes, what its report says was saved, downloaded,
filed or already in the library is checked in code, at every rigor level: the model only lists those claims (one
short call); each must match an item of the task or of the library (by identifier, then title), a claimed file
must be on disk with the hash recorded when it was saved, and a named edition must be found in the file's own
text (its first pages). The agent's notes, the catalogue fields and the report never count as evidence for an
edition. A claim that fails is sent back once to fix the report (`state.verification.saved_claims` in the record
keeps the result); when the task ends on its budget, it is named in the report. Items of the task whose file is
missing or changed are flagged without the model. If the check itself fails, the task still finishes. A task
that saved nothing is asked about only when its report has a word of saving, filing or editions (in five
languages, accents ignored); the record line at the end of every report shows the count of items saved in any case.

**Inspecting the inbox offline.** Run `python -m scout library manifest --json` to check the index and
attachment hashes without changing the inbox. Add `--task TASK_ID` to select the original filing task.
The [manifest guide](EXTENDING.md#inspect-the-library-inbox-offline) describes issue codes, proof and
reconstructed files. A matching hash alone says nothing about a citation.

**Proof from the file (V2 F3).** When a verified file is filed (`save_to_library` with a download, or a file a
person dropped for a hand-off), Scout reads what the file says about itself, never what the page or the link said:
a PDF's first pages (the eight Q6 reads; its metadata title is kept apart, a label, never page text), an EPUB's metadata (title, ISBN, publisher, date)
and its first documents in reading order (the title and copyright pages), a text file's start. From that text it
takes the title (an EPUB's package title counts unless its title page names another), the editions (Q6's one
reading, line by line: an advertisement for other books names none of the file's own, "this ninth edition" decides,
else the undated lines, else the latest of an edition history), the ISBNs (each number read whole, checksums
checked; an ISBN-10 is compared as its ISBN-13; one on an advertisement's line or beside another edition is not the
file's own), the imprint (the publisher and the latest year on the copyright line), and the DOI or arXiv id the file
states as its own (its metadata, arXiv's stamp, a title-block line holding only the identifier; never one it cites).
Every text is scrubbed of the task's secrets before any note quotes it. These are
compared with the citation asked for (the title, and the `edition`, `isbn`, `doi` and `arxiv` the model passes,
which the objective names): each is `confirmed`, `disagrees` (another edition, another ISBN, not the title),
`unresolved` (the file names the one asked and another as its own, and does not say which: flagged), `unstated` or
`unreadable`; a DOI or arXiv id is only ever confirmed, since a paper's first pages cite others. The
link's text (`source_label`) is a hint only: it never confirms anything, and a label that names another edition or
ISBN than the file is flagged as a mislabel. The source class says where the copy came from: `person` (a hand-off
drop), `preprint`, `repository`, `publisher` (built-in lists of named domains of public, legitimate sites, plus your own lists
in `SCOUT_PREPRINT_HOSTS`, `SCOUT_REPOSITORY_HOSTS`, `SCOUT_PUBLISHER_HOSTS`, which come first), `shadow-library`
(never listed in the repository: your own `SCOUT_SHADOW_LIBRARY_HOSTS`, or the model's declaration) and `web` (any
other site). The model may only declare `shadow-library` or `web`, so a declaration lowers trust, never raises it; a host whose
name only looks like a repository's (`eprints.…`, `repository.…`) is `web`, a hint that never raises trust.
The confidence is computed in code, by the first rule that applies: **low** when the file disagrees with the
citation, or when no text could be read from it (a scan without a text layer; it says so); **medium** for an
unreadable file that matches a hash its source published (F1: the file is what the source published, but its
edition is still read); **high** when the file's own text confirms everything asked and an ISBN, DOI or arXiv id
confirms it, or a published hash, or the source is a publisher, repository or preprint server; **medium** when it
confirms everything asked but comes from a shadow library or an unknown site with no identifier, or when it
confirms only part; **low** when it confirms nothing. All of it goes into the item's front matter as one field,
`proof` (the reading, `asked`, `checks`, `source_class`, `confidence` with its rule and why, `flags`, the file's
`sha256`), and `edition` and `isbn` as the model passed them; the model is told the confidence and any flag at
once, and every item of the task with a flag or a low confidence is listed in the report under "Proof from the
files", computed in code. A flagged file is still filed (it passed verification): the flag says it is not the copy
asked for. A proof that cannot be made never blocks the filing; the item then has no `proof` field until the same file is
saved again with the same citation, which writes it. A proof finished after its tool ran out of time is still
written (the item is filed).

**Denial hints.** Every refusal by a safety gate is kept in the record (`denial_hints`): an approval denied (by
the person, by the task's `deny` mode, a payment or identity action no person approved, by
`SCOUT_AUTO_APPROVE_DOMAINS`), a password field, a
CAPTCHA or a bot check on every search engine, a cookie banner Scout would not accept, the desktop while Tor is on,
and `save_to_library` refusing an unverified download. Each hint says when, the step, the tool, what was refused
(the action, never a typed value), the site, why, and what would unlock it: only something the person does or sets
(approve it when asked, a new task with another approval mode, `SCOUT_AUTO_APPROVE_DOMAINS`, the Tor choice,
or a hand-off for a sign-in or a CAPTCHA). When the task runs again,
the model is told them once, before its first turn, with the instruction not to retry them as they are; a
campaign's next session gets them in its compacted transcript. `python -m scout show <id>` prints them.

**Leads (V2 N4).** What a task wanted and did not get yet is a lead in its record (`leads`): what it is (a paper,
a file, a page, a dataset; its URL, DOI or arXiv id), why it is blocked, the evidence, when to try again and how
often it was tried. A lead is written where a tool gives up: a download that found no verified copy at any location
(each location's failure is read: a server error, a dropped connection or a timeout is an `outage`; a 429 a
`rate-limit`; 401/407 `login`; 402 or a landing page instead of the file `paywall`; 403/451, or a host skipped
after refusing twice, `refused`; 404/410 `not-found`; a cut file `truncated`; another file `wrong-file`), a hand-off
to a person, and a CAPTCHA, a bot check or a failed sign-in. The model is told the lead in the tool's answer.
A negative is never confused: an **outage** (or rate limit) is retried later, with a time (an hour; a rate limit
15 minutes, or the server's `Retry-After`); a **proven absence** is never retried, and only an authority proves
one: doi.org's 404 for the DOI, arXiv's 404 for the arXiv id, or, for a target that is only a URL, its own host's
404 or 410; every identifier the lead has must be proven absent. A 404 anywhere else is `not-found`: other copies
may exist. A lead closes when the thing is filed (by the task, by a retry, or by a person's drop that closes its
hand-off).

```bash
python -m scout leads [<id>] [--open]                     # one line per lead, with its evidence
python -m scout retry-leads <id> --automatable [--early]  # replay outages and rate limits that are due
```

`retry-leads` replays only what a later time can fix (outages, rate limits; never a CAPTCHA, a sign-in, a paywall,
a hand-off or an absence), as `save_to_library` with the URL (download, verify, file: the same tool and gates), on
the task's own Tor choice, with no model; it holds the task's lock and writes `run.json` while it runs, refuses a
live task, logs each replay as a step and says which leads closed (exit 0 when all of them did). `--early` also
replays the ones whose time has not come. If the routes are unavailable, Scout remembers the task's previous
status and pause reason. A later retry that runs restores them, so a task that ran out of steps or time remains
eligible for `complete`.

A library item cannot satisfy a target when the file's proof contradicts a detail the target names, even if the
filing metadata repeats that detail.

**Targets (V2 N6).** `python -m scout run --targets targets.yaml "…"` gives the task a target list:

```yaml
targets:
  - id: vaswani2017                          # letters, digits, . _ -; unique
    citation: {title: Attention Is All You Need, arxiv: "1706.03762"}   # or free text: "… doi:10.1787/…"
    pages: "pp. 5-6"                         # optional: the page reference
    notes: the table on page 6               # optional
```

A citation is free text (its DOI, arXiv id and ISBN are read from it) or a mapping of `title`, `authors`, `year`,
`doi`, `arxiv`, `isbn`, `edition`, `url`, `kind`, `text`. The file is checked when it is read: an error names the
file, the entry and the fix, and no task is made. The model is told the list before its first turn. The report then
gives exactly one outcome per target, computed in code from the record, whatever the report says: **filed** (the
library item, also one the library already held), **negative** (an outage to retry, or a proven absence) or
**lead** (its reason), with the route the task used. A target with no outcome is a lead "not tried", written into
the record. `scout show <id>` prints the outcomes as they are now (after a `retry-leads`, for example).

**Completing a task (V2 N5).** A task that used its steps or its time (`partial` or `failed`, pause reason
`step-cap` or `wall`) continues as a new task that holds only what is missing:

```bash
python -m scout complete <id> [--create-only] [--max-steps N] [--rigor LEVEL] [--log FILE]
```

The new task gets the targets without an outcome (not filed, not proven absent), the open leads, or, for a task
without either, the lines of its report marked `[not done]` or `[partial]`; the denial hints; the route log (the
hosts that refused); and the old task's Tor choice, approval mode, site profile, desktop and rigor. Its objective
names what the old task filed, which is not fetched again. The two records name each other (`completes`,
`completed_by`; `scout show` prints them), and a task is completed once. Then it runs as `resume` runs it;
`--create-only` only makes it. A task that is done, waiting, handed off, stopped or live is refused with what to do
instead.

**Sub-tasks.** Before `research_subtasks` fans out, its list is normalised: a JSON-encoded string, one string of
numbered or bulleted lines, objects with a text field (`question`, `subtask`, `task`, `query`, `objective`,
`description`, `text`) and a list nested one level are repaired; numbering, bullets, extra whitespace and exact
duplicates are removed. An item that is not text, empty, a single word or over 1,000 characters is refused with its
reason; past 6 questions the rest are refused; with fewer than 2, nothing runs. The tool result (so the record)
says what was repaired and refused. A part with no progress (no model turn finished, no step logged) for 10 minutes
is given up (a model call that ends and is retried by the outage or model-timeout schedule counts as progress,
and a part given up stops at its next retry): the parent stops waiting, goes on with the other parts, keeps the items it saved, and marks it
`stalled` in its result; the part's own record ends `failed` (or `partial` if it saved items) with a report that
says it stalled, its `run.json` is removed, and whatever its thread does later is not written. This does not
replace a part's time budget (15 minutes) or the model-timeout retries.

**Downloads are checked against what they claim.** Every file, whether it came by HTTP, from the browser or from
the desktop, is refused when the expected kind, the `Content-Type` or a name (the URL, the `Content-Disposition`
filename, the filename asked for) says PDF, ZIP (also `.docx`, `.xlsx`, `.epub` and the other ZIP-based formats) or
gzip, and the bytes are something else: an HTML or text error page, JSON, an unknown binary.
`application/octet-stream` claims nothing. A PDF must start with `%PDF-` and end with `%%EOF` (within its last
1024 bytes), or it is refused as cut off before it is opened. Over HTTP, the bytes received must equal the
`Content-Length` when the server sends one (both numbers are in the refusal), and a `206` partial answer to a request
for the whole file is refused. A body cut off short is tried once more, then reported; no unverified file is kept.

The browser's own temp files (`TMPDIR`) go into that profile folder only where the path allows. A Chromium browser
makes a socket under `TMPDIR` and, on Linux, aborts at start when the socket's path is longer than a Unix socket
address (108 bytes); a task folder is usually deeper than that. So on Linux the browser's own temp files stay in
the system temp folder, and the profile, its log and the downloads are in `scratch/`. macOS allows the long path.

---

## 13. Known limits and open items

- **Context and speed vary by backend.** The model needs room for tool definitions, history, evidence and output. A successful short probe says little about long prompts. Review the timeout and token settings in §4.2 and task limits in §12.
- **Model selection can change.** Discovery and automatic replacement depend on the IDs, load state and errors a gateway exposes. Model abilities and prior gate results do not guarantee task quality.
- **Search engines change markup and block traffic.** Offline tests cover saved fixtures. A fresh capture can expose drift (§8 step 6). Google was blocked over Tor in the reference run. Hand bot checks to a person.
- **Live view has no password.** It relies on the tailnet being yours (§10).
- **Updating the desktop helper.** Install the matching `deploy/browser-vm/scout-browser` on the browser VM before opening a desktop with this version. Check the installed helper with `python -m scout doctor`. Scout keeps the full Podman container ID returned at startup and checks it before reattaching, copying downloads or removing a desktop. A name collision blocks startup. If an older parked desktop lacks an ID or the name now belongs to another container, Scout refuses to act on it. Check ownership on the VM before manually recovering files or removing the original container by its full ID.
- **Using the desktop (V2 C6-C8).** When the browser cannot do a step (a native dialog, a plugin, a desktop app), the model calls `desktop_open`; its answer is the desktop's first screen: the element table (the apps' buttons, fields and links over the accessibility bus) and the frame. The model then acts with `computer_act`: command lines such as `press #4`, `type #2 "notes.txt"`, `press ctrl+s`, `click 512 300`, or a target in words, `click "the blue Save button"`. Scout runs them one at a time, and its gate judges each line on the screen as it is just before it runs (the person is asked only where §12's rules say so: payments and identity documents always; ordinary work never). A described target is found in the element table when one element matches its name and role (no model call); otherwise the vision role finds it twice, on the whole screen and then on a zoomed full-resolution crop, and a disagreement, or an element there that does not match, is a miss that says what was found. After each turn the model gets each line's result, a fresh element table and the new frame (only when the screen changed; the newest two frames stay in the conversation). A text-only planner can receive a description when the vision role reads images (Scout asks once per run with one tiny image which roles read images). Text on the screen reaches the model only as data inside a marked block, one line per element; a text field's contents are never listed, and what the model types is never recorded (the record keeps `type (12 chars)`). When the model writes `done "…"`, the extractor role checks the screen and says what is missing, if anything; after three turns that changed nothing it is asked whether the approach is stale; a press on an icon whose accessible name says nothing is asked about too, and an answer of payment or identity goes to the person. If the desktop is lost (the container stopped), Scout opens a new one once and tells the model its state is gone; a second loss closes it. A replacement becomes available for hand-off only after its first screen or vision fallback is ready. A timed-out turn cannot reopen the desktop after cleanup. `hand_to_human` with a desktop open names the desktop's live view, keeps the desktop and its tunnel through a resume and closes them when the task ends. When a verified file closes the hand-off, Scout copies other finished downloads into the task’s `downloads/` folder before releasing the desktop and tunnel. The same verification and library duplicate checks apply as on `desktop_close`. On resume Scout checks each saved copy’s hash and tells the model which paths it can file. A copy error leaves the desktop parked for another check. For downloads over 100 MB the check shows the container ID and keeps the desktop parked. On the browser VM as the desktop owner, copy the files into a private folder with `podman cp <container-id>:/home/desk/Downloads/. <folder>` (also check `/tmp/desk/Downloads`). Verify all wanted copies, then run `python -m scout handoffs --release-desktop <hand-off-id>` and `python -m scout resume <task-id>`. Manual copies stay outside the library until verified. If cleanup fails, the record keeps the details for another `python -m scout handoffs <task-id>` check. To discard a parked desktop without resuming or closing its hand-off, run `python -m scout handoffs --release-desktop <hand-off-id>`. This removes the container, including downloads still inside it. Scout refuses cleanup while the task is live or its status is unknown. Each turn is a step in the record (`state.desktop_turns`: the lines, the results, the gate's decisions with their class, the frame in `screenshots/`, password fields masked). **Recording** (`SCOUT_DESKTOP_RECORD=on`, off by default): one masked frame per turn, kept as `desktop.apng` in the task folder when the desktop closes; a frame whose element table could not be read is skipped, since its password fields could not be masked, and `desktop_close` says how many were skipped and why. It is never sent to the model or to the library. The live check: `python scripts/desktop_check.py --task` (it needs the VM and a compatible model).
- **Desktop safety (V2 C6–C8).** Scout masks password fields at full resolution before scaling, cropping, saving, recording or sending any image to a model. Scout withholds the image if the element tables before and after capture differ, either read is incomplete, or a second capture differs. Before input, Scout checks for visual CAPTCHAs even when accessible controls remain on screen. Only a clear negative answer allows input. Scout reuses the answer while the masked frame stays identical. Risk review uses the current masked frame when the reviewer reads images. Changes to the full screenshot or the screen facts invalidate the review. A timed-out turn stops before further input, releases held keys and buttons and prevents another turn from using that desktop until the worker exits. Screen text that repeats typed values is hidden in listings, questions and logs using values remembered in memory during the session. A screen image can still show text drawn outside accessible elements. Quoted targets work for `move`, `click`, `double` and `scroll`. Use four coordinates for `drag`.
- **Desktop routines (V2 C9).** When a task that used the desktop ends `done`, its desktop flows are kept as `tasks/<id>/desktop-trace.yaml`: each line that ran, as its kind and the role and name of the element it acted on (`press`, `double`, `focus`, `type`, `key`, `open`), never a coordinate, an element number or a typed value; a line that was refused or failed is not part of the flow, and anything that acted without a named element (a click at a point, a drag, a scroll, a key that types a character) is a step the model does by hand. `python -m scout promote` (as for the browser's flows, D4) turns a flow seen in two successful tasks, same app and same steps, into `playbooks/proposed/proposed-desktop-<app>.yaml` (`kind: desktop`); every typed text is a parameter. Nothing is promoted on its own: review it, add `words` under `match` so an objective can select it, and move it up into `playbooks/`. `run_playbook` then replays it on the open desktop, one step a turn through the same path as `computer_act` (every gate, every approval), finding each element again by role and name in the table as it is; a step whose element is missing, appears twice, is disabled or does not have the focus, a step done by hand, or a line a gate refused stops the replay and hands the screen back to the model with the steps left. Its parameters are recorded by their length only.
- **Notes for an app or a site (V2 C9).** `python -m scout notes add <app or site> "…"` keeps one plain line (at most 200 characters, five per app or site, twenty apps and sites) in `$SCOUT_HOME/notes.yaml` (never in the repository); `notes list` shows them, `notes remove <app or site> [--index N]` removes them. A name that is a domain (`example.org`) is a site, anything else an app (`--app` or `--site` decides when that guess is wrong; `Mail.app` is an app). A note reaches the model only while its target is in front: an app while the desktop's window in front is that app (by its app name, or the app its title ends with: `notes.txt - Text Editor`), a site while the browser is on one of its pages (the domain or a subdomain, as for the vault). It is sent with each model turn as one flattened line inside a marked block, with prompt-like markup removed, and is never saved in the record. A note never changes a gate: the model is told so, and no safety check reads the notes.
- **The desktop image (C4).** The disposable desktop's image (`scout-desktop`, built from `deploy/desktop/`) now carries `desk-helper`, Scout's hands and eyes inside the container: screenshots (a PNG only when the screen changed), XTest input, the element table over the accessibility bus (AT-SPI; Chromium starts with accessibility on, so web pages have elements too), acting on an element after checking it has not changed, and letting go of every key and button when the connection ends for any reason. Scout reaches it with `podman exec -i <container> desk-helper` over its own ssh connection (one per task, Scout's key, strict host-key checking); it listens on no port. **No sudo is needed to install or update it**: the image is labelled with the sha256 of the files it is built from (`scout.desktop.hash`), and when it is missing or its label differs from the repository's, the next desktop start copies `deploy/desktop/` to the VM and runs `podman build` as the Scout user (rootless), saying so; a first build takes about 5 to 15 minutes on the reference VM (the Debian packages are about 1 GB), a change to the helper about a minute (the package layer is cached). A failed build names the cause and the fix (no podman, a full disk, no internet on the VM, rootless podman not set up, a package Debian lacks). `setup.sh` builds the same image with the same label, so a freshly set-up VM is not built again. Without the accessibility bus (an old image) screenshots and raw input still work and the element table is an error that says so. The live check: `python scripts/desktop_check.py` (§4 of AGENTS.md).
- **What the desktop gate asks (C3).** Ordinary work never asks, in auto or ask mode: browsing, mail folders, files, typing in documents and editors (shell text there is only text), searches, and terminal commands Scout typed in full (`ls`, `git status`, `pip install`, `rm -rf build`). Dangerous shell text (`sudo`, `rm -r` on the system or a home folder, a script fetched and piped to a shell) is refused on every desktop. When Return would run a terminal line Scout cannot fully know (after an arrow, history, a paste or completion), Scout runs it on its own disposable desktop (the VM container) and asks the person on a person's own desktop, in every mode. Payments and identity documents always ask the person.
- **Your own Mac (C12).** Not yet run on a real Mac: the offline tests fake every macOS call, and the live check (§4.9, `scripts/mac_desktop_check.py`) is the person's. Only the main display is used. Keys go by the ANSI key codes (Freefall's table): on another keyboard layout a shortcut such as cmd+z may sit on another key; typed text is sent as Unicode and does not depend on the layout. Frames come from ScreenCaptureKit (macOS 14 and later, with the extra) or else Quartz's window capture, which Apple marks deprecated. A window of another app that is fully transparent but not marked so would black out what it covers (fail closed: the frame shows less, never more).
- **Library integration.** Scout files verified items in its inbox. To connect an external library, configure `SCOUT_LIBRARY_DIR` and verify that the receiving application ingests the items.

---

## Appendix A: headless VM with cloud-init

This is the **manual** alternative to §5.7 for a new x86-64 libvirt guest. It creates a passwordless sudo admin whose SSH key must be separate from Scout’s login key. The OS disk holds all guest state until you arrange separate storage. Back it up before replacing the guest.

On the hypervisor, use a Bash shell with access to `qemu:///system`, `virsh`, `virt-install`, `qemu-img`, `genisoimage`, `curl` and `sha256sum`. Copy only your workstation admin **Ed25519 public** key to `~/vm-admin.pub` on that host. Check the active network, storage pool, domain names and volume names. Stop if the intended names already exist.

```bash
virsh -c qemu:///system net-info default
virsh -c qemu:///system pool-list --all
virsh -c qemu:///system list --all
virsh -c qemu:///system vol-list default
```

Only if there is no default pool and the target directory is suitable, create it once. For an existing inactive pool, start it and inspect its contents before continuing.

```bash
virsh -c qemu:///system pool-define-as default dir --target /var/lib/libvirt/images
virsh -c qemu:///system pool-build default
virsh -c qemu:///system pool-start default
virsh -c qemu:///system pool-autostart default
```

Set `IMAGE_URL` and `IMAGE_SHA256` in the same shell to the matching `images.ubuntu-24.04.url` and `sha256` from [config/vms.yaml](../config/vms.yaml). This recipe uses the same pinned image as managed rebuilds. It keeps the working directory for inspection and stops if verification fails.

```bash
(
  set -eu
  umask 077
  : "${IMAGE_URL:?set IMAGE_URL}" "${IMAGE_SHA256:?set IMAGE_SHA256}"
  work=$(mktemp -d "$HOME/scout-vm.XXXXXXXX")
  echo "$work"
  cd "$work"
  ssh-keygen -lf "$HOME/vm-admin.pub"
  pub=$(awk 'NR == 1 && $1 == "ssh-ed25519" {print $1, $2}' "$HOME/vm-admin.pub")
  test -n "$pub"
  curl -fsSLo disk.qcow2 "$IMAGE_URL"
  printf '%s  disk.qcow2\n' "$IMAGE_SHA256" | sha256sum -c -
  qemu-img resize -f qcow2 disk.qcow2 20G
  cat > meta-data <<EOF
instance-id: browser-vm-1
local-hostname: browser-vm
EOF
  cat > user-data <<EOF
#cloud-config
hostname: browser-vm
users:
  - name: vm-admin
    groups: [sudo]
    shell: /bin/bash
    sudo: 'ALL=(ALL) NOPASSWD:ALL'
    ssh_authorized_keys:
      - "$pub"
ssh_pwauth: false
package_update: true
packages: [qemu-guest-agent, openssh-server, curl]
runcmd:
  - systemctl enable --now qemu-guest-agent
EOF
  genisoimage -quiet -output seed.iso -volid cidata -joliet -rock user-data meta-data
  v=(virsh -c qemu:///system)
  "${v[@]}" vol-create-as default browser-vm.qcow2 20G --format qcow2
  "${v[@]}" vol-upload --pool default browser-vm.qcow2 disk.qcow2
  "${v[@]}" vol-create-as default browser-vm-seed.iso "$(stat -c %s seed.iso)" --format raw
  "${v[@]}" vol-upload --pool default browser-vm-seed.iso seed.iso
  virt-install --connect qemu:///system --name browser-vm --memory 8192 --vcpus 2 \
    --disk vol=default/browser-vm.qcow2,bus=virtio --disk vol=default/browser-vm-seed.iso,device=cdrom \
    --os-variant ubuntu24.04 --network network=default,model=virtio --graphics none --noautoconsole --import \
    --channel unix,target.type=virtio,target.name=org.qemu.guest_agent.0 --autostart
)
```

On the hypervisor, use `virsh -c qemu:///system domifaddr browser-vm` to find the guest’s NAT address once DHCP completes. Check the guest SSH fingerprint in the boot output on the trusted serial console (`virsh -c qemu:///system console browser-vm`, exit with Ctrl+]). If unavailable, read the guest’s public host key through the authenticated guest agent using the §5.7 guest-exec procedure with `"path":"/usr/bin/ssh-keygen","arg":["-lf","/etc/ssh/ssh_host_ed25519_key.pub"]`.

From the workstation, use a verified SSH jump host to reach the guest. Set `GUEST_IP` to its NAT address and `JUMP` to your hypervisor SSH alias. Check the presented fingerprint against the trusted one before accepting.

```bash
ssh -J "$JUMP" -i ~/.ssh/id_ed25519 -o IdentitiesOnly=yes -- "vm-admin@$GUEST_IP"
```

Inside the guest, run `sudo cloud-init status --wait`. If it fails, inspect `/var/log/cloud-init-output.log` privately. Once complete, continue at [§5.2](#52-join-the-tailnet). Verify the same host key again under the tailnet name, skip admin key installation and follow §5.4. The text console has no password login by default. Use the tailnet live view for Brave windows.

---

## Appendix B: optional LiteLLM role routing

For a gateway that lists physical model IDs use §3. Choose this mode when a proxy maps the four names `planner`, `browser`, `vision` and `extractor` to backends. If that proxy already exists, skip installation and rendering. Set `SCOUT_ROUTER=litellm`, its `LITELLM_BASE_URL` (including `/v1`) and its private `LITELLM_API_KEY`, then verify below.

**Run the bundled template locally**

1. Verify the upstream in direct mode (§8 step 1). In `.env` keep the upstream `STRATA_BASE_URL` and `STRATA_API_KEY`. Use the verified model ID or `STRATA_MODEL=auto`. Set `LITELLM_BASE_URL=http://127.0.0.1:4000/v1` and replace the example `LITELLM_API_KEY` with a unique private proxy master key beginning with `sk-`.
2. From the activated source root run the following. Substitute `uv pip` for `python -m pip` for an unseeded uv environment.

   ```bash
   python -m pip install -e '.[router]'
   python scripts/render_litellm_config.py
   ```

   Rendering uses the direct upstream. An explicit ID is copied as given. With `auto` the renderer queries the upstream and fixes the chosen ID in the generated file. Check `config/litellm.generated.yaml` privately before starting. The four aliases initially point to the same model. Keep the environment references intact.
3. Launch the proxy in that terminal. The template reads environment variables in the proxy process. This example loads just the three required values from the private file or existing exports without evaluating it as a shell script.

   ```bash
   python - <<'PYTHON'
   import os
   from dotenv import dotenv_values
   values = dotenv_values(".env")
   for name in ("STRATA_BASE_URL", "STRATA_API_KEY", "LITELLM_API_KEY"):
       if name not in os.environ and values.get(name):
           os.environ[name] = values[name]
       if not os.environ.get(name):
           raise SystemExit(f"Missing {name}")
   os.execlp("litellm", "litellm", "--config", "config/litellm.generated.yaml",
             "--host", "127.0.0.1", "--port", "4000")
   PYTHON
   ```

4. In a second activated terminal, set `SCOUT_ROUTER=litellm` in the private file. Run `python -m scout models` and check for the four aliases. Scout selects no physical model here. Startup requires the proxy to list `planner`. Run §8 steps 1 and 3, then step 8 to exercise the other roles. The connection script alone uses only planner and vision.

For different backends, edit the role mappings in the private generated file and restart the proxy. Re-rendering overwrites these edits. Repeat rendering and restart after changing the upstream ID. The template has its own 300-second timeout. Direct endpoint alternates and automatic physical model replacement do not apply through the proxy. To revert, switch Scout back to `direct` and stop the local proxy.
