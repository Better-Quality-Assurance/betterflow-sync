# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec file for BetterFlow."""

import platform
import re
import sys
from datetime import date
from pathlib import Path

block_cipher = None

# Allow overriding target architecture via environment variable (e.g. x86_64, arm64)
import os
TARGET_ARCH = os.environ.get("TARGET_ARCH") or None

# Read version from src/__init__.py (single source of truth)
_version_file = Path(SPECPATH) / "src" / "__init__.py"
_version_match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', _version_file.read_text())
APP_VERSION = _version_match.group(1) if _version_match else "0.0.0"

# Resolve the human-facing release version (carries -beta.N/-rc.N from the tag,
# so a prerelease build is distinguishable in the tray). APP_VERSION stays
# numeric for CFBundleVersion; RELEASE_VERSION is display-only.
import subprocess
sys.path.insert(0, str(Path(SPECPATH) / "src"))
from release_version import format_release_version
try:
    _git_tag = subprocess.run(
        ["git", "describe", "--tags", "--exact-match"],
        capture_output=True, text=True, cwd=str(SPECPATH),
    ).stdout.strip()
except Exception:
    _git_tag = ""
RELEASE_VERSION = format_release_version(
    os.environ.get("GITHUB_REF_NAME", ""), _git_tag, APP_VERSION
)

# Stamp build metadata into _build_info.py
_build_info = Path(SPECPATH) / "src" / "_build_info.py"
_build_info.write_text(
    f'"""Build metadata - regenerated at build time."""\n\n'
    f'APP_VERSION = "{APP_VERSION}"\n'
    f'RELEASE_VERSION = "{RELEASE_VERSION}"\n'
    f'BUILD_DATE = "{date.today().isoformat()}"\n'
)

# Stamp the (optional) error-reporting DSN into a gitignored module so it ships
# inside the bundle but never lands in source control. Values are empty unless
# the corresponding BETTERFLOW_ERROR_* env vars are set on the build machine.
_build_secrets = Path(SPECPATH) / "src" / "_build_secrets.py"
_build_secrets.write_text(
    '"""Build-time secrets — generated, gitignored, never committed."""\n\n'
    f'ERROR_DSN = {os.environ.get("BETTERFLOW_ERROR_DSN")!r}\n'
    f'ERROR_ENDPOINT = {os.environ.get("BETTERFLOW_ERROR_ENDPOINT")!r}\n'
    f'ERROR_ENV = {os.environ.get("BETTERFLOW_ERROR_ENV")!r}\n'
)

# Determine platform
is_mac = platform.system() == "Darwin"
is_windows = platform.system() == "Windows"
is_linux = platform.system() == "Linux"

# Paths
root_dir = Path(SPECPATH)
src_dir = root_dir / "src"
resources_dir = root_dir / "resources"

# Data files
datas = [
    (str(resources_dir), "resources"),
]

# Tracker binaries (included as binaries to preserve execute permissions)
if is_mac:
    aw_platform = "darwin"
elif is_windows:
    aw_platform = "windows"
else:
    aw_platform = "linux"
aw_dir = resources_dir / "trackers" / aw_platform
aw_binaries = []
if aw_dir.exists():
    for binary in aw_dir.rglob("*"):
        if binary.is_file():
            rel_parent = binary.relative_to(aw_dir).parent
            target_dir = Path("resources/trackers") / aw_platform / rel_parent
            aw_binaries.append((str(binary), str(target_dir)))

# Fail the BUILD rather than ship a DMG whose trackers do not match it.
#
# Two ways that happened, both silent, and neither visible in the artifact's
# filename — which is the whole problem, since the filename is what a human
# checks:
#
#   1. No trackers at all. `aw_dir.exists()` above is optional, so a clean tree
#      built without `make download-aw` produced an installer that looks normal
#      and captures nothing.
#   2. The OTHER architecture's trackers. `resources/trackers/darwin` has no
#      arch dimension — one build ships one architecture — so an arm64 tree left
#      by a previous leg sails into an x86_64 DMG. That is #216 recreated on
#      Intel, and the runtime gate CANNOT catch it: on a real Intel Mac
#      `_rosetta_required()` answers False (the host is not arm64) and
#      `_tracker_reinstall_reason()` answers None (the bundled copy is equally
#      unrunnable there), so it spawns and EBADARCHes every 60s forever.
#
# This is the only check on that path: `make ship` calls PyInstaller directly,
# so download_aw.py's own arch guard never runs there.
if is_mac:
    if not aw_binaries:
        raise SystemExit(
            "build.spec: no tracker binaries under %s — run `make download-aw` "
            "first. Shipping without them produces an installer that captures "
            "nothing and says nothing." % aw_dir
        )
    if TARGET_ARCH:
        # `macho_arches` owns the rule, exactly as it does for the start gate,
        # the reinstall decision and download_aw.arch_mismatch — the fourth
        # caller of one implementation, not a fourth spelling of it. A private
        # header reader here would be narrower than the shipped one (it would
        # miss byte-swapped and 32-bit magics, and universal binaries) and,
        # since every unparsed file is skipped, it would fail toward SHIPPING.
        # It is also the only rule on this path with no test of its own:
        # `make ship` calls PyInstaller directly, so download_aw.py's guard
        # never runs. `src/` is already on sys.path above, and machine_arch is
        # stdlib-only by design.
        from machine_arch import macho_arches

        _wrong = []
        for _src, _ in aw_binaries:
            _arches = macho_arches(_src)
            # An empty set is "could not tell" (data files, scripts, anything
            # not Mach-O), never evidence of a mismatch. A universal binary
            # carries the target among its slices and satisfies any leg.
            if _arches and TARGET_ARCH not in _arches:
                _wrong.append((_src, "/".join(sorted(_arches))))
        if _wrong:
            raise SystemExit(
                "build.spec: TARGET_ARCH=%s but %d bundled tracker file(s) are a "
                "different architecture, e.g. %s (%s). Run "
                "`TARGET_ARCH=%s make download-aw` before building, or this DMG "
                "ships trackers it cannot execute."
                % (TARGET_ARCH, len(_wrong), _wrong[0][0], _wrong[0][1], TARGET_ARCH)
            )

# Collect Tcl/Tk data files so tkinter works in the bundle
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs
tcl_tk_datas = collect_data_files("tkinter")
tcl_tk_binaries = collect_dynamic_libs("_tkinter")

# Certifi CA bundle. requests verifies TLS against certifi.where(), which in a
# frozen build resolves to _internal/certifi/cacert.pem. If that file isn't
# collected (PyInstaller hook didn't run) — or an antivirus clips it from the
# install — EVERY HTTPS sync dies with "Could not find a suitable TLS CA
# certificate bundle" and tracking silently stops uploading (reported on
# Windows 2026-06-18: ~1h40m total sync blackout, recovered only on restart).
# Collect it explicitly so the canonical copy is deterministic, AND ship a
# redundant copy under resources/ so a single clipped file doesn't take down
# all sync — sync/http_client._resolve_ca_bundle() falls back to it at runtime.
import certifi as _certifi
certifi_datas = collect_data_files("certifi")
certifi_fallback = [(str(Path(_certifi.where())), "resources")]

# Platform-specific hidden imports (tray backend, keyring backend, native libs).
if is_mac:
    platform_hiddenimports = [
        "pystray._darwin",
        "keyring.backends.macOS",
        # macOS frameworks for in-process watchers (CGEventTap, AX API, etc.)
        "Quartz",
        "CoreFoundation",
        "AppKit",
        "Foundation",
        "SystemConfiguration",
        "ApplicationServices",
    ]
elif is_windows:
    platform_hiddenimports = [
        # zoneinfo finds no IANA database on Windows and falls back to the machine's
        # local timezone — which would let an employee shift their own enforced
        # working-hours window by changing the PC clock. tzdata is a data-only
        # package, so PyInstaller does not detect it by import analysis.
        "tzdata",
        "pystray._win32",
        "keyring.backends.Windows",
    ]
else:  # Linux
    platform_hiddenimports = [
        "pystray._appindicator",
        "pystray._xorg",
        "gi",
        "gi.repository.Gtk",
        "gi.repository.AyatanaAppIndicator3",
        "Xlib",
        "Xlib.support.unix_connect",
        "keyring.backends.SecretService",
        "secretstorage",
        "jeepney",
        "jeepney.io.blocking",
        "jeepney.bus_messages",
    ]

# Hidden imports for pystray, keyring backends, and our modules
hiddenimports = [
    *platform_hiddenimports,
    "tkinter",
    "_tkinter",
    "PIL._tkinter_finder",
    "apscheduler.triggers.interval",
    "apscheduler.schedulers.background",
    "certifi",  # TLS CA bundle for requests; data file collected via certifi_datas
    "psutil",  # Foreground-process CPU sampling for activity detection

    # Our modules (absolute imports from src/)
    "config",
    "sync",
    "sync.aw_client",
    "sync.bf_client",
    "sync.sync_engine",
    "sync.queue",
    "sync.retry",
    "sync.protocols",
    "auth",
    "auth.keychain",
    "auth.config_access",
    "auth.login",
    "ui",
    "ui.tray",
    "ui.permissions",
    "ui.setup_wizard",
    # Imported lazily inside BetterFlowApp._show_privacy_notice_if_needed, so
    # the bundle needs it named here — a missing module there is an ImportError
    # the unit suite (which imports by path) can never see.
    "ui.privacy_notice_window",
    "privacy_notice",
    "aw_manager",
    "autostart",
    "windows_tray",  # Windows 11 tray-icon promotion (best-effort, win-only)
    "error_reporter",  # Failure reporting to betterqa-bot logs channel
    "native_crash_log",  # faulthandler dump to a file + next-launch report
    "_build_secrets",  # Generated at build time (baked DSN); gitignored
    "display_info",
    "reminders",
    "notifications",
    "self_updater",
    "update_signing",  # release signature check; selftested in CI
    # PyNaCl's compiled module imports this from C, where the analysis cannot see
    # it. Without it the macOS bundle cannot verify, so cannot update at all.
    "_cffi_backend",
    "update_checker",
    "system_events",
    "macos_terminate",  # applicationShouldTerminate: hook (#332), imported by ui.tray
    "auth.browser_auth",
    "sync.macos_window_watcher",
    "sync.macos_input_watcher",
    "sync.input_span",  # Held input span rule, imported by both input senders
    "sync.foreground_activity",  # Foreground-CPU activity detection
    "_build_info",  # Generated at build time by the spec preamble
]

a = Analysis(
    [str(src_dir / "entry_point.py")],
    pathex=[str(root_dir), str(src_dir)],
    binaries=aw_binaries + tcl_tk_binaries,
    datas=datas + tcl_tk_datas + certifi_datas + certifi_fallback,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "matplotlib",
        "numpy",
        "pandas",
        "scipy",
        "pytest",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

if is_mac:
    exe = EXE(
        pyz,
        a.scripts,
        exclude_binaries=True,
        name="BetterFlow",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=True,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=TARGET_ARCH,
        codesign_identity=None,
        entitlements_file=None,
        icon=str(resources_dir / "icon.icns") if (resources_dir / "icon.icns").exists() else None,
    )

    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=True,
        name="BetterFlow",
    )

    app = BUNDLE(
        coll,
        name="BetterFlow.app",
        icon=str(resources_dir / "icon.icns") if (resources_dir / "icon.icns").exists() else None,
        bundle_identifier="co.betterqa.betterflow",
        info_plist={
            "CFBundleName": "BetterFlow",
            "CFBundleDisplayName": "BetterFlow",
            "CFBundleVersion": APP_VERSION,
            "CFBundleShortVersionString": APP_VERSION,
            "LSUIElement": True,  # Hide from dock (menu bar app)
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "10.15",
            "NSRequiresAquaSystemAppearance": True,
            "NSAppleEventsUsageDescription": "BetterFlow needs this to track your active applications for time tracking.",
        },
    )

elif is_windows:
    # One-dir build (matches macOS/Linux). A one-file exe unpacks the whole app
    # into %TEMP%\_MEIxxxxx on every launch and must delete it on exit; when any
    # handle into that dir is still open at shutdown the windowed bootloader
    # pops a blocking "Failed to remove temporary directory" dialog (reported
    # on Windows 2026-06-17). One-dir runs in place and never creates _MEItemp,
    # so that failure mode is structurally impossible. It also starts faster and
    # avoids the per-launch unpack that AV heuristics dislike. The Inno Setup
    # installer ships the folder; the self-updater already replaces a directory.
    exe = EXE(
        pyz,
        a.scripts,
        exclude_binaries=True,
        name="BetterFlow",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        # UPX OFF on Windows: UPX-packed binaries are the #1 antivirus heuristic
        # trigger (Avast/Defender flag them on sight). An unsigned + UPX-packed
        # exe was getting quarantined ("Suspicious file detected", Claudia
        # 2026-06-16). Dropping UPX trades a slightly larger exe for far fewer
        # false positives. The durable fix is Authenticode code-signing.
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=TARGET_ARCH,
        icon=str(resources_dir / "icon.ico") if (resources_dir / "icon.ico").exists() else None,
    )

    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        name="BetterFlow",
    )

elif is_linux:
    # One-dir build; scripts/build-appimage.sh wraps dist/BetterFlow into an
    # AppDir and packages it as a single .AppImage.
    exe = EXE(
        pyz,
        a.scripts,
        exclude_binaries=True,
        name="BetterFlow",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=True,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=TARGET_ARCH,
    )

    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=True,
        name="BetterFlow",
    )
