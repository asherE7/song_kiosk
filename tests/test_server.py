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
        self.pin_path_patcher = patch.object(
            kiosk, "PIN_CONFIG_PATH",
            os.path.join(self.config_directory.name, "admin_pin.json"))
        self.pin_path_patcher.start()
        kiosk.load_settings()
        kiosk.load_admin_pin_config()
        kiosk.MAX_QUEUE = 1
        kiosk.load_playlist_config()
        with kiosk.lock:
            kiosk.queue.clear()
            kiosk.flags["paused"] = False
            kiosk.latest.update(ok=True, status="idle", playlist=None, volume=None, queue_error=None)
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
        kiosk.apply_settings(self.original_settings)
        kiosk.ADMIN_PIN = self.original_admin_pin
        kiosk.admin_pin_hash = self.original_admin_pin_hash
        kiosk.apply_playlist_items(self.original_playlist_items)
        self.config_path_patcher.stop()
        self.settings_path_patcher.stop()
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
        self.assertEqual(data["selected"], kiosk.SONGS)
        request.assert_called_once_with("/api/playlists")

    def test_playlist_manager_saves_order_and_preserves_titles(self):
        token = self.manager_token()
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
        kiosk.apply_playlist_items(kiosk.SONGS)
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
