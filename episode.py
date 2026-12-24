#!/usr/bin/env python3
"""One long EPISODE a day instead of one short vlog (owner 2026-12-24: "hmara criteria long se poora hoga").

YouTube asks for 4,000 public watch hours. The single vlogs of 3-8 minutes had 20-46 views and 1-4 minutes per viewer. In
this niche (145 long videos since June, checked 24 Dec 2026) videos of 10+ minutes had about 580 views in the median, those of
3-10 minutes about 150. So 3-5 of the creator's own vlogs on ONE theme (or part 1 + part 2 of one shift) are joined to an
episode of 15-25 minutes with chapters.

  1. Claude plans the episode from the list of unused vlogs (captions, lengths, views, dates).
  2. The originals are downloaded and written out; Claude checks every clip (advert? channel rules?), names the chapters and
     writes title + description from what is really said. A clip that fails is dropped, or the plan is made once more.
  3. ffmpeg joins them (same frame, 30 fps, even loudness), normal upload, thumbnail by thumbnails.py from the best clip.
No Claude = no upload. No sensible episode = the single long video as before (run.py --slot 1).

  python episode.py --channel channel_5 --slot 1 [--dry-run]
"""
import argparse
import base64
import json
import logging
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from src import ai_metadata, channel_runner as cr, db, smart_choice as sc, transcribe                # noqa: E402
from src.claude_call import structured                                                              # noqa: E402
from src.config import load_config                                                                  # noqa: E402
from src.tiktok_downloader import download_video, get_profile_videos                                # noqa: E402

log = logging.getLogger("episode")
PLAN_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["possible", "theme", "clip_ids", "best_clip", "reason"],
               "properties": {"possible": {"type": "boolean"}, "theme": {"type": "string"}, "best_clip": {"type": "string"},
                              "clip_ids": {"type": "array", "items": {"type": "string"}}, "reason": {"type": "string"}}}
PLAN = """You plan ONE long YouTube episode from a creator's own TikTok vlogs. You get the unused vlogs: id, length, views, date and
the creator's caption. Viewers must feel that they watch one video, not a pile of clips.

- One theme or one continuing story: parts 1 and 2 of the same shift belong together and in order; otherwise several vlogs of the
  same kind (hospital food reviews, 24-hour shifts, evenings at home with two little kids). Never mix kinds.
- The total length must lie between the two limits. Use as few clips as possible, 5 at most.
- Prefer clips with many views. The first clip decides whether people stay: put the strongest one first, unless the parts of a
  story need another order. Several vlogs of one story line go from older to newer.
- Never an advert or product push (pump, monitor, hair tool, codes, discounts), a health or politics debate, or something that is
  out of season for today's date.
- best_clip = the id whose pictures suit the thumbnail best. possible = false when no good episode can be made."""

CHECK_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["clips", "title", "description"],
                "properties": {"clips": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False, "required": ["n", "what_happens", "is_ad", "ok", "why", "chapter"],
                    "properties": {"n": {"type": "integer"}, "what_happens": {"type": "string"}, "is_ad": {"type": "boolean"},
                                   "ok": {"type": "boolean"}, "why": {"type": "string"}, "chapter": {"type": "string"}}}},
                    "title": {"type": "string"}, "description": {"type": "string"}}}
CHECK = """You check and write the texts of one long YouTube episode made of several vlogs of the same creator, in playing order. You
see a few frames of every clip and what is said in it (automatic text, small errors possible; it is the truth about the story).

For every clip: what_happens in one sentence. is_ad: true when a good part of it sells or praises a brand's product, has a code or
a link in bio, or is a paid partnership; a meal review, or using a breast pump without selling it, is not an advert. ok: false when
it breaks a CHANNEL RULE. chapter: the chapter name, 2-6 words, concrete, no numbers in front (e.g. "The salty beef stew").

title: for the WHOLE episode, in the style of the CHANNEL NICHE (long title), 45-90 characters, built on the most curious TRUE
detail of the first or strongest clip; you may say what the episode is (e.g. "3 HOSPITAL SHIFTS, EVERY MEAL RATED"). It must be
right for the whole episode: count correctly, promise nothing that does not happen.
description: first person, 2-4 short lines of what happens, one line that invites comments and subscribing, last line 5
hashtags. No chapter list (it is added), no links, no codes, no patient details, under 700 characters."""


def usable(channel, con, floor):
    """Unused vlogs, newest data first: live list over the saved catalog."""
    user = channel["tiktok_username"]
    pool = {e["id"]: e for e in cr._source_catalog(channel, user)}
    live = get_profile_videos(user, end=None)
    if live is None and not pool:
        raise RuntimeError(f"TikTok listing failed for @{user}")
    for e in live or []:
        i = str(e["id"])
        pool[i] = {**pool.get(i, {}), **{k: v for k, v in e.items() if v is not None}, "id": i}
    rows = {}
    for t, s, e in con.execute("SELECT tiktok_video_id, status, error_message FROM posted_videos WHERE channel_id=?", (channel["id"],)):
        rows.setdefault(t, []).append((s, e))
    bad = {r[0] for r in con.execute("SELECT tiktok_video_id FROM smart_verdicts WHERE channel_id=? AND (is_promo=1 OR ok=0)", (channel["id"],))}
    cfg = channel["episode"]
    return [c for c in pool.values() if cfg["clip_min_seconds"] <= (c.get("duration") or 0) <= cfg["clip_max_seconds"]
            and (c.get("view_count") or 0) >= floor and c["id"] not in bad and not sc.used_up(rows.get(c["id"], []))
            and not cr._caption_is_ad(channel, f"{c.get('title') or ''} {c.get('description') or ''}")]


def problem(ids, clips, lo, hi):
    """What is wrong with Claude's plan (None = fine)."""
    if len(set(ids)) != len(ids) or any(i not in clips for i in ids):
        return "ids repeated or not in the list"
    total = sum(clips[i]["duration"] for i in ids)
    if not 2 <= len(ids) <= 5:
        return f"{len(ids)} clips"
    return None if lo <= total <= hi else f"total {total:.0f} s, must be {lo}-{hi} s"


def plan(channel, clips, lo, hi, past):
    lines = [f"{c['id']} | {int(c['duration'])} s | {c.get('view_count') or 0:,} views | {datetime.utcfromtimestamp(c.get('timestamp') or 0):%Y-%m-%d} | "
             f"{(c.get('description') or c.get('title') or '').replace(chr(10), ' ')[:230]}" for c in sorted(clips.values(), key=lambda c: c.get("timestamp") or 0)]
    text = (f"TODAY: {date.today():%d %B %Y}\nCHANNEL: {channel.get('ai_audience') or ''}\nLimits for the total length: {lo}-{hi} s.\n"
            + (f"LESSONS:\n{channel['ai_lessons']}\n" if channel.get("ai_lessons") else "")
            + "CHANNEL RULES: " + (channel.get("ai_skip_rules") or "") + "\n"
            + ("EPISODES ALREADY MADE: " + " / ".join(past) + "\n" if past else "") + "\nUNUSED VLOGS:\n" + "\n".join(lines))
    note = ""
    for _ in range(3):
        d = structured(PLAN, text + note, PLAN_SCHEMA, model=sc.MODEL, max_tokens=5000)
        if not d["possible"]:
            log.info("no episode possible: %s", d["reason"][:300])
            return None
        wrong = problem(d["clip_ids"], clips, lo, hi)
        log.info("plan: %s | %s | %s%s", d["theme"][:120], d["clip_ids"], d["reason"][:300], f" | WRONG: {wrong}" if wrong else "")
        if not wrong:
            return d
        note = f"\n\nYour last answer {d['clip_ids']} was not valid: {wrong}. Add up the lengths again."
    return None


def check(channel, group, past):
    content = [{"type": "text", "text": f"TODAY: {date.today():%d %B %Y}\nCHANNEL NICHE: {channel.get('ai_niche') or ''}\nCHANNEL RULES: {channel.get('ai_skip_rules') or ''}\n"
                + ("Titles already used (write a clearly different one): " + " / ".join(past) if past else "")}]
    for n, c in enumerate(group, 1):
        content.append({"type": "text", "text": f"CLIP {n}, {int(c['duration'])} s, caption: {(c.get('description') or c.get('title') or '')[:300]}\nsaid:\n{c['said'][:7000]}"})
        with tempfile.TemporaryDirectory(prefix="ep_") as tmp:
            for f in ai_metadata._frames(Path(c["file"]), Path(tmp), 4, 320):
                content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(f.read_bytes()).decode()}})
    return structured(CHECK, content, CHECK_SCHEMA, model=sc.MODEL, max_tokens=6000)


def probe(path):
    d = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height", "-show_entries", "format=duration",
                                   "-of", "json", str(path)], capture_output=True, text=True).stdout or "{}")
    v = next((s for s in d.get("streams", []) if s.get("codec_type") == "video"), {})
    return {"w": v.get("width") or 0, "h": v.get("height") or 0, "audio": any(s.get("codec_type") == "audio" for s in d.get("streams", [])),
            "dur": float(d.get("format", {}).get("duration") or 0)}


def join(files, out):
    """Clips in order: one 9:16 frame, 30 fps, 48 kHz stereo at an even loudness. Every clip becomes its own part first (memory)."""
    infos = [probe(f) for f in files]
    h = min(1920, max(i["h"] for i in infos)); h -= h % 2; w = (h * 9 // 16) // 2 * 2
    parts, starts, t = [], [], 0.0
    for n, (f, i) in enumerate(zip(files, infos)):
        p = Path(out).with_name(f"part{n}.mp4")
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(f)] + ([] if i["audio"] else ["-f", "lavfi", "-t", f"{i['dur']:.2f}", "-i", "anullsrc=r=48000:cl=stereo"])
        subprocess.run(cmd + ["-map", "0:v:0", "-map", "0:a:0" if i["audio"] else "1:a:0", "-vf",
                              f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps=30,setsar=1,format=yuv420p",
                              "-af", ("loudnorm=I=-15:TP=-1.5:LRA=11," if i["audio"] else "") + "aresample=48000,aformat=channel_layouts=stereo",
                              "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-g", "60", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-shortest", str(p)], check=True)
        starts.append(t); t += probe(p)["dur"]; parts.append(p)
    lst = Path(out).with_name("list.txt"); lst.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", "-movflags", "+faststart", str(out)], check=True)
    return probe(out)["dur"], starts


def chapters(names, starts):
    return "\n".join(f"{int(s // 60)}:{int(s % 60):02d} {n.strip()[:60]}" for n, s in zip(names, starts))


def with_chapters(desc, chap):
    """The hashtag line stays last."""
    lines = desc.strip().splitlines()
    tags = lines.pop() if lines and lines[-1].lstrip().startswith("#") else ""
    return ("\n".join(lines).strip() + "\n\n" + chap + ("\n\n" + tags if tags else "")).strip()


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--channel", required=True); ap.add_argument("--slot", type=int, default=1); ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", stream=sys.stdout)
    for n in ("httpx", "urllib3", "googleapiclient", "faster_whisper"):
        logging.getLogger(n).setLevel(logging.WARNING)
    cfg = load_config(); dry = a.dry_run or bool(cfg.get("dry_run")); ch = next(c for c in cfg["channels"] if c["id"] == a.channel); ep = ch["episode"]
    db.init_db(); con = sc._con()
    con.execute("CREATE TABLE IF NOT EXISTS episodes (youtube_video_id TEXT PRIMARY KEY, channel_id TEXT, parts TEXT, theme TEXT, title TEXT, seconds REAL, made_at TEXT)"); con.commit()
    if not dry and db.slot_already_ran(a.channel, a.slot):
        log.info("[%s] slot %d already done today", a.channel, a.slot); return 0
    run_id = None if dry else db.start_run(a.channel, a.slot)

    def finish(status, err=None, n=0):
        if run_id:
            db.finish_run(run_id, status, videos_uploaded=n, error_message=err)
    try:
        lo, hi = int(ep["min_minutes"] * 60), int(ep["max_minutes"] * 60)
        clips = {c["id"]: c for c in usable(ch, con, ep["floor_views"])}
        if sum(c["duration"] for c in clips.values()) < 2 * hi:                  # the strong ones are used up: the next level joins
            clips = {c["id"]: c for c in usable(ch, con, ep["floor_views"] * 0.4)}
        past = [f"{r[0]} ({r[1]})" for r in con.execute("SELECT title, theme FROM episodes WHERE channel_id=? ORDER BY made_at DESC LIMIT 30", (a.channel,))]
        titles = ai_metadata.recent_titles(db._get_db_path(), a.channel)
        log.info("[%s] %d unused vlogs, %.1f hours", a.channel, len(clips), sum(c["duration"] for c in clips.values()) / 3600)
        work = Path(tempfile.mkdtemp(prefix="episode_")); group = texts = None
        for attempt in range(3):
            p = plan(ch, clips, lo, hi, past)
            if not p:
                break
            group = []
            for i in p["clip_ids"]:
                f = download_video(clips[i]["url"], i, work)
                if not f:
                    log.warning("clip %s did not download", i); clips.pop(i); continue
                W = transcribe.words(f, i); group.append({**clips[i], "file": f, "said": transcribe.text(W)})
            if sum(c["duration"] for c in group) < lo * 0.7:
                group = None; continue
            texts = check(ch, group, titles); by_n = {r["n"]: r for r in texts["clips"]}; keep = []
            for n, c in enumerate(group, 1):
                r = by_n.get(n) or {"is_ad": True, "ok": False, "why": "not judged", "what_happens": "", "chapter": ""}
                c["chapter"] = r["chapter"]
                log.info("clip %d %s | ad=%s ok=%s | %s | %s", n, c["id"], r["is_ad"], r["ok"], r["what_happens"][:170], r["why"][:120])
                if r["is_ad"] or not r["ok"]:
                    clips.pop(c["id"], None)
                    if not dry:
                        with con:
                            con.execute("INSERT OR REPLACE INTO smart_verdicts VALUES (?,?,?,?,?,?,?,?)", (a.channel, c["id"], int(r["is_ad"]), int(r["ok"]), 0, r["why"][:300], a.slot, datetime.utcnow().isoformat()))
                else:
                    keep.append(c)
            if len(keep) == len(group):
                break
            group = None                                                          # texts were written for the full set: plan again without the bad clip
        if not group:
            log.info("[%s] no episode today - uploading a single long video instead", a.channel); finish("skipped", "no episode")
            from src.orchestrator import run_all_channels
            r = run_all_channels(config=cfg, slot=a.slot, channel_filter=a.channel, dry_run=dry)
            return 1 if any(x["status"] == "failed" for x in r) else 0

        out = work / "episode.mp4"; seconds, starts = join([c["file"] for c in group], out)
        title, desc = texts["title"].strip()[:100], with_chapters(texts["description"], chapters([c["chapter"] for c in group], starts))
        best = next((c for c in group if c["id"] == p["best_clip"]), group[0])
        log.info("[%s] EPISODE %.1f min, %d clips, %.0f MB | %s\n%s", a.channel, seconds / 60, len(group), out.stat().st_size / 1048576, title, desc)
        if dry:
            logs = ROOT / "logs"; logs.mkdir(exist_ok=True)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(out), "-vf", "scale=202:360,fps=10", "-c:v", "libx264", "-preset", "veryfast", "-crf", "34", "-c:a", "aac", "-b:a", "32k", "-ac", "1", str(logs / "episode_preview.mp4")], check=True)
            log.info("DRY RUN - not uploading"); return 0
        yt = cr._upload_video(ch, best, out, False, a.slot, False, title_override=title, description_override=desc)
        if not yt:
            raise RuntimeError("upload returned no video id")
        log.info("[%s] SUCCESS: https://www.youtube.com/watch?v=%s", a.channel, yt)
        now = datetime.utcnow()
        for k, c in enumerate([best] + [c for c in group if c is not best]):       # the best clip first: thumbnails.py takes the first row
            db.mark_uploaded(a.channel, c["id"], yt, format_type="longform" if c is best else "merge", tiktok_url=c.get("url"), tiktok_title=c.get("title"), tiktok_timestamp=c.get("timestamp"))
            with con:
                con.execute("UPDATE posted_videos SET posted_at=? WHERE channel_id=? AND tiktok_video_id=? AND youtube_video_id=?", ((now + timedelta(seconds=k)).isoformat(), a.channel, c["id"], yt))
        with con:
            con.execute("INSERT OR REPLACE INTO episodes VALUES (?,?,?,?,?,?,?)", (yt, a.channel, json.dumps([c["id"] for c in group]), p["theme"], title, seconds, now.isoformat()))
            con.execute("INSERT OR REPLACE INTO ai_metadata VALUES (?,?,?,?,?)", (best["id"], a.channel, title, desc, now.isoformat()))
        from src import catalog
        catalog.record(db._get_db_path(), yt, a.channel, "merge", title, [{"id": c["id"], "caption": c.get("title"), "url": c.get("url"), "seconds": c.get("duration")} for c in group])
        finish("success", n=1); shutil.rmtree(work, ignore_errors=True)
        return 0
    except Exception as exc:  # noqa: BLE001
        log.exception("[%s] episode failed: %s", a.channel, exc); finish("failed", str(exc)[:300]); return 1
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
