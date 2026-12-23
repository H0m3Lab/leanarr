"""Tests for the 0.9.7 fixes: minimum size changes, files that could not be read once, hard links, languages, hanging tools."""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ["LEANARR_DB"] = os.path.join(tempfile.mkdtemp(), "leanarr.db")   # never a real database
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import leanarr as L  # noqa: E402
import leanarr_worker as W  # noqa: E402

PROBE = {"format": {"duration": "3600"}, "streams": [
    {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "pix_fmt": "yuv420p"},
    {"codec_type": "audio", "codec_name": "ac3", "channels": 6}]}
MB = 1024 * 1024


class Library(unittest.TestCase):
    """One 2 MB film in a temporary library; ffprobe and qBittorrent are stand-ins."""
    def setUp(self):
        L.init_db()
        with L.db() as c:
            c.execute("delete from files")
            c.execute("delete from settings")
        self.lib = tempfile.mkdtemp().replace("\\", "/")
        self.path = os.path.join(self.lib, "a.mkv")
        with open(self.path, "wb") as f:
            f.write(b"x" * 2 * MB)
        os.utime(self.path, (1000000000, 1000000000))   # not "too new"
        self.probe = mock.Mock(return_value=PROBE)
        for p in (mock.patch.dict(L.CONFIG, {"libraries": [self.lib]}), mock.patch.object(L, "torrent_files", return_value=set()),
                  mock.patch.object(L, "ffprobe", self.probe)):
            p.start()
            self.addCleanup(p.stop)

    def row(self):
        with L.db() as c:
            return c.execute("select rowid as id, * from files").fetchone()


class MinSizeTest(Library):
    def test_lower_and_raise(self):
        L.save_settings({"min_size_mb": ["100"]})
        L.scan()
        self.assertEqual((self.row()["status"], self.row()["reason"]), ("skip", "smaller than 100 MB"))
        L.save_settings({"min_size_mb": ["1"]})
        self.assertEqual(self.row()["status"], "candidate")
        L.save_settings({"min_size_mb": ["100"]})
        self.assertEqual(self.row()["status"], "skip")

    def test_row_from_an_older_version(self):   # 0.9.6 stored no video facts for a small file
        L.save_settings({"min_size_mb": ["100"]})
        L.scan()
        with L.db() as c:
            c.execute("update files set vcodec=null")
        L.scan()
        self.assertEqual(self.probe.call_count, 1)   # still too small: not read again at every scan
        L.save_settings({"min_size_mb": ["1"]})
        L.scan()
        self.assertEqual(self.row()["status"], "candidate")


class OwnFileTest(Library):
    def test_a_settings_change_never_queues_our_own_4k_file_again(self):
        L.save_settings({"min_size_mb": ["1"], "uhd_mode": ["shrink"], "uhd_min_mbps": ["1"]})
        L.scan()
        with L.db() as c:
            c.execute("update files set status='skip', reason='4K: already re-encoded by Leanarr', width=3840, size=?", (10**12,))
        L.reclassify_all()
        self.assertEqual(self.row()["status"], "skip")


class ProbeRetryTest(Library):
    def test_a_passing_read_error_is_not_for_ever(self):
        L.save_settings({"min_size_mb": ["1"]})
        self.probe.side_effect = RuntimeError("stale file handle")
        L.scan()
        self.assertTrue(self.row()["reason"].startswith("probe failed"))
        self.probe.side_effect = None
        L.scan()
        self.assertEqual(self.row()["status"], "candidate")


class HardLinkTest(Library):
    def setUp(self):
        super().setUp()
        L.save_settings({"min_size_mb": ["1"]})
        self.other = os.path.join(tempfile.mkdtemp(dir=os.path.dirname(self.lib)), "torrent copy.mkv")
        os.link(self.path, self.other)

    def test_not_queued_and_free_again_later(self):
        L.scan()
        self.assertEqual((self.row()["status"], self.row()["reason"]), ("protected", L.HARD_LINKED))
        os.remove(self.other)
        L.scan()
        self.assertEqual(self.row()["status"], "candidate")

    def test_not_started_and_not_replaced(self):
        os.remove(self.other)
        L.scan()
        row = self.row()
        self.assertIsNone(L.precheck(row))
        os.link(self.path, self.other)   # the link appears after the scan
        self.assertIn("hard-linked", L.precheck(row))
        tmp = os.path.join(tempfile.mkdtemp(), "new.mkv")
        with open(tmp, "wb") as f:
            f.write(b"y" * MB)
        with mock.patch.object(L, "verify", return_value=None), mock.patch.object(L, "floor_check", return_value=None):
            self.assertIn("hard-linked", L.finalize(row, tmp, 0, "local"))
        with open(self.path, "rb") as f:
            self.assertEqual(f.read(1), b"x")


class LanguageTest(unittest.TestCase):
    def test_two_and_three_letter_codes(self):
        for lang, wanted in (("eng", "en"), ("en", "eng"), ("jpn", "ja"), ("ja", "jpn"), ("spa", "es"), ("ger", "deu"), ("xyz", "xyz"), ("af", "afr"), ("bn", "ben"),
                             ("hy", "hye"), ("xy", "xyz"), ("cmn", "zho"), ("yue", "zh"), ("chi", "cmn")):
            self.assertTrue(L.lang_in(lang, {wanted}), (lang, wanted))
        for lang, wanted in (("fr", "eng"), ("es", "est"), ("sl", "slk"), ("xy", "abc"), ("cmn", "yue"), ("yue", "cmn"), ("chi", "yue"), ("und", "eng"), ("", "eng")):
            self.assertFalse(L.lang_in(lang, {wanted}), (lang, wanted))


class ChildLimitTest(unittest.TestCase):
    def test_a_hanging_tool_is_stopped(self):
        hang = [sys.executable, "-c", "import time; time.sleep(60)"]
        with mock.patch.object(L, "CHILD_LIMIT", 1), self.assertRaises(subprocess.TimeoutExpired):
            L.run_child(hang)
        with mock.patch.object(subprocess, "run") as run:
            run.return_value.returncode = 0
            W.run_child(["x"])
            L.run(["x"])
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(c.kwargs["timeout"] > 0 for c in run.call_args_list))


class WorkerTest(unittest.TestCase):
    def test_the_setup_command_holds_no_quote_from_the_host_header(self):
        L.init_db()
        with mock.patch.dict(L.CONFIG, {"worker_token": "fake", "worker_url": ""}):
            self.assertNotIn("calc", L.worker_setup_page("192.0.2.1:8282'; calc '").split("-Server")[1].split("&#x27;")[2])

    def test_reserved_names(self):
        L.init_db()
        for name in ("local", "4K"):
            job, why = L.claim(name, "nvenc", "0.9.7")
            self.assertIsNone(job)
            self.assertIn("--name", why)

    def test_plain_text_answer_to_an_upload(self):
        f = os.path.join(tempfile.mkdtemp(), "r.mkv")
        open(f, "wb").close()
        srv = W.Server("http://192.0.2.1", "fake", allow_http=True)
        conn = mock.Mock()
        conn.getresponse.return_value = mock.Mock(status=409, read=lambda: b"another upload of this job is running")
        with mock.patch.object(srv, "conn", return_value=conn):
            self.assertEqual(srv.upload(5, f), (409, {"result": "another upload of this job is running"}))


if __name__ == "__main__":
    unittest.main()
