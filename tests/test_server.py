import io
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import server as kiosk


HTTP_TEST_PLAYLISTS = [
    {"playlist": "song_1", "title": "Emmanuel"},
    {"playlist": "Christmas_Jazz_Vol_1", "title": "Christmas Jazz Volume 1"},
    {"playlist": "Lindsey_Stirling", "title": "Lindsy Stirling"},
]


class ConfigTests(unittest.TestCase):
    def test_requires_a_private_six_digit_pin(self):
        with patch.object(kiosk, "FPP_USERNAME", "user"), \
             patch.object(kiosk, "FPP_PASSWORD", "password"):
            for value in (None, "123", "abcdef", "１２３４５６", "100713", "123456", "000000"):
                with self.subTest(pin=value), patch.object(kiosk, "ADMIN_PIN", value):
                    with self.assertRaises(SystemExit):
                        kiosk.check_config()

    def test_accepts_configured_pin_and_fpp_credentials(self):
        with patch.object(kiosk, "FPP_USERNAME", "user"), \
             patch.object(kiosk, "FPP_PASSWORD", "password"), \
             patch.object(kiosk, "ADMIN_PIN", "573924"):
            kiosk.check_config()

    def test_rejects_malformed_persisted_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "settings.json")
            with open(path, "w", encoding="utf-8") as settings_file:
                settings_file.write('{"max_queue": 0}')

            with self.assertRaisesRegex(ValueError, "Invalid settings"):
                kiosk.load_settings(path)

    def test_migrates_settings_without_fpp_shutdown_delay(self):
        legacy = dict(kiosk.DEFAULT_SETTINGS)
        del legacy["fpp_shutdown_delay_seconds"]

        normalized = kiosk.validate_settings(legacy)

        self.assertEqual(normalized["fpp_shutdown_delay_seconds"], 30)
        for value in (4, 301, True):
            settings = dict(normalized, fpp_shutdown_delay_seconds=value)
            with self.subTest(value=value), self.assertRaises(ValueError):
                kiosk.validate_settings(settings)

    def test_persists_default_shutdown_delay_when_loading_legacy_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "settings.json")
            legacy = dict(kiosk.DEFAULT_SETTINGS)
            del legacy["fpp_shutdown_delay_seconds"]
            with open(path, "w", encoding="utf-8") as settings_file:
                json.dump(legacy, settings_file)

            loaded = kiosk.load_settings(path)

            self.assertEqual(loaded["fpp_shutdown_delay_seconds"], 30)
            with open(path, encoding="utf-8") as settings_file:
                saved = json.load(settings_file)
            self.assertEqual(saved["fpp_shutdown_delay_seconds"], 30)

    def test_validates_time_settings_with_manual_kiosk_clock(self):
        settings = {
            "timezone": "America/Los_Angeles",
            "ntp_server": "pool.ntp.org",
            "kiosk_ntp_enabled": True,
            "kiosk_local_time": "",
        }
        self.assertEqual(kiosk.validate_time_settings(settings), settings)
        settings["ntp_server"] = "pool.ntp.org;id"
        with self.assertRaisesRegex(ValueError, "hostname or IP"):
            kiosk.validate_time_settings(settings)
        settings["ntp_server"] = "pool.ntp.org"
        settings["kiosk_ntp_enabled"] = False
        settings["kiosk_local_time"] = "not-a-time"
        with self.assertRaisesRegex(ValueError, "valid manual date"):
            kiosk.validate_time_settings(settings)

    def test_missing_playlist_configuration_starts_empty(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "playlists.json")
            loaded = kiosk.load_playlist_config(path)
            self.assertEqual(loaded, [])
            with open(path, encoding="utf-8") as config_file:
                self.assertEqual(json.load(config_file), [])

    def test_loads_and_saves_lights_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "lights.json")

            loaded = kiosk.load_lights_config(path)
            self.assertEqual(loaded, {"idle_playlist": ""})
            with open(path, encoding="utf-8") as config_file:
                self.assertEqual(json.load(config_file), {"idle_playlist": ""})

            saved = kiosk.save_lights_config({"idle_playlist": "idle_show"}, path)
            self.assertEqual(saved, {"idle_playlist": "idle_show"})
            with open(path, encoding="utf-8") as config_file:
                self.assertEqual(json.load(config_file), {"idle_playlist": "idle_show"})

            with open(path, "w", encoding="utf-8") as config_file:
                config_file.write('{"idle_playlist": 4}')
            with self.assertRaisesRegex(ValueError, "Invalid lights configuration"):
                kiosk.load_lights_config(path)

        kiosk.apply_lights_config({"idle_playlist": ""})



class TimeHelperTests(unittest.TestCase):
    def test_reads_shared_fpp_settings_and_detects_device_differences(self):
        kiosk_status = {
            "timezone": "UTC",
            "ntp_server": "kiosk.pool.ntp.org",
            "ntp_enabled": False,
            "local_time": "2026-11-20T12:15",
        }
        with patch.object(
                kiosk, "call_kiosk_time_helper", return_value=kiosk_status), \
             patch.object(
                 kiosk, "get_fpp_setting",
                 side_effect=["America/Los_Angeles", "pool.ntp.org", "1"]):
            result = kiosk.read_time_settings()

        self.assertEqual(result["timezone"], "America/Los_Angeles")
        self.assertTrue(result["fpp_ntp_enabled"])
        self.assertTrue(result["fpp_ntp_from_dhcp"])
        self.assertTrue(result["settings_differ"])
        self.assertFalse(result["kiosk_ntp_enabled"])

    def test_runs_fixed_sudo_helper_and_parses_status(self):
        helper_time = {"timezone": "UTC", "ntp_enabled": False}
        completed = SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"ok": True, "time": helper_time}),
        )
        request = {"action": "status"}
        with patch.object(kiosk.subprocess, "run", return_value=completed) as run:
            result = kiosk.call_kiosk_time_helper(request)

        self.assertEqual(result, helper_time)
        args, kwargs = run.call_args
        self.assertEqual(args[0], [
            "/usr/bin/sudo", "-n", kiosk.TIME_HELPER_PATH,
        ])
        self.assertEqual(json.loads(kwargs["input"]), request)
        self.assertNotIn("shell", kwargs)

    def test_rejects_failed_helper_response(self):
        completed = SimpleNamespace(
            returncode=1,
            stdout=json.dumps({"ok": False, "message": "helper error"}),
        )
        with patch.object(kiosk.subprocess, "run", return_value=completed):
            with self.assertRaisesRegex(RuntimeError, "helper error"):
                kiosk.call_kiosk_time_helper({"action": "status"})

    def test_sets_fpp_setting_with_documented_raw_put_request(self):
        response = io.BytesIO(b'{"status":"OK"}')
        opener = SimpleNamespace(open=Mock(return_value=response))
        with patch.object(kiosk, "fpp_opener", return_value=opener), \
             patch.object(kiosk, "FPP_URL", "http://fpp.local"):
            kiosk.set_fpp_setting("ntpServer", "pool.ntp.org")

        request, = opener.open.call_args.args
        self.assertEqual(request.method, "PUT")
        self.assertEqual(request.full_url, "http://fpp.local/api/settings/ntpServer")
        self.assertEqual(request.data, b"pool.ntp.org")
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 8)


class FPPPowerTests(unittest.TestCase):
    def test_fpp_system_power_uses_documented_post_endpoint(self):
        response = io.BytesIO(b'{"status":"OK"}')
        opener = SimpleNamespace(open=Mock(return_value=response))
        with patch.object(kiosk, "fpp_opener", return_value=opener), \
             patch.object(kiosk, "FPP_URL", "http://fpp.local"):
            result = kiosk.fpp_system_power("shutdown")

        self.assertEqual(result, {"status": "OK"})
        request, = opener.open.call_args.args
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.full_url, "http://fpp.local/api/system/shutdown")

    def test_outlet_power_cycle_turns_off_then_on_after_delay(self):
        kiosk.fpp_power_operation.update(
            id="test-operation", action="reboot_power_cycle",
            status="waiting", message="")
        with patch.object(kiosk.time, "sleep") as sleep, \
             patch.object(kiosk, "set_tuya_outlet") as set_outlet:
            kiosk.run_fpp_power_sequence("test-operation", "power_cycle", 30, "switch_1")

        self.assertEqual(sleep.call_args_list, [call(30), call(5)])
        self.assertEqual(set_outlet.call_args_list, [
            call(False, "switch_1"), call(True, "switch_1"),
        ])
        self.assertEqual(kiosk.fpp_power_operation["status"], "complete")

    def test_outlet_failure_attempts_power_restore_and_is_reported(self):
        kiosk.fpp_power_operation.update(
            id="test-operation", action="reboot_power_cycle",
            status="waiting", message="")
        with patch.object(kiosk.time, "sleep"), \
             patch.object(
                 kiosk, "set_tuya_outlet",
                 side_effect=kiosk.TuyaAPIError("offline")) as set_outlet:
            kiosk.run_fpp_power_sequence("test-operation", "power_cycle", 30, "switch_1")

        self.assertEqual(set_outlet.call_args_list, [
            call(False, "switch_1"), call(True, "switch_1"),
        ])
        self.assertEqual(kiosk.fpp_power_operation["status"], "failed")
        self.assertIn(
            "automatic power restore also failed",
            kiosk.fpp_power_operation["message"])


class TuyaAPITests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "TUYA_API_URL": kiosk.TUYA_API_URL,
            "TUYA_ACCESS_ID": kiosk.TUYA_ACCESS_ID,
            "TUYA_ACCESS_SECRET": kiosk.TUYA_ACCESS_SECRET,
            "TUYA_DEVICE_ID": kiosk.TUYA_DEVICE_ID,
            "TUYA_SWITCH_CODE": kiosk.TUYA_SWITCH_CODE,
        }
        kiosk.TUYA_API_URL = "https://openapi.tuyaus.com"
        kiosk.TUYA_ACCESS_ID = "test-client"
        kiosk.TUYA_ACCESS_SECRET = "test-secret"
        kiosk.TUYA_DEVICE_ID = "device-123"
        kiosk.TUYA_SWITCH_CODE = None
        kiosk.tuya_token.update(value=None, expires_at=0.0, config_key=None)

    def tearDown(self):
        for name, value in self.settings.items():
            setattr(kiosk, name, value)
        kiosk.tuya_token.update(value=None, expires_at=0.0, config_key=None)

    def test_token_request_omits_access_token_header(self):
        response = io.BytesIO(
            b'{"success":true,"result":{"access_token":"token","expire_time":7200}}')
        with patch.object(kiosk.urllib.request, "urlopen", return_value=response) as open_url:
            config_key = kiosk.tuya_configuration()[1]
            kiosk.tuya_access_token(config_key)

        headers = {
            name.lower(): value
            for name, value in open_url.call_args.args[0].headers.items()
        }
        self.assertNotIn("access_token", headers)

    def test_authenticated_request_includes_access_token_header(self):
        response = io.BytesIO(b'{"success":true,"result":{}}')
        with patch.object(kiosk.urllib.request, "urlopen", return_value=response) as open_url:
            kiosk.tuya_signed_request(
                "GET", "/v1.0/example", None, None, "test-token")

        headers = {
            name.lower(): value
            for name, value in open_url.call_args.args[0].headers.items()
        }
        self.assertEqual(headers["access_token"], "test-token")

    def test_tuya_api_error_includes_error_message(self):
        response = io.BytesIO(
            b'{"success":false,"code":1106,"msg":"permission deny"}')
        with patch.object(kiosk.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(
                    kiosk.TuyaAPIError,
                    "Tuya token request failed \\(code 1106; permission deny\\)"):
                kiosk.tuya_signed_request(
                    "GET", "/v1.0/token", {"grant_type": 1}, None, "")

    def test_device_status_uses_cloud_diagnostic_and_finds_switch_point(self):
        responses = [
            io.BytesIO(
                b'{"success":true,"result":{"access_token":"token","expire_time":7200}}'),
            io.BytesIO(b'{"success":true,"result":{"is_online":true}}'),
            io.BytesIO(
                b'{"success":true,"result":[{"code":"switch_1","value":false}]}'),
        ]
        with patch.object(
                kiosk.urllib.request, "urlopen", side_effect=responses) as open_url:
            result = kiosk.tuya_device_status()

        self.assertEqual(result, {
            "online": True, "switch_code": "switch_1", "is_on": False,
        })
        self.assertEqual(open_url.call_count, 3)
        self.assertTrue(open_url.call_args_list[1].args[0].full_url.endswith(
            "/v2.0/cloud/thing/device-123"))
        self.assertTrue(open_url.call_args_list[2].args[0].full_url.endswith(
            "/v2.0/cloud/thing/device-123/shadow/properties"))

    def test_device_status_requires_explicit_code_when_switches_are_ambiguous(self):
        responses = [
            io.BytesIO(
                b'{"success":true,"result":{"access_token":"token","expire_time":7200}}'),
            io.BytesIO(b'{"success":true,"result":{"is_online":true}}'),
            io.BytesIO(
                b'{"success":true,"result":['
                b'{"code":"switch_1","value":false},'
                b'{"code":"switch_2","value":true}]}'),
        ]
        with patch.object(kiosk.urllib.request, "urlopen", side_effect=responses):
            with self.assertRaisesRegex(kiosk.TuyaAPIError, "TUYA_SWITCH_CODE"):
                kiosk.tuya_device_status()

    def test_set_outlet_uses_shadow_actions_endpoint(self):
        responses = [
            io.BytesIO(
                b'{"success":true,"result":{"access_token":"token","expire_time":7200}}'),
            io.BytesIO(b'{"success":true,"result":{}}'),
        ]
        with patch.object(
                kiosk.urllib.request, "urlopen", side_effect=responses) as open_url:
            kiosk.set_tuya_outlet(True, "switch_1")

        request = open_url.call_args_list[-1].args[0]
        self.assertEqual(
            request.full_url,
            "https://openapi.tuyaus.com/v2.0/cloud/thing/device-123/shadow/properties/issue")
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(
            json.loads(body["properties"]),
            {"switch_1": True})

    def test_tuya_endpoint_must_be_https_and_regional(self):
        kiosk.TUYA_API_URL = "http://example.invalid"
        with self.assertRaisesRegex(kiosk.TuyaAPIError, "regional endpoint"):
            kiosk.tuya_configuration()
        kiosk.TUYA_API_URL = "https://["
        with self.assertRaisesRegex(kiosk.TuyaAPIError, "TUYA_API_URL is invalid"):
            kiosk.tuya_configuration()


class AuthorizationTests(unittest.TestCase):
    def setUp(self):
        kiosk.ADMIN_PIN = "573924"
        kiosk.MAX_PIN_TRIES = 2
        kiosk.LOCKOUT_SECONDS = 30
        with kiosk.lock:
            kiosk.pin_state.update(fails=0, locked_until=0.0)
            kiosk.tokens.clear()

    def tearDown(self):
        kiosk.MAX_PIN_TRIES = 5
        with kiosk.lock:
            kiosk.pin_state.update(fails=0, locked_until=0.0)
            kiosk.tokens.clear()

    def test_wrong_pins_trigger_lockout(self):
        self.assertEqual(kiosk.try_unlock("111111", "admin")[1], 403)
        self.assertEqual(kiosk.try_unlock("222222", "admin")[1], 429)
        self.assertEqual(kiosk.try_unlock("573924", "admin")[1], 429)

    def test_expired_admin_token_is_rejected(self):
        response, status = kiosk.try_unlock("573924", "admin")
        self.assertEqual(status, 200)
        token = response["token"]
        self.assertTrue(kiosk.token_ok(token, "admin"))
        with kiosk.lock:
            kiosk.tokens[token] = (time.monotonic() - 1, "admin")
        self.assertFalse(kiosk.token_ok(token, "admin"))


class QueueStartTests(unittest.TestCase):
    def setUp(self):
        with kiosk.lock:
            kiosk.queue.clear()
            kiosk.queue.append("song_1")
            kiosk.flags["paused"] = False
            kiosk.latest.update(status="idle", playlist=None, queue_error=None)

    def tearDown(self):
        with kiosk.lock:
            kiosk.queue.clear()
            kiosk.latest.update(status="unknown", playlist=None, queue_error=None)

    def test_start_failure_keeps_song_queued_and_reports_error(self):
        with patch.object(kiosk, "fpp_request", side_effect=OSError("FPP unavailable")):
            attempted, started = kiosk.start_next_queued_playlist()

        self.assertTrue(attempted)
        self.assertFalse(started)
        self.assertEqual(kiosk.queue, ["song_1"])
        self.assertIn("remains queued", kiosk.latest["queue_error"])

    def test_successful_start_removes_song_and_clears_error(self):
        kiosk.latest["queue_error"] = "previous failure"
        with patch.object(kiosk, "fpp_request", return_value="") as request:
            attempted, started = kiosk.start_next_queued_playlist()

        self.assertTrue(attempted)
        self.assertTrue(started)
        self.assertEqual(kiosk.queue, [])
        self.assertIsNone(kiosk.latest["queue_error"])
        request.assert_called_once_with("/api/playlist/song_1/start")

    def test_start_preserves_repeat_playlist_mode(self):
        with kiosk.lock:
            kiosk.queue[:] = [{"playlist": "song_1", "mode": "repeat_playlist"}]
        with patch.object(kiosk, "fpp_request", return_value="") as request:
            attempted, started = kiosk.start_next_queued_playlist()

        self.assertTrue(attempted)
        self.assertTrue(started)
        request.assert_called_once_with("/api/playlist/song_1/start/true")

    def test_start_preserves_shuffle_mode(self):
        with kiosk.lock:
            kiosk.queue[:] = [{"playlist": "song_1", "mode": "shuffle"}]
        with patch.object(kiosk, "fpp_request", return_value="") as request:
            attempted, started = kiosk.start_next_queued_playlist()

        self.assertTrue(attempted)
        self.assertTrue(started)
        request.assert_called_once_with(
            "/api/command/Start%20Playlist/song_1/false/true/false")


class IdleLightsTests(unittest.TestCase):
    def setUp(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with kiosk.lock:
            kiosk.queue.clear()
            kiosk.flags["paused"] = False
            kiosk.latest.update(status="idle", playlist=None, queue_error=None)
            kiosk.lights_runtime["error"] = None
            kiosk.retired_idle_playlist = None

    def tearDown(self):
        kiosk.apply_lights_config({"idle_playlist": ""})
        with kiosk.lock:
            kiosk.queue.clear()
            kiosk.lights_runtime["error"] = None
            kiosk.retired_idle_playlist = None
            kiosk.latest.update(status="unknown", playlist=None, queue_error=None)

    def test_start_idle_playlist_uses_repeat_mode(self):
        with patch.object(kiosk, "fpp_request", return_value="") as request:
            attempted, started = kiosk.start_idle_playlist()

        self.assertTrue(attempted)
        self.assertTrue(started)
        request.assert_called_once_with("/api/playlist/idle_show/start/true")
        self.assertIsNone(kiosk.lights_runtime["error"])

    def test_start_idle_playlist_does_nothing_without_a_selection(self):
        kiosk.apply_lights_config({"idle_playlist": ""})
        with patch.object(kiosk, "fpp_request", return_value="") as request:
            attempted, started = kiosk.start_idle_playlist()

        self.assertFalse(attempted)
        self.assertFalse(started)
        request.assert_not_called()

    def test_start_idle_playlist_reports_failure_for_retry(self):
        with patch.object(kiosk, "fpp_request", side_effect=OSError("FPP unavailable")):
            attempted, started = kiosk.start_idle_playlist()

        self.assertTrue(attempted)
        self.assertFalse(started)
        self.assertIn("will retry", kiosk.lights_runtime["error"])


class HttpRequestTests(unittest.TestCase):
    def setUp(self):
        self.original_settings = dict(kiosk.settings)
        self.original_admin_pin = kiosk.ADMIN_PIN
        self.original_admin_pin_hash = kiosk.admin_pin_hash
        kiosk.ADMIN_PIN = "573924"
        kiosk.admin_pin_hash = None
        kiosk.MAX_QUEUE = 1
        self.original_playlist_items = kiosk.current_playlist_items()
        self.config_directory = tempfile.TemporaryDirectory()
        self.config_path_patcher = patch.object(
            kiosk, "PLAYLIST_CONFIG_PATH",
            os.path.join(self.config_directory.name, "playlists.json"))
        self.config_path_patcher.start()
        self.settings_path_patcher = patch.object(
            kiosk, "SETTINGS_PATH",
            os.path.join(self.config_directory.name, "settings.json"))
        self.settings_path_patcher.start()
        self.lights_path_patcher = patch.object(
            kiosk, "LIGHTS_CONFIG_PATH",
            os.path.join(self.config_directory.name, "lights.json"))
        self.lights_path_patcher.start()
        self.pin_path_patcher = patch.object(
            kiosk, "PIN_CONFIG_PATH",
            os.path.join(self.config_directory.name, "admin_pin.json"))
        self.pin_path_patcher.start()
        kiosk.load_settings()
        kiosk.load_admin_pin_config()
        kiosk.load_lights_config()
        kiosk.MAX_QUEUE = 1
        kiosk.load_playlist_config()
        kiosk.apply_playlist_items(HTTP_TEST_PLAYLISTS)
        with kiosk.lock:
            kiosk.queue.clear()
            kiosk.flags["paused"] = False
            kiosk.latest.update(ok=True, status="idle", playlist=None, volume=None, queue_error=None)
            kiosk.lights_runtime["error"] = None
            kiosk.retired_idle_playlist = None
            kiosk.fpp_power_operation.update(
                id=None, action=None, status="idle", message="")
        self.httpd = kiosk.KioskHTTPServer(("127.0.0.1", 0), kiosk.Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        with kiosk.lock:
            kiosk.queue.clear()
            kiosk.lights_runtime["error"] = None
            kiosk.retired_idle_playlist = None
            kiosk.fpp_power_operation.update(
                id=None, action=None, status="idle", message="")
        kiosk.apply_settings(self.original_settings)
        kiosk.apply_lights_config({"idle_playlist": ""})
        kiosk.ADMIN_PIN = self.original_admin_pin
        kiosk.admin_pin_hash = self.original_admin_pin_hash
        kiosk.apply_playlist_items(self.original_playlist_items)
        self.config_path_patcher.stop()
        self.settings_path_patcher.stop()
        self.lights_path_patcher.stop()
        self.pin_path_patcher.stop()
        self.config_directory.cleanup()

    def post(self, path, body, content_type="application/json"):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        encoded = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        connection.request("POST", path, body=encoded, headers={"Content-Type": content_type})
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

    def manager_token(self):
        response, status = kiosk.try_unlock("573924", "admin")
        self.assertEqual(status, 200)
        return response["token"]

    def test_rejects_malformed_json(self):
        status, body = self.post("/api/request", b"{not json")
        self.assertEqual(status, 400)
        self.assertIn(b"Malformed JSON", body)

    def test_rejects_non_object_json(self):
        status, body = self.post("/api/request", ["song_1"])
        self.assertEqual(status, 400)
        self.assertIn(b"JSON body must be an object", body)

    def test_rejects_non_string_playlist(self):
        status, body = self.post("/api/request", {"playlist": ["song_1"]})
        self.assertEqual(status, 400)
        self.assertIn(b"Unknown song", body)

    def test_rejects_unknown_playback_mode(self):
        status, body = self.post(
            "/api/request", {"playlist": "song_1", "mode": "loop_forever"})
        self.assertEqual(status, 400)
        self.assertIn(b"Unknown playback mode", body)
        self.assertEqual(kiosk.queue, [])

    def test_repeat_song_requires_one_sequence(self):
        playlist = {
            "mainPlaylist": [
                {"type": "sequence", "sequenceName": "one.fseq"},
                {"type": "sequence", "sequenceName": "two.fseq"},
            ],
        }
        with patch.object(kiosk, "fpp_request", return_value=json.dumps(playlist)):
            status, body = self.post(
                "/api/request", {"playlist": "song_1", "mode": "repeat_song"})
        self.assertEqual(status, 400)
        self.assertIn(b"one sequence", body)
        self.assertEqual(kiosk.queue, [])

    def test_repeat_song_mode_is_preserved_for_one_sequence(self):
        playlist = {
            "mainPlaylist": [
                {"type": "sequence", "sequenceName": "one.fseq", "enabled": 1},
            ],
        }
        with patch.object(kiosk, "fpp_request", return_value=json.dumps(playlist)):
            status, _ = self.post(
                "/api/request", {"playlist": "song_1", "mode": "repeat_song"})
        self.assertEqual(status, 200)
        self.assertEqual(kiosk.queue, [{
            "playlist": "song_1",
            "mode": "repeat_song",
        }])

    def test_rejects_oversized_body_before_reading_it(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.putrequest("POST", "/api/request")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(kiosk.MAX_REQUEST_BYTES + 1))
        connection.endheaders()
        response = connection.getresponse()
        self.assertEqual(response.status, 413)
        response.read()
        connection.close()

    def test_queue_rejects_duplicates_and_overflow(self):
        status, _ = self.post("/api/request", {"playlist": "song_1"})
        self.assertEqual(status, 200)
        status, _ = self.post("/api/request", {"playlist": "song_1"})
        self.assertEqual(status, 409)
        status, _ = self.post("/api/request", {"playlist": "Christmas_Jazz_Vol_1"})
        self.assertEqual(status, 429)

    def test_response_includes_security_headers(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.request("GET", "/api/state")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
        response.read()
        connection.close()

    def test_playlist_manager_requires_admin_token(self):
        status, body = self.post("/api/playlist-manager/list", {})
        self.assertEqual(status, 403)
        self.assertIn(b"Locked", body)

    def test_playlist_manager_loads_fpp_names(self):
        with patch.object(kiosk, "fpp_request", return_value='["song_1", "extra_show"]') as request:
            status, body = self.post(
                "/api/playlist-manager/list", {"token": self.manager_token()})

        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["available"], ["song_1", "extra_show"])
        self.assertEqual(data["selected"], HTTP_TEST_PLAYLISTS)
        request.assert_called_once_with("/api/playlists")

    def test_playlist_manager_saves_order_and_preserves_titles(self):
        token = self.manager_token()
        kiosk.apply_playlist_items([{"playlist": "song_1", "title": "Emmanuel"}])
        with patch.object(kiosk, "fpp_request", return_value='["song_1", "extra_show"]'):
            status, body = self.post("/api/playlist-manager/save", {
                "token": token,
                "playlists": ["extra_show", "song_1"],
            })

        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["selected"], [
            {"playlist": "extra_show", "title": "extra_show"},
            {"playlist": "song_1", "title": "Emmanuel"},
        ])
        self.assertEqual(kiosk.current_playlist_items(), data["selected"])
        with open(kiosk.PLAYLIST_CONFIG_PATH, encoding="utf-8") as config_file:
            self.assertEqual(json.load(config_file), data["selected"])
        self.assertEqual(kiosk.load_playlist_config(), data["selected"])

    def test_playlist_manager_rejects_unknown_and_duplicate_names(self):
        token = self.manager_token()
        with patch.object(kiosk, "fpp_request", return_value='["song_1"]'):
            status, body = self.post("/api/playlist-manager/save", {
                "token": token, "playlists": ["unknown"],
            })
            self.assertEqual(status, 400)
            self.assertIn(b"not available", body)
            status, body = self.post("/api/playlist-manager/save", {
                "token": token, "playlists": ["song_1", "song_1"],
            })
        self.assertEqual(status, 400)
        self.assertIn(b"unique", body)

    def test_playlist_manager_reports_fpp_errors(self):
        with patch.object(kiosk, "fpp_request", return_value="not json"):
            status, body = self.post(
                "/api/playlist-manager/list", {"token": self.manager_token()})

        self.assertEqual(status, 502)
        self.assertIn(b"Could not load playlists from FPP", body)

    def test_lights_read_requires_admin_token(self):
        status, body = self.post("/api/lights/read", {})
        self.assertEqual(status, 403)
        self.assertIn(b"Locked", body)

    def test_lights_read_loads_available_and_selected_playlist(self):
        with patch.object(kiosk, "fpp_request", return_value='["song_1", "idle_show"]') as request:
            status, body = self.post(
                "/api/lights/read", {"token": self.manager_token()})

        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["available"], ["song_1", "idle_show"])
        self.assertEqual(data["idle_playlist"], "")
        self.assertFalse(data["playing"])
        request.assert_called_once_with("/api/playlists")

    def test_lights_save_persists_selection_and_allows_clearing(self):
        token = self.manager_token()
        with patch.object(kiosk, "fpp_request", return_value='["song_1", "idle_show"]'):
            status, body = self.post("/api/lights/save", {
                "token": token, "idle_playlist": "idle_show",
            })
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["idle_playlist"], "idle_show")
            self.assertEqual(kiosk.current_idle_playlist(), "idle_show")
            with open(kiosk.LIGHTS_CONFIG_PATH, encoding="utf-8") as config_file:
                self.assertEqual(json.load(config_file), {"idle_playlist": "idle_show"})

            status, body = self.post("/api/lights/save", {
                "token": token, "idle_playlist": "",
            })

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["idle_playlist"], "")
        self.assertEqual(kiosk.current_idle_playlist(), "")

    def test_lights_save_rejects_unknown_playlist(self):
        with patch.object(kiosk, "fpp_request", return_value='["song_1"]'):
            status, body = self.post("/api/lights/save", {
                "token": self.manager_token(), "idle_playlist": "unknown",
            })

        self.assertEqual(status, 400)
        self.assertIn(b"not available", body)
        self.assertEqual(kiosk.current_idle_playlist(), "")
        with open(kiosk.LIGHTS_CONFIG_PATH, encoding="utf-8") as config_file:
            self.assertEqual(json.load(config_file), {"idle_playlist": ""})

    def test_lights_save_stops_the_previous_idle_playlist(self):
        kiosk.apply_lights_config({"idle_playlist": "old_show"})
        with kiosk.lock:
            kiosk.latest.update(status="playing", playlist="old_show")
        token = self.manager_token()
        with patch.object(
                kiosk, "fpp_request",
                side_effect=lambda path: '["old_show", "new_show"]'
                if path == "/api/playlists" else "") as request:
            status, body = self.post("/api/lights/save", {
                "token": token, "idle_playlist": "new_show",
            })

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["idle_playlist"], "new_show")
        self.assertIn(call("/api/command/Stop%20Now"), request.call_args_list)

    def test_lights_save_reports_fpp_errors(self):
        with patch.object(kiosk, "fpp_request", return_value="not json"):
            status, body = self.post("/api/lights/save", {
                "token": self.manager_token(), "idle_playlist": "idle_show",
            })

        self.assertEqual(status, 502)
        self.assertIn(b"Could not load playlists from FPP", body)

    def test_fpp_outlet_check_requires_admin_and_reports_reachability(self):
        outlet = {"online": True, "switch_code": "switch_1", "is_on": False}
        with patch.object(kiosk, "tuya_device_status", return_value=outlet) as check:
            status, _ = self.post("/api/fpp-power/check", {})
            self.assertEqual(status, 403)
            check.assert_not_called()

            status, body = self.post(
                "/api/fpp-power/check", {"token": self.manager_token()})

        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result["outlet"], outlet)
        self.assertEqual(result["shutdown_delay_seconds"], 30)
        check.assert_called_once()

    def test_fpp_shutdown_requires_reachable_outlet_before_fpp_command(self):
        with patch.object(
                kiosk, "tuya_device_status",
                side_effect=kiosk.TuyaAPIError("Tuya reports the smart outlet offline")), \
             patch.object(kiosk, "fpp_system_power") as fpp_power:
            status, body = self.post("/api/fpp-power/shutdown", {
                "token": self.manager_token(),
            })

        self.assertEqual(status, 502)
        self.assertIn(b"smart outlet offline", body)
        fpp_power.assert_not_called()
        self.assertEqual(kiosk.fpp_power_operation["status"], "failed")

    def test_fpp_shutdown_schedules_outlet_off_only_after_graceful_shutdown(self):
        outlet = {"online": True, "switch_code": "switch_1", "is_on": True}
        with patch.object(kiosk, "tuya_device_status", return_value=outlet), \
             patch.object(kiosk, "fpp_system_power") as fpp_power, \
             patch.object(kiosk, "schedule_fpp_power_sequence") as schedule:
            status, body = self.post("/api/fpp-power/shutdown", {
                "token": self.manager_token(),
            })

        self.assertEqual(status, 202)
        self.assertTrue(json.loads(body)["ok"])
        fpp_power.assert_called_once_with("shutdown")
        schedule.assert_called_once_with(
            kiosk.fpp_power_operation["id"], "shutdown", 30, "switch_1")

    def test_fpp_software_reboot_does_not_require_outlet_control(self):
        with patch.object(kiosk, "tuya_device_status") as outlet_check, \
             patch.object(kiosk, "fpp_system_power") as fpp_power:
            status, body = self.post("/api/fpp-power/reboot", {
                "token": self.manager_token(), "mode": "software",
            })

        self.assertEqual(status, 200)
        self.assertIn(b"software reboot requested", body)
        fpp_power.assert_called_once_with("reboot")
        outlet_check.assert_not_called()

    def test_fpp_rejects_an_overlapping_power_action(self):
        with kiosk.lock:
            kiosk.fpp_power_operation.update(
                id="active-operation", action="shutdown",
                status="waiting", message="")
        with patch.object(kiosk, "fpp_system_power") as fpp_power:
            status, body = self.post("/api/fpp-power/reboot", {
                "token": self.manager_token(), "mode": "software",
            })

        self.assertEqual(status, 409)
        self.assertIn(b"already in progress", body)
        fpp_power.assert_not_called()

    def test_fpp_power_cycle_validates_mode_and_uses_configured_delay(self):
        status, body = self.post("/api/fpp-power/reboot", {
            "token": self.manager_token(), "mode": "invalid",
        })
        self.assertEqual(status, 400)
        self.assertIn(b"supported FPP reboot method", body)

        outlet = {"online": True, "switch_code": "switch_1", "is_on": True}
        with kiosk.lock:
            kiosk.settings["fpp_shutdown_delay_seconds"] = 45
        try:
            with patch.object(kiosk, "tuya_device_status", return_value=outlet), \
                 patch.object(kiosk, "fpp_system_power") as fpp_power, \
                 patch.object(kiosk, "schedule_fpp_power_sequence") as schedule:
                status, _ = self.post("/api/fpp-power/reboot", {
                    "token": self.manager_token(), "mode": "power_cycle",
                })
        finally:
            with kiosk.lock:
                kiosk.settings["fpp_shutdown_delay_seconds"] = 30

        self.assertEqual(status, 202)
        fpp_power.assert_called_once_with("shutdown")
        schedule.assert_called_once_with(
            kiosk.fpp_power_operation["id"], "power_cycle", 45, "switch_1")

    def test_fpp_outlet_power_on_requires_admin_and_checks_before_command(self):
        outlet = {"online": True, "switch_code": "switch_1", "is_on": False}
        with patch.object(kiosk, "tuya_device_status", return_value=outlet) as check, \
             patch.object(kiosk, "set_tuya_outlet") as set_outlet:
            status, _ = self.post("/api/fpp-power/on", {})
            self.assertEqual(status, 403)
            set_outlet.assert_not_called()

            status, body = self.post("/api/fpp-power/on", {
                "token": self.manager_token(),
            })

        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        check.assert_called_once()
        set_outlet.assert_called_once_with(True, "switch_1")

    def test_settings_read_requires_admin_token_and_never_returns_pin_material(self):
        status, body = self.post("/api/settings/read", {})
        self.assertEqual(status, 403)
        self.assertIn(b"Locked", body)

        status, _ = self.post("/api/settings/read", {"token": "invalid"})
        self.assertEqual(status, 403)
        expired_token = self.manager_token()
        with kiosk.lock:
            kiosk.tokens[expired_token] = (time.monotonic() - 1, "admin")
        status, _ = self.post("/api/settings/read", {"token": expired_token})
        self.assertEqual(status, 403)

        status, body = self.post(
            "/api/settings/read", {"token": self.manager_token()})

        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["settings"]["max_queue"], 8)
        self.assertEqual(data["settings"]["idle_timeout_seconds"], 30)
        self.assertNotIn("pin", json.dumps(data).lower())
        self.assertNotIn("digest", data)

    def test_time_read_requires_admin_and_returns_fpp_and_kiosk_status(self):
        status = {
            "timezone": "America/Los_Angeles",
            "ntp_server": "pool.ntp.org",
            "kiosk_ntp_enabled": True,
            "kiosk_local_time": "2026-11-20T12:15",
            "fpp_ntp_enabled": True,
            "fpp_ntp_from_dhcp": False,
            "settings_differ": False,
        }
        with patch.object(kiosk, "read_time_settings", return_value=status) as read:
            response, body = self.post("/api/time/read", {})
            self.assertEqual(response, 403)
            read.assert_not_called()

            response, body = self.post(
                "/api/time/read", {"token": self.manager_token()})

        self.assertEqual(response, 200)
        self.assertEqual(json.loads(body)["time"], status)
        read.assert_called_once()

    def test_time_save_applies_shared_fpp_values_and_kiosk_settings(self):
        token = self.manager_token()
        settings = {
            "timezone": "America/Los_Angeles",
            "ntp_server": "pool.ntp.org",
            "kiosk_ntp_enabled": False,
            "kiosk_local_time": "2026-11-20T12:15",
        }
        helper_result = {"local_time": "2026-11-20T12:15"}
        with patch.object(kiosk, "get_fpp_setting", return_value="0"), \
             patch.object(kiosk, "set_fpp_setting") as set_setting, \
             patch.object(
                 kiosk, "call_kiosk_time_helper", return_value=helper_result) as helper:
            status, body = self.post(
                "/api/time/save", {"token": token, "time": settings})

        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertTrue(result["ok"])
        self.assertEqual(result["time"]["timezone"], settings["timezone"])
        self.assertTrue(result["time"]["fpp_ntp_enabled"])
        self.assertEqual(set_setting.call_args_list, [
            call("TimeZone", settings["timezone"]),
            call("ntpServer", settings["ntp_server"]),
        ])
        helper.assert_called_once_with({
            "action": "configure",
            "timezone": settings["timezone"],
            "ntp_server": settings["ntp_server"],
            "ntp_enabled": False,
            "local_time": settings["kiosk_local_time"],
        })

    def test_time_save_reports_partial_failure_by_device(self):
        token = self.manager_token()
        settings = {
            "timezone": "UTC",
            "ntp_server": "pool.ntp.org",
            "kiosk_ntp_enabled": True,
            "kiosk_local_time": "",
        }
        with patch.object(kiosk, "get_fpp_setting", return_value="0"), \
             patch.object(kiosk, "set_fpp_setting"), \
             patch.object(
                 kiosk, "call_kiosk_time_helper",
                 side_effect=RuntimeError("helper unavailable")) as helper:
            status, body = self.post(
                "/api/time/save", {"token": token, "time": settings})

        self.assertEqual(status, 502)
        result = json.loads(body)
        self.assertFalse(result["ok"])
        self.assertEqual(result["applied_devices"], ["FPP"])
        self.assertEqual(result["failed_device"], "kiosk")
        self.assertIn("FPP time settings were applied", result["message"])
        helper.assert_called_once()

    def test_time_save_reports_fpp_partial_failure_before_kiosk_change(self):
        settings = {
            "timezone": "UTC",
            "ntp_server": "pool.ntp.org",
            "kiosk_ntp_enabled": True,
            "kiosk_local_time": "",
        }
        with patch.object(kiosk, "get_fpp_setting", return_value="0"), \
             patch.object(
                 kiosk, "set_fpp_setting",
                 side_effect=[None, ValueError("FPP unavailable")]) as set_setting, \
             patch.object(kiosk, "call_kiosk_time_helper") as helper:
            status, body = self.post("/api/time/save", {
                "token": self.manager_token(),
                "time": settings,
            })

        self.assertEqual(status, 502)
        result = json.loads(body)
        self.assertEqual(result["applied_devices"], ["FPP time zone"])
        self.assertEqual(result["failed_device"], "FPP")
        set_setting.assert_has_calls([
            call("TimeZone", "UTC"),
            call("ntpServer", "pool.ntp.org"),
        ])
        helper.assert_not_called()

    def test_time_save_rejects_invalid_input_without_changing_devices(self):
        with patch.object(kiosk, "set_fpp_setting") as set_setting, \
             patch.object(kiosk, "call_kiosk_time_helper") as helper:
            status, body = self.post("/api/time/save", {
                "token": self.manager_token(),
                "time": {
                    "timezone": "UTC",
                    "ntp_server": "pool.ntp.org",
                    "kiosk_ntp_enabled": False,
                    "kiosk_local_time": "not-a-time",
                },
            })

        self.assertEqual(status, 400)
        set_setting.assert_not_called()
        helper.assert_not_called()

    def test_settings_save_persists_and_applies_valid_values(self):
        token = self.manager_token()
        settings = dict(kiosk.settings)
        settings.update({
            "max_queue": 3,
            "volume_min": 10,
            "volume_max": 90,
            "volume_step": 10,
            "idle_timeout_seconds": 75,
            "fpp_shutdown_delay_seconds": 45,
        })

        status, body = self.post(
            "/api/settings/save", {"token": token, "settings": settings})

        self.assertEqual(status, 200)
        self.assertEqual(kiosk.MAX_QUEUE, 3)
        self.assertEqual(kiosk.VOLUME_MIN, 10)
        self.assertEqual(kiosk.VOLUME_MAX, 90)
        self.assertEqual(kiosk.VOLUME_STEP, 10)
        kiosk.load_settings()
        self.assertEqual(kiosk.settings["idle_timeout_seconds"], 75)
        self.assertEqual(kiosk.settings["fpp_shutdown_delay_seconds"], 45)
        unlocked, status = kiosk.try_unlock("573924", "admin")
        self.assertEqual(status, 200)
        self.assertEqual(
            (unlocked["min"], unlocked["max"], unlocked["step"], unlocked["idle_timeout"]),
            (10, 90, 10, 75))

    def test_settings_reject_invalid_values_without_overwriting_file(self):
        token = self.manager_token()
        with open(kiosk.SETTINGS_PATH, encoding="utf-8") as settings_file:
            original = settings_file.read()
        settings = dict(kiosk.settings)
        settings.update({"volume_min": 20, "volume_max": 90, "volume_step": 9})

        status, body = self.post(
            "/api/settings/save", {"token": token, "settings": settings})

        self.assertEqual(status, 400)
        self.assertIn(b"divide the volume range evenly", body)
        with open(kiosk.SETTINGS_PATH, encoding="utf-8") as settings_file:
            self.assertEqual(settings_file.read(), original)

    def test_settings_change_does_not_discard_queued_songs(self):
        with kiosk.lock:
            kiosk.queue[:] = ["song_1", "Christmas_Jazz_Vol_1"]
        settings = dict(kiosk.settings)
        settings["max_queue"] = 1

        status, body = self.post("/api/settings/save", {
            "token": self.manager_token(), "settings": settings,
        })

        self.assertEqual(status, 200)
        self.assertEqual(kiosk.queue, ["song_1", "Christmas_Jazz_Vol_1"])
        status, body = self.post("/api/request", {"playlist": "Lindsey_Stirling"})
        self.assertEqual(status, 429)

    def test_volume_api_uses_saved_bounds(self):
        settings = dict(kiosk.settings)
        settings.update({"volume_min": 20, "volume_max": 80, "volume_step": 10})
        kiosk.save_settings(settings)
        token = self.manager_token()
        with patch.object(kiosk, "set_fpp_volume") as set_volume:
            status, body = self.post(
                "/api/volume", {"token": token, "volume": 100})

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["volume"], 80)
        set_volume.assert_called_once_with(80)

    def test_pin_change_requires_current_pin_and_revokes_admin_sessions(self):
        token = self.manager_token()
        request = {
            "token": token,
            "current_pin": "111111",
            "new_pin": "573921",
            "confirm_new_pin": "573921",
        }
        status, _ = self.post("/api/pin/change", request)
        self.assertEqual(status, 403)
        self.assertTrue(kiosk.token_ok(token, "admin"))

        request["current_pin"] = "573924"
        status, body = self.post("/api/pin/change", request)

        self.assertEqual(status, 200)
        self.assertFalse(kiosk.token_ok(token, "admin"))
        with open(kiosk.PIN_CONFIG_PATH, encoding="utf-8") as pin_file:
            persisted = pin_file.read()
        self.assertNotIn("573921", persisted)
        kiosk.load_admin_pin_config()
        self.assertEqual(kiosk.try_unlock("573924", "startup")[1], 403)
        self.assertEqual(kiosk.try_unlock("573921", "startup")[1], 200)

    def test_pin_change_rejects_weak_new_pin(self):
        status, body = self.post("/api/pin/change", {
            "token": self.manager_token(),
            "current_pin": "573924",
            "new_pin": "123456",
            "confirm_new_pin": "123456",
        })

        self.assertEqual(status, 400)
        self.assertIn(b"known default", body)
        self.assertIsNone(kiosk.admin_pin_hash)

    def test_pin_change_requires_admin_token(self):
        status, body = self.post("/api/pin/change", {
            "current_pin": "573924",
            "new_pin": "573921",
            "confirm_new_pin": "573921",
        })

        self.assertEqual(status, 403)
        self.assertIn(b"Locked", body)
        self.assertIsNone(kiosk.admin_pin_hash)


if __name__ == "__main__":
    unittest.main()
