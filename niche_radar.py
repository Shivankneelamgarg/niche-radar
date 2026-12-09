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
HISTORY_DAYS = 14          # niche_history.csv keeps only this many days
HISTORY_FIELDS = ["checked_at", "niche", "status", "creators", "accelerating_creators"]
SCAN_COOLDOWN_HOURS = 20  # a second scan inside this window is turned into a cheap track
# ------------------------------------------

STOP = set("""
the a an and or of to in on for with is are was be this that my your our you me i it its at by from
as how what why when who new video videos short shorts ytshorts youtubeshorts viral trending trend
fyp foryou subscribe like share comment part full episode ep official latest best top vs day live
watch funny reels reel status whatsapp story stories kahani hindi india youtube
had has have did does can could would should will get got gets going goes went look looks
ka ki ke ko se me mein hai hain tha thi the aur ya bhi ye yeh wo woh kya kaise kyu kyun jab tak
par pe ek do hi nahi na to toh sab apna apni apne mera meri mere tera teri tere hum tum aap log
का की के को से में है हैं था थी थे और या भी ये यह वो वह क्या कैसे क्यों जब तक पर एक दो ही नहीं
ना तो सब अपना अपनी अपने मेरा मेरी मेरे तेरा तेरी हम तुम आप लोग वाला वाली वाले कहानी हिंदी कहानियां
हुआ हुई हुए गया गई गए दिया दिए देखा देख लो आया आई आए
""".split())

# Words too broad to be a niche on their own (they still count inside longer phrases).
GENERIC = set("""
all family kids funny comedy emotional moral real life love time most more one two three people world
story stories tamil telugu english video song songs music game games gaming news
cartoon cartoons animation animated content channel funnyvideos shortvideo shortsfeed
indian village baby meme memes nostalgia cute रात
""".split())

CATEGORY_NAMES = {
    "1": "Film & Animation", "2": "Autos", "10": "Music", "15": "Pets", "17": "Sports", "19": "Travel",
    "20": "Gaming", "22": "People & Blogs", "23": "Comedy", "24": "Entertainment", "25": "News",
    "26": "How-to & Style", "27": "Education", "28": "Science & Tech",
}

WATCH_FIELDS = ["video_id", "channel_id", "channel", "title", "tags", "published_at", "subs", "first_tracked",
                "regions", "category"]
SNAP_FIELDS = ["checked_at", "video_id", "views"]
REPORT_FIELDS = [
    "checked_at", "category", "hook", "status", "new_niche", "regions", "not_in_home_yet", "niche",
    "also_called", "score", "creators", "accelerating_creators", "newly_seen_creators", "videos",
    "total_views", "median_recent_vph", "speed_data", "measured_creators",
    "example_1", "example_2", "example_3",
]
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
    # Each tag is an independent phrase. Joining tags creates phrases nobody used.
    hashtag = re.compile(r"#([\wऀ-ॿ]+)")
    phrases = [hashtag.sub(" ", title), *hashtag.findall(title), *tags[:15]]
    found = set()
    for phrase in phrases:
        words = re.findall(r"[\wऀ-ॿ]+", phrase.lower())
        words = [w.strip("_") for w in words]
        words = [w for w in words if len(w) > 2 and w not in STOP and not w.isdigit()]
        found.update(w for w in words if w not in GENERIC)
        found.update(
            f"{a} {b}" for a, b in zip(words, words[1:])
            if a != b and not (a in GENERIC and b in GENERIC)
        )
    return found


def regions_of(items):
    return {region for item in items
            for region in (item.get("regions") or PRIMARY_REGION[0]).split("|") if region}


def group_niches(records):
    groups = defaultdict(list)
    for record in records:
        for term in terms_of(record["title"], record["tags"].split("|")):
            groups[term].append(record)

    candidates = []
    for term, items in groups.items():
        creators = {item["channel_id"] for item in items}
        if len(creators) >= MIN_CREATORS:
            accelerating = {item["channel_id"] for item in items if item["accelerating"]}
            candidates.append((term, items, creators, len(accelerating) >= MIN_ACCELERATING))

    # Keep a specific label for shared evidence, but preserve independently verified
    # rising topics and topics observed in a different group of markets.
    candidates.sort(key=lambda c: (-c[3], -len(c[0].split()), -len(c[2]), c[0]))
    kept, aliases, evidence = [], defaultdict(list), []
    for term, items, creators, rising in candidates:
        videos = {item["video_id"] for item in items}
        regions = regions_of(items)
        match = next((label for label, prior_videos, prior_regions, prior_rising in evidence
                      if regions == prior_regions and (not rising or prior_rising)
                      and len(videos & prior_videos) / len(videos | prior_videos) >= 0.65), None)
        if match is not None:
            if len(aliases[match]) < 3:
                aliases[match].append(term)
        else:
            kept.append((term, creators, items))
            evidence.append((term, videos, regions, rising))
    return kept, aliases


def choose_examples(items, used_videos):
    best = {}
    for item in items:
        # Prefer acceleration evidence, then a fresh example from this creator.
        speed = item["recent_vph"]
        rank = (item["accelerating"], item["video_id"] not in used_videos,
                speed is not None, speed or 0, item["views"], item["video_id"])
        current = best.get(item["channel_id"])
        if current is None or rank > current[0]:
            best[item["channel_id"]] = (rank, item)
    ranked = [item for _, item in sorted(best.values(), key=lambda pair: pair[0], reverse=True)]
    examples = ranked[:2]
    extra = next((item for item in ranked[2:] if item["video_id"] not in used_videos), None)
    if extra is not None:
        examples.append(extra)
    return examples


def example_text(record):
    before, recent = record["earlier_vph"], record["recent_vph"]
    speed = f"{recent}/hr now vs {before}/hr before" if recent is not None else "speed: next run"
    return f"{record['channel']} | {record['title'][:55]} | {record['views']:,} views | {speed} | {record['url']}"


def add_examples(rows):
    used_videos = set()
    for row in rows:
        examples = choose_examples(row.pop("_matches"), used_videos)
        used_videos.update(record["video_id"] for record in examples)
        row["hook"] = examples[0]["title"][:90]
        for index, record in enumerate(examples, start=1):
            row[f"example_{index}"] = example_text(record)
        row["_cards"] = [
            {"title": r["title"], "channel": r["channel"], "views": r["views"], "vph": r["recent_vph"],
             "earlier_vph": r["earlier_vph"], "url": r["url"], "accelerating": r["accelerating"],
             "thumb": f"https://i.ytimg.com/vi/{r['video_id']}/hqdefault.jpg"}
            for r in examples
        ]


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

    kept, aliases = group_niches(records)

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
        regions = sorted(regions_of(items))
        abroad_only = PRIMARY_REGION[0] not in regions
        recent_speeds = [r["recent_vph"] for r in items if r["recent_vph"] is not None]
        cats = [CATEGORY_NAMES.get(r.get("category") or "", "Other") for r in items]
        category = max(sorted(set(cats)), key=cats.count)
        rows.append({
            "checked_at": now.strftime("%Y-%m-%d %H:%M UTC"),
            "category": category,
            "hook": "",
            "status": status,
            "new_niche": "NEW" if term not in known_niches else "",
            "regions": ", ".join(regions),
            "not_in_home_yet": f"NOT IN {PRIMARY_REGION[0]} YET" if abroad_only else "",
            "niche": term,
            "also_called": ", ".join(aliases[term]),
            "score": len(creators) + 3 * len(accel_creators) + 2 * len(new_creators),
            "creators": len(creators),
            "accelerating_creators": len(accel_creators),
            "newly_seen_creators": ", ".join(new_creators),
            "videos": len(items),
            "total_views": sum(r["views"] for r in items),
            "median_recent_vph": round(statistics.median(recent_speeds)) if recent_speeds else "",
            "speed_data": "yes" if has_speed_data else "waiting for next run",
            "measured_creators": len({r["channel_id"] for r in items if r["recent_vph"] is not None}),
            "_matches": items,
        })

    rows.sort(key=lambda r: (
        r["status"] == "RISING",
        len(r["niche"].split()) > 1 if r["status"] == "FORMING" else True,
        r["score"], r["total_views"], r["niche"],
    ), reverse=True)
    add_examples(rows)
    write_json("niches_today.json", {
        "checked_at": now.strftime("%Y-%m-%d %H:%M UTC"),
        "niches": [{k: v for k, v in r.items() if not k.startswith("example_")} for r in rows[:60]],
    })
    write_csv("niches_today.csv", REPORT_FIELDS, rows)
    if not rows:
        print("No niches met the reporting threshold in this snapshot.")
        return
    append_csv("niche_history.csv", HISTORY_FIELDS, rows)
    prune_history(now)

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
            example = r.get(f"example_{i}")
            if example:
                print(f"     {example}")


# ---------- modes ----------
def scan(now):
    write_json("last_scan.json", {"at": now.isoformat()})  # written first: a failed scan still used quota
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


def prune_history(now):
    """Keep niche_history.csv small and consistent with the retention promised on the page."""
    cutoff = now - timedelta(days=HISTORY_DAYS)
    keep = []
    for row in read_csv("niche_history.csv"):
        try:
            stamp = datetime.strptime(row["checked_at"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
        except (KeyError, ValueError):
            continue
        if stamp >= cutoff:
            keep.append(row)
    write_csv("niche_history.csv", HISTORY_FIELDS, keep)


def scanned_recently(now):
    """A scan costs ~5,600 of the 10,000 daily units; never allow two inside the cooldown."""
    if os.environ.get("RADAR_FORCE_SCAN") == "1":
        return False
    last = read_json("last_scan.json", {}).get("at")
    return bool(last) and hours_between(parse_time(last), now) < SCAN_COOLDOWN_HOURS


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
    mode = MODE
    if mode == "scan" and scanned_recently(now) and load_watchlist(now):
        print(f"Last scan was under {SCAN_COOLDOWN_HOURS}h ago. Running a cheap track instead "
              "to protect the daily quota (set RADAR_FORCE_SCAN=1 to override).")
        mode = "track"
    if mode == "scan":
        scan(now)
    elif mode == "track":
        track(now)
    else:
        sys.exit("RADAR_MODE sirf 'scan' ya 'track' ho sakta hai.")
    analyze(now)


if __name__ == "__main__":
    main()
