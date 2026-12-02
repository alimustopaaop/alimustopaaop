#!/usr/bin/env python3
"""
Fetch GitHub contribution calendar for a user and generate:
  - assets/contrib-heatmap.svg
  - assets/stats.svg

Supports:
  1. GitHub GraphQL API when GH_TOKEN / GITHUB_TOKEN is provided
     (includes private contributions if token has `repo` + `read:user` scopes).
  2. Fallback to GitHub public contributions endpoint
     (includes private contributions when "Include private contributions on my profile"
      is enabled in GitHub profile settings).
  3. Local HTML input via `--from-html <file>` for offline/sandbox regeneration.
"""

import argparse
import datetime as dt
import json
import os
import re
import ssl
import urllib.request
from collections import defaultdict

LEVEL_COLORS = {
    0: "#161b22",
    1: "#0e4429",
    2: "#006d32",
    3: "#26a641",
    4: "#39d353",
}

MONTH_ABBR = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
MONTH_INITIAL = ["", "J", "F", "M", "A", "M", "J",
                 "J", "A", "S", "O", "N", "D"]


def fmt_short_date(d: dt.date) -> str:
    return f"{MONTH_ABBR[d.month]} {d.day}"


def fetch_via_graphql(username: str, token: str):
    query = """
    query($login: String!) {
      user(login: $login) {
        contributionsCollection {
          contributionCalendar {
            totalContributions
            weeks {
              contributionDays {
                date
                contributionCount
                contributionLevel
              }
            }
          }
        }
      }
    }
    """
    level_map = {
        "NONE": 0,
        "FIRST_QUARTILE": 1,
        "SECOND_QUARTILE": 2,
        "THIRD_QUARTILE": 3,
        "FOURTH_QUARTILE": 4,
    }
    payload = json.dumps({"query": query, "variables": {"login": username}}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "alimustopaaop-profile-updater",
        },
        method="POST",
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=25, context=ctx) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if "errors" in data:
        raise RuntimeError(f"GraphQL error: {data['errors']}")
    cal = data["data"]["user"]["contributionsCollection"]["contributionCalendar"]
    weeks = []
    for w in cal["weeks"]:
        week_days = []
        for day in w["contributionDays"]:
            d = dt.date.fromisoformat(day["date"])
            week_days.append({
                "date": d,
                "count": int(day["contributionCount"]),
                "level": level_map.get(day["contributionLevel"], 0),
            })
        weeks.append(week_days)
    return int(cal["totalContributions"]), weeks


def parse_contributions_html(html: str):
    tds = re.findall(r'<td\b[^>]*data-date="\d{4}-\d{2}-\d{2}"[^>]*>', html)
    tooltips = dict(re.findall(r'<tool-tip[^>]*for="([^"]+)"[^>]*>([^<]+)</tool-tip>', html))

    day_entries = []
    for td in tds:
        dm = re.search(r'data-date="(\d{4}-\d{2}-\d{2})"', td)
        im = re.search(r'id="([^"]+)"', td)
        lm = re.search(r'data-level="(\d)"', td)
        if not (dm and lm):
            continue
        d = dt.date.fromisoformat(dm.group(1))
        lv = int(lm.group(1))
        cnt = 0
        if im:
            tt = tooltips.get(im.group(1), "")
            cm = re.search(r"(\d+)\s+contribution", tt)
            if cm:
                cnt = int(cm.group(1))
        day_entries.append({"date": d, "count": cnt, "level": lv})

    if not day_entries:
        raise RuntimeError("No contribution cells found in HTML")

    day_entries.sort(key=lambda x: x["date"])

    # Group into GitHub calendar weeks (Sunday = row 0 .. Saturday = row 6)
    first_date = day_entries[0]["date"]
    # Find the Sunday on or before first_date
    days_since_sunday = (first_date.weekday() + 1) % 7
    grid_start = first_date - dt.timedelta(days=days_since_sunday)

    weeks_map = defaultdict(list)
    for item in day_entries:
        week_idx = (item["date"] - grid_start).days // 7
        weeks_map[week_idx].append(item)

    weeks = [weeks_map[idx] for idx in sorted(weeks_map.keys())]

    m_total = re.search(r"([0-9,]+)\s+contributions?\s+in\s+the\s+last\s+year", html)
    if m_total:
        total = int(m_total.group(1).replace(",", ""))
    else:
        total = sum(x["count"] for x in day_entries)

    return total, weeks


def fetch_via_html(username: str):
    url = f"https://github.com/users/{username}/contributions"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; alimustopaaop-profile-updater/1.0)"},
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=25, context=ctx) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    return parse_contributions_html(html)


def generate_heatmap_svg(total: int, weeks: list) -> str:
    # Keep exact 53-column layout matching 888x162 viewBox
    num_weeks = len(weeks)
    cell_size = 13
    step = 16
    x0 = 34
    y0 = 24
    width = max(888, x0 + num_weeks * step + 6)
    height = 162

    # Month labels placed at the first week where a new month appears (avoiding overlap)
    month_labels = []
    last_month = None
    last_label_x = -100
    for wi, week in enumerate(weeks):
        if not week:
            continue
        first_day = week[0]["date"]
        m = first_day.month
        if m != last_month:
            lx = x0 + wi * step
            if lx - last_label_x >= 36:
                month_labels.append(f'<text class="lbl" x="{lx}" y="16">{MONTH_ABBR[m]}</text>')
                last_label_x = lx
            last_month = m

    rects = []
    for wi, week in enumerate(weeks):
        x = x0 + wi * step
        for day in week:
            # Sunday = 0, Monday = 1, ..., Saturday = 6
            dow = (day["date"].weekday() + 1) % 7
            y = y0 + dow * step
            lv = day["level"]
            fill = LEVEL_COLORS.get(lv, "#161b22")
            cls = "c g" if lv > 0 else "c e"
            delay = round(wi * 0.063 + dow * 0.035, 3)
            rects.append(
                f'<rect class="{cls}" x="{x}" y="{y}" width="{cell_size}" height="{cell_size}" '
                f'rx="2.5" fill="{fill}" style="animation-delay:{delay}s"/>'
            )

    total_str = f"{total:,}"
    noun = "contribution" if total == 1 else "contributions"

    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="-apple-system, Segoe UI, Helvetica, Arial, sans-serif">'
        '<style>'
        'text.lbl { fill:#7d8590; font-size:12px; font-weight:600; }'
        'text.total { fill:#e6edf3; font-size:14px; font-weight:700; }'
        '.c { transform-box:fill-box; transform-origin:center; opacity:0; animation:pop 0.55s ease-out both; }'
        '.g { animation:pop 0.55s ease-out both, flash 0.7s ease-out both; }'
        '@keyframes pop { 0%{opacity:0;transform:scale(.2)} 60%{opacity:1;transform:scale(1.1)} 100%{opacity:1;transform:scale(1)} }'
        '@keyframes flash { 0%{filter:brightness(2.2)} 50%{filter:brightness(2.2)} 100%{filter:brightness(1)} }'
        '@media (prefers-reduced-motion: reduce) { .c { opacity:1 !important; animation:none !important; } }'
        '</style>'
        + "".join(month_labels)
        + '<text class="lbl" x="2" y="51">Mon</text>'
        + '<text class="lbl" x="2" y="83">Wed</text>'
        + '<text class="lbl" x="2" y="115">Fri</text>'
        + "".join(rects)
        + f'<text class="total" x="34" y="154">{total_str} {noun} in the last year</text>'
        + '</svg>'
    )
    return svg


def compute_stats(total: int, weeks: list):
    days = [d for w in weeks for d in w]
    days.sort(key=lambda x: x["date"])

    total_days = len(days)
    active_days = [d for d in days if d["count"] > 0]
    active_count = len(active_days)
    raw_pct = (active_count / total_days) * 100 if total_days else 0.0
    active_pct_str = f"{raw_pct:.1f}%" if 0 < raw_pct < 1 else f"{round(raw_pct)}%"

    best_day = max(days, key=lambda x: x["count"]) if days else {"date": dt.date.today(), "count": 0}
    avg_active = (total / active_count) if active_count > 0 else 0.0

    # Longest streak
    longest_len = 0
    longest_start = None
    longest_end = None
    cur_len = 0
    cur_start = None
    for d in days:
        if d["count"] > 0:
            if cur_len == 0:
                cur_start = d["date"]
            cur_len += 1
            if cur_len > longest_len:
                longest_len = cur_len
                longest_start = cur_start
                longest_end = d["date"]
        else:
            cur_len = 0
            cur_start = None

    # Current streak (grace for today if 0 so far)
    c_len = 0
    c_start = None
    c_end = None
    if days:
        idx = len(days) - 1
        if days[idx]["count"] == 0 and idx > 0 and days[idx - 1]["count"] > 0:
            idx -= 1
        while idx >= 0 and days[idx]["count"] > 0:
            if c_len == 0:
                c_end = days[idx]["date"]
            c_start = days[idx]["date"]
            c_len += 1
            idx -= 1

    # Last 12 calendar months ending with the latest month in days
    last_date = days[-1]["date"] if days else dt.date.today()
    months_order = []
    y, m = last_date.year, last_date.month
    for _ in range(12):
        months_order.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    months_order.reverse()

    monthly_counts = defaultdict(int)
    for d in days:
        monthly_counts[(d["date"].year, d["date"].month)] += d["count"]

    monthly_series = [
        (ym[0], ym[1], MONTH_INITIAL[ym[1]], monthly_counts.get(ym, 0))
        for ym in months_order
    ]

    last_active_date = active_days[-1]["date"] if active_days else None

    return {
        "total": total,
        "total_days": total_days,
        "active_count": active_count,
        "active_pct_str": active_pct_str,
        "best_count": best_day["count"],
        "best_date": fmt_short_date(best_day["date"]) if best_day["count"] > 0 else "—",
        "avg_active": avg_active,
        "longest_len": longest_len,
        "longest_range": (
            fmt_short_date(longest_start)
            if longest_start and longest_start == longest_end
            else (f"{fmt_short_date(longest_start)} – {fmt_short_date(longest_end)}" if longest_start else "—")
        ),
        "current_len": c_len,
        "current_range": (
            fmt_short_date(c_start)
            if c_len == 1 and c_start
            else (
                f"{fmt_short_date(c_start)} – {fmt_short_date(c_end)}"
                if c_len > 1 and c_start and c_end
                else (f"Last active {fmt_short_date(last_active_date)}" if last_active_date else "No recent activity")
            )
        ),
        "monthly": monthly_series,
        "updated": fmt_short_date(last_date),
    }


def generate_stats_svg(stats: dict, username: str) -> str:
    cur_label = f"{stats['current_len']} {'day' if stats['current_len'] == 1 else 'days'}"
    long_label = f"{stats['longest_len']} {'day' if stats['longest_len'] == 1 else 'days'}"
    total_label = f"{stats['total']:,}"
    active_label = f"{stats['active_count']} / {stats['total_days']}"
    best_label = f"{stats['best_count']:,}"
    avg_label = f"{stats['avg_active']:.1f}"

    cur_color = "#39d353" if stats["current_len"] > 0 else "#7d8590"

    # Build 12 monthly bars inside x=40..800, bottom y=840, max height=210
    monthly = stats["monthly"]
    max_val = max((m[3] for m in monthly), default=0)
    bar_w = 48.0
    gap = (760.0 - 12 * bar_w) / 11.0
    baseline_y = 838.0
    max_bar_h = 205.0

    bars_svg = []
    for i, (_yr, _mo, initial, val) in enumerate(monthly):
        bx = 40.0 + i * (bar_w + gap)
        cx = bx + bar_w / 2.0
        delay = round(1.20 + i * 0.05, 2)
        if max_val > 0 and val > 0:
            bh = max(12.0, (val / max_val) * max_bar_h)
            by = baseline_y - bh
            is_peak = val == max_val
            fill = "#39d353" if is_peak else "#26a641"
            if is_peak:
                bars_svg.append(
                    f'<text x="{cx:.2f}" y="{by - 10:.2f}" fill="#39d353" font-size="13" '
                    f'font-weight="700" text-anchor="middle">{val}</text>'
                )
            bars_svg.append(
                f'<rect class="b" x="{bx:.2f}" y="{by:.2f}" width="{bar_w:.2f}" height="{bh:.2f}" '
                f'rx="3" fill="{fill}" style="animation-delay:{delay}s"/>'
            )
        else:
            # Subtle empty slot bar so the 12-month axis looks crisp
            bh = 6.0
            by = baseline_y - bh
            bars_svg.append(
                f'<rect class="b" x="{bx:.2f}" y="{by:.2f}" width="{bar_w:.2f}" height="{bh:.2f}" '
                f'rx="2" fill="#21262d" style="animation-delay:{delay}s"/>'
            )
        bars_svg.append(
            f'<text x="{cx:.2f}" y="856" fill="#7d8590" font-size="12" text-anchor="middle">{initial}</text>'
        )

    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="840" height="880" viewBox="0 0 840 880" '
        'font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace">'
        '<style>'
        '.t{opacity:0;animation:in 0.45s ease-out both}'
        '@keyframes in{0%{opacity:0;transform:translateY(14px)}100%{opacity:1;transform:translateY(0)}}'
        '.b{transform-box:fill-box;transform-origin:bottom;transform:scaleY(0);animation:grow 0.6s ease-out both}'
        '@keyframes grow{to{transform:scaleY(1)}}'
        '@media (prefers-reduced-motion: reduce){.t,.b{opacity:1!important;transform:none!important;animation:none!important}}'
        '</style>'
        '<defs><linearGradient id="sbg" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#111722"/><stop offset="1" stop-color="#0d1117"/>'
        '</linearGradient></defs>'
        '<rect width="840" height="880" rx="12" fill="url(#sbg)"/>'
        '<rect x="0.5" y="0.5" width="839" height="879" rx="12" fill="none" stroke="#30363d" stroke-width="1"/>'
        '<line x1="0" y1="30" x2="840" y2="30" stroke="#30363d"/>'
        '<circle cx="20" cy="15.0" r="5" fill="#ff5f56"/>'
        '<circle cx="36" cy="15.0" r="5" fill="#ffbd2e"/>'
        '<circle cx="52" cy="15.0" r="5" fill="#27c93f"/>'
        f'<text x="420.0" y="19.0" fill="#7d8590" font-size="12" text-anchor="middle">{username}@github: ~$ ./stats.sh</text>'
        # Card 1: Current Streak
        '<g class="t" style="animation-delay:0.00s">'
        '<rect x="20.0" y="54" width="392.0" height="150" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        '<text x="40.0" y="86" fill="#7d8590" font-size="15">$ current streak</text>'
        f'<text x="40.0" y="138" fill="{cur_color}" font-size="40" font-weight="700">{cur_label}</text>'
        f'<text x="40.0" y="172" fill="#7d8590" font-size="13">{stats["current_range"]}</text>'
        '</g>'
        # Card 2: Longest Streak
        '<g class="t" style="animation-delay:0.15s">'
        '<rect x="428.0" y="54" width="392.0" height="150" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        '<text x="448.0" y="86" fill="#7d8590" font-size="15">$ longest streak</text>'
        f'<text x="448.0" y="138" fill="#c9d1d9" font-size="40" font-weight="700">{long_label}</text>'
        f'<text x="448.0" y="172" fill="#7d8590" font-size="13">{stats["longest_range"]}</text>'
        '</g>'
        # Card 3: Total Contributions
        '<g class="t" style="animation-delay:0.30s">'
        '<rect x="20.0" y="220" width="392.0" height="150" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        '<text x="40.0" y="252" fill="#7d8590" font-size="15">$ contributions</text>'
        f'<text x="40.0" y="304" fill="#38bdf8" font-size="40" font-weight="700">{total_label}</text>'
        '<text x="40.0" y="338" fill="#7d8590" font-size="13">in the last year</text>'
        '</g>'
        # Card 4: Active Days
        '<g class="t" style="animation-delay:0.45s">'
        '<rect x="428.0" y="220" width="392.0" height="150" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        '<text x="448.0" y="252" fill="#7d8590" font-size="15">$ active days</text>'
        f'<text x="448.0" y="304" fill="#c9d1d9" font-size="40" font-weight="700">{active_label}</text>'
        f'<text x="448.0" y="338" fill="#7d8590" font-size="13">{stats["active_pct_str"]} of the year</text>'
        '</g>'
        # Card 5: Best Day
        '<g class="t" style="animation-delay:0.60s">'
        '<rect x="20.0" y="386" width="392.0" height="150" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        '<text x="40.0" y="418" fill="#7d8590" font-size="15">$ best day</text>'
        f'<text x="40.0" y="470" fill="#c9d1d9" font-size="40" font-weight="700">{best_label}</text>'
        f'<text x="40.0" y="504" fill="#7d8590" font-size="13">{stats["best_date"]}</text>'
        '</g>'
        # Card 6: Avg / Active Day
        '<g class="t" style="animation-delay:0.75s">'
        '<rect x="428.0" y="386" width="392.0" height="150" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        '<text x="448.0" y="418" fill="#7d8590" font-size="15">$ avg / active day</text>'
        f'<text x="448.0" y="470" fill="#c9d1d9" font-size="40" font-weight="700">{avg_label}</text>'
        '<text x="448.0" y="504" fill="#7d8590" font-size="13">contributions</text>'
        '</g>'
        # Monthly Bar Chart
        '<g class="t" style="animation-delay:1.1s">'
        '<rect x="20" y="552" width="800" height="312" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        '<text x="40" y="582" fill="#7d8590" font-size="15">$ contributions / month</text>'
        f'<text x="800" y="582" fill="#7d8590" font-size="12" text-anchor="end">updated {stats["updated"]}</text>'
        + "".join(bars_svg)
        + '</g></svg>'
    )
    return svg


def main():
    parser = argparse.ArgumentParser(description="Update GitHub contribution SVGs.")
    parser.add_argument("--user", default="alimustopaaop", help="GitHub username")
    parser.add_argument("--out-dir", default="assets", help="Output assets directory")
    parser.add_argument("--from-html", default=None, help="Parse a local contributions HTML file instead of fetching")
    args = parser.parse_args()

    if args.from_html:
        with open(args.from_html, encoding="utf-8", errors="replace") as f:
            total, weeks = parse_contributions_html(f.read())
    else:
        token = os.environ.get("PROFILE_TOKEN") or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if token:
            try:
                total, weeks = fetch_via_graphql(args.user, token)
            except Exception as e:
                print(f"GraphQL fetch failed ({e}), falling back to public HTML endpoint...")
                total, weeks = fetch_via_html(args.user)
        else:
            total, weeks = fetch_via_html(args.user)

    stats = compute_stats(total, weeks)
    os.makedirs(args.out_dir, exist_ok=True)

    heatmap_path = os.path.join(args.out_dir, "contrib-heatmap.svg")
    stats_path = os.path.join(args.out_dir, "stats.svg")

    with open(heatmap_path, "w", encoding="utf-8") as f:
        f.write(generate_heatmap_svg(total, weeks))
    with open(stats_path, "w", encoding="utf-8") as f:
        f.write(generate_stats_svg(stats, args.user))

    print(
        f"Updated {heatmap_path} & {stats_path}: "
        f"total={stats['total']}, active={stats['active_count']}/{stats['total_days']}, "
        f"current_streak={stats['current_len']}, longest_streak={stats['longest_len']}, "
        f"best={stats['best_count']} ({stats['best_date']})"
    )


if __name__ == "__main__":
    main()
