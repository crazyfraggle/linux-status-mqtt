import contextlib
from datetime import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reporter = load_module("reporter", ROOT / "linux-status-mqtt.py")
upgrade_hook = load_module("upgrade_hook", ROOT / "arch/record-package-upgrade.py")


class ReporterTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.config = self.directory / "config.ini"
        self.upgrade_file = self.directory / "last-package-upgrade"
        self.config.write_text(
            "[reporter]\nmachine_id = test-box\n"
            f"upgrade_timestamp_file = {self.upgrade_file}\n"
            "[mqtt]\nhost = broker.test\nport = 8883\nca_file = /etc/test-ca.pem\n"
        )
        self.credentials = self.directory / "mosquitto_pub"
        self.credentials.write_text("-u example\n-P NOT_A_REAL_PASSWORD\n")
        self.credentials.chmod(0o640)
        self.settings = reporter.read_settings(self.config)
        self.proc = self.directory / "proc"
        self.proc.mkdir()
        self.proc.joinpath("meminfo").write_text(
            "MemTotal:       10000 kB\nMemFree:          100 kB\n"
            "MemAvailable:   7500 kB\nCached:         7400 kB\n"
        )
        self.proc.joinpath("stat").write_text("cpu  1 2 3 4\nbtime 1700000000\n")

    def collect(self):
        return reporter.collect_state(self.settings, proc=self.proc, root=self.directory)

    def test_metrics_use_available_memory_and_timestamp_or_unknown(self):
        disk = SimpleNamespace(f_bavail=123, f_frsize=4096)
        with patch.object(reporter.os, "statvfs", return_value=disk):
            state = self.collect()
        self.assertEqual(state["memory_used_percent"], 25.0)
        self.assertEqual(state["boot_time"], "2023-11-14T22:13:20+00:00")
        self.assertIsNone(state["last_package_upgrade"])
        self.assertEqual(state["root_free_bytes"], 123 * 4096)
        self.assertEqual(datetime.fromisoformat(state["reported_at"]).utcoffset().total_seconds(), 0)
        self.upgrade_file.write_text("1700001000\n")
        self.assertEqual(self.collect()["last_package_upgrade"], "2023-11-14T22:30:00+00:00")

    def test_memory_percentage_boundaries_and_rounding(self):
        for available, expected in ((10000, 0.0), (0, 100.0), (6666, 33.3)):
            with self.subTest(available=available):
                self.proc.joinpath("meminfo").write_text(
                    f"MemTotal: 10000 kB\nMemAvailable: {available} kB\n")
                self.assertEqual(self.collect()["memory_used_percent"], expected)

    def test_invalid_or_unreadable_upgrade_record_is_not_unknown(self):
        for value in ("", "not-a-time", "-1", "99999999999999999"):
            with self.subTest(value=value):
                self.upgrade_file.write_text(value)
                with self.assertRaises(ValueError):
                    self.collect()
        self.upgrade_file.unlink()
        self.upgrade_file.mkdir()
        with self.assertRaises(IsADirectoryError):
            self.collect()

    def test_invalid_memory_and_missing_boot_time_fail(self):
        for total, available in ((0, 0), (10, 11), (10, -1)):
            with self.subTest(total=total, available=available):
                self.proc.joinpath("meminfo").write_text(
                    f"MemTotal: {total} kB\nMemAvailable: {available} kB\n")
                with self.assertRaises(ValueError):
                    self.collect()
        self.proc.joinpath("meminfo").write_text("MemTotal: 10 kB\nMemAvailable: 5 kB\n")
        self.proc.joinpath("stat").write_text("cpu 1 2 3\n")
        with self.assertRaisesRegex(ValueError, "missing btime"):
            self.collect()

    def test_discovery_identity_and_retention(self):
        messages = list(reporter.messages(self.settings, self.collect()))
        self.assertEqual(len(messages), 8)
        ids = set()
        for topic, payload, retained in messages[:-1]:
            self.assertTrue(topic.startswith("homeassistant/sensor/linux_status_test-box/"))
            self.assertTrue(retained)
            self.assertEqual(payload["state_topic"], "linux/test-box/state")
            self.assertEqual(payload["expire_after"], 900)
            self.assertEqual(payload["device"]["identifiers"], ["linux_status_test-box"])
            ids.add(payload["unique_id"])
        self.assertEqual(len(ids), 7)
        self.assertEqual(messages[-1][0], "linux/test-box/state")
        self.assertFalse(messages[-1][2])
        changed = dict(self.settings, hostname="renamed-host")
        changed_messages = list(reporter.messages(changed, {}))
        self.assertEqual([item[1]["unique_id"] for item in changed_messages[:-1]],
                         [item[1]["unique_id"] for item in messages[:-1]])
        self.assertEqual(changed_messages[0][1]["device"]["name"], "renamed-host")

    def test_settings_validate_identity_topics_and_port(self):
        original = self.config.read_text()
        for previous, replacement in (
            ("test-box", "bad/id"), ("test-box", "host.example"),
            ("8883", "0"), ("8883", "65536"),
            ("[reporter]", "[reporter]\ntopic_prefix = linux/#"),
            ("[reporter]", "[reporter]\ndiscovery_prefix = /homeassistant"),
        ):
            with self.subTest(replacement=replacement):
                self.config.write_text(original.replace(previous, replacement))
                with self.assertRaises(ValueError):
                    reporter.read_settings(self.config)
        self.config.write_text(original.replace("test-box", ""))
        with patch.object(reporter.socket, "gethostname", return_value="default-host"):
            self.assertEqual(reporter.read_settings(self.config)["machine_id"], "default-host")

    def test_publish_bounds_execution_and_never_uses_password_arguments(self):
        with patch.object(reporter.subprocess, "run") as run:
            run.return_value.returncode = 0
            reporter.publish(self.settings, "linux/test-box/state", '{"ok": true}', False)
            args, kwargs = run.call_args
            self.assertNotIn("-P", args[0])
            self.assertNotIn("NOT_A_REAL_PASSWORD", " ".join(args[0]))
            self.assertNotIn("-r", args[0])
            self.assertIn("--cafile", args[0])
            self.assertEqual(args[0][args[0].index("-W") + 1], "10")
            self.assertEqual(args[0][args[0].index("-q") + 1], "1")
            self.assertEqual(kwargs["env"]["XDG_CONFIG_HOME"], str(self.directory))
            self.assertEqual(kwargs["timeout"], 12)
            self.assertEqual(kwargs["input"], '{"ok": true}')
            reporter.publish(self.settings, "discovery/topic", "", True)
            self.assertIn("-r", run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs["input"], "")

    def test_publish_errors_do_not_leak_native_client_stderr(self):
        with patch.object(reporter.subprocess, "run") as run:
            run.return_value.returncode = 5
            run.return_value.stderr = "bad option NOT_A_REAL_PASSWORD"
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                self.assertEqual(reporter.main(["--config", str(self.config)]), 1)
            self.assertIn("exit 5", error.getvalue())
            self.assertNotIn("NOT_A_REAL_PASSWORD", error.getvalue())
            self.assertEqual(run.call_count, 1)
            run.side_effect = subprocess.TimeoutExpired(["mosquitto_pub"], 12)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(reporter.main(["--config", str(self.config)]), 1)

    def test_missing_or_public_credentials_fail_before_publishing(self):
        with patch.object(reporter.subprocess, "run") as run:
            self.credentials.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "0640"):
                reporter.publish(self.settings, "some/topic", "{}", False)
            self.credentials.unlink()
            with self.assertRaises(FileNotFoundError):
                reporter.publish(self.settings, "some/topic", "{}", False)
            run.assert_not_called()

    def test_dry_run_needs_no_client_or_credentials_and_removal_skips_metrics(self):
        self.credentials.unlink()
        with patch.object(reporter.subprocess, "run") as run:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(reporter.main(["--config", str(self.config), "--dry-run"]), 0)
            messages = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual(len(messages), 8)
            self.assertFalse(messages[-1]["retain"])
            with patch.object(reporter, "collect_state", side_effect=AssertionError("must not read")):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(reporter.main(
                        ["--config", str(self.config), "--remove-discovery", "--dry-run"]), 0)
                removals = [json.loads(line) for line in output.getvalue().splitlines()]
                self.assertEqual(len(removals), 7)
                self.assertTrue(all(item["retain"] and item["payload"] == "" for item in removals))
            run.assert_not_called()

    def test_missing_client_is_visible_failure(self):
        with patch.object(reporter.subprocess, "run", side_effect=FileNotFoundError("mosquitto_pub")):
            error = io.StringIO()
            with contextlib.redirect_stderr(error):
                self.assertEqual(reporter.main(["--config", str(self.config)]), 1)
            self.assertIn("mosquitto_pub", error.getvalue())

    def test_removal_sends_zero_byte_retained_discovery_only(self):
        with patch.object(reporter.subprocess, "run") as run:
            run.return_value.returncode = 0
            with patch.object(reporter, "collect_state", side_effect=AssertionError("must not read")):
                self.assertEqual(reporter.main(
                    ["--config", str(self.config), "--remove-discovery"]), 0)
            self.assertEqual(run.call_count, 7)
            for call in run.call_args_list:
                self.assertEqual(call.kwargs["input"], "")
                self.assertIn("-r", call.args[0])
                self.assertTrue(call.args[0][call.args[0].index("-t") + 1].endswith("/config"))

    def test_upgrade_hook_atomically_replaces_readable_timestamp(self):
        target = self.directory / "hook-state"
        previous_umask = os.umask(0o077)
        try:
            with patch.object(upgrade_hook.time, "time", return_value=1700002000):
                upgrade_hook.record(target)
        finally:
            os.umask(previous_umask)
        self.assertEqual(target.stat().st_mode & 0o777, 0o755)
        with patch.object(upgrade_hook.time, "time", return_value=1700003000):
            upgrade_hook.record(target)
        record = target / "last-package-upgrade"
        self.assertEqual(record.read_text(), "1700003000\n")
        self.assertEqual(record.stat().st_mode & 0o777, 0o644)
        self.assertEqual(list(target.iterdir()), [record])

    def test_upgrade_hook_failure_leaves_previous_timestamp_and_no_tempfile(self):
        target = self.directory / "hook-state"
        upgrade_hook.record(target)
        previous = (target / "last-package-upgrade").read_text()
        with patch.object(upgrade_hook.os, "fsync", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                upgrade_hook.record(target)
        self.assertEqual((target / "last-package-upgrade").read_text(), previous)
        self.assertEqual(len(list(target.iterdir())), 1)


if __name__ == "__main__":
    unittest.main()
