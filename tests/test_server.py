import io
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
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
        self.dj_path_patcher = patch.object(
            kiosk, "DJ_DATA_PATH",
            os.path.join(self.config_directory.name, "dj_data.json"))
        self.dj_path_patcher.start()
        kiosk.load_settings()
        kiosk.load_admin_pin_config()
        kiosk.load_lights_config()
        kiosk.load_dj_data()
        with kiosk.lock:
            kiosk.tokens.clear()
            kiosk.pin_state.update(fails=0, locked_until=0.0)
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
        self.dj_path_patcher.stop()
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


class DJModeTests(unittest.TestCase):
    def setUp(self):
        self.original_settings = dict(kiosk.settings)
        self.original_admin_pin = kiosk.ADMIN_PIN
        self.original_admin_pin_hash = kiosk.admin_pin_hash
        kiosk.ADMIN_PIN = "573924"
        kiosk.admin_pin_hash = None
        self.original_playlist_items = kiosk.current_playlist_items()
        self.config_directory = tempfile.TemporaryDirectory()
        self.patchers = [
            patch.object(kiosk, "PLAYLIST_CONFIG_PATH",
                         os.path.join(self.config_directory.name, "playlists.json")),
            patch.object(kiosk, "SETTINGS_PATH",
                         os.path.join(self.config_directory.name, "settings.json")),
            patch.object(kiosk, "LIGHTS_CONFIG_PATH",
                         os.path.join(self.config_directory.name, "lights.json")),
            patch.object(kiosk, "PIN_CONFIG_PATH",
                         os.path.join(self.config_directory.name, "admin_pin.json")),
            patch.object(kiosk, "DJ_DATA_PATH",
                         os.path.join(self.config_directory.name, "dj_data.json")),
            patch.object(kiosk, "dj_public_url",
                         return_value="http://192.168.1.50:8081/"),
        ]
        with kiosk.dj_access_lock:
            kiosk.dj_access_state["sessions"].clear()
            kiosk.dj_access_state["pairing"] = None
        for patcher in self.patchers:
            patcher.start()
        kiosk.load_settings()
        kiosk.load_admin_pin_config()
        kiosk.load_lights_config()
        kiosk.load_dj_data()
        kiosk.load_playlist_config()
        kiosk.apply_playlist_items(HTTP_TEST_PLAYLISTS)
        kiosk.MAX_QUEUE = 4
        with kiosk.lock:
            kiosk.queue.clear()
            kiosk.flags["paused"] = False
            kiosk.latest.update(
                ok=True, status="idle", playlist=None, volume=50,
                queue_error=None, playlist_index=None, seconds_elapsed=None,
                seconds_remaining=None, current_song=None, current_sequence=None)
            kiosk.lights_runtime["error"] = None
            kiosk.retired_idle_playlist = None
            kiosk.tokens.clear()
            kiosk.pin_state.update(fails=0, locked_until=0.0)
        with kiosk.dj_lock:
            kiosk.dj_runtime.update(
                enter_error=None, last_error=None,
                playback_started_at=0.0, playback_missed_polls=0)
        self.httpd = kiosk.KioskHTTPServer(("127.0.0.1", 0), kiosk.Handler)
        self.dj_httpd = kiosk.KioskHTTPServer(("127.0.0.1", 0), kiosk.DJHandler)
        self.thread = threading.Thread(
            target=lambda: self.httpd.serve_forever(poll_interval=0.05), daemon=True)
        self.dj_thread = threading.Thread(
            target=lambda: self.dj_httpd.serve_forever(poll_interval=0.05), daemon=True)
        self.thread.start()
        self.dj_thread.start()
        self.port = self.httpd.server_address[1]
        self.dj_port = self.dj_httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.dj_httpd.shutdown()
        self.dj_httpd.server_close()
        self.thread.join(timeout=2)
        self.dj_thread.join(timeout=2)
        with kiosk.lock:
            kiosk.queue.clear()
            kiosk.flags["paused"] = False
            kiosk.lights_runtime["error"] = None
            kiosk.retired_idle_playlist = None
        kiosk.apply_settings(self.original_settings)
        kiosk.apply_lights_config({"idle_playlist": ""})
        kiosk.ADMIN_PIN = self.original_admin_pin
        kiosk.admin_pin_hash = self.original_admin_pin_hash
        kiosk.apply_playlist_items(self.original_playlist_items)
        for patcher in reversed(self.patchers):
            patcher.stop()
        self.config_directory.cleanup()

    def kiosk_post(self, path, body):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.request("POST", path, body=json.dumps(body).encode("utf-8"),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        connection.close()
        return result

    def dj_request(self, method, path, body=None, token=None, headers=None, raw=False,
                   cookie=None, return_headers=False):
        connection = http.client.HTTPConnection("127.0.0.1", self.dj_port, timeout=5)
        request_headers = dict(headers or {})
        if token:
            request_headers["Cookie"] = "%s=%s" % (kiosk.DJ_ACCESS_COOKIE, token)
        if cookie:
            request_headers["Cookie"] = cookie
        payload = body
        if body is not None and not raw:
            payload = json.dumps(body).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        connection.request(method, path, body=payload, headers=request_headers)
        response = connection.getresponse()
        data = response.read()
        response_headers = response.getheaders()
        status = response.status
        connection.close()
        if return_headers:
            return status, data, response_headers
        return status, data

    def dj_post(self, path, body=None, token=None, cookie=None, return_headers=False):
        result = self.dj_request(
            "POST", path, body if body is not None else {},
            token=token, cookie=cookie, return_headers=return_headers)
        if return_headers:
            status, data, headers = result
            return status, json.loads(data), headers
        status, data = result
        return status, json.loads(data)

    def set_cookie_from_headers(self, headers, name):
        for key, value in headers:
            if key.lower() != "set-cookie" or not value.startswith(name + "="):
                continue
            first = value.split(";", 1)[0]
            return first.split("=", 1)[1]
        return None

    def pair_dj_client(self):
        admin = self.admin_token()
        status, data = self.kiosk_post("/api/dj-access/start", {"token": admin})
        self.assertEqual(status, 200)
        self.assertEqual(data["pairing"]["state"], "waiting")
        status, data, headers = self.dj_post(
            "/dj/api/access/request", {}, return_headers=True)
        self.assertEqual(status, 200)
        request_secret = self.set_cookie_from_headers(
            headers, kiosk.DJ_ACCESS_REQUEST_COOKIE)
        self.assertTrue(request_secret)
        request_cookie = "%s=%s" % (kiosk.DJ_ACCESS_REQUEST_COOKIE, request_secret)
        status, data = self.kiosk_post("/api/dj-access/allow", {"token": admin})
        self.assertEqual(status, 200)
        code = data["pairing"]["code"]
        status, data, headers = self.dj_post(
            "/dj/api/access/verify", {"code": code},
            cookie=request_cookie, return_headers=True)
        self.assertEqual(status, 200)
        session_token = self.set_cookie_from_headers(headers, kiosk.DJ_ACCESS_COOKIE)
        self.assertTrue(session_token)
        return session_token

    def dj_token(self):
        return self.pair_dj_client()

    def admin_token(self):
        response, status = kiosk.try_unlock("573924", "admin")
        self.assertEqual(status, 200)
        return response["token"]

    def test_dj_data_validation_and_atomic_write(self):
        path = kiosk.DJ_DATA_PATH
        loaded = kiosk.load_dj_data(path)
        self.assertEqual(loaded, {
            "version": 1, "active": False, "pending_stop": "",
            "playback": None, "playlists": [], "shows": [],
        })
        with open(path, encoding="utf-8") as data_file:
            self.assertEqual(json.load(data_file), loaded)
        kiosk._dj_write_file(loaded, path)
        self.assertEqual(os.listdir(self.config_directory.name).count("dj_data.json.tmp"), 0)

        invalid_values = [
            dict(loaded, version=2),
            dict(loaded, active="yes"),
            dict(loaded, pending_stop="not_generated"),
            dict(loaded, extra=True),
            dict(loaded, playlists=[{
                "id": "ABC", "name": "Mix", "tracks": [], "repeat": False}]),
            dict(loaded, playlists=[{
                "id": "abc", "name": "Mix", "tracks": ["a.mp3", "a.mp3"], "repeat": False}]),
            dict(loaded, shows=[{
                "id": "abc", "name": "Show",
                "steps": [{"sequence": "x.fseq", "repeats": 0}], "repeat": False}]),
            dict(loaded, playback={"kind": "audio"}),
        ]
        for value in invalid_values:
            with self.subTest(value=value), self.assertRaises(ValueError):
                kiosk.validate_dj_data(value)

    def test_generated_playlists_are_hidden_from_kiosk_selection(self):
        names = '["song_1", "__songkiosk_dj_abc123", "idle_show"]'
        with patch.object(kiosk, "fpp_request", return_value=names):
            self.assertEqual(kiosk.get_fpp_playlist_names(), ["song_1", "idle_show"])
            self.assertEqual(
                kiosk.get_fpp_playlist_names(include_generated=True),
                ["song_1", "__songkiosk_dj_abc123", "idle_show"])
            self.assertEqual(kiosk.fpp_playlist_names_raw(), [
                "song_1", "__songkiosk_dj_abc123", "idle_show"])

    def test_audio_filename_sanitization(self):
        self.assertEqual(
            kiosk.sanitize_audio_filename("C:\\Music\\My Song (Live)!.MP3"),
            "My Song (Live)_.mp3")
        self.assertEqual(kiosk.sanitize_audio_filename("../../Carol.flac"), "Carol.flac")
        for invalid in ("", "noext", "song.exe", "song.fseq", " .wav ",
                        "a" * 400 + ".mp3"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                kiosk.sanitize_audio_filename(invalid)

    def test_dj_token_scope_and_shared_pin_lockout(self):
        # The PIN no longer grants DJ access; devices pair from the kiosk.
        _, status = kiosk.try_unlock("573924", "dj")
        self.assertEqual(status, 400)

        for _ in range(kiosk.MAX_PIN_TRIES):
            _, status = kiosk.try_unlock("000000", "admin")
            self.assertIn(status, (403, 429))
        reply, status = kiosk.try_unlock("573924", "admin")
        self.assertEqual(status, 429)
        self.assertFalse(reply["ok"])

    def test_dj_sessions_expire_and_end_on_pin_change(self):
        for field, limit in (("last_seen", kiosk.DJ_SESSION_IDLE_SECONDS),
                             ("created_at", kiosk.DJ_SESSION_MAX_SECONDS)):
            token = self.dj_token()
            self.assertTrue(kiosk.dj_access_session_valid(token, "127.0.0.1"))
            kiosk.dj_access_state["sessions"][token][field] -= limit + 1
            self.assertFalse(kiosk.dj_access_session_valid(token, "127.0.0.1"))

        token = self.dj_token()
        kiosk.change_admin_pin("864209")
        self.assertFalse(kiosk.dj_access_session_valid(token, "127.0.0.1"))

    def test_sequence_list_normalizes_fseq_extension(self):
        with patch.object(
                kiosk, "fpp_request",
                return_value='["GreatestShow", "Carol.fseq", "folder/Bad.fseq"]'):
            self.assertEqual(
                kiosk.fpp_sequence_names(),
                ["Carol.fseq", "GreatestShow.fseq"])

    def test_audio_playlist_playback_skip_repeat_and_stop(self):
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3", "c.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "Mix", "tracks": ["a.mp3", "b.mp3", "c.mp3"], "repeat": True})
        self.assertEqual(kiosk.load_dj_data()["playlists"][0]["name"], "Mix")
        kiosk.enable_dj_mode()
        self.assertTrue(kiosk.dj_mode_active())
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3", "c.mp3"]), \
             patch.object(kiosk, "fpp_write_playlist") as write_playlist, \
             patch.object(kiosk, "start_fpp_playlist") as start_playlist, \
             patch.object(kiosk, "fpp_delete_playlist") as delete_playlist:
            message = kiosk.dj_play_audio({"id": saved["id"], "start_index": 1})
            self.assertIn("Mix", message)
            first_playlist = kiosk.dj_state["playback"]["fpp_playlist"]
            self.assertTrue(first_playlist.startswith(kiosk.DJ_PLAYLIST_PREFIX))
            self.assertEqual(write_playlist.call_args.args[0], first_playlist)
            entries = write_playlist.call_args.args[1]
            self.assertEqual([entry["mediaName"] for entry in entries],
                             ["b.mp3", "c.mp3", "a.mp3"])
            self.assertTrue(all(entry["type"] == "media" for entry in entries))
            start_playlist.assert_called_once_with(first_playlist, "repeat_playlist")
            self.assertEqual(kiosk.dj_state["playback"]["run_order"], [1, 2, 0])

            with kiosk.lock:
                kiosk.latest.update(
                    status="playing", playlist=first_playlist,
                    playlist_index=1, seconds_elapsed=12.5, seconds_remaining=30)
            public = kiosk.dj_public_state()
            self.assertEqual(public["playback"]["title"], "Mix")
            transport = public["transport"]
            self.assertTrue(transport["playing"])
            self.assertEqual(transport["current_index"], 2)
            self.assertTrue(transport["has_previous"])
            self.assertTrue(transport["has_next"])
            self.assertEqual(transport["seconds_elapsed"], 12.5)

            write_playlist.reset_mock()
            start_playlist.reset_mock()
            kiosk.dj_skip()
            second_playlist = kiosk.dj_state["playback"]["fpp_playlist"]
            self.assertNotEqual(second_playlist, first_playlist)
            self.assertEqual(
                [entry["mediaName"] for entry in write_playlist.call_args.args[1]],
                ["a.mp3", "b.mp3", "c.mp3"])
            delete_playlist.assert_called_once_with(first_playlist)
            self.assertEqual(kiosk.dj_state["playback"]["run_order"], [0, 1, 2])

            with kiosk.lock:
                kiosk.latest.update(
                    status="playing", playlist=second_playlist, playlist_index=0)
            kiosk.dj_skip(previous=True)
            third_playlist = kiosk.dj_state["playback"]["fpp_playlist"]
            self.assertEqual(
                [entry["mediaName"] for entry in write_playlist.call_args.args[1]],
                ["c.mp3", "a.mp3", "b.mp3"])
            self.assertEqual(kiosk.dj_state["playback"]["run_order"], [2, 0, 1])

            with patch.object(kiosk, "stop_fpp_playlist") as stop_playlist:
                message = kiosk.dj_stop_playback()
            self.assertEqual(message, "Playback stopped")
            stop_playlist.assert_called_once()
            self.assertIsNone(kiosk.dj_state["playback"])
            self.assertIsNone(kiosk.load_dj_data()["playback"])
            delete_playlist.assert_called_with(third_playlist)

    def test_audio_playlist_pause_and_resume_preserve_position(self):
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3", "c.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "Mix", "tracks": ["a.mp3", "b.mp3", "c.mp3"], "repeat": True})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3", "c.mp3"]), \
             patch.object(kiosk, "fpp_write_playlist"), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_delete_playlist"):
            kiosk.dj_play_audio({"id": saved["id"], "start_index": 1})
        playlist_name = kiosk.dj_state["playback"]["fpp_playlist"]
        with kiosk.lock:
            kiosk.latest.update(
                status="playing", playlist=playlist_name, playlist_index=1,
                seconds_elapsed=12, seconds_remaining=30)

        with patch.object(kiosk, "fpp_pause_playlist") as pause_playlist:
            self.assertEqual(kiosk.dj_pause_playback(), "Playback paused")
            pause_playlist.assert_called_once_with()
            with patch.object(kiosk, "fpp_delete_playlist") as delete_playlist, \
                 patch.object(kiosk, "start_fpp_playlist") as start_playlist, \
                 patch.object(kiosk, "fpp_write_playlist") as write_playlist:
                self.assertEqual(kiosk.dj_pause_playback(), "Playback already paused")
            pause_playlist.assert_called_once_with()
            delete_playlist.assert_not_called()
            start_playlist.assert_not_called()
            write_playlist.assert_not_called()

        transport = kiosk.dj_public_state()["transport"]
        self.assertFalse(transport["playing"])
        self.assertTrue(transport["paused"])
        self.assertEqual(transport["current_index"], 2)
        self.assertEqual(transport["seconds_elapsed"], 12)
        self.assertEqual(kiosk.dj_state["playback"]["fpp_playlist"], playlist_name)
        with self.assertRaises(kiosk.DJError) as caught:
            kiosk.dj_skip()
        self.assertEqual(caught.exception.status, 409)

        with patch.object(kiosk, "fpp_resume_playlist") as resume_playlist:
            self.assertEqual(kiosk.dj_resume_playback(), "Playback resumed")
            resume_playlist.assert_called_once_with()
            self.assertEqual(kiosk.dj_resume_playback(), "Playback is already playing")
            resume_playlist.assert_called_once_with()
        transport = kiosk.dj_public_state()["transport"]
        self.assertTrue(transport["playing"])
        self.assertFalse(transport["paused"])
        self.assertEqual(transport["current_index"], 2)
        self.assertEqual(kiosk.dj_state["playback"]["fpp_playlist"], playlist_name)

        with patch.object(kiosk, "fpp_pause_playlist", side_effect=OSError("offline")):
            with self.assertRaises(kiosk.DJError) as caught:
                kiosk.dj_pause_playback()
        self.assertEqual(caught.exception.status, 502)
        transport = kiosk.dj_public_state()["transport"]
        self.assertTrue(transport["playing"])
        self.assertFalse(transport["paused"])

        with patch.object(kiosk, "fpp_pause_playlist"):
            kiosk.dj_pause_playback()
        with patch.object(kiosk, "stop_fpp_playlist") as stop_playlist, \
             patch.object(kiosk, "fpp_delete_playlist") as delete_playlist:
            self.assertEqual(kiosk.dj_stop_playback(), "Playback stopped")
        stop_playlist.assert_called_once_with()
        delete_playlist.assert_called_once_with(playlist_name)
        self.assertIsNone(kiosk.dj_state["playback"])
        self.assertFalse(kiosk.dj_public_state()["transport"]["paused"])

    def test_fpp_pause_and_resume_commands(self):
        with patch.object(kiosk, "fpp_request", return_value="") as request:
            kiosk.fpp_pause_playlist()
            kiosk.fpp_resume_playlist()
        self.assertEqual(
            [call.args[0] for call in request.call_args_list],
            ["/api/command/Pause%20Playlist", "/api/command/Resume%20Playlist"])

    def test_background_audio_pause_freezes_timing_and_skips_advance(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "Mix", "tracks": ["a.mp3", "b.mp3"], "repeat": True})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media") as play_media:
            kiosk.dj_play_audio({"id": saved["id"]})
        play_media.reset_mock()
        with kiosk.dj_lock:
            kiosk.dj_runtime["background"].update(
                duration=10.0, started_at=time.monotonic() - 6.0)
        with patch.object(kiosk, "fpp_pause_playlist") as pause_playlist:
            kiosk.dj_pause_playback()
        pause_playlist.assert_called_once_with()
        background = kiosk.dj_runtime["background"]
        self.assertIn("paused_at", background)
        self.assertGreaterEqual(background["elapsed"], 5.0)
        self.assertLessEqual(background["elapsed"], 8.0)
        frozen_elapsed = background["elapsed"]
        frozen_paused_at = background["paused_at"]

        class StopWorker(Exception):
            pass

        paused_status = json.dumps({
            "status_name": "paused",
            "current_playlist": {"playlist": "idle_show", "index": 0},
            "volume": 50,
        })
        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=paused_status), \
             patch.object(kiosk, "fpp_media_duration") as duration, \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_play_background_media") as play_media, \
             patch.object(kiosk, "start_idle_playlist") as start_idle, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        duration.assert_not_called()
        stop_media.assert_not_called()
        play_media.assert_not_called()
        start_idle.assert_not_called()
        background = kiosk.dj_runtime["background"]
        self.assertEqual(background["elapsed"], frozen_elapsed)
        self.assertEqual(background["paused_at"], frozen_paused_at)
        self.assertEqual(kiosk.dj_state["playback"]["title"], "Mix")
        transport = kiosk.dj_public_state()["transport"]
        self.assertTrue(transport["paused"])
        self.assertFalse(transport["playing"])
        self.assertEqual(transport["current_index"], 0)

        with kiosk.dj_lock:
            kiosk.dj_runtime["background"]["paused_at"] = time.monotonic() - 30.0
        with patch.object(kiosk, "fpp_resume_playlist") as resume_playlist, \
             patch.object(kiosk, "fpp_play_background_media") as play_media, \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media:
            self.assertEqual(kiosk.dj_resume_playback(), "Playback resumed")
        resume_playlist.assert_called_once_with()
        play_media.assert_not_called()
        stop_media.assert_not_called()
        background = kiosk.dj_runtime["background"]
        self.assertNotIn("paused_at", background)
        self.assertAlmostEqual(time.monotonic() - background["started_at"],
                               frozen_elapsed, delta=1.5)
        transport = kiosk.dj_public_state()["transport"]
        self.assertTrue(transport["playing"])
        self.assertFalse(transport["paused"])

    def test_stop_and_exit_paused_background_audio_resume_idle_lights(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "One", "tracks": ["a.mp3"], "repeat": False})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media"):
            kiosk.dj_play_audio({"id": saved["id"]})
        with patch.object(kiosk, "fpp_pause_playlist"):
            kiosk.dj_pause_playback()
        with patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_resume_playlist") as resume_playlist:
            self.assertEqual(kiosk.dj_stop_playback(), "Playback stopped")
        stop_media.assert_called_once_with()
        resume_playlist.assert_called_once_with()
        self.assertIsNone(kiosk.dj_state["playback"])
        self.assertEqual(kiosk.latest["status"], "playing")
        self.assertEqual(kiosk.latest["playlist"], "idle_show")

        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media"):
            kiosk.dj_play_audio({"id": saved["id"]})
        with patch.object(kiosk, "fpp_pause_playlist"):
            kiosk.dj_pause_playback()
        with patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_resume_playlist") as resume_playlist:
            result = kiosk.disable_dj_mode(False)
        self.assertIsNone(result["warning"])
        stop_media.assert_called_once_with()
        resume_playlist.assert_called_once_with()
        self.assertFalse(kiosk.dj_state["active"])

    def test_non_repeat_audio_playlist_stops_at_end(self):
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "Once", "tracks": ["a.mp3", "b.mp3"], "repeat": False})
            with self.assertRaises(kiosk.DJError) as caught:
                kiosk.dj_save_playlist({
                    "name": "Bad", "tracks": ["missing.mp3"], "repeat": False})
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("missing.mp3", str(caught.exception))
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3", "b.mp3"]), \
             patch.object(kiosk, "fpp_write_playlist"), \
             patch.object(kiosk, "start_fpp_playlist") as start_playlist, \
             patch.object(kiosk, "fpp_delete_playlist"):
            kiosk.dj_play_audio({"id": saved["id"], "start_index": 1})
            self.assertEqual(kiosk.dj_state["playback"]["run_order"], [1])
            self.assertIn(kiosk.dj_state["playback"]["fpp_playlist"],
                          start_playlist.call_args.args[0])
            self.assertEqual(start_playlist.call_args.args[1], "normal")
            with kiosk.lock:
                kiosk.latest.update(
                    status="playing", playlist=kiosk.dj_state["playback"]["fpp_playlist"],
                    playlist_index=0)
            transport = kiosk.dj_public_state()["transport"]
            self.assertFalse(transport["has_previous"])
            self.assertFalse(transport["has_next"])
            with self.assertRaises(kiosk.DJError) as caught:
                kiosk.dj_skip()
            self.assertEqual(caught.exception.status, 409)

    def test_show_and_sequence_playback(self):
        with patch.object(kiosk, "fpp_sequence_names",
                          return_value=["Carol.fseq", "Jingle.fseq", "Snow.fseq"]):
            saved = kiosk.dj_save_show({
                "name": "Show",
                "steps": [
                    {"sequence": "Carol.fseq", "repeats": 2},
                    {"sequence": "Jingle.fseq", "repeats": 1},
                ],
                "repeat": False,
            })
            self.assertEqual(kiosk.load_dj_data()["shows"][0]["name"], "Show")
            with self.assertRaises(kiosk.DJError) as caught:
                kiosk.dj_save_show({
                    "name": "Broken",
                    "steps": [{"sequence": "Missing.fseq", "repeats": 1}],
                    "repeat": False,
                })
            self.assertEqual(caught.exception.status, 400)
            kiosk.enable_dj_mode()
            with patch.object(kiosk, "dj_resolve_sequence_audio", return_value={}), \
                 patch.object(kiosk, "fpp_write_playlist") as write_playlist, \
                 patch.object(kiosk, "start_fpp_playlist") as start_playlist, \
                 patch.object(kiosk, "fpp_delete_playlist") as delete_playlist:
                kiosk.dj_play_show({"id": saved["id"]})
                first_playlist = kiosk.dj_state["playback"]["fpp_playlist"]
                entries = write_playlist.call_args.args[1]
                self.assertEqual(
                    [entry["sequenceName"] for entry in entries],
                    ["Carol.fseq", "Carol.fseq", "Jingle.fseq"])
                self.assertTrue(all(entry["type"] == "sequence" for entry in entries))
                start_playlist.assert_called_once_with(first_playlist, "normal")
                self.assertEqual(kiosk.dj_state["playback"]["kind"], "show")
                self.assertEqual(kiosk.dj_state["playback"]["title"], "Show")

                write_playlist.reset_mock()
                kiosk.dj_play_sequence({"sequence": "Snow.fseq"})
                second_playlist = kiosk.dj_state["playback"]["fpp_playlist"]
                self.assertEqual(
                    [entry["sequenceName"] for entry in write_playlist.call_args.args[1]],
                    ["Snow.fseq"])
                self.assertEqual(kiosk.dj_state["playback"]["kind"], "sequence")
                self.assertEqual(kiosk.dj_state["playback"]["title"], "Snow")
                self.assertEqual(
                    [entry["sequenceName"] for entry in write_playlist.call_args.args[1]],
                    ["Snow.fseq"])
                delete_playlist.assert_called_with(first_playlist)
                self.assertNotEqual(second_playlist, first_playlist)

    def test_sequence_audio_matching_prefers_embedded_media_and_mp3(self):
        audio = ["Carol.flac", "Carol.mp3", "Carol_of_the_Bells.mp3", "Jingle.mp3"]
        self.assertEqual(
            kiosk._dj_sequence_media_name("Carol.fseq", "", audio), "Carol.mp3")
        self.assertEqual(
            kiosk._dj_sequence_media_name(
                "Carol.fseq", "C:\\Music\\Carol_of_the_Bells!.mp3", audio),
            "Carol_of_the_Bells.mp3")
        self.assertEqual(
            kiosk._dj_sequence_media_name(
                "Carol.fseq", "C:\\Music\\Jingle.mp3", audio),
            "Jingle.mp3")
        self.assertIsNone(
            kiosk._dj_sequence_media_name(
                "Snow.fseq", "C:\\Music\\Missing.mp3", audio))

    def test_dj_resolve_sequence_audio_uses_meta_and_name_fallback(self):
        meta_calls = []

        def fake_fpp_request(path):
            meta_calls.append(path)
            if path == "/api/sequence/Carol.fseq/meta":
                return json.dumps({
                    "variableHeaders": {"mf": "C:\\Music\\Carol_of_the_Bells.mp3"}})
            if path == "/api/sequence/Jingle.fseq/meta":
                return json.dumps({"Name": "Jingle.fseq"})
            if path == "/api/sequence/Snow.fseq/meta":
                raise OSError("meta unavailable")
            if path == "/api/sequence/NoAudio.fseq/meta":
                return json.dumps({})
            raise AssertionError("Unexpected path " + path)

        with patch.object(
                kiosk, "fpp_audio_names",
                return_value=["Carol_of_the_Bells.mp3", "Jingle.mp3", "Snow.wav"]), \
             patch.object(kiosk, "fpp_request", side_effect=fake_fpp_request):
            linked = kiosk.dj_resolve_sequence_audio([
                "Carol.fseq", "Jingle.fseq", "Snow.fseq", "Carol.fseq",
                "NoAudio.fseq"])
        self.assertEqual(linked, {
            "Carol.fseq": "Carol_of_the_Bells.mp3",
            "Jingle.fseq": "Jingle.mp3",
            "Snow.fseq": "Snow.wav",
            "NoAudio.fseq": None,
        })
        self.assertEqual(meta_calls, [
            "/api/sequence/Carol.fseq/meta",
            "/api/sequence/Jingle.fseq/meta",
            "/api/sequence/Snow.fseq/meta",
            "/api/sequence/NoAudio.fseq/meta",
        ])

    def test_show_and_sequence_play_linked_audio(self):
        with patch.object(kiosk, "fpp_sequence_names",
                          return_value=["Carol.fseq", "Jingle.fseq", "Snow.fseq"]):
            saved = kiosk.dj_save_show({
                "name": "Audio Show",
                "steps": [
                    {"sequence": "Carol.fseq", "repeats": 2},
                    {"sequence": "Jingle.fseq", "repeats": 1},
                    {"sequence": "Snow.fseq", "repeats": 1},
                ],
                "repeat": False,
            })
        kiosk.enable_dj_mode()
        linked = {"Carol.fseq": "Carol.mp3", "Jingle.fseq": None,
                  "Snow.fseq": "Snow.wav"}
        with patch.object(kiosk, "fpp_sequence_names",
                          return_value=["Carol.fseq", "Jingle.fseq", "Snow.fseq"]), \
             patch.object(kiosk, "dj_resolve_sequence_audio", return_value=linked), \
             patch.object(kiosk, "fpp_write_playlist") as write_playlist, \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_delete_playlist"):
            kiosk.dj_play_show({"id": saved["id"]})
            entries = write_playlist.call_args.args[1]
            self.assertEqual([entry["type"] for entry in entries],
                             ["both", "both", "sequence", "both"])
            self.assertEqual([entry["sequenceName"] for entry in entries],
                             ["Carol.fseq", "Carol.fseq", "Jingle.fseq", "Snow.fseq"])
            self.assertEqual([entry.get("mediaName") for entry in entries],
                             ["Carol.mp3", "Carol.mp3", None, "Snow.wav"])
            self.assertNotIn("mediaName", entries[2])
            playback_entries = kiosk.dj_state["playback"]["entries"]
            self.assertEqual(playback_entries[0]["media"], "Carol.mp3")
            self.assertNotIn("media", playback_entries[2])
            self.assertEqual(playback_entries[3]["media"], "Snow.wav")

            write_playlist.reset_mock()
            kiosk.dj_play_sequence({"sequence": "Snow.fseq"})
            seq_entry = write_playlist.call_args.args[1][0]
            self.assertEqual(seq_entry["type"], "both")
            self.assertEqual(seq_entry["sequenceName"], "Snow.fseq")
            self.assertEqual(seq_entry["mediaName"], "Snow.wav")
            self.assertEqual(
                kiosk.dj_state["playback"]["entries"][0]["media"], "Snow.wav")

    def test_saved_playback_entry_media_validation(self):
        loaded = kiosk.validate_dj_data(kiosk.default_dj_state())
        valid_playback = {
            "kind": "sequence", "source_id": None, "title": "Carol",
            "fpp_playlist": "__songkiosk_dj_abc123",
            "entries": [{"type": "sequence", "name": "Carol.fseq",
                         "label": "Carol", "media": "Carol.mp3"}],
            "run_order": [0], "repeat": False,
        }
        cleaned = kiosk.validate_dj_data(
            dict(loaded, playback=valid_playback))
        self.assertEqual(
            cleaned["playback"]["entries"][0]["media"], "Carol.mp3")
        for entries in (
            [{"type": "sequence", "name": "Carol.fseq", "label": "Carol",
              "media": "../Carol.mp3"}],
            [{"type": "media", "name": "Carol.mp3", "label": "Carol",
              "media": "Carol.mp3"}],
        ):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                kiosk.validate_dj_data(dict(loaded, playback=dict(
                    valid_playback, entries=entries)))

    def test_worker_is_suppressed_while_dj_mode_is_active(self):
        kiosk.enable_dj_mode()
        with kiosk.lock:
            kiosk.queue.append({"playlist": "song_1", "mode": "normal"})

        class StopWorker(Exception):
            pass

        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=json.dumps({
                 "status_name": "idle", "current_playlist": {}, "volume": 50})), \
             patch.object(kiosk, "start_next_queued_playlist") as start_queue, \
             patch.object(kiosk, "start_idle_playlist") as start_idle, \
             patch.object(kiosk, "stop_fpp_playlist") as stop_playlist, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        start_queue.assert_not_called()
        start_idle.assert_not_called()
        stop_playlist.assert_not_called()

    def test_enable_and_exit_keep_idle_lights_playing(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with kiosk.lock:
            kiosk.latest.update(status="playing", playlist="idle_show")
        with patch.object(kiosk, "stop_fpp_playlist") as stop_playlist:
            result = kiosk.enable_dj_mode()
            self.assertIsNone(result["warning"])
            self.assertTrue(kiosk.dj_mode_active())
            stop_playlist.assert_not_called()
            kiosk.disable_dj_mode(False)
            self.assertFalse(kiosk.dj_mode_active())
            stop_playlist.assert_not_called()

    def test_enable_dj_mode_still_stops_guest_song(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with kiosk.lock:
            kiosk.latest.update(status="playing", playlist="song_1")
        with patch.object(kiosk, "stop_fpp_playlist") as stop_playlist:
            result = kiosk.enable_dj_mode()
        self.assertIsNone(result["warning"])
        stop_playlist.assert_called_once()
        self.assertEqual(kiosk.latest["status"], "idle")
        self.assertIsNone(kiosk.latest["playlist"])

    def test_worker_starts_idle_lights_while_dj_mode_is_active(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        kiosk.enable_dj_mode()
        with kiosk.lock:
            kiosk.queue.append({"playlist": "song_1", "mode": "normal"})

        class StopWorker(Exception):
            pass

        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=json.dumps({
                 "status_name": "idle", "current_playlist": {}, "volume": 50})), \
             patch.object(kiosk, "start_next_queued_playlist") as start_queue, \
             patch.object(kiosk, "start_idle_playlist", return_value=(True, True)) as start_idle, \
             patch.object(kiosk, "stop_fpp_playlist") as stop_playlist, \
             patch.object(kiosk.time, "sleep", side_effect=[None, None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        start_queue.assert_not_called()
        start_idle.assert_called_once()
        stop_playlist.assert_not_called()

    def test_worker_leaves_idle_lights_alone_during_dj_playback(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_sequence_names", return_value=["Carol.fseq"]):
            kiosk.enable_dj_mode()
            with patch.object(kiosk, "dj_resolve_sequence_audio", return_value={}), \
                 patch.object(kiosk, "fpp_write_playlist"), \
                 patch.object(kiosk, "start_fpp_playlist"), \
                 patch.object(kiosk, "fpp_delete_playlist"):
                kiosk.dj_play_sequence({"sequence": "Carol.fseq"})
        generated = kiosk.dj_state["playback"]["fpp_playlist"]
        with kiosk.lock:
            kiosk.latest.update(status="playing", playlist=generated)

        class StopWorker(Exception):
            pass

        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=json.dumps({
                 "status_name": "playing",
                 "current_playlist": {"playlist": generated, "index": 0},
                 "volume": 50,
             })), \
             patch.object(kiosk, "start_idle_playlist") as start_idle, \
             patch.object(kiosk, "stop_fpp_playlist") as stop_playlist, \
             patch.object(kiosk, "fpp_delete_playlist") as delete_playlist, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        start_idle.assert_not_called()
        stop_playlist.assert_not_called()
        delete_playlist.assert_not_called()
        self.assertEqual(kiosk.dj_state["playback"]["fpp_playlist"], generated)

    def test_worker_restores_idle_lights_after_dj_sequence_ends(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_sequence_names", return_value=["Carol.fseq"]):
            kiosk.enable_dj_mode()
            with patch.object(kiosk, "dj_resolve_sequence_audio", return_value={}), \
                 patch.object(kiosk, "fpp_write_playlist"), \
                 patch.object(kiosk, "start_fpp_playlist"), \
                 patch.object(kiosk, "fpp_delete_playlist"):
                kiosk.dj_play_sequence({"sequence": "Carol.fseq"})
        generated = kiosk.dj_state["playback"]["fpp_playlist"]
        with kiosk.dj_lock:
            kiosk.dj_runtime["playback_started_at"] = time.monotonic() - 10

        class StopWorker(Exception):
            pass

        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=json.dumps({
                 "status_name": "idle", "current_playlist": {}, "volume": 50})), \
             patch.object(kiosk, "start_next_queued_playlist") as start_queue, \
             patch.object(kiosk, "start_idle_playlist", return_value=(True, True)) as start_idle, \
             patch.object(kiosk, "fpp_delete_playlist") as delete_playlist, \
             patch.object(kiosk.time, "sleep",
                          side_effect=[None, None, None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        delete_playlist.assert_called_once_with(generated)
        start_idle.assert_called_once()
        start_queue.assert_not_called()
        self.assertIsNone(kiosk.dj_state["playback"])
        self.assertIsNone(kiosk.load_dj_data()["playback"])

    def test_dj_playback_stops_idle_lights_before_starting_sequence(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with kiosk.lock:
            kiosk.latest.update(status="playing", playlist="idle_show")
        kiosk.enable_dj_mode()
        order = []
        with patch.object(kiosk, "fpp_sequence_names", return_value=["Carol.fseq"]), \
             patch.object(kiosk, "dj_resolve_sequence_audio", return_value={}), \
             patch.object(kiosk, "fpp_write_playlist"), \
             patch.object(kiosk, "stop_fpp_playlist",
                          side_effect=lambda: order.append("stop")), \
             patch.object(kiosk, "start_fpp_playlist",
                          side_effect=lambda *args: order.append("start")), \
             patch.object(kiosk, "fpp_delete_playlist"):
            message = kiosk.dj_play_sequence({"sequence": "Carol.fseq"})
        self.assertIn("Carol", message)
        self.assertEqual(order, ["stop", "start"])
        self.assertEqual(kiosk.dj_state["playback"]["kind"], "sequence")

    def test_exit_stop_failure_leaves_pending_stop_for_worker(self):
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "One", "tracks": ["a.mp3"], "repeat": False})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]), \
             patch.object(kiosk, "fpp_write_playlist"), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_delete_playlist"):
            kiosk.dj_play_audio({"id": saved["id"]})
        generated = kiosk.dj_state["playback"]["fpp_playlist"]
        with patch.object(kiosk, "stop_fpp_playlist", side_effect=OSError("offline")):
            result = kiosk.disable_dj_mode(False)
        self.assertIn("could not be stopped", result["warning"])
        self.assertFalse(kiosk.dj_state["active"])
        self.assertIsNone(kiosk.dj_state["playback"])
        self.assertEqual(kiosk.dj_state["pending_stop"], generated)
        self.assertEqual(kiosk.load_dj_data()["pending_stop"], generated)

        class StopWorker(Exception):
            pass

        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=json.dumps({
                 "status_name": "playing",
                 "current_playlist": {"playlist": generated, "index": 0},
                 "volume": 50,
             })), \
             patch.object(kiosk, "stop_fpp_playlist") as stop_playlist, \
             patch.object(kiosk, "fpp_delete_playlist") as delete_playlist, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        stop_playlist.assert_called_once()
        delete_playlist.assert_called_once_with(generated)
        self.assertEqual(kiosk.dj_state["pending_stop"], "")
        self.assertEqual(kiosk.load_dj_data()["pending_stop"], "")

    def test_audio_with_idle_lights_plays_background_media(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3", "c.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "Mix", "tracks": ["a.mp3", "b.mp3", "c.mp3"], "repeat": True})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3", "c.mp3"]), \
             patch.object(kiosk, "fpp_write_playlist") as write_playlist, \
             patch.object(kiosk, "start_fpp_playlist") as start_playlist, \
             patch.object(kiosk, "stop_fpp_playlist") as stop_playlist, \
             patch.object(kiosk, "fpp_delete_playlist") as delete_playlist, \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_play_background_media") as play_media:
            message = kiosk.dj_play_audio({"id": saved["id"], "start_index": 1})
            self.assertIn("Mix", message)
            write_playlist.assert_not_called()
            stop_playlist.assert_not_called()
            delete_playlist.assert_not_called()
            start_playlist.assert_called_once_with("idle_show", "repeat_playlist")
            stop_media.assert_called_once()
            play_media.assert_called_once_with("b.mp3")
            playback = kiosk.dj_state["playback"]
            self.assertTrue(playback["fpp_playlist"].startswith(kiosk.DJ_BACKGROUND_PREFIX))
            self.assertEqual(playback["run_order"], [1, 2, 0])
            self.assertEqual(kiosk.latest["playlist"], "idle_show")
            self.assertEqual(kiosk.latest["status"], "playing")
            transport = kiosk.dj_public_state()["transport"]
            self.assertTrue(transport["playing"])
            self.assertEqual(transport["current_index"], 1)
            self.assertTrue(transport["has_previous"])
            self.assertTrue(transport["has_next"])

            play_media.reset_mock()
            stop_media.reset_mock()
            kiosk.dj_skip()
            play_media.assert_called_once_with("c.mp3")
            stop_playlist.assert_not_called()
            self.assertEqual(kiosk.dj_public_state()["transport"]["current_index"], 2)

            play_media.reset_mock()
            kiosk.dj_skip(previous=True)
            play_media.assert_called_once_with("b.mp3")
            self.assertEqual(kiosk.dj_public_state()["transport"]["current_index"], 1)

            stop_media.reset_mock()
            message = kiosk.dj_stop_playback()
            self.assertEqual(message, "Playback stopped")
            stop_media.assert_called_once()
            stop_playlist.assert_not_called()
            self.assertIsNone(kiosk.dj_state["playback"])
            self.assertEqual(kiosk.latest["playlist"], "idle_show")

    def test_audio_background_worker_advances_repeats_and_ends(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "Once", "tracks": ["a.mp3", "b.mp3"], "repeat": False})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media") as play_media:
            kiosk.dj_play_audio({"id": saved["id"]})
        self.assertEqual(play_media.call_args.args[0], "a.mp3")
        with kiosk.dj_lock:
            kiosk.dj_runtime["background"]["duration"] = 10.0
            kiosk.dj_runtime["background"]["started_at"] = time.monotonic() - 11.0

        class StopWorker(Exception):
            pass

        status_json = json.dumps({
            "status_name": "playing",
            "current_playlist": {"playlist": "idle_show", "index": 0},
            "volume": 50,
        })
        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=status_json), \
             patch.object(kiosk, "fpp_media_duration") as duration, \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_play_background_media") as play_media, \
             patch.object(kiosk, "start_idle_playlist") as start_idle, \
             patch.object(kiosk, "stop_fpp_playlist") as stop_playlist, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        duration.assert_not_called()
        start_idle.assert_not_called()
        stop_playlist.assert_not_called()
        stop_media.assert_called_once()
        play_media.assert_called_once_with("b.mp3")
        self.assertEqual(kiosk.dj_state["playback"]["title"], "Once")
        background = kiosk.dj_runtime["background"]
        self.assertEqual(background["position"], 1)
        self.assertEqual(background["media"], "b.mp3")

        with kiosk.dj_lock:
            kiosk.dj_runtime["background"]["duration"] = 10.0
            kiosk.dj_runtime["background"]["started_at"] = time.monotonic() - 11.0
        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=status_json), \
             patch.object(kiosk, "fpp_media_duration") as duration, \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_play_background_media") as play_media, \
             patch.object(kiosk, "start_idle_playlist") as start_idle, \
             patch.object(kiosk, "stop_fpp_playlist") as stop_playlist, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        duration.assert_not_called()
        start_idle.assert_not_called()
        stop_playlist.assert_not_called()
        stop_media.assert_called_once()
        play_media.assert_not_called()
        self.assertIsNone(kiosk.dj_state["playback"])
        self.assertIsNone(kiosk.load_dj_data()["playback"])
        self.assertIsNone(kiosk.dj_runtime["background"])

    def test_audio_background_worker_uses_duration_api_fallback(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "One", "tracks": ["a.mp3"], "repeat": True})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media"):
            kiosk.dj_play_audio({"id": saved["id"]})
        with kiosk.dj_lock:
            kiosk.dj_runtime["background"]["started_at"] = time.monotonic() - 5.0

        class StopWorker(Exception):
            pass

        status_json = json.dumps({
            "status_name": "playing",
            "current_playlist": {"playlist": "idle_show", "index": 0},
            "volume": 50,
        })
        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=status_json), \
             patch.object(kiosk, "fpp_media_duration", return_value=20.0) as duration, \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_play_background_media") as play_media, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        duration.assert_called_once_with("a.mp3")
        stop_media.assert_not_called()
        play_media.assert_not_called()
        background = kiosk.dj_runtime["background"]
        self.assertEqual(background["duration"], 20.0)
        self.assertGreaterEqual(background["elapsed"], 4.0)
        self.assertLessEqual(background["elapsed"], 10.0)
        self.assertLessEqual(background["remaining"], 16.0)
        self.assertEqual(kiosk.dj_state["playback"]["title"], "One")

    def test_audio_background_worker_uses_stream_slots_when_available(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "Mix", "tracks": ["a.mp3", "b.mp3"], "repeat": True})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names",
                          return_value=["a.mp3", "b.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media"):
            kiosk.dj_play_audio({"id": saved["id"]})

        class StopWorker(Exception):
            pass

        playing_status = json.dumps({
            "status_name": "playing",
            "current_playlist": {"playlist": "idle_show", "index": 0},
            "volume": 50,
            "streamSlots": [{
                "slot": 1, "status": "playing", "mediaFilename": "a.mp3",
                "secondsElapsed": 5, "secondsRemaining": 7, "secondsTotal": 12,
                "isBackground": False,
            }],
        })
        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=playing_status), \
             patch.object(kiosk, "fpp_media_duration") as duration, \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_play_background_media") as play_media, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        duration.assert_not_called()
        stop_media.assert_not_called()
        play_media.assert_not_called()
        background = kiosk.dj_runtime["background"]
        self.assertEqual(background["elapsed"], 5.0)
        self.assertEqual(background["remaining"], 7.0)
        transport = kiosk.dj_public_state()["transport"]
        self.assertEqual(transport["seconds_elapsed"], 5.0)
        self.assertEqual(transport["seconds_remaining"], 7.0)

        idle_status = json.dumps({
            "status_name": "playing",
            "current_playlist": {"playlist": "idle_show", "index": 0},
            "volume": 50,
            "streamSlots": [{
                "slot": 1, "status": "idle", "mediaFilename": "",
                "isBackground": False,
            }],
        })
        with kiosk.dj_lock:
            kiosk.dj_runtime["background"]["started_at"] = time.monotonic() - 10.0
        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=idle_status), \
             patch.object(kiosk, "fpp_media_duration", return_value=12.0), \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_play_background_media") as play_media, \
             patch.object(kiosk.time, "sleep",
                          side_effect=[None, None, None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        stop_media.assert_called_once()
        play_media.assert_called_once_with("b.mp3")
        self.assertEqual(kiosk.dj_runtime["background"]["position"], 1)
        self.assertEqual(kiosk.dj_runtime["background"]["media"], "b.mp3")

    def test_audio_background_worker_keeps_long_track_until_full_duration(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names", return_value=["long.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "Long", "tracks": ["long.mp3"], "repeat": False})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names", return_value=["long.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media"):
            kiosk.dj_play_audio({"id": saved["id"]})

        class StopWorker(Exception):
            pass

        def status_json(elapsed, remaining):
            return json.dumps({
                "status_name": "playing",
                "current_playlist": {"playlist": "idle_show", "index": 0},
                "volume": 50,
                "streamSlots": [{
                    "slot": 1, "status": "playing",
                    "mediaFilename": "long.mp3",
                    "secondsElapsed": elapsed, "secondsRemaining": remaining,
                    "minutesTotal": 3, "secondsTotal": 40,
                    "isBackground": False,
                }],
            })

        snapshots = []

        def worker_status(path):
            background = kiosk.dj_runtime.get("background") or {}
            snapshots.append((
                background.get("duration"), background.get("elapsed"),
                kiosk.dj_state["playback"] is not None))
            if len(snapshots) == 1:
                return status_json(41, 179)
            return status_json(221, 0)

        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", side_effect=worker_status), \
             patch.object(kiosk, "fpp_media_duration") as duration, \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_play_background_media") as play_media, \
             patch.object(kiosk, "start_idle_playlist") as start_idle, \
             patch.object(kiosk.time, "sleep",
                          side_effect=[None, None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        self.assertEqual(snapshots[1], (220.0, 41.0, True))
        duration.assert_not_called()
        start_idle.assert_not_called()
        play_media.assert_not_called()
        stop_media.assert_called_once()
        self.assertIsNone(kiosk.dj_state["playback"])
        self.assertIsNone(kiosk.dj_runtime["background"])

    def test_audio_background_worker_uses_minutes_and_seconds_total(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names", return_value=["long.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "Long", "tracks": ["long.mp3"], "repeat": False})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names", return_value=["long.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media"):
            kiosk.dj_play_audio({"id": saved["id"]})
        with kiosk.dj_lock:
            kiosk.dj_runtime["background"]["started_at"] = time.monotonic() - 41.0

        class StopWorker(Exception):
            pass

        status_json = json.dumps({
            "status_name": "playing",
            "current_playlist": {"playlist": "idle_show", "index": 0},
            "volume": 50,
            "streamSlots": [{
                "slot": 1, "status": "playing", "mediaFilename": "long.mp3",
                "minutesTotal": 3, "secondsTotal": 40,
                "isBackground": False,
            }],
        })
        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=status_json), \
             patch.object(kiosk, "fpp_media_duration") as duration, \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_play_background_media") as play_media, \
             patch.object(kiosk, "start_idle_playlist") as start_idle, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        duration.assert_not_called()
        start_idle.assert_not_called()
        stop_media.assert_not_called()
        play_media.assert_not_called()
        background = kiosk.dj_runtime["background"]
        self.assertEqual(background["duration"], 220.0)
        self.assertGreater(background["elapsed"], 40.0)
        self.assertLess(background["remaining"], 180.0)
        self.assertEqual(kiosk.dj_state["playback"]["title"], "Long")

    def test_audio_background_worker_seconds_total_alone_uses_duration_api(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names", return_value=["long.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "Long", "tracks": ["long.mp3"], "repeat": False})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names", return_value=["long.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media"):
            kiosk.dj_play_audio({"id": saved["id"]})

        class StopWorker(Exception):
            pass

        status_json = json.dumps({
            "status_name": "playing",
            "current_playlist": {"playlist": "idle_show", "index": 0},
            "volume": 50,
            "streamSlots": [{
                "slot": 1, "status": "playing", "mediaFilename": "long.mp3",
                "secondsTotal": 40, "isBackground": False,
            }],
        })
        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=status_json), \
             patch.object(kiosk, "fpp_media_duration", return_value=220.0) as duration, \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "fpp_play_background_media") as play_media, \
             patch.object(kiosk, "start_idle_playlist") as start_idle, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        duration.assert_called_once_with("long.mp3")
        start_idle.assert_not_called()
        stop_media.assert_not_called()
        play_media.assert_not_called()
        self.assertEqual(kiosk.dj_runtime["background"]["duration"], 220.0)
        self.assertEqual(kiosk.dj_state["playback"]["title"], "Long")

    def test_exit_dj_mode_stops_background_audio_and_keeps_idle_lights(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "One", "tracks": ["a.mp3"], "repeat": False})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media"):
            kiosk.dj_play_audio({"id": saved["id"]})
        with kiosk.lock:
            kiosk.latest.update(status="playing", playlist="idle_show")
        with patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "stop_fpp_playlist") as stop_playlist:
            result = kiosk.disable_dj_mode(False)
        self.assertIsNone(result["warning"])
        stop_media.assert_called_once()
        stop_playlist.assert_not_called()
        self.assertFalse(kiosk.dj_mode_active())
        self.assertIsNone(kiosk.dj_state["playback"])
        self.assertEqual(kiosk.dj_state["pending_stop"], "")
        self.assertEqual(kiosk.latest["status"], "playing")
        self.assertEqual(kiosk.latest["playlist"], "idle_show")

    def test_exit_background_stop_failure_is_retried_by_worker(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "One", "tracks": ["a.mp3"], "repeat": False})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist"), \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media"):
            kiosk.dj_play_audio({"id": saved["id"]})
        token = kiosk.dj_state["playback"]["fpp_playlist"]
        with patch.object(kiosk, "fpp_stop_background_media",
                          side_effect=OSError("offline")):
            result = kiosk.disable_dj_mode(False)
        self.assertIn("could not be stopped", result["warning"])
        self.assertFalse(kiosk.dj_state["active"])
        self.assertEqual(kiosk.dj_state["pending_stop"], token)

        class StopWorker(Exception):
            pass

        with patch.object(kiosk, "dj_cleanup_stale_playlists"), \
             patch.object(kiosk, "fpp_request", return_value=json.dumps({
                 "status_name": "playing",
                 "current_playlist": {"playlist": "idle_show", "index": 0},
                 "volume": 50,
             })), \
             patch.object(kiosk, "fpp_stop_background_media") as stop_media, \
             patch.object(kiosk, "stop_fpp_playlist") as stop_playlist, \
             patch.object(kiosk, "fpp_delete_playlist") as delete_playlist, \
             patch.object(kiosk.time, "sleep", side_effect=[None, StopWorker()]):
            with self.assertRaises(StopWorker):
                kiosk.worker()
        stop_media.assert_called_once()
        stop_playlist.assert_not_called()
        delete_playlist.assert_not_called()
        self.assertEqual(kiosk.dj_state["pending_stop"], "")
        self.assertEqual(kiosk.load_dj_data()["pending_stop"], "")

    def test_audio_background_falls_back_to_generated_playlist(self):
        kiosk.apply_lights_config({"idle_playlist": "idle_show"})
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]):
            saved = kiosk.dj_save_playlist({
                "name": "One", "tracks": ["a.mp3"], "repeat": False})
        kiosk.enable_dj_mode()
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]), \
             patch.object(kiosk, "start_fpp_playlist",
                          side_effect=[OSError("idle rejected"), None]) as start_playlist, \
             patch.object(kiosk, "fpp_write_playlist") as write_playlist, \
             patch.object(kiosk, "fpp_stop_background_media"), \
             patch.object(kiosk, "fpp_play_background_media"), \
             patch.object(kiosk, "fpp_delete_playlist"):
            kiosk.dj_play_audio({"id": saved["id"]})
        self.assertEqual(start_playlist.call_args_list[0].args,
                         ("idle_show", "repeat_playlist"))
        generated = kiosk.dj_state["playback"]["fpp_playlist"]
        self.assertTrue(generated.startswith(kiosk.DJ_PLAYLIST_PREFIX))
        self.assertFalse(generated.startswith(kiosk.DJ_BACKGROUND_PREFIX))
        self.assertEqual(write_playlist.call_args.args[0], generated)
        self.assertEqual(start_playlist.call_args_list[1].args, (generated, "normal"))

    def test_dj_http_login_library_and_token_scope(self):
        for path in ("/dj/api/state", "/dj/api/library"):
            status, _ = self.dj_request("GET", path)
            self.assertEqual(status, 401)
        status, _ = self.dj_post("/dj/api/unlock", {"pin": "000000"})
        self.assertEqual(status, 401)

        token = self.dj_token()
        admin = self.admin_token()
        status, _ = self.dj_request("GET", "/dj/api/library", token=admin)
        self.assertEqual(status, 401)
        status, _ = self.dj_post("/dj/api/mode/enable", token=admin)
        self.assertEqual(status, 401)
        with patch.object(kiosk, "fpp_sequence_names", return_value=["Carol.fseq"]), \
             patch.object(kiosk, "fpp_list_media",
                          return_value=["song.mp3", "clip.mp4", "other.fseq"]):
            status, raw = self.dj_request("GET", "/dj/api/library", token=token)
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(data["audio"], [{"name": "song.mp3", "label": "song"}])
        self.assertEqual(data["sequences"], [{"name": "Carol.fseq", "label": "Carol"}])
        self.assertEqual(data["playlists"], [])
        self.assertEqual(data["shows"], [])
        self.assertIsNone(data["fpp_error"])
        status, data = self.dj_post("/dj/api/lock", token=token)
        self.assertEqual(status, 200)
        self.assertFalse(kiosk.dj_access_session_valid(token, "127.0.0.1"))

    def test_dj_page_is_served_over_dj_listener(self):
        status, raw = self.dj_request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"DJ Mode", raw)
        status, raw = self.dj_request("GET", "/dj.html")
        self.assertEqual(status, 200)
        self.assertIn(b"Kiosk Disabled", raw)

    def test_enable_dj_mode_blocks_kiosk_and_recovery_choices(self):
        admin = self.admin_token()
        with kiosk.lock:
            kiosk.queue.append({"playlist": "song_1", "mode": "normal"})
        token = self.dj_token()
        status, data = self.dj_post("/dj/api/mode/enable", token=token)
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(kiosk.dj_mode_active())

        status, data = self.kiosk_post("/api/request", {"playlist": "Lindsey_Stirling"})
        self.assertEqual(status, 423)
        self.assertTrue(data["dj_mode"])
        self.assertEqual(len(kiosk.queue), 1)
        status, data = self.kiosk_post("/api/volume", {"token": admin, "volume": 10})
        self.assertEqual(status, 423)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.request("GET", "/api/state")
        response = connection.getresponse()
        state_data = json.loads(response.read())
        connection.close()
        self.assertTrue(state_data["dj_mode"])

        status, data = self.kiosk_post("/api/dj-recovery", {"pin": "573924"})
        self.assertEqual(status, 200)
        self.assertTrue(data["pin_ok"])
        self.assertEqual(data["queue_count"], 1)
        self.assertTrue(kiosk.dj_mode_active())
        status, data = self.kiosk_post(
            "/api/dj-recovery", {"pin": "000000", "queue": "clear"})
        self.assertEqual(status, 403)
        self.assertTrue(kiosk.dj_mode_active())
        self.assertEqual(len(kiosk.queue), 1)

        status, data = self.kiosk_post(
            "/api/dj-recovery", {"pin": "573924", "queue": "resume"})
        self.assertEqual(status, 200)
        self.assertFalse(kiosk.dj_mode_active())
        self.assertEqual(len(kiosk.queue), 1)
        self.assertTrue(kiosk.dj_access_session_valid(token, "127.0.0.1"))
        status, data = self.kiosk_post(
            "/api/request", {"playlist": "Lindsey_Stirling"})
        self.assertEqual(status, 200)
        self.assertEqual(len(kiosk.queue), 2)

        token = self.dj_token()
        status, _ = self.dj_post("/dj/api/mode/enable", token=token)
        self.assertEqual(status, 200)
        status, data = self.dj_post("/dj/api/mode/disable", {}, token=token)
        self.assertEqual(status, 400)
        status, data = self.dj_post(
            "/dj/api/mode/disable", {"queue": "clear"}, token=token)
        self.assertEqual(status, 200)
        self.assertTrue(data["queue_cleared"])
        self.assertFalse(kiosk.dj_mode_active())
        self.assertEqual(len(kiosk.queue), 0)
        self.assertTrue(kiosk.dj_access_session_valid(token, "127.0.0.1"))

    def test_dj_exit_resume_preserves_guest_queue(self):
        with kiosk.lock:
            kiosk.queue[:] = ["song_1", "Christmas_Jazz_Vol_1"]
        token = self.dj_token()
        status, _ = self.dj_post("/dj/api/mode/enable", token=token)
        self.assertEqual(status, 200)
        status, data = self.dj_post(
            "/dj/api/mode/disable", {"queue": "resume"}, token=token)
        self.assertEqual(status, 200)
        self.assertFalse(data["queue_cleared"])
        self.assertFalse(kiosk.dj_mode_active())
        self.assertEqual(list(kiosk.queue), ["song_1", "Christmas_Jazz_Vol_1"])

    def test_dj_http_playlist_playback_and_volume(self):
        token = self.dj_token()
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]):
            status, data = self.dj_post(
                "/dj/api/playlists/save",
                {"name": "Mix", "tracks": ["a.mp3"], "repeat": False}, token=token)
        self.assertEqual(status, 200)
        playlist = data["playlist"]
        with patch.object(kiosk, "fpp_list_media", return_value=["a.mp3"]), \
             patch.object(kiosk, "fpp_sequence_names", return_value=[]):
            status, raw = self.dj_request("GET", "/dj/api/library", token=token)
        library = json.loads(raw)
        self.assertEqual([item["name"] for item in library["playlists"]], ["Mix"])
        status, _ = self.dj_post("/dj/api/mode/enable", token=token)
        self.assertEqual(status, 200)
        with patch.object(kiosk, "fpp_audio_names", return_value=["a.mp3"]), \
             patch.object(kiosk, "fpp_write_playlist") as write_playlist, \
             patch.object(kiosk, "start_fpp_playlist") as start_playlist, \
             patch.object(kiosk, "fpp_delete_playlist"):
            status, data = self.dj_post(
                "/dj/api/play/audio", {"id": playlist["id"]}, token=token)
        self.assertEqual(status, 200)
        write_playlist.assert_called_once()
        start_playlist.assert_called_once()
        status, raw = self.dj_request("GET", "/dj/api/state", token=token)
        state_data = json.loads(raw)
        self.assertEqual(state_data["playback"]["title"], "Mix")
        self.assertTrue(state_data["transport"]["playing"])
        self.assertFalse(state_data["transport"]["paused"])
        with patch.object(kiosk, "fpp_pause_playlist") as pause_playlist:
            status, data = self.dj_post("/dj/api/pause", token=token)
        self.assertEqual(status, 200)
        pause_playlist.assert_called_once_with()
        status, raw = self.dj_request("GET", "/dj/api/state", token=token)
        state_data = json.loads(raw)
        self.assertFalse(state_data["transport"]["playing"])
        self.assertTrue(state_data["transport"]["paused"])
        self.assertEqual(state_data["playback"]["title"], "Mix")
        with patch.object(kiosk, "fpp_resume_playlist") as resume_playlist:
            status, data = self.dj_post("/dj/api/resume", token=token)
        self.assertEqual(status, 200)
        resume_playlist.assert_called_once_with()
        status, raw = self.dj_request("GET", "/dj/api/state", token=token)
        state_data = json.loads(raw)
        self.assertTrue(state_data["transport"]["playing"])
        self.assertFalse(state_data["transport"]["paused"])
        with patch.object(kiosk, "stop_fpp_playlist") as stop_playlist:
            status, data = self.dj_post("/dj/api/stop", token=token)
        self.assertEqual(status, 200)
        stop_playlist.assert_called_once()
        with patch.object(kiosk, "set_fpp_volume") as set_volume:
            status, data = self.dj_post("/dj/api/volume", {"volume": 150}, token=token)
        self.assertEqual(status, 200)
        self.assertEqual(data["volume"], 100)
        set_volume.assert_called_once_with(100)

    def test_dj_http_upload_streams_and_validates(self):
        token = self.dj_token()
        uploaded = {}

        def fake_upload(file_path, filename):
            with open(file_path, "rb") as handle:
                uploaded["content"] = handle.read()
            uploaded["filename"] = filename

        with patch.object(kiosk, "fpp_list_media",
                          return_value=["Existing Song.mp3"]), \
             patch.object(kiosk, "fpp_upload_audio", side_effect=fake_upload) as upload:
            quoted = urllib.parse.quote("C:\\Music\\New Song!.MP3")
            status, raw = self.dj_request(
                "POST", "/dj/api/upload?filename=" + quoted, body=b"ID3audio",
                token=token, headers={"Content-Type": "application/octet-stream"}, raw=True)
            self.assertEqual(status, 200, raw)
            data = json.loads(raw)
            self.assertEqual(data["filename"], "New Song_.mp3")
            upload.assert_called_once()
            self.assertEqual(uploaded["filename"], "New Song_.mp3")
            self.assertEqual(uploaded["content"], b"ID3audio")
            upload.reset_mock()

            for name, expected_status in (
                    ("Existing Song.mp3", 409),
                    ("bad.exe", 400),
                    ("Existing Song.mp3", 409)):
                status, raw = self.dj_request(
                    "POST", "/dj/api/upload?filename=" + urllib.parse.quote(name),
                    body=b"other", token=token,
                    headers={"Content-Type": "application/octet-stream"}, raw=True)
                self.assertEqual(status, expected_status)
            upload.assert_not_called()

            status, _ = self.dj_request(
                "POST", "/dj/api/upload?filename=" + urllib.parse.quote("New.mp3"),
                body=b"ID3", headers={"Content-Type": "application/octet-stream"}, raw=True)
            self.assertEqual(status, 401)
            with patch.object(kiosk, "DJ_MAX_AUDIO_BYTES", 3):
                status, _ = self.dj_request(
                    "POST", "/dj/api/upload?filename=" + urllib.parse.quote("Big.mp3"),
                    body=b"12345", token=token,
                    headers={"Content-Type": "application/octet-stream"}, raw=True)
            self.assertEqual(status, 413)
            upload.assert_not_called()


if __name__ == "__main__":
    unittest.main()

