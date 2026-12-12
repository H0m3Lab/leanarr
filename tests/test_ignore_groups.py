"""Ignored release groups (0.9.4): their files are never changed - not queued, not started, not replaced."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("LEANARR_DB", os.path.join(tempfile.mkdtemp(), "leanarr.db"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import leanarr as L  # noqa: E402

TRACKS = json.dumps([{"t": "a", "codec": "dts", "lang": "eng", "ch": 6, "title": "", "comment": False, "default": True},
                     {"t": "a", "codec": "ac3", "lang": "eng", "ch": 2, "title": "Commentary", "comment": True,
                      "default": False}])


class IgnoreGroupsTest(unittest.TestCase):
    def setUp(self):
        L.init_db()
        with L.db() as c:
            c.execute("delete from files")
            c.execute("delete from settings")
        self.set("drop_commentary", "true")

    def tearDown(self):
        with L.db() as c:
            c.execute("delete from files")
            c.execute("delete from settings")

    def set(self, key, v):
        with L.db() as c:
            c.execute("insert or replace into settings(key, value) values (?, ?)", (key, v))

    def add(self, path, status="candidate", width=1920, size=8 * 10**9):
        with L.db() as c:
            c.execute("insert into files(path, size, mtime, vcodec, hdr, width, duration, layout_ok, status, reason, "
                      "est_saving, uhd, atracks, audio_status) values (?,?,1,'h264','',?,1000,1,?,'',5,0,?,'candidate')",
                      (path, size, width, status, TRACKS))

    def row(self, path):
        with L.db() as c:
            return c.execute("select rowid as id, * from files where path=?", (path,)).fetchone()

    def test_name_matching(self):
        self.set("ignore_groups", "GroupA, D-Z0N3")
        for name in ("M.1080p-GroupA.mkv", "M.1080p-groupa+.mkv", "M-GROUPA[site].mkv", "M.x264-D-Z0N3.mkv"):
            self.assertTrue(L.ignored_group("/m/" + name), name)
        for name in ("M.1080p-MyGroupA.mkv", "M.GroupA.1080p-Other.mkv", "M-GroupA2.mkv", "GroupA.mkv", "M-Z0N3.mkv"):
            self.assertIsNone(L.ignored_group("/m/" + name), name)
        self.assertIsNone(L.ignored_group("/m/X-GroupA/M-Other.mkv"))

    def test_empty_setting_ignores_nothing(self):
        for v in ("", " , ", "+"):
            self.set("ignore_groups", v)
            self.assertIsNone(L.ignored_group("/m/M-.mkv"))
            self.assertIsNone(L.ignored_group("/m/M-GroupA.mkv"))

    def test_save_applies_to_queue_and_back(self):
        self.set("uhd_mode", "shrink")
        a, b, u = "/m/A-GroupA+.mkv", "/m/B-Other.mkv", "/m/U-GroupA.mkv"
        self.add(a), self.add(b), self.add(u, width=3840)
        self.assertEqual(L.save_settings({"ignore_groups": ["GroupA"]}), "Saved.")
        for p in (a, u):
            self.assertEqual((self.row(p)["status"], self.row(p)["audio_status"]), ("skip", "skip"))
            self.assertIn("ignored", self.row(p)["reason"])
        self.assertEqual((self.row(b)["status"], self.row(b)["audio_status"]), ("candidate", "candidate"))
        self.assertIsNone(L.next_candidate(uhd=1))
        L.save_settings({"ignore_groups": [""]})
        self.assertEqual((self.row(a)["status"], self.row(a)["audio_status"]), ("candidate", "candidate"))
        self.assertEqual(self.row(u)["uhd"], 1)

    def test_bad_names_refused(self):
        L.save_settings({"ignore_groups": ["GroupA"]})
        for v in ("GroupA GroupB", "a/b", "+"):
            self.assertIn("not a group name", L.save_settings({"ignore_groups": [v]}))
            self.assertEqual(L.S("ignore_groups"), "GroupA")

    def test_requeued_job_is_not_started(self):
        self.add("/m/A-GroupA.mkv")
        self.set("ignore_groups", "GroupA")
        self.assertIn("ignored", L.precheck(self.row("/m/A-GroupA.mkv")))

    def finalize_with(self, group_added_during_copy):
        """Run finalize() on real files; returns (result, original content, leftovers)."""
        d = tempfile.mkdtemp()
        src, tmp = os.path.join(d, "A-GroupA.mkv"), os.path.join(tempfile.mkdtemp(), "t.mkv")
        for p, text in ((src, "original"), (tmp, "new")):
            with open(p, "w") as fh:
                fh.write(text)
        self.add(src, status="working")
        with L.db() as c:
            c.execute("update files set mtime=? where path=?", (os.stat(src).st_mtime, src))
        real_copy = L.shutil.copyfile

        def copy(a, b):
            real_copy(a, b)
            if group_added_during_copy:
                self.set("ignore_groups", "GroupA")
        if group_added_during_copy is False:
            self.set("ignore_groups", "GroupA")
        with mock.patch.object(L, "verify", return_value=None), mock.patch.object(L, "floor_check", return_value=None), \
                mock.patch.object(L, "torrent_files", return_value=set()), mock.patch.object(L, "arr_rescan"), \
                mock.patch.object(L, "audio_work_enabled", return_value=False), \
                mock.patch.object(L.shutil, "copyfile", copy):
            result = L.finalize(self.row(src), tmp, 0, "w")
        with open(src) as fh:
            return result, fh.read(), os.listdir(d)

    def test_running_job_does_not_replace(self):
        for during_copy in (False, True):
            with L.db() as c:
                c.execute("delete from settings where key='ignore_groups'")
            result, content, files = self.finalize_with(during_copy)
            self.assertIn("ignored", result)
            self.assertEqual((content, files), ("original", ["A-GroupA.mkv"]))

    def test_finalize_still_replaces_without_the_setting(self):
        result, content, _ = self.finalize_with(None)
        self.assertEqual((result, content), ("done", "new"))


if __name__ == "__main__":
    unittest.main()
