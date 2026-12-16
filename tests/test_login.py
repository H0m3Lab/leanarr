"""Web login tests (0.8.0): first-run setup, sign in, sign out, what stays outside the login.

Run: python -m unittest discover -s tests -v   (standard library only, no real library or qBittorrent needed)
"""
import http.client
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.parse
from http.server import ThreadingHTTPServer

TMP = tempfile.mkdtemp()
os.environ["LEANARR_DB"] = os.path.join(TMP, "leanarr.db")
TOKEN = "fake-token-for-tests-only"  # guard:allow (not a secret)
os.environ["LEANARR_WORKER_TOKEN"] = TOKEN
os.environ.pop("LEANARR_UI_PASSWORD", None)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import leanarr as L  # noqa: E402

PW = "correct-horse-battery"


class LoginTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        L.init_db()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), L.Web)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        L.reset_login()
        L.CONFIG["ui_password"] = ""
        with L.FAILS_LOCK:
            L.FAILS.clear()

    def req(self, method, path, form=None, cookie=None, host=None, origin=True, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form)
            h["Content-Type"] = "application/x-www-form-urlencoded"
            if origin:
                h["Origin"] = f"http://{h['Host']}"
        if cookie:
            h["Cookie"] = f"{L.COOKIE}={cookie}"
        h.update(headers or {})
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read().decode("utf-8", "replace")
        c.close()
        return r.status, r.getheader("Location"), r.getheader("Set-Cookie") or "", data

    def session_from(self, set_cookie):
        return set_cookie.split(";", 1)[0].split("=", 1)[1]

    def setup_login(self):
        st, loc, ck, _ = self.req("POST", "/setup", {"user": "admin", "pw": PW, "pw2": PW})
        self.assertEqual((st, loc), (303, "/"))
        return self.session_from(ck)

    def test_first_run_sends_everyone_to_setup(self):
        for p in ("/", "/settings", "/worker-setup", "/report.json"):
            st, loc, _, _ = self.req("GET", p)
            self.assertEqual((st, loc), (303, "/setup"), p)
        st, _, _, body = self.req("GET", "/setup")
        self.assertEqual(st, 200)
        self.assertIn("create admin login", body.lower())

    def test_setup_refuses_unknown_host_name(self):
        st, _, _, _ = self.req("GET", "/setup", host="evil.example")
        self.assertEqual(st, 403)
        st, _, _, _ = self.req("POST", "/setup", {"user": "x", "pw": PW, "pw2": PW}, host="evil.example")
        self.assertEqual(st, 403)
        self.assertIsNone(L.get_login())

    def test_setup_checks_input_and_cross_site(self):
        self.assertIn("12 characters", self.req("POST", "/setup", {"user": "a", "pw": "short", "pw2": "short"})[3])
        self.assertIn("different", self.req("POST", "/setup", {"user": "a", "pw": PW, "pw2": PW + "x"})[3])
        self.assertIn("User name", self.req("POST", "/setup", {"user": "a b", "pw": PW, "pw2": PW})[3])
        self.assertEqual(self.req("POST", "/setup", {"user": "a", "pw": PW, "pw2": PW}, origin=False)[0], 403)
        self.assertIsNone(L.get_login())

    def test_first_one_wins(self):
        self.setup_login()
        st, loc, _, _ = self.req("POST", "/setup", {"user": "other", "pw": PW + "2", "pw2": PW + "2"})
        self.assertEqual((st, loc), (303, "/login"))
        self.assertEqual(L.get_login()[0], "admin")
        self.assertIsNone(L.create_login("third", PW))
        self.assertEqual(self.req("GET", "/setup")[1], "/login")

    def test_password_is_hashed(self):
        self.setup_login()
        stored = L.get_login()[1]
        self.assertNotIn(PW, stored)
        self.assertTrue(stored.startswith("pbkdf2_sha256$600000$"))

    def test_session_cookie_and_flags(self):
        # through a trusted https reverse proxy (X-Forwarded-Proto from anyone else is ignored since 0.8.2)
        with mock.patch.dict(L.CONFIG, {"trusted_proxies": {"127.0.0.1"}}):
            st, _, ck, _ = self.req("POST", "/setup", {"user": "admin", "pw": PW, "pw2": PW},
                                    headers={"X-Forwarded-Proto": "https", "Origin": f"https://127.0.0.1:{self.port}"})
        for flag in ("HttpOnly", "SameSite=Strict", "Secure", "Path=/"):
            self.assertIn(flag, ck)
        s = self.session_from(ck)
        for p in ("/", "/settings", "/report.json", "/worker-setup"):
            self.assertEqual(self.req("GET", p, cookie=s)[0], 200, p)
        self.assertEqual(self.req("GET", "/", cookie=s + "x")[1], "/login")
        self.assertEqual(self.req("GET", "/")[1], "/login")

    def test_worker_token_shown_only_behind_login(self):
        s = self.setup_login()
        self.assertIn(TOKEN, self.req("GET", "/worker-setup", cookie=s)[3])

    def test_sign_in_and_wrong_password(self):
        self.setup_login()
        st, loc, ck, _ = self.req("POST", "/login", {"user": "admin", "pw": PW})
        self.assertEqual((st, loc), (303, "/"))
        self.assertEqual(self.req("GET", "/", cookie=self.session_from(ck))[0], 200)
        st, _, ck, body = self.req("POST", "/login", {"user": "admin", "pw": "wrong-password-x"})
        self.assertEqual(st, 200)
        self.assertIn("Wrong", body)
        self.assertEqual(ck, "")
        self.assertIn("Wrong", self.req("POST", "/login", {"user": "nobody", "pw": PW})[3])

    def test_attempt_limit(self):
        self.setup_login()
        for _ in range(L.MAX_FAILS):
            self.req("POST", "/login", {"user": "admin", "pw": "wrong-password-x"})
        self.assertEqual(self.req("POST", "/login", {"user": "admin", "pw": PW})[0], 429)

    def test_attempt_limit_is_atomic(self):
        L.FAILS["1.2.3.4"] = (L.MAX_FAILS - 1, __import__("time").time())
        self.assertEqual([L.take_attempt("1.2.3.4") for _ in range(3)], [True, False, False])

    def test_oversized_form_refused(self):
        s = self.setup_login()
        big = {"mode": "report", "pad": "x" * (70 * 1024)}
        self.assertEqual(self.req("POST", "/settings", big, cookie=s)[0], 413)
        self.assertEqual(self.req("POST", "/login", big)[0], 413)

    def test_sign_out_ends_every_session(self):
        s = self.setup_login()
        other = self.session_from(self.req("POST", "/login", {"user": "admin", "pw": PW})[2])
        st, loc, ck, _ = self.req("POST", "/logout", {}, cookie=s)
        self.assertEqual((st, loc), (303, "/login"))
        self.assertIn("Max-Age=0", ck)
        self.assertEqual(self.req("GET", "/", cookie=s)[1], "/login")
        self.assertEqual(self.req("GET", "/", cookie=other)[1], "/login")

    def test_logout_without_session_changes_nothing(self):
        s = self.setup_login()
        self.req("POST", "/logout", {})
        self.assertEqual(self.req("GET", "/", cookie=s)[0], 200)

    def test_settings_post_needs_login_and_same_origin(self):
        s = self.setup_login()
        self.assertEqual(self.req("POST", "/settings", {"mode": "shrink"})[1], "/login")
        self.assertEqual(self.req("POST", "/settings", {"mode": "shrink"}, cookie=s, origin=False)[0], 403)

    def test_logo_served_without_login(self):
        """0.9.5: the logo and home-screen icon load before sign-in, as images with no active content."""
        import re
        self.setup_login()
        for path, ctype in (("/logo.svg", "image/svg+xml"), ("/apple-touch-icon.png", "image/png")):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
            c.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
            r = c.getresponse()
            r.read()
            c.close()
            self.assertEqual((r.status, r.getheader("Content-Type"), r.getheader("X-Content-Type-Options")), (200, ctype, "nosniff"))
        self.assertIsNone(re.search(rb"<script|foreignObject|href=|@import|\son[a-z]+=", L.LOGO_SVG, re.I))
        self.assertEqual((L.TOUCH_ICON_PNG[1:4], int.from_bytes(L.TOUCH_ICON_PNG[16:20], "big")), (b"PNG", 180))
        self.assertIn("<link rel='icon' type='image/svg+xml' href='/logo.svg'>", self.req("GET", "/login")[3])
        self.assertEqual(self.req("GET", "/settings")[1], "/login")

    def test_open_routes_stay_open(self):
        self.setup_login()
        self.assertEqual(self.req("GET", "/health")[:1], (200,))
        st, _, _, body = self.req("GET", "/version")
        self.assertEqual((st, body), (200, L.VERSION))
        self.assertEqual(self.req("GET", "/download/leanarr_worker.py")[0], 200)
        # worker API: token, not the login
        self.assertEqual(self.req("POST", "/api/worker/claim", {})[0], 403)
        st = self.req("POST", "/api/worker/claim", {}, headers={"X-Leanarr-Token": TOKEN})[0]
        self.assertNotIn(st, (303, 401, 403))

    def test_env_password_still_wins(self):
        self.setup_login()
        L.CONFIG["ui_password"] = "ünïcode-password-1"
        self.assertEqual(self.req("GET", "/")[0], 401)
        import base64
        auth = "Basic " + base64.b64encode("x:ünïcode-password-1".encode()).decode()
        self.assertEqual(self.req("GET", "/", headers={"Authorization": auth})[0], 200)
        self.assertEqual(self.req("GET", "/login")[1], "/")

    def test_basic_auth_attempt_limit(self):
        import base64
        L.CONFIG["ui_password"] = "right-password-1"
        auth = lambda pw: {"Authorization": "Basic " + base64.b64encode(f"x:{pw}".encode()).decode()}
        for _ in range(5):
            self.assertEqual(self.req("GET", "/", headers=auth("right-password-1"))[0], 200)
        codes = [self.req("GET", "/", headers=auth("wrong"))[0] for _ in range(L.MAX_FAILS + 2)]
        self.assertEqual(codes[:L.MAX_FAILS], [401] * L.MAX_FAILS)
        self.assertEqual(codes[-1], 429)
        self.assertEqual(self.req("GET", "/", headers=auth("right-password-1"))[0], 429)

    def test_session_helpers(self):
        login = ("admin", "", "ab" * 32)
        good = L.make_session("admin", login[2])
        self.assertTrue(L.session_ok(good, login))
        self.assertFalse(L.session_ok(L.make_session("admin", login[2], days=-1), login))
        self.assertFalse(L.session_ok(L.make_session("eve", login[2]), login))
        self.assertFalse(L.session_ok("not-base64!!", login))
        self.assertFalse(L.check_pw(PW, "md5$1$00$00"))

    def test_reset_login(self):
        self.setup_login()
        L.reset_login()
        self.assertIsNone(L.get_login())
        self.assertEqual(self.req("GET", "/")[1], "/setup")


if __name__ == "__main__":
    unittest.main()
