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


def http_get_text(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(url, headers=WEB_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw.decode("utf-8", errors="ignore")


def gql_fetch_odds(date_iso: str, venue_code: str, race_no: int) -> dict:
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
    req = urllib.request.Request(GQL_ENDPOINT, data=payload, headers=GQL_HEADERS)
    with urllib.request.urlopen(req, timeout=12) as resp:
        raw = resp.read()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        body = json.loads(raw.decode("utf-8"))

    result = {
        "win": {},
        "pla": {},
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
            val_str = str(node.get("oddsValue") or "").strip()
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


def discover_active_meeting(date_opt: str = None, venue_opt: str = None) -> tuple:
    """
    Discover active local HK meeting date (YYYY/MM/DD), venue (ST/HV), and race numbers
    from HKJC's official Chinese RaceCard entry page.
    """
    if date_opt:
        date_slash = date_opt.replace("-", "/")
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
    if not matches and date_opt and venue_opt:
        # Fallback: scan RaceNo links on specified page
        rnos = sorted(
            set(int(x) for x in re.findall(r"RaceNo=(\d+)", page, re.IGNORECASE))
        )
        return date_opt.replace("-", "/"), venue_opt.upper(), rnos or [1]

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
    if date_opt:
        target_dt = date_opt.replace("-", "/")
        for k in grouped:
            if k[0] == target_dt and (not venue_opt or k[1] == venue_opt.upper()):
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
    Compute a transparent 0-100 baseline Tips Index from official HKJC form & rating signals
    (used when external newspaper tips are not merged).
    """
    score = 52.0
    # 1. Recent 6 runs form trend (most recent run weighted highest)
    runs = [int(x) for x in re.findall(r"\d+", form or "") if 1 <= int(x) <= 14]
    if runs:
        # HKJC 6次近績 is chronological left->right (rightmost is most recent)
        recent = list(reversed(runs))[:3]
        weights = [1.0, 0.6, 0.35]
        for pos, w in zip(recent, weights):
            if pos == 1:
                score += 12.0 * w
            elif pos == 2:
                score += 8.5 * w
            elif pos == 3:
                score += 6.0 * w
            elif pos == 4:
                score += 3.5 * w
            elif pos <= 6:
                score += 1.0 * w
            else:
                score -= 2.0 * w
    # 2. Rating momentum
    if rating_delta > 0:
        score += min(6.0, rating_delta * 0.9)
    elif rating_delta < 0:
        score -= min(4.0, abs(rating_delta) * 0.4)
    # 3. Age / light-weight freshness
    if age and age <= 4:
        score += 3.5
    if weight and weight <= 120:
        score += 2.0
    # 4. Blend gently with live market consensus if odds are open (so tipsIndex stays well-calibrated)
    if win_odds and win_odds > 1.0 and all_win_odds:
        valid = [o for o in all_win_odds if o and o > 1.0]
        if valid:
            inv_sum = sum(1.0 / o for o in valid)
            prob = (1.0 / win_odds) / inv_sum if inv_sum else 0.0
            score = score * 0.55 + min(98.0, 35.0 + prob * 185.0) * 0.45
    if hot_fav:
        score += 3.0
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
        hot_set = odata.get("hotFavourite", set())
        if win_map:
            odds_open_races += 1
        if odata.get("lastUpdateTime"):
            latest_update = odata["lastUpdateTime"]

        all_win = list(win_map.values())
        for h in r["horses"]:
            hno = h["no"]
            w_odds = win_map.get(hno)
            p_odds = pla_map.get(hno)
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

    def _send_html(self, path: Path):
        if not path.exists():
            self.send_error(404, f"找不到檔案: {path.name}")
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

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
            return self._send_html(HTML_FILE)

        if parsed.path == "/api/health":
            return self._send_json(
                {
                    "ok": True,
                    "version": "v4.2.1",
                    "server": "hkjc_server.py",
                    "hasLatest": (DATA_DIR / "latest.json").exists(),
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
        f"（其中 {meeting['oddsOpenRaces']} 場已取得馬會實時獨贏／位置賠率）"
    )
    print("-" * 66)
    movers = []
    for r in meeting["races"]:
        print(
            f"  R{r['raceNo']:02d} {r['postTime']:5s} {r['classLabel']} {r['distance']}m "
            f"{r['surface']}({r['course']}) — {r['name']}（{len(r['horses'])} 駒）"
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


def main():
    parser = argparse.ArgumentParser(description="香港賽馬 AI 統一分析器 v4.2.1 本機自動抓取與伺服器")
    parser.add_argument("--fetch", action="store_true", help="直接執行單次抓取並輸出 JSON（供排程使用）")
    parser.add_argument("--stage", type=int, choices=[0, 1, 2], default=0, help="1=階段一鎖定早盤基準, 2=階段二比對臨場賠率")
    parser.add_argument("--date", type=str, default=None, help="指定賽事日期 (YYYY-MM-DD)，預設自動偵測最新本地賽日")
    parser.add_argument("--venue", type=str, default=None, help="指定場地 (ST 或 HV)")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="伺服器監聽位址 (預設 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="伺服器埠號 (預設 8787)")
    args = parser.parse_args()

    if args.fetch:
        meeting = fetch_full_meeting(date_opt=args.date, venue_opt=args.venue, stage=args.stage)
        print_cli_summary(meeting)
        return

    server = ThreadingHTTPServer((args.host, args.port), AnalyzerHTTPHandler)
    print("=" * 66)
    print("🏇 香港賽馬 AI 統一分析器 v4.2.1 本機自動抓取伺服器已啟動")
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
