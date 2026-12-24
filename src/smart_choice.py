"""Claude chooses the clip of the day for a viral_long_short channel (owner 2026-12-24, first used on channel_5 / Caitlin:
"Api ki supervision ... aur ziada se ziada koshish kro channel ko grow krny ki").

Before: the most viewed TikTok clip went up. That does not work here: of 7 Shorts one got 1.3M views, the other six (0.7M
to 3.4M views on TikTok) stopped at about 900, because half of the viewers swiped them away. TikTok views, likes and
shares per view were the same for the hit and the flops, so the numbers alone cannot choose. What differs is the opening
and the payoff, and that has to be looked at.

Now: 1. clips named in channels.yaml `next_clips` go first (e.g. the follow-up of a hit). 2. Otherwise the strongest unposted
clips are downloaded, their speech is written out, and Claude compares them in ONE call: frames from the first second on, the
words, the numbers, and what already worked or failed on this channel (`ai_lessons` + live views). Never an advert. No Claude =
no upload (owner rule 2026-12-19). Judged clips are remembered, so every day brings new candidates.
"""
import base64
import json
import logging
import math
import os
import sqlite3
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import db

logger = logging.getLogger(__name__)

MODEL = "claude-opus-5-5"
MIN_SCORE = 35
BLOCKED = 5            # this many failed downloads in a row = TikTok blocks the machine, not a bad clip
W_PRIOR, W_SCORE = 0.5, 0.015
NOT_WORTH = "Claude: not worth uploading"      # skips made by the old one-clip check: judged again, now against other clips
_RANKED: Dict[tuple, List[dict]] = {}           # (channel, kind) -> Claude's order, for this run only


def _con() -> sqlite3.Connection:
    con = sqlite3.connect(str(db._get_db_path()))
    con.execute("""CREATE TABLE IF NOT EXISTS smart_verdicts (
        channel_id TEXT, tiktok_video_id TEXT, is_promo INTEGER, ok INTEGER, score INTEGER, why TEXT, slot INTEGER,
        judged_at TEXT, PRIMARY KEY (channel_id, tiktok_video_id))""")
    return con


def _age(c: dict) -> float:
    return (time.time() - (c.get("timestamp") or 0)) / 86400


def prior(c: dict, kind: str) -> float:
    """A rough order of the clips before Claude looks (log10 scale). Shorts: weights measured 23 Dec 2026 on 166 uploads of
    our channel_7 (more TikTok views help, long clips do worse). A clip of the last month gets a small bonus."""
    v = max(1.0, float(c.get("view_count") or 1)) * (2.0 if _age(c) < 2 else 1.4 if _age(c) < 4 else 1.0)
    fresh = 0.3 if _age(c) <= 30 else 0.0
    if kind == "long":
        return 0.6 * math.log10(v) + fresh
    shares = ((c.get("repost_count") or 0) + 1) / v * 1000 if c.get("repost_count") is not None else 5.0
    return 0.436 * math.log10(v) - 0.566 * math.log10(max(3.0, float(c.get("duration") or 30))) \
        + 0.176 * math.log10(shares + 0.1) + fresh


def order(c: dict, kind: str, v: Optional[tuple]) -> float:
    """Who gets into today's comparison: the clips that scored best in an earlier comparison, and new ones (counted as 60)."""
    return W_PRIOR * prior(c, kind) + W_SCORE * (v[2] if v and v[2] is not None else 60)


def used_up(rows: List[tuple]) -> bool:
    """rows = (status, error_message) of one clip in posted_videos. True = never offer it again."""
    for status, err in rows:
        if status in ("uploaded", "failed_permanent", "pending_retry"):
            return True
        if status == "skipped" and not (err or "").startswith(NOT_WORTH):
            return True
    return False


def rejected(v: Optional[tuple], today: Optional[datetime] = None) -> bool:
    """v = (is_promo, ok, score, judged_at) of an earlier comparison."""
    if not v:
        return False
    days = ((today or datetime.utcnow()) - datetime.fromisoformat(v[3])).days
    return bool(v[0]) or (not v[1] and days < 60) or ((v[2] or 0) < MIN_SCORE and days < 45)


# ── what Claude sees ──────────────────────────────────────────────────────────
def _speech(path: Path, seconds: int) -> str:
    try:
        from . import transcribe
        with tempfile.TemporaryDirectory(prefix="say_") as tmp:
            wav = Path(tmp) / "a.wav"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(path), "-t", str(seconds), "-vn", "-ac", "1", "-ar",
                            "16000", str(wav)], check=True)
            segs, _ = transcribe._model().transcribe(str(wav), vad_filter=True, beam_size=1)
            return " ".join(f"[{s.start:.0f}s] {s.text.strip()}" for s in segs)[:1800]
    except Exception as exc:  # noqa: BLE001 - no text is not a reason to stop
        logger.warning("speech to text failed: %s", str(exc)[:120])
        return ""


def _pictures(path: Path, n: int, width: int = 300) -> List[dict]:
    """The first half second (that is what decides swipe or stay) and n-1 more, evenly spread to the end."""
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                               capture_output=True, text=True).stdout or 10)
    out = []
    with tempfile.TemporaryDirectory(prefix="pick_") as tmp:
        for i in range(n):
            t, f = (0.5 if i == 0 else dur * i / n + dur / n * 0.4), Path(tmp) / f"{i}.jpg"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(path), "-frames:v", "1", "-vf",
                            f"scale={width}:-2", "-q:v", "4", str(f)], check=True)
            out.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(f.read_bytes()).decode()}})
    return out


SYSTEM = """You choose which TikTok clip a YouTube channel uploads next. The channel reposts one creator's own clips. You see
several candidates: frames in order (the first one is half a second into the clip), the caption, what is said with times,
and the TikTok numbers. You also see what already worked and failed on this channel.

What decides on YouTube is not the TikTok view count. Strangers see the clip in the Shorts feed: (1) do they STAY in the
first two seconds, (2) do they watch to the end. Judge exactly these two things, the way a sceptical stranger scrolls.

For every candidate answer:
what_happens: one short sentence, the story and its payoff.
opening: what a stranger sees, reads and hears in the first 2 seconds, and why they would stay or swipe.
is_ad + ad_reason: true when the clip or caption mainly sells or shows off a brand's product, has a code, a link in bio, a
giveaway, or a paid partnership; also when you honestly cannot tell. A review of a meal or a place is not an advert.
ok_for_channel: false when it is off-season for today's date, breaks a channel rule, or cannot be understood alone.
stay_percent: your estimate of how many of 100 strangers stay instead of swiping (this channel: the hit 74, the flops 50-63).
watch_percent: your estimate of the average part of the clip that is watched (the hit 76, the flops 23-50).
viral_score 0-100: how likely the clip goes far with strangers. Use the whole scale; no two clips get the same score. A format
that already failed on this channel scores 25 or less, unless this clip clearly does something different.
why: one short sentence.
best: the number n of the clip to upload now. Never an advert, never one with ok_for_channel false."""

LONG_NOTE = """This time it is a LONG video (over 3 minutes), not a Short. Long videos of this channel are found mostly by viewers of
its Shorts who want more of this person. Read stay_percent as: how many of 100 viewers of our best Short would open and
start this one. Prefer the video that continues the theme of our best Shorts, starts fast and keeps people for many minutes."""

SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["clips", "best"],
    "properties": {
        "clips": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["n", "what_happens", "opening", "is_ad", "ad_reason", "ok_for_channel", "stay_percent",
                         "watch_percent", "viral_score", "why"],
            "properties": {"n": {"type": "integer"}, "what_happens": {"type": "string"}, "opening": {"type": "string"},
                           "is_ad": {"type": "boolean"}, "ad_reason": {"type": "string"},
                           "ok_for_channel": {"type": "boolean"}, "stay_percent": {"type": "integer"},
                           "watch_percent": {"type": "integer"}, "viral_score": {"type": "integer"},
                           "why": {"type": "string"}}}},
        "best": {"type": "integer"}}}


def _results(channel: dict) -> str:
    """Live views of the channel's own uploads. Missing key or network = the fixed lessons are enough."""
    key, uc = os.environ.get("YT_API_KEY"), channel.get("youtube_channel_id")
    if not key or not uc:
        return ""

    def get(path, **p):
        for i in range(3):
            try:
                with urllib.request.urlopen(f"https://www.googleapis.com/youtube/v3/{path}?" +
                                            urllib.parse.urlencode({**p, "key": key}), timeout=30) as r:
                    return json.load(r)
            except Exception as exc:  # noqa: BLE001
                err = type(exc).__name__                         # never log the url: it holds the key
                time.sleep(2 + 2 * i)
        raise RuntimeError(err)
    try:
        ids = [i["contentDetails"]["videoId"] for i in get("playlistItems", part="contentDetails", playlistId="UU" + uc[2:],
                                                           maxResults=40)["items"]]
        rows = []
        for v in get("videos", part="snippet,statistics,contentDetails", id=",".join(ids))["items"]:
            at = datetime.fromisoformat(v["snippet"]["publishedAt"].replace("Z", "+00:00"))
            h = (datetime.now(timezone.utc) - at).total_seconds() / 3600
            rows.append((int(v["statistics"].get("viewCount", 0)), f"{int(v['statistics'].get('viewCount', 0)):,} views after "
                         f"{h:.0f} h, {v['contentDetails']['duration'][2:]}: {v['snippet']['title'][:95]}"))
        return "RESULTS ON THIS CHANNEL:\n" + "\n".join(r[1] for r in sorted(rows, reverse=True))
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] channel results not available: %s", channel["id"], str(exc)[:80])
        return ""


def ask(channel: dict, kind: str, group: List[dict], results: str) -> List[dict]:
    """One Claude call over all candidates. Returns the usable ones, best first."""
    from . import claude_call
    facts = [f"TODAY: {date.today():%d %B %Y}. Upload: {'a LONG video' if kind == 'long' else 'a YouTube SHORT'}.",
             "CHANNEL: " + (channel.get("ai_audience") or channel.get("ai_niche") or "")[:900]]
    if channel.get("ai_lessons"):
        facts.append("LESSONS FROM THIS CHANNEL'S OWN NUMBERS:\n" + channel["ai_lessons"])
    if results:
        facts.append(results)
    if channel.get("ai_skip_rules"):
        facts.append("CHANNEL RULES (ok_for_channel false when broken): " + channel["ai_skip_rules"])
    if kind == "long":
        facts.append(LONG_NOTE)
    content = [{"type": "text", "text": "\n\n".join(facts)}]
    for n, c in enumerate(group, 1):
        content.append({"type": "text", "text": (
            f"CANDIDATE {n}\ncaption: {(c.get('description') or c.get('title') or '(none)')[:350]}\n{int(c.get('duration') or 0)} "
            f"seconds, on TikTok for {_age(c):.0f} days: {c.get('view_count') or 0:,} views, {c.get('like_count') or 0:,} likes, "
            f"{c.get('repost_count') or 0:,} shares, {c.get('comment_count') or 0:,} comments.\nsaid: {c.get('speech') or '(nothing or unknown)'}")})
        content += _pictures(c["file"], 5)
    d = claude_call.structured(SYSTEM, content, SCHEMA, model=MODEL, max_tokens=9000)
    seen, good = {r["n"]: r for r in d["clips"]}, []
    for n, c in enumerate(group, 1):
        r = seen.get(n)
        if not r:                                                # not judged = not uploaded
            continue
        c["verdict"], c["rank"] = r, W_PRIOR * prior(c, kind) + W_SCORE * r["viral_score"] + (0.05 if d["best"] == n else 0)
        logger.info("[%s] %s %s | score %s stay %s watch %s%s%s | %s views | %s | %s", channel["id"],
                    "BEST" if d["best"] == n else "    ", c["id"], r["viral_score"], r["stay_percent"], r["watch_percent"],
                    " AD (" + r["ad_reason"][:60] + ")" if r["is_ad"] else "", "" if r["ok_for_channel"] else " NOT OK",
                    f"{c.get('view_count') or 0:,}", (c.get("title") or "")[:45], r["why"][:150])
        if not r["is_ad"] and r["ok_for_channel"]:
            good.append(c)
    return sorted(good, key=lambda c: -c["rank"])


def save(con: sqlite3.Connection, cid: str, slot: int, group: List[dict]) -> None:
    with con:
        for c in group:
            v = c.get("verdict")
            if v:
                con.execute("INSERT OR REPLACE INTO smart_verdicts VALUES (?,?,?,?,?,?,?,?)",
                            (cid, c["id"], int(v["is_ad"]), int(v["ok_for_channel"]), v["viral_score"],
                             (v["ad_reason"] if v["is_ad"] else v["why"])[:300], slot, datetime.utcnow().isoformat()))


# ── the choice ────────────────────────────────────────────────────────────────
def pick(channel: Dict[str, Any], slot: int, kind: str, pool: List[dict], fits, is_ad_caption,
         exclude_ids: set) -> Optional[Dict[str, Any]]:
    """The clip to upload now (with "file", "speech" and "smart": True), or None when nothing is left.
    fits(clip) and is_ad_caption(text) come from the channel runner."""
    from .channel_runner import DOWNLOADS_DIR
    from .tiktok_downloader import cleanup_download, download_video
    cid, dry, folder = channel["id"], bool(channel.get("_dry_run")), DOWNLOADS_DIR / channel["id"]
    say = 80 if kind == "long" else 180
    left = [c for c in _RANKED.get((cid, kind), []) if c["id"] not in exclude_ids]
    if left:                                                     # the first choice failed in this run: Claude's next one
        return left[0]
    con = _con()
    try:
        rows: Dict[str, List[tuple]] = {}
        for t, s, e in con.execute("SELECT tiktok_video_id, status, error_message FROM posted_videos WHERE channel_id=?", (cid,)):
            rows.setdefault(t, []).append((s, e))
        by_id = {c["id"]: c for c in pool}

        trial = dry and os.environ.get("IGNORE_PLANNED") == "true"      # a trial run may look past the planned clips
        for p in [] if trial else (channel.get("next_clips") or {}).get(kind) or []:
            i = str(p["id"])
            if i in exclude_ids or i not in by_id or any(s in ("uploaded", "failed_permanent") for s, _ in rows.get(i, [])):
                continue
            f = download_video(by_id[i]["url"], i, folder)
            if not f:
                logger.warning("[%s] planned clip %s did not download - choosing another one today", cid, i)
                continue
            logger.info("[%s] slot %d: planned %s %s | %s", cid, slot, kind, i, (by_id[i].get("title") or "")[:80])
            return {**by_id[i], "file": f, "speech": _speech(Path(f), say), "smart": True, "note": p.get("note")}

        seen = {r[0]: r[1:] for r in con.execute("SELECT tiktok_video_id, is_promo, ok, score, judged_at FROM smart_verdicts "
                                                 "WHERE channel_id=?", (cid,))}
        cands = [c for c in pool if c["id"] not in exclude_ids and fits(c) and not used_up(rows.get(c["id"], []))
                 and not rejected(seen.get(c["id"])) and not is_ad_caption(f"{c.get('title') or ''} {c.get('description') or ''}")]
        cands.sort(key=lambda c: -order(c, kind, seen.get(c["id"])))
        want = int(channel.get("smart_candidates", 8)) if kind == "short" else int(channel.get("smart_candidates_long", 5))
        logger.info("[%s] slot %d (%s): Claude chooses, %d clips allowed", cid, slot, kind, len(cands))
        results, weak = _results(channel), []
        for _ in range(2):
            group, in_a_row = [], 0
            while cands and len(group) < want and in_a_row < BLOCKED:
                c = cands.pop(0)
                f = download_video(c["url"], c["id"], folder)
                in_a_row = 0 if f else in_a_row + 1
                if f:
                    group.append({**c, "file": f, "speech": _speech(Path(f), say)})
                time.sleep(1)
            if not group:
                if in_a_row >= BLOCKED:
                    raise RuntimeError("TikTok blocks the downloads on this machine - the retry run gets a fresh one")
                break
            try:
                ranked = ask(channel, kind, group, results)
            except RuntimeError as exc:
                raise RuntimeError(f"Claude unavailable - no upload without AI supervision: {str(exc)[:200]}") from exc
            if not dry:
                save(con, cid, slot, group)
            strong = [c for c in ranked if c["verdict"]["viral_score"] >= MIN_SCORE]
            weak += [c for c in ranked if c not in strong]
            keep = strong[0]["id"] if strong else None
            for c in group:                                      # only the winner's file stays on the disk
                c["smart"] = True
                if c["id"] != keep:
                    cleanup_download(Path(c.pop("file")))
            if strong:
                _RANKED[(cid, kind)] = strong + weak
                break
        ranked = _RANKED.get((cid, kind)) or sorted(weak, key=lambda c: -c["rank"])
        if not ranked:
            return None
        _RANKED[(cid, kind)] = ranked
        c = ranked[0]
        logger.info("[%s] CHOSEN %s | score %s | %s | %s", cid, c["id"], c["verdict"]["viral_score"],
                    (c.get("title") or "")[:80], c["verdict"]["what_happens"][:180])
        return c
    finally:
        con.close()
