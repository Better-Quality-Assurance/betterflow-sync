#!/usr/bin/env python3
"""Create an update signing key. Run by a human on their own machine.

    pip install 'pynacl>=1.6.2,<2'
    python scripts/make_update_signing_key.py            # the main key
    python scripts/make_update_signing_key.py --backup   # the backup key

Create the ``release`` environment on the repository first. The main private key
goes from memory straight into that environment's secret through ``gh``'s stdin;
it is never printed and never written to disk.

``--backup`` touches nothing on GitHub. It prints the private key once, to be
saved in a password manager, and writes it nowhere.

Both public keys go into TRUSTED_PUBLIC_KEYS in src/update_signing.py, so that a
lost or leaked main key can be replaced without reinstalling every agent (see
"Break-glass" in docs/SIGNING.md).

GitHub secrets are write-only, so there is no other copy of the main key. This
script therefore refuses to overwrite it unless given --replace.
"""

import base64
import json
import subprocess
import sys

from nacl.signing import SigningKey

REPO = "Better-Quality-Assurance/betterflow-sync"
SECRET_NAME = "BETTERFLOW_UPDATE_SIGNING_KEY"
ENVIRONMENT = "release"


def _require_environment() -> None:
    result = subprocess.run(
        ["gh", "api", f"repos/{REPO}/environments/{ENVIRONMENT}"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"The {ENVIRONMENT!r} environment does not exist on {REPO} (or gh cannot see "
            "it). Create it, with a required reviewer, before creating the key. "
            f"Nothing was changed. gh said: {result.stderr.strip()}"
        )


def _existing_secrets() -> set[str]:
    result = subprocess.run(
        ["gh", "secret", "list", "--env", ENVIRONMENT, "--repo", REPO, "--json", "name"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        # Cannot tell whether a key exists, so do not risk overwriting one.
        raise SystemExit(f"Could not list secrets on {REPO}: {result.stderr.strip()}")
    return {entry["name"] for entry in json.loads(result.stdout)}


def _public_b64(key: SigningKey) -> str:
    return base64.b64encode(bytes(key.verify_key)).decode()


def _make_backup() -> None:
    if not sys.stdout.isatty():
        # A pipe or redirect would put the private key in a file or a log.
        raise SystemExit("--backup prints a private key: run it directly in a terminal.")
    key = SigningKey.generate()
    print("BACKUP PRIVATE KEY. Save this in your password manager NOW.")
    print("It will not be shown again and is stored nowhere else.")
    print()
    print(base64.b64encode(bytes(key)).decode())
    print()
    print("Backup public key, for TRUSTED_PUBLIC_KEYS in src/update_signing.py:")
    print()
    print(_public_b64(key))


def _make_main(replace: bool) -> None:
    _require_environment()
    if SECRET_NAME in _existing_secrets() and not replace:
        raise SystemExit(
            f"{SECRET_NAME} already exists in the {ENVIRONMENT!r} environment. Overwriting "
            "it destroys the key installed agents trust. Nothing was changed."
        )
    key = SigningKey.generate()
    result = subprocess.run(
        ["gh", "secret", "set", SECRET_NAME, "--env", ENVIRONMENT, "--repo", REPO],
        input=base64.b64encode(bytes(key)).decode(), capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise SystemExit(f"gh secret set failed, nothing was stored: {result.stderr.strip()}")
    print(f"Secret {SECRET_NAME} is set in the {ENVIRONMENT!r} environment of {REPO}.")
    print("Main public key, for TRUSTED_PUBLIC_KEYS in src/update_signing.py:")
    print()
    print(_public_b64(key))


def main(argv: list[str]) -> None:
    if argv == ["--backup"]:
        _make_backup()
    elif argv in ([], ["--replace"]):
        _make_main(replace=bool(argv))
    else:
        # A misspelt --backup must not fall through to writing the main secret.
        raise SystemExit("usage: make_update_signing_key.py [--backup | --replace]")


if __name__ == "__main__":
    main(sys.argv[1:])
