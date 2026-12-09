"""Leads from the weekly AI audit of 2026-12-09 (Codex), each proven by a test that failed before the fix.

Run: python -m unittest discover -s tests -v   (standard library only)
"""
import http.client
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

TMP = tempfile.mkdtemp()
os.environ.setdefault("LEANARR_DB", os.path.join(TMP, "leanarr.db"))
os.environ.setdefault("LEANARR_WORKER_TOKEN", "fake-token-for-tests-only")  # guard:allow (not a secret)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import leanarr as L  # noqa: E402
import leanarr_worker as W  # noqa: E402


class NoClobberPublish(unittest.TestCase):
    """finalize() checked that X.mkv did not exist, copied for minutes, then os.replace()d onto X.mkv: a file that
    took the name meanwhile (Sonarr upgrade, new download, maybe seeding) was overwritten."""

    def test_new_file_with_the_target_name_is_never_overwritten(self):
        d = tempfile.mkdtemp()
        src, final, tmp = os.path.join(d, "Show.mp4"), os.path.join(d, "Show.mkv"), os.path.join(d, "enc.mkv")
        for p, data in ((src, b"original"), (tmp, b"encoded")):
            with open(p, "wb") as f:
                f.write(data)
        row = {"path": src, "mtime": os.stat(src).st_mtime, "size": 8, "vcodec": "h264", "uhd": 0, "q_drop": 0}
        real_copy = L.shutil.copyfile

        def copy_while_upgrade_lands(a, b):
            real_copy(a, b)
            with open(final, "wb") as f:   # a new download takes the name while the copy runs
                f.write(b"NEW DOWNLOAD")

        with mock.patch.object(L, "verify", return_value=None), mock.patch.object(L, "floor_check", return_value=None), \
                mock.patch.object(L, "torrent_files", return_value=set()), \
                mock.patch.object(L, "audio_work_enabled", return_value=False), \
                mock.patch.object(L.shutil, "copyfile", side_effect=copy_while_upgrade_lands), \
                mock.patch.object(L, "arr_rescan"), mock.patch.object(L, "db"):
            result = L.finalize(row, tmp, 0, "test")
        with open(final, "rb") as f:
            self.assertEqual(f.read(), b"NEW DOWNLOAD")
        self.assertTrue(os.path.exists(src), "the original must stay when the result could not be placed")
        self.assertTrue(result.startswith("failed:"), result)
        self.assertEqual([n for n in os.listdir(d) if n.endswith(".part")], [])

    def test_same_name_still_replaces_the_original(self):
        d = tempfile.mkdtemp()
        final, part = os.path.join(d, "Movie.mkv"), os.path.join(d, ".leanarr-Movie.mkv.part")
        for p, data in ((final, b"original"), (part, b"encoded")):
            with open(p, "wb") as f:
                f.write(data)
        self.assertIsNone(L.publish(part, final, overwrite=True))
        with open(final, "rb") as f:
            self.assertEqual(f.read(), b"encoded")


class WorkerTransport(unittest.TestCase):
    """The worker sent its key and the videos over plain HTTP, and an https:// address silently became http:80."""

    def test_plain_http_refused_unless_allowed(self):
        with self.assertRaises(ValueError):
            W.Server("http://leanarr.example.lan:8282", "k")
        self.assertFalse(W.Server("http://leanarr.example.lan:8282", "k", allow_http=True).https)
        self.assertFalse(W.Server("http://127.0.0.1:8282", "k").https)   # this machine: nothing crosses the network

    def test_https_is_used_and_certificate_checked(self):
        s = W.Server("https://leanarr.example.lan", "k")
        self.assertEqual(s.port, 443)
        c = s.conn()
        self.assertIsInstance(c, http.client.HTTPSConnection)
        self.assertTrue(c._context.check_hostname)

    def test_token_not_needed_on_the_command_line(self):
        with mock.patch.dict(os.environ, {"LEANARR_WORKER_TOKEN": "from-env"}), \
                mock.patch.object(sys, "argv", ["w", "--server", "https://x.example", "--kind", "x265", "--selftest"]), \
                mock.patch.object(W, "Server") as server:
            W.main()
        self.assertEqual(server.call_args.args[1], "from-env")


class ForwardedProto(unittest.TestCase):
    """X-Forwarded-Proto was believed from anyone; the form origin check ignored the scheme."""

    @classmethod
    def setUpClass(cls):
        L.init_db()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), L.Web)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def handler(self, peer, headers):
        h = L.Web.__new__(L.Web)
        h.client_address = (peer, 1234)
        h.headers = headers
        return h

    def test_forwarded_proto_only_from_a_trusted_proxy(self):
        with mock.patch.dict(L.CONFIG, {"trusted_proxies": {"192.0.2.10"}}):
            self.assertNotIn("Secure", self.handler("192.0.2.99", {"X-Forwarded-Proto": "https"}).session_cookie("v", 1))
            self.assertIn("Secure", self.handler("192.0.2.10", {"X-Forwarded-Proto": "https"}).session_cookie("v", 1))

    def test_origin_must_match_the_scheme(self):
        with mock.patch.dict(L.CONFIG, {"trusted_proxies": set()}):
            h = self.handler("192.0.2.99", {"Host": "leanarr.example.lan", "Origin": "https://leanarr.example.lan"})
            self.assertFalse(h.same_origin())
            h = self.handler("192.0.2.99", {"Host": "leanarr.example.lan", "Origin": "http://leanarr.example.lan"})
            self.assertTrue(h.same_origin())
        with mock.patch.dict(L.CONFIG, {"trusted_proxies": {"192.0.2.10"}}):
            h = self.handler("192.0.2.10", {"Host": "leanarr.example.lan", "Origin": "https://leanarr.example.lan",
                                            "X-Forwarded-Proto": "https"})
            self.assertTrue(h.same_origin())


class SetupPage(unittest.TestCase):
    def test_https_worker_url_used_and_plain_http_needs_allow_http(self):
        with mock.patch.dict(L.CONFIG, {"worker_url": "https://leanarr.example.lan", "ui_password": "x"}):
            page = L.worker_setup_page("192.0.2.5:8282")
            self.assertIn("-Server &#x27;https://leanarr.example.lan&#x27;", page)
            self.assertNotIn("-AllowHttp", page)
        with mock.patch.dict(L.CONFIG, {"worker_url": "", "ui_password": "x"}):
            page = L.worker_setup_page("192.0.2.5:8282")
            self.assertIn("-AllowHttp", page)


class X265FileOptions(unittest.TestCase):
    """Antigravity audit 2026-12-09: the file-option check split on ':' and '=' and looked at every second word, so a
    flag without '=' (no-sao:csv=out.csv) moved csv out of view; stats/abr-ladder/nalu-file were not on the list."""
    BAD = ["no-sao:csv=/tmp/x.csv", ":csv=x", "stats=a.log", "abr-ladder=x.txt", "nalu-file=x", "no-sao:CSV=x",
           "aq-mode=3:no-sao:analysis-save=x",
           # Claude audit 2026-12-09: the key as x265 reads it, not as written
           "aq-mode=3:--csv=x.csv", "lambda_file=x", "'csv'=x", "\"csv\"=x", "Scaling_List=x", "no-csv=x", "a\\:csv=x"]
    GOOD = ["aq-mode=3:no-sao", "hdr10=1:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)"]

    def test_every_copy_refuses_file_options(self):
        for mod in (L, W):
            for t in self.BAD:
                self.assertTrue(mod.x265_params_problem(t), f"{mod.__name__} x265 {t}")
                self.assertTrue(mod.extra_problem("-x265-params " + t), f"{mod.__name__} extra {t}")
            for t in self.GOOD:
                self.assertIsNone(mod.x265_params_problem(t), f"{mod.__name__} {t}")

    def test_both_copies_share_one_list(self):
        self.assertEqual(L.X265_FILE_KEYS, W.X265_FILE_KEYS)


class ChildEnvironment(unittest.TestCase):
    """Antigravity audit 2026-12-09: ffmpeg/ffprobe/mkvmerge parse untrusted files and inherited every key."""
    SECRETS = {"QBIT_PASSWORD": "q", "SONARR_API_KEY": "s", "RADARR_API_KEY": "r", "LEANARR_WORKER_TOKEN": "w",
               "LEANARR_UI_PASSWORD": "u"}

    def test_children_never_get_the_keys(self):
        for mod in (L, W):
            with mock.patch.dict(os.environ, self.SECRETS):
                env = mod.child_env()
            self.assertIn("PATH", env)
            self.assertFalse(set(self.SECRETS) & set(env), mod.__name__)

    def test_every_child_process_goes_through_child_env(self):
        here = os.path.join(os.path.dirname(__file__), "..")
        for name in ("leanarr.py", "leanarr_worker.py"):
            with open(os.path.join(here, name), encoding="utf-8") as f:
                src = f.read()
            self.assertEqual(src.count("subprocess.run("), 1, name)    # only inside run_child()
            self.assertEqual(src.count("subprocess.Popen("), 1, name)  # only inside popen_child()


if __name__ == "__main__":
    unittest.main()
