# Niche Radar

[Open the live dashboard](https://shivankneelamgarg.github.io/niche-radar/)

Catch YouTube niches while they are rising, not after they have blown up.

It watches small creators (under 100k subs). When 3 or more different creators post matching videos within 48 hours and at least 2 of them are speeding up, the niche is marked RISING.

## What it does
- `scan` (once a day): searches YouTube India, plus Shorts in US and UK, and adds outlier videos to a watchlist.
- `track` (every 3 hours): re-checks views of watchlist videos (about 1 quota unit per 50 videos).
- Groups videos using shared terms and phrases across distinct creators. Near-duplicate groups with the same market coverage are combined, and cards favor distinct example videos.
- A niche seen only abroad is tagged `NOT IN IN YET`.

## Quota
The YouTube Data API gives 10,000 units a day per Google Cloud project. A scan costs about 5,600, and tracking is tiny. One key is enough. Use one project for this tool.

## Setup (GitHub Actions, runs by itself)
1. Create a Google Cloud project and a YouTube Data API v3 key.
2. In this repo: Settings, Secrets and variables, Actions, add a secret named `YT_API_KEY`.
3. Open the Actions tab, enable workflows, and run `niche-radar` once with mode `scan`.
4. Results are committed to the `data` branch (`niches_today.csv`, `watchlist.csv`, and more).

Schedule: scan daily at 08:00 IST, track every 3 hours. GitHub may delay scheduled runs by a few minutes.

## Run manually
```bash
pip install -r requirements.txt
export YT_API_KEY="your-key"       # never commit this
RADAR_MODE=scan python niche_radar.py
RADAR_MODE=track python niche_radar.py
```
Data files are written to the current folder, or to `RADAR_DATA_DIR`.

## Live page
The dashboard reads `niches_today.json` and shows supporting videos with recent and earlier views per hour when available. Choose India, United States, or United Kingdom to filter where a niche was spotted. Card totals describe the full niche across markets.

To preview locally, place the page and JSON in the same directory and run `python -m http.server`.

## Safety and refresh
- Nobody needs to press anything. The page reloads its data every 5 minutes, and the jobs run on a schedule.
- Quota guard: if a `scan` is requested less than 20 hours after the last one, it runs a cheap `track` instead. Set `RADAR_FORCE_SCAN=1` to override.

## Notes
- Keep your API key out of the code. Use env vars or Secrets only.
- Videos stay in the watchlist for 7 days only.
- This project is not affiliated with YouTube or Google.
- Settings (regions, categories, thresholds) are at the top of `niche_radar.py`.

## Hindi mein
Roz ek `scan` aur har 3 ghante `track` chalta hai. `YT_API_KEY` ko sirf GitHub Secrets mein daalo. Data `data` branch mein save hota hai.
