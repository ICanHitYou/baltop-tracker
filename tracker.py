import os
import re
import json
import requests
from datetime import datetime
from playwright.sync_api import sync_playwright

URL = "https://netherite.gg" + "/leaderboard/skyblock/money"
STATE_FILE = "top25_verlauf.json"
MIN_DIFF_ALERT = 10_000_000  # Meldet Änderungen ab $10M (0 = jede Änderung melden)

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("Kein Telegram Token/Chat-ID gesetzt:\n", text)
        return
    host = "api.telegram.org"
    api_url = f"https://{host}/bot{TELEGRAM_TOKEN}/sendMessage"
    requests.post(api_url, json={
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }, timeout=15)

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
        re.MULTILINE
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
                "raw": raw_bal
            }
    return players

def main():
    current = fetch_top25()
    if not current:
        print("Warnung: Keine Leaderboard-Daten ausgelesen (evtl. Seitenstruktur/Cloudflare).")
        return

    if not os.path.exists(STATE_FILE):
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(current, f, indent=2)
        send_telegram(f"✅ <b>Netherite Top-25 Tracker aktiv!</b>\nEs wurden {len(current)} Spieler gespeichert.")
        return

    with open(STATE_FILE, "r", encoding="utf-8") as f:
        previous = json.load(f)

    alerts = []

    for key, info in sorted(current.items(), key=lambda x: x[1]["rank"]):
        name = info["name"]
        rank = info["rank"]
        bal = info["balance"]
        raw = info["raw"]

        if key not in previous:
            alerts.append(f"🆕 <b>Neu in Top 25 (#{rank}):</b> {name} ({raw})")
        else:
            old_bal = previous[key]["balance"]
            diff = bal - old_bal
            if abs(diff) >= MIN_DIFF_ALERT:
                arrow = "📈" if diff > 0 else "📉"
                plus = "+" if diff > 0 else ""
                alerts.append(
                    f"{arrow} <b>{name} (#{rank}):</b> {plus}{format_short(diff)}\n"
                    f"   <code>{previous[key]['raw']}</code> → <code>{raw}</code>"
                )

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(current, f, indent=2)

    if alerts:
        now_str = datetime.now().strftime("%H:%M")
        msg = f"🚨 <b>Skyblock Top-25 Update ({now_str})</b>\n\n" + "\n\n".join(alerts)
        send_telegram(msg)
    else:
        print("Keine relevanten Änderungen.")

if __name__ == "__main__":
    main()
