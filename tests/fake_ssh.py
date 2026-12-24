#!/usr/bin/env python3
"""Stand-in for `ssh` in tests: runs the remote command locally, or forwards a port.

    ssh [opts] -N -L 127.0.0.1:LP:127.0.0.1:RP target   -> TCP forwarder LP -> RP
    ssh [opts] target 'command ...'                      -> runs the command with sh

Scripted failures (scout doctor's tests, V2 N9): FAKE_SSH_SAY="<host>=<case>,..." makes a connection to that host
print what OpenSSH prints for the case on stderr and exit 255, as ssh does; any other host runs as above. The
changed-key case names FAKE_SSH_PRESENTED (the fingerprint the host "sent") and FAKE_SSH_KNOWN_HOSTS (the file).
FAKE_SSH_LOG: a file that gets one line per command call, the target it was for; FAKE_SSH_ARGV: one line per
call (tunnels too), its whole argument list, the arguments joined by \x1f. "--" ends ssh's options, as in
OpenSSH. The command runs with FAKE_SSH_HOST set to the host it was for.

V2 N13: with FAKE_VIRSH_DIR set, a host tests/fake_virsh.py knows as a fake VM's address is let through only as its
`ssh_gate` says (the domain runs, an ssh server, strict host-key checking against the known-hosts files the call
names, Scout's key authorized); FAKE_SSH_HOME: the command runs with HOME=<that folder>/<host> (never the real home).
"""
import asyncio
import os
import subprocess
import sys

CHANGED = """@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@
@    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!     @
@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@@
IT IS POSSIBLE THAT SOMEONE IS DOING SOMETHING NASTY!
Someone could be eavesdropping on you right now (man-in-the-middle attack)!
It is also possible that a host key has just been changed.
The fingerprint for the ED25519 key sent by the remote host is
{presented}.
Please contact your system administrator.
Add correct host key in {known_hosts} to get rid of this message.
Offending ED25519 key in {known_hosts}:1
Host key for {host} has changed and you have requested strict checking.
Host key verification failed."""

SAYS = {
    "hostkey-changed": CHANGED,
    "hostkey-unknown": "No ED25519 host key is known for {host} and you have requested strict checking.\n"
                       "Host key verification failed.",
    "publickey": "{target}: Permission denied (publickey).",
    "refused": "ssh: connect to host {host} port 22: Connection refused",
    "no-route": "ssh: connect to host {host} port 22: No route to host",
    "timeout": "ssh: connect to host {host} port 22: Operation timed out",
    "unresolved": "ssh: Could not resolve hostname {host}: nodename nor servname provided, or not known",
    "hang": None,               # never answers (a host that drops packets): sleeps until killed
}

args = sys.argv[1:]
if os.environ.get("FAKE_SSH_ARGV"):
    with open(os.environ["FAKE_SSH_ARGV"], "a") as log:
        log.write("\x1f".join(args) + "\n")
forward, rest, i = None, [], 0
while i < len(args):
    a = args[i]
    if a in ("-o", "-i"):
        i += 2
        continue
    if a == "-L":
        forward = args[i + 1]
        i += 2
        continue
    if a in ("-N", "-T", "--"):
        i += 1
        continue
    rest.append(a)
    i += 1

if forward:
    _, lp, _, rp = forward.split(":")

    async def pipe(r, w):
        try:
            while data := await r.read(65536):
                w.write(data)
                await w.drain()
        finally:
            w.close()

    async def handle(cr, cw):
        try:
            ur, uw = await asyncio.open_connection("127.0.0.1", int(rp))
        except OSError:
            cw.close()
            return
        await asyncio.gather(pipe(cr, uw), pipe(ur, cw), return_exceptions=True)

    async def main():
        server = await asyncio.start_server(handle, "127.0.0.1", int(lp))
        async with server:
            await server.serve_forever()

    asyncio.run(main())
else:
    target, command = rest[0], " ".join(rest[1:])
    host = target.rpartition("@")[2]
    if os.environ.get("FAKE_SSH_LOG"):
        with open(os.environ["FAKE_SSH_LOG"], "a") as log:
            log.write(target + "\n")
    if os.environ.get("FAKE_VIRSH_DIR"):
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        import fake_virsh
        said = fake_virsh.ssh_gate(host, args)
        if said:
            print(said, file=sys.stderr)
            sys.exit(255)
    script = dict(p.split("=", 1) for p in os.environ.get("FAKE_SSH_SAY", "").split(",") if "=" in p)
    if host in script and SAYS[script[host]] is None:
        import time
        time.sleep(60)
        sys.exit(255)
    if host in script:
        print(SAYS[script[host]].format(host=host, target=target,
                                        presented=os.environ.get("FAKE_SSH_PRESENTED", "SHA256:none"),
                                        known_hosts=os.environ.get("FAKE_SSH_KNOWN_HOSTS", "known_hosts")),
              file=sys.stderr)
        sys.exit(255)
    env = dict(os.environ, FAKE_SSH_HOST=host)
    if os.environ.get("FAKE_SSH_HOME"):
        env["HOME"] = os.path.join(os.environ["FAKE_SSH_HOME"], host)
        os.makedirs(env["HOME"], exist_ok=True)
    sys.exit(subprocess.call(["sh", "-c", command], env=env))
