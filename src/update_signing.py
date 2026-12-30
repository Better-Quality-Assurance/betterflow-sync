"""Ed25519 signatures on release artifacts.

Every release asset is published with a detached ``<asset>.sig`` next to it. CI
signs with a private key held only in the GitHub Actions secret
``BETTERFLOW_UPDATE_SIGNING_KEY``; the agent refuses to install anything that no
key in ``TRUSTED_PUBLIC_KEYS`` signed. This module is the single implementation
of that message: CI signs with it and the agent verifies with it.

What is signed is not the file alone but the asset name, the version built into
it, and the file's SHA-512. Without the version, a genuine old build and its
genuine old signature could be re-attached to a newer release tag and every
agent would "upgrade" to it.

Rotating the key: agents in the field only trust the list they shipped with.
Add the new public key here, release that signed with the OLD key, and only once
the fleet runs it switch the secret to the new key. Switching first strands
every installed agent.
"""

import base64
import hashlib
import json
import tempfile
from pathlib import Path
from typing import Iterable, Optional

from nacl.signing import SigningKey, VerifyKey

# Base64 of the raw 32-byte public keys, printed by
# scripts/make_update_signing_key.py. The placeholder is not a key: nothing
# verifies against it, a tag build fails on it (tests/test_update_signing.py)
# and the release job refuses to sign (scripts/sign_release_assets.py).
TRUSTED_PUBLIC_KEYS: tuple[str, ...] = (
    # Main key (created 2026-12-30; private half only in the GitHub `release`
    # environment secret BETTERFLOW_UPDATE_SIGNING_KEY).
    "izBF9Ie9LBAz2DwTOZexPNELzMpabFAHZuOM7TG8BEw=",
    # Backup key (created 2026-12-30; private half only in Tudor's password
    # manager). Break-glass use: docs/SIGNING.md.
    "xizicCpVlOKO4MmLT/VgDT+RURxwzbWdaoaNB8P4DHc=",
)

SIGNATURE_SUFFIX = ".sig"
_MAX_SIGNATURE_BYTES = 4096
_CONTEXT = b"betterflow-update-v1"


class UpdateSignatureError(Exception):
    """The artifact is not provably ours. Never install it."""


def signature_path(artifact: Path) -> Path:
    return artifact.with_name(artifact.name + SIGNATURE_SUFFIX)


def _key_bytes(value: str) -> bytes:
    raw = base64.b64decode(value, validate=True)
    if len(raw) != 32:
        raise ValueError("an Ed25519 key is 32 bytes")
    return raw


def require_usable_keys(trusted_keys: Optional[Iterable[str]] = None) -> None:
    """Raise unless the list is non-empty and every entry is a real public key."""
    keys = tuple(TRUSTED_PUBLIC_KEYS if trusted_keys is None else trusted_keys)
    if not keys:
        raise UpdateSignatureError("no trusted update keys are embedded")
    for key in keys:
        try:
            _key_bytes(key)
        except ValueError as e:
            raise UpdateSignatureError(
                f"trusted update key {key!r} is not a public key: {e}"
            ) from e


def _signed_message(artifact: Path, version: str) -> bytes:
    digest = hashlib.sha512()
    with open(artifact, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return b"\0".join(
        [_CONTEXT, artifact.name.encode(), version.encode(), digest.digest()]
    )


def public_key_for(private_key_b64: str) -> str:
    key = SigningKey(_key_bytes(private_key_b64))
    return base64.b64encode(bytes(key.verify_key)).decode()


def sign_file(artifact: Path, version: str, private_key_b64: str) -> Path:
    """Write ``<artifact>.sig`` and return its path."""
    key = SigningKey(_key_bytes(private_key_b64))
    signature = key.sign(_signed_message(artifact, version)).signature
    out = signature_path(artifact)
    out.write_text(
        json.dumps(
            {"version": version, "signature": base64.b64encode(signature).decode()}
        )
    )
    return out


def selftest() -> None:
    """Sign and verify a throwaway file. Raises if this build cannot verify.

    CI runs the FROZEN app with --selftest-update-signing on every platform: a
    bundle missing libsodium would refuse every update it is ever offered, and
    could not be repaired by one.
    """
    private_key = base64.b64encode(bytes(SigningKey.generate())).decode()
    with tempfile.TemporaryDirectory() as tmp:
        artifact = Path(tmp) / "selftest.bin"
        artifact.write_bytes(b"selftest")
        sign_file(artifact, "0.0.0", private_key)
        if verify_file(artifact, [public_key_for(private_key)]) != "0.0.0":
            raise UpdateSignatureError("selftest returned the wrong version")


def verify_file(artifact: Path, trusted_keys: Optional[Iterable[str]] = None) -> str:
    """Return the signed version of ``artifact``, or raise UpdateSignatureError.

    Reads ``<artifact>.sig``. A missing, oversized or malformed signature file,
    an unknown key and a changed artifact all raise.
    """
    keys = tuple(TRUSTED_PUBLIC_KEYS if trusted_keys is None else trusted_keys)
    try:
        with open(signature_path(artifact), "rb") as f:
            raw = f.read(_MAX_SIGNATURE_BYTES + 1)
        if len(raw) > _MAX_SIGNATURE_BYTES:
            raise UpdateSignatureError("signature file is too large")
        data = json.loads(raw)
        version = data["version"]
        if not isinstance(version, str):
            raise UpdateSignatureError("signature file has no version")
        signature = base64.b64decode(data["signature"], validate=True)
        message = _signed_message(artifact, version)
    except UpdateSignatureError:
        raise
    except Exception as e:
        raise UpdateSignatureError(f"signature unreadable: {e!r}") from e

    for key in keys:
        try:
            VerifyKey(_key_bytes(key)).verify(message, signature)
        except Exception:
            # Not this key (or not a key at all, e.g. the placeholder). Falling
            # out of the loop is the refusal.
            continue
        return version
    raise UpdateSignatureError("not signed by any trusted update key")
