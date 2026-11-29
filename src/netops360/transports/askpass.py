"""SSH_ASKPASS helper: prints the password from the 0600 credentials file.

OpenSSH runs ``$SSH_ASKPASS "<prompt>"`` and reads the answer from stdout. We
answer only password prompts; anything else (e.g. an unexpected host-key
question) gets exit status 1 so ssh fails closed. The credentials file path
comes from ``NETOPS360_SSH_CREDENTIALS``; the password itself is never in the
environment, on a command line, or in a log.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from netops360.errors import TransportError
from netops360.transports.ssh import ASKPASS_CREDENTIALS_ENV, FileCredentialProvider


def answer(prompt: str, env: dict[str, str] | os._Environ[str]) -> str | None:
    if "password" not in prompt.lower():
        return None
    path = env.get(ASKPASS_CREDENTIALS_ENV)
    if not path:
        return None
    try:
        return FileCredentialProvider(Path(path)).password()
    except TransportError:
        return None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    pw = answer(" ".join(args), os.environ)
    if pw is None:
        return 1
    sys.stdout.write(pw + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
