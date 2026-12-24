"""python test_episode.py   offline checks of episode.py (no network, no Claude; needs ffmpeg for the join)."""
import subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).parent))
TMP = Path(tempfile.mkdtemp())
from src import db, smart_choice as sc                                             # noqa: E402
db._get_db_path = lambda: TMP / "t.db"
import episode as ep                                                                # noqa: E402

CH = {"id": "c", "tiktok_username": "u", "ad_words": "momcozy", "episode": {"clip_min_seconds": 100, "clip_max_seconds": 900}}
clip = lambda i, s=400, v=200_000, t="shift vlog": {"id": str(i), "duration": s, "view_count": v, "title": t, "url": "u", "timestamp": 1}  # noqa: E731


class T(unittest.TestCase):
    def setUp(self):
        for f in TMP.glob("t.db*"):
            f.unlink()
        db.init_db()

    def test_plan_limits(self):
        C = {str(i): clip(i) for i in range(1, 8)}
        self.assertIsNone(ep.problem(["1", "2", "3"], C, 900, 1500))
        self.assertIn("total", ep.problem(["1", "2"], C, 900, 1500)); self.assertIn("repeated", ep.problem(["1", "1", "2"], C, 900, 1500))
        self.assertIn("list", ep.problem(["1", "99", "2"], C, 900, 1500)); self.assertIn("clips", ep.problem(["1"], {"1": clip(1, 1000)}, 900, 1500))

    def test_usable(self):
        con = sc._con(); db.mark_uploaded("c", "2", "yt"); db.mark_skipped("c", clip(3), reason="advert / sponsored clip (Claude)")
        db.mark_skipped("c", clip(4), reason="Claude: not worth uploading - too close to another one")
        with con:
            con.execute("INSERT INTO smart_verdicts VALUES ('c','5',1,1,0,'ad',1,'2026-12-24T00:00:00')")
        live = [clip(1), clip(2), clip(3), clip(4), clip(5), clip(6, 60), clip(7, v=50_000), clip(8, t="MOMCOZY sale")]
        with mock.patch.object(ep, "get_profile_videos", lambda u, end=None: live), mock.patch.object(ep.cr, "_source_catalog", lambda c, u: []):
            self.assertEqual(sorted(c["id"] for c in ep.usable(CH, con, 100_000)), ["1", "4"])
            self.assertEqual(sorted(c["id"] for c in ep.usable(CH, con, 40_000)), ["1", "4", "7"])
        con.close()

    def test_chapters_and_description(self):
        c = ep.chapters(["The salty beef stew", "Dessert run", "Night shift"], [0, 321.4, 700.9])
        self.assertEqual(c, "0:00 The salty beef stew\n5:21 Dessert run\n11:40 Night shift")
        d = ep.with_chapters("I rate it all.\nSubscribe!\n#midwife #hospitalfood", c)
        self.assertTrue(d.startswith("I rate it all.") and d.endswith("#midwife #hospitalfood") and "\n\n0:00 The" in d)
        self.assertTrue(ep.with_chapters("No tags here.", c).endswith("Night shift"))

    def test_join(self):
        a, b = TMP / "a.mp4", TMP / "b.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=720x1280:r=30:d=3", "-f", "lavfi", "-i", "sine=440:d=3", "-c:v", "libx264", "-c:a", "aac", "-shortest", str(a)], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=576x1024:r=60:d=2", "-c:v", "libx264", str(b)], check=True)
        sec, starts = ep.join([a, b], TMP / "out.mp4"); i = ep.probe(TMP / "out.mp4")
        self.assertAlmostEqual(sec, 5, delta=0.3); self.assertAlmostEqual(starts[1], 3, delta=0.15); self.assertEqual((i["w"], i["h"], i["audio"]), (720, 1280, True))


if __name__ == "__main__":
    unittest.main()
