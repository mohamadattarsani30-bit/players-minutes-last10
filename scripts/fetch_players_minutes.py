import concurrent.futures
import datetime
import json
import os
import re
import urllib.request

LEAGUES = [
    ("eng.1", "لیگ برتر انگلیس"),
    ("esp.1", "لالیگا اسپانیا"),
    ("ita.1", "سری آ ایتالیا"),
    ("ger.1", "بوندس‌لیگا آلمان"),
    ("fra.1", "لیگ ۱ فرانسه"),
    ("uefa.champions", "لیگ قهرمانان اروپا"),
]
DAYS_BACK = 95
WINDOW = 10
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def get_json(url):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=18) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def parse_minute(val):
    if val is None:
        return None
    if isinstance(val, dict):
        val = val.get("displayValue") or val.get("value")
    m = re.search(r"(\d+)", str(val))
    if not m:
        return None
    return max(1, min(90, int(m.group(1))))


def fetch_day_events(args):
    code, lg_name, day_str = args
    url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{code}/scoreboard?dates={day_str}"
    out = []
    try:
        data = get_json(url)
        for ev in data.get("events") or []:
            comp = (ev.get("competitions") or [{}])[0]
            st = (comp.get("status") or {}).get("type") or {}
            if not st.get("completed"):
                continue
            eid = str(ev.get("id") or "")
            if not eid:
                continue
            date_raw = ev.get("date") or ""
            comps = comp.get("competitors") or []
            home = next((c for c in comps if c.get("homeAway") == "home"), {})
            away = next((c for c in comps if c.get("homeAway") == "away"), {})
            h_name = (home.get("team") or {}).get("shortDisplayName") or (home.get("team") or {}).get("displayName") or ""
            a_name = (away.get("team") or {}).get("shortDisplayName") or (away.get("team") or {}).get("displayName") or ""
            score = f"{home.get('score', '-')}-{away.get('score', '-')}"
            out.append((eid, code, lg_name, date_raw, h_name, a_name, score))
    except Exception:
        pass
    return out


def parse_summary_payload(summary, meta):
    eid, code, lg_name, date_raw, h_name, a_name, score = meta
    try:
        dt = datetime.datetime.fromisoformat(date_raw.replace("Z", "+00:00"))
    except Exception:
        return []
    date_iso = dt.strftime("%Y-%m-%d")
    ts = dt.timestamp()

    sub_in = {}
    sub_out = {}
    for ke in summary.get("keyEvents") or []:
        t_txt = ((ke.get("type") or {}).get("text") or "").lower()
        minute = parse_minute((ke.get("clock") or {}).get("displayValue"))
        if minute is None:
            continue
        parts = ke.get("participants") or []
        if "substitution" in t_txt and len(parts) >= 2:
            on_ath = (parts[0].get("athlete") or {})
            off_ath = (parts[1].get("athlete") or {})
            on_k = str(on_ath.get("id") or (on_ath.get("displayName") or "").lower()).strip()
            off_k = str(off_ath.get("id") or (off_ath.get("displayName") or "").lower()).strip()
            if on_k:
                sub_in[on_k] = minute
            if off_k:
                sub_out[off_k] = minute
        elif "red" in t_txt and parts:
            ath = (parts[0].get("athlete") or {})
            rk = str(ath.get("id") or (ath.get("displayName") or "").lower()).strip()
            if rk:
                sub_out[rk] = minute

    rows = []
    for grp in summary.get("rosters") or []:
        team_obj = grp.get("team") or {}
        t_name = (team_obj.get("shortDisplayName") or team_obj.get("displayName") or "").strip()
        opp = a_name if t_name == h_name else h_name
        for p in grp.get("roster") or []:
            starter = bool(p.get("starter"))
            s_in_raw = p.get("subbedIn")
            s_out_raw = p.get("subbedOut")
            did_sub_in = bool(s_in_raw)
            ath = p.get("athlete") or {}
            aid = str(ath.get("id") or "").strip()
            aname = (ath.get("displayName") or ath.get("shortName") or "").strip()
            if not aname:
                continue
            key = aid or aname.lower()
            in_m = parse_minute(s_in_raw) or sub_in.get(key) or sub_in.get(aname.lower())
            out_m = parse_minute(s_out_raw) or sub_out.get(key) or sub_out.get(aname.lower())
            if not starter and not did_sub_in and in_m is None:
                continue

            stats = {s.get("name"): s.get("value") for s in (p.get("stats") or []) if s.get("name")}
            stat_min = stats.get("minutes") or stats.get("minutesPlayed")
            if stat_min is not None and float(stat_min) > 0:
                mins = max(1, min(90, int(round(float(stat_min)))))
            elif starter:
                mins = out_m if out_m is not None else 90
            else:
                start_m = in_m if in_m is not None else 70
                end_m = out_m if (out_m is not None and out_m > start_m) else 90
                mins = max(1, end_m - start_m)

            pos = ((p.get("position") or {}).get("abbreviation") or "").upper() or "MF"
            rows.append({
                "pid": key, "name": aname, "team": t_name, "pos": pos,
                "eid": eid, "ts": ts, "date": date_iso, "leagueCode": code,
                "leagueName": lg_name, "opponent": opp or "-", "score": score,
                "min": mins, "starter": starter, "subOut": bool(s_out_raw or out_m is not None)
            })
    return rows


def fetch_event_summary(meta):
    eid, code = meta[0], meta[1]
    url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{code}/summary?event={eid}"
    try:
        return parse_summary_payload(get_json(url), meta)
    except Exception:
        return []


def build_dataset():
    today = datetime.datetime.utcnow().date()
    tasks = []
    for code, lg_name in LEAGUES:
        for d in range(DAYS_BACK):
            day_str = (today - datetime.timedelta(days=d)).strftime("%Y%m%d")
            tasks.append((code, lg_name, day_str))

    events_map = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        for ev_list in ex.map(fetch_day_events, tasks):
            for meta in ev_list:
                events_map[meta[0]] = meta

    player_matches = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        for rows in ex.map(fetch_event_summary, list(events_map.values())):
            for r in rows:
                pm = player_matches.setdefault(r["pid"], {})
                pm[r["eid"]] = r

    by_league = {}
    for pid, emap in player_matches.items():
        arr = sorted(emap.values(), key=lambda x: x["ts"], reverse=True)[:WINDOW]
        if not arr:
            continue
        n = len(arr)
        tot_min = sum(m["min"] for m in arr)
        starts = sum(1 for m in arr if m["starter"])
        full90 = sum(1 for m in arr if m["min"] >= 88)
        latest = arr[0]
        lg_code = latest["leagueCode"]
        rec = {
            "id": pid,
            "name": latest["name"],
            "team": latest["team"],
            "pos": latest["pos"],
            "leagueCode": lg_code,
            "leagueName": latest["leagueName"],
            "matchesCount": n,
            "totalMinutes10": tot_min,
            "avgMinutes": round(tot_min / n, 1),
            "starts10": starts,
            "startPct": round((starts / n) * 100),
            "full90Count": full90,
            "latestDate": arr[0]["date"],
            "oldestDate": arr[-1]["date"],
            "last10": [{
                "date": m["date"], "leagueCode": m["leagueCode"], "opponent": m["opponent"],
                "score": m["score"], "min": m["min"], "starter": m["starter"]
            } for m in arr],
        }
        by_league.setdefault(lg_code, []).append(rec)

    players = []
    leagues_out = []
    for code, lg_name in LEAGUES:
        lg_list = by_league.get(code, [])
        lg_list.sort(key=lambda x: (-x["totalMinutes10"], -x["starts10"], -x["full90Count"]))
        kept = lg_list[:120]
        if kept:
            leagues_out.append({"code": code, "name": lg_name, "playerCount": len(kept)})
            players.extend(kept)

    players.sort(key=lambda x: (-x["totalMinutes10"], -x["starts10"], -x["full90Count"]))
    return {
        "updatedAt": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "ESPN Public Soccer API",
        "windowSize": WINDOW,
        "playerCount": len(players),
        "leagueCount": len(leagues_out),
        "leagues": leagues_out,
        "players": players,
    }


def main():
    os.makedirs("data", exist_ok=True)
    data = build_dataset()
    with open("data/players_minutes_last10.json", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"Saved {data['playerCount']} players across {data['leagueCount']} leagues.")


if __name__ == "__main__":
    main()
