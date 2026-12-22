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

CHECKS_PER_RUN = 18            # 30 checks = ~45 min coverage per run
SLEEP_BETWEEN_CHECKS = 90      # 90 sec pause between checks
MIN_DIFF_TRACK = 1_000_000     # Track changes >= 1M
ACTIVE_MIN_CHANGES = 20        # Threshold for "Active" section
WHALE_ALERT_DIFF = 750_000_000 # Single jump >= 750M triggers Whale highlight
DAILY_NETWORTH_HOUR = 20       # Hour (0-23) for daily Top 10 Estimated Networth report

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
EVENT_NAME = os.environ.get("GITHUB_EVENT_NAME", "")


def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Missing Telegram Token/Chat-ID:\n", text)
        return
    host = "api.telegram.org"
    api_url = f"https://{host}/bot{TELEGRAM_TOKEN}/sendMessage"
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
            "players": data,
            "networth": {},
            "window_changes": {},
            "new_entries": [],
        }
    data.setdefault("last_daily_date", "")
    data.setdefault("networth", {})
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

    # Falls sichtbarer Kontostand höher liegt als bisherige Schätzung, anpassen
    if new_bal > entry["est_networth"]:
        entry["est_networth"] = new_bal


def record_snapshot(state, current, now):
    now_str = now.strftime("%H:%M")
    now_ts = now.timestamp()
    now_iso = now.strftime("%Y-%m-%d %H:%M")

    players = state["players"]
    changes = state["window_changes"]
    new_entries = state["new_entries"]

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
                    "has_whale": False,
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

            is_whale = abs(diff) >= WHALE_ALERT_DIFF
            if is_whale:
                entry["has_whale"] = True

            plus = "+" if diff > 0 else ""
            whale_tag = " 🐋" if is_whale else ""
            time_span = f"{prev_time}–{now_str}" if prev_time and prev_time != now_str else now_str
            entry["events"].append(
                f"{format_num(old_bal)} --&gt; {format_num(bal)} ({plus}{format_num(diff)}) [{time_span}]{whale_tag}"
            )

        players[key] = info

    for key in list(players.keys()):
        if key not in current:
            del players[key]


def build_and_send_summary(state, now):
    changes = state["window_changes"]
    new_entries = state["new_entries"]

    active_list = []
    whale_list = []
    other_list = []

    for key, entry in changes.items():
        # Nur positive Gewinne aufsummieren (Abhebungen zählen nicht als Verlust)
        earned = 0.0
        for ev in entry["events"]:
            m = re.search(r"\(\+([0-9\.]+)([KMBT]?)\)", ev)
            if m:
                earned += parse_money(m.group(1) + m.group(2))

        earned_str = f"+{format_num(earned)} earned" if earned > 0 else "0 earned"
        summary_range = f"  {format_num(entry['start_bal'])} --&gt; {format_num(entry['end_bal'])}"
        steps = "\n".join(f"  {ev}" for ev in entry["events"])

        # Aktive Zeit berechnen (ab 2 Änderungen sinnvoll)
        if entry["count"] >= 2:
            span_mins = (entry.get("last_ts", 0) - entry.get("first_ts", 0)) / 60.0
            active_dur = format_duration(span_mins + 2)
            time_info = f"~{active_dur} active, "
        else:
            time_info = ""

        header = f"• <b>{entry['name']}</b> — {entry['count']}x ({time_info}{earned_str})"
        block = f"{header}\n{summary_range}\n  History:\n{steps}"

        if entry["count"] >= ACTIVE_MIN_CHANGES:
            active_list.append((entry["count"], earned, block))
        elif entry.get("has_whale"):
            whale_list.append((earned, entry["count"], block))
        else:
            other_list.append((entry["count"], earned, block))

    active_list.sort(key=lambda x: (x[0], x[1]), reverse=True)
    whale_list.sort(key=lambda x: (x[0], x[1]), reverse=True)
    other_list.sort(key=lambda x: (x[0], x[1]), reverse=True)

    parts = [f"📊 <b>2h Baltop Report ({now.strftime('%H:%M')})</b>"]

    if active_list:
        parts.append("🔥 <b>Active Players:</b>\n" + "\n\n".join(x[2] for x in active_list))

    if whale_list:
        parts.append(f"🐋 <b>Whale Moves ({format_num(WHALE_ALERT_DIFF)}+ jump):</b>\n" + "\n\n".join(x[2] for x in whale_list))

    if other_list:
        parts.append("📌 <b>Other Changes:</b>\n" + "\n\n".join(x[2] for x in other_list))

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
                    "players": current,
                    "networth": {},
                    "window_changes": {},
                    "new_entries": [],
                }
                for key, info in current.items():
                    update_networth(state, key, info["name"], info["balance"], info["balance"], now.strftime("%Y-%m-%d %H:%M"))
                save_state(state)
                send_telegram(f"✅ <b>2h Tracker active!</b>\nSaved {len(current)} players. Next report at the next even hour.")
                return

            record_snapshot(state, current, now)

            current_slot = f"{now.strftime('%Y-%m-%d')}-{now.hour // 2}"
            is_two_hour_mark = (now.hour % 2 == 0) and (state.get("last_report_slot") != current_slot)
            is_manual_test = (EVENT_NAME == "workflow_dispatch") and (i == CHECKS_PER_RUN - 1)

            if is_two_hour_mark or is_manual_test:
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
