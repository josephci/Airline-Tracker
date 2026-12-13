"""
家庭機票全自動監察：澳門/香港 -> 台灣/日本，固定日期。
每次跑：查價 -> 記錄到 history.csv -> 自動判斷要唔要買 -> email 通知。
需要環境變數：SERPAPI_KEY, MAIL_USER, MAIL_PASS (Gmail app password), MAIL_TO
本機測試可加 DRY_RUN=1（只印出，唔寄 email）。
"""
import csv
import datetime as dt
import os
import smtplib
from email.mime.text import MIMEText

import requests

# ===== 設定 =====
ADULTS = 4
CHILDREN = 1
CURRENCY = "HKD"
OUT_DATE, RET_DATE = "2027-03-24", "2027-03-29"
DEADLINE_DAYS = 45   # 離出發得返咁多日就提你買（經驗法則，唔係數據，可自己改）
MIN_HISTORY = 4      # 同一路線要有幾多次紀錄，先用「歷史新低」判斷
HISTORY = "history.csv"
DRY_RUN = bool(os.environ.get("DRY_RUN"))
MAX_HOURS = 8
MAX_STOPS = 1
TOP_N = 5

ORIGINS = {"MFM": "澳門", "HKG": "香港"}
DESTS = {
    "TPE,TSA": "台北",
    "KHH": "高雄",
    "RMQ": "台中",
    "NRT,HND": "東京",
    "KIX,ITM": "大阪",
    "FUK": "福岡",
    "OKA": "沖繩",
}
# ================

API = "https://serpapi.com/search.json"


def cheapest(origin, dest):
    params = {
        "engine": "google_flights",
        "departure_id": origin,
        "arrival_id": dest,
        "outbound_date": OUT_DATE,
        "return_date": RET_DATE,
        "type": 1,
        "adults": ADULTS,
        "children": CHILDREN,
        "currency": CURRENCY,
        "hl": "zh-TW",
        "api_key": os.environ["SERPAPI_KEY"],
    }
    data = requests.get(API, params=params, timeout=60).json()
    flights = (data.get("best_flights") or []) + (data.get("other_flights") or [])
    flights = [f for f in flights if f.get("price")]
    if not flights:
        return None
    f = min(flights, key=lambda x: x["price"])
    legs = f.get("flights", [])
    ins = data.get("price_insights") or {}
    typ = ins.get("typical_price_range") or [None, None]
    return {
        "price": f["price"],
        "airline": "/".join(dict.fromkeys(l.get("airline", "?") for l in legs)),
        "stops": max(len(legs) - 1, 0),
        "hours": round(f.get("total_duration", 0) / 60, 1),
        "level": ins.get("price_level") or "",   # Google 自己嘅判斷：low / typical / high
        "typ_low": typ[0],
        "typ_high": typ[1],
    }


def load_history():
    hist = {}
    if os.path.exists(HISTORY):
        with open(HISTORY, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                hist.setdefault(r["route"], []).append(float(r["price"]))
    return hist


def save_history(rows):
    new = not os.path.exists(HISTORY)
    with open(HISTORY, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["date", "route", "price", "level", "typ_low", "typ_high"])
        w.writerows(rows)


def main():
    hist = load_history()   # 必須喺寫入今次結果之前讀
    today = dt.date.today()
    results = []
    for o, oname in ORIGINS.items():
        for d, dname in DESTS.items():
            route = f"{oname}→{dname}"
            try:
                r = cheapest(o, d)
            except Exception as e:
                print(f"失敗 {route}: {e}")
                continue
            if not r:
                continue
            reasons = []
            if r["level"] == "low":
                reasons.append("Google 標示偏低")
            past = hist.get(route, [])
            if len(past) >= MIN_HISTORY and r["price"] <= min(past):
                reasons.append("歷史新低")
            results.append((r["price"], route, r, reasons))

    results.sort(key=lambda x: x[0])
    save_history([
        [today.isoformat(), route, r["price"], r["level"], r["typ_low"], r["typ_high"]]
        for _, route, r, _ in results
    ])

    days_left = (dt.date.fromisoformat(OUT_DATE) - today).days
    alerts = [x for x in results if x[3]]
    deadline = days_left <= DEADLINE_DAYS

    lines = [f"{ADULTS}大{CHILDREN}小｜{OUT_DATE}~{RET_DATE}｜距出發 {days_left} 日｜單位 {CURRENCY}", ""]
    for price, route, r, reasons in results[:15]:
        mark = "🔔" if reasons else "  "
        typ = f"（Google 一般價 {r['typ_low']}~{r['typ_high']}）" if r["typ_low"] else ""
        why = "｜" + "、".join(reasons) if reasons else ""
        lines.append(
            f"{mark}{price:>7}  {route}  {r['airline']}  "
            f"{'直飛' if r['stops'] == 0 else str(r['stops']) + '轉'}  {r['hours']}h  {typ}{why}"
        )
    if deadline:
        lines += ["", f"⏰ 離出發只剩 {days_left} 日，已到你設定嘅最後購買期限。"]
    body = "\n".join(lines)
    print(body)

    if not results:
        return
    best = results[0]
    if alerts:
        subject = f"🔔 機票可以買｜{alerts[0][1]} {alerts[0][0]}"
    elif deadline:
        subject = f"⏰ 機票最後期限｜最平 {best[1]} {best[0]}"
    else:
        subject = f"機票監察｜最平 {best[1]} {best[0]}（未係買入時機）"

    if DRY_RUN:
        print("\n[DRY_RUN] subject:", subject)
        return
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = os.environ["MAIL_USER"]
    msg["To"] = os.environ["MAIL_TO"]
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(os.environ["MAIL_USER"], os.environ["MAIL_PASS"])
        s.send_message(msg)


if __name__ == "__main__":
    main()
