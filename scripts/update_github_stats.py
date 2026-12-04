#!/usr/bin/env python3
"""
Fetch ALL-TIME GitHub contribution calendars (from account creation year to current year)
for a user and generate:
  - assets/contrib-heatmap.svg  (stacked multi-year terminal heatmap, newest year first)
  - assets/stats.svg            (all-time streak, metrics, and yearly contribution chart)

Supports:
  1. GitHub GraphQL API when PROFILE_TOKEN / GH_TOKEN / GITHUB_TOKEN is provided
     (includes private contributions if token has `repo` + `read:user` scopes).
  2. Fallback to GitHub public contributions endpoint per year
     (includes private contributions when "Include private contributions on my profile"
      is enabled in GitHub profile settings).
  3. Local HTML directory via `--from-dir <dir>` containing `contrib_YYYY.html` files.
"""

import argparse
import datetime as dt
import glob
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


def fmt_short_date(d: dt.date, include_year: bool = False) -> str:
    if include_year:
        return f"{MONTH_ABBR[d.month]} {d.day}, {d.year}"
    return f"{MONTH_ABBR[d.month]} {d.day}"


def get_account_start_year(username: str, token: str | None = None, default_year: int = 2023) -> int:
    try:
        headers = {"User-Agent": "alimustopaaop-profile-updater/2.0"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"https://api.github.com/users/{username}", headers=headers)
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        created = data.get("created_at", "")
        if created and len(created) >= 4:
            return int(created[:4])
    except Exception:
        pass
    return default_year


def fetch_year_via_graphql(username: str, year: int, token: str):
    # Query `viewer` if the token belongs to `username` (guarantees private repo contributions
    # are included with `repo` + `read:user` scopes even if profile private-activity toggle is off).
    query = """
    query($login: String!, $from: DateTime!, $to: DateTime!) {
      viewer {
        login
        contributionsCollection(from: $from, to: $to) {
          restrictedContributionsCount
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
      user(login: $login) {
        contributionsCollection(from: $from, to: $to) {
          restrictedContributionsCount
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
    payload = json.dumps({
        "query": query,
        "variables": {
            "login": username,
            "from": f"{year}-01-01T00:00:00Z",
            "to": f"{year}-12-31T23:59:59Z",
        },
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.github.com/graphql",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "alimustopaaop-profile-updater/2.1",
        },
        method="POST",
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=25, context=ctx) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if "errors" in data and not data.get("data"):
        raise RuntimeError(f"GraphQL error for {year}: {data['errors']}")

    viewer = (data.get("data") or {}).get("viewer")
    user = (data.get("data") or {}).get("user")
    if viewer and (viewer.get("login") or "").lower() == username.lower():
        coll = viewer["contributionsCollection"]
        source = "viewer (public+private)"
    elif user:
        coll = user["contributionsCollection"]
        source = "user"
    else:
        raise RuntimeError(f"GraphQL returned neither viewer nor user for {year}: {data}")

    cal = coll["contributionCalendar"]
    private_cnt = int(coll.get("restrictedContributionsCount") or 0)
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
        if week_days:
            weeks.append(week_days)
    total = int(cal["totalContributions"])
    print(f"  [{source}] {year}: total={total} (restricted/private={private_cnt})")
    return total, weeks


def parse_contributions_html(html: str, year: int | None = None):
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
        if year is not None and d.year != year:
            continue
        lv = int(lm.group(1))
        cnt = 0
        if im:
            tt = tooltips.get(im.group(1), "")
            cm = re.search(r"(\d+)\s+contribution", tt)
            if cm:
                cnt = int(cm.group(1))
        day_entries.append({"date": d, "count": cnt, "level": lv})

    if not day_entries:
        raise RuntimeError(f"No contribution cells found in HTML (year={year})")

    day_entries.sort(key=lambda x: x["date"])

    first_date = day_entries[0]["date"]
    days_since_sunday = (first_date.weekday() + 1) % 7
    grid_start = first_date - dt.timedelta(days=days_since_sunday)

    weeks_map = defaultdict(list)
    for item in day_entries:
        week_idx = (item["date"] - grid_start).days // 7
        weeks_map[week_idx].append(item)

    weeks = [weeks_map[idx] for idx in sorted(weeks_map.keys())]

    m_total = re.search(r"([0-9,]+)\s+contributions?\s+in\s+(?:the\s+last\s+year|\d{4})", html)
    if m_total:
        total = int(m_total.group(1).replace(",", ""))
    else:
        total = sum(x["count"] for x in day_entries)

    return total, weeks


def fetch_year_via_html(username: str, year: int):
    url = f"https://github.com/users/{username}/contributions?from={year}-01-01&to={year}-12-31"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (compatible; alimustopaaop-profile-updater/2.0)"},
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=25, context=ctx) as resp:
        html = resp.read().decode("utf-8", errors="replace")
    return parse_contributions_html(html, year=year)


def generate_multiyear_heatmap_svg(yearly_data: list, username: str) -> str:
    """
    yearly_data: list of dicts [{"year": int, "total": int, "weeks": list}] sorted newest-first.
    """
    width = 888
    cell_size = 12.5
    step = 15.5
    x0 = 42
    top_bar_h = 84
    block_h = 174
    bottom_pad = 16
    height = top_bar_h + len(yearly_data) * block_h + bottom_pad

    all_total = sum(y["total"] for y in yearly_data)
    years_sorted = sorted(y["year"] for y in yearly_data)
    span_str = f"{years_sorted[0]} – {years_sorted[-1]}" if len(years_sorted) > 1 else str(years_sorted[0])
    noun = "contribution" if all_total == 1 else "contributions"

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace">',
        '<style>'
        'text.yr { fill:#38bdf8; font-size:14px; font-weight:700; }'
        'text.yr-cnt { fill:#8b949e; font-size:12px; font-weight:600; }'
        'text.lbl { fill:#7d8590; font-size:11px; font-weight:600; }'
        'text.total { fill:#e6edf3; font-size:14px; font-weight:700; }'
        '.c { transform-box:fill-box; transform-origin:center; opacity:0; animation:pop 0.5s ease-out both; }'
        '.g { animation:pop 0.5s ease-out both, flash 0.7s ease-out both; }'
        '@keyframes pop { 0%{opacity:0;transform:scale(.2)} 60%{opacity:1;transform:scale(1.1)} 100%{opacity:1;transform:scale(1)} }'
        '@keyframes flash { 0%{filter:brightness(2.2)} 50%{filter:brightness(2.2)} 100%{filter:brightness(1)} }'
        '@media (prefers-reduced-motion: reduce) { .c { opacity:1 !important; animation:none !important; } }'
        '</style>',
        '<defs><linearGradient id="hbg" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#111722"/><stop offset="1" stop-color="#0d1117"/>'
        '</linearGradient></defs>',
        f'<rect width="{width}" height="{height}" rx="12" fill="url(#hbg)"/>',
        f'<rect x="0.5" y="0.5" width="{width - 1}" height="{height - 1}" rx="12" fill="none" stroke="#30363d" stroke-width="1"/>',
        # Terminal Titlebar
        f'<line x1="0" y1="30" x2="{width}" y2="30" stroke="#30363d"/>',
        '<circle cx="20" cy="15" r="5" fill="#ff5f56"/>',
        '<circle cx="36" cy="15" r="5" fill="#ffbd2e"/>',
        '<circle cx="52" cy="15" r="5" fill="#27c93f"/>',
        f'<text x="{width / 2:.1f}" y="19" fill="#7d8590" font-size="12" text-anchor="middle">'
        f'{username}@github: ~$ ./contributions.sh --all-time</text>',
        # All-time Summary Header & Legend
        f'<text class="total" x="24" y="60">{all_total:,} {noun} '
        f'<tspan fill="#7d8590" font-weight="400" font-size="13">({span_str})</tspan></text>',
        '<text class="lbl" x="724" y="60">Less</text>',
        '<rect x="758" y="50" width="11" height="11" rx="2" fill="#161b22" stroke="#30363d" stroke-width="0.6"/>',
        '<rect x="773" y="50" width="11" height="11" rx="2" fill="#0e4429"/>',
        '<rect x="788" y="50" width="11" height="11" rx="2" fill="#006d32"/>',
        '<rect x="803" y="50" width="11" height="11" rx="2" fill="#26a641"/>',
        '<rect x="818" y="50" width="11" height="11" rx="2" fill="#39d353"/>',
        '<text class="lbl" x="835" y="60">More</text>',
        f'<line x1="20" y1="74" x2="{width - 20}" y2="74" stroke="#21262d" stroke-dasharray="4 4"/>',
    ]

    for yi, yobj in enumerate(yearly_data):
        year = yobj["year"]
        ytotal = yobj["total"]
        weeks = yobj["weeks"]
        by = top_bar_h + yi * block_h

        # Subtle inner panel per year
        parts.append(
            f'<rect x="16" y="{by}" width="{width - 32}" height="{block_h - 10}" rx="8" '
            f'fill="#0d1117" stroke="#21262d" stroke-width="1"/>'
        )
        ynoun = "contribution" if ytotal == 1 else "contributions"
        parts.append(f'<text class="yr" x="28" y="{by + 22}">{year}</text>')
        parts.append(f'<text class="yr-cnt" x="78" y="{by + 22}">· {ytotal:,} {ynoun}</text>')

        # Month labels
        month_y = by + 39
        grid_y0 = by + 46
        last_month = None
        last_label_x = -100.0
        for wi, week in enumerate(weeks):
            if not week:
                continue
            m = week[0]["date"].month
            if m != last_month:
                lx = x0 + wi * step
                if lx - last_label_x >= 34:
                    parts.append(f'<text class="lbl" x="{lx:.1f}" y="{month_y}">{MONTH_ABBR[m]}</text>')
                    last_label_x = lx
                last_month = m

        # Weekday labels
        parts.append(f'<text class="lbl" x="18" y="{grid_y0 + 1 * step + 10:.1f}">M</text>')
        parts.append(f'<text class="lbl" x="18" y="{grid_y0 + 3 * step + 10:.1f}">W</text>')
        parts.append(f'<text class="lbl" x="18" y="{grid_y0 + 5 * step + 10:.1f}">F</text>')

        # Contribution cells
        base_delay = yi * 0.25
        for wi, week in enumerate(weeks):
            cx = x0 + wi * step
            for day in week:
                dow = (day["date"].weekday() + 1) % 7
                cy = grid_y0 + dow * step
                lv = day["level"]
                fill = LEVEL_COLORS.get(lv, "#161b22")
                cls = "c g" if lv > 0 else "c e"
                delay = round(base_delay + wi * 0.025 + dow * 0.015, 3)
                parts.append(
                    f'<rect class="{cls}" x="{cx:.1f}" y="{cy:.1f}" width="{cell_size}" height="{cell_size}" '
                    f'rx="2.5" fill="{fill}" style="animation-delay:{delay}s"/>'
                )

    parts.append('</svg>')
    return "".join(parts)


def compute_alltime_stats(yearly_data: list):
    # Deduplicate by date across all years, capping at today
    today = dt.date.today()
    days_by_date = {}
    for yobj in yearly_data:
        for w in yobj["weeks"]:
            for d in w:
                if d["date"] <= today:
                    days_by_date[d["date"]] = d

    days = [days_by_date[k] for k in sorted(days_by_date.keys())]
    total = sum(y["total"] for y in yearly_data)
    active_days = [d for d in days if d["count"] > 0]
    active_count = len(active_days)

    best_day = max(days, key=lambda x: x["count"]) if days else {"date": today, "count": 0}
    avg_active = (total / active_count) if active_count > 0 else 0.0

    # Longest streak (all-time)
    longest_len = 0
    longest_start = None
    longest_end = None
    cur_len = 0
    cur_start = None
    prev_date = None
    for d in days:
        if d["count"] > 0:
            if cur_len == 0 or (prev_date and (d["date"] - prev_date).days != 1):
                cur_start = d["date"]
                cur_len = 1
            else:
                cur_len += 1
            if cur_len >= longest_len:
                longest_len = cur_len
                longest_start = cur_start
                longest_end = d["date"]
        else:
            cur_len = 0
            cur_start = None
        prev_date = d["date"]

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
            elif (days[idx + 1]["date"] - days[idx]["date"]).days != 1:
                break
            c_start = days[idx]["date"]
            c_len += 1
            idx -= 1

    last_active_date = active_days[-1]["date"] if active_days else None
    years_chron = sorted(yearly_data, key=lambda y: y["year"])
    first_year = years_chron[0]["year"]
    last_year = years_chron[-1]["year"]

    if longest_start and longest_start == longest_end:
        longest_range = fmt_short_date(longest_start, include_year=True)
    elif longest_start and longest_end:
        if longest_start.year == longest_end.year:
            longest_range = f"{fmt_short_date(longest_start)} – {fmt_short_date(longest_end, include_year=True)}"
        else:
            longest_range = f"{fmt_short_date(longest_start, include_year=True)} – {fmt_short_date(longest_end, include_year=True)}"
    else:
        longest_range = "—"

    if c_len == 1 and c_start:
        current_range = fmt_short_date(c_start, include_year=True)
    elif c_len > 1 and c_start and c_end:
        current_range = f"{fmt_short_date(c_start)} – {fmt_short_date(c_end)}"
    elif last_active_date:
        current_range = f"Last active {fmt_short_date(last_active_date, include_year=True)}"
    else:
        current_range = "No recent activity"

    return {
        "total": total,
        "first_year": first_year,
        "last_year": last_year,
        "span_str": f"{first_year}–{last_year}" if first_year != last_year else str(first_year),
        "active_count": active_count,
        "best_count": best_day["count"],
        "best_date": fmt_short_date(best_day["date"], include_year=True) if best_day["count"] > 0 else "—",
        "avg_active": avg_active,
        "longest_len": longest_len,
        "longest_range": longest_range,
        "current_len": c_len,
        "current_range": current_range,
        "yearly_series": [(y["year"], y["total"]) for y in years_chron],
        "updated": fmt_short_date(days[-1]["date"] if days else today, include_year=True),
    }


def generate_stats_svg(stats: dict, username: str) -> str:
    cur_label = f"{stats['current_len']} {'day' if stats['current_len'] == 1 else 'days'}"
    long_label = f"{stats['longest_len']} {'day' if stats['longest_len'] == 1 else 'days'}"
    total_label = f"{stats['total']:,}"
    active_label = f"{stats['active_count']:,} {'day' if stats['active_count'] == 1 else 'days'}"
    best_label = f"{stats['best_count']:,}"
    avg_label = f"{stats['avg_active']:.1f}"

    cur_color = "#39d353" if stats["current_len"] > 0 else "#7d8590"

    # Yearly bar chart inside x=56..784, baseline y=832, max_bar_h=195
    series = stats["yearly_series"]
    n = len(series)
    max_val = max((v for _yr, v in series), default=0)
    chart_x = 56.0
    chart_w = 728.0
    gap = 36.0 if n <= 5 else 20.0
    bar_w = min(130.0, (chart_w - gap * (n - 1)) / max(1, n))
    total_group_w = n * bar_w + (n - 1) * gap
    start_x = chart_x + (chart_w - total_group_w) / 2.0
    baseline_y = 830.0
    max_bar_h = 190.0

    bars_svg = []
    for i, (yr, val) in enumerate(series):
        bx = start_x + i * (bar_w + gap)
        cx = bx + bar_w / 2.0
        delay = round(1.15 + i * 0.1, 2)
        if max_val > 0 and val > 0:
            bh = max(16.0, (val / max_val) * max_bar_h)
            by = baseline_y - bh
            is_peak = val == max_val
            fill = "#39d353" if is_peak else "#26a641"
            val_color = "#39d353" if is_peak else "#c9d1d9"
            bars_svg.append(
                f'<text x="{cx:.2f}" y="{by - 10:.2f}" fill="{val_color}" font-size="14" '
                f'font-weight="700" text-anchor="middle">{val:,}</text>'
            )
            bars_svg.append(
                f'<rect class="b" x="{bx:.2f}" y="{by:.2f}" width="{bar_w:.2f}" height="{bh:.2f}" '
                f'rx="5" fill="{fill}" style="animation-delay:{delay}s"/>'
            )
        else:
            bh = 8.0
            by = baseline_y - bh
            bars_svg.append(
                f'<text x="{cx:.2f}" y="{by - 10:.2f}" fill="#7d8590" font-size="13" '
                f'text-anchor="middle">0</text>'
            )
            bars_svg.append(
                f'<rect class="b" x="{bx:.2f}" y="{by:.2f}" width="{bar_w:.2f}" height="{bh:.2f}" '
                f'rx="3" fill="#21262d" style="animation-delay:{delay}s"/>'
            )
        bars_svg.append(
            f'<text x="{cx:.2f}" y="852" fill="#8b949e" font-size="13" font-weight="600" text-anchor="middle">{yr}</text>'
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
        f'<text x="420.0" y="19.0" fill="#7d8590" font-size="12" text-anchor="middle">{username}@github: ~$ ./stats.sh --all-time</text>'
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
        # Card 3: All-Time Contributions
        '<g class="t" style="animation-delay:0.30s">'
        '<rect x="20.0" y="220" width="392.0" height="150" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        '<text x="40.0" y="252" fill="#7d8590" font-size="15">$ total contributions</text>'
        f'<text x="40.0" y="304" fill="#38bdf8" font-size="40" font-weight="700">{total_label}</text>'
        f'<text x="40.0" y="338" fill="#7d8590" font-size="13">all-time ({stats["span_str"]})</text>'
        '</g>'
        # Card 4: Active Days
        '<g class="t" style="animation-delay:0.45s">'
        '<rect x="428.0" y="220" width="392.0" height="150" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        '<text x="448.0" y="252" fill="#7d8590" font-size="15">$ active days</text>'
        f'<text x="448.0" y="304" fill="#c9d1d9" font-size="40" font-weight="700">{active_label}</text>'
        f'<text x="448.0" y="338" fill="#7d8590" font-size="13">since {stats["first_year"]}</text>'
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
        # Yearly Bar Chart
        '<g class="t" style="animation-delay:1.05s">'
        '<rect x="20" y="552" width="800" height="312" rx="8" fill="#161b22" stroke="#30363d" stroke-width="1"/>'
        f'<text x="40" y="582" fill="#7d8590" font-size="15">$ contributions / year ({stats["span_str"]})</text>'
        f'<text x="800" y="582" fill="#7d8590" font-size="12" text-anchor="end">updated {stats["updated"]}</text>'
        + "".join(bars_svg)
        + '</g></svg>'
    )
    return svg


def main():
    parser = argparse.ArgumentParser(description="Update all-time GitHub contribution SVGs.")
    parser.add_argument("--user", default="alimustopaaop", help="GitHub username")
    parser.add_argument("--out-dir", default="assets", help="Output assets directory")
    parser.add_argument("--start-year", type=int, default=None, help="Override start year (default: GitHub join year)")
    parser.add_argument("--from-dir", default=None, help="Read local contrib_YYYY.html files instead of fetching")
    args = parser.parse_args()

    yearly_data = []

    if args.from_dir:
        files = sorted(glob.glob(os.path.join(args.from_dir, "contrib_*.html")), reverse=True)
        for fp in files:
            m = re.search(r"contrib_(\d{4})\.html$", fp)
            if not m:
                continue
            yr = int(m.group(1))
            with open(fp, encoding="utf-8", errors="replace") as f:
                total, weeks = parse_contributions_html(f.read(), year=yr)
            yearly_data.append({"year": yr, "total": total, "weeks": weeks})
    else:
        token = os.environ.get("PROFILE_TOKEN") or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        current_year = dt.date.today().year
        start_year = args.start_year or get_account_start_year(args.user, token=token, default_year=2023)
        years = list(range(current_year, start_year - 1, -1))
        for yr in years:
            if token:
                try:
                    total, weeks = fetch_year_via_graphql(args.user, yr, token)
                except Exception as e:
                    print(f"GraphQL fetch failed for {yr} ({e}), falling back to HTML...")
                    total, weeks = fetch_year_via_html(args.user, yr)
            else:
                total, weeks = fetch_year_via_html(args.user, yr)
            yearly_data.append({"year": yr, "total": total, "weeks": weeks})

    if not yearly_data:
        raise RuntimeError("No yearly contribution data loaded")

    yearly_data.sort(key=lambda y: y["year"], reverse=True)
    stats = compute_alltime_stats(yearly_data)
    os.makedirs(args.out_dir, exist_ok=True)

    heatmap_path = os.path.join(args.out_dir, "contrib-heatmap.svg")
    stats_path = os.path.join(args.out_dir, "stats.svg")

    with open(heatmap_path, "w", encoding="utf-8") as f:
        f.write(generate_multiyear_heatmap_svg(yearly_data, args.user))
    with open(stats_path, "w", encoding="utf-8") as f:
        f.write(generate_stats_svg(stats, args.user))

    print(
        f"Updated {heatmap_path} & {stats_path}: "
        f"years={stats['span_str']}, total={stats['total']}, active={stats['active_count']}, "
        f"current_streak={stats['current_len']}, longest_streak={stats['longest_len']}, "
        f"best={stats['best_count']} ({stats['best_date']})"
    )


if __name__ == "__main__":
    main()
