"""Exercise the installed launcher against signed, loopback-only release assets."""
import functools
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from portable_update import probe
from validate_installer import run, validate


def main():
    installer, portable = map(Path, sys.argv[1:])

    def check(root, env):
        major, minor, patch = map(int, (root / "current").read_text(encoding="utf-8").strip().split("."))
        working = f"{major}.{minor}.{patch + 1}"
        rejected = f"{major}.{minor}.{patch + 2}"
        key = Ed25519PrivateKey.generate()
        (root / "trusted-release.pub").write_bytes(key.public_key().public_bytes_raw())
        with tempfile.TemporaryDirectory(dir=root.parent, prefix="astra-channel-") as directory:
            assets = Path(directory)
            archive = assets / "astra-update.zip"
            shutil.copyfile(portable, archive)

            def sign(version):
                with archive.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                payload = json.dumps(dict(version=version, size=archive.stat().st_size, sha256=digest)).encode()
                (assets / "astra-update.json").write_bytes(payload)
                (assets / "astra-update.sig").write_bytes(key.sign(payload))

            handler = functools.partial(SimpleHTTPRequestHandler, directory=directory)
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    args = [str(root / "AstraLaunch.exe"), "--test-channel",
                            f"http://127.0.0.1:{server.server_port}/"]
                    sign(working)
                    assert run(args, env).returncode == 0, "Signed update did not activate"
                    assert (root / "current").read_text().strip() == working
                    with zipfile.ZipFile(archive, "w") as broken:
                        # Exercise the OS launch failure without showing a
                        # PyInstaller dialog about missing dependencies.
                        broken.writestr("broken/Astra.exe", b"invalid Windows executable")
                    sign(rejected)
                    assert run(args, env).returncode == 1, "Broken update must fail"
                    assert (root / "current").read_text().strip() == working
                    assert probe(root / working / "Astra.exe"), "Preserved release did not restart after rollback"
                    print("INSTALLED_UPDATE_PASS: downloaded signed package, activated it, restarted it after launch failure")
                finally:
                    server.shutdown()

    validate(installer, check_update=check)


if __name__ == "__main__":
    main()
