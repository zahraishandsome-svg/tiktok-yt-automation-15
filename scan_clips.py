"""python scan_clips.py --channel channel_5 [--kind short] [--max 90]
Claude judges ALL allowed clips once, in groups of 8, and keeps the scores (table smart_verdicts). From then on the daily
choice (src/smart_choice.py) compares the best ones of the whole profile, not the best of eight. Run it by hand: 'Scan clips'
workflow. Clips judged in the last 45 days are passed over, so it can be started again after a break or a TikTok block."""
import argparse, logging, sys, time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from src import channel_runner as cr, smart_choice as sc                                          # noqa: E402
from src.config import load_config                                                                # noqa: E402
from src.db import init_db                                                                        # noqa: E402
from src.tiktok_downloader import cleanup_download, download_video, get_profile_videos            # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", stream=sys.stdout)
log = logging.getLogger("scan")
a = argparse.ArgumentParser(); a.add_argument("--channel", required=True); a.add_argument("--kind", default="short"); a.add_argument("--max", type=int, default=90)
a = a.parse_args(); init_db()
ch = next(c for c in load_config()["channels"] if c["id"] == a.channel); cfg = cr._viral_cfg(ch); longest = float(ch.get("shorts_max_seconds", 180))
pool = {e["id"]: e for e in cr._source_catalog(ch, ch["tiktok_username"])}
for e in get_profile_videos(ch["tiktok_username"], end=None) or []:
    pool[str(e["id"])] = {**pool.get(str(e["id"]), {}), **{k: v for k, v in e.items() if v is not None}, "id": str(e["id"])}
con = sc._con(); rows = {}
for t, s, e in con.execute("SELECT tiktok_video_id, status, error_message FROM posted_videos WHERE channel_id=?", (a.channel,)):
    rows.setdefault(t, []).append((s, e))
seen = {r[0]: (datetime.utcnow() - datetime.fromisoformat(r[1])).days for r in con.execute("SELECT tiktok_video_id, judged_at FROM smart_verdicts WHERE channel_id=?", (a.channel,))}
todo = [c for c in pool.values() if cr._kind_ok(a.kind, c.get("duration"), cfg, longest) and (c.get("view_count") or 0) >= cfg["floor_views"]
        and not sc.used_up(rows.get(c["id"], [])) and seen.get(c["id"], 999) >= 45
        and not cr._caption_is_ad(ch, f"{c.get('title') or ''} {c.get('description') or ''}")]
todo.sort(key=lambda c: -sc.prior(c, a.kind)); todo = todo[:a.max]
log.info("%d %s clips to judge", len(todo), a.kind)
results, miss, done = sc._results(ch), 0, 0
while todo and miss < sc.BLOCKED:
    group = []
    while todo and len(group) < 8 and miss < sc.BLOCKED:
        c = todo.pop(0); f = download_video(c["url"], c["id"], cr.DOWNLOADS_DIR / a.channel)
        miss = 0 if f else miss + 1
        if f:
            group.append({**c, "file": f, "speech": sc._speech(Path(f), 180)})
        time.sleep(1)
    if group:
        sc.ask(ch, a.kind, group, results); sc.save(con, a.channel, 0, group); done += len(group)
        for c in group:
            cleanup_download(Path(c["file"]))
log.info("judged %d clips%s", done, " - stopped: TikTok blocks this machine, start it again" if miss >= sc.BLOCKED else "")
for t, s, w in con.execute("SELECT tiktok_video_id, score, why FROM smart_verdicts WHERE channel_id=? AND is_promo=0 AND ok=1 ORDER BY score DESC LIMIT 30", (a.channel,)):
    log.info("TOP %3d %s %10s views %ss | %s | %s", s, t, f"{pool.get(t, {}).get('view_count') or 0:,}", pool.get(t, {}).get("duration"), (pool.get(t, {}).get("title") or "")[:60], w[:110])
con.close()
