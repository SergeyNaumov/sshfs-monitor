"""Unit tests for mountlib and app backoff logic. Run: python3 -m unittest discover tests"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mountlib
from mountlib import MountError, read_config


CONF = """
[test_host]
mount_point=/mnt/test_host
remote_user=user1
remote_host=10.0.0.1
remote_port=2222
remote_path=/data
options=cache=yes

[minimal_host]
mount_point=/mnt/minimal_host
remote_user=u2
remote_host=h2

[autostart_host]
mount_point=/mnt/autostart_host
remote_user=u3
remote_host=h3
autostart=true
"""


class TestConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False)
        self.tmp.write(CONF)
        self.tmp.close()
        self.cfg = read_config(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_defaults(self):
        sec = mountlib.get_section(self.cfg, "minimal_host")
        self.assertEqual(sec.remote_port, "22")
        self.assertEqual(sec.remote_path, "/")
        self.assertFalse(sec.autostart)

    def test_explicit_values(self):
        sec = mountlib.get_section(self.cfg, "test_host")
        self.assertEqual(sec.remote_port, "2222")
        self.assertEqual(sec.remote_path, "/data")
        self.assertEqual(mountlib.parse_options(sec.options), ["cache=yes"])

    def test_autostart(self):
        sec = mountlib.get_section(self.cfg, "autostart_host")
        self.assertTrue(sec.autostart)

    def test_missing_section(self):
        with self.assertRaises(MountError):
            mountlib.get_section(self.cfg, "nope")


class TestCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False)
        self.tmp.write(CONF)
        self.tmp.close()
        self.cfg = read_config(self.tmp.name)

    def tearDown(self):
        os.unlink(self.tmp.name)

    def test_build_command_canonical_options(self):
        sec = mountlib.get_section(self.cfg, "test_host")
        cmd = mountlib.build_mount_command(sec)
        self.assertEqual(cmd[0], "sshfs")
        self.assertIn("-p", cmd)
        self.assertIn("2222", cmd)
        self.assertIn(f"{sec.remote_user}@{sec.remote_host}:{sec.remote_path}", cmd)
        self.assertEqual(cmd[-1], sec.mount_point)
        joined = " ".join(cmd)
        for opt in ("reconnect", "ServerAliveInterval=15", "ServerAliveCountMax=4",
                    "ConnectTimeout=10", "ControlMaster=no"):
            self.assertIn(opt, joined)

    def test_user_options_appended(self):
        sec = mountlib.get_section(self.cfg, "test_host")
        cmd = mountlib.build_mount_command(sec)
        self.assertIn("cache=yes", cmd)

    def test_sudo_prefix(self):
        sec = mountlib.get_section(self.cfg, "minimal_host")
        cmd = mountlib.build_mount_command(sec, sudo=True)
        self.assertEqual(cmd[:2], ["sudo", "sshfs"])


class TestMountState(unittest.TestCase):
    def test_is_mounted_false_for_missing(self):
        self.assertFalse(mountlib.is_mounted("/nonexistent/mount/point"))

    def test_find_pids_empty_for_unknown_point(self):
        self.assertEqual(mountlib.find_sshfs_pids("/nonexistent/mount/point"), [])

    def test_probe_unmounted_dir(self):
        with tempfile.TemporaryDirectory() as d:
            res = mountlib.probe_health(d, timeout=1.0)
            self.assertFalse(res.healthy)
            self.assertEqual(res.errno, 2)  # ENOENT, not in /proc/mounts

    def test_probe_healthy_local_dir(self):
        # A plain local dir is not a mount -> unhealthy by definition,
        # but scandir itself must work; probe reports not-in-proc-mounts.
        with tempfile.TemporaryDirectory() as d:
            res = mountlib.probe_health(d, timeout=1.0)
            self.assertFalse(res.healthy)


class TestBackoff(unittest.TestCase):
    def test_backoff_grows_and_caps(self):
        import app as app_module
        delays = [app_module.backoff_delay(i) for i in range(10)]
        # base 30s: attempt 0 -> ~30s, attempt 4+ -> capped at 300 (+/-25%)
        self.assertGreaterEqual(delays[0], 30 * 0.75)
        self.assertLessEqual(delays[0], 30 * 1.25)
        for d in delays[4:]:
            self.assertGreaterEqual(d, 300 * 0.75)
            self.assertLessEqual(d, 300 * 1.25)

    def test_connection_error_detection(self):
        import app as app_module
        for msg in (
            "read: Connection reset by peer",
            "ssh: connect to host x port 7725: Connection timed out",
            "mount timed out",
            "connect: Network is unreachable",
        ):
            self.assertTrue(app_module.is_connection_error(msg), msg)
        for msg in ("", "mounted but unhealthy: ENOENT", "permission denied"):
            self.assertFalse(app_module.is_connection_error(msg), msg)

    def test_cooldown_exceeds_recent_window(self):
        # Server-side rule: >=4 NEW conns / 60 s per IP -> DROP, and one failed
        # connect burns 4 SYN retransmits within ConnectTimeout=10 s. A retry
        # sooner than window + retransmit tail would only refresh the ban.
        import app as app_module
        self.assertGreater(app_module.RECENT_WINDOW_COOLDOWN, 70.0)
        self.assertLess(app_module.backoff_delay(0), app_module.RECENT_WINDOW_COOLDOWN)


if __name__ == "__main__":
    unittest.main()
