#!/usr/bin/env python3
"""
香港賽馬 AI 統一分析器 v4.2.1 — 本機自動抓取與伺服器 (方案 1)
零第三方依賴（僅使用 Python 3 標準庫），支援：
  1. 自動抓取馬會官方排位表（racing.hkjc.com 中文排位表）
  2. 自動抓取馬會官方實時獨贏／位置賠率（info.cld.hkjc.com GraphQL）
  3. 兩階段自動比對（階段一 20:30 鎖定早盤基準 → 階段二 11:45 計算隔夜落飛）
  4. 本機 Web 伺服器（http://127.0.0.1:8787），讓前端介面「🔄 一鍵自動抓取」

用法：
  啟動分析器伺服器：   python3 hkjc_server.py
  階段一抓取並鎖早盤： python3 hkjc_server.py --fetch --stage 1
  階段二抓取最新賠率： python3 hkjc_server.py --fetch --stage 2
  指定日期與場地：     python3 hkjc_server.py --fetch --date 2026-12-06 --venue ST
"""

import argparse
import concurrent.futures
import datetime
import gzip
import html as html_lib
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
HTML_FILE = BASE_DIR / "hkjc_ai_analyzer_v4_2_1.html"

RACECARD_BASE = "https://racing.hkjc.com/racing/information/Chinese/Racing/RaceCard.aspx"
RACECARD_ZH_ENTRY = "https://racing.hkjc.com/zh-hk/local/information/racecard"
LOCALRESULTS_BASE = "https://racing.hkjc.com/racing/information/Chinese/Racing/LocalResults.aspx"
LOCALRESULTS_ZH_BASE = "https://racing.hkjc.com/zh-hk/local/information/localresults"
SECTIONAL_ZH_BASE = "https://racing.hkjc.com/zh-hk/local/information/displaysectionaltime"
GQL_ENDPOINT = "https://info.cld.hkjc.com/graphql/base/"

WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-HK,zh-TW;q=0.9,zh;q=0.8,en;q=0.7",
}

GQL_HEADERS = {
    **WEB_HEADERS,
    "Content-Type": "application/json",
    "Origin": "https://bet.hkjc.com",
    "Referer": "https://bet.hkjc.com/",
    "Accept-Encoding": "gzip",
}

# Verified whitelisted HKJC GraphQL query for WIN / PLA live odds
HORSE_ODDS_QUERY = """
query racing($date: String, $venueCode: String, $oddsTypes: [OddsType], $raceNo: Int) {
  raceMeetings(date: $date, venueCode: $venueCode) {
    pmPools(oddsTypes: $oddsTypes, raceNo: $raceNo) {
      id
      status
      sellStatus
      oddsType
      lastUpdateTime
      guarantee
      minTicketCost
      name_en
      name_ch
      leg {
        number
        races
      }
      cWinSelections {
        composite
        name_ch
        name_en
        starters
      }
      oddsNodes {
        combString
        oddsValue
        hotFavourite
        oddsDropValue
        bankerOdds {
          combString
          oddsValue
        }
      }
    }
  }
}"""


import time


def http_get_text(url: str, timeout: int = 25, retries: int = 3) -> str:
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=WEB_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", errors="ignore")
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def gql_fetch_odds(date_iso: str, venue_code: str, race_no: int, retries: int = 3) -> dict:
    """Fetch live WIN and PLA odds for a single race via HKJC GraphQL."""
    payload = json.dumps(
        {
            "operationName": "racing",
            "query": HORSE_ODDS_QUERY,
            "variables": {
                "date": date_iso,
                "venueCode": venue_code,
                "oddsTypes": ["WIN", "PLA"],
                "raceNo": int(race_no),
            },
        }
    ).encode("utf-8")
    body = {}
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(GQL_ENDPOINT, data=payload, headers=GQL_HEADERS)
            with urllib.request.urlopen(req, timeout=25) as resp:
                raw = resp.read()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                body = json.loads(raw.decode("utf-8"))
                last_err = None
                break
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    if last_err:
        raise last_err

    result = {
        "win": {},
        "pla": {},
        "scratched": set(),
        "hotFavourite": set(),
        "oddsDrop": {},
        "sellStatus": "UNKNOWN",
        "lastUpdateTime": "",
    }
    meetings = (body.get("data") or {}).get("raceMeetings") or []
    if not meetings:
        return result

    pools = meetings[0].get("pmPools") or []
    for pool in pools:
        otype = pool.get("oddsType")
        if pool.get("sellStatus"):
            result["sellStatus"] = pool.get("sellStatus")
        if pool.get("lastUpdateTime"):
            result["lastUpdateTime"] = pool.get("lastUpdateTime")
        for node in pool.get("oddsNodes") or []:
            comb = str(node.get("combString") or "").strip()
            if not comb.isdigit():
                continue
            hno = int(comb)
            val_str = str(node.get("oddsValue") or "").strip().upper()
            if val_str in ("SCR", "---", "N/A", "R"):
                if otype == "WIN":
                    result["scratched"].add(hno)
                continue
            try:
                val = float(val_str)
            except ValueError:
                val = None
            if otype == "WIN" and val and val > 1.0:
                result["win"][hno] = val
                if node.get("hotFavourite"):
                    result["hotFavourite"].add(hno)
                if node.get("oddsDropValue") is not None:
                    result["oddsDrop"][hno] = node.get("oddsDropValue")
            elif otype == "PLA" and val and val > 1.0:
                result["pla"][hno] = val
    return result


def strip_tags(s: str) -> str:
    txt = re.sub(r"<[^>]+>", "", s)
    txt = html_lib.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def normalize_date_input(date_opt: str) -> str:
    """Normalize any user/iOS date string (e.g. 2026–12–02 with en-dash, 2026/12/2, 20261202) to YYYY/MM/DD."""
    if not date_opt:
        return ""
    s = str(date_opt).strip()
    digits = re.findall(r"\d+", s)
    if len(digits) == 1 and len(digits[0]) == 8:
        y, m, d = int(digits[0][:4]), int(digits[0][4:6]), int(digits[0][6:8])
        return f"{y:04d}/{m:02d}/{d:02d}"
    if len(digits) >= 3:
        a, b, c = int(digits[0]), int(digits[1]), int(digits[2])
        if a >= 1900:
            return f"{a:04d}/{b:02d}/{c:02d}"
        if c >= 1900:
            # DD/MM/YYYY
            return f"{c:04d}/{b:02d}/{a:02d}"
    raise ValueError(f"日期格式無效：{date_opt!r}（請用 YYYY-MM-DD 或 YYYY/MM/DD）")


def discover_active_meeting(date_opt: str = None, venue_opt: str = None) -> tuple:
    """
    Discover active local HK meeting date (YYYY/MM/DD), venue (ST/HV), and race numbers
    from HKJC's official Chinese RaceCard entry page.
    """
    norm_date = normalize_date_input(date_opt) if date_opt else None
    if norm_date:
        date_slash = norm_date
        venue = (venue_opt or "ST").upper()
        entry_url = f"{RACECARD_BASE}?RaceDate={date_slash}&Racecourse={venue}&RaceNo=1"
    else:
        entry_url = RACECARD_ZH_ENTRY

    page = http_get_text(entry_url)
    # Match local races (ST or HV), excluding simulcast S1/S2
    matches = re.findall(
        r"racedate=(\d{4}/\d{2}/\d{2})&(?:amp;)?Racecourse=(ST|HV)&(?:amp;)?RaceNo=(\d+)",
        page,
        re.IGNORECASE,
    )
    if not matches and norm_date and venue_opt:
        # Fallback: scan RaceNo links on specified page
        rnos = sorted(
            set(int(x) for x in re.findall(r"RaceNo=(\d+)", page, re.IGNORECASE))
        )
        return norm_date, venue_opt.upper(), rnos or [1]

    if not matches:
        # Try parsing date & venue directly from page header
        dm = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日.*?(沙田|跑馬地)", page, re.S)
        if dm:
            y, m, d, v_zh = dm.groups()
            date_slash = f"{y}/{int(m):02d}/{int(d):02d}"
            venue = "ST" if "沙田" in v_zh else "HV"
            rnos = sorted(
                set(int(x) for x in re.findall(r"RaceNo=(\d+)", page, re.IGNORECASE))
            )
            return date_slash, venue, rnos or [1]
        raise RuntimeError("無法由馬會排位表偵測到即將舉行的本地賽事（可能尚未公佈排位）。")

    # Group by (date, venue) and pick the target or first local meeting
    grouped = {}
    for dt, vn, rn in matches:
        key = (dt, vn.upper())
        grouped.setdefault(key, set()).add(int(rn))

    chosen_key = None
    if norm_date:
        for k in grouped:
            if k[0] == norm_date and (not venue_opt or k[1] == venue_opt.upper()):
                chosen_key = k
                break
    if not chosen_key:
        chosen_key = sorted(grouped.keys())[0]

    return chosen_key[0], chosen_key[1], sorted(grouped[chosen_key])


def parse_class_info(header_text: str) -> tuple:
    mapping = [
        ("第五班", 5, "五班"),
        ("第四班", 4, "四班"),
        ("第三班", 3, "三班"),
        ("第二班", 2, "二班"),
        ("第一班", 1, "一班"),
        ("一級賽", 1, "一級賽"),
        ("二級賽", 1, "二級賽"),
        ("三級賽", 1, "三級賽"),
        ("四歲", 1, "四歲經典"),
        ("新馬賽", 4, "新馬賽"),
    ]
    for kw, num, label in mapping:
        if kw in header_text:
            return num, label
    return 4, "四班"


def estimate_run_style(form: str, draw: int, distance: int) -> str:
    """Estimate running style when sectional/early-speed feed is not provided."""
    # Conservative neutral default; does NOT penalize outer draws
    if distance <= 1000 and draw <= 4:
        return "前置"
    if draw >= 9:
        return "後上"
    return "居中"


def load_horse_styles() -> dict:
    """Load persistent real horse running styles learned from HKJC LocalResults 沿途走位."""
    p = DATA_DIR / "horse_styles.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _merge_meeting_into_styles(styles: dict, meeting: dict) -> int:
    """Merge a completed meeting's running positions & sectional times into an in-memory styles dict."""
    updated = 0
    mdate = str(meeting.get("date") or "").strip()
    mdate_slash = mdate.replace("-", "/")
    venue_code = str(meeting.get("venueCode") or ("HV" if "跑馬地" in str(meeting.get("venue") or "") else "ST"))

    for r in meeting.get("races") or []:
        rno = int(r.get("raceNo") or 0)
        res_url = (
            f"{LOCALRESULTS_ZH_BASE}?racedate={mdate_slash}&Racecourse={venue_code}&RaceNo={rno}"
            if mdate_slash and rno
            else ""
        )
        for h in r.get("horses") or []:
            name = str(h.get("name") or "").strip()
            act = h.get("actualRunStyle")
            rpos = str(h.get("runningPos") or "").strip()
            if not name or not act or not rpos:
                continue
            entry = styles.get(name) or {"style": act, "history": []}
            hist = [x for x in entry.get("history", []) if x.get("date") != mdate]
            rec = {
                "date": mdate,
                "venue": venue_code,
                "raceNo": rno,
                "style": act,
                "pos": rpos,
                "finishPos": h.get("finishPos"),
                "surface": r.get("surface", ""),
                "course": r.get("course", ""),
                "going": r.get("going", ""),
                "dist": r.get("distance", 0),
                "odds": h.get("officialWinOdds") or h.get("winOdds"),
            }
            if h.get("last400") is not None:
                rec["last400"] = h["last400"]
            if h.get("last200") is not None:
                rec["last200"] = h["last200"]
            if h.get("closeRank") is not None:
                rec["closeRank"] = h["closeRank"]
            if h.get("posGain") is not None:
                rec["posGain"] = h["posGain"]
            if res_url:
                rec["resultUrl"] = res_url

            hist.append(rec)
            # Sort strictly newest-first by ISO date string
            hist.sort(key=lambda x: str(x.get("date") or ""), reverse=True)
            hist = hist[:6]

            # Recency-weighted dominant running style + wet-track proven record
            counts = {}
            wet_starts = 0
            wet_top3 = 0
            for idx, item in enumerate(hist):
                st = item["style"]
                w = 1.4 if idx == 0 else (1.0 if idx == 1 else 0.7)
                counts[st] = counts.get(st, 0.0) + w
                g_txt = str(item.get("going") or "")
                if any(k in g_txt for k in ("黏", "軟", "濕", "爛", "重", "淋")):
                    wet_starts += 1
                    if item.get("finishPos") in (1, 2, 3):
                        wet_top3 += 1
            best_style = max(counts.items(), key=lambda kv: kv[1])[0]
            latest = hist[0]
            styles[name] = {
                "style": best_style,
                "runs": len(hist),
                "lastPos": latest.get("pos", rpos),
                "lastDate": latest.get("date", mdate),
                "lastVenue": latest.get("venue", venue_code),
                "lastRaceNo": latest.get("raceNo", rno),
                "lastFinishPos": latest.get("finishPos"),
                "last400": latest.get("last400"),
                "last200": latest.get("last200"),
                "lastCloseRank": latest.get("closeRank"),
                "lastPosGain": latest.get("posGain"),
                "wetProven": wet_top3 > 0,
                "wetRecord": f"{wet_top3}/{wet_starts}" if wet_starts > 0 else "",
                "resultUrl": latest.get("resultUrl", res_url),
                "history": hist,
            }
            updated += 1
    return updated


def update_horse_styles(meeting: dict) -> int:
    """Update data/horse_styles.json from a completed meeting's official running positions & sectionals."""
    styles = load_horse_styles()
    updated = _merge_meeting_into_styles(styles, meeting)
    if updated > 0:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / "horse_styles.json").write_text(
            json.dumps(styles, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return updated


def compute_initial_tips_index(
    form: str,
    rating: int,
    rating_delta: int,
    weight: int,
    age: int,
    win_odds: float = None,
    all_win_odds: list = None,
    hot_fav: bool = False,
) -> float:
    """
    Compute an independent 0-100 paper-form Tips Index purely from official HKJC
    6-run form, rating momentum, weight, and age — strictly decoupled from winOdds
    so Layer-1 static divergence (tipsRank vs oddsRank) stays genuinely independent.
    """
    score = 54.0
    # 1. Recent 6 runs form trend (HKJC 6次近績 is left->right chronological; rightmost is latest)
    runs = [int(x) for x in re.findall(r"\d+", form or "") if 1 <= int(x) <= 14]
    if runs:
        recent = list(reversed(runs))[:4]
        weights = [1.15, 0.70, 0.40, 0.20]
        for pos, w in zip(recent, weights):
            if pos == 1:
                score += 13.0 * w
            elif pos == 2:
                score += 9.5 * w
            elif pos == 3:
                score += 6.5 * w
            elif pos == 4:
                score += 3.5 * w
            elif pos <= 6:
                score += 0.8 * w
            else:
                score -= 2.2 * w
    # 2. Rating momentum (official handicapper trend)
    if rating_delta > 0:
        score += min(7.0, rating_delta * 1.0)
    elif rating_delta < 0:
        score -= min(4.5, abs(rating_delta) * 0.45)
    # 3. Progressive age & light-weight signal
    if age and age <= 4:
        score += 3.5
    if weight and weight <= 120:
        score += 2.0
    return round(max(30.0, min(98.0, score)), 1)


def parse_single_race(date_slash: str, venue: str, race_no: int) -> dict:
    url = f"{RACECARD_BASE}?RaceDate={date_slash}&Racecourse={venue}&RaceNo={race_no}"
    page = http_get_text(url)

    # Extract race header block
    hm = re.search(rf"第\s*{race_no}\s*場[\s\S]{{0,800}}", page)
    header_raw = strip_tags(hm.group(0)) if hm else ""

    # Race Name (no space between race name and year after stripping <br>)
    nm = re.search(rf"第\s*{race_no}\s*場\s*[-–—]\s*(.+?)(?:\s*\d{{4}}年|$)", header_raw)
    race_name = nm.group(1).strip() if nm else f"第 {race_no} 場"

    # Post time
    tm = re.search(r"(\d{1,2}:\d{2})", header_raw)
    post_time = tm.group(1) if tm else ""

    # Distance
    dm = re.search(r"(\d{4})\s*米", header_raw)
    distance = int(dm.group(1)) if dm else 1200

    # Surface & Course
    if "全天候" in header_raw or "泥地" in header_raw:
        surface = "泥地"
        course = "全天候"
    else:
        surface = "草地"
        cm = re.search(r'["「]([A-C](?:\+\d)?)["」]\s*賽道', header_raw)
        course = cm.group(1) if cm else "草地"

    race_class, class_label = parse_class_info(header_raw)

    # Find starter table containing 馬匹編號 & 馬名
    tables = re.findall(r"<table[^>]*>[\s\S]*?</table>", page, re.IGNORECASE)
    starter_rows = []
    headers = []
    for tbl in tables:
        if "馬匹編號" in tbl and "練馬師" in tbl:
            rows = re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", tbl, re.IGNORECASE)
            for r in rows:
                cells = [
                    strip_tags(c)
                    for c in re.findall(r"<t[hd][^>]*>([\s\S]*?)</t[hd]>", r, re.IGNORECASE)
                ]
                if not cells:
                    continue
                if "馬匹編號" in cells and "馬名" in cells:
                    headers = cells
                elif headers and len(cells) >= 10 and cells[0].isdigit():
                    starter_rows.append(cells)
            if starter_rows:
                break

    col_idx = {name: i for i, name in enumerate(headers)}

    def cell(row, col_name, default=""):
        idx = col_idx.get(col_name)
        if idx is not None and idx < len(row):
            return row[idx]
        return default

    horses = []
    for row in starter_rows:
        no = int(cell(row, "馬匹編號", "0") or 0)
        if no <= 0:
            continue
        name = cell(row, "馬名", f"{no}號馬")
        draw_str = cell(row, "檔位", "")
        # Skip scratched / reserve horses without a valid draw
        if not draw_str.isdigit():
            continue
        draw = int(draw_str)
        wt_str = re.sub(r"[^\d]", "", cell(row, "負磅", "125"))
        weight = int(wt_str) if wt_str else 125
        jockey = cell(row, "騎師", "-")
        trainer = cell(row, "練馬師", "-")
        form_raw = cell(row, "6次近績", "-")
        # Reverse HKJC 6次近績 so leftmost is most recent (matching v4.2.1 form display)
        form_parts = [p for p in form_raw.split("/") if p.strip()]
        form_recent_first = "-".join(reversed(form_parts)) if form_parts else "-"
        age_str = re.sub(r"[^\d]", "", cell(row, "馬齡", "5"))
        age = int(age_str) if age_str else 5
        rating_str = re.sub(r"[^\d]", "", cell(row, "評分", "0"))
        rating = int(rating_str) if rating_str else 0
        rdelta_str = cell(row, "評分+/-", "0").replace("+", "")
        try:
            rating_delta = int(rdelta_str)
        except ValueError:
            rating_delta = 0

        horses.append(
            {
                "no": no,
                "name": name,
                "draw": draw,
                "weight": weight,
                "jockey": jockey,
                "trainer": trainer,
                "age": age,
                "starts": max(len(form_parts), 6 if age >= 5 else 4),
                "form": form_recent_first,
                "rawForm": form_raw,
                "rating": rating,
                "ratingDelta": rating_delta,
                "runStyle": estimate_run_style(form_raw, draw, distance),
                "winOdds": 10.0,
                "placeOdds": None,
                "tipsIndex": 60.0,
            }
        )

    return {
        "raceNo": race_no,
        "name": race_name,
        "postTime": post_time,
        "raceClass": race_class,
        "classLabel": class_label,
        "distance": distance,
        "surface": surface,
        "course": course,
        "horses": horses,
    }


def load_baseline_map(meeting_id: str) -> dict:
    p = DATA_DIR / f"baseline_{meeting_id}.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_baseline_map(meeting_id: str, odds_map: dict, meta: dict = None) -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    p = DATA_DIR / f"baseline_{meeting_id}.json"
    payload = {
        "meetingId": meeting_id,
        "savedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "odds": odds_map,
        **(meta or {}),
    }
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def fetch_full_meeting(
    date_opt: str = None,
    venue_opt: str = None,
    stage: int = 0,
    lock_baseline: bool = False,
) -> dict:
    """Fetch complete local HKJC racecard + live WIN/PLA odds and output v4.2.1 JSON."""
    date_slash, venue, race_nos = discover_active_meeting(date_opt, venue_opt)
    date_iso = date_slash.replace("/", "-")
    meeting_id = f"{venue}_{date_iso.replace('-', '')}"
    venue_zh = "沙田日賽 (ST)" if venue == "ST" else "跑馬地夜賽 (HV)"

    # Fetch RaceCard pages concurrently (polite 4 workers)
    races = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = {
            pool.submit(parse_single_race, date_slash, venue, rno): rno
            for rno in race_nos
        }
        for fut in concurrent.futures.as_completed(futs):
            races.append(fut.result())
    races.sort(key=lambda r: r["raceNo"])

    # Fetch GraphQL WIN/PLA odds concurrently
    odds_by_race = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = {
            pool.submit(gql_fetch_odds, date_iso, venue, r["raceNo"]): r["raceNo"]
            for r in races
        }
        for fut in concurrent.futures.as_completed(futs):
            rno = futs[fut]
            try:
                odds_by_race[rno] = fut.result()
            except Exception:
                odds_by_race[rno] = {"win": {}, "pla": {}, "hotFavourite": set(), "sellStatus": "ERROR"}

    saved_baseline = load_baseline_map(meeting_id).get("odds", {})
    horse_styles = load_horse_styles()
    odds_open_races = 0
    latest_update = ""
    surfaces = set()
    courses = set()
    baseline_to_save = {}

    for r in races:
        surfaces.add(r["surface"])
        if r["course"]:
            courses.add(r["course"])
        odata = odds_by_race.get(r["raceNo"], {})
        win_map = odata.get("win", {})
        pla_map = odata.get("pla", {})
        scr_set = odata.get("scratched", set())
        hot_set = odata.get("hotFavourite", set())
        pool_is_open = len(win_map) >= 4
        if win_map:
            odds_open_races += 1
        if odata.get("lastUpdateTime"):
            latest_update = odata["lastUpdateTime"]

        all_win = list(win_map.values())
        active_horses = []
        scratched_horses = []
        for h in r["horses"]:
            hno = h["no"]
            w_odds = win_map.get(hno)
            p_odds = pla_map.get(hno)

            # Auto-filter late scratchings (SCR or absent from open WIN pool)
            if (hno in scr_set) or (pool_is_open and w_odds is None):
                h["scratched"] = True
                h.pop("rawForm", None)
                scratched_horses.append({"no": hno, "name": h["name"]})
                continue

            # Apply real historical running style & sectional profile from horse_styles.json if available
            st_info = horse_styles.get(str(h.get("name") or "").strip())
            if st_info and st_info.get("style"):
                h["runStyle"] = st_info["style"]
                h["styleSource"] = "official"
                h["styleRuns"] = int(st_info.get("runs") or len(st_info.get("history") or []) or 1)
                if st_info.get("last400") is not None:
                    h["lastClose400"] = st_info["last400"]
                if st_info.get("last200") is not None:
                    h["lastClose200"] = st_info["last200"]
                if st_info.get("lastCloseRank") is not None:
                    h["lastCloseRank"] = st_info["lastCloseRank"]
                if st_info.get("lastPosGain") is not None:
                    h["lastPosGain"] = st_info["lastPosGain"]
                if st_info.get("lastFinishPos") is not None:
                    h["lastFinishPos"] = st_info["lastFinishPos"]
                if st_info.get("lastDate"):
                    h["lastRaceDate"] = st_info["lastDate"]
                if st_info.get("resultUrl"):
                    h["lastRaceUrl"] = st_info["resultUrl"]
                if st_info.get("wetProven"):
                    h["wetProven"] = True
                if st_info.get("wetRecord"):
                    h["wetRecord"] = st_info["wetRecord"]
            else:
                h["styleSource"] = "estimated"

            if w_odds:
                h["winOdds"] = w_odds
                baseline_to_save[f"R{r['raceNo']}_H{hno}"] = w_odds
            if p_odds:
                h["placeOdds"] = p_odds
            else:
                h.pop("placeOdds", None)

            # Attach saved earlyOdds baseline if available
            bkey = f"R{r['raceNo']}_H{hno}"
            if bkey in saved_baseline and w_odds:
                h["earlyOdds"] = saved_baseline[bkey]

            h["tipsIndex"] = compute_initial_tips_index(
                form=h.get("rawForm", ""),
                rating=h.get("rating", 0),
                rating_delta=h.get("ratingDelta", 0),
                weight=h.get("weight", 125),
                age=h.get("age", 5),
                win_odds=w_odds,
                all_win_odds=all_win,
                hot_fav=(hno in hot_set),
            )
            h.pop("rawForm", None)
            active_horses.append(h)

        r["horses"] = active_horses
        if scratched_horses:
            r["scratchedHorses"] = scratched_horses
        # Compute race Pace Map summary from real/estimated running styles
        n_lead = sum(1 for hh in active_horses if hh.get("runStyle") == "前領")
        n_pace = sum(1 for hh in active_horses if hh.get("runStyle") == "前置")
        n_closer = sum(1 for hh in active_horses if hh.get("runStyle") == "後上")
        n_official = sum(1 for hh in active_horses if hh.get("styleSource") == "official")
        if n_lead <= 1 and (n_lead + n_pace) <= 3:
            pace_label = "單箭頭偏慢（利前領／前置）"
            pace_code = "slow"
        elif n_lead >= 3 or (n_lead + n_pace) >= 6:
            pace_label = "多馬搶放偏快（利後上追馬）"
            pace_code = "fast"
        else:
            pace_label = "步速預計正常"
            pace_code = "normal"
        r["paceSummary"] = {
            "code": pace_code,
            "label": pace_label,
            "leaders": n_lead,
            "onPace": n_pace,
            "closers": n_closer,
            "officialCount": n_official,
        }

    if ((stage == 1 or lock_baseline or not saved_baseline) and baseline_to_save):
        save_baseline_map(meeting_id, baseline_to_save, {"stage": stage or 1})

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    if odds_open_races == 0:
        stage_label = f"官方排位已抓取（{now_str} · 馬會彩池尚未開售，開盤後按一鍵更新賠率）"
    elif stage == 1:
        stage_label = f"階段一 · 官方早盤基準已抓取並鎖定（{now_str}）"
    elif saved_baseline:
        stage_label = f"階段二 · 官方實時賠率已更新並對比早盤基準（{now_str}）"
    else:
        stage_label = f"官方排位與實時賠率已抓取（{now_str}）"

    track_desc = (
        f"泥草混合（全天候泥地 / 草地 {'/'.join(sorted(c for c in courses if c != '全天候')) or '草地'}）"
        if len(surfaces) > 1
        else f"{next(iter(surfaces), '草地')}（{'/'.join(sorted(courses)) or '-'}）"
    )

    weather_hint = fetch_hko_weather(venue)

    meeting = {
        "meetingId": meeting_id,
        "date": date_iso,
        "venue": venue_zh,
        "venueCode": venue,
        "track": track_desc,
        "stageLabel": stage_label,
        "oddsOpenRaces": odds_open_races,
        "totalRaces": len(races),
        "fetchedAt": now_str,
        "hkjcLastUpdate": latest_update,
        "hasBaseline": bool(saved_baseline) or (stage == 1 and bool(baseline_to_save)),
        "weatherHint": weather_hint,
        "races": races,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "latest.json").write_text(
        json.dumps(meeting, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (DATA_DIR / f"{meeting_id}.json").write_text(
        json.dumps(meeting, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return meeting


def fetch_hko_weather(venue: str = "ST") -> dict:
    """Fail-safe fetch of Hong Kong Observatory live district rainfall (沙田 / 灣仔)."""
    district = "沙田" if str(venue or "").upper() == "ST" else "灣仔"
    url = "https://data.weather.gov.hk/weatherAPI/opendata/weather.php?dataType=rhrread&lang=tc"
    try:
        raw = http_get_text(url, timeout=8, retries=1)
        data = json.loads(raw)
        rain_mm = 0.0
        for item in (data.get("rainfall") or {}).get("data") or []:
            if item.get("place") == district:
                rain_mm = float(item.get("max") or 0)
                break
        temp_c = None
        for item in (data.get("temperature") or {}).get("data") or []:
            if item.get("place") in (district, "沙田", "跑馬地", "香港天文台"):
                temp_c = item.get("value")
                if item.get("place") in (district, "跑馬地"):
                    break
        warnings = data.get("warningMessage") or []
        if isinstance(warnings, str):
            warnings = [warnings] if warnings else []
        return {
            "district": district,
            "rainfallMm": rain_mm,
            "tempC": temp_c,
            "warnings": warnings[:2],
            "updatedAt": data.get("updateTime", ""),
        }
    except Exception:
        return None


# =============================================================================
# POST-RACE OFFICIAL RESULTS SCRAPER (LocalResults.aspx) & BACKTEST ENGINE
# =============================================================================
def _parse_float(s: str):
    cleaned = re.sub(r"[^0-9.]", "", str(s or ""))
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def classify_actual_run_style(running_pos: str, field_size: int = 12) -> str:
    """Classify true running style from HKJC 沿途走位 (e.g. '9 8 1' -> 後上, '2 1 7' -> 前領)."""
    calls = [int(x) for x in re.findall(r"\d+", str(running_pos or ""))]
    if len(calls) < 2:
        return "居中"
    early = calls[0]
    if early <= 2:
        return "前領"
    if early <= 4:
        return "前置"
    if early >= max(7, int(field_size * 0.6)):
        return "後上"
    return "居中"


def discover_result_meeting(date_opt: str = None, venue_opt: str = None) -> tuple:
    """Resolve target completed meeting date (YYYY/MM/DD), venue (ST/HV), and race numbers."""
    if not date_opt:
        latest_path = DATA_DIR / "latest.json"
        if latest_path.exists():
            try:
                latest = json.loads(latest_path.read_text(encoding="utf-8"))
                if latest.get("date") and latest.get("venueCode"):
                    date_opt = latest["date"]
                    venue_opt = venue_opt or latest["venueCode"]
            except Exception:
                pass

    norm_date = normalize_date_input(date_opt) if date_opt else None
    if norm_date:
        date_slash = norm_date
        venue = (venue_opt or "ST").upper()
        url = f"{LOCALRESULTS_BASE}?RaceDate={date_slash}&Racecourse={venue}&RaceNo=1"
    else:
        url = LOCALRESULTS_BASE

    page = http_get_text(url)
    page_text = strip_tags(page)
    # Strictly verify actual page date (HKJC LocalResults renders "賽事日期: 02/12/2026 &nbsp;&nbsp; 跑馬地")
    dm = re.search(r"賽事日期\s*[:：]\s*(\d{2})/(\d{2})/(\d{4})\s*(沙田|跑馬地)", page_text)
    if not dm:
        raise RuntimeError("無法由馬會官方賽果頁解析實際完賽日期。")
    dd, mm, yyyy, v_zh = dm.groups()
    actual_date = f"{yyyy}/{mm}/{dd}"
    actual_venue = "ST" if "沙田" in v_zh else "HV"
    if norm_date and actual_date != norm_date:
        raise RuntimeError(
            f"馬會尚未公佈 {norm_date} 的官方賽果（目前最新賽果頁為 {actual_date} {v_zh}）。"
        )
    if venue_opt and actual_venue != venue_opt.upper():
        raise RuntimeError(
            f"場地不符：請求 {venue_opt.upper()}，但賽果頁為 {actual_venue}（{v_zh}）。"
        )
    date_slash = actual_date
    venue = actual_venue

    rnos = sorted(
        set(
            int(x)
            for x in re.findall(
                rf"RaceDate={re.escape(date_slash)}&(?:amp;)?Racecourse={venue}&(?:amp;)?RaceNo=(\d+)",
                page,
                re.IGNORECASE,
            )
        )
    )
    if not rnos:
        rnos = sorted(set(int(x) for x in re.findall(r"RaceNo=(\d+)", page, re.IGNORECASE)))
    if 1 not in rnos:
        rnos = sorted(set([1] + rnos))
    return date_slash, venue, rnos


def parse_race_result(date_slash: str, venue: str, race_no: int) -> dict:
    """Scrape official finishing order, running positions, and HKJC dividends for one race."""
    url = f"{LOCALRESULTS_BASE}?RaceDate={date_slash}&Racecourse={venue}&RaceNo={race_no}"
    page = http_get_text(url)

    # Extract race metadata (class, distance, surface, course, going)
    race_meta_text = ""
    hm = re.search(rf"第\s*{race_no}\s*場[\s\S]{{0,900}}", page)
    if hm:
        race_meta_text = strip_tags(hm.group(0))

    race_class, class_label = parse_class_info(race_meta_text)
    dm = re.search(r"(\d{4})\s*米", race_meta_text)
    distance = int(dm.group(1)) if dm else 1200
    if "全天候" in race_meta_text or "泥地" in race_meta_text:
        surface, course = "泥地", "全天候"
    else:
        surface = "草地"
        cm = re.search(r'["「]([A-C](?:\+\d)?)["」]\s*賽道', race_meta_text)
        course = cm.group(1) if cm else "草地"
    gm = re.search(r"場地狀況\s*[:：]?\s*([^\s]+)", race_meta_text)
    going = gm.group(1) if gm else ""

    tables = re.findall(r"<table[^>]*>[\s\S]*?</table>", page, re.IGNORECASE)
    runners = []
    dividends = {"win": {}, "place": {}, "qin": None, "sixUp": None}

    for tbl in tables:
        if "沿途" in tbl and "名次" in tbl and "馬號" in tbl:
            rows = re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", tbl, re.IGNORECASE)
            for r in rows:
                cells = [
                    strip_tags(c)
                    for c in re.findall(r"<t[hd][^>]*>([\s\S]*?)</t[hd]>", r, re.IGNORECASE)
                ]
                if len(cells) < 10 or cells[0] == "名次":
                    continue
                pos_m = re.match(r"^(\d+)", cells[0])
                no_m = re.match(r"^(\d+)", cells[1])
                if not no_m:
                    continue
                hno = int(no_m.group(1))
                finish_pos = int(pos_m.group(1)) if pos_m else None
                name_clean = re.sub(r"\s*\([A-Z]\d+\)\s*$", "", cells[2]).strip()
                jockey = cells[3]
                trainer = cells[4]
                actual_wt = int(re.sub(r"[^\d]", "", cells[5]) or 125)
                draw_str = re.sub(r"[^\d]", "", cells[7])
                draw = int(draw_str) if draw_str else 0
                running_pos = cells[9] if len(cells) > 9 else ""
                finish_time = cells[10] if len(cells) > 10 else ""
                sp_odds = _parse_float(cells[11]) if len(cells) > 11 else None
                runners.append(
                    {
                        "no": hno,
                        "name": name_clean,
                        "finishPos": finish_pos,
                        "jockey": jockey,
                        "trainer": trainer,
                        "weight": actual_wt,
                        "draw": draw,
                        "runningPos": running_pos,
                        "actualRunStyle": classify_actual_run_style(running_pos),
                        "finishTime": finish_time,
                        "officialWinOdds": sp_odds,
                    }
                )
        elif "派彩" in tbl and "獨贏" in tbl:
            rows = re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", tbl, re.IGNORECASE)
            current_pool = ""
            for r in rows:
                cells = [
                    strip_tags(c)
                    for c in re.findall(r"<t[hd][^>]*>([\s\S]*?)</t[hd]>", r, re.IGNORECASE)
                ]
                if not cells or cells[0] in ("派彩", "彩池"):
                    continue
                if len(cells) >= 3:
                    current_pool = cells[0]
                    comb, div_val = cells[1], _parse_float(cells[2])
                elif len(cells) == 2:
                    comb, div_val = cells[0], _parse_float(cells[1])
                else:
                    continue

                if not div_val:
                    continue
                if current_pool == "獨贏" and comb.isdigit():
                    dividends["win"][int(comb)] = div_val
                elif current_pool == "位置" and comb.isdigit():
                    dividends["place"][int(comb)] = div_val
                elif current_pool == "連贏":
                    dividends["qin"] = {"comb": comb, "dividend": div_val}
                elif "六環彩" in current_pool:
                    dividends["sixUp"] = {"comb": comb, "dividend": div_val}

    # Re-classify running style using exact field size & optionally attach HKJC official sectional times
    fsize = len(runners) or 12
    sec_map = parse_sectional_times(date_slash, race_no)
    for rn in runners:
        rn["actualRunStyle"] = classify_actual_run_style(rn["runningPos"], fsize)
        s = sec_map.get(rn["no"])
        if s:
            if s.get("last400") is not None:
                rn["last400"] = s["last400"]
            if s.get("last200") is not None:
                rn["last200"] = s["last200"]
            if s.get("closeRank") is not None:
                rn["closeRank"] = s["closeRank"]
            if s.get("posGain") is not None:
                rn["posGain"] = s["posGain"]

    return {
        "raceNo": race_no,
        "raceClass": race_class,
        "classLabel": class_label,
        "distance": distance,
        "surface": surface,
        "course": course,
        "going": going,
        "runners": runners,
        "dividends": dividends,
    }


def parse_sectional_times(date_slash: str, race_no: int) -> dict:
    """
    Scrape HKJC official displaysectionaltime page for one race and compute
    each horse's final 400m time (last400), final 200m split (last200),
    race-relative closing rank (closeRank: 1 = fastest final 400m), and
    final-stage position gain (posGain).
    """
    parts = date_slash.split("/")
    if len(parts) != 3:
        return {}
    ddmmyyyy = f"{parts[2]}/{parts[1]}/{parts[0]}"
    url = f"{SECTIONAL_ZH_BASE}?racedate={ddmmyyyy}&RaceNo={race_no}"
    try:
        page = http_get_text(url, timeout=18, retries=2)
    except Exception:
        return {}

    target_tbl = None
    for m in re.finditer(r"<table[^>]*>([\s\S]*?)</table>", page, re.IGNORECASE):
        if "沿途走位及頭馬距離" in m.group(1) or "過終點" in m.group(1):
            target_tbl = m.group(1)
            break
    if not target_tbl:
        return {}

    out = {}
    for row in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", target_tbl, re.IGNORECASE):
        cells = [
            html_lib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c))).strip()
            for c in re.findall(r"<t[hd][^>]*>([\s\S]*?)</t[hd]>", row, re.IGNORECASE)
        ]
        if len(cells) < 5 or not re.match(r"^\d+$", cells[1]):
            continue
        hno = int(cells[1])
        pos_m = re.match(r"^(\d+)", cells[0])
        fin_pos = int(pos_m.group(1)) if pos_m else None

        # Sectional cells sit between col 3 (第 1 段) and the final column (完成時間)
        seg_cells = [c for c in cells[3:-1] if c and re.search(r"\d+\.\d{2}", c)]
        if not seg_cells:
            continue

        last_seg = seg_cells[-1]
        floats = [float(x) for x in re.findall(r"\b(\d{1,2}\.\d{2})\b", last_seg)]
        if not floats:
            continue

        # In HKJC displaysectionaltime, the last segment typically looks like:
        # "1 NOSE 23.20 11.14 12.06" -> floats[0] = final 400m (23.20), floats[2] = final 200m (12.06)
        last400 = floats[0]
        last200 = floats[-1] if len(floats) >= 3 and 9.0 <= floats[-1] <= 17.5 else None

        # Compute positions gained from penultimate call to finish (sanity-bounded 1..14)
        pos_gain = None
        if len(seg_cells) >= 2 and fin_pos is not None:
            prev_m = re.match(r"^(\d{1,2})\b", seg_cells[-2])
            if prev_m:
                prev_pos = int(prev_m.group(1))
                if 1 <= prev_pos <= 14:
                    pos_gain = prev_pos - fin_pos

        out[hno] = {
            "last400": round(last400, 2),
            "last200": round(last200, 2) if last200 is not None else None,
            "posGain": pos_gain,
            "finishPos": fin_pos,
        }

    # Rank horses by final 400m time ascending (1 = fastest closer)
    ranked = sorted(
        [(hno, d["last400"]) for hno, d in out.items() if d.get("last400") and 18.0 <= d["last400"] <= 35.0],
        key=lambda x: x[1],
    )
    for idx, (hno, _) in enumerate(ranked):
        out[hno]["closeRank"] = idx + 1
    return out


# v4.5-fixed: weights mirror ENGINE_V45 in index.html (code values are the
# backtested ones; engine_config_v4_5.json is aligned to these).
ENGINE_V45 = {
    "light_weight_multiplier": 1.25, "light_weight_max_lbs": 122,
    "st_c3_light_weight_multiplier": 1.15, "st_c3_wide_draw_penalty": 0.0,
    "st_awt_on_pace_bonus": 3.0, "st_awt_deep_closer_no_form_penalty": -1.5,
    "hv_inside_draw_bonus": 3, "hv_on_pace_bonus": 2, "hv_wide_closer_penalty": -4,
    "golden_box_bonus": 3, "golden_box_course": "A+3", "golden_box_dist": (1200, 1600),
    "tactical_jockey_bonus": 1.5, "drift_veto_pct": -20,
    "six_up_unit": 10, "six_up_default_budget": 120,
    "solo_score_gap_min": 15, "solo_rating_gap_min": 15,
}


def _race_class_num(race: dict) -> int:
    try:
        n = int(race.get("raceClass") or 0)
    except (TypeError, ValueError):
        n = 0
    if 1 <= n <= 5:
        return n
    label = str(race.get("classLabel") or "")
    for k, v in (("一", 1), ("二", 2), ("三", 3), ("四", 4), ("五", 5)):
        if k + "班" in label:
            return v
    m = re.search(r"class\s*([1-5])", label, re.I)
    return int(m.group(1)) if m else 0


def _pace_code(race: dict, horses: list) -> str:
    ps = race.get("paceSummary") or {}
    if ps.get("code"):
        return ps["code"]
    styled = [h for h in horses if h.get("runStyle")]
    if len(styled) < max(4, len(horses) * 0.5):
        return "unknown"
    leaders = sum(1 for h in styled if h.get("runStyle") in ("前領", "領放"))
    on_pace = sum(1 for h in styled if h.get("runStyle") == "前置")
    if leaders >= 3 or leaders + on_pace >= 6:
        return "fast"
    if leaders <= 1 and leaders + on_pace <= 3:
        return "slow"
    return "normal"


def score_race_v421(race: dict, meeting: dict = None, manual_signals: dict = None) -> list:
    """Exact Python mirror of HKJC Quant Engine v4.5-fixed for objective backtesting.

    meeting: parent meeting dict (venue/venueCode live there, not on race).
    manual_signals: {horse_no: {doubleGreen/placeGreen/worldPool: bool}} -
    lamp signals have no data feed, so they are manual flags only, no score.
    """
    horses = [h for h in (race.get("horses") or []) if not h.get("scratched")]
    if not horses:
        return []
    max_tips = max([float(h.get("tipsIndex") or 0) for h in horses] + [1.0])
    inv_sum = sum((1.0 / float(h["winOdds"])) for h in horses if float(h.get("winOdds") or 0) > 0) or 1.0
    surface = str(race.get("surface") or "")
    is_awt = "泥" in surface
    # v4.5-fixed bug#2: venue lives on the meeting (venue/venueCode), not race.
    venue_src = meeting or race
    venue_str = str(venue_src.get("venue") or "")
    is_hv = "跑馬地" in venue_str or str(venue_src.get("venueCode") or "").upper() == "HV"
    dist = int(race.get("distance") or 1200)
    # v4.5-fixed bug#1: class field is raceClass/classLabel, not "class".
    class_num = _race_class_num(race)
    is_handicap_c234 = 2 <= class_num <= 4
    is_graded = class_num == 1 or "一級" in str(race.get("classLabel") or "")
    pace_code = _pace_code(race, horses)
    rated = sorted([h for h in horses if float(h.get("rating") or 0) > 0],
                   key=lambda h: -float(h.get("rating") or 0))
    rating_leader_no = rated[0]["no"] if rated else None
    rating_gap = (float(rated[0]["rating"]) - float(rated[1]["rating"])) if len(rated) >= 2 else 0.0
    manual_signals = manual_signals or {}

    by_tips = sorted(horses, key=lambda h: (-float(h.get("tipsIndex") or 0), float(h.get("winOdds") or 99)))
    by_odds = sorted(horses, key=lambda h: (float(h.get("winOdds") or 99), -float(h.get("tipsIndex") or 0)))
    tips_rank_map = {h["no"]: i + 1 for i, h in enumerate(by_tips)}
    odds_rank_map = {h["no"]: i + 1 for i, h in enumerate(by_odds)}

    scored = []
    for h in horses:
        no = h["no"]
        win_odds = float(h.get("winOdds") or 10.0)
        tips_idx = float(h.get("tipsIndex") or 60.0)
        tips_rank = tips_rank_map.get(no, len(horses))
        odds_rank = odds_rank_map.get(no, len(horses))
        implied_prob = ((1.0 / win_odds) if win_odds > 0 else 0.0) / inv_sum

        base_score = (tips_idx / max_tips) * 32.0 + min(26.0, implied_prob * 85.0)
        tips_bonus = {1: 14.0, 2: 8.0, 3: 4.0, 4: 2.0}.get(tips_rank, 0.0)

        rank_diff = tips_rank - odds_rank
        div_bonus = 0.0
        if rank_diff >= 3 and win_odds <= 15:
            div_bonus = 12.0
        elif rank_diff >= 2 and win_odds <= 18:
            div_bonus = 8.0
        elif rank_diff >= 1 and tips_rank >= 4 and win_odds <= 10:
            div_bonus = 4.0
        elif tips_rank <= 2 and odds_rank >= 4 and win_odds >= 9:
            div_bonus = -4.0

        wt = float(h.get("weight") or 126)
        course_str = str(race.get("course") or "").strip()
        is_st_c3 = (not is_awt) and (not is_hv) and ("C+3" in course_str)
        light_wt = min(7.0, (124.0 - wt) * 0.75) if wt <= 122 else 0.0
        if is_handicap_c234 and wt <= ENGINE_V45["light_weight_max_lbs"]:
            lw_mult = ENGINE_V45["st_c3_light_weight_multiplier"] if is_st_c3 else ENGINE_V45["light_weight_multiplier"]
            light_wt *= lw_mult
        age = int(h.get("age") or 5)
        starts = int(h.get("starts") if h.get("starts") is not None else 12)
        qual = 4.0 if (age <= 4 and starts <= 10) else 0.0
        form_nums = [int(x) for x in re.findall(r"\d+", str(h.get("form") or "")) if 1 <= int(x) <= 14]
        if form_nums and form_nums[0] <= 3:
            qual += 2.5

        early_odds = h.get("earlyOdds")
        drop_pct = None
        early_bonus = 0.0
        if early_odds and float(early_odds) > 0 and win_odds > 0:
            drop_pct = (float(early_odds) - win_odds) / float(early_odds) * 100.0
            if drop_pct >= 30:
                early_bonus = 16.0
            elif drop_pct >= 20:
                early_bonus = 12.0
            elif drop_pct >= 12:
                early_bonus = 5.0
            elif drop_pct <= -25:
                early_bonus = -5.0
            elif drop_pct <= -20:
                early_bonus = -3.0

        run_style = str(h.get("runStyle") or "")
        draw = int(h.get("draw") or 0)
        has_awt_form = bool(h.get("awtProven") or h.get("dirtProven"))
        if is_awt:
            if run_style in ("領放", "前置", "前領"):
                awt_pace_bonus = ENGINE_V45["st_awt_on_pace_bonus"]
            elif run_style == "後上" and not has_awt_form:
                awt_pace_bonus = ENGINE_V45["st_awt_deep_closer_no_form_penalty"]
            else:
                awt_pace_bonus = 0.0
        else:
            awt_pace_bonus = 0.0

        # v4.6.0 Track & Pace Branching
        golden_course_ok = (not course_str) or course_str == ENGINE_V45["golden_box_course"]
        golden_box = False
        track_pace_bonus = 0.0
        if not is_awt:
            if is_hv:
                is_hv_c3 = "C+3" in course_str
                is_hv_a = course_str == "A"
                if 1 <= draw <= 4:
                    track_pace_bonus += 2.0 if is_hv_c3 else ENGINE_V45["hv_inside_draw_bonus"]
                if run_style in ("領放", "前置", "前領"):
                    track_pace_bonus += ENGINE_V45["hv_on_pace_bonus"]
                elif is_hv_c3 and 8 <= draw <= 12:
                    track_pace_bonus -= 2.0  # HV C+3 wide draw discount
                elif is_hv_a and 8 <= draw <= 12:
                    track_pace_bonus -= 1.0  # HV A wide draw slight discount
                elif 8 <= draw <= 11:
                    track_pace_bonus -= 1.5  # HV C wide draw discount
                if draw >= 10 and run_style == "後上":
                    track_pace_bonus -= 2.5
            elif is_st_c3:
                has_speed_or_kick = (run_style in ("領放", "前置", "前領")) or bool(form_nums and form_nums[0] <= 3) or bool(h.get("fastFinish"))
                if 10 <= draw <= 14 and not has_speed_or_kick:
                    track_pace_bonus += ENGINE_V45["st_c3_wide_draw_penalty"]
            elif golden_course_ok and ENGINE_V45["golden_box_dist"][0] <= dist <= ENGINE_V45["golden_box_dist"][1] and run_style == "前置":
                track_pace_bonus += ENGINE_V45["golden_box_bonus"]
                golden_box = True

        # v4.6.0 Dynamic Jockey Edge (rolling window tactical pool)
        jockey = str(h.get("jockey") or "")
        if not is_awt and any(j in jockey for j in ("巴度", "杜苑欣", "艾兆禮", "麥文堅", "蔡明紹", "田泰安", "黃智弘", "黎應揚")):
            jockey_bonus = ENGINE_V45["tactical_jockey_bonus"]
        else:
            jockey_bonus = 0.0

        # JS Math.round is half-up; Python round() is banker's - match JS exactly
        _raw = base_score + tips_bonus + div_bonus + light_wt + qual + early_bonus + awt_pace_bonus + track_pace_bonus + jockey_bonus
        total = math.floor(_raw * 10 + 0.5) / 10
        is_outer_closer = int(h.get("draw") or 0) >= 8 and h.get("runStyle") in ("後上", "居中")
        anti_aff = total
        if wt <= 120:
            anti_aff += 5.0
        if is_outer_closer:
            anti_aff += 5.0
        if div_bonus >= 4:
            anti_aff += 6.0
        if drop_pct is not None and drop_pct >= 15:
            anti_aff += 9.0
        if drop_pct is not None and drop_pct <= -20:
            anti_aff -= 12.0  # Do not waste Six Up anti-upset pick on cold drifters

        # v4.5-fixed banker-eligibility flags (mirror of index.html, not score)
        manual = manual_signals.get(no) or {}
        flags = []
        if drop_pct is not None and drop_pct <= ENGINE_V45["drift_veto_pct"]:
            flags.append("drift_veto")
        is_closer = run_style == "後上"
        if is_closer and pace_code != "fast":
            flags.append("closer_pace_unconfirmed" if pace_code == "unknown" else "deep_closer_no_solo")
        if dist >= 2000 and is_closer:
            flags.append("stayer_closer_no_solo")
        if manual.get("worldPool") and dist >= 2000 and is_closer:
            flags.append("world_pool_stayer_no_anchor")
        recent_placed = any(p <= 3 for p in form_nums[:4])
        if is_handicap_c234 and wt <= ENGINE_V45["light_weight_max_lbs"] and recent_placed and not is_closer:
            flags.append("light_lock")
        if is_graded and no == rating_leader_no and float(h.get("rating") or 0) > 0:
            flags.append("intl_rating_leader")
        if is_graded and 2000 <= dist <= 2400 and wt <= 122 and age <= 3:
            flags.append("young_allowance")
        if manual.get("doubleGreen"):
            flags.append("manual_double_green")
        if manual.get("placeGreen"):
            flags.append("place_q_anchor")
        if manual.get("worldPool"):
            flags.append("manual_world_pool")
        solo_blocked = any(f in flags for f in (
            "drift_veto", "deep_closer_no_solo", "closer_pace_unconfirmed",
            "stayer_closer_no_solo", "world_pool_stayer_no_anchor"))

        scored.append(
            {
                **h,
                "totalScore": total,
                "tipsRank": tips_rank,
                "dropPct": drop_pct,
                "antiUpsetAffinity": anti_aff,
                "bankerFlags": flags,
                "soloBlocked": solo_blocked,
                "goldenBox": golden_box,
                "paceCode": pace_code,
                "ratingGap": rating_gap,
                "ratingLeaderNo": rating_leader_no,
            }
        )

    scored.sort(key=lambda x: (-x["totalScore"], float(x.get("winOdds") or 99)))
    return scored


def six_up_legs_v45(evaluated_races: list, budget: float = None) -> list:
    """Mirror of index.html Six Up v4.5-fixed allocation.

    evaluated_races: [{raceNo, distance, chaos, gap, scored}] for last 6 races.
    Returns [{raceNo, selections:[horse...], soloOk, combos}] per leg.
    """
    budget = budget or ENGINE_V45["six_up_default_budget"]
    max_combos = max(1, int(budget // ENGINE_V45["six_up_unit"]))
    plans = []
    for x in evaluated_races[-6:]:
        scored = x["scored"]
        primary = scored[0] if scored else None
        candidates = sorted(
            [h for h in scored[1:7] if "drift_veto" not in (h.get("bankerFlags") or [])],
            key=lambda h: -h["antiUpsetAffinity"])
        solo_ok = bool(primary and not primary.get("soloBlocked")
                       and x.get("gap", 0) >= ENGINE_V45["solo_score_gap_min"]
                       and (_race_class_num(x) != 1
                            or (primary["no"] == primary.get("ratingLeaderNo")
                                and (primary.get("ratingGap") or 0) >= ENGINE_V45["solo_rating_gap_min"])))
        plans.append({"x": x, "primary": primary, "candidates": candidates,
                      "soloOk": solo_ok, "selections": [primary] if primary else []})

    def combos():
        p = 1
        for pl in plans:
            p *= max(1, len(pl["selections"]))
        return p

    def add(plan, horse):
        if not horse or any(h["no"] == horse["no"] for h in plan["selections"]):
            return False
        if combos() * (len(plan["selections"]) + 1) / max(1, len(plan["selections"])) > max_combos:
            return False
        plan["selections"].append(horse)
        return True

    for plan in plans:
        x = plan["x"]
        if plan["primary"] and plan["primary"].get("soloBlocked") and plan["candidates"]:
            add(plan, plan["candidates"][0])
        if int(x.get("distance") or 0) >= 2000 and not any(
                h.get("runStyle") in ("前領", "領放", "前置") for h in plan["selections"]):
            nxt = next((h for h in plan["candidates"]
                        if h.get("runStyle") in ("前領", "領放", "前置")), None)
            add(plan, nxt or (plan["candidates"][0] if plan["candidates"] else None))
        lock = next((h for h in x["scored"][:3] if "light_lock" in (h.get("bankerFlags") or [])), None)
        if lock:
            add(plan, lock)
    for plan in sorted(plans, key=lambda p: -p["x"].get("chaos", 0)):
        guard = 0
        while not plan["soloOk"] and len(plan["selections"]) < 3 and guard < 3:
            guard += 1
            nxt = next((h for h in plan["candidates"]
                        if all(s["no"] != h["no"] for s in plan["selections"])), None)
            if not nxt or not add(plan, nxt):
                break
            if len(plan["selections"]) >= 2 and plan["x"].get("chaos", 0) < 45:
                break
    return [{"raceNo": p["x"]["raceNo"], "selections": p["selections"],
             "soloOk": p["soloOk"], "combos": combos()} for p in plans]


def rebuild_backtest_summary() -> dict:
    """Scan all completed meeting files in data/ and write cumulative backtest_summary.json & backtest_report.md."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    meetings = []
    for p in sorted(DATA_DIR.glob("*.json")):
        if (
            p.name in ("latest.json", "backtest_summary.json", "horse_styles.json", "track_bias.json", "season_history.json")
            or p.name.startswith("baseline_")
        ):
            continue
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            if obj.get("hasOfficialResults") and isinstance(obj.get("races"), list):
                meetings.append(obj)
        except Exception:
            continue

    totals = {
        "completedMeetings": len(meetings),
        "targetMeetings": 3,
        "totalRaces": 0,
        "nonClass5Races": 0,
        "top1Wins": 0,
        "top1Places": 0,
        "top1WinStake": 0.0,
        "top1WinReturn": 0.0,
        "top1PlaceStake": 0.0,
        "top1PlaceReturn": 0.0,
        "smartDrop20Count": 0,
        "smartDrop20Wins": 0,
        "smartDrop20Places": 0,
        "smartDrop20WinReturn": 0.0,
        "drifter20Count": 0,
        "drifter20Wins": 0,
        "drifter20Places": 0,
        "surfaceStyle": {
            "草地": {"前領/前置": 0, "居中": 0, "後上": 0},
            "泥地": {"前領/前置": 0, "居中": 0, "後上": 0},
        },
        "drawZones": {"內檔(1-5)": 0, "中檔(6-8)": 0, "外檔(9-14)": 0},
    }
    meeting_rows = []

    for m in meetings:
        m_races = m.get("races") or []
        totals["totalRaces"] += len(m_races)
        m_nc5 = 0
        m_w = 0
        m_p = 0
        m_w_ret = 0.0
        m_p_ret = 0.0
        evaluated_races = []

        for r in m_races:
            scored = score_race_v421(r, meeting=m)
            if not scored:
                continue
            top1 = scored[0]
            top2 = scored[1] if len(scored) > 1 else None
            gap = round(top1["totalScore"] - (top2["totalScore"] if top2 else 0), 1)
            close_n = sum(1 for h in scored if (top1["totalScore"] - h["totalScore"]) <= 12.0)
            is_c5 = int(r.get("raceClass") or 4) == 5 or "五" in str(r.get("classLabel") or "")
            is_2000 = int(r.get("distance") or 1200) >= 2000

            # Winner track/draw bias stats (across all races)
            winner = next((h for h in scored if h.get("finishPos") == 1), None)
            if winner:
                surf = "泥地" if r.get("surface") == "泥地" else "草地"
                act_style = winner.get("actualRunStyle") or winner.get("runStyle") or "居中"
                bucket = "前領/前置" if act_style in ("前領", "前置") else ("後上" if act_style == "後上" else "居中")
                totals["surfaceStyle"][surf][bucket] += 1
                dr = int(winner.get("draw") or 0)
                if 1 <= dr <= 5:
                    totals["drawZones"]["內檔(1-5)"] += 1
                elif 6 <= dr <= 8:
                    totals["drawZones"]["中檔(6-8)"] += 1
                elif dr >= 9:
                    totals["drawZones"]["外檔(9-14)"] += 1

            # Smart money >= 20% drop & <= -20% drifter stats
            for h in scored:
                if h.get("dropPct") is not None and h.get("finishPos") is not None:
                    if h["dropPct"] >= 20.0:
                        totals["smartDrop20Count"] += 1
                        if h["finishPos"] == 1:
                            totals["smartDrop20Wins"] += 1
                            totals["smartDrop20WinReturn"] += float(h.get("officialWinDiv") or (float(h.get("winOdds") or 0) * 10.0))
                        if h["finishPos"] <= 3:
                            totals["smartDrop20Places"] += 1
                    elif h["dropPct"] <= -20.0:
                        totals["drifter20Count"] += 1
                        if h["finishPos"] == 1:
                            totals["drifter20Wins"] += 1
                        if h["finishPos"] <= 3:
                            totals["drifter20Places"] += 1

            # Non-Class-5 Top-1 accuracy & ROI ($10 flat stake)
            if not is_c5 and top1.get("finishPos") is not None:
                m_nc5 += 1
                totals["nonClass5Races"] += 1
                totals["top1WinStake"] += 10.0
                totals["top1PlaceStake"] += 10.0
                if top1["finishPos"] == 1:
                    m_w += 1
                    totals["top1Wins"] += 1
                    wdiv = float(top1.get("officialWinDiv") or (float(top1.get("winOdds") or 0) * 10.0))
                    m_w_ret += wdiv
                    totals["top1WinReturn"] += wdiv
                if top1["finishPos"] <= 3:
                    m_p += 1
                    totals["top1Places"] += 1
                    pdiv = float(top1.get("officialPlaceDiv") or 0.0)
                    if pdiv <= 0 and top1.get("placeOdds"):
                        pdiv = float(top1["placeOdds"]) * 10.0
                    m_p_ret += pdiv
                    totals["top1PlaceReturn"] += pdiv

            conv = round(gap * 2.1 + top1["totalScore"] * 0.45 + (6.0 if top1["tipsRank"] == 1 else 0.0) - close_n * 2.5, 1)
            # v4.2.2 non-saturating chaosScore (captures open high-odds favourites & low top1 score)
            has_mover = any((h.get("dropPct") is not None and h["dropPct"] >= 20.0) for h in scored[:6])
            fav_odds_term = min(28.0, float(top1.get("winOdds") or 5.0) * 3.0)
            low_top1_term = max(0.0, 76.0 - top1["totalScore"]) * 1.1
            gap_term = max(0.0, 35.0 - min(35.0, gap)) * 0.7
            chaos = round(fav_odds_term + low_top1_term + gap_term + close_n * 3.0 + (5.0 if has_mover else 0.0), 1)
            evaluated_races.append(
                {
                    "raceNo": r["raceNo"],
                    "raceClass": r.get("raceClass"),
                    "classLabel": r.get("classLabel", ""),
                    "distance": int(r.get("distance") or 0),
                    "surface": r.get("surface", ""),
                    "course": r.get("course", ""),
                    "isClass5": is_c5,
                    "is2000m": is_2000,
                    "eligible": (not is_c5) and (not is_2000),
                    "gap": gap,
                    "conv": conv,
                    "chaos": chaos,
                    "scored": scored,
                }
            )

        # Parlay Safe 2x1, Aggressive 3x1 & Six Up 4+2 check
        elig = sorted([x for x in evaluated_races if x["eligible"]], key=lambda x: -x["conv"])
        p2 = elig[:2]
        p3 = elig[:3]
        p2_nos = set(x["raceNo"] for x in p2)
        p3_nos = set(x["raceNo"] for x in p3)
        p2_hits = sum(1 for x in p2 if (x["scored"][0].get("finishPos") or 99) <= 3)
        p2_wins = sum(1 for x in p2 if x["scored"][0].get("finishPos") == 1)

        last6 = evaluated_races[-6:]
        six_legs = {leg["raceNo"]: leg for leg in six_up_legs_v45(evaluated_races)}
        six_hits = 0
        six_by_rno = {}
        for x in last6:
            p1 = x["scored"][0]
            picks = six_legs[x["raceNo"]]["selections"] or [p1]
            backup = picks[1] if len(picks) > 1 else None
            is_dbl = len(picks) >= 2
            leg_hit = any((pk.get("finishPos") or 99) <= 2 for pk in picks)
            if leg_hit:
                six_hits += 1
            six_by_rno[x["raceNo"]] = {
                "isDouble": is_dbl,
                "primary": {"no": p1["no"], "name": p1["name"], "finishPos": p1.get("finishPos")},
                "backup": (
                    {"no": backup["no"], "name": backup["name"], "finishPos": backup.get("finishPos")}
                    if backup
                    else None
                ),
                "hit": leg_hit,
            }

        # Build detailed race-by-race Pre-Race AI vs Official Results comparisons
        m_date_slash = str(m.get("date") or "").replace("-", "/")
        m_venue_code = str(m.get("venueCode") or ("HV" if "跑馬地" in str(m.get("venue") or "") else "ST"))
        race_comparisons = []
        top3_winner_hits = 0
        for x in evaluated_races:
            sc = x["scored"]
            rank_by_no = {h["no"]: idx + 1 for idx, h in enumerate(sc)}
            ai_top3 = [
                {
                    "rank": idx + 1,
                    "no": h["no"],
                    "name": h["name"],
                    "score": h["totalScore"],
                    "odds": round(float(h.get("winOdds") or 0), 1),
                    "dropPct": round(h["dropPct"], 1) if h.get("dropPct") is not None else None,
                    "finishPos": h.get("finishPos"),
                    "winDiv": h.get("officialWinDiv"),
                    "placeDiv": h.get("officialPlaceDiv"),
                }
                for idx, h in enumerate(sc[:3])
            ]
            off_top3_raw = sorted(
                [h for h in sc if h.get("finishPos") in (1, 2, 3)],
                key=lambda h: h["finishPos"],
            )
            off_top3 = [
                {
                    "pos": h["finishPos"],
                    "no": h["no"],
                    "name": h["name"],
                    "draw": h.get("draw"),
                    "odds": round(float(h.get("officialWinOdds") or h.get("winOdds") or 0), 1),
                    "style": h.get("actualRunStyle") or h.get("runStyle") or "",
                    "aiRank": rank_by_no.get(h["no"]),
                    "dropPct": round(h["dropPct"], 1) if h.get("dropPct") is not None else None,
                    "winDiv": h.get("officialWinDiv"),
                    "placeDiv": h.get("officialPlaceDiv"),
                }
                for h in off_top3_raw
            ]
            ai_top3_nos = set(item["no"] for item in ai_top3)
            off_top3_nos = set(item["no"] for item in off_top3)
            winner_no = next((item["no"] for item in off_top3 if item["pos"] == 1), None)
            t3_hit_win = winner_no in ai_top3_nos if winner_no is not None else False
            if t3_hit_win:
                top3_winner_hits += 1

            if x["isClass5"]:
                prole = "五班避戰"
            elif x["is2000m"]:
                prole = "2000m+避戰"
            elif x["raceNo"] in p2_nos:
                prole = "穩陣2串1膽"
            elif x["raceNo"] in p3_nos:
                prole = "進取3串1膽"
            else:
                prole = ""

            race_comparisons.append(
                {
                    "raceNo": x["raceNo"],
                    "classLabel": x["classLabel"],
                    "distance": x["distance"],
                    "surface": x["surface"],
                    "course": x["course"],
                    "isClass5": x["isClass5"],
                    "is2000m": x["is2000m"],
                    "scoreGap": x["gap"],
                    "parlayRole": prole,
                    "sixUp": six_by_rno.get(x["raceNo"]),
                    "aiTop3": ai_top3,
                    "officialTop3": off_top3,
                    "top1Win": sc[0].get("finishPos") == 1,
                    "top1Place": (sc[0].get("finishPos") or 99) <= 3,
                    "top3HitWinner": t3_hit_win,
                    "top3HitCount": len(ai_top3_nos & off_top3_nos),
                    "resultUrl": f"{LOCALRESULTS_ZH_BASE}?racedate={m_date_slash}&Racecourse={m_venue_code}&RaceNo={x['raceNo']}",
                }
            )

        meeting_rows.append(
            {
                "meetingId": m["meetingId"],
                "date": m["date"],
                "venue": m["venue"],
                "venueCode": m_venue_code,
                "track": m.get("track", ""),
                "totalRaces": len(m_races),
                "nonClass5Races": m_nc5,
                "top1Wins": m_w,
                "top1Places": m_p,
                "top3WinnerHits": top3_winner_hits,
                "winROI": round(((m_w_ret - m_nc5 * 10.0) / (m_nc5 * 10.0) * 100.0), 1) if m_nc5 else 0.0,
                "placeROI": round(((m_p_ret - m_nc5 * 10.0) / (m_nc5 * 10.0) * 100.0), 1) if m_nc5 else 0.0,
                "parlay2Summary": f"{p2_wins}勝/{p2_hits}入位 (共{len(p2)}關)",
                "sixUpHits": f"{six_hits}/{len(last6)}",
                "raceComparisons": race_comparisons,
            }
        )

    win_roi = round(((totals["top1WinReturn"] - totals["top1WinStake"]) / totals["top1WinStake"] * 100.0), 1) if totals["top1WinStake"] else 0.0
    pla_roi = round(((totals["top1PlaceReturn"] - totals["top1PlaceStake"]) / totals["top1PlaceStake"] * 100.0), 1) if totals["top1PlaceStake"] else 0.0
    sm_roi = round(((totals["smartDrop20WinReturn"] - totals["smartDrop20Count"] * 10.0) / (totals["smartDrop20Count"] * 10.0) * 100.0), 1) if totals["smartDrop20Count"] else 0.0

    summary = {
        "generatedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "version": "v4.5-fixed",
        "disciplineReady": totals["completedMeetings"] >= 3,
        "totals": {
            **totals,
            "top1WinRate": round(totals["top1Wins"] / totals["nonClass5Races"] * 100.0, 1) if totals["nonClass5Races"] else 0.0,
            "top1PlaceRate": round(totals["top1Places"] / totals["nonClass5Races"] * 100.0, 1) if totals["nonClass5Races"] else 0.0,
            "top1WinROI": win_roi,
            "top1PlaceROI": pla_roi,
            "smartDrop20WinROI": sm_roi,
        },
        "meetings": meeting_rows,
    }

    (DATA_DIR / "backtest_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    t = summary["totals"]
    md_lines = [
        "# 香港賽馬 AI 統一分析器 v4.2.2 · 自動累計回測覆盤報告",
        "",
        f"- 更新時間：`{summary['generatedAt']}`",
        f"- 3 個賽日樣本紀律進度：**{t['completedMeetings']} / 3 賽日（共 {t['totalRaces']} 場）**"
        + (" ✅ 已達微調門檻！" if summary["disciplineReady"] else " ⏳ 累積樣本中，暫不改公式"),
        "",
        "## 一、非五班單場正選（Top-1）累計戰績（按馬會官方實際派彩計 ROI）",
        f"- 獨贏命中：**{t['top1Wins']} / {t['nonClass5Races']}（{t['top1WinRate']}%）**｜獨贏 ROI：**{t['top1WinROI']:+.1f}%**",
        f"- 位置命中：**{t['top1Places']} / {t['nonClass5Races']}（{t['top1PlaceRate']}%）**｜位置 ROI：**{t['top1PlaceROI']:+.1f}%**",
        f"- 隔夜落飛 ≥ 20% 馬匹：**{t['smartDrop20Wins']} 勝 / {t['smartDrop20Places']} 入位（共 {t['smartDrop20Count']} 匹）**｜獨贏 ROI：**{t['smartDrop20WinROI']:+.1f}%**",
        f"- 隔夜回飛 ≤ -20% 馬匹（地雷追蹤）：**{t['drifter20Wins']} 勝 / {t['drifter20Places']} 入位（共 {t['drifter20Count']} 匹）**",
        "",
        "## 二、場地與檔位偏差客觀統計（按官方頭馬實際沿途走位）",
        f"- **草地頭馬跑法**：前領/前置 `{t['surfaceStyle']['草地']['前領/前置']}`｜居中 `{t['surfaceStyle']['草地']['居中']}`｜後上 `{t['surfaceStyle']['草地']['後上']}`",
        f"- **泥地頭馬跑法**：前領/前置 `{t['surfaceStyle']['泥地']['前領/前置']}`｜居中 `{t['surfaceStyle']['泥地']['居中']}`｜後上 `{t['surfaceStyle']['泥地']['後上']}`",
        f"- **頭馬檔位分佈**：內檔 (1–5) `{t['drawZones']['內檔(1-5)']}`｜中檔 (6–8) `{t['drawZones']['中檔(6-8)']}`｜外檔 (9–14) `{t['drawZones']['外檔(9-14)']}`",
        "",
        "## 三、各賽日實戰紀錄",
        "| 日期 | 場地 | 場數 (非五班) | Top-1 獨贏/位置 | 獨贏 ROI | 位置 ROI | 穩陣 2 串 1 | 六環彩($120) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for mr in meeting_rows:
        md_lines.append(
            f"| {mr['date']} | {mr['venue']} | {mr['totalRaces']} ({mr['nonClass5Races']}) "
            f"| {mr['top1Wins']}勝 / {mr['top1Places']}位 | {mr['winROI']:+.1f}% | {mr['placeROI']:+.1f}% "
            f"| {mr['parlay2Summary']} | {mr['sixUpHits']} 關 |"
        )
    (DATA_DIR / "backtest_report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return summary


def fetch_meeting_results(date_opt: str = None, venue_opt: str = None) -> tuple:
    """Fetch official post-race results, merge into pre-race meeting JSON, and update backtest reports."""
    date_slash, venue, race_nos = discover_result_meeting(date_opt, venue_opt)
    date_iso = date_slash.replace("/", "-")
    meeting_id = f"{venue}_{date_iso.replace('-', '')}"
    venue_zh = "沙田日賽 (ST)" if venue == "ST" else "跑馬地夜賽 (HV)"

    race_results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(parse_race_result, date_slash, venue, rno): rno for rno in race_nos}
        for fut in concurrent.futures.as_completed(futs):
            race_results.append(fut.result())
    race_results.sort(key=lambda r: r["raceNo"])
    res_map = {r["raceNo"]: r for r in race_results}

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    existing_path = DATA_DIR / f"{meeting_id}.json"
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

    if existing_path.exists():
        meeting = json.loads(existing_path.read_text(encoding="utf-8"))
        for r in meeting.get("races") or []:
            rr = res_map.get(r["raceNo"])
            if not rr:
                continue
            r["going"] = rr.get("going") or r.get("going", "")
            r["dividends"] = rr["dividends"]
            runner_by_no = {rn["no"]: rn for rn in rr["runners"]}
            for h in r.get("horses") or []:
                rn = runner_by_no.get(h["no"])
                if not rn:
                    continue
                h["finishPos"] = rn["finishPos"]
                h["runningPos"] = rn["runningPos"]
                h["actualRunStyle"] = rn["actualRunStyle"]
                h["finishTime"] = rn["finishTime"]
                for sk in ("last400", "last200", "closeRank", "posGain"):
                    if rn.get(sk) is not None:
                        h[sk] = rn[sk]
                if rn["officialWinOdds"]:
                    h["officialWinOdds"] = rn["officialWinOdds"]
                    if float(h.get("winOdds") or 10.0) == 10.0:
                        h["winOdds"] = rn["officialWinOdds"]
                if h["no"] in rr["dividends"]["win"]:
                    h["officialWinDiv"] = rr["dividends"]["win"][h["no"]]
                if h["no"] in rr["dividends"]["place"]:
                    h["officialPlaceDiv"] = rr["dividends"]["place"][h["no"]]
        meeting["hasOfficialResults"] = True
        meeting["resultsFetchedAt"] = now_str
        meeting["stageLabel"] = f"✅ 官方賽果已核對（{now_str} · 含沿途走位與實際派彩）"
    else:
        # Build standalone post-race meeting archive (useful for historical backtesting)
        races = []
        for rr in race_results:
            all_sp = [rn["officialWinOdds"] for rn in rr["runners"] if rn.get("officialWinOdds")]
            horses = []
            for rn in rr["runners"]:
                sp = rn["officialWinOdds"] or 10.0
                h_obj = {
                    "no": rn["no"],
                    "name": rn["name"],
                    "draw": rn["draw"],
                    "weight": rn["weight"],
                    "jockey": rn["jockey"],
                    "trainer": rn["trainer"],
                    "runStyle": rn["actualRunStyle"],
                    "actualRunStyle": rn["actualRunStyle"],
                    "runningPos": rn["runningPos"],
                    "finishPos": rn["finishPos"],
                    "finishTime": rn["finishTime"],
                    "winOdds": sp,
                    "officialWinOdds": sp,
                    "officialWinDiv": rr["dividends"]["win"].get(rn["no"]),
                    "officialPlaceDiv": rr["dividends"]["place"].get(rn["no"]),
                    "placeOdds": round(rr["dividends"]["place"][rn["no"]] / 10.0, 2)
                    if rn["no"] in rr["dividends"]["place"]
                    else None,
                    "tipsIndex": compute_initial_tips_index("", 0, 0, rn["weight"], 5, sp, all_sp),
                }
                for sk in ("last400", "last200", "closeRank", "posGain"):
                    if rn.get(sk) is not None:
                        h_obj[sk] = rn[sk]
                horses.append(h_obj)
            races.append(
                {
                    "raceNo": rr["raceNo"],
                    "name": f"第 {rr['raceNo']} 場",
                    "raceClass": rr["raceClass"],
                    "classLabel": rr["classLabel"],
                    "distance": rr["distance"],
                    "surface": rr["surface"],
                    "course": rr["course"],
                    "going": rr["going"],
                    "dividends": rr["dividends"],
                    "horses": horses,
                }
            )
        meeting = {
            "meetingId": meeting_id,
            "date": date_iso,
            "venue": venue_zh,
            "venueCode": venue,
            "track": f"{races[0]['surface']}（{races[0]['course']}）" if races else "",
            "stageLabel": f"✅ 官方賽果檔案（{now_str} · 賽後自動抓取）",
            "totalRaces": len(races),
            "hasOfficialResults": True,
            "resultsFetchedAt": now_str,
            "races": races,
        }

    existing_path.write_text(json.dumps(meeting, ensure_ascii=False, indent=2), encoding="utf-8")
    # Update latest.json if it points to the same meeting
    latest_path = DATA_DIR / "latest.json"
    if latest_path.exists():
        try:
            cur_latest = json.loads(latest_path.read_text(encoding="utf-8"))
            if cur_latest.get("meetingId") == meeting_id:
                latest_path.write_text(json.dumps(meeting, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    update_horse_styles(meeting)
    summary = rebuild_backtest_summary()
    return meeting, summary


# =============================================================================
# SEASON HISTORICAL BACKFILL (LocalResults + DisplaySectionalTime -> Track Bias)
# =============================================================================
def discover_season_result_meetings(max_meetings: int = 28, current_season_only: bool = True) -> list:
    """
    Walk HKJC localresults date dropdown backwards from the most recent meeting,
    skipping simulcast-only dates, and return up to `max_meetings` local HK
    meetings as [(date_slash, venue_code, race_nos), ...].
    When `current_season_only=True`, stops cleanly at the Sep 1 opening of the
    active HK racing season so stale prior-season form is never mixed in.
    """
    entry_html = http_get_text(LOCALRESULTS_ZH_BASE)
    raw_dates = re.findall(r'"date"\s*:\s*"(\d{2}/\d{2}/\d{4})"', entry_html)
    if not raw_dates:
        raw_dates = re.findall(r"\b(\d{2}/\d{2}/20\d{2})\b", entry_html)
    # Deduplicate preserving chronological newest-first order
    cand_dates = list(dict.fromkeys(raw_dates))

    season_cutoff = None
    if current_season_only and cand_dates:
        d0, m0, y0 = (int(x) for x in cand_dates[0].split("/"))
        season_year = y0 if m0 >= 9 else (y0 - 1)
        season_cutoff = f"{season_year:04d}/09/01"

    found = []
    for ddmmyyyy in cand_dates:
        if len(found) >= max_meetings:
            break
        dd, mm, yyyy = ddmmyyyy.split("/")
        date_slash = f"{yyyy}/{mm}/{dd}"
        if season_cutoff and date_slash < season_cutoff:
            print(f"  🛑 已達今季開鑼邊界（{season_cutoff}），停止回溯以保持當季數據純淨。", flush=True)
            break
        try:
            page = http_get_text(f"{LOCALRESULTS_ZH_BASE}?racedate={date_slash}", timeout=18, retries=2)
        except Exception:
            continue
        txt = strip_tags(page)
        dm = re.search(r"賽事日期\s*[:：]\s*(\d{2})/(\d{2})/(\d{4})\s*(沙田|跑馬地)", txt)
        if not dm:
            continue
        p_dd, p_mm, p_yyyy, v_zh = dm.groups()
        if f"{p_yyyy}/{p_mm}/{p_dd}" != date_slash:
            continue
        venue = "ST" if "沙田" in v_zh else "HV"
        rnos = sorted(set(int(x) for x in re.findall(r"RaceNo=(\d+)", page, re.IGNORECASE)))
        if not rnos:
            continue
        if 1 not in rnos:
            rnos = sorted(set([1] + rnos))
        found.append((date_slash, venue, rnos))
        print(f"  🔎 發現本地賽日 {len(found):02d}/{max_meetings}：{date_slash} {v_zh} ({venue}) · {len(rnos)} 場", flush=True)
    return found


def _new_track_bucket(label: str) -> dict:
    return {
        "label": label,
        "races": 0,
        "styleWins": {"前領": 0, "前置": 0, "居中": 0, "後上": 0},
        "frontWins": 0,
        "drawWins": {"內檔(1-5)": 0, "中檔(6-8)": 0, "外檔(9-14)": 0},
        "favWins": 0,
        "favPlaces": 0,
        "avgWinOdds": 0.0,
        "_oddsSum": 0.0,
        "_oddsCnt": 0,
    }


def _record_track_bucket(b: dict, winner: dict, runners: list):
    b["races"] += 1
    st = winner.get("actualRunStyle") or "居中"
    if st in b["styleWins"]:
        b["styleWins"][st] += 1
    if st in ("前領", "前置"):
        b["frontWins"] += 1
    dr = int(winner.get("draw") or 0)
    if 1 <= dr <= 5:
        b["drawWins"]["內檔(1-5)"] += 1
    elif 6 <= dr <= 8:
        b["drawWins"]["中檔(6-8)"] += 1
    elif dr >= 9:
        b["drawWins"]["外檔(9-14)"] += 1
    sp = winner.get("officialWinOdds")
    if sp and sp > 1:
        b["_oddsSum"] += float(sp)
        b["_oddsCnt"] += 1
    priced = [rn for rn in runners if rn.get("officialWinOdds") and rn["officialWinOdds"] > 1]
    if priced:
        fav = min(priced, key=lambda x: x["officialWinOdds"])
        if fav.get("finishPos") == 1:
            b["favWins"] += 1
        if fav.get("finishPos") in (1, 2, 3):
            b["favPlaces"] += 1


def _finalize_track_bucket(b: dict) -> dict:
    n = b["races"] or 1
    return {
        "label": b["label"],
        "races": b["races"],
        "frontRate": round(b["frontWins"] / n * 100.0, 1),
        "midRate": round(b["styleWins"]["居中"] / n * 100.0, 1),
        "closerRate": round(b["styleWins"]["後上"] / n * 100.0, 1),
        "styleWins": b["styleWins"],
        "innerDrawRate": round(b["drawWins"]["內檔(1-5)"] / n * 100.0, 1),
        "midDrawRate": round(b["drawWins"]["中檔(6-8)"] / n * 100.0, 1),
        "outerDrawRate": round(b["drawWins"]["外檔(9-14)"] / n * 100.0, 1),
        "drawWins": b["drawWins"],
        "favWinRate": round(b["favWins"] / n * 100.0, 1),
        "favPlaceRate": round(b["favPlaces"] / n * 100.0, 1),
        "avgWinOdds": round(b["_oddsSum"] / b["_oddsCnt"], 1) if b["_oddsCnt"] else 0.0,
    }


def backfill_season_history(max_meetings: int = 20) -> dict:
    """
    Scrape up to `max_meetings` recent HKJC local racedays (LocalResults + DisplaySectionalTime),
    rebuild a comprehensive data/horse_styles.json (active horses running style + sectional memory),
    and compute empirical Season Track Bias & Next-Start Sectional Closing Speed validation
    into data/track_bias.json and data/season_history_report.md.
    """
    print(f"🚀 開始回溯抓取今季最近 {max_meetings} 個香港本地賽日（含官方沿途走位與分段時間）...", flush=True)
    discovered = discover_season_result_meetings(max_meetings=max_meetings)
    if not discovered:
        raise RuntimeError("未能從馬會網站偵測到任何過往本地賽日。")

    # Fetch all races across discovered meetings concurrently (polite 6 workers)
    jobs = []
    for date_slash, venue, rnos in discovered:
        for rno in rnos:
            jobs.append((date_slash, venue, rno))

    print(f"📥 共需抓取 {len(discovered)} 個賽日 / {len(jobs)} 場賽事（每場含賽果 + 分段時間）...", flush=True)
    race_results_by_meeting = {}
    done_cnt = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = {
            pool.submit(parse_race_result, d, v, rno): (d, v, rno)
            for (d, v, rno) in jobs
        }
        for fut in concurrent.futures.as_completed(futs):
            d, v, rno = futs[fut]
            done_cnt += 1
            try:
                res = fut.result()
                race_results_by_meeting.setdefault((d, v), []).append(res)
            except Exception as e:
                print(f"  ⚠️ 略過 {d} {v} R{rno}: {e}", flush=True)
            if done_cnt % 40 == 0 or done_cnt == len(jobs):
                print(f"  ⏳ 進度：{done_cnt}/{len(jobs)} 場...", flush=True)

    # Sort meetings chronologically oldest -> newest so next-start validation is strictly leak-free
    ordered_keys = sorted(race_results_by_meeting.keys(), key=lambda kv: kv[0])

    # Build clean horse_styles memory across the full historical window
    styles = {}
    track_groups = {
        "ST_AWT": _new_track_bucket("沙田 泥地 (全天候)"),
        "ST_TURF": _new_track_bucket("沙田 草地 (全賽道)"),
        "HV_TURF": _new_track_bucket("跑馬地 草地 (全賽道)"),
    }
    course_buckets = {}
    pace_buckets = {
        "slow": {"label": "偏慢步速 (≤2 匹早段前4)", "races": 0, "frontWins": 0, "closerWins": 0},
        "normal": {"label": "正常步速 (3–4 匹)", "races": 0, "frontWins": 0, "closerWins": 0},
        "fast": {"label": "偏快搶放 (≥5 匹早段搶前)", "races": 0, "frontWins": 0, "closerWins": 0},
    }

    # Chronological next-start sectional closing-speed tracker (zero lookahead!)
    prev_run_by_horse = {}
    sec_eval = {
        "top2CloseAll": {"label": "上仗末段400m全場前2快（所有馬）", "runs": 0, "wins": 0, "places": 0, "winRet": 0.0, "plaRet": 0.0},
        "hiddenClosers": {"label": "隱藏黑馬：上仗跑第4–9名但末段前2快", "runs": 0, "wins": 0, "places": 0, "winRet": 0.0, "plaRet": 0.0},
        "posGain3": {"label": "上仗最後400m連過≥3匹（追勢強）", "runs": 0, "wins": 0, "places": 0, "winRet": 0.0, "plaRet": 0.0},
        "baseline": {"label": "對照組：其餘有分段紀錄之再出馬", "runs": 0, "wins": 0, "places": 0, "winRet": 0.0, "plaRet": 0.0},
    }

    total_races = 0
    total_runners = 0
    meeting_list_meta = []
    recent_blackbook = []

    for m_idx, (date_slash, venue) in enumerate(ordered_keys):
        races_raw = sorted(race_results_by_meeting[(date_slash, venue)], key=lambda x: x["raceNo"])
        date_iso = date_slash.replace("/", "-")
        venue_zh = "沙田日賽 (ST)" if venue == "ST" else "跑馬地夜賽 (HV)"
        is_recent_window = m_idx >= max(0, len(ordered_keys) - 4)

        meeting_obj = {
            "meetingId": f"{venue}_{date_iso.replace('-', '')}",
            "date": date_iso,
            "venue": venue_zh,
            "venueCode": venue,
            "races": [],
        }

        for rr in races_raw:
            runners = rr.get("runners") or []
            if not runners:
                continue
            total_races += 1
            total_runners += len(runners)

            # Build meeting race object for horse_styles update
            meeting_obj["races"].append(
                {
                    "raceNo": rr["raceNo"],
                    "raceClass": rr["raceClass"],
                    "classLabel": rr["classLabel"],
                    "distance": rr["distance"],
                    "surface": rr["surface"],
                    "course": rr["course"],
                    "going": rr["going"],
                    "horses": runners,
                }
            )

            winner = next((rn for rn in runners if rn.get("finishPos") == 1), None)
            if winner:
                is_awt = rr["surface"] == "泥地"
                gkey = "ST_AWT" if is_awt else ("ST_TURF" if venue == "ST" else "HV_TURF")
                _record_track_bucket(track_groups[gkey], winner, runners)

                ckey = f"{venue}_{rr['surface']}_{rr['course']}"
                clabel = f"{'沙田' if venue == 'ST' else '跑馬地'} {rr['surface']} ({rr['course']})"
                if ckey not in course_buckets:
                    course_buckets[ckey] = _new_track_bucket(clabel)
                _record_track_bucket(course_buckets[ckey], winner, runners)

                # Pace scenario based on runners' known PRIOR style (leak-free when >=4 horses known)
                prior_front = sum(
                    1
                    for rn in runners
                    if prev_run_by_horse.get(rn["name"], {}).get("style") in ("前領", "前置")
                )
                prior_known = sum(1 for rn in runners if rn["name"] in prev_run_by_horse)
                if prior_known >= max(5, len(runners) // 2):
                    pk = "slow" if prior_front <= 2 else ("fast" if prior_front >= 5 else "normal")
                    pace_buckets[pk]["races"] += 1
                    w_st = winner.get("actualRunStyle")
                    if w_st in ("前領", "前置"):
                        pace_buckets[pk]["frontWins"] += 1
                    elif w_st == "後上":
                        pace_buckets[pk]["closerWins"] += 1

            # Evaluate next-start sectional closing-speed ROI (strictly using prior race!)
            win_divs = rr.get("dividends", {}).get("win", {})
            pla_divs = rr.get("dividends", {}).get("place", {})
            for rn in runners:
                name = rn["name"]
                prev = prev_run_by_horse.get(name)
                if prev and prev.get("closeRank") is not None and rn.get("finishPos") is not None:
                    is_win = rn["finishPos"] == 1
                    is_pla = rn["finishPos"] <= 3
                    w_ret = float(win_divs.get(rn["no"]) or ((rn.get("officialWinOdds") or 0) * 10.0)) if is_win else 0.0
                    p_ret = float(pla_divs.get(rn["no"]) or 0.0) if is_pla else 0.0

                    matched_any = False
                    if prev["closeRank"] <= 2:
                        matched_any = True
                        b = sec_eval["top2CloseAll"]
                        b["runs"] += 1
                        b["wins"] += int(is_win)
                        b["places"] += int(is_pla)
                        b["winRet"] += w_ret
                        b["plaRet"] += p_ret
                        if prev.get("finishPos") and 4 <= prev["finishPos"] <= 9:
                            hb = sec_eval["hiddenClosers"]
                            hb["runs"] += 1
                            hb["wins"] += int(is_win)
                            hb["places"] += int(is_pla)
                            hb["winRet"] += w_ret
                            hb["plaRet"] += p_ret
                    if prev.get("posGain") is not None and prev["posGain"] >= 3:
                        matched_any = True
                        gb = sec_eval["posGain3"]
                        gb["runs"] += 1
                        gb["wins"] += int(is_win)
                        gb["places"] += int(is_pla)
                        gb["winRet"] += w_ret
                        gb["plaRet"] += p_ret
                    if not matched_any:
                        bb = sec_eval["baseline"]
                        bb["runs"] += 1
                        bb["wins"] += int(is_win)
                        bb["places"] += int(is_pla)
                        bb["winRet"] += w_ret
                        bb["plaRet"] += p_ret

                # Record this race into prior-run state for future starts
                prev_run_by_horse[name] = {
                    "date": date_iso,
                    "style": rn.get("actualRunStyle"),
                    "finishPos": rn.get("finishPos"),
                    "closeRank": rn.get("closeRank"),
                    "last400": rn.get("last400"),
                    "posGain": rn.get("posGain"),
                }

                # Collect recent Blackbook hidden closers from most recent 4 racedays
                if (
                    is_recent_window
                    and rn.get("finishPos") is not None
                    and 4 <= rn["finishPos"] <= 8
                    and rn.get("closeRank") is not None
                    and rn["closeRank"] <= 2
                ):
                    recent_blackbook.append(
                        {
                            "name": name,
                            "date": date_iso,
                            "venue": venue,
                            "raceNo": rr["raceNo"],
                            "classLabel": rr["classLabel"],
                            "distance": rr["distance"],
                            "surface": rr["surface"],
                            "finishPos": rn["finishPos"],
                            "runningPos": rn["runningPos"],
                            "last400": rn.get("last400"),
                            "last200": rn.get("last200"),
                            "closeRank": rn.get("closeRank"),
                            "posGain": rn.get("posGain"),
                            "odds": rn.get("officialWinOdds"),
                            "resultUrl": f"{LOCALRESULTS_ZH_BASE}?racedate={date_slash}&Racecourse={venue}&RaceNo={rr['raceNo']}",
                        }
                    )

        _merge_meeting_into_styles(styles, meeting_obj)
        meeting_list_meta.append(
            {"date": date_iso, "venue": venue, "venueZh": venue_zh, "races": len(meeting_obj["races"])}
        )

    # Deduplicate blackbook keeping most recent run per horse (newest first)
    seen_bb = set()
    blackbook_clean = []
    for item in reversed(recent_blackbook):
        if item["name"] not in seen_bb:
            seen_bb.add(item["name"])
            blackbook_clean.append(item)
    blackbook_clean = blackbook_clean[:20]

    # Finalize sectional ROI stats
    sec_final = {}
    for k, b in sec_eval.items():
        n = b["runs"] or 1
        stake = b["runs"] * 10.0
        sec_final[k] = {
            "label": b["label"],
            "runs": b["runs"],
            "wins": b["wins"],
            "places": b["places"],
            "winRate": round(b["wins"] / n * 100.0, 1),
            "placeRate": round(b["places"] / n * 100.0, 1),
            "winROI": round((b["winRet"] - stake) / stake * 100.0, 1) if stake > 0 else 0.0,
            "placeROI": round((b["plaRet"] - stake) / stake * 100.0, 1) if stake > 0 else 0.0,
        }

    pace_final = {}
    for k, b in pace_buckets.items():
        n = b["races"] or 1
        pace_final[k] = {
            "label": b["label"],
            "races": b["races"],
            "frontWinRate": round(b["frontWins"] / n * 100.0, 1),
            "closerWinRate": round(b["closerWins"] / n * 100.0, 1),
            "frontWins": b["frontWins"],
            "closerWins": b["closerWins"],
        }

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    track_bias = {
        "generatedAt": now_str,
        "version": "v4.2.3",
        "meetingsCount": len(ordered_keys),
        "dateRange": {
            "from": ordered_keys[0][0].replace("/", "-"),
            "to": ordered_keys[-1][0].replace("/", "-"),
        },
        "totalRaces": total_races,
        "totalRunners": total_runners,
        "uniqueHorses": len(styles),
        "meetings": list(reversed(meeting_list_meta)),
        "tracks": {k: _finalize_track_bucket(v) for k, v in track_groups.items()},
        "courses": [
            _finalize_track_bucket(v)
            for _, v in sorted(course_buckets.items(), key=lambda kv: -kv[1]["races"])
            if v["races"] >= 5
        ],
        "paceStats": pace_final,
        "sectionalValidation": sec_final,
        "blackbookClosers": blackbook_clean,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "horse_styles.json").write_text(
        json.dumps(styles, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (DATA_DIR / "track_bias.json").write_text(
        json.dumps(track_bias, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # Write human-readable Markdown summary
    md = [
        "# 香港賽馬 AI · 今季過往賽日大數據實戰統計（沿途走位 × 分段時間）",
        "",
        f"- 更新時間：`{now_str}`",
        f"- 統計範圍：**{track_bias['dateRange']['from']} ～ {track_bias['dateRange']['to']}**（共 **{track_bias['meetingsCount']} 個賽日 / {total_races} 場賽事 / {len(styles)} 匹現役馬記憶庫**）",
        "",
        "## 一、主要場地偏向（頭馬真實跑法 & 檔位勝率）",
        "| 場地 | 場數 | 前領/前置頭馬 | 居中頭馬 | 後上頭馬 | 內檔(1-5) | 中檔(6-8) | 外檔(9-14) | 大熱勝率 / 位置率 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in ("ST_AWT", "ST_TURF", "HV_TURF"):
        t = track_bias["tracks"][k]
        md.append(
            f"| {t['label']} | {t['races']} | **{t['frontRate']}%** | {t['midRate']}% | {t['closerRate']}% "
            f"| {t['innerDrawRate']}% | {t['midDrawRate']}% | {t['outerDrawRate']}% | {t['favWinRate']}% / {t['favPlaceRate']}% |"
        )
    md += [
        "",
        "## 二、各跑道欄次細分（≥5 場）",
        "| 賽道欄次 | 場數 | 前領/前置 | 後上 | 內檔(1-5) | 外檔(9-14) | 大熱位置率 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for c in track_bias["courses"]:
        md.append(
            f"| {c['label']} | {c['races']} | {c['frontRate']}% | {c['closerRate']}% | {c['innerDrawRate']}% | {c['outerDrawRate']}% | {c['favPlaceRate']}% |"
        )
    md += [
        "",
        "## 三、分段末段時間「再出實戰」客觀驗證（零未來函數）",
        "| 訊號組別 | 樣本數 | 獨贏勝率 | 位置率 | 獨贏平注 ROI | 位置平注 ROI |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for k in ("top2CloseAll", "hiddenClosers", "posGain3", "baseline"):
        s = sec_final[k]
        md.append(
            f"| {s['label']} | {s['runs']} | {s['winRate']}% | {s['placeRate']}% | **{s['winROI']:+.1f}%** | **{s['placeROI']:+.1f}%** |"
        )
    md += [
        "",
        "## 四、近期「隱藏末段追馬」黑名單追蹤（近 4 賽日跑第 4–8 名但最後 400m 全場前 2 快）",
        "| 馬名 | 上仗日期 | 場次 | 班次/途程 | 名次 | 沿途走位 | 最後400m (全場排名) | 最後200m |",
        "|---|---|---|---|---:|---|---:|---:|",
    ]
    for bb in blackbook_clean[:15]:
        md.append(
            f"| {bb['name']} | {bb['date']} | {bb['venue']} R{bb['raceNo']} | {bb['classLabel']} {bb['distance']}m {bb['surface']} "
            f"| 第{bb['finishPos']} | {bb['runningPos']} | `{bb['last400']}s` (#{bb['closeRank']}) | `{bb['last200'] or '-'}s` |"
        )
    (DATA_DIR / "season_history_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return track_bias


class AnalyzerHTTPHandler(BaseHTTPRequestHandler):
    def _send_json(self, obj: dict, code: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str):
        if not path.exists():
            self.send_error(404, f"找不到檔案: {path.name}")
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, path: Path):
        self._send_file(path, "text/html; charset=utf-8")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path in ("/", "/index.html", "/hkjc_ai_analyzer_v4_2_1.html"):
            target = BASE_DIR / "index.html" if (BASE_DIR / "index.html").exists() else HTML_FILE
            return self._send_html(target)

        static_map = {
            "/manifest.json": ("manifest.json", "application/manifest+json; charset=utf-8"),
            "/sw.js": ("sw.js", "application/javascript; charset=utf-8"),
            "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
            "/icon-192.png": ("icon-192.png", "image/png"),
            "/icon-512.png": ("icon-512.png", "image/png"),
            "/data/latest.json": ("data/latest.json", "application/json; charset=utf-8"),
            "/data/backtest_summary.json": ("data/backtest_summary.json", "application/json; charset=utf-8"),
            "/data/backtest_report.md": ("data/backtest_report.md", "text/markdown; charset=utf-8"),
            "/data/track_bias.json": ("data/track_bias.json", "application/json; charset=utf-8"),
            "/data/horse_styles.json": ("data/horse_styles.json", "application/json; charset=utf-8"),
            "/data/season_history_report.md": ("data/season_history_report.md", "text/markdown; charset=utf-8"),
        }
        if parsed.path in static_map:
            fname, ctype = static_map[parsed.path]
            return self._send_file(BASE_DIR / fname, ctype)

        if parsed.path == "/api/health":
            return self._send_json(
                {
                    "ok": True,
                    "version": "v4.2.3",
                    "server": "hkjc_server.py",
                    "hasLatest": (DATA_DIR / "latest.json").exists(),
                    "hasBacktest": (DATA_DIR / "backtest_summary.json").exists(),
                    "hasTrackBias": (DATA_DIR / "track_bias.json").exists(),
                }
            )

        if parsed.path == "/api/latest":
            latest = DATA_DIR / "latest.json"
            if not latest.exists():
                return self._send_json({"ok": False, "error": "尚未有本機快取賽事檔案"}, 404)
            return self._send_json(
                {"ok": True, "meeting": json.loads(latest.read_text(encoding="utf-8"))}
            )

        if parsed.path == "/api/fetch":
            try:
                date_opt = (qs.get("date") or [None])[0] or None
                venue_opt = (qs.get("venue") or [None])[0] or None
                stage = int((qs.get("stage") or ["0"])[0] or 0)
                lock_bl = (qs.get("lock") or ["0"])[0] in ("1", "true", "yes")
                meeting = fetch_full_meeting(
                    date_opt=date_opt,
                    venue_opt=venue_opt,
                    stage=stage,
                    lock_baseline=lock_bl,
                )
                return self._send_json({"ok": True, "meeting": meeting})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 500)

        if parsed.path == "/api/results":
            try:
                date_opt = (qs.get("date") or [None])[0] or None
                venue_opt = (qs.get("venue") or [None])[0] or None
                meeting, summary = fetch_meeting_results(date_opt=date_opt, venue_opt=venue_opt)
                return self._send_json({"ok": True, "meeting": meeting, "summary": summary})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 500)

        self.send_error(404, "Not Found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/baseline":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                meeting_id = body.get("meetingId")
                odds = body.get("odds") or {}
                if not meeting_id or not isinstance(odds, dict):
                    return self._send_json({"ok": False, "error": "缺少 meetingId 或 odds"}, 400)
                path = save_baseline_map(meeting_id, odds)
                return self._send_json({"ok": True, "saved": str(path), "count": len(odds)})
            except Exception as e:
                return self._send_json({"ok": False, "error": str(e)}, 500)
        self.send_error(404, "Not Found")

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[HKJC Server] {self.address_string()} - {fmt % args}\n")


def print_cli_summary(meeting: dict):
    print("=" * 66)
    print(f"🏇 {meeting['date']} {meeting['venue']} · {meeting['track']}")
    print(f"📌 狀態：{meeting['stageLabel']}")
    print(
        f"📊 共抓取 {meeting['totalRaces']} 場賽事"
        f"（其中 {meeting.get('oddsOpenRaces', 0)} 場已取得馬會實時獨贏／位置賠率）"
    )
    print("-" * 66)
    movers = []
    for r in meeting["races"]:
        pace = r.get("paceSummary") or {}
        pace_tag = f"｜{pace.get('label', '')}" if pace else ""
        print(
            f"  R{r['raceNo']:02d} {r.get('postTime',''):5s} {r['classLabel']} {r['distance']}m "
            f"{r['surface']}({r['course']}) — {r['name']}（{len(r['horses'])} 駒{pace_tag}）"
        )
        for h in r["horses"]:
            if h.get("earlyOdds") and h.get("winOdds") and h["earlyOdds"] > 0:
                drop = (h["earlyOdds"] - h["winOdds"]) / h["earlyOdds"] * 100.0
                if drop >= 10.0:
                    movers.append((drop, r["raceNo"], h["no"], h["name"], h["earlyOdds"], h["winOdds"]))
    if movers:
        movers.sort(reverse=True)
        print("-" * 66)
        print("📉 隔夜落飛異動 Top 5：")
        for drop, rno, hno, name, eo, wo in movers[:5]:
            flag = "🔥" if drop >= 20 else "  "
            print(f"  {flag} R{rno:02d} #{hno:02d} {name}：{eo:.1f} → {wo:.1f} (-{drop:.1f}%)")
    print("=" * 66)
    print(f"💾 已儲存 JSON：{DATA_DIR / 'latest.json'}")


def print_results_summary(meeting: dict, summary: dict):
    print("=" * 66)
    print(f"🏁 官方賽果核對完成：{meeting['date']} {meeting['venue']}（共 {len(meeting['races'])} 場）")
    print("-" * 66)
    for r in meeting["races"]:
        top3 = sorted(
            [h for h in r["horses"] if h.get("finishPos") in (1, 2, 3)],
            key=lambda x: x["finishPos"],
        )
        t3_str = " ｜ ".join(
            f"第{h['finishPos']} #{h['no']}{h['name']}({h['draw']}檔/{h.get('actualRunStyle','')}/{h.get('officialWinOdds','')}倍)"
            for h in top3
        )
        print(f"  R{r['raceNo']:02d} {r['classLabel']} {r['distance']}m {r['surface']}：{t3_str}")
    t = summary["totals"]
    print("-" * 66)
    print(
        f"📈 累計回測進度：{t['completedMeetings']}/3 賽日（{t['totalRaces']} 場）｜"
        f"非五班 Top-1 獨贏 {t['top1Wins']}/{t['nonClass5Races']} (ROI {t['top1WinROI']:+.1f}%)｜"
        f"位置 {t['top1Places']}/{t['nonClass5Races']} (ROI {t['top1PlaceROI']:+.1f}%)"
    )
    print(f"📄 已輸出覆盤報告：{DATA_DIR / 'backtest_report.md'}")
    print("=" * 66)


def print_backfill_summary(tb: dict):
    print("=" * 72)
    print(
        f"📚 今季歷史回溯完成：{tb['dateRange']['from']} ～ {tb['dateRange']['to']} "
        f"（{tb['meetingsCount']} 個賽日 / {tb['totalRaces']} 場 / {tb['uniqueHorses']} 匹馬記憶庫）"
    )
    print("-" * 72)
    for k in ("ST_AWT", "ST_TURF", "HV_TURF"):
        t = tb["tracks"][k]
        print(
            f"  🏟️ {t['label']:14s} ({t['races']:3d}場)："
            f"前領/前置 {t['frontRate']:4.1f}%｜居中 {t['midRate']:4.1f}%｜後上 {t['closerRate']:4.1f}% ｜ "
            f"內檔 {t['innerDrawRate']:4.1f}% / 外檔 {t['outerDrawRate']:4.1f}% ｜ 大熱位率 {t['favPlaceRate']:4.1f}%"
        )
    print("-" * 72)
    print("⚡ 上仗末段 400m 分段「再出實戰」驗證（零未來函數）：")
    for k in ("top2CloseAll", "hiddenClosers", "posGain3", "baseline"):
        s = tb["sectionalValidation"][k]
        print(
            f"  • {s['label']}（{s['runs']}匹）："
            f"勝率 {s['winRate']:4.1f}%｜位置 {s['placeRate']:4.1f}%｜獨贏 ROI {s['winROI']:+6.1f}%｜位置 ROI {s['placeROI']:+6.1f}%"
        )
    print("=" * 72)
    print(f"💾 已儲存：{DATA_DIR / 'horse_styles.json'}")
    print(f"💾 已儲存：{DATA_DIR / 'track_bias.json'}")
    print(f"📄 已輸出：{DATA_DIR / 'season_history_report.md'}")


def main():
    parser = argparse.ArgumentParser(description="香港賽馬 AI 統一分析器 v4.2.3 本機自動抓取與伺服器")
    parser.add_argument("--fetch", action="store_true", help="抓取賽前官方排位與實時賠率（供排程使用）")
    parser.add_argument("--results", action="store_true", help="抓取賽後馬會官方賽果、沿途走位、派彩並更新累計回測報告")
    parser.add_argument("--backfill", type=int, default=0, metavar="N", help="回溯抓取今季最近 N 個香港本地賽日（含分段時間）並生成 horse_styles.json 與 track_bias.json")
    parser.add_argument("--allow-pending", action="store_true", help="若目標賽日尚未完場／未公佈賽果，優雅結束（exit 0，供定時排程用）")
    parser.add_argument("--stage", type=int, choices=[0, 1, 2], default=0, help="1=階段一鎖定早盤基準, 2=階段二比對臨場賠率")
    parser.add_argument("--date", type=str, default=None, help="指定賽事日期 (YYYY-MM-DD)，預設自動偵測最新本地賽日")
    parser.add_argument("--venue", type=str, default=None, help="指定場地 (ST 或 HV)")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="伺服器監聽位址 (預設 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="伺服器埠號 (預設 8787)")
    args = parser.parse_args()

    if args.backfill and args.backfill > 0:
        tb = backfill_season_history(max_meetings=args.backfill)
        print_backfill_summary(tb)
        return

    if args.results:
        try:
            meeting, summary = fetch_meeting_results(date_opt=args.date, venue_opt=args.venue)
            print_results_summary(meeting, summary)
        except RuntimeError as e:
            if args.allow_pending:
                print(f"⏳ {e}（已設定 --allow-pending，略過此次賽後核對）")
                return
            raise
        return

    if args.fetch:
        meeting = fetch_full_meeting(date_opt=args.date, venue_opt=args.venue, stage=args.stage)
        print_cli_summary(meeting)
        return

    server = ThreadingHTTPServer((args.host, args.port), AnalyzerHTTPHandler)
    print("=" * 66)
    print("🏇 香港賽馬 AI 統一分析器 v4.2.3 本機自動抓取伺服器已啟動")
    print(f"🌐 請用瀏覽器開啟： http://{args.host}:{args.port}/")
    print(f"📂 數據儲存目錄：   {DATA_DIR}")
    print("按 Ctrl+C 停止伺服器")
    print("=" * 66)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止伺服器。")
        server.server_close()


if __name__ == "__main__":
    main()

