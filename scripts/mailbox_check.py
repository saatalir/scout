"""Check the sign-up mailbox provider (V2 S5) live, layer by layer. Run by the user, never by the tests.

    python scripts/mailbox_check.py            # mail.tm, directly (Tor off)
    python scripts/mailbox_check.py --tor      # mail.tm through Tor (the SSH tunnel to the VM's tor)

It makes one throwaway mail.tm address, reads its (empty) inbox, deletes it, and prints one OK / FAIL line per
layer, in order (the setting, the HTTP client, the domains, the address, the token, the inbox, the delete), so the
first FAIL names the broken layer. The address, its password and its token are never printed. Exit status 0 when
every layer passed.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scout import signup  # noqa: E402
from scout.net import TorUnavailable, http_client  # noqa: E402


def ok(layer: str, detail: str = "") -> None:
    print(f"OK    {layer}" + (f": {detail}" if detail else ""))


def fail(layer: str, why: object) -> int:
    print(f"FAIL  {layer}: {str(why)[:500]}")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tor", action="store_true", help="go through Tor, as a task with its Tor choice on would")
    a = ap.parse_args()

    try:
        choice = signup.mailbox_choice()
    except signup.SignUpError as e:
        return fail("setting SCOUT_SIGNUP_MAILBOX", e)
    ok("setting SCOUT_SIGNUP_MAILBOX", f"{choice} ({signup.PROVIDERS[choice].describes})"
       + ("; this script checks mailtm" if choice != "mailtm" else ""))

    provider = signup.MailTm(signup.ProviderContext(tor=a.tor, remember=lambda value, kind: None))
    try:
        with http_client(a.tor) as client:
            ok("HTTP client", "through Tor" if a.tor else "direct (Tor off)")
            try:
                box = provider.create(client)
            except signup.MailboxError as e:
                return fail("domains, address and token (GET /domains, POST /accounts, POST /token)", e)
            ok("domains", f"an address on {box.address.split('@', 1)[1]}")
            ok("address and token", "made (not printed)")
            try:
                ids = provider.list_ids(client, box)
            except signup.MailboxError as e:
                status = fail("inbox (GET /messages)", e)
            else:
                ok("inbox (GET /messages)", f"{len(ids)} message(s)")
                status = 0
            try:
                provider.discard(client, box)
            except signup.MailboxError as e:
                return fail("delete (DELETE /accounts/{id})", e)
            ok("delete (DELETE /accounts/{id})", "the throwaway address is gone")
            return status
    except TorUnavailable as e:
        return fail("HTTP client (Tor)", e)


if __name__ == "__main__":
    sys.exit(main())
