import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

import songkiosk_time_control as time_control


class TimeControlTests(unittest.TestCase):
    def test_rejects_invalid_ntp_server_and_time_zone(self):
        for value in ("bad;command", "bad host", "-bad.example"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                time_control.validate_ntp_server(value)
        for value in ("../etc/passwd", "Area/../../etc", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                time_control.validate_timezone(value)

    def test_validates_manual_clock_format(self):
        self.assertEqual(
            time_control.validate_local_time("2026-11-20T12:15"),
            "2026-11-20 12:15:00")
        with self.assertRaisesRegex(ValueError, "valid manual date"):
            time_control.validate_local_time("2026-02-31T12:15")

    def test_manual_time_uses_fixed_commands_without_a_shell(self):
        request = {
            "action": "configure",
            "timezone": "UTC",
            "ntp_server": "pool.ntp.org",
            "ntp_enabled": False,
            "local_time": "2026-11-20T12:15",
        }
        status = {
            "timezone": "UTC",
            "ntp_server": "pool.ntp.org",
            "ntp_enabled": False,
            "local_time": "2026-11-20T12:15",
        }
        with patch.object(time_control, "validate_timezone", return_value="UTC"), \
             patch.object(time_control, "write_ntp_server") as write_server, \
             patch.object(time_control, "run_command") as run_command, \
             patch.object(time_control, "get_status", return_value=status):
            result = time_control.configure(request)

        self.assertEqual(result, status)
        write_server.assert_called_once_with("pool.ntp.org")
        self.assertEqual(run_command.call_args_list, [
            call(["/usr/bin/timedatectl", "set-timezone", "UTC"]),
            call(["/usr/bin/timedatectl", "set-ntp", "false"]),
            call(["/usr/bin/timedatectl", "set-time", "2026-11-20 12:15:00"]),
        ])

    def test_reads_time_status_from_timedatectl_and_drop_in(self):
        with patch.object(
                time_control, "run_command",
                return_value=SimpleNamespace(stdout="UTC\nyes\n")) as run_command, \
             patch.object(time_control, "validate_timezone", return_value="UTC"), \
             patch.object(time_control, "read_ntp_server", return_value="pool.ntp.org"):
            result = time_control.get_status()

        self.assertEqual(result["timezone"], "UTC")
        self.assertTrue(result["ntp_enabled"])
        self.assertEqual(result["ntp_server"], "pool.ntp.org")
        self.assertRegex(result["local_time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d$")
        run_command.assert_called_once_with([
            "/usr/bin/timedatectl", "show", "--property=Timezone",
            "--property=NTP", "--value",
        ])

    def test_ntp_mode_does_not_apply_manual_clock_input(self):
        request = {
            "action": "configure",
            "timezone": "UTC",
            "ntp_server": "pool.ntp.org",
            "ntp_enabled": True,
            "local_time": "",
        }
        with patch.object(time_control, "validate_timezone", return_value="UTC"), \
             patch.object(time_control, "write_ntp_server"), \
             patch.object(
                 time_control, "run_command", return_value=SimpleNamespace()) as run_command, \
             patch.object(time_control, "get_status", return_value={}) as get_status:
            time_control.configure(request)

        commands = [entry.args[0] for entry in run_command.call_args_list]
        self.assertFalse(any(command[1] == "set-time" for command in commands))
        self.assertIn(
            ["/usr/bin/timedatectl", "set-ntp", "true"], commands)
        self.assertIn(
            ["/usr/bin/systemctl", "restart", "systemd-timesyncd"], commands)
        get_status.assert_called_once()

    def test_rejects_invalid_settings_before_running_commands(self):
        request = {
            "action": "configure",
            "timezone": "UTC",
            "ntp_server": "pool.ntp.org",
            "ntp_enabled": False,
            "local_time": "invalid",
        }
        with patch.object(time_control, "validate_timezone", return_value="UTC"), \
             patch.object(time_control, "run_command") as run_command:
            with self.assertRaises(ValueError):
                time_control.configure(request)

        run_command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
