#!/usr/bin/env python3
"""Create the update signing key. Run by a human, once, on their own machine.

    pip install 'pynacl>=1.6.2,<2'
    python scripts/make_update_signing_key.py

The private key goes from memory straight into the GitHub Actions secret through
``gh``'s stdin. It is never printed and never written to disk. Only the public
key is printed: paste it into TRUSTED_PUBLIC_KEYS in src/update_signing.py.

GitHub secrets are write-only, so there is no other copy. This script therefore
refuses to overwrite an existing secret: doing so destroys the only key that
installed agents trust. Pass --replace only if you mean exactly that (see the
rotation notes in src/update_signing.py).
"""

import base64
import json
import subprocess
import sys

from nacl.signing import SigningKey

REPO = "Better-Quality-Assurance/betterflow-sync"
SECRET_NAME = "BETTERFLOW_UPDATE_SIGNING_KEY"


def _existing_secrets() -> set[str]:
    result = subprocess.run(
        ["gh", "secret", "list", "--repo", REPO, "--json", "name"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        # Cannot tell whether a key exists, so do not risk overwriting one.
        raise SystemExit(f"Could not list secrets on {REPO}: {result.stderr.strip()}")
    return {entry["name"] for entry in json.loads(result.stdout)}


def main(argv: list[str]) -> None:
    if SECRET_NAME in _existing_secrets() and "--replace" not in argv:
        raise SystemExit(
            f"{SECRET_NAME} already exists on {REPO}. Overwriting it destroys the key "
            "installed agents trust. Nothing was changed."
        )
    key = SigningKey.generate()
    result = subprocess.run(
        ["gh", "secret", "set", SECRET_NAME, "--repo", REPO],
        input=base64.b64encode(bytes(key)).decode(), capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise SystemExit(f"gh secret set failed, nothing was stored: {result.stderr.strip()}")
    print(f"Secret {SECRET_NAME} is set on {REPO}.")
    print("Public key, for TRUSTED_PUBLIC_KEYS in src/update_signing.py:")
    print()
    print(base64.b64encode(bytes(key.verify_key)).decode())


if __name__ == "__main__":
    main(sys.argv[1:])
