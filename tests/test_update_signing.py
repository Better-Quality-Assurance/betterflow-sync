"""The agent installs nothing that our release key did not sign.

Before this, Windows and Linux installed whatever archive the release link
returned. Every refusal here is asserted by EFFECT: the running install is
byte-for-byte what it was, and nothing was launched that would replace it.
"""

import base64
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import yaml
from nacl.signing import SigningKey

import src.self_updater as su
from src import __version__, update_signing

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = (
    "https://github.com/Better-Quality-Assurance/betterflow-sync/releases/download/v999.0.0/"
)
NEWER = "999.0.0"
ASSETS = {
    "linux": "BetterFlow-linux-x86_64.AppImage",
    "win32": "BetterFlow-Windows-Update.zip",
    "darwin": "BetterFlow-macOS-arm64.dmg",
}


def _new_private_key() -> str:
    return base64.b64encode(bytes(SigningKey.generate())).decode()


@pytest.fixture
def release_key(monkeypatch):
    """A throwaway key, trusted by the agent for the length of one test."""
    private_key = _new_private_key()
    monkeypatch.setattr(
        update_signing, "TRUSTED_PUBLIC_KEYS", (update_signing.public_key_for(private_key),)
    )
    return private_key


def _artifact_bytes(platform: str) -> bytes:
    if platform == "linux":
        return b"\x7fELF new build"
    if platform == "darwin":
        return b"new dmg"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("BetterFlow.exe", "NEW")
    return buf.getvalue()


def _sig_for(tmp_path: Path, name: str, data: bytes, private_key: str, version: str) -> bytes:
    scratch = tmp_path / "signing"
    scratch.mkdir(exist_ok=True)
    (scratch / name).write_bytes(data)
    return update_signing.sign_file(scratch / name, version, private_key).read_bytes()


class _Exited(BaseException):
    """Stands in for os._exit. BaseException so the updater cannot swallow it."""


class _Machine:
    """A fake installed agent plus a fake release server."""

    def __init__(self, platform: str, tmp_path: Path, monkeypatch):
        self.platform = platform
        self.served: dict[str, bytes] = {}
        self.launched: list = []
        self.flushed = False
        self.extracted_dmg = False
        install = tmp_path / "install"
        install.mkdir()
        if platform == "linux":
            self.app = install / "BetterFlow.AppImage"
            self.app.write_bytes(b"\x7fELF old build")
            self.binary = self.app
        elif platform == "win32":
            self.app = install / "BetterFlow"
            self.app.mkdir()
            self.binary = self.app / "BetterFlow.exe"
            self.binary.write_bytes(b"OLD")
        else:
            self.app = install / "BetterFlow.app"
            (self.app / "Contents" / "MacOS").mkdir(parents=True)
            self.binary = self.app / "Contents" / "MacOS" / "BetterFlow"
            self.binary.write_bytes(b"OLD")
        self.before = self.snapshot()

        monkeypatch.setattr(su.sys, "platform", platform)
        monkeypatch.setattr(su, "_get_app_bundle_path", lambda: self.app)
        monkeypatch.setattr(su.subprocess, "Popen", lambda cmd, **kw: self.launched.append(cmd))
        monkeypatch.setattr(su.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
        monkeypatch.setattr(su.os, "_exit", self._exit)
        monkeypatch.setattr(su.requests, "get", self._get)
        monkeypatch.setattr(su, "_verify_codesign", lambda *a, **k: True)
        monkeypatch.setattr(su, "_extract_from_dmg", self._extract_dmg)

    def _exit(self, code):
        raise _Exited

    def _extract_dmg(self, dmg, extract_dir):
        self.extracted_dmg = True
        macos = extract_dir / "BetterFlow.app" / "Contents" / "MacOS"
        macos.mkdir(parents=True)
        (macos / "BetterFlow").write_bytes(b"NEW")

    def _get(self, url, **kwargs):
        body = self.served.get(url)
        response = requests.Response()
        response.url = url
        response.status_code = 404 if body is None else 200
        response.raw = io.BytesIO(body or b"")
        return response

    def publish(self, data: bytes, sig: bytes | None):
        url = BASE_URL + ASSETS[self.platform]
        self.served[url] = data
        if sig is not None:
            self.served[url + ".sig"] = sig
        return url

    def snapshot(self):
        root = self.app.parent
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def update(self, url: str, delivery: str) -> bool:
        """Run a whole update. True means it got as far as relaunching."""

        def flush():
            self.flushed = True

        try:
            if delivery == "manual":
                return su.apply_update(url, on_pre_exit=flush)
            su.stage_update(url, NEWER)
            return su.apply_staged_update("0.0.1", on_pre_exit=flush)
        except _Exited:
            return True

    def assert_untouched(self):
        assert self.snapshot() == self.before, "the running install was changed"
        assert self.launched == [], "something was launched to replace or restart the app"
        assert not self.flushed
        assert not self.extracted_dmg, "the artifact was opened before it was trusted"


def _bad_release(attack: str, tmp_path: Path, platform: str, key: str):
    """(artifact bytes, signature bytes or None) for one kind of bad release."""
    name = ASSETS[platform]
    data = _artifact_bytes(platform)
    if attack == "unsigned":
        return data, None
    if attack == "tampered":
        sig = _sig_for(tmp_path, name, data, key, NEWER)
        return data + b"evil", sig
    if attack == "unknown-key":
        return data, _sig_for(tmp_path, name, data, _new_private_key(), NEWER)
    if attack == "garbage-sig":
        return data, b"<html>not a signature</html>"
    if attack == "huge-sig":
        good = json.loads(_sig_for(tmp_path, name, data, key, NEWER))
        return data, json.dumps({**good, "pad": "x" * 10_000}).encode()
    if attack == "downgrade":
        # Genuine old build with its genuine signature, re-posted under a new tag.
        return data, _sig_for(tmp_path, name, data, key, "0.0.1")
    if attack == "uncomparable-version":
        return data, _sig_for(tmp_path, name, data, key, "latest")
    if attack == "relabelled-version":
        sig = json.loads(_sig_for(tmp_path, name, data, key, "0.0.1"))
        return data, json.dumps({**sig, "version": NEWER}).encode()
    if attack == "other-assets-signature":
        return data, _sig_for(tmp_path, "BetterFlow-Windows-Setup.exe", data, key, NEWER)
    raise AssertionError(attack)


ATTACKS = [
    "unsigned",
    "tampered",
    "unknown-key",
    "garbage-sig",
    "huge-sig",
    "downgrade",
    "uncomparable-version",
    "relabelled-version",
    "other-assets-signature",
]


@pytest.mark.parametrize("delivery", ["manual", "staged"])
@pytest.mark.parametrize("platform", ["linux", "win32"])
@pytest.mark.parametrize("attack", ATTACKS)
def test_a_bad_release_is_not_installed(
    attack, platform, delivery, release_key, tmp_path, monkeypatch
):
    machine = _Machine(platform, tmp_path, monkeypatch)
    url = machine.publish(*_bad_release(attack, tmp_path, platform, release_key))

    assert machine.update(url, delivery) is False
    machine.assert_untouched()


@pytest.mark.parametrize("attack", ["unsigned", "tampered", "unknown-key", "downgrade"])
def test_macos_refuses_a_bad_signature_even_when_codesign_passes(
    attack, release_key, tmp_path, monkeypatch
):
    machine = _Machine("darwin", tmp_path, monkeypatch)
    url = machine.publish(*_bad_release(attack, tmp_path, "darwin", release_key))

    assert machine.update(url, "manual") is False
    machine.assert_untouched()


@pytest.mark.parametrize("version", [NEWER, __version__])
@pytest.mark.parametrize("delivery", ["manual", "staged"])
@pytest.mark.parametrize("platform", ["linux", "win32", "darwin"])
def test_a_correctly_signed_release_is_installed(
    platform, delivery, version, release_key, tmp_path, monkeypatch
):
    """Positive control: without it, "refuses everything" would pass above."""
    machine = _Machine(platform, tmp_path, monkeypatch)
    data = _artifact_bytes(platform)
    url = machine.publish(
        data, _sig_for(tmp_path, ASSETS[platform], data, release_key, version)
    )

    assert machine.update(url, delivery) is True
    assert machine.flushed
    assert machine.launched
    if platform == "linux":
        assert machine.binary.read_bytes() == data
    elif platform == "darwin":
        assert machine.binary.read_bytes() == b"NEW"
    else:
        # The swap itself is done by the batch file after this process exits.
        bat = Path(machine.launched[0][2])
        assert "xcopy" in bat.read_text(encoding="utf-8")
        assert (bat.parent / "extracted" / "BetterFlow.exe").read_text() == "NEW"


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_an_unforeseen_error_in_verification_refuses(
    platform, release_key, tmp_path, monkeypatch
):
    machine = _Machine(platform, tmp_path, monkeypatch)
    data = _artifact_bytes(platform)
    url = machine.publish(data, _sig_for(tmp_path, ASSETS[platform], data, release_key, NEWER))
    monkeypatch.setattr(
        update_signing, "verify_file", lambda *a, **k: (_ for _ in ()).throw(MemoryError("boom"))
    )

    assert machine.update(url, "manual") is False
    machine.assert_untouched()


def test_a_missing_signature_costs_no_artifact_download(release_key, tmp_path, monkeypatch):
    machine = _Machine("linux", tmp_path, monkeypatch)
    url = machine.publish(_artifact_bytes("linux"), None)
    requested = []
    serve = machine._get
    monkeypatch.setattr(su.requests, "get", lambda u, **k: requested.append(u) or serve(u, **k))

    assert su.stage_update(url, NEWER) is False
    assert requested == [url + ".sig"]


def test_old_agents_and_new_never_pick_a_sig_file_as_the_update():
    from src.update_checker import _find_platform_asset

    for system, platform in (("Linux", "linux"), ("Windows", "win32"), ("Darwin", "darwin")):
        name = ASSETS[platform]
        release = {
            "assets": [
                {"name": name + ".sig", "browser_download_url": BASE_URL + name + ".sig"},
                {"name": name, "browser_download_url": BASE_URL + name},
            ]
        }
        assert _find_platform_asset(release, system=system, arch="arm64") == BASE_URL + name


# -- the keys that ship --------------------------------------------------------


def test_a_placeholder_or_empty_key_list_is_not_usable():
    for keys in ((), ("PLACEHOLDER-run-scripts/make_update_signing_key.py",), ("AAAA",)):
        with pytest.raises(update_signing.UpdateSignatureError):
            update_signing.require_usable_keys(keys)
    update_signing.require_usable_keys((update_signing.public_key_for(_new_private_key()),))


def test_a_release_build_ships_real_public_keys():
    """The build job runs this suite on a v* tag, before packaging."""
    if not os.environ.get("GITHUB_REF", "").startswith("refs/tags/v"):
        pytest.skip("only a tag build ships to users")
    update_signing.require_usable_keys()


def test_the_bundle_selftest_entry_point_exits_zero():
    result = subprocess.run(
        [sys.executable, str(ROOT / "src" / "entry_point.py"), "--selftest-update-signing"],
        capture_output=True,
        text=True,
        timeout=60,
        # The frozen bundle has the ``src`` package importable (build.spec
        # pathex); a source run needs the repo root for the same thing.
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )
    assert result.returncode == 0, result.stderr


# -- the release job's signer --------------------------------------------------


def _run_signer(args, private_key=None, trusted=None, ref=None):
    """The real script, in a child, with the key list it would read swapped."""
    code = (
        "import sys, json, runpy; sys.path.insert(0, sys.argv[1]);"
        "from src import update_signing;"
        "keys = json.loads(sys.argv[2]);"
        "update_signing.TRUSTED_PUBLIC_KEYS = tuple(keys) if keys is not None"
        " else update_signing.TRUSTED_PUBLIC_KEYS;"
        "script = sys.argv[3]; sys.argv = sys.argv[3:];"
        "runpy.run_path(script, run_name='__main__')"
    )
    env = {k: v for k, v in os.environ.items()
           if k not in ("BETTERFLOW_UPDATE_SIGNING_KEY", "GITHUB_REF")}
    if ref is not None:
        env["GITHUB_REF"] = ref
    if private_key is not None:
        env["BETTERFLOW_UPDATE_SIGNING_KEY"] = private_key
    return subprocess.run(
        [sys.executable, "-c", code, str(ROOT), json.dumps(trusted),
         str(ROOT / "scripts" / "sign_release_assets.py"), *map(str, args)],
        capture_output=True, text=True, env=env, timeout=60,
    )


@pytest.fixture
def asset(tmp_path):
    path = tmp_path / ASSETS["linux"]
    path.write_bytes(b"\x7fELF release")
    return path


def test_signer_signs_and_verifies(asset):
    key = _new_private_key()
    trusted = [update_signing.public_key_for(key)]

    signed = _run_signer([asset], private_key=key, trusted=trusted)
    assert signed.returncode == 0, signed.stderr
    assert key not in signed.stdout + signed.stderr
    assert update_signing.verify_file(asset, trusted) == __version__
    assert _run_signer(["--verify", asset], trusted=trusted).returncode == 0

    asset.write_bytes(b"changed after signing")
    assert _run_signer(["--verify", asset], trusted=trusted).returncode != 0


@pytest.mark.parametrize("case", ["no-secret", "empty-secret", "not-a-key", "foreign-key",
                                  "placeholder-list", "missing-asset"])
def test_signer_fails_rather_than_releasing(case, asset):
    key = _new_private_key()
    trusted = [update_signing.public_key_for(key)]
    args = [asset]
    if case == "no-secret":
        key = None
    elif case == "empty-secret":
        key = ""
    elif case == "not-a-key":
        key = "s3cret-not-base64!"
    elif case == "foreign-key":
        key = _new_private_key()
    elif case == "placeholder-list":
        trusted = ["PLACEHOLDER-run-scripts/make_update_signing_key.py"]
    elif case == "missing-asset":
        args = [asset, asset.with_name("absent.dmg")]

    result = _run_signer(args, private_key=key, trusted=trusted)

    assert result.returncode != 0
    assert not update_signing.signature_path(asset).exists()
    if key:
        assert key not in result.stdout + result.stderr


def test_the_backup_key_alone_can_sign_a_release_both_keys_trust(asset):
    main_key, backup_key = _new_private_key(), _new_private_key()
    trusted = [update_signing.public_key_for(k) for k in (main_key, backup_key)]

    signed = _run_signer([asset], private_key=backup_key, trusted=trusted)

    assert signed.returncode == 0, signed.stderr
    assert update_signing.verify_file(asset, trusted) == __version__


@pytest.mark.parametrize("tag, allowed", [
    (f"v{__version__}", True),
    (f"v{__version__}-beta.2", True),
    (f"v{__version__}-rc.1", True),
    ("v999.0.0", False),
    ("v999.0.0-beta.1", False),
    (f"v{__version__}.1", False),
    (__version__, False),
])
def test_signer_refuses_a_tag_that_is_not_the_built_version(tag, allowed, asset):
    key = _new_private_key()

    result = _run_signer(
        [asset], private_key=key, trusted=[update_signing.public_key_for(key)],
        ref=f"refs/tags/{tag}",
    )

    assert (result.returncode == 0) is allowed, result.stderr
    assert update_signing.signature_path(asset).exists() is allowed


# -- the key generator (never run for real) ------------------------------------


def _load_key_script():
    import runpy

    return runpy.run_path(str(ROOT / "scripts" / "make_update_signing_key.py"))


def _fake_gh(monkeypatch, module, existing=(), env_rc=0, list_rc=0, set_rc=0):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs.get("input")))
        if cmd[1] == "api":
            return SimpleNamespace(returncode=env_rc, stderr="HTTP 404", stdout="{}")
        if cmd[2] == "list":
            return SimpleNamespace(
                returncode=list_rc, stderr="nope",
                stdout=json.dumps([{"name": n} for n in existing]),
            )
        return SimpleNamespace(returncode=set_rc, stderr="nope", stdout="")

    monkeypatch.setattr(module["subprocess"], "run", run)
    return calls


def test_key_script_stores_the_main_key_in_the_release_environment(monkeypatch, capsys):
    module = _load_key_script()
    calls = _fake_gh(monkeypatch, module)

    module["main"]([])

    environment, listing, setting = (cmd for cmd, _ in calls)
    assert environment[:2] == ["gh", "api"] and environment[2].endswith("/environments/release")
    for cmd in (listing, setting):
        assert cmd[cmd.index("--env") + 1] == "release", cmd
    assert setting[:4] == ["gh", "secret", "set", "BETTERFLOW_UPDATE_SIGNING_KEY"]
    private_key = calls[-1][1]
    assert private_key not in " ".join(setting)
    out = capsys.readouterr()
    assert private_key not in out.out + out.err
    assert out.out.strip().splitlines()[-1] == update_signing.public_key_for(private_key)


def test_key_script_refuses_without_the_release_environment(monkeypatch):
    module = _load_key_script()
    calls = _fake_gh(monkeypatch, module, env_rc=1)

    with pytest.raises(SystemExit, match="'release' environment does not exist"):
        module["main"]([])

    assert len(calls) == 1


@pytest.mark.parametrize("gh", [
    {"existing": ["BETTERFLOW_UPDATE_SIGNING_KEY"]},
    {"list_rc": 1},
])
def test_key_script_never_overwrites_a_key_it_cannot_rule_out(gh, monkeypatch):
    module = _load_key_script()
    calls = _fake_gh(monkeypatch, module, **gh)

    with pytest.raises(SystemExit):
        module["main"]([])

    assert not any("set" in cmd for cmd, _ in calls)


def test_key_script_prints_no_public_key_when_gh_did_not_store_it(monkeypatch, capsys):
    module = _load_key_script()
    _fake_gh(monkeypatch, module, set_rc=1)

    with pytest.raises(SystemExit):
        module["main"]([])

    assert capsys.readouterr().out == ""


def test_backup_prints_a_keypair_once_and_touches_nothing(monkeypatch, capsys, tmp_path):
    module = _load_key_script()
    calls = _fake_gh(monkeypatch, module)
    monkeypatch.setattr(module["sys"].stdout, "isatty", lambda: True)
    monkeypatch.chdir(tmp_path)

    module["main"](["--backup"])

    out = capsys.readouterr().out
    assert "password manager" in out and "will not be shown again" in out
    private_key, public_key = [
        line for line in out.splitlines() if len(line) == 44 and line.endswith("=")
    ]
    assert update_signing.public_key_for(private_key) == public_key
    assert out.count(private_key) == 1
    assert calls == []
    assert list(tmp_path.rglob("*.*")) == []


def test_backup_refuses_to_print_into_a_pipe_or_file(monkeypatch, capsys):
    module = _load_key_script()
    calls = _fake_gh(monkeypatch, module)
    monkeypatch.setattr(module["sys"].stdout, "isatty", lambda: False)

    with pytest.raises(SystemExit):
        module["main"](["--backup"])

    assert capsys.readouterr().out == ""
    assert calls == []


def test_a_misspelt_flag_does_not_write_the_main_secret(monkeypatch):
    module = _load_key_script()
    calls = _fake_gh(monkeypatch, module)

    with pytest.raises(SystemExit):
        module["main"](["--bakcup"])

    assert calls == []


# -- the workflow that must run all of it --------------------------------------


def _step(job: str, name: str) -> str:
    start = job.index(f"- name: {name}\n")
    end = job.find("\n      - ", start)
    return job[start:end if end != -1 else len(job)]


def test_release_workflow_signs_verifies_and_cannot_skip_either():
    workflow = (ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    build, release = workflow.split("\n  release:\n")

    sign = _step(release, "Sign release assets")
    verify = _step(release, "Verify signatures against the embedded public keys")
    publish = _step(release, "Create Release")
    assert "secrets.BETTERFLOW_UPDATE_SIGNING_KEY" in sign
    assert "scripts/sign_release_assets.py $RELEASE_ASSETS" in sign
    assert "scripts/sign_release_assets.py --verify $RELEASE_ASSETS" in verify
    for step in (sign, verify):
        assert "if:" not in step and "continue-on-error" not in step and "||" not in step
    assert release.index(sign) < release.index(verify) < release.index(publish)

    assert "fail_on_unmatched_files: true" in publish
    assert "artifacts/*.sig" in publish
    published = {line.strip() for line in publish.splitlines()
                 if line.strip().startswith("artifacts/BetterFlow")}
    listed = release.split("RELEASE_ASSETS: >-")[1].split("steps:")[0].split()
    assert published and set(listed) == published, "an asset is published unsigned"

    selftest = _step(build, "Check the bundle can verify update signatures")
    assert '"$APP" --selftest-update-signing' in selftest
    assert "if:" not in selftest and "continue-on-error" not in selftest


def test_only_the_approval_gated_release_job_can_read_the_signing_key():
    readers = []
    for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        job = None
        in_jobs = False
        for line in path.read_text(encoding="utf-8").splitlines():
            if line and not line[0].isspace() and not line.startswith("#"):
                in_jobs = line == "jobs:"
            elif in_jobs and len(line) - len(line.lstrip()) == 2 and line.endswith(":"):
                job = line.strip()[:-1]
            if "secrets.BETTERFLOW_UPDATE_SIGNING_KEY" in line or "secrets: inherit" in line:
                readers.append((path.name, job))
    assert readers == [("build.yml", "release")]

    workflow = (ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    release = workflow.split("\n  release:\n")[1]
    job_keys = release.split("\n    steps:\n")[0]
    assert "\n    environment: release\n" in "\n" + job_keys + "\n"


def test_the_release_job_installs_only_hash_pinned_code_and_keeps_no_token():
    workflow = (ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")
    release = workflow.split("\n  release:\n")[1]

    installs = [line.strip() for line in release.splitlines() if "pip install" in line]
    assert installs == [
        "pip install --require-hashes --only-binary=:all: -r requirements-release-signing.txt"
    ]
    assert "persist-credentials: false" in release.split("Set up Python")[0]

    pins = (ROOT / "requirements-release-signing.txt").read_text(encoding="utf-8")
    requirements = [line for line in pins.splitlines() if "==" in line]
    assert any(line.startswith("pynacl==1.6.2 ") for line in requirements)
    assert pins.count("--hash=sha256:") >= len(requirements)


def test_every_workflow_file_is_valid_yaml():
    for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        assert yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"], path.name
