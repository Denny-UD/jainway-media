#!/usr/bin/env python3
"""Post today's queued item for one slot to Instagram, then to the Facebook Page.

  python publish.py am|pm            post the item due now, if any
  python publish.py am|pm --dry-run  check everything, post nothing

Reads queue/<IST date>-<slot>/ (meta.json, caption.txt, media files, served by GitHub Pages).
Writes posted/<same name>.json after posting; a slot that has that file is never posted again.
Writes issue.md when something needs the owner; the workflow files it as a GitHub issue.
Standard library only. Token: env IG_TOKEN, else macOS Keychain (account jainway, service instagram-token).
"""
import hashlib, json, os, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
API = "https://graph.facebook.com/v27.0/"
PAGES_URL = "https://denny-ud.github.io/jainway-media/"
IG_ID, IG_USERNAME = "17841476635150327", "jainway.daily"
IST = timezone(timedelta(hours=5, minutes=30))
AM_CUTOFF_HOUR = 12          # a morning post that has not gone out by noon IST is skipped
LOW_QUEUE_DAYS = 3           # warn when fewer future days than this are queued
TAGS, CAPTION_MAX = 5, 600


class HttpError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message); self.code = code


class Stop(Exception):
    """Something the owner must see. Nothing (more) is posted."""


def token():
    if os.environ.get("IG_TOKEN"):
        return os.environ["IG_TOKEN"]
    r = subprocess.run(["security", "find-generic-password", "-a", "jainway", "-s", "instagram-token", "-w"],
                       capture_output=True, text=True)
    if r.returncode:
        raise Stop("No token: set IG_TOKEN or save it in Keychain.")
    return r.stdout.strip()


def real_http(method, path, data=None, auth=None):
    """One Graph API call. The token goes only in the Authorization header."""
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    req = urllib.request.Request(API + path, data=body, method=method,
                                 headers={"Authorization": "Bearer " + (auth or token())})
    try:
        return json.load(urllib.request.urlopen(req, timeout=120))
    except urllib.error.HTTPError as e:
        err = json.load(e).get("error", {})
        raise HttpError(f"{path.split('?')[0]}: {err.get('message')}", err.get("code")) from None


def caption_ok(text):
    tags = [w for w in text.split() if w.startswith("#")]
    if len(tags) != TAGS or len(text) > CAPTION_MAX:
        raise Stop(f"Caption has {len(tags)} hashtags and {len(text)} characters; needs {TAGS} and at most {CAPTION_MAX}.")


def load_item(folder):
    meta = json.loads((folder / "meta.json").read_text())
    if not meta.get("approved_by"):
        raise Stop(f"{folder.name} is not approved. Nothing was posted.")
    if meta.get("kind") not in ("carousel", "image", "reel"):
        raise Stop(f"{folder.name}: unknown kind {meta.get('kind')!r}.")
    for f in meta["files"]:
        if not (folder / f).exists():
            raise Stop(f"{folder.name}: missing {f}.")
    if meta["kind"] == "reel":
        got = hashlib.sha256((folder / meta["files"][0]).read_bytes()).hexdigest()
        if got != meta.get("sha256"):
            raise Stop(f"{folder.name}: reel.mp4 is not the file the owner approved. Nothing was posted.")
    if meta["kind"] == "carousel" and not 2 <= len(meta["files"]) <= 20:
        raise Stop(f"{folder.name}: a carousel needs 2 to 20 images.")
    text = (folder / "caption.txt").read_text().strip()
    caption_ok(text)
    return meta, text


def wait_ready(http, container, tries, every, sleep):
    for _ in range(tries):
        status = http("GET", f"{container}?fields=status_code").get("status_code")
        if status in ("FINISHED", "PUBLISHED"):
            return
        if status in ("ERROR", "EXPIRED"):
            raise Stop(f"Instagram container {container} is {status}. Nothing was posted.")
        sleep(every)
    raise Stop(f"Instagram container {container} was not ready in time. Nothing was posted.")


def post_instagram(http, meta, text, urls, sleep):
    kind = meta["kind"]
    if kind == "reel":
        c = http("POST", f"{IG_ID}/media", {"media_type": "REELS", "video_url": urls[0], "cover_url": urls[1],
                                            "caption": text, "share_to_feed": "true", "is_ai_generated": "true"})["id"]
        wait_ready(http, c, 40, 15, sleep)       # video processing: up to 10 minutes
    elif kind == "image":
        c = http("POST", f"{IG_ID}/media", {"image_url": urls[0], "caption": text})["id"]
        wait_ready(http, c, 20, 15, sleep)
    else:
        kids = [http("POST", f"{IG_ID}/media", {"image_url": u, "is_carousel_item": "true"})["id"] for u in urls]
        for k in kids:
            wait_ready(http, k, 20, 15, sleep)
        c = http("POST", f"{IG_ID}/media", {"media_type": "CAROUSEL", "children": ",".join(kids), "caption": text})["id"]
        wait_ready(http, c, 20, 15, sleep)
    media = http("POST", f"{IG_ID}/media_publish", {"creation_id": c})["id"]
    link = http("GET", f"{media}?fields=permalink").get("permalink")
    return media, link


def post_facebook(http, page_id, meta, text, urls):
    page_token = http("GET", f"{page_id}?fields=access_token")["access_token"]
    call = lambda method, path, data: http(method, path, data, auth=page_token)
    if meta["kind"] == "reel":
        return call("POST", f"{page_id}/videos", {"file_url": urls[0], "description": text})["id"]
    photos = [call("POST", f"{page_id}/photos", {"url": u, "published": "false"})["id"]
              for u in (urls if meta["kind"] == "carousel" else urls[:1])]
    data = {"message": text, **{f"attached_media[{i}]": json.dumps({"media_fbid": p}) for i, p in enumerate(photos)}}
    try:
        return call("POST", f"{page_id}/feed", data)["id"]
    except HttpError as e:
        if e.code != 1:          # Meta's intermittent "unknown error": one retry only
            raise
        return call("POST", f"{page_id}/feed", data)["id"]


def main(slot, now_utc=None, http=real_http, dry_run=False, root=ROOT, sleep=time.sleep, page_id=None):
    """Return 0 when posted or nothing is due, 1 on failure. Never posts a slot twice."""
    if slot not in ("am", "pm"):
        print(__doc__); return 1
    now = (now_utc or datetime.now(timezone.utc)).astimezone(IST)
    today, name = now.date(), f"{now.date().isoformat()}-{slot}"
    queue, posted = root / "queue", root / "posted"
    issues = []

    def report(msg):
        issues.append(msg); print(msg)

    def finish(code):
        if issues:
            (root / "issue.md").write_text(f"Publisher, slot {slot}, {now:%Y-%m-%d %H:%M} IST\n\n" +
                                           "\n".join(f"- {m}" for m in issues) + "\n")
        return code

    dated = sorted(p for p in queue.glob("*-*-*-*") if p.is_dir()) if queue.exists() else []
    done = {p.stem for p in posted.glob("*.json")} if posted.exists() else set()
    stale = [p.name for p in dated if p.name[:10] < today.isoformat() and p.name not in done]
    if stale:
        report(f"Not posted and now past (never posted late): {', '.join(stale)}. Run prepare.py on the Mac.")
    if len({p.name[:10] for p in dated if p.name[:10] > today.isoformat()}) < LOW_QUEUE_DAYS:
        report(f"Fewer than {LOW_QUEUE_DAYS} future days are queued. Run prepare.py on the Mac.")

    if name in done:
        print(f"{name} was already posted. Nothing to do."); return finish(0)
    folder = queue / name
    if not folder.is_dir():
        print(f"Nothing queued for {name}."); return finish(0)
    if slot == "am" and now.hour >= AM_CUTOFF_HOUR:
        report(f"{name} was due in the morning but the run started at {now:%H:%M} IST. Skipped and kept.")
        return finish(0)

    try:
        meta, text = load_item(folder)
        who = http("GET", f"{IG_ID}?fields=username").get("username")
        if who != IG_USERNAME:
            raise Stop(f"The token reaches {who!r}, not {IG_USERNAME}. Nothing was posted.")
    except (Stop, HttpError) as e:
        report(str(e) if isinstance(e, Stop) else f"Token or account check failed ({e}). Nothing was posted.")
        return finish(1)

    urls = [f"{PAGES_URL}queue/{name}/{f}" for f in meta["files"]]
    if dry_run:
        print(f"Dry run: would post {meta['kind']} {meta['source_id']} ({len(urls)} files). Nothing posted.")
        return finish(0)

    try:
        ig_media, link = post_instagram(http, meta, text, urls, sleep)
    except (Stop, HttpError) as e:
        report(f"Instagram failed for {name}: {e}"); return finish(1)
    result = {"slot": name, "source_id": meta["source_id"], "kind": meta["kind"],
              "ig_media_id": ig_media, "ig_permalink": link, "fb_post_id": None,
              "posted_at": now.isoformat(timespec="seconds")}
    posted.mkdir(exist_ok=True)
    (posted / f"{name}.json").write_text(json.dumps(result, indent=2) + "\n")   # recorded before Facebook
    print(f"Instagram: {link}")

    page_id = page_id or os.environ.get("FB_PAGE_ID")
    if page_id:
        try:
            result["fb_post_id"] = post_facebook(http, page_id, meta, text, urls)
            print(f"Facebook: {result['fb_post_id']}")
        except (HttpError, KeyError) as e:
            report(f"{name} is on Instagram but Facebook failed: {e}. Post it on the Page by hand.")
        (posted / f"{name}.json").write_text(json.dumps(result, indent=2) + "\n")
    else:
        report("FB_PAGE_ID is not set, so Facebook was skipped.")
    return finish(0)


if __name__ == "__main__":
    args = sys.argv[1:]
    sys.exit(main(args[0] if args else "", dry_run="--dry-run" in args))
