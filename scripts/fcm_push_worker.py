#!/usr/bin/env python3
"""MON push worker.

Polls the public 365Scores web feed and sends Firebase Cloud Messaging (HTTP v1)
messages, so notifications are real server push and reach every user who has the
app installed, not just one phone.

Topics the Android app should subscribe to:

  mon_all       every user. Kickoff and goals in the big competitions listed in
                config.json under "broadcast_competition_ids".
  t_<teamId>    one per 365Scores team id. Kickoff and goals for that team's
                games, whatever the competition. The app subscribes to a topic
                for each team the user follows.
  mon_news      news items whose title mentions one of "news_keywords".

Environment:
  FCM_SERVICE_ACCOUNT   service-account JSON, one line or raw (repo secret)
  STATE_PATH            default state/push_state.json
  CONFIG_PATH           default scripts/config.json
  DRY_RUN               "1" logs what it would send, sends nothing
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import requests
from google.oauth2 import service_account
from google.auth.transport.requests import AuthorizedSession

FEED = "https://webws.365scores.com/web"
FEED_QUERY = {
    "appTypeId": 5,
    "langId": 27,  # Arabic
    "timezoneName": "Africa/Cairo",
    "userCountryId": 63,  # Egypt
    "sports": 1,
}
SCOPES = ["https://www.googleapis.com/auth/firebase.messaging"]
MAX_SENDS_PER_RUN = 20
CAIRO = timezone(timedelta(hours=2))  # Egypt has no DST since 2015; keep it simple


def log(msg: str) -> None:
    print(msg, flush=True)


def load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def save_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1, sort_keys=True)
        fh.write("\n")


def fetch_day(session: requests.Session, day: datetime) -> list[dict]:
    params = dict(FEED_QUERY)
    stamp = day.strftime("%d/%m/%Y")
    params["startDate"] = stamp
    params["endDate"] = stamp
    resp = session.get(f"{FEED}/games/allscores/", params=params, timeout=25)
    resp.raise_for_status()
    return resp.json().get("games") or []


def fetch_news(session: requests.Session) -> list[dict]:
    params = {k: v for k, v in FEED_QUERY.items() if k != "sports"}
    resp = session.get(f"{FEED}/news/", params=params, timeout=25)
    resp.raise_for_status()
    return resp.json().get("news") or []


def score_of(game: dict, side: str) -> int:
    comp = game.get(side) or {}
    try:
        return int(comp.get("score") or 0)
    except (TypeError, ValueError):
        return 0


def team_of(game: dict, side: str) -> tuple[str, str]:
    comp = game.get(side) or {}
    return str(comp.get("id") or ""), str(comp.get("name") or "")


def describe(game: dict) -> str:
    home_name = team_of(game, "homeCompetitor")[1]
    away_name = team_of(game, "awayCompetitor")[1]
    return f"{home_name} {score_of(game, 'homeCompetitor')} - {score_of(game, 'awayCompetitor')} {away_name}"


class Sender:
    def __init__(self) -> None:
        raw = os.environ.get("FCM_SERVICE_ACCOUNT", "").strip()
        self.dry_run = os.environ.get("DRY_RUN") == "1"
        self.sent = 0
        self.session = None
        self.project_id = None
        if not raw:
            if not self.dry_run:
                raise SystemExit("FCM_SERVICE_ACCOUNT is not set")
            return
        info = json.loads(raw)
        self.project_id = info["project_id"]
        creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        self.session = AuthorizedSession(creds)

    def send(self, topic: str, title: str, body: str, data: dict) -> bool:
        if self.sent >= MAX_SENDS_PER_RUN:
            log(f"  cap reached ({MAX_SENDS_PER_RUN}); dropping {topic}: {title}")
            return False
        message = {
            "message": {
                "topic": topic,
                "notification": {"title": title, "body": body},
                "data": {k: str(v) for k, v in data.items()},
                "android": {
                    "priority": "high",
                    "notification": {"channel_id": "mon_alerts", "sound": "default"},
                },
            }
        }
        if self.dry_run:
            log(f"  DRY RUN -> {topic}: {title} | {body} | {data}")
            self.sent += 1
            return True
        url = f"https://fcm.googleapis.com/v1/projects/{self.project_id}/messages:send"
        resp = self.session.post(url, json=message, timeout=25)
        if resp.status_code >= 300:
            log(f"  FCM error {resp.status_code} for {topic}: {resp.text[:300]}")
            return False
        self.sent += 1
        log(f"  sent -> {topic}: {title}")
        return True


def main() -> int:
    state_path = os.environ.get("STATE_PATH", "state/push_state.json")
    config_path = os.environ.get("CONFIG_PATH", "scripts/config.json")
    config = load_json(config_path, {})
    state = load_json(state_path, {"version": 1, "games": {}, "news_seen": []})
    state.setdefault("games", {})
    state.setdefault("news_seen", [])

    broadcast_ids = {int(x) for x in config.get("broadcast_competition_ids", [])}
    keywords = [k for k in config.get("news_keywords", []) if k]
    notify_full_time = bool(config.get("notify_full_time", False))

    http = requests.Session()
    http.headers.update({"User-Agent": "mon-push-worker/1.0"})
    sender = Sender()

    now = datetime.now(CAIRO)
    games: list[dict] = []
    for offset in (0, -1):
        try:
            games.extend(fetch_day(http, now + timedelta(days=offset)))
        except Exception as exc:  # noqa: BLE001 - a feed hiccup must not kill the run
            log(f"feed error for offset {offset}: {exc}")

    log(f"{len(games)} games in the window")

    for game in games:
        gid = str(game.get("id") or "")
        if not gid:
            continue
        sg = int(game.get("statusGroup") or 0)
        home_id, home_name = team_of(game, "homeCompetitor")
        away_id, away_name = team_of(game, "awayCompetitor")
        if not home_id or not away_id:
            continue
        score = (score_of(game, "homeCompetitor"), score_of(game, "awayCompetitor"))
        prev = state["games"].get(gid)
        comp_id = int(game.get("competitionId") or 0)

        team_topics = [f"t_{home_id}", f"t_{away_id}"]
        if comp_id in broadcast_ids:
            team_topics.append("mon_all")

        if prev is None:
            # First sighting: remember it, say nothing. Otherwise the first run
            # would fire a notification for every game of the day.
            state["games"][gid] = {"sg": sg, "h": score[0], "a": score[1]}
            continue

        prev_score = (int(prev.get("h") or 0), int(prev.get("a") or 0))
        prev_sg = int(prev.get("sg") or 0)
        data = {
            "type": "",
            "gameId": gid,
            "competition": str(game.get("competitionDisplayName") or ""),
            "home": home_name,
            "away": away_name,
        }

        if prev_sg != 3 and sg == 3:
            for topic in team_topics:
                sender.send(
                    topic,
                    f"بداية الماتش: {home_name} × {away_name}",
                    str(game.get("competitionDisplayName") or "الماتش بدأ دلوقتي"),
                    {**data, "type": "kickoff"},
                )
        elif prev_sg == 3 and sg == 3 and score != prev_score:
            for topic in team_topics:
                sender.send(
                    topic,
                    "جون! ⚽",
                    describe(game),
                    {**data, "type": "goal"},
                )
        elif prev_sg == 3 and sg == 4 and notify_full_time:
            for topic in team_topics:
                sender.send(topic, "انتهت الماتش", describe(game), {**data, "type": "fulltime"})

        state["games"][gid] = {"sg": sg, "h": score[0], "a": score[1]}

    if keywords:
        try:
            news = fetch_news(http)
        except Exception as exc:  # noqa: BLE001
            log(f"news error: {exc}")
            news = []
        seen = set(state["news_seen"])
        fresh = 0
        for item in news:
            nid = str(item.get("id") or "")
            title = str(item.get("title") or "")
            if not nid or nid in seen or not title:
                continue
            seen.add(nid)
            if not any(word in title for word in keywords):
                continue
            if fresh >= 2:
                continue
            fresh += 1
            sender.send(
                "mon_news",
                "خبر مهم",
                title,
                {"type": "news", "newsId": nid, "url": str(item.get("url") or "")},
            )
        state["news_seen"] = list(seen)[-300:]

    # Keep the game map from growing forever.
    cutoff = (now - timedelta(days=3)).isoformat()
    state["updated_at"] = cutoff
    if len(state["games"]) > 400:
        state["games"] = dict(list(state["games"].items())[-400:])

    save_json(state_path, state)
    log(f"done: {sender.sent} messages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
