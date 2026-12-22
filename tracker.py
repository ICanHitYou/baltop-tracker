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

CHECKS_PER_RUN = 15          # 2 Checks pro 5-Min-Lauf = ca. alle 2,5 Minuten
SLEEP_BETWEEN_CHECKS = 180  # Sekunden Pause zwischen den zwei Checks
MIN_DIFF_TRACK = 1_000_000  # Ab $1M Bewegung wird intern mitgezählt (0 = jede)
ACTIVE_MIN_CHANGES = 10      # Ab wie vielen Änderungen in 2h jemand als "daueraktiv" gilt
is_two_hour_mark = (now.hour % 2 == 0) and (state.get("last_report_slot") != current_slot))
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
EVENT_NAME = os.environ.get("GITHUB_EVENT_NAME", "")


def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Kein Telegram Token/Chat-ID gesetzt:\n", text)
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


def format_short(val):
    sign = "-" if val < 0 else ""
    v = abs(val)
    if v >= 1e9:
        return f"{sign}${v/1e9:,.2f}B"
    if v >= 1e6:
        return f"{sign}${v/1e6:,.2f}M"
    return f"{sign}${v:,.0f}"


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
    # Falls noch das alte Dateiformat vorliegt, automatisch umwandeln
    if "players" not in data:
        return {
            "last_report_slot": "",
            "players": data,
            "window_changes": {},
            "new_entries": [],
        }
    return data


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def record_snapshot(state, current, now):
    now_str = now.strftime("%H:%M")
    players = state["players"]
    changes = state["window_changes"]
    new_entries = state["new_entries"]

    for key, info in current.items():
        name = info["name"]
        rank = info["rank"]
        bal = info["balance"]
        raw = info["raw"]

        if key not in players:
            players[key] = info
            if not any(e["name"].lower() == key for e in new_entries):
                new_entries.append({"name": name, "rank": rank, "raw": raw, "time": now_str})
            continue

        old_info = players[key]
        diff = bal - old_info["balance"]

        if abs(diff) >= MIN_DIFF_TRACK:
            if key not in changes:
                changes[key] = {
                    "name": name,
                    "start_bal": old_info["balance"],
                    "start_raw": old_info["raw"],
                    "end_bal": bal,
                    "end_raw": raw,
                    "rank": rank,
                    "count": 0,
                    "events": [],
                }
            entry = changes[key]
            entry["count"] += 1
            entry["end_bal"] = bal
            entry["end_raw"] = raw
            entry["rank"] = rank
            plus = "+" if diff > 0 else ""
            entry["events"].append(f"{now_str} ({plus}{format_short(diff)})")

        players[key] = info


def build_and_send_summary(state, now):
    changes = state["window_changes"]
    new_entries = state["new_entries"]

    active_list = []
    single_list = []

    for key, entry in changes.items():
        total_diff = entry["end_bal"] - entry["start_bal"]
        plus = "+" if total_diff > 0 else ""
        line = (
            f"• <b>{entry['name']} (#{entry['rank']})</b> — <b>{entry['count']}x geändert</b> ({plus}{format_short(total_diff)})\n"
            f"  <code>{entry['start_raw']}</code> → <code>{entry['end_raw']}</code>\n"
            f"  <i>Verlauf: {', '.join(entry['events'][-6:])}</i>"
        )
        if entry["count"] >= ACTIVE_MIN_CHANGES:
            active_list.append((entry["count"], abs(total_diff), line))
        else:
            single_list.append((entry["count"], abs(total_diff), line))

    active_list.sort(key=lambda x: (x[0], x[1]), reverse=True)
    single_list.sort(key=lambda x: (x[0], x[1]), reverse=True)

    parts = [f"📊 <b>2h-Report Skyblock Top 25 ({now.strftime('%H:%M')} Uhr)</b>"]

    if active_list:
        parts.append("🔥 <b>Immer wieder Bewegung (3+ Änderungen):</b>\n" + "\n\n".join(x[2] for x in active_list))

    if single_list:
        parts.append("📌 <b>Einzelne Änderungen (1–2x):</b>\n" + "\n\n".join(x[2] for x in single_list))

    if new_entries:
        new_lines = [f"• 🆕 <b>{e['name']}</b> auf #{e['rank']} ({e['raw']}, {e['time']})" for e in new_entries]
        parts.append("✨ <b>Neu in den Top 25:</b>\n" + "\n".join(new_lines))

    if len(parts) == 1:
        parts.append("Keine nennenswerten Kontobewegungen in den letzten 2 Stunden.")

    send_telegram("\n\n".join(parts))

    # Fenster nach dem Report zurücksetzen
    state["window_changes"] = {}
    state["new_entries"] = []


def main():
    state = load_state()

    for i in range(CHECKS_PER_RUN):
        now = datetime.now(TZ)
        current = fetch_top25()

        if current:
            if state is None:
                state = {
                    "last_report_slot": f"{now.strftime('%Y-%m-%d')}-{now.hour // 2}",
                    "players": current,
                    "window_changes": {},
                    "new_entries": [],
                }
                save_state(state)
                send_telegram(f"✅ <b>2h-Tracker aktiv!</b>\n{len(current)} Spieler gespeichert. Nächster Report zur nächsten geraden Stunde.")
                return
            record_snapshot(state, current, now)
        else:
            print(f"Check {i+1}: Keine Daten ausgelesen.")

        if i < CHECKS_PER_RUN - 1:
            time.sleep(SLEEP_BETWEEN_CHECKS)

    if state is None:
        return

    now = datetime.now(TZ)
    current_slot = f"{now.strftime('%Y-%m-%d')}-{now.hour // 2}"
    is_two_hour_mark = (now.hour % 2 == 0) and (now.minute < 15) and (state.get("last_report_slot") != current_slot)
    is_manual_test = (EVENT_NAME == "workflow_dispatch")

    if is_two_hour_mark or is_manual_test:
        build_and_send_summary(state, now)
        state["last_report_slot"] = current_slot

    save_state(state)


if __name__ == "__main__":
    main()
