import hashlib, json, sys, tempfile, unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import publish

TAGS = "#Jainism #Jain #JainDharm #JainStories #JainWayDaily"
UTC = lambda *a: datetime(*a, tzinfo=timezone.utc)
MORNING = UTC(2027, 1, 5, 2, 7)       # 07:37 IST on 5 Jan
EVENING = UTC(2027, 1, 5, 14, 37)     # 20:07 IST on 5 Jan


class FakeHttp:
    def __init__(self, username="jainway.daily", fail=None):
        self.calls, self.username, self.fail, self.n = [], username, fail or {}, 0

    def __call__(self, method, path, data=None, auth=None):
        self.calls.append((method, path, data))
        for key, err in self.fail.items():
            if key in path:
                raise err
        if path.endswith("?fields=username"):
            return {"username": self.username}
        if "status_code" in path:
            return {"status_code": "FINISHED"}
        if "permalink" in path:
            return {"permalink": "https://instagram.com/p/x"}
        if path.endswith("?fields=access_token"):
            return {"access_token": "PAGE"}
        self.n += 1
        return {"id": f"id{self.n}"}

    def posts(self, part):
        return [c for c in self.calls if c[0] == "POST" and part in c[1]]


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(); self.root = Path(self.dir.name)
        for d in ("2027-01-06", "2027-01-07", "2027-01-08"):        # keep the queue healthy by default
            self.queue(f"{d}-am")

    def tearDown(self):
        self.dir.cleanup()

    def queue(self, name, kind="carousel", approved="owner", caption=f"A lesson.\n\n{TAGS}", sha=None):
        f = self.root / "queue" / name; f.mkdir(parents=True)
        files = {"carousel": ["1.jpg", "2.jpg"], "image": ["1.jpg"], "reel": ["reel.mp4", "cover.jpg"]}[kind]
        for x in files:
            (f / x).write_bytes(b"data-" + x.encode())
        meta = {"kind": kind, "source_id": "07-elephant-and-hare", "approved_by": approved, "files": files}
        if kind == "reel":
            meta["sha256"] = sha or hashlib.sha256(b"data-reel.mp4").hexdigest()
        (f / "meta.json").write_text(json.dumps(meta)); (f / "caption.txt").write_text(caption)
        return f

    def run_(self, slot, now, http, **kw):
        return publish.main(slot, now, http, root=self.root, sleep=lambda s: None, page_id=kw.pop("page_id", "PG"), **kw)

    def issue(self):
        p = self.root / "issue.md"
        return p.read_text() if p.exists() else ""

    def test_posts_due_am_carousel_to_instagram_then_facebook(self):
        self.queue("2027-01-05-am"); http = FakeHttp()
        self.assertEqual(self.run_("am", MORNING, http), 0)
        self.assertEqual(len(http.posts("/media_publish")), 1)
        self.assertEqual(len(http.posts("PG/photos")), 2)
        self.assertEqual(len(http.posts("PG/feed")), 1)
        result = json.loads((self.root / "posted/2027-01-05-am.json").read_text())
        self.assertEqual(result["fb_post_id"], f"id{http.n}")
        self.assertIn("queue/2027-01-05-am/1.jpg", http.posts("17841476635150327/media")[0][2]["image_url"])

    def test_second_run_same_slot_posts_nothing(self):
        self.queue("2027-01-05-am"); self.run_("am", MORNING, FakeHttp())
        http = FakeHttp()
        self.assertEqual(self.run_("am", MORNING, http), 0)
        self.assertEqual(http.posts("/media"), [])

    def test_am_after_noon_ist_is_skipped_and_reported(self):
        self.queue("2027-01-05-am"); http = FakeHttp()
        self.assertEqual(self.run_("am", UTC(2027, 1, 5, 7, 0), http), 0)   # 12:30 IST
        self.assertEqual(http.posts("/media"), [])
        self.assertIn("Skipped and kept", self.issue())

    def test_past_dated_item_never_posted(self):
        self.queue("2027-01-04-pm"); http = FakeHttp()
        self.assertEqual(self.run_("pm", EVENING, http), 0)
        self.assertEqual(http.posts("/media"), [])
        self.assertIn("2027-01-04-pm", self.issue())

    def test_wrong_account_or_bad_token_posts_nothing(self):
        self.queue("2027-01-05-am")
        for http in (FakeHttp(username="someone.else"),
                     FakeHttp(fail={"?fields=username": publish.HttpError("token revoked", 190)})):
            self.assertEqual(self.run_("am", MORNING, http), 1)
            self.assertEqual(http.posts("/media"), [])
            self.assertIn("Nothing was posted", self.issue())

    def test_reel_sets_media_type_reels_and_ai_flag(self):
        self.queue("2027-01-05-pm", kind="reel"); http = FakeHttp()
        self.assertEqual(self.run_("pm", EVENING, http), 0)
        data = http.posts("17841476635150327/media")[0][2]
        self.assertEqual((data["media_type"], data["is_ai_generated"]), ("REELS", "true"))
        self.assertTrue(data["cover_url"].endswith("cover.jpg"))
        self.assertEqual(len(http.posts("PG/videos")), 1)

    def test_reel_that_changed_after_approval_refused(self):
        self.queue("2027-01-05-pm", kind="reel", sha="0" * 64); http = FakeHttp()
        self.assertEqual(self.run_("pm", EVENING, http), 1)
        self.assertEqual(http.posts("/media"), [])

    def test_unapproved_meta_refused(self):
        self.queue("2027-01-05-am", approved=""); http = FakeHttp()
        self.assertEqual(self.run_("am", MORNING, http), 1)
        self.assertEqual(http.posts("/media"), [])
        self.assertIn("not approved", self.issue())

    def test_bad_caption_refused(self):
        self.queue("2027-01-05-am", caption="No tags at all."); http = FakeHttp()
        self.assertEqual(self.run_("am", MORNING, http), 1)
        self.assertEqual(http.posts("/media"), [])

    def test_facebook_failure_keeps_instagram_result(self):
        self.queue("2027-01-05-am"); http = FakeHttp(fail={"PG/feed": publish.HttpError("boom", 2)})
        self.assertEqual(self.run_("am", MORNING, http), 0)
        result = json.loads((self.root / "posted/2027-01-05-am.json").read_text())
        self.assertEqual(result["ig_media_id"], "id4")
        self.assertIsNone(result["fb_post_id"])
        self.assertIn("Facebook failed", self.issue())

    def test_low_queue_warns(self):
        for d in ("2027-01-07", "2027-01-08"):
            for p in (self.root / "queue" / f"{d}-am").iterdir(): p.unlink()
            (self.root / "queue" / f"{d}-am").rmdir()
        self.queue("2027-01-05-am"); http = FakeHttp()
        self.assertEqual(self.run_("am", MORNING, http), 0)
        self.assertEqual(len(http.posts("/media_publish")), 1)
        self.assertIn("Fewer than 3 future days", self.issue())

    def test_dry_run_posts_nothing(self):
        self.queue("2027-01-05-am"); http = FakeHttp()
        self.assertEqual(self.run_("am", MORNING, http, dry_run=True), 0)
        self.assertEqual([c for c in http.calls if c[0] == "POST"], [])
        self.assertFalse((self.root / "posted").exists())


if __name__ == "__main__":
    unittest.main()
