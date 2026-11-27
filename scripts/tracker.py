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

GTA6_RACE_URL = "https://vuyp.github.io/gta6-pc-race/"
PORTWATCH_TRACKER_URL = "https://portwatch-vi.xyz/data/tracker.json"
PORTWATCH_PINNED_URL = "https://portwatch-vi.xyz/data/pinned.json"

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


def to_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def compute_portwatch_score(gta_obj: dict[str, Any] | None) -> float | None:
    if not isinstance(gta_obj, dict) or not gta_obj:
        return None
    fps_norm = min(to_float(gta_obj.get("fps")), 30.0) / 30.0
    weighted_sum = (
        0.10 * to_float(gta_obj.get("loads"))
        + 0.10 * to_float(gta_obj.get("boots"))
        + 0.10 * to_float(gta_obj.get("menu"))
        + 0.10 * to_float(gta_obj.get("world"))
        + 0.10 * to_float(gta_obj.get("playable"))
        + 0.16 * to_float(gta_obj.get("story"))
        + 0.14 * to_float(gta_obj.get("render"))
        + 0.10 * fps_norm
        + 0.10 * to_float(gta_obj.get("stability"))
    )
    return round(weighted_sum * 100.0, 1)


def fetch_gta6_race() -> dict[str, Any]:
    resp = requests.get(GTA6_RACE_URL, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    fact_el = soup.select_one(".hero__fact")
    how_el = soup.select_one(".hero__how")
    overall = " ".join(fact_el.get_text(" ", strip=True).split()) if fact_el else ""
    overall_sub = " ".join(how_el.get_text(" ", strip=True).split()) if how_el else ""

    builds: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for link in soup.select("a.name"):
        name = " ".join(link.get_text(" ", strip=True).split())
        if not name or name in seen_names:
            continue

        meter = None
        parent = link.parent
        while parent is not None and parent.name not in ("body", "section"):
            meter = parent.select_one(".meter")
            if meter is not None:
                break
            parent = parent.parent

        aria = meter.get("aria-label", "") if meter else ""
        stage_match = re.search(r"Stage\s+(\d+)\s+of\s+(\d+)", aria, flags=re.IGNORECASE)
        if stage_match:
            stage = int(stage_match.group(1))
            max_stage = int(stage_match.group(2)) or 7
            pct = round((stage / max_stage) * 100.0, 1)
        else:
            stage = 0
            pct = None

        seen_names.add(name)
        builds.append({
            "rank": len(builds) + 1,
            "name": name,
            "stage": stage,
            "pct": pct,
            "stage_label": aria,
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
    scored_items: list[dict[str, Any]] = []

    for item in efforts_raw:
        nuked = item.get("nuked")
        if isinstance(nuked, dict) and not nuked.get("keepScore", False):
            continue
        name = str(item.get("name") or item.get("id") or "Unknown")
        tier = str(item.get("tier") or "")
        pct = compute_portwatch_score(item.get("gta"))
        scored_items.append({
            "name": name,
            "tier": tier,
            "pct": pct,
        })

    scored_items.sort(key=lambda x: (x["pct"] is not None, x["pct"] or -1.0), reverse=True)

    builds: list[dict[str, Any]] = []
    for idx, item in enumerate(scored_items, start=1):
        builds.append({
            "rank": idx,
            "name": item["name"],
            "tier": item["tier"],
            "pct": item["pct"],
        })

    tracked_scores = [b["pct"] for b in builds if b["pct"] is not None and b["tier"] == "tracked"]
    all_scores = [b["pct"] for b in builds if b["pct"] is not None]
    top_score = tracked_scores[0] if tracked_scores else (all_scores[0] if all_scores else None)
    overall = f"{top_score}%" if top_score is not None else ""

    return {
        "overall": overall,
        "builds": builds,
        "pinned": {
            "show": bool(pinned_data.get("show", False)),
            "name": str(pinned_data.get("name") or "").strip(),
            "text": str(pinned_data.get("text") or "").strip(),
            "updated": str(pinned_data.get("updated") or "").strip(),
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
        send_fcm(
            source_label,
            "overall",
            "Zmiana wyniku Overall",
            f"{old_overall or 'brak'} -> {new_overall}",
        )

    # 3. Buildy powyżej 80% oraz zbiorcze zmiany w Top 10 rankingu
    old_builds = {b["name"]: b for b in old_data.get("builds", [])}
    top10_changes: list[str] = []

    for b in new_data.get("builds", []):
        name = b["name"]
        new_rank = b.get("rank")
        new_pct = b.get("pct")
        prev = old_builds.get(name)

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

        # Tylko Top 10 i tylko projekty z wynikiem > 0%
        if new_pct is not None and new_pct > 0.0:
            old_rank = prev.get("rank") if prev is not None else None
            in_top_10 = (new_rank is not None and new_rank <= 10) or (
                old_rank is not None and old_rank <= 10
            )
            if in_top_10 and old_rank != new_rank:
                if old_rank is None:
                    top10_changes.append(f"{name} (nowy #{new_rank}, {new_pct}%)")
                else:
                    top10_changes.append(f"{name} (#{old_rank}→#{new_rank}, {new_pct}%)")

    if top10_changes:
        if len(top10_changes) == 1:
            send_fcm(
                source_label,
                "ranking",
                "Zmiana w Top 10 rankingu",
                top10_changes[0],
            )
        else:
            send_fcm(
                source_label,
                "ranking",
                f"Zmiany w Top 10 ({len(top10_changes)} proj.)",
                ", ".join(top10_changes),
            )


def main() -> None:
    init_firebase()
    old_state = load_state()
    is_initial = not bool(old_state) or "PortWatch" not in old_state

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
