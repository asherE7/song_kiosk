import http.client
import json
import threading
import time
import unittest
from unittest.mock import patch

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
            kiosk.tokens[token] = (time.time() - 1, "admin")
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


class HttpRequestTests(unittest.TestCase):
    def setUp(self):
        kiosk.ADMIN_PIN = "573924"
        kiosk.MAX_QUEUE = 1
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
        kiosk.MAX_QUEUE = 8

    def post(self, path, body, content_type="application/json"):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        encoded = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        connection.request("POST", path, body=encoded, headers={"Content-Type": content_type})
        response = connection.getresponse()
        result = response.status, response.read()
        connection.close()
        return result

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


if __name__ == "__main__":
    unittest.main()
