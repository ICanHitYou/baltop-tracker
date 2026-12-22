import os
import re
import json
import time
import requests
from datetime import datetime
from zoneinfo import ZoneInfo
from playwright.sync_api import sync_playwright

URL = "https://netherite.gg" + "/leaderboard/skyblock/money"
STATE_FILE = "top25_verlauf.json"
TZ = ZoneInfo("Europe/Berlin")

CHECKS_PER_RUN = 150            # 16 checks = ~27 min coverage per run
SLEEP_BETWEEN_CHECKS = 90      # 90 sec pause between checks
MIN_DIFF_TRACK = 1_000_000     # Track changes >= 1M
ACTIVE_MIN_CHANGES = 15        # Threshold for "Active Players" section
WHALE_ALERT_DIFF = 750_000_000 # Single POSITIVE jump >= 750M triggers Whale highlight
DAILY_NETWORTH_HOUR = 20       # Hour (0-23) for daily Top 10 Estimated Networth report
WEEKLY_RESET_WEEKDAY = 2       # 0=Mon, 1=Tue, 2=Wed, 3=Thu, 4=Fri, 5=Sat, 6=Sun
WEEKLY_RESET_HOUR = 22         # Reset Estimated Networth every Wednesday at 22:00

PLAYER_COLORS = ["🟦", "🟩", "🟨", "🟧", "🟪", "🟥", "🟫"]

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
EVENT_NAME = os.environ.get("GITHUB_EVENT_NAME", "")


def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Missing Telegram Token/Chat-ID:\n", text)
        return
    host = "api.telegram.org"
    api_url = f"https://{host}/bot{TELEGRAM_TOKEN}/sendMessage"
    while len(text) > 4000:
        split_idx = text.rfind("\n\n", 0, 4000)
        if split_idx == -1:
            split_idx = 4000
        requests.post(
            api_url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text[:split_idx],
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        text = text[split_idx:].lstrip()

    requests.post(
        api_url,
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=15,
    )


def parse_money(raw):
    clean = raw.replace("$", "").replace(",", "").strip().upper()
    mult = {"K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}
    if clean and clean[-1] in mult:
        return float(clean[:-1]) * mult[clean[-1]]
    return float(clean)


def format_num(val):
    sign = "-" if val < 0 else ""
    v = abs(val)
    if v >= 1e9:
        return f"{sign}{v/1e9:.2f}B"
    if v >= 1e6:
        s = f"{v/1e6:.2f}".rstrip("0").rstrip(".")
        return f"{sign}{s}M"
    if v >= 1e3:
        s = f"{v/1e3:.1f}".rstrip("0").rstrip(".")
        return f"{sign}{s}K"
    return f"{sign}{v:.0f}"


def format_duration(mins):
    mins = max(2, int(round(mins)))
    if mins >= 60:
        h = mins // 60
        m = mins % 60
        return f"{h}h {m}m" if m > 0 else f"{h}h"
    return f"{mins}m"


def fetch_top25():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
        page = context.new_page()
        page.goto(URL, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(3000)
        body_text = page.inner_text("body")
        browser.close()

    pattern = re.compile(
        r"(?:^|\n)\s*(\d{1,2})\s*\n+\s*(\.?[a-zA-Z0-9_]{2,16})\s*\n+\s*(\$[0-9,\.]+[KMBT]?)",
        re.MULTILINE,
    )

    players = {}
    for match in pattern.finditer(body_text):
        rank = int(match.group(1))
        name = match.group(2).strip()
        raw_bal = match.group(3).strip()
        if 1 <= rank <= 25 and name.lower() not in players:
            players[name.lower()] = {
                "rank": rank,
                "name": name,
                "balance": parse_money(raw_bal),
                "raw": raw_bal,
            }
    return players


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    if "players" not in data:
        return {
            "last_report_slot": "",
            "last_daily_date": "",
            "last_weekly_reset": "",
            "window_start_ts": 0,
            "last_check_ts": 0,
            "tracked_seconds": 0.0,
            "players": data,
            "networth": {},
            "window_changes": {},
            "whale_jumps": [],
            "new_entries": [],
        }
    data.setdefault("last_daily_date", "")
    data.setdefault("last_weekly_reset", "")
    data.setdefault("networth", {})
    data.setdefault("window_start_ts", 0)
    data.setdefault("last_check_ts", 0)
    data.setdefault("tracked_seconds", 0.0)
    data.setdefault("whale_jumps", [])
    return data


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def update_networth(state, key, name, old_bal, new_bal, now_iso):
    nw = state["networth"]
    if key not in nw:
        nw[key] = {
            "name": name,
            "est_networth": max(old_bal, new_bal),
            "visible_bal": new_bal,
            "total_gained": max(0.0, new_bal - old_bal),
            "last_seen": now_iso,
        }
        return

    entry = nw[key]
    entry["name"] = name
    entry["visible_bal"] = new_bal
    entry["last_seen"] = now_iso

    diff = new_bal - old_bal
    if diff > 0:
        entry["est_networth"] += diff
        entry["total_gained"] = entry.get("total_gained", 0.0) + diff

    if new_bal > entry["est_networth"]:
        entry["est_networth"] = new_bal


def check_weekly_networth_reset(state, current, now):
    week_key = now.strftime("%Y-W%W")
    is_reset_time = (now.weekday() == WEEKLY_RESET_WEEKDAY) and (now.hour >= WEEKLY_RESET_HOUR)

    if is_reset_time and state.get("last_weekly_reset") != week_key:
        state["networth"] = {}
        state["last_weekly_reset"] = week_key
        now_iso = now.strftime("%Y-%m-%d %H:%M")

        # Startet ab Mittwoch 22:00 Uhr neu ab dem aktuellen Stand der Top 25
        for key, info in current.items():
            update_networth(state, key, info["name"], info["balance"], info["balance"], now_iso)

        send_telegram("🔄 <b>Weekly Estimated Networth Reset!</b>\nAlle Networth-Werte wurden für die neue Woche auf 0 zurückgesetzt.")


def record_snapshot(state, current, now):
    now_str = now.strftime("%H:%M")
    now_ts = now.timestamp()
    now_iso = now.strftime("%Y-%m-%d %H:%M")

    if state.get("window_start_ts", 0) == 0:
        state["window_start_ts"] = now_ts
    last_ts = state.get("last_check_ts", 0)
    if last_ts > 0:
        delta = now_ts - last_ts
        if 0 < delta <= 300:
            state["tracked_seconds"] = state.get("tracked_seconds", 0.0) + delta
    state["last_check_ts"] = now_ts

    players = state["players"]
    changes = state["window_changes"]
    new_entries = state["new_entries"]
    whale_jumps = state.setdefault("whale_jumps", [])

    for key, info in current.items():
        name = info["name"]
        rank = info["rank"]
        bal = info["balance"]
        raw = info["raw"]
        info["last_check_time"] = now_str

        if key not in players:
            players[key] = info
            update_networth(state, key, name, bal, bal, now_iso)
            if not any(e["name"].lower() == key for e in new_entries):
                new_entries.append({"name": name, "balance": bal, "time": now_str})
            continue

        old_info = players[key]
        old_bal = old_info["balance"]
        prev_time = old_info.get("last_check_time", "")
        diff = bal - old_bal

        update_networth(state, key, name, old_bal, bal, now_iso)

        if abs(diff) >= MIN_DIFF_TRACK:
            if key not in changes:
                changes[key] = {
                    "name": name,
                    "start_bal": old_bal,
                    "start_raw": old_info["raw"],
                    "end_bal": bal,
                    "end_raw": raw,
                    "rank": rank,
                    "count": 0,
                    "first_ts": now_ts,
                    "last_ts": now_ts,
                    "events": [],
                }
            entry = changes[key]
            entry["count"] += 1
            entry["end_bal"] = bal
            entry["end_raw"] = raw
            entry["rank"] = rank
            entry.setdefault("first_ts", now_ts)
            entry["last_ts"] = now_ts

            plus = "+" if diff > 0 else ""
            time_span = f"{prev_time}–{now_str}" if prev_time and prev_time != now_str else now_str
            entry["events"].append(
                f"{format_num(old_bal)} --&gt; {format_num(bal)} ({plus}{format_num(diff)}) [{time_span}]"
            )

            if diff >= WHALE_ALERT_DIFF:
                whale_jumps.append(
                    f"• <b>{name}</b>: {format_num(old_bal)} --&gt; {format_num(bal)} (+{format_num(diff)}) [{time_span}]"
                )

        players[key] = info

    for key in list(players.keys()):
        if key not in current:
            del players[key]


def build_and_send_summary(state, now):
    changes = state["window_changes"]
    new_entries = state["new_entries"]
    whale_jumps = state.get("whale_jumps", [])

    tracked_mins = max(2, int(round(state.get("tracked_seconds", 0.0) / 60.0)))
    max_window_str = format_duration(tracked_mins)

    active_items = []
    other_items = []

    for key, entry in changes.items():
        earned = 0.0
        for ev in entry["events"]:
            m = re.search(r"\(\+([0-9\.]+)([KMBT]?)\)", ev)
            if m:
                earned += parse_money(m.group(1) + m.group(2))

        if entry["count"] >= 2:
            span_mins = (entry.get("last_ts", 0) - entry.get("first_ts", 0)) / 60.0
            active_mins = min(tracked_mins, max(2, int(round(span_mins + 2))))
            time_info = f"~{format_duration(active_mins)} / {max_window_str} active, "
        else:
            time_info = f"1x in {max_window_str}, "


        item_data = {
            "name": entry["name"],
            "count": entry["count"],
            "earned": earned,
            "time_info": time_info,
            "start_bal": entry["start_bal"],
            "end_bal": entry["end_bal"],
            "events": entry["events"],
        }

        if entry["count"] >= ACTIVE_MIN_CHANGES:
            active_items.append(item_data)
        else:
            other_items.append(item_data)

    active_items.sort(key=lambda x: (x["count"], x["earned"]), reverse=True)
    other_items.sort(key=lambda x: (x["count"], x["earned"]), reverse=True)

    color_idx = 0

    def format_colored_player(item):
        nonlocal color_idx
        c = PLAYER_COLORS[color_idx % len(PLAYER_COLORS)]
        color_idx += 1

        earned_str = f"+{format_num(item['earned'])} earned" if item["earned"] > 0 else "0 earned"
        header = f"{c} <b>{item['name']}</b> — {item['count']}x ({item['time_info']}{earned_str})"
        summary_range = f"{c} {format_num(item['start_bal'])} --&gt; {format_num(item['end_bal'])}"
        steps = "\n".join(f"{c} {ev}" for ev in item["events"])
        return f"{header}\n{summary_range}\n{steps}"

    parts = [f"📊 <b>2h Baltop Report ({now.strftime('%H:%M')})</b>"]

    if active_items:
        blocks = [format_colored_player(it) for it in active_items]
        parts.append("🔥 <b>Active Players:</b>\n\n" + "\n\n".join(blocks))

    if other_items:
        blocks = [format_colored_player(it) for it in other_items]
        parts.append("📌 <b>Other Changes:</b>\n\n" + "\n\n".join(blocks))

    if whale_jumps:
        parts.append(f"🐋 <b>Whale Jumps (+{format_num(WHALE_ALERT_DIFF)}+):</b>\n" + "\n".join(whale_jumps))

    if new_entries:
        new_lines = []
        for e in new_entries:
            val_str = format_num(e["balance"]) if "balance" in e else e.get("raw", "")
            new_lines.append(f"• 🆕 <b>{e['name']}</b> ({val_str}) [{e.get('time', '')}]")
        parts.append("✨ <b>New in Top 25:</b>\n" + "\n".join(new_lines))

    if len(parts) == 1:
        parts.append("No balance changes in the last 2 hours.")

    send_telegram("\n\n".join(parts))

    state["window_changes"] = {}
    state["new_entries"] = []
    state["whale_jumps"] = []
    state["window_start_ts"] = now.timestamp()
    state["tracked_seconds"] = 0.0


def build_and_send_daily_networth(state, now):
    nw = state.get("networth", {})
    if not nw:
        return

    ranked = sorted(nw.values(), key=lambda x: x["est_networth"], reverse=True)[:10]
    lines = [f"💎 <b>Daily Estimated Networth Top 10 ({now.strftime('%Y-%m-%d')})</b>\n"]

    for idx, p in enumerate(ranked, start=1):
        est_str = format_num(p["est_networth"])
        vis_str = format_num(p["visible_bal"])
        lines.append(f"{idx}. <b>{p['name']}</b> — Est: <b>{est_str}</b> (Visible: {vis_str})")

    send_telegram("\n".join(lines))


def main():
    state = load_state()

    for i in range(CHECKS_PER_RUN):
        now = datetime.now(TZ)
        current = fetch_top25()

        if current:
            if state is None:
                state = {
                    "last_report_slot": f"{now.strftime('%Y-%m-%d')}-{now.hour // 2}",
                    "last_daily_date": "",
                    "last_weekly_reset": "",
                    "window_start_ts": now.timestamp(),
                    "last_check_ts": now.timestamp(),
                    "tracked_seconds": 0.0,
                    "players": current,
                    "networth": {},
                    "window_changes": {},
                    "whale_jumps": [],
                    "new_entries": [],
                }
                for key, info in current.items():
                    info["last_check_time"] = now.strftime("%H:%M")
                    update_networth(state, key, info["name"], info["balance"], info["balance"], now.strftime("%Y-%m-%d %H:%M"))
                save_state(state)
                send_telegram(f"✅ <b>2h Tracker active!</b>\nSaved {len(current)} players. Next report at the next even hour.")
                return

            check_weekly_networth_reset(state, current, now)
            record_snapshot(state, current, now)

            current_slot = f"{now.strftime('%Y-%m-%d')}-{now.hour // 2}"
            is_two_hour_mark = (now.hour % 2 == 0) and (state.get("last_report_slot") != current_slot)

            if is_two_hour_mark:
                build_and_send_summary(state, now)
                state["last_report_slot"] = current_slot

            today_str = now.strftime("%Y-%m-%d")
            if (now.hour >= DAILY_NETWORTH_HOUR) and (state.get("last_daily_date") != today_str):
                build_and_send_daily_networth(state, now)
                state["last_daily_date"] = today_str
        else:
            print(f"Check {i+1}: No data fetched.")

        if i < CHECKS_PER_RUN - 1:
            time.sleep(SLEEP_BETWEEN_CHECKS)

    if state is not None:
        save_state(state)


if __name__ == "__main__":
    main()
