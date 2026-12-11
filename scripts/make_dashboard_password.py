"""Make the dashboard login hash for remote mode (``dashboard.remote: true``).

Run:
    .venv\\Scripts\\python.exe scripts/make_dashboard_password.py

It asks for the password twice (nothing is shown while typing) and prints a ``DASHBOARD_PASSWORD_HASH=...`` line.
Paste that line, plus ``DASHBOARD_USER=<your user name>``, into ``.env`` yourself. This script never writes
``.env`` and never prints or stores the plain password.
"""

from __future__ import annotations

import getpass
import sys

from fxbot.dashboard.auth import hash_password, verify_password

MIN_LENGTH = 12


def main() -> int:
    pw = getpass.getpass("Dashboard password: ")
    if len(pw) < MIN_LENGTH:
        print(f"Too short: use at least {MIN_LENGTH} characters.", file=sys.stderr)
        return 1
    if getpass.getpass("Repeat the password: ") != pw:
        print("The two passwords differ. Nothing was made.", file=sys.stderr)
        return 1
    encoded = hash_password(pw)
    assert verify_password(pw, encoded)
    print("\nPaste this line into .env (and set DASHBOARD_USER too):\n")
    print(f"DASHBOARD_PASSWORD_HASH={encoded}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
