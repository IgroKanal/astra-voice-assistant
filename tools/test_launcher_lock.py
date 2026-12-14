"""Verify that Windows releases the updater lock when its owner exits."""
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from tools.portable_update import launcher_lock


@unittest.skipUnless(sys.platform == "win32", "Windows launcher")
class LauncherLockTests(unittest.TestCase):
    def test_competing_process_cannot_update_until_owner_exits(self):
        self.check_owner_exit(force=False)

    def test_competing_process_can_update_after_owner_is_killed(self):
        self.check_owner_exit(force=True)

    def check_owner_exit(self, *, force):
        script = (
            "from pathlib import Path; import sys; "
            "from tools.portable_update import launcher_lock\n"
            "with launcher_lock(Path(sys.argv[1])) as held:\n"
            " print(int(held), flush=True)\n"
            " sys.stdin.read()\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with subprocess.Popen(
                [sys.executable, "-c", script, str(root)], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, text=True,
                cwd=Path(__file__).resolve().parents[1],
            ) as owner:
                try:
                    ready = queue.Queue()
                    threading.Thread(target=lambda: ready.put(owner.stdout.readline()), daemon=True).start()
                    self.assertEqual(ready.get(timeout=10).strip(), "1")
                    with launcher_lock(root) as acquired:
                        self.assertFalse(acquired)
                finally:
                    if force:
                        owner.kill()
                    owner.communicate(timeout=10)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with launcher_lock(root) as acquired:
                    if acquired:
                        return
                time.sleep(0.05)
            self.fail("Windows did not release the update lock after launcher exit")
