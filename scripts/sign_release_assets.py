#!/usr/bin/env python3
"""Sign release assets, or verify them against the keys the agent ships with.

    BETTERFLOW_UPDATE_SIGNING_KEY=... scripts/sign_release_assets.py FILE...
    scripts/sign_release_assets.py --verify FILE...

Run by the release job. Every failure exits non-zero: a release without valid
signatures would leave every verifying agent unable to update.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import __version__, update_signing  # noqa: E402

SECRET_NAME = "BETTERFLOW_UPDATE_SIGNING_KEY"


def _sign(assets: list[Path]) -> None:
    private_key = os.environ.get(SECRET_NAME, "").strip()
    if not private_key:
        raise SystemExit(f"::error::{SECRET_NAME} is not set - refusing to release unsigned assets")
    update_signing.require_usable_keys()
    try:
        public_key = update_signing.public_key_for(private_key)
    except ValueError:
        # `from None`: the chained message could quote the secret.
        raise SystemExit(f"::error::{SECRET_NAME} is not a base64 Ed25519 private key") from None
    if public_key not in update_signing.TRUSTED_PUBLIC_KEYS:
        raise SystemExit(
            f"::error::{SECRET_NAME} belongs to public key {public_key}, which is not "
            "in TRUSTED_PUBLIC_KEYS - agents would reject this release"
        )
    for asset in assets:
        print(f"signed {update_signing.sign_file(asset, __version__, private_key).name}")


def _verify(assets: list[Path]) -> None:
    update_signing.require_usable_keys()
    for asset in assets:
        version = update_signing.verify_file(asset)
        if version != __version__:
            raise SystemExit(f"::error::{asset.name} is signed as {version}, not {__version__}")
        print(f"verified {asset.name} ({version})")


def main(argv: list[str]) -> None:
    verify = argv[:1] == ["--verify"]
    assets = [Path(a) for a in (argv[1:] if verify else argv)]
    if not assets:
        raise SystemExit("::error::no assets given")
    missing = [str(a) for a in assets if not a.is_file()]
    if missing:
        raise SystemExit(f"::error::missing release assets: {', '.join(missing)}")
    (_verify if verify else _sign)(assets)


if __name__ == "__main__":
    main(sys.argv[1:])
