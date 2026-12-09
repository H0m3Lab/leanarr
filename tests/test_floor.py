"""Bitrate floor tests (0.9.0): a 1080p/720p result under min_share of the original's video bitrate is not used;
the file goes back in the queue at a higher quality (lower CQ/CRF), and the original stays when that can't help."""
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ["LEANARR_DB"] = os.path.join(tempfile.mkdtemp(), "leanarr.db")   # never a real database
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import leanarr as L  # noqa: E402

GB = 10 ** 9


class FloorTest(unittest.TestCase):
    def setUp(self):
        L.init_db()
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mkv")
        self.tmp.close()
        with L.db() as c:
            c.execute("delete from files")
            c.execute("delete from settings where key in ('min_share','nvenc_cq','x265_crf')")
            c.execute("insert into files(path, size, mtime, status, uhd, q_drop, worker) values ('/media/m.mkv', ?, 1, 'working', 0, 0, 'w')",
                      (10 * GB,))

    def tearDown(self):
        if os.path.exists(self.tmp.name):
            os.remove(self.tmp.name)

    def row(self):
        with L.db() as c:
            return c.execute("select rowid as id, * from files where path='/media/m.mkv'").fetchone()

    def check(self, orig_video, new_video):
        sizes = {self.tmp.name: new_video, "/media/m.mkv": orig_video}
        with mock.patch.object(L, "video_bytes", side_effect=lambda p: sizes[p]):
            return L.floor_check(self.row(), self.tmp.name)

    def test_above_floor_is_fine(self):
        self.assertIsNone(self.check(9 * GB, 4 * GB))   # 44%

    def test_below_floor_asks_for_lower_cq(self):
        steps, why = self.check(9 * GB, 2 * GB)   # 22%
        self.assertGreaterEqual(steps, 1)
        self.assertLessEqual(steps, L.FLOOR_MAX_STEP)
        self.assertIn("22%", why)

    def test_unmeasurable_result_keeps_original(self):
        self.assertEqual(self.check(9 * GB, 0)[0], 0)

    def test_floor_off(self):
        with L.db() as c:
            c.execute("update files set q_drop=4")
        L.save_settings({"min_share": ["0"]})
        self.assertIsNone(self.check(9 * GB, 2 * GB))
        self.assertEqual(L.file_q("nvenc_cq", self.row()), int(L.S("nvenc_cq")))   # earlier retries ignored too

    def test_quality_never_below_minimum(self):
        with L.db() as c:
            c.execute("update files set q_drop=50")
        self.assertEqual(L.file_q("nvenc_cq", self.row()), L.FLOOR_MIN_Q)
        steps, _ = self.check(9 * GB, 2 * GB)
        self.assertEqual(steps, 0)   # no room left -> keep the original

    def test_finalize_requeues_then_keeps(self):
        with mock.patch.object(L, "verify", return_value=None), \
                mock.patch.object(L, "floor_check", return_value=(3, "video 22% of the original's bitrate, floor 33%")):
            res = L.finalize(self.row(), self.tmp.name, 0, "w")
        self.assertIn("queued again", res)
        L.record_result(self.row(), res, "w")
        r = self.row()
        self.assertEqual((r["status"], r["q_drop"], r["worker"]), ("candidate", 3, None))
        self.assertEqual(L.file_q("nvenc_cq", r), int(L.S("nvenc_cq")) - 3)
        self.assertFalse(os.path.exists(self.tmp.name))   # the too-small result is thrown away

        with L.db() as c:
            c.execute("update files set status='working'")
        open(self.tmp.name, "wb").close()
        with mock.patch.object(L, "verify", return_value=None), \
                mock.patch.object(L, "floor_check", return_value=(0, "video 30% of the original's bitrate, floor 33%")):
            res = L.finalize(self.row(), self.tmp.name, 0, "w")
        L.record_result(self.row(), res, "w")
        self.assertEqual(self.row()["status"], "kept")

    def test_late_result_never_requeues_a_reclaimed_job(self):
        with L.db() as c:   # lease ran out, another worker took the job
            c.execute("update files set worker='other'")
        with mock.patch.object(L, "verify", return_value=None), \
                mock.patch.object(L, "floor_check", return_value=(3, "video 22%")):
            res = L.finalize(self.row(), self.tmp.name, 0, "old")
        L.record_result(self.row(), res, "old")
        r = self.row()
        self.assertEqual((r["status"], r["worker"], r["q_drop"]), ("working", "other", 0))

    def test_4k_not_affected(self):
        with L.db() as c:
            c.execute("update files set uhd=1")
        with mock.patch.object(L, "verify", return_value="too-small-gain: test"), \
                mock.patch.object(L, "floor_check", side_effect=AssertionError("4K has its own floor")):
            self.assertTrue(L.finalize(self.row(), self.tmp.name, 0, "w").startswith("too-small-gain"))
        with L.db() as c:
            c.execute("update files set status='working'")
        open(self.tmp.name, "wb").close()
        with mock.patch.object(L, "verify", return_value=None), \
                mock.patch.object(L, "floor_check", side_effect=AssertionError("4K has its own floor")), \
                mock.patch.object(L, "torrent_files", side_effect=RuntimeError("stop here")):
            self.assertTrue(L.finalize(self.row(), self.tmp.name, 0, "w").startswith("protected"))


if __name__ == "__main__":
    unittest.main()
