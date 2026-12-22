"""Tests for the 0.9.6 fixes: files skipped "for now", a missing library, impossible hours, uploads and refused requests."""
import base64
import http.client
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

os.environ["LEANARR_DB"] = os.path.join(tempfile.mkdtemp(), "leanarr.db")   # never a real database
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import leanarr as L  # noqa: E402

TOKEN = "fake-token-for-tests-only"  # guard:allow (not a secret)
PW = "correct-horse-battery"
FACTS = {"vcodec": "h264", "width": 1920, "height": 1080, "pix_fmt": "yuv420p", "hdr": None, "duration": 3600,
         "layout_ok": 1, "atracks": "[]", "acodecs": "", "audio_n": 1, "sub_n": 0, "dv_profile": None}


class ScanTest(unittest.TestCase):
    def setUp(self):
        L.init_db()
        self.lib = tempfile.mkdtemp().replace("\\", "/")
        self.path = os.path.join(self.lib, "a.mkv")
        with open(self.path, "wb") as f:
            f.write(b"x" * 10)
        for p in (mock.patch.dict(L.CONFIG, {"libraries": [self.lib]}), mock.patch.object(L, "torrent_files", return_value=set()),
                  mock.patch.object(L, "decide", return_value=("candidate", "h264", 5, 0)),
                  mock.patch.object(L, "ffprobe", side_effect=AssertionError("must not probe an unchanged file"))):
            p.start()
            self.addCleanup(p.stop)

    def add(self, path, status, reason):
        st = os.stat(self.path)
        row = {**FACTS, "path": path, "size": st.st_size, "mtime": st.st_mtime, "status": status, "reason": reason,
               "audio_status": "skip"}
        with L.db() as c:
            c.execute("delete from files")
            c.execute(f"insert into files({','.join(row)}) values ({','.join('?' * len(row))})", tuple(row.values()))

    def status(self, path):
        with L.db() as c:
            r = c.execute("select status from files where path=?", (path,)).fetchone()
        return r and r["status"]

    def test_too_new_file_comes_back(self):
        for reason in ("skip: too new (settling)", "skip: not enough scratch space (1 GB free)"):
            self.add(self.path, "skip", reason)
            L.scan()
            self.assertEqual(self.status(self.path), "candidate", reason)

    def test_real_skip_stays(self):
        self.add(self.path, "skip", "already hevc")
        L.scan()
        self.assertEqual(self.status(self.path), "skip")

    def test_missing_library_keeps_its_rows(self):
        self.add(self.path, "kept", "original is better")
        os.remove(self.path)
        L.scan()
        self.assertEqual(self.status(self.path), "kept")

    def test_queued_file_survives_an_unmounted_library(self):
        self.add(self.path, "candidate", "h264")
        os.rename(self.path, self.path + ".away")
        with L.db() as c:
            row = c.execute("select rowid as id, * from files").fetchone()
        L.record_result(row, L.precheck(row), "w")   # a worker picks it while the library is away
        L.scan()
        os.rename(self.path + ".away", self.path)
        L.scan()
        self.assertEqual(self.status(self.path), "candidate")

    def test_retried_file_a_torrent_uses_is_protected(self):
        self.add(self.path, "skip", "skip: too new (settling)")
        with mock.patch.object(L, "torrent_files", return_value={os.path.normpath(self.path)}):
            L.scan()
        self.assertEqual(self.status(self.path), "protected")

    def test_deleted_file_loses_its_row(self):
        gone = os.path.join(self.lib, "gone.mkv")
        self.add(gone, "kept", "original is better")
        L.scan()   # a.mkv is still there, so the library is mounted
        self.assertIsNone(self.status(gone))


class WindowTest(unittest.TestCase):
    def test_impossible_hours_count_as_never(self):
        for w in ("20:00-24:00", "20:00", "a-b", "1-2-3"):
            self.assertFalse(L.in_window(w), w)
        self.assertTrue(L.in_window("always"))
        self.assertTrue(L.in_window("00:00-23:59") or time.strftime("%H:%M") == "23:59")

    def test_settings_page_refuses_them(self):
        L.init_db()
        self.assertIn("Local worker hours", L.save_settings({"window": ["20:00-24:00"]}))
        self.assertEqual(L.save_settings({"window": ["20:00-23:59"]}), "Saved.")


class CopyTest(unittest.TestCase):
    def test_failed_copy_leaves_no_part_file(self):
        L.init_db()
        d = tempfile.mkdtemp()
        src, tmp = os.path.join(d, "a.mkv"), os.path.join(d, "work.mkv")
        for p in (src, tmp):
            with open(p, "wb") as f:
                f.write(b"x")
        row = {"path": src, "size": 1, "mtime": os.stat(src).st_mtime, "uhd": 0, "vcodec": "h264"}

        def full(a, b):
            with open(b, "wb") as f:
                f.write(b"half")
            raise OSError(28, "No space left on device")
        with mock.patch.object(L, "verify", return_value=None), mock.patch.object(L, "floor_check", return_value=None), \
                mock.patch.object(L, "torrent_files", return_value=set()), mock.patch.object(L, "audio_work_enabled", return_value=False), \
                mock.patch.object(L.shutil, "copyfile", side_effect=full), self.assertRaises(OSError):
            L.finalize(row, tmp, 0, "w")
        self.assertEqual(os.listdir(d), ["a.mkv"])


class WorkerTest(unittest.TestCase):
    def test_waits_after_a_failure_with_its_files_gone(self):
        import types
        import leanarr_worker as W
        d = tempfile.mkdtemp()

        class Srv:
            def download(self, jid, path):
                with open(path, "wb") as f:
                    f.write(b"half")
                raise OSError(28, "No space left on device")

            def call(self, *a):
                return 200, None
        args = types.SimpleNamespace(work_dir=d, kind="nvenc", poll=7, ffmpeg="ffmpeg")
        with mock.patch.object(W.time, "sleep", side_effect=lambda s: self.assertEqual((s, os.listdir(d)), (7, []))) as sl:
            W.run_job(Srv(), {"id": 1, "name": "a.mkv", "size": 4}, args)
            sl.assert_called_once()


class RestartTest(unittest.TestCase):
    def test_local_job_goes_back_in_the_queue(self):
        L.init_db()
        with L.db() as c:
            c.execute("delete from files")
            c.executemany("insert into files(path, status, worker, lease_until) values (?, 'working', ?, 9e9)", [("l", "local"), ("r", "pc")])
        with mock.patch.object(L, "S", return_value="report"), mock.patch.object(L.time, "sleep", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            L.local_worker()
        with L.db() as c:
            self.assertEqual({r["path"]: r["status"] for r in c.execute("select * from files")}, {"l": "candidate", "r": "working"})


class WebTest(unittest.TestCase):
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
        p = mock.patch.dict(L.CONFIG, {"worker_token": TOKEN, "ui_password": "", "work_dir": tempfile.mkdtemp()})
        p.start()
        self.addCleanup(p.stop)
        L.FAILS.clear()

    def raw(self, data):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(data.encode())
        out = b""
        while True:
            try:
                chunk = s.recv(65536)
            except ConnectionResetError:
                break
            if not chunk:
                break
            out += chunk
        s.close()
        return out

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        r.read()
        c.close()
        return r

    def test_unread_body_is_not_the_next_request(self):
        hidden = "GET /version HTTP/1.1\r\nHost: x\r\n\r\n"
        for line in ("POST /api/worker/claim", "PUT /api/worker/result/1", "POST /settings", "POST /nope"):
            out = self.raw(f"{line} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {len(hidden)}\r\n\r\n{hidden}")
            self.assertEqual(out.count(b"HTTP/1.1 "), 1, line)

    def test_chunked_form_refused(self):
        out = self.raw(f"POST /login HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: http://127.0.0.1:{self.port}\r\n"
                       "Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
        self.assertIn(b" 411 ", out.split(b"\r\n")[0])

    def test_headers_on_every_answer(self):
        for path in ("/setup", "/health", "/", "/nope", "/download/leanarr_worker.py", "/logo.svg"):
            r = self.call("GET", path, headers={"Host": "127.0.0.1"})
            self.assertIn("default-src 'none'", r.getheader("Content-Security-Policy") or "", path)
            self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff", path)

    def test_worker_connection_stays_open_after_a_read_body(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        with mock.patch.object(L, "claim", return_value=(None, "nothing")):
            for _ in range(2):
                c.request("POST", "/api/worker/claim", body="{}", headers={"X-Leanarr-Token": TOKEN})
                r = c.getresponse()
                r.read()
                self.assertEqual((r.status, r.getheader("Connection")), (204, None))
        c.close()

    def job(self):
        with L.db() as c:
            c.execute("delete from files")
            c.execute("insert into files(path, size, status, worker, lease_until, uhd) values ('/m/a.mkv', 9, 'working', 'pc', 9e9, 0)")
            return c.execute("select rowid from files").fetchone()[0]

    def test_second_upload_of_a_job_is_refused(self):
        jid = self.job()
        started, go = threading.Event(), threading.Event()

        def slow(row, tmp, t0, who):
            started.set()
            go.wait(10)
            os.remove(tmp)
            return "done"
        with mock.patch.object(L, "finalize", side_effect=slow) as fin:
            got = []
            t = threading.Thread(target=lambda: got.append(self.call("PUT", f"/api/worker/result/{jid}", b"abc", {"X-Leanarr-Token": TOKEN}).status))
            t.start()
            self.assertTrue(started.wait(10))
            self.assertEqual(self.call("PUT", f"/api/worker/result/{jid}", b"xyz", {"X-Leanarr-Token": TOKEN}).status, 409)
            self.call("POST", f"/api/worker/fail/{jid}", b'{"error": "HTTP 409"}', {"X-Leanarr-Token": TOKEN})
            self.assertIsNotNone(L.job_row(jid))   # the refused worker's failure does not touch the running one
            go.set()
            t.join(10)
            self.assertEqual((got, fin.call_count), ([200], 1))
        self.assertEqual(L.UPLOADS, set())

    def test_health_checks_the_database(self):
        with mock.patch.object(L, "db", side_effect=sqlite3.OperationalError("disk I/O error")):
            self.assertEqual(self.call("GET", "/health").status, 503)
        self.assertEqual(self.call("GET", "/health").status, 200)

    def test_parallel_basic_auth_guesses_stay_under_the_limit(self):
        with mock.patch.dict(L.CONFIG, {"ui_password": PW}):
            def go(pw):
                return self.call("GET", "/report.json", headers={"Authorization": "Basic " + base64.b64encode(f"a:{pw}".encode()).decode()}).status
            for _ in range(L.MAX_FAILS + 3):
                self.assertEqual(go(PW), 200)   # the right password is never counted
            res = []
            ts = [threading.Thread(target=lambda: res.append(go("wrong"))) for _ in range(L.MAX_FAILS + 8)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual((res.count(401), res.count(429)), (L.MAX_FAILS, 8))


if __name__ == "__main__":
    unittest.main()
