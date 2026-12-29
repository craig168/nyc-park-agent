import json
import os
import smtplib
import time
from datetime import date, timedelta
from email.message import EmailMessage
from pathlib import Path

import pandas as pd
import requests
from google import genai
from playwright.sync_api import sync_playwright

# --- CONFIGURATION ---
TARGET_PARKS = [
    "McCarren Park",
    "Astoria Park",
    "Central Park",
]
TARGET_SPORT = "Soccer"
LOOKAHEAD_DAYS = 14              # Look 2 weeks out to cover the next 2 weekends
ALLOWED_WEEKDAYS = {5, 6}        # 5 = Saturday, 6 = Sunday
PARK_HOURS = "08:00 to 21:00"

MAP_URL = "https://www.nycgovparks.org/permits/field-and-court/map"
STATE_FILE = Path("state/yesterday_permits.json")
DOWNLOAD_DIR = Path("tmp_downloads")


def _filter_to_weekends(df: pd.DataFrame) -> pd.DataFrame:
    """Keep only rows whose date falls on a Saturday/Sunday within the lookahead window."""
    # Find the first column that looks like a date (e.g., 'Date', 'Start Date', 'Event Date')
    date_col = next((c for c in df.columns if "date" in str(c).lower()), None)
    if not date_col:
        return df

    parsed_dates = pd.to_datetime(df[date_col], errors="coerce")
    today = pd.Timestamp(date.today())
    end_date = today + pd.Timedelta(days=LOOKAHEAD_DAYS)

    mask = (
        parsed_dates.notna()
        & (parsed_dates >= today)
        & (parsed_dates <= end_date)
        & (parsed_dates.dt.weekday.isin(ALLOWED_WEEKDAYS))
    )
    return df.loc[mask].copy()


# --- STEP 1: DOWNLOAD & FILTER TODAY'S PERMIT SPREADSHEETS ---
def download_weekend_permits(parks: list[str]) -> list[dict]:
    DOWNLOAD_DIR.mkdir(exist_ok=True)
    all_permits = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            accept_downloads=True,
            user_agent="NYCParkDigestBot/1.0 (+mailto:you@example.com)",
        )
        page = context.new_page()

        page.route(
            "**/*",
            lambda r: r.abort()
            if r.request.resource_type in {"image", "font", "media"}
            else r.continue_(),
        )

        page.goto(MAP_URL, wait_until="domcontentloaded")

        for park in parks:
            try:
                page.get_by_label("Park Name").select_option(label=park)
                with page.expect_download(timeout=15000) as dl_info:
                    page.get_by_role("button", name="Download").click()

                dl = dl_info.value
                dest = DOWNLOAD_DIR / f"{park.replace(' ', '_')}_{dl.suggested_filename}"
                dl.save_as(dest)

                df = pd.read_csv(dest) if dest.suffix.lower() == ".csv" else pd.read_excel(dest)
                if not df.empty:
                    df = _filter_to_weekends(df)
                    if not df.empty:
                        df["Park"] = park
                        all_permits.extend(df.fillna("").astype(str).to_dict(orient="records"))
            except Exception as e:
                print(f"[WARN] Could not fetch {park}: {e}")

            time.sleep(2.5)

        browser.close()

    return all_permits


# --- STEP 2: DIFF AGAINST YESTERDAY'S SNAPSHOT ---
def diff_permits(today_records: list[dict]) -> dict:
    STATE_FILE.parent.mkdir(exist_ok=True)
    yesterday_records = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else []

    today_set = {json.dumps(r, sort_keys=True) for r in today_records}
    yesterday_set = {json.dumps(r, sort_keys=True) for r in yesterday_records}

    newly_booked = [json.loads(s) for s in (today_set - yesterday_set)]
    newly_opened = [json.loads(s) for s in (yesterday_set - today_set)]

    STATE_FILE.write_text(json.dumps(today_records, indent=2))

    return {
        "total_weekend_permits": len(today_records),
        "newly_booked": newly_booked,
        "newly_opened_or_cancelled": newly_opened,
    }


# --- STEP 3: GEMINI ANALYSIS & DIGEST GENERATION ---
def generate_ai_digest(today_records: list[dict], diff: dict) -> str:
    # Automatically reads GEMINI_API_KEY from environment variables
    client = genai.Client()
    today_str = date.today().isoformat()
    end_str = (date.today() + timedelta(days=LOOKAHEAD_DAYS)).isoformat()

    prompt = f"""
You are an NYC Parks weekend field availability assistant.
Today is {today_str}. Review the Saturday and Sunday permits for {TARGET_PARKS} between {today_str} and {end_str}.
Target sport: {TARGET_SPORT}. Usable park hours: {PARK_HOURS}.

Write a crisp, scannable weekend digest with three short sections:
1. **Newly Opened / Cancelled Weekend Slots** (highlight anything in `newly_opened_or_cancelled` first!)
2. **Best Open Weekend Windows** (subtract issued permits from {PARK_HOURS} for each park/field)
3. **Newly Booked Since Yesterday** (brief bullet list if any)

Remind the reader briefly that unpermitted slots are first-come, first-served for pickup play, and official permits require 7 days' notice.

DIFF DATA:
{json.dumps(diff, indent=2)[:12000]}

UPCOMING WEEKEND PERMITS:
{json.dumps(today_records, indent=2)[:25000]}
"""

    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
    )
    return response.text


# --- STEP 4: SEND TO SLACK OR EMAIL ---
def send_slack(message: str):
    webhook_url = os.environ.get("SLACK_WEBHOOK_URL")
    if not webhook_url:
        return
    resp = requests.post(webhook_url, json={"text": message}, timeout=10)
    resp.raise_for_status()
    print("Sent digest to Slack.")


def send_email(subject: str, body: str):
    smtp_user = os.environ.get("SMTP_USER")
    smtp_pass = os.environ.get("SMTP_PASS")
    to_email = os.environ.get("ALERT_EMAIL_TO")
    if not (smtp_user and smtp_pass and to_email):
        return

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = to_email
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(smtp_user, smtp_pass)
        smtp.send_message(msg)
    print(f"Sent digest email to {to_email}.")


if __name__ == "__main__":
    permits = download_weekend_permits(TARGET_PARKS)
    diff = diff_permits(permits)
    digest = generate_ai_digest(permits, diff)

    print(digest)
    send_slack(digest)
    send_email(f"NYC Parks Weekend Open Slots — {date.today().isoformat()}", digest)
