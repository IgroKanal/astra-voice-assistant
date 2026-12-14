"""Switch a managed portable installation to a verified staged directory."""
from pathlib import Path
import os
import tempfile


def activate_candidate(root: Path, candidate: str, launch_and_check) -> bool:
    """Keep the old pointer until the candidate reports readiness.

    The launcher follows the pointer on every start. Candidate health checks
    must use a separate user profile and clean up their own processes.
    """
    root = root.resolve(strict=True)
    pointer = root / "current"
    previous = pointer.read_text(encoding="utf-8").strip()

    def executable(name):
        if not name or not name.isascii() or not all(c.isalnum() or c in "-_." for c in name) or name in {".", ".."}:
            raise ValueError("Invalid version directory")
        path = root / name
        if path.resolve(strict=True) != path:
            raise ValueError("Version directory cannot be redirected")
        exe = path / "Astra.exe"
        if exe.resolve(strict=True) != exe or not exe.is_file():
            raise ValueError("Missing or redirected Astra executable")
        return exe

    executable(previous)
    if candidate == previous:
        raise ValueError("Candidate is already active")
    exe = executable(candidate)
    if not launch_and_check(exe):
        return False
    if pointer.read_text(encoding="utf-8").strip() != previous:
        raise RuntimeError("Active release changed during verification")
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, delete=False) as stream:
        pending = Path(stream.name)
        stream.write(candidate + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.replace(pending, pointer)
    finally:
        pending.unlink(missing_ok=True)
    return True
