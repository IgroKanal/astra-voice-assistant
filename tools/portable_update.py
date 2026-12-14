"""Apply a signed portable ZIP, or launch the currently selected Astra."""
import argparse
from contextlib import contextmanager
import os
import re
from pathlib import Path, PureWindowsPath
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from src.update_activation import activate_candidate
from src.update_manifest import verify_update

CHANNEL = "https://github.com/IgroKanal/astra-voice-assistant/releases/latest/download/"


@contextmanager
def launcher_lock(root):
    """Serialize launches during an update. Windows releases the lock on exit."""
    import msvcrt

    with (root / ".launcher.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno != 13:
                raise
            yield False
            return
        try:
            yield True
        finally:
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def fetch_asset(name, limit, destination=None, *, channel=CHANNEL):
    with urlopen(channel + name, timeout=5) as response:
        if not (response.url.startswith("https://") or
                (channel != CHANNEL and response.url == channel + name)):
            raise ValueError("Release asset requires HTTPS")
        if destination is None:
            data = response.read(limit + 1)
            if len(data) > limit:
                raise ValueError("Release metadata exceeds size limit")
            return data
        deadline = time.monotonic() + 180
        with destination.open("xb") as stream:
            while block := response.read(min(1024**2, limit + 1)):
                limit -= len(block)
                if limit < 0 or time.monotonic() >= deadline:
                    raise ValueError("Release download exceeds budget")
                stream.write(block)


def check_channel(root, current, *, channel=CHANNEL):
    import json
    key = Ed25519PublicKey.from_public_bytes((root / "trusted-release.pub").read_bytes())
    payload = fetch_asset("astra-update.json", 4096, channel=channel)
    signature = fetch_asset("astra-update.sig", 64, channel=channel)
    key.verify(signature, payload)
    metadata = json.loads(payload)
    version = metadata["version"]
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}", version):
        raise ValueError("Invalid channel version")
    if tuple(map(int, version.split("."))) <= tuple(map(int, current.split("."))) or (root / version).exists():
        return
    size = metadata["size"]
    if type(size) is not int or not 1 <= size <= 1024**3:
        raise ValueError("Invalid channel size")
    with tempfile.TemporaryDirectory(prefix="astra-download-", dir=root) as folder:
        archive = Path(folder) / "update.zip"
        fetch_asset("astra-update.zip", size, archive, channel=channel)
        return apply(root, archive, payload, signature, key, current)


def probe(exe):
    with tempfile.TemporaryDirectory(prefix="astra-health-", dir=exe.parent.parent) as profile:
        env = dict(os.environ, LOCALAPPDATA=profile, QT_QPA_PLATFORM="offscreen",
                   LLM_ENABLED="false", TTS_ENABLED="false", VPN_ENABLED="false")
        log = Path(profile) / "AstraVoiceAssistant" / "logs" / "app.log"
        with subprocess.Popen([str(exe)], cwd=exe.parent, env=env) as process:
            try:
                deadline = time.monotonic() + 30
                while process.poll() is None and time.monotonic() < deadline:
                    if log.is_file() and log.stat().st_size:
                        time.sleep(2)
                        return process.poll() is None
                    time.sleep(0.25)
                return False
            finally:
                if process.poll() is None:
                    # The frozen GUI starts a separate runtime. End the
                    # isolated probe tree so it releases its test profile.
                    subprocess.run(
                        [str(Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"),
                         "/PID", str(process.pid), "/T", "/F"],
                        capture_output=True, timeout=10,
                    )
                    if process.poll() is None:
                        process.terminate()
                    process.wait(timeout=10)
                time.sleep(2)


def apply(root, archive, payload, signature, key, installed_version, health_check=probe):
    # Verify a private snapshot so the downloaded file cannot change between
    # verification and extraction.
    with tempfile.TemporaryDirectory(prefix="astra-stage-", dir=root) as scratch:
        snapshot = Path(scratch) / "package.zip"
        with archive.open("rb") as source, snapshot.open("xb") as target:
            if os.fstat(source.fileno()).st_size > 1024**3:
                raise ValueError("Package exceeds size limit")
            remaining = 1024**3
            while block := source.read(min(1024**2, remaining + 1)):
                remaining -= len(block)
                if remaining < 0:
                    raise ValueError("Package exceeds size limit")
                target.write(block)
        version = verify_update(payload, signature, key, snapshot, installed_version)
        with zipfile.ZipFile(snapshot) as package:
            entries = package.infolist()
            roots, seen = set(), set()
            if not entries or len(entries) > 4000 or sum(item.file_size for item in entries) > 2 * 1024**3:
                raise ValueError("Invalid archive size")
            for entry in entries:
                parts = entry.filename.rstrip("/").split("/")
                if any(not p or p in {".", ".."} or p.endswith((".", " "))
                       or any(c in p for c in '\\:<>"|?*') or PureWindowsPath(p).is_reserved()
                       or any(ord(c) < 32 for c in p) for p in parts):
                    raise ValueError("Unsafe archive path")
                if stat.S_ISLNK(entry.external_attr >> 16):
                    raise ValueError("Archive contains a link")
                canonical = "/".join(parts).casefold()
                if canonical in seen:
                    raise ValueError("Duplicate archive path")
                seen.add(canonical)
                roots.add(parts[0])
            if len(roots) != 1:
                raise ValueError("Expected one package directory")
            unpacked = Path(scratch) / "unpacked"
            unpacked.mkdir()
            # Use Win32 extended paths for deeply nested frozen dependencies.
            target = str(unpacked)
            if os.name == "nt" and not target.startswith("\\\\?\\"):
                target = ("\\\\?\\UNC\\" + target[2:] if target.startswith("\\\\")
                          else "\\\\?\\" + target)
            package.extractall(target)
        staged = unpacked / roots.pop()
        destination = root / version
        staged.rename(destination)
        def candidate_ready(exe):
            try:
                return health_check(exe)
            except OSError:
                return False

        return activate_candidate(root, version, candidate_ready)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="?", default=Path(sys.executable).parent)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--test-channel", help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    with launcher_lock(root) as acquired:
        if not acquired:
            return 0 if not (args.archive or args.test_channel) else 1
        return dispatch(root, args, parser)


def dispatch(root, args, parser):
    if args.test_channel:
        if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}/", args.test_channel):
            parser.error("Test channel must be on IPv4 loopback")
        current = (root / "current").read_text(encoding="utf-8").strip()
        return 0 if check_channel(root, current, channel=args.test_channel) else 1
    if args.archive:
        key = Ed25519PublicKey.from_public_bytes((root / "trusted-release.pub").read_bytes())
        current = (root / "current").read_text(encoding="utf-8").strip()
        accepted = apply(root, args.archive, Path(str(args.archive) + ".json").read_bytes(),
                         Path(str(args.archive) + ".sig").read_bytes(), key, current)
        return 0 if accepted else 1
    current = (root / "current").read_text(encoding="utf-8").strip()
    if not current or any(c not in "0123456789." for c in current) or current in {".", ".."}:
        raise ValueError("Invalid active version")
    if (root / "trusted-release.pub").is_file():
        try:
            check_channel(root, current)
        except Exception as exc:
            if sys.stderr is not None:
                print(f"Astra update check failed ({type(exc).__name__})", file=sys.stderr)
        current = (root / "current").read_text(encoding="utf-8").strip()
        if not current or any(c not in "0123456789." for c in current) or current in {".", ".."}:
            raise ValueError("Invalid active version")
    exe = root / current / "Astra.exe"
    if exe.resolve(strict=True) != exe:
        raise ValueError("Redirected active executable")
    subprocess.Popen([str(exe)], cwd=exe.parent)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        if sys.stderr is not None:
            print(f"Astra launcher failed: {exc}", file=sys.stderr)
        else:
            import ctypes
            ctypes.windll.kernel32.OutputDebugStringW(f"Astra launcher failed ({type(exc).__name__})")
        raise SystemExit(2)
