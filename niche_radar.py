"""
NICHE RADAR v2 - catch niches while they are RISING, not after they have blown up.

Two modes (set env RADAR_MODE):
  scan   (1x a day)       keyword-free scan of YouTube India, adds new outlier videos to a watchlist
  track  (every 3 hours)  re-checks views of every watchlist video (very cheap on quota)

Each run then:
  - groups watchlist videos from the last 48 hours by shared title/tag words (= a niche)
  - marks a niche RISING when 3+ different creators uploaded matching videos in 48 hours
    AND at least 2 of those creators' videos are speeding up right now
    (views/hour in the last interval > 1.2x their earlier average)
  - FORMING = 3+ creators, but the speed-up is not proven yet
  - lists creators the tracker has seen for the first time in the last 48 hours
  - shows one example per creator, so you can check each one yourself

Setup: pip install requests, set YT_API_KEY. In Colab: os.environ['RADAR_MODE'] = 'scan' or 'track'.
Regions: India gets a full scan, USA/UK a light Shorts-only scan. A niche found only abroad is
marked "NOT IN IN YET" = a format you can bring to India before others do.

Quota: scan ~5,600 units (IN + US + UK), track ~1 unit per 50 videos. Free limit 10,000/day.
So: scan once a day + track every 3 hours.

Files (in RADAR_DATA_DIR, default current folder):
  niches_today.csv     RISING / FORMING niches, best first
  watchlist.csv        videos being tracked (kept 7 days)
  view_snapshots.csv   views of every tracked video at every run, with timestamp
  creators_seen.json   when the tracker first saw each creator
  niche_history.csv    every run's niches (for the NEW tag)
  seeds.json           auto searches for the next scan (snowball)
"""

import csv
import json
import os
import re
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests

API_KEY = os.environ.get("YT_API_KEY")
MODE = os.environ.get("RADAR_MODE", "scan").strip().lower()
DATA_DIR = os.environ.get("RADAR_DATA_DIR", ".")
BASE = "https://www.googleapis.com/youtube/v3"

# ---------------- SETTINGS ----------------
PRIMARY_REGION = ("IN", "hi")                    # full scan (~4,200 units)
EXTRA_REGIONS = [("US", "en"), ("GB", "en")]     # light scan: Shorts only, ~900 units each
# Add more like ("CA", "en"), ("AU", "en"), ("BR", "pt"). Each costs ~900 units per scan.
CATEGORIES = {
    "1": "Film & Animation", "20": "Gaming", "22": "People & Blogs", "23": "Comedy",
    "24": "Entertainment", "27": "Education", "28": "Science & Tech",
}
DURATIONS = ["short", "medium"]
# YouTube has no Finance category, so these broad searches run on every scan.
ALWAYS_SEARCH = ["share market", "stock market", "trading", "paise kaise kamaye", "mutual fund sip", "crypto"]

HOURS_BACK = 72            # main pass: uploads from the last 72 hours
MIN_VIEWS = 10_000
MIN_OUTLIER = 3            # views >= 3x subscribers
FRESH_HOURS = 24           # fresh pass: uploads from the last 24 hours, lower bar
FRESH_MIN_VIEWS = 1_000
FRESH_MIN_OUTLIER = 0.5
MAX_SUBS = 100_000         # only small creators

WATCH_DAYS = 7             # stop tracking a video 7 days after upload
NICHE_WINDOW_HOURS = 48    # matching uploads must be within 48 hours
MIN_CREATORS = 3
MIN_ACCELERATING = 2
ACCEL_FACTOR = 1.2         # recent speed must be 20% above earlier average
MIN_GAIN = 300             # ignore speed-ups smaller than 300 views (noise)
MIN_GAP_HOURS = 1          # snapshots closer than this are not compared
SEED_SEARCHES_PER_RUN = 15
# ------------------------------------------

STOP = set("""
the a an and or of to in on for with is are was be this that my your our you me i it its at by from
as how what why when who new video videos short shorts ytshorts youtubeshorts viral trending trend
fyp foryou subscribe like share comment part full episode ep official latest best top vs day live
watch funny reels reel status whatsapp story stories kahani hindi india
ka ki ke ko se me mein hai hain tha thi the aur ya bhi ye yeh wo woh kya kaise kyu kyun jab tak
par pe ek do hi nahi na to toh sab apna apni apne mera meri mere tera teri tere hum tum aap log
का की के को से में है हैं था थी थे और या भी ये यह वो वह क्या कैसे क्यों जब तक पर एक दो ही नहीं
ना तो सब अपना अपनी अपने मेरा मेरी मेरे तेरा तेरी हम तुम आप लोग वाला वाली वाले कहानी हिंदी कहानियां
""".split())

# Words too broad to be a niche on their own (they still count inside longer phrases).
GENERIC = set("""
all family kids funny comedy emotional moral real life love time most more one two three people world
story stories tamil telugu english video song songs music game games gaming news
""".split())

CATEGORY_NAMES = {
    "1": "Film & Animation", "2": "Autos", "10": "Music", "15": "Pets", "17": "Sports", "19": "Travel",
    "20": "Gaming", "22": "People & Blogs", "23": "Comedy", "24": "Entertainment", "25": "News",
    "26": "How-to & Style", "27": "Education", "28": "Science & Tech",
}

WATCH_FIELDS = ["video_id", "channel_id", "channel", "title", "tags", "published_at", "subs", "first_tracked",
                "regions", "category"]
SNAP_FIELDS = ["checked_at", "video_id", "views"]
_TIME_OFFSET_HOURS = 0  # used only by tests


# ---------- helpers ----------
def utcnow():
    return datetime.now(timezone.utc) + timedelta(hours=_TIME_OFFSET_HOURS)


def path(name):
    return os.path.join(DATA_DIR, name)


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def hours_between(a, b):
    return (b - a).total_seconds() / 3600


def read_csv(name):
    if not os.path.exists(path(name)):
        return []
    with open(path(name), encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(name, fields, rows):
    with open(path(name), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def append_csv(name, fields, rows):
    new = not os.path.exists(path(name))
    with open(path(name), "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def read_json(name, default):
    if not os.path.exists(path(name)):
        return default
    with open(path(name), encoding="utf-8") as f:
        return json.load(f)


def write_json(name, data):
    with open(path(name), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


# ---------- YouTube API ----------
def api(endpoint, **params):
    params["key"] = API_KEY
    r = requests.get(f"{BASE}/{endpoint}", params=params, timeout=30)
    if r.status_code == 403 and "quota" in r.text.lower():
        sys.exit("Aaj ka API quota khatam. Kal phir chalao, ya CATEGORIES/DURATIONS kam karo.")
    r.raise_for_status()
    return r.json()


def search(since, category=None, duration=None, query=None, region=PRIMARY_REGION):
    params = dict(
        part="snippet", type="video", order="viewCount", maxResults=50,
        publishedAfter=since.isoformat().replace("+00:00", "Z"),
        regionCode=region[0], relevanceLanguage=region[1],
    )
    if category:
        params["videoCategoryId"] = category
    if duration:
        params["videoDuration"] = duration
    if query:
        params["q"] = query
    try:
        data = api("search", **params)
    except requests.HTTPError as e:
        print(f"  skip ({e.response.status_code})")
        return []
    return [it["id"]["videoId"] for it in data.get("items", []) if "videoId" in it.get("id", {})]


def fetch(endpoint, ids, part="snippet,statistics"):
    ids, out = list(ids), {}
    for i in range(0, len(ids), 50):
        for item in api(endpoint, part=part, id=",".join(ids[i:i + 50])).get("items", []):
            out[item["id"]] = item
    return out


# ---------- watchlist + snapshots ----------
def load_watchlist(now):
    watch = {r["video_id"]: r for r in read_csv("watchlist.csv")}
    cutoff = now - timedelta(days=WATCH_DAYS)
    return {k: r for k, r in watch.items() if parse_time(r["published_at"]) >= cutoff}


def take_snapshots(watch, now, known_videos):
    missing = [vid for vid in watch if vid not in known_videos]
    fetched = fetch("videos", missing, part="statistics") if missing else {}
    stats = {**known_videos, **fetched}
    new_rows = [
        {"checked_at": now.isoformat(), "video_id": vid, "views": stats[vid]["statistics"].get("viewCount", 0)}
        for vid in watch if vid in stats
    ]
    old = [r for r in read_csv("view_snapshots.csv") if r["video_id"] in watch]
    write_csv("view_snapshots.csv", SNAP_FIELDS, old + new_rows)
    print(f"Snapshot saved for {len(new_rows)} tracked videos.")


def velocity(snaps, published_at):
    """snaps: list of (time, views) sorted. Returns speed info or None."""
    if not snaps:
        return None
    t2, v2 = snaps[-1]
    prev = next(((t, v) for t, v in reversed(snaps[:-1]) if hours_between(t, t2) >= MIN_GAP_HOURS), None)
    if not prev:
        return {"views": v2, "recent_vph": None, "earlier_vph": None, "accelerating": False}
    t1, v1 = prev
    recent = (v2 - v1) / hours_between(t1, t2)
    earlier = v1 / max(hours_between(published_at, t1), 1)
    accel = recent > earlier * ACCEL_FACTOR and (v2 - v1) >= MIN_GAIN
    return {"views": v2, "recent_vph": round(recent), "earlier_vph": round(earlier), "accelerating": accel}


# ---------- niche grouping ----------
def terms_of(title, tags):
    text = (title + " " + " ".join(tags[:15])).lower()
    text = re.sub(r"[^\wऀ-ॿ#\s]", " ", text)
    words = [w.strip("#_") for w in text.split()]
    words = [w for w in words if len(w) > 2 and w not in STOP and not w.isdigit()]
    found = {w for w in words if w not in GENERIC}
    found.update(f"{a} {b}" for a, b in zip(words, words[1:]) if a != b)
    return found


def analyze(now):
    watch = load_watchlist(now)
    creators_seen = read_json("creators_seen.json", {})

    snaps = defaultdict(list)
    for r in read_csv("view_snapshots.csv"):
        if r["video_id"] in watch:
            snaps[r["video_id"]].append((parse_time(r["checked_at"]), int(r["views"])))

    window_start = now - timedelta(hours=NICHE_WINDOW_HOURS)
    records = []
    for vid, w in watch.items():
        pub = parse_time(w["published_at"])
        if pub < window_start:
            continue
        vel = velocity(sorted(snaps[vid]), pub)
        if not vel:
            continue
        subs = int(w["subs"] or 0)
        records.append({**w, **vel, "outlier_x": round(vel["views"] / max(subs, 100), 1),
                        "url": f"https://youtu.be/{vid}"})

    groups = defaultdict(list)
    for rec in records:
        for t in terms_of(rec["title"], [x for x in rec["tags"].split("|") if x]):
            groups[t].append(rec)

    candidates = []
    for term, items in groups.items():
        creators = {r["channel_id"] for r in items}
        if len(creators) >= MIN_CREATORS:
            candidates.append((term, frozenset(creators), items))

    # words that cover exactly the same videos are one niche: keep the longest name, list the rest
    same_videos = defaultdict(list)
    for term, creators, items in candidates:
        same_videos[frozenset(r["video_id"] for r in items)].append((term, creators, items))
    kept, aliases = [], {}
    for group in same_videos.values():
        group.sort(key=lambda c: (-len(c[0].split()), -len(c[0])))
        kept.append(group[0])
        aliases[group[0][0]] = ", ".join(c[0] for c in group[1:4])

    known_niches = {r["niche"] for r in read_csv("niche_history.csv")}
    rows = []
    for term, creators, items in kept:
        accel_creators = {r["channel_id"] for r in items if r["accelerating"]}
        has_speed_data = any(r["recent_vph"] is not None for r in items)
        new_creators = sorted({
            r["channel"] for r in items
            if r["channel_id"] in creators_seen
            and parse_time(creators_seen[r["channel_id"]]) >= window_start
        })
        status = "RISING" if len(accel_creators) >= MIN_ACCELERATING else "FORMING"
        regions = sorted({x for r in items for x in (r.get("regions") or PRIMARY_REGION[0]).split("|") if x})
        abroad_only = PRIMARY_REGION[0] not in regions

        best_per_creator = {}
        for r in items:
            key = r["recent_vph"] if r["recent_vph"] is not None else -1
            cur = best_per_creator.get(r["channel_id"])
            if not cur or (key, r["views"]) > (cur[0], cur[1]["views"]):
                best_per_creator[r["channel_id"]] = (key, r)
        examples = sorted((x[1] for x in best_per_creator.values()),
                          key=lambda r: (r["accelerating"], r["recent_vph"] or 0, r["views"]), reverse=True)

        def ex(i):
            if i >= len(examples):
                return ""
            r = examples[i]
            speed = f"{r['recent_vph']}/hr now vs {r['earlier_vph']}/hr before" if r["recent_vph"] is not None else "speed: next run"
            return f"{r['channel']} | {r['title'][:55]} | {r['views']:,} views | {speed} | {r['url']}"

        recent_speeds = [r["recent_vph"] for r in items if r["recent_vph"] is not None]
        cats = [CATEGORY_NAMES.get(r.get("category") or "", "Other") for r in items]
        category = max(set(cats), key=cats.count)
        lead = examples[0]
        rows.append({
            "checked_at": now.strftime("%Y-%m-%d %H:%M UTC"),
            "category": category,
            "hook": lead["title"][:90],
            "status": status,
            "new_niche": "NEW" if term not in known_niches else "",
            "regions": ", ".join(regions),
            "not_in_home_yet": f"NOT IN {PRIMARY_REGION[0]} YET" if abroad_only else "",
            "niche": term,
            "also_called": aliases.get(term, ""),
            "score": len(creators) + 3 * len(accel_creators) + 2 * len(new_creators),
            "creators": len(creators),
            "accelerating_creators": len(accel_creators),
            "newly_seen_creators": ", ".join(new_creators),
            "videos": len(items),
            "total_views": sum(r["views"] for r in items),
            "median_recent_vph": round(statistics.median(recent_speeds)) if recent_speeds else "",
            "speed_data": "yes" if has_speed_data else "waiting for next run",
            "example_1": ex(0),
            "example_2": ex(1),
            "example_3": ex(2),
            "_cards": [
                {"title": r["title"], "channel": r["channel"], "views": r["views"], "vph": r["recent_vph"],
                 "url": r["url"], "thumb": f"https://i.ytimg.com/vi/{r['video_id']}/hqdefault.jpg",
                 "accelerating": r["accelerating"]}
                for r in examples[:3]
            ],
        })

    rows.sort(key=lambda r: (r["status"] == "RISING", r["score"], r["total_views"]), reverse=True)
    if not rows:
        print("Abhi koi niche nahi bana (3 alag creators wala). Kuch runs ke baad dobara dekho.")
        return

    write_json("niches_today.json", {
        "checked_at": rows[0]["checked_at"],
        "niches": [{k: v for k, v in r.items() if k not in ("example_1", "example_2", "example_3")} for r in rows[:60]],
    })
    for r in rows:
        r.pop("_cards", None)
    write_csv("niches_today.csv", list(rows[0]), rows)
    append_csv("niche_history.csv", ["checked_at", "niche", "status", "creators", "accelerating_creators"], rows)

    seeds = read_json("seeds.json", [])
    top = [r["niche"] for r in rows[:SEED_SEARCHES_PER_RUN]]
    write_json("seeds.json", (top + [s for s in seeds if s not in top])[:SEED_SEARCHES_PER_RUN])

    rising = sum(r["status"] == "RISING" for r in rows)
    print(f"\n{rising} RISING, {len(rows) - rising} FORMING  (full list: niches_today.csv)\n")
    for r in rows[:15]:
        tags = " ".join(f"[{t}]" for t in (r["status"], r["new_niche"], r["not_in_home_yet"]) if t)
        tags += f" ({r['regions']})"
        also = f" (also: {r['also_called']})" if r["also_called"] else ""
        print(f"{tags} {r['niche']}{also} | {r['creators']} creators, {r['accelerating_creators']} speeding up"
              + (f" | first seen: {r['newly_seen_creators']}" if r["newly_seen_creators"] else ""))
        for i in (1, 2, 3):
            if r[f"example_{i}"]:
                print(f"     {r[f'example_{i}']}")


# ---------- modes ----------
def scan(now):
    since_main = now - timedelta(hours=HOURS_BACK)
    since_fresh = now - timedelta(hours=FRESH_HOURS)
    found = defaultdict(set)   # video_id -> regions it was found in
    home = PRIMARY_REGION[0]

    def add(ids, region_code):
        for vid in ids:
            found[vid].add(region_code)

    for cat_id, cat_name in CATEGORIES.items():
        for dur in DURATIONS:
            print(f"[{home}] Scanning {cat_name} / {dur}")
            add(search(since_main, category=cat_id, duration=dur), home)
        print(f"[{home}] Fresh uploads (24h): {cat_name}")
        add(search(since_fresh, category=cat_id), home)
    for q in ALWAYS_SEARCH:
        print(f"[{home}] Scanning topic: {q}")
        add(search(since_main, query=q), home)
    for q in read_json("seeds.json", [])[:SEED_SEARCHES_PER_RUN]:
        if q not in ALWAYS_SEARCH:
            print(f"[{home}] Digging seed: {q}")
            add(search(since_main, query=q), home)

    for region in EXTRA_REGIONS:
        for cat_id, cat_name in CATEGORIES.items():
            print(f"[{region[0]}] Scanning {cat_name} / short")
            add(search(since_main, category=cat_id, duration="short", region=region), region[0])

    videos = fetch("videos", found)
    channels = fetch("channels", {v["snippet"]["channelId"] for v in videos.values()})
    watch = load_watchlist(now)
    creators_seen = read_json("creators_seen.json", {})
    added = 0

    for vid, v in videos.items():
        ch = channels.get(v["snippet"]["channelId"])
        if not ch or ch.get("statistics", {}).get("hiddenSubscriberCount"):
            continue
        subs = int(ch["statistics"].get("subscriberCount", 0))
        views = int(v.get("statistics", {}).get("viewCount", 0))
        outlier = views / max(subs, 100)
        pub = parse_time(v["snippet"]["publishedAt"])
        if pub < now - timedelta(days=WATCH_DAYS):
            continue
        fresh = pub >= since_fresh
        keep = subs <= MAX_SUBS and (
            (views >= MIN_VIEWS and outlier >= MIN_OUTLIER)
            or (fresh and views >= FRESH_MIN_VIEWS and outlier >= FRESH_MIN_OUTLIER)
        )
        category_id = v["snippet"].get("categoryId", "")
        if vid in watch:
            watch[vid]["category"] = category_id
            watch[vid]["subs"] = subs
            old = set(filter(None, (watch[vid].get("regions") or "").split("|")))
            watch[vid]["regions"] = "|".join(sorted(old | found[vid]))
        elif keep:
            watch[vid] = {
                "video_id": vid, "channel_id": ch["id"], "channel": ch["snippet"]["title"],
                "title": v["snippet"]["title"], "tags": "|".join(v["snippet"].get("tags", [])[:15]),
                "published_at": v["snippet"]["publishedAt"], "subs": subs, "first_tracked": now.isoformat(),
                "regions": "|".join(sorted(found[vid])),
                "category": category_id,
            }
            creators_seen.setdefault(ch["id"], now.isoformat())
            added += 1

    write_csv("watchlist.csv", WATCH_FIELDS, list(watch.values()))
    write_json("creators_seen.json", creators_seen)
    print(f"\nScanned {len(videos)} videos. Added {added} new to watchlist (now tracking {len(watch)}).")
    take_snapshots(watch, now, {k: v for k, v in videos.items() if k in watch})


def track(now):
    watch = load_watchlist(now)
    if not watch:
        sys.exit("Watchlist khaali hai. Pehle RADAR_MODE=scan chalao.")
    videos = fetch("videos", list(watch), part="snippet,statistics")
    for vid, v in videos.items():
        watch[vid]["category"] = v["snippet"].get("categoryId", "")
    write_csv("watchlist.csv", WATCH_FIELDS, list(watch.values()))
    take_snapshots(watch, now, videos)


def main():
    if not API_KEY:
        sys.exit("YT_API_KEY set nahi hai.")
    os.makedirs(DATA_DIR, exist_ok=True)
    now = utcnow()
    if MODE == "scan":
        scan(now)
    elif MODE == "track":
        track(now)
    else:
        sys.exit("RADAR_MODE sirf 'scan' ya 'track' ho sakta hai.")
    analyze(now)


if __name__ == "__main__":
    main()
