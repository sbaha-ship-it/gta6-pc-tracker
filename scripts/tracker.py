#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import firebase_admin
import requests
from bs4 import BeautifulSoup
from firebase_admin import credentials, messaging

# === PODMIEŃ NA DOKŁADNE ADRESY Z PRZEGLĄDARKI ===
GTA6_RACE_URL = "https://vuyp.github.io/gta6-pc-race/"
PORTWATCH_TRACKER_URL = "https://TWOJ-ADRES-PORTWATCH/tracker.json"
PORTWATCH_PINNED_URL = "https://TWOJ-ADRES-PORTWATCH/pinned_2.json"

FCM_TOPIC = "gta6_updates"
STATE_FILE = Path("state.json")
HEADERS = {"User-Agent": "GTA6-PC-Tracker-Bot/1.0"}


def init_firebase() -> None:
    raw_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw_json:
        raise RuntimeError("Brak sekretu FIREBASE_SERVICE_ACCOUNT_JSON!")
    cred_dict = json.loads(raw_json)
    cred = credentials.Certificate(cred_dict)
    firebase_admin.initialize_app(cred)


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def parse_pct(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.search(r"(\d+(?:\.\d+)?)", str(value))
    return float(match.group(1)) if match else None


def fetch_gta6_race() -> dict[str, Any]:
    resp = requests.get(GTA6_RACE_URL, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    overall_el = soup.select_one("#stat-overall")
    overall_sub_el = soup.select_one("#stat-overall-sub")
    overall = overall_el.get_text(strip=True) if overall_el else ""
    overall_sub = overall_sub_el.get_text(strip=True) if overall_sub_el else ""

    builds: list[dict[str, Any]] = []
    for idx, row in enumerate(soup.select("#efforts-tbody tr.effort-row"), start=1):
        rank_el = row.select_one(".rank-num")
        title_el = row.select_one(".effort-title")
        pct_el = row.select_one(".overall-pct")

        rank_text = rank_el.get_text(strip=True) if rank_el else str(idx)
        rank_num = int(re.sub(r"\D", "", rank_text) or idx)
        name = title_el.get_text(strip=True) if title_el else f"Build #{idx}"
        pct_raw = pct_el.get_text(strip=True) if pct_el else ""
        pct = parse_pct(pct_raw)

        builds.append({
            "rank": rank_num,
            "name": name,
            "pct": pct,
            "pct_raw": pct_raw,
        })

    return {
        "overall": overall,
        "overall_sub": overall_sub,
        "builds": builds,
    }


def fetch_portwatch() -> dict[str, Any]:
    tracker_resp = requests.get(PORTWATCH_TRACKER_URL, headers=HEADERS, timeout=20)
    tracker_resp.raise_for_status()
    tracker_data = tracker_resp.json()

    pinned_data: dict[str, Any] = {}
    try:
        pinned_resp = requests.get(PORTWATCH_PINNED_URL, headers=HEADERS, timeout=20)
        if pinned_resp.ok:
            pinned_data = pinned_resp.json()
    except requests.RequestException:
        pass

    efforts_raw = tracker_data.get("efforts") or []
    builds: list[dict[str, Any]] = []
    for idx, item in enumerate(efforts_raw, start=1):
        name = str(item.get("name") or item.get("id") or f"Effort #{idx}")
        pct = parse_pct(item.get("overall") or item.get("score") or item.get("progress"))
        builds.append({
            "rank": idx,
            "name": name,
            "pct": pct,
            "stage": item.get("stage"),
        })

    overall = str(tracker_data.get("overall") or "")
    if not overall and builds and builds[0]["pct"] is not None:
        overall = f"{builds[0]['pct']}%"

    pinned_text = str(pinned_data.get("text") or "").strip()
    pinned_author = str(pinned_data.get("name") or "").strip()
    pinned_updated = str(pinned_data.get("updated") or "").strip()
    pinned_show = bool(pinned_data.get("show", False))

    return {
        "overall": overall,
        "builds": builds,
        "pinned": {
            "show": pinned_show,
            "name": pinned_author,
            "text": pinned_text,
            "updated": pinned_updated,
        },
    }


def send_fcm(source_label: str, category: str, title: str, body: str) -> None:
    msg = messaging.Message(
        topic=FCM_TOPIC,
        notification=messaging.Notification(
            title=f"[{source_label}] {title}",
            body=body[:240],
        ),
        data={
            "source": source_label,
            "category": category,
            "title": title,
            "body": body,
        },
        android=messaging.AndroidConfig(
            priority="high",
            notification=messaging.AndroidNotification(
                channel_id="gta6_tracker_channel",
                priority="high",
            ),
        ),
    )
    response = messaging.send(msg)
    print(f"Wysłano FCM [{source_label}] {title} -> {response}")


def diff_and_notify(
    source_label: str,
    old_data: dict[str, Any],
    new_data: dict[str, Any],
    is_initial: bool,
) -> None:
    if is_initial:
        return

    # 1. Przypięta wiadomość (PortWatch)
    if "pinned" in new_data:
        old_pin = old_data.get("pinned") or {}
        new_pin = new_data.get("pinned") or {}
        if new_pin.get("show") and (
            new_pin.get("text") != old_pin.get("text")
            or new_pin.get("updated") != old_pin.get("updated")
        ):
            clean_text = new_pin.get("text", "").replace("**", "")
            author = new_pin.get("name") or "Pinned"
            send_fcm(
                source_label,
                "pinned",
                f"Przypięta wiadomość ({author})",
                clean_text,
            )

    # 2. Zmiana Overall
    old_overall = str(old_data.get("overall") or "")
    new_overall = str(new_data.get("overall") or "")
    if new_overall and new_overall != old_overall:
        sub = f" ({new_data['overall_sub']})" if new_data.get("overall_sub") else ""
        send_fcm(
            source_label,
            "overall",
            "Zmiana wyniku Overall",
            f"{old_overall or 'brak'} -> {new_overall}{sub}",
        )

    # 3. Ranking oraz buildy powyżej 80%
    old_builds = {b["name"]: b for b in old_data.get("builds", [])}
    for b in new_data.get("builds", []):
        name = b["name"]
        new_rank = b.get("rank")
        new_pct = b.get("pct")
        prev = old_builds.get(name)

        # Nowy build > 80% lub aktualizacja wyniku powyżej 80%
        if new_pct is not None and new_pct > 80.0:
            if prev is None:
                send_fcm(
                    source_label,
                    "build_80",
                    f"Nowy build >80%: {name}",
                    f"Wynik: {new_pct}% (pozycja #{new_rank})",
                )
            elif prev.get("pct") != new_pct:
                send_fcm(
                    source_label,
                    "build_80",
                    f"Build >80% zaktualizowany: {name}",
                    f"{prev.get('pct')}% -> {new_pct}% (pozycja #{new_rank})",
                )

        # Zmiana pozycji w rankingu
        if prev is not None and prev.get("rank") != new_rank:
            pct_info = f" ({new_pct}%)" if new_pct is not None else ""
            send_fcm(
                source_label,
                "ranking",
                f"Zmiana w rankingu: {name}",
                f"#{prev.get('rank')} -> #{new_rank}{pct_info}",
            )


def main() -> None:
    init_firebase()
    old_state = load_state()
    is_initial = not bool(old_state)

    new_state: dict[str, Any] = {}

    try:
        race_data = fetch_gta6_race()
        new_state["GTA6-Race"] = race_data
        diff_and_notify("GTA6-Race", old_state.get("GTA6-Race", {}), race_data, is_initial)
    except Exception as exc:
        print(f"[ERROR] GTA6-Race: {exc}")
        if "GTA6-Race" in old_state:
            new_state["GTA6-Race"] = old_state["GTA6-Race"]

    try:
        pw_data = fetch_portwatch()
        new_state["PortWatch"] = pw_data
        diff_and_notify("PortWatch", old_state.get("PortWatch", {}), pw_data, is_initial)
    except Exception as exc:
        print(f"[ERROR] PortWatch: {exc}")
        if "PortWatch" in old_state:
            new_state["PortWatch"] = old_state["PortWatch"]

    if new_state != old_state:
        save_state(new_state)
        print("Zapisano nowy state.json.")
    else:
        print("Brak zmian w state.json.")


if __name__ == "__main__":
    main()