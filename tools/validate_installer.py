"""Install, launch the local runtime, and uninstall without losing user data."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.build_paths import resolve_build_paths
from src.runtime_events import parse_event_record


def run(
    args: list[str],
    env: dict[str, str],
    timeout: int = 180,
    cwd: Path | None = None,
    input_data: str | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        cwd=cwd,
        env=env,
        input=input_data,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def start_menu_shortcut(launcher: Path) -> Path:
    from win32com.client import Dispatch

    shell = Dispatch("WScript.Shell")
    programs = Path(shell.SpecialFolders("Programs"))
    path = programs / "Astra Voice Assistant.lnk"
    if not path.is_file():
        raise RuntimeError("Installer did not create the Start menu shortcut")
    shortcut = shell.CreateShortcut(str(path))
    if (
        Path(shortcut.TargetPath) != launcher
        or Path(shortcut.WorkingDirectory) != launcher.parent
        or shortcut.Arguments
    ):
        raise RuntimeError("Start menu shortcut does not target the installed launcher")
    return path


def validate(installer: Path, check_update=None) -> None:
    installer = installer.resolve(strict=True)
    paths = resolve_build_paths(installer.parent)
    paths.temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="astra-installer-check-", dir=paths.temp_root
    ) as temp:
        root = Path(temp)
        install_root = root / "Astra installed under a path with spaces"
        local_app_data = root / "User profile" / "AppData" / "Local"
        user_data = local_app_data / "AstraVoiceAssistant"
        user_data.mkdir(parents=True)
        sentinel = user_data / "user-data-preservation.txt"
        sentinel.write_text("keep this user data", encoding="utf-8")
        env = dict(
            os.environ,
            LOCALAPPDATA=str(local_app_data),
            TEMP=str(paths.temp_root),
            TMP=str(paths.temp_root),
            TMPDIR=str(paths.temp_root),
        )

        # Only exercise real shell shortcuts on the disposable hosted runner.
        check_shortcut = os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        setup = run(
            [
                str(installer),
                "/VERYSILENT",
                "/SUPPRESSMSGBOXES",
                "/NORESTART",
                *([] if check_shortcut else ["/NOICONS"]),
                f"/DIR={install_root}",
            ],
            env,
        )
        if setup.returncode != 0:
            raise RuntimeError(f"Installer failed ({setup.returncode}): {setup.stderr}")

        uninstaller = install_root / "unins000.exe"
        if not uninstaller.is_file():
            raise RuntimeError("Inno Setup uninstaller is missing")
        shortcut_path = None
        try:
            from src.version import PRODUCT_VERSION
            version_root = install_root / PRODUCT_VERSION
            runtime = version_root / "runtime" / "AstraRuntime" / "AstraRuntime.exe"
            app = version_root / "Astra.exe"
            launcher = install_root / "AstraLaunch.exe"
            if not launcher.is_file() or (install_root / "current").read_text(encoding="utf-8").strip() != PRODUCT_VERSION:
                raise RuntimeError("Installer did not initialize the update launcher")
            if check_shortcut:
                shortcut_path = start_menu_shortcut(launcher)
            if not app.is_file() or not runtime.is_file():
                raise RuntimeError("Installer did not place the desktop/runtime executables")
            edge_tts = runtime.parent / "edge-tts.exe"
            edge_playback = runtime.parent / "edge-playback.exe"
            if not edge_tts.is_file() or not edge_playback.is_file():
                raise RuntimeError("Installer did not place the portable Edge TTS helpers")
            helper_env = dict(env, PATH=str(runtime.parent) + os.pathsep + os.environ.get("PATH", ""))
            tts_version = run([str(edge_tts), "--version"], helper_env, timeout=20)
            playback_help = run([str(edge_playback), "--help"], helper_env, timeout=20)
            manifest = json.loads((version_root / "build_manifest.json").read_text(encoding="utf-8"))
            expected_version = "edge-tts " + manifest["bundled_dependencies"]["edge-tts"]
            if tts_version.returncode != 0 or tts_version.stdout.strip() != expected_version:
                raise RuntimeError("Installed Edge TTS helper failed its local version check")
            if playback_help.returncode != 0 or "Speak text" not in playback_help.stdout + playback_help.stderr:
                raise RuntimeError("Installed Edge playback helper failed its local help check")
            if not (version_root / "third_party_licenses" / "edge-tts-LICENSE.txt").is_file():
                raise RuntimeError("Installer did not place the bundled Edge TTS license")
            for name in ("Qt-LGPL-3.0-only.txt", "Qt-GPL-3.0-only.txt"):
                if not (version_root / "third_party_licenses" / name).is_file():
                    raise RuntimeError("Installer did not place the bundled Qt license: " + name)

            runtime_env = dict(
                env,
                ASTRA_DESKTOP_EVENTS="1",
                ASTRA_IGNORE_DESKTOP_SETTINGS="1",
                LLM_ENABLED="false",
                VPN_ENABLED="false",
                TTS_ENABLED="false",
                PYTHONUTF8="1",
                PYTHONIOENCODING="utf-8",
            )
            launch = run(
                [str(runtime), "--text"],
                env=runtime_env,
                timeout=60,
                cwd=version_root,
                input_data="Астра, сколько времени\nАстра, начни новый диалог\nда\nАстра, стоп\n",
            )
            if (
                launch.returncode != 0
                or "Сейчас" not in launch.stdout
                or not any(event and event.kind == "conversation_reset" for line in launch.stdout.splitlines() if (event := parse_event_record(line)))
                or "Начала новый диалог" not in launch.stdout
                or "Traceback" in launch.stderr
            ):
                raise RuntimeError(
                    "Installed runtime smoke failed: "
                    f"returncode={launch.returncode}, stdout={launch.stdout[-1000:]!r}, "
                    f"stderr={launch.stderr[-1000:]!r}"
                )
            app_log = user_data / "logs" / "app.log"
            if not app_log.is_file():
                raise RuntimeError("Runtime did not place logs in per-user LocalAppData")
            if (install_root / "logs").exists():
                raise RuntimeError("Runtime created logs inside the install directory")
            if check_update is not None:
                check_update(install_root, env)
        finally:
            uninstall = run(
                [
                    str(uninstaller),
                    "/VERYSILENT",
                    "/SUPPRESSMSGBOXES",
                    "/NORESTART",
                ],
                env,
            )
        if uninstall.returncode != 0:
            raise RuntimeError(f"Uninstaller failed ({uninstall.returncode}): {uninstall.stderr}")
        if shortcut_path is not None and shortcut_path.exists():
            raise RuntimeError("Uninstall left the Start menu shortcut")
        if shortcut_path is not None:
            print("START_MENU_SHORTCUT_PASS: targets the launcher and is removed on uninstall")
        if app.exists() or runtime.exists():
            raise RuntimeError("Uninstall left application binaries in its install directory")
        if sentinel.read_text(encoding="utf-8") != "keep this user data":
            raise RuntimeError("Uninstall changed user data")
        if app_log.read_text(encoding="utf-8").strip() == "":
            raise RuntimeError("Expected user log data was removed or emptied")
    print("ASTRA_INSTALLER_PASS: install, runtime, LocalAppData logs and data-preserving uninstall")


def main() -> int:
    if os.name != "nt":
        raise SystemExit("Installer integration validation requires Windows")
    if len(sys.argv) != 2:
        raise SystemExit("usage: validate_installer.py <installer.exe>")
    validate(Path(sys.argv[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
