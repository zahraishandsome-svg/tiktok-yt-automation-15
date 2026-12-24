"""python test_smart_choice.py   offline checks of src/smart_choice.py (no network, no Claude)."""
import os, sys, tempfile, time, unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).parent))
TMP = tempfile.mkdtemp()
from src import db, smart_choice as sc, tiktok_downloader as td  # noqa: E402
db._get_db_path = lambda: Path(TMP) / "t.db"
CH = {"id": "c", "tiktok_username": "u", "smart_candidates": 3}


def clip(i, views=500_000, secs=40, days=100, **k):
    return {"id": str(i), "title": f"clip {i}", "url": f"http://t/{i}", "view_count": views, "duration": secs,
            "timestamp": time.time() - days * 86400, "like_count": 1, "comment_count": 1, "repost_count": 100, **k}


def verdict(score, ad=False, ok=True):
    return {"viral_score": score, "is_ad": ad, "ok_for_channel": ok, "stay_percent": 60, "watch_percent": 60, "why": "w",
            "ad_reason": "a", "what_happens": "h"}


class T(unittest.TestCase):
    def setUp(self):
        sc._RANKED.clear()
        for f in Path(TMP).glob("t.db*"):
            f.unlink()
        db.init_db()
        self.files, self.gone, self.asked = [], [], []

        def dl(url, i, folder):
            if i in self.gone:
                return None
            f = Path(TMP) / f"{i}.mp4"; f.write_bytes(b"x"); self.files.append(i); return f
        self.scores = {}

        def ask(channel, kind, group, results):
            self.asked.append([c["id"] for c in group])
            out = []
            for c in group:
                c["verdict"] = self.scores.get(c["id"], verdict(50)); c["rank"] = c["verdict"]["viral_score"]
                if not c["verdict"]["is_ad"] and c["verdict"]["ok_for_channel"]:
                    out.append(c)
            return sorted(out, key=lambda c: -c["rank"])
        for p in (mock.patch.object(td, "download_video", dl), mock.patch.object(sc, "ask", ask), mock.patch.object(sc, "_speech", lambda p, s: "words"),
                  mock.patch.object(sc.time, "sleep", lambda s: None), mock.patch.object(sc, "_results", lambda c: "")):
            p.start(); self.addCleanup(p.stop)

    def pick(self, pool, ch=None, ex=(), kind="short"):
        return sc.pick(ch or CH, 2, kind, pool, lambda e: True, lambda t: "ADVERT" in t, set(ex))

    def test_best_score_wins_not_most_views(self):
        self.scores = {"1": verdict(20), "2": verdict(80), "3": verdict(40)}
        c = self.pick([clip(1, 5_000_000), clip(2, 200_000), clip(3)])
        self.assertEqual(c["id"], "2"); self.assertTrue(c["smart"] and Path(c["file"]).exists())
        self.assertFalse((Path(TMP) / "1.mp4").exists())            # the losers' files are gone

    def test_planned_clip_goes_first_even_if_skipped_before(self):
        db.mark_skipped("c", clip(9), reason="Claude: not worth uploading - part 2")
        ch = {**CH, "next_clips": {"short": [{"id": "9", "note": "n"}]}}
        c = self.pick([clip(1), clip(9)], ch)
        self.assertEqual((c["id"], c["note"], c["speech"]), ("9", "n", "words")); self.assertEqual(self.asked, [])

    def test_planned_clip_only_once(self):
        db.mark_uploaded("c", "9", "yt"); ch = {**CH, "next_clips": {"short": [{"id": "9"}]}}
        self.assertEqual(self.pick([clip(1), clip(9)], ch)["id"], "1")

    def test_planned_clip_not_downloadable(self):
        self.gone = ["9"]; ch = {**CH, "next_clips": {"short": [{"id": "9"}]}}
        self.assertEqual(self.pick([clip(1), clip(9)], ch)["id"], "1")

    def test_uploaded_advert_and_judged_are_left_out(self):
        db.mark_uploaded("c", "1", "yt"); db.mark_skipped("c", clip(2), reason="advert / sponsored clip (Claude)")
        pool = [clip(1), clip(2), clip(3, title="ADVERT"), clip(4)]
        self.assertEqual(self.pick(pool)["id"], "4"); self.assertEqual(self.asked, [["4"]])
        sc._RANKED.clear(); self.scores = {}
        self.assertEqual(self.pick(pool)["id"], "4")                # judged well, still not uploaded: may be asked again

    def test_old_not_worth_skip_is_judged_again(self):
        db.mark_skipped("c", clip(1), reason="Claude: not worth uploading - part 2")
        self.assertEqual(self.pick([clip(1)])["id"], "1")

    def test_weak_group_then_second_group(self):
        self.scores = {str(i): verdict(10) for i in (1, 2, 3)}; self.scores["4"] = verdict(70)
        pool = [clip(i, 4_000_000 - i * 1_000_000 + 1) for i in (1, 2, 3)] + [clip(4, 100_000)]
        self.assertEqual(self.pick(pool)["id"], "4"); self.assertEqual(len(self.asked), 2)

    def test_only_weak_clips_best_one_still_goes(self):
        self.scores = {"1": verdict(10), "2": verdict(20)}
        self.assertEqual(self.pick([clip(1), clip(2)])["id"], "2")

    def test_adverts_never(self):
        self.scores = {"1": verdict(90, ad=True), "2": verdict(90, ok=False)}
        self.assertIsNone(self.pick([clip(1), clip(2)]))

    def test_next_choice_in_the_same_run_without_a_new_call(self):
        self.scores = {"1": verdict(80), "2": verdict(60)}
        pool = [clip(1), clip(2)]; self.assertEqual(self.pick(pool)["id"], "1")
        self.assertEqual(self.pick(pool, ex=["1"])["id"], "2"); self.assertEqual(len(self.asked), 1)

    def test_blocked_machine_is_an_error(self):
        self.gone = [str(i) for i in range(9)]
        with self.assertRaises(RuntimeError):
            self.pick([clip(i) for i in range(9)])

    def test_trial_run_keeps_no_verdicts(self):
        self.pick([clip(1)], {**CH, "_dry_run": True})
        self.assertEqual(sc._con().execute("select count(*) from smart_verdicts").fetchone()[0], 0)
        sc._RANKED.clear(); self.pick([clip(1)]); self.assertEqual(sc._con().execute("select count(*) from smart_verdicts").fetchone()[0], 1)

    def test_rejected(self):
        now = datetime(2026, 12, 24); ago = lambda d: (now - timedelta(days=d)).isoformat()  # noqa: E731
        self.assertTrue(sc.rejected((1, 1, 90, ago(400)), now)); self.assertTrue(sc.rejected((0, 1, 20, ago(10)), now))
        self.assertFalse(sc.rejected((0, 1, 20, ago(50)), now)); self.assertTrue(sc.rejected((0, 0, 90, ago(10)), now))
        self.assertFalse(sc.rejected((0, 1, 60, ago(1)), now)); self.assertFalse(sc.rejected(None))

    def test_known_good_clip_gets_into_the_group(self):
        con = sc._con(); now = datetime.utcnow().isoformat()
        with con:
            con.execute("INSERT INTO smart_verdicts VALUES ('c','7',0,1,90,'good',0,?)", (now,))
            con.execute("INSERT INTO smart_verdicts VALUES ('c','1',0,1,36,'meh',0,?)", (now,))
        self.pick([clip(1, 5_000_000), clip(2), clip(3), clip(4), clip(7, 100_000)])
        self.assertIn("7", self.asked[0]); self.assertNotIn("1", self.asked[0])

    def test_prior(self):
        self.assertGreater(sc.prior(clip(1, 3_000_000), "short"), sc.prior(clip(2, 100_000), "short"))
        self.assertGreater(sc.prior(clip(1, secs=20), "short"), sc.prior(clip(2, secs=170), "short"))
        self.assertGreater(sc.prior(clip(1, days=5), "long"), sc.prior(clip(2, days=300), "long"))


if __name__ == "__main__":
    unittest.main()
