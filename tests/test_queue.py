"""Queue order tests (0.8.1): 'Library order' puts whole libraries first, then biggest saving."""
import os
import sys
import tempfile
import unittest

os.environ.setdefault("LEANARR_DB", os.path.join(tempfile.mkdtemp(), "leanarr.db"))
os.environ["LEANARR_LIBRARIES"] = "/media/tv,/media/movies"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import leanarr as L  # noqa: E402


class QueueOrderTest(unittest.TestCase):
    def setUp(self):
        L.CONFIG["libraries"] = ["/media/tv", "/media/movies"]
        L.init_db()
        with L.db() as c:
            c.execute("delete from files")
            c.execute("delete from settings where key='library_order'")
            for path, est, uhd in (("/media/tv/Show/a.mkv", 900, 0), ("/media/movies/M/m.mkv", 100, 0),
                                   ("/media/movies-old/x.mkv", 5000, 0), ("/media/movies/U/u.mkv", 9999, 1)):
                c.execute("insert into files(path, status, est_saving, uhd) values (?, 'candidate', ?, ?)", (path, est, uhd))

    def set_order(self, v):
        with L.db() as c:
            c.execute("insert or replace into settings(key, value) values ('library_order', ?)", (v,))

    def test_default_is_biggest_saving(self):
        self.assertEqual(L.next_candidate()["path"], "/media/movies-old/x.mkv")

    def test_movies_first(self):
        self.set_order("/media/movies,/media/tv")
        self.assertEqual(L.next_candidate()["path"], "/media/movies/M/m.mkv")  # not movies-old (prefix needs '/')
        with L.db() as c:
            c.execute("update files set status='done' where path='/media/movies/M/m.mkv'")
        self.assertEqual(L.next_candidate()["path"], "/media/tv/Show/a.mkv")

    def test_4k_queue_unchanged(self):
        self.set_order("/media/tv")
        self.assertEqual(L.next_candidate(uhd=1)["path"], "/media/movies/U/u.mkv")

    def test_unknown_library_ignored_and_refused_on_save(self):
        self.set_order("/etc,/media/movies")
        self.assertEqual(L.library_order(), ["/media/movies"])
        msg = L.save_settings({"library_order": ["/etc"]})
        self.assertIn("not a library", msg)
        self.assertIn("Saved", L.save_settings({"library_order": ["/media/movies/ , /media/tv"]}))
        self.assertEqual(L.S("library_order"), "/media/movies,/media/tv")


if __name__ == "__main__":
    unittest.main()
