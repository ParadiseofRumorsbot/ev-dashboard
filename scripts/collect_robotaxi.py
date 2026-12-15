"""
FSD·로보택시 수치 매일 수집 → Notion FSD 메트릭 DB에 새 기준일 행 추가.
(이후 sync-all.yml 이 robotaxi_data.json 으로 옮기고 deploy-pages.yml 이 배포)

출처
  - TxDMV 자율주행차 목록 API (Tesla Robotaxi, LLC)  → texas_dmv_registered / _model_y / _cybercab
  - robotaxitracker.com/?city=all (헤드리스 Chromium) → total_unsupervised · 도시별 *_unsupervised
  - tesla.com/fsd/safety (헤드리스 Chromium, 막히면 건너뜀) → cum_miles · daily_miles

판정
  - 직전 값(data/robotaxi_data.json)과 같으면 행을 만들지 않음 (cum_miles 제외)
  - 이상치는 보류하고 텔레그램으로 알림
환경변수: NOTION_TOKEN, NOTION_FSD_METRICS_DB_ID, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, DRY_RUN(=1 이면 쓰기·알림 없이 출력만)
"""
import json, os, re, sys, time, urllib.request
from datetime import datetime, timezone, timedelta

KST = timezone(timedelta(hours=9))
TODAY = datetime.now(KST).date()
TODAY_S = TODAY.isoformat()
MD = f"{TODAY.month}/{TODAY.day}"
DRY = os.environ.get("DRY_RUN") == "1"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
TXDMV = "https://txmccs.txdmv.gov/api/TruckStop/companies/81edcff1-8a6e-4ed0-be1f-60668515e223/automated-motor-vehicles?limit=100&offset={}"
TXDMV_PAGE = "https://txmccs.txdmv.gov/truckstop/companies/81edcff1-8a6e-4ed0-be1f-60668515e223/automated-motor-vehicles"

rows, held, errors = [], [], []


def http_json(url, data=None, headers=None, method=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})}, method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def num(s):
    return int(s.replace(",", "").rstrip("+"))


def short_date(iso):
    d = datetime.fromisoformat(iso).date()
    return f"{d.month}/{d.day}"


# ── 직전 값 ──
with open("data/robotaxi_data.json", encoding="utf-8") as f:
    prev = json.load(f)["metrics"]


def prev_of(key):
    m = prev.get(key)
    return (m["value"], short_date(m["date"])) if m else (None, None)


def add(key, value, unit, note, always=False):
    pv, _ = prev_of(key)
    if not always and pv == value:
        return
    rows.append({"key": key, "value": value, "unit": unit, "note": note})


# ── 1. TxDMV ──
def collect_txdmv():
    vins, offset = set(), 0
    while True:
        d = http_json(TXDMV.format(offset))
        vins.update(v["vin"] for v in d["vehicles"])
        offset += 100
        if offset >= d["total"] or not d["vehicles"]:
            break
    my = sum(v.startswith("7SAYGD") for v in vins)
    cc = sum(v.startswith("5YJAJE") for v in vins)
    other = sorted({v[:6] for v in vins if not v.startswith(("7SAYGD", "5YJAJE"))})
    total = len(vins)
    pv, pd = prev_of("texas_dmv_registered")
    if other:
        held.append(f"TX 등록: 새 VIN 접두어 {other} → TX 3키 보류")
        return
    if pv and (total < pv * 0.95 or total > pv * 1.5):
        held.append(f"TX 등록: {pv}→{total} 변화폭 이상 → TX 3키 보류")
        return
    if pv == total:
        return
    pmy, _ = prev_of("texas_dmv_model_y")
    pcc, _ = prev_of("texas_dmv_cybercab")
    sg = lambda n: f"{n:+,}"
    rows.append({"key": "texas_dmv_registered", "value": total, "unit": "대",
                 "note": f"TxDMV Tesla Robotaxi, LLC 차량 목록 {total:,}개 고유 VIN 직접 집계({TODAY_S}): Model Y {my:,} + Cybercab {cc:,}. "
                         f"직전 {pd} {pv:,}대 대비 {sg(total - pv)}. 등록 대수이며 실제 운행·30일 활성·트래커 전체와 별도. 출처: {TXDMV_PAGE}"})
    rows.append({"key": "texas_dmv_model_y", "value": my, "unit": "대",
                 "note": f"TxDMV 등록 VIN 차종별 직접 집계(VIN 7SAYGD). 직전 {pd} {pmy:,}대 대비 {sg(my - pmy)}. 실제 운행 대수 아님. {TODAY_S} 확인."})
    rows.append({"key": "texas_dmv_cybercab", "value": cc, "unit": "대",
                 "note": f"TxDMV 등록 VIN 차종별 직접 집계(VIN 5YJAJE). 직전 {pd} {pcc:,}대 대비 {sg(cc - pcc)}; 등록 합계 {total:,}대 중 {cc / total * 100:.1f}%. 실제 상업 운행·생산량 아님. {TODAY_S} 확인."})


# ── 2. robotaxitracker ──
def parse_tracker(text):
    """메인 영역 innerText → 전체·도시별·분해. 형식이 안 맞으면 ValueError."""
    t = text.replace("\r", "")
    m = re.search(r"In service · unsupervised\n([\d,]+)\n\+?([\d,]+) in 30 days", t)
    if not m:
        raise ValueError("'In service · unsupervised' 블록 없음")
    total, d30 = num(m.group(1)), num(m.group(2))
    road = re.search(r"Tracked fleet\n[\d,]+\n([\d,]+) on the road\n·\n([\d,]+)\nDMV only", t)
    plat = re.search(r"By platform\nCybercab\n([\d,]+)\n\d+%\nModel Y\n([\d,]+)", t)
    seg = re.search(r"every city\nAll\n(.*?)\nAll \d+ cities", t, re.S)
    if not seg:
        raise ValueError("도시 목록 블록 없음")
    lines = seg.group(1).split("\n")
    cities = {}
    for name, val in zip(lines[0::2], lines[1::2]):
        if not re.fullmatch(r"[\d,]+\+?", val):
            raise ValueError(f"도시 목록 형식 변경: {name!r} {val!r}")
        cities[name] = num(val)
    return {"total": total, "d30": d30,
            "road": num(road.group(1)) if road else None, "dmv_only": num(road.group(2)) if road else None,
            "cybercab": num(plat.group(1)) if plat else None, "model_y": num(plat.group(2)) if plat else None,
            "cities": cities}


def collect_tracker(page):
    page.goto("https://robotaxitracker.com/?city=all", wait_until="networkidle", timeout=90000)
    page.wait_for_selector("text=In service · unsupervised", timeout=60000)
    time.sleep(3)
    r = parse_tracker(page.inner_text("main"))
    pv, pd = prev_of("total_unsupervised")
    s = sum(r["cities"].values())
    if s != r["total"]:
        held.append(f"트래커: 도시 합 {s} ≠ 전체 {r['total']} → 트래커 키 보류")
        return
    if pv and not (pv * 0.5 <= r["total"] <= pv * 1.5):
        held.append(f"트래커: 전체 {pv}→{r['total']} 변화폭 이상 → 트래커 키 보류")
        return
    parts = []
    if r["road"] is not None:
        parts.append(f"도로 목격 {r['road']:,} + DMV 등록만 {r['dmv_only']:,}")
    if r["model_y"] is not None:
        parts.append(f"Model Y {r['model_y']:,} + Cybercab {r['cybercab']:,}")
    parts.append(f"30일 {r['d30']:+,}")
    add("total_unsupervised", r["total"], "대",
        f"현재 서비스 중 무감독(전 {len(r['cities'])}개 도시, 트래커 'In service · unsupervised') · " + " · ".join(parts)
        + f" · 직전 {pd} {pv:,}대 · robotaxitracker.com {MD}")
    for name, v in r["cities"].items():
        key = re.sub(r"\W+", "_", name.lower()).strip("_") + "_unsupervised"
        cpv, cpd = prev_of(key)
        tail = f"직전 {cpd} {cpv:,}대" if cpv is not None else "신규 도시"
        if cpv is None:
            held.append(f"트래커: 신규 도시 {name} {v}대 (새 키 {key} 로 반영)")
        add(key, v, "대", f"현재 서비스 중 · {tail} · robotaxitracker.com {MD}")


# ── 3. tesla.com/fsd/safety ──
def read_miles(page):
    txt = page.inner_text("body")
    vals = [num(x) for x in re.findall(r"\b\d{1,3}(?:,\d{3}){3}\b", txt)]
    return max(vals) if vals else None


def collect_tesla(page):
    resp = page.goto("https://www.tesla.com/fsd/safety", wait_until="networkidle", timeout=90000)
    if resp is None or resp.status != 200:
        # 서버 IP 는 평소 403(봇 차단) — 매일 알림이 가지 않게 출력만 하고, FSD 마일은 PC 예약 작업이 채움
        print(f"tesla.com/fsd/safety 응답 {resp.status if resp else '없음'} → FSD 마일 건너뜀")
        return
    time.sleep(5)
    a = read_miles(page)
    if not a:
        errors.append("tesla.com/fsd/safety 에서 누적 마일 숫자를 못 찾음 → 건너뜀")
        return
    time.sleep(20)
    b = read_miles(page)
    pv, pd = prev_of("cum_miles")
    days = (TODAY - datetime.fromisoformat(prev["cum_miles"]["date"]).date()).days or 1
    if pv and not (pv * 1e9 <= a <= pv * 1e9 + days * 150e6 + 0.01e9):
        held.append(f"FSD 누적: {pv}B→{a / 1e9:.2f}B 범위 밖 → 보류")
        return
    add("cum_miles", round(a / 1e9, 2), "B",
        f"공식 tesla.com/fsd/safety 직접 확인 ({MD}) · {a:,}마일 · 직전 {pd} {pv}B", always=True)
    if b and b > a:
        per_s = (b - a) / 20
        dm = round(per_s * 86400 / 1e6, 1)
        dpv, dpd = prev_of("daily_miles")
        add("daily_miles", dm, "M",
            f"마일/일 (공식 카운터 증가 속도 실측 {per_s:,.0f}/초, 20초 표본, {MD}) · 직전 {dpd} {dpv}M")


# ── Notion ──
NH = lambda: {"Authorization": f"Bearer {os.environ['NOTION_TOKEN']}", "Notion-Version": "2022-06-28",
              "Content-Type": "application/json"}


def notion_today_keys():
    db = os.environ["NOTION_FSD_METRICS_DB_ID"]
    body = {"page_size": 100, "filter": {"property": "기준일", "date": {"equals": TODAY_S}}}
    d = http_json(f"https://api.notion.com/v1/databases/{db}/query", json.dumps(body).encode(), NH(), "POST")
    return {"".join(t["plain_text"] for t in p["properties"]["항목"]["title"]) for p in d["results"]}


def notion_insert(r):
    db = os.environ["NOTION_FSD_METRICS_DB_ID"]
    body = {"parent": {"database_id": db}, "properties": {
        "항목": {"title": [{"text": {"content": r["key"]}}]},
        "값": {"number": r["value"]},
        "단위": {"select": {"name": r["unit"]}},
        "기준일": {"date": {"start": TODAY_S}},
        "비고": {"rich_text": [{"text": {"content": r["note"][:2000]}}]}}}
    http_json("https://api.notion.com/v1/pages", json.dumps(body, ensure_ascii=False).encode("utf-8"), NH(), "POST")


def telegram(msg):
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("텔레그램 설정 없음 — 알림 생략")
        return
    http_json(f"https://api.telegram.org/bot{tok}/sendMessage",
              json.dumps({"chat_id": chat, "text": msg}, ensure_ascii=False).encode("utf-8"),
              {"Content-Type": "application/json"}, "POST")


def main():
    try:
        collect_txdmv()
    except Exception as e:
        errors.append(f"TxDMV 수집 실패: {e}")
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            br = p.chromium.launch()
            ctx = br.new_context(user_agent=UA, locale="en-US", viewport={"width": 1400, "height": 1000})
            for fn in (collect_tracker, collect_tesla):
                try:
                    fn(ctx.new_page())
                except Exception as e:
                    errors.append(f"{fn.__name__} 실패: {type(e).__name__}: {str(e)[:200]}")
            br.close()
    except Exception as e:
        errors.append(f"브라우저 실행 실패: {e}")

    written = []
    if not DRY and rows:
        existing = notion_today_keys()
        for r in rows:
            if r["key"] in existing:
                continue
            notion_insert(r)
            written.append(r)
        # 다시 읽어 대조
        after = notion_today_keys()
        missing = [r["key"] for r in written if r["key"] not in after]
        if missing:
            errors.append(f"Notion 재조회에 없는 행: {missing}")

    print(f"기준일 {TODAY_S} · DRY_RUN={DRY}")
    for r in rows:
        pv, pd = prev_of(r["key"])
        mark = "쓰기" if r in written else ("후보" if DRY else "기존 있음")
        print(f"  [{mark}] {r['key']}: {pv} ({pd}) → {r['value']} {r['unit']}")
    for h in held:
        print("  [보류]", h)
    for e in errors:
        print("  [오류]", e)

    if (held or errors) and not DRY:
        telegram(f"🤖 FSD·로보택시 자동 갱신 {TODAY_S}\n반영 {len(written)}건\n"
                 + "\n".join(f"⏸ {h}" for h in held) + ("\n" if held and errors else "")
                 + "\n".join(f"⚠️ {e}" for e in errors))
    return 0


if __name__ == "__main__":
    sys.exit(main())
