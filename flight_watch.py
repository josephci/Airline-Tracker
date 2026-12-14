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
MAX_HOURS = 8        # 去程連轉機超過幾多個鐘就唔考慮
MAX_STOPS = 1
TOP_N = 5            # email 頂部詳細列出幾個
OUT_WINDOW = (6, 11)    # 去程起飛時段（24 小時制，包頭包尾）：06:00–11:59；設 None 就唔限
RET_WINDOW = (12, 18)   # 回程起飛時段：12:00–18:59；設 None 就唔限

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


def _core_params(origin, dest):
    return {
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


def base_params(origin, dest):
    p = _core_params(origin, dest)
    if OUT_WINDOW:
        p["outbound_times"] = f"{OUT_WINDOW[0]},{OUT_WINDOW[1]}"
    if RET_WINDOW:
        p["return_times"] = f"{RET_WINDOW[0]},{RET_WINDOW[1]}"
    return p


def dep_of(f):
    legs = f.get("flights") or [{}]
    return ((legs[0].get("departure_airport") or {}).get("time") or "")[-5:]


def in_window(t, win):
    return win is None or (t[:2].isdigit() and win[0] <= int(t[:2]) <= win[1])


ERRORS = []


def cheapest(origin, dest):
    data = requests.get(API, params=base_params(origin, dest), timeout=60).json()
    if data.get("error"):
        ERRORS.append(f"{origin}→{dest}: {data['error']}")
    flights = (data.get("best_flights") or []) + (data.get("other_flights") or [])
    flights = [
        f for f in flights
        if f.get("price")
        and len(f.get("flights", [])) - 1 <= MAX_STOPS
        and f.get("total_duration", 0) <= MAX_HOURS * 60
        and in_window(dep_of(f), OUT_WINDOW)
    ]
    if not flights:
        return None
    link = (data.get("search_metadata") or {}).get("google_flights_url", "")
    ins = data.get("price_insights") or {}
    typ = ins.get("typical_price_range") or [None, None]

    def pack(f):
        legs = f.get("flights", [])
        return {
            "price": f["price"],
            "airline": "/".join(dict.fromkeys(l.get("airline", "?") for l in legs)),
            "stops": max(len(legs) - 1, 0),
            "hours": round(f.get("total_duration", 0) / 60, 1),
            "level": ins.get("price_level") or "",   # Google 自己嘅判斷：low / typical / high
            "typ_low": typ[0],
            "typ_high": typ[1],
            "dep": ((legs[0].get("departure_airport") or {}).get("time") or "")[-5:],
            "link": link,
            "token": f.get("departure_token"),
        }

    best = pack(min(flights, key=lambda x: x["price"]))
    nonstop = [f for f in flights if len(f.get("flights", [])) == 1]
    if nonstop:
        best["direct"] = pack(min(nonstop, key=lambda x: x["price"]))
        best["direct"]["level"] = ""   # Google 嘅偏高/偏低係針對最平嗰班，唔適用直飛
    else:
        best["direct"] = None
    return best


def return_leg(origin, dest, token):
    params = base_params(origin, dest)
    params["departure_token"] = token
    data = requests.get(API, params=params, timeout=60).json()
    fl = (data.get("best_flights") or []) + (data.get("other_flights") or [])
    fl = [f for f in fl if f.get("price") and in_window(dep_of(f), RET_WINDOW)]
    if not fl:
        return None
    f = min(fl, key=lambda x: x["price"])
    legs = f.get("flights", [])
    return {
        "price": f["price"],
        "airline": "/".join(dict.fromkeys(l.get("airline", "?") for l in legs)),
        "dep": ((legs[0].get("departure_airport") or {}).get("time") or "")[-5:],
        "stops": max(len(legs) - 1, 0),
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


LEVEL = {"low": "🟢偏低", "typical": "🟡一般", "high": "🔴偏高"}


LCC_KEYS = ("快運", "酷航", "虎航", "樂桃", "捷星")   # 廉航關鍵字，價錢通常未包寄艙行李


def flags(r):
    out = []
    dep = r.get("dep") or ""
    if dep[:2].isdigit() and (int(dep[:2]) < 7 or int(dep[:2]) >= 22):
        out.append("⚠️深夜/清早")
    if any(k in r["airline"] for k in LCC_KEYS):
        out.append("⚠️廉航或未計行李")
    return " ".join(out)


def card(price, route, r, reasons):
    n = ADULTS + CHILDREN
    prev = r.get("prev")
    chg = ""
    if prev is not None and prev != price:
        chg = f"較上次 ▼{prev - price:,}" if price < prev else f"較上次 ▲{price - prev:,}"
    ret = r.get("ret")
    note = f"｜配此回程實價 {ret['price']:,}" if ret and ret["price"] != price else ""
    retline = (
        f'<div style="font-size:13px;opacity:.7">回程 {ret["dep"]} 起飛 {ret["airline"]} {flags(ret)}{note}</div>'
        if ret else ""
    )
    stops = "直飛" if r["stops"] == 0 else f"{r['stops']}轉"
    why = " ".join("🔔" + x for x in reasons)
    link = f'<a href="{r["link"]}">開 Google Flights</a>' if r["link"] else ""
    return (
        '<div style="border:1px solid rgba(128,128,128,.4);border-radius:10px;'
        'padding:10px 12px;margin:8px 0">'
        f'<div><b style="font-size:20px">{price:,}</b> '
        f'<span style="opacity:.7">約 {price // n:,}/人 {LEVEL.get(r["level"], "")} {chg}</span></div>'
        f'<div style="font-size:16px;margin:2px 0">{route}｜{r["airline"]}｜{stops} {r["hours"]}h</div>'
        f'<div style="font-size:13px;opacity:.7">去程 {r["dep"]} 起飛 {flags(r)} {why} {link}</div>'
        f'{retline}'
        '</div>'
    )


def by_dest(results):
    n = ADULTS + CHILDREN
    groups = {}
    for p, rt, r, _ in results:
        groups.setdefault(rt.split("→")[1], []).append((p, rt, r))
    lines = []
    for dest, items in sorted(groups.items(), key=lambda kv: min(i[0] for i in kv[1])):
        p, rt, r = min(items, key=lambda i: i[0])
        stops = "直飛" if r["stops"] == 0 else f"{r['stops']}轉"
        directs = [(i[2]["direct"]["price"], i[1]) for i in items if i[2]["direct"]]
        dtxt = ""
        if directs:
            dp, drt = min(directs)
            dtxt = f"｜直飛最平 {dp:,}（{drt.split('→')[0]}）"
        lines.append(
            f"<div style='font-size:14px'>{dest}｜{p:,}（{p // n:,}/人）"
            f"{rt.split('→')[0]}出發 {stops}{dtxt}</div>"
        )
    return lines


def main():
    hist = load_history()   # 必須喺寫入今次結果之前讀
    today = dt.date.today()
    results = []
    missing = []
    for o, oname in ORIGINS.items():
        for d, dname in DESTS.items():
            route = f"{oname}→{dname}"
            try:
                r = cheapest(o, d)
            except Exception as e:
                print(f"失敗 {route}: {e}")
                continue
            if not r:
                missing.append(route)
                continue
            reasons = []
            if r["level"] == "low":
                reasons.append("Google 標示偏低")
            past = hist.get(route, [])
            r["prev"] = int(past[-1]) if past else None
            r["o"], r["d"] = o, d
            if len(past) >= MIN_HISTORY and r["price"] <= min(past):
                reasons.append("歷史新低")
            results.append((r["price"], route, r, reasons))

    results.sort(key=lambda x: x[0])
    save_history([
        [today.isoformat(), route, r["price"], r["level"], r["typ_low"], r["typ_high"]]
        for _, route, r, _ in results
    ])

    for _, route, r, _ in results[:TOP_N]:   # 頭幾名先補查回程時間
        if r.get("token"):
            try:
                r["ret"] = return_leg(r["o"], r["d"], r["token"])
            except Exception as e:
                print(f"回程查詢失敗 {route}: {e}")

    days_left = (dt.date.fromisoformat(OUT_DATE) - today).days
    alerts = [x for x in results if x[3]]
    deadline = days_left <= DEADLINE_DAYS

    wtxt = ""
    if OUT_WINDOW and RET_WINDOW:
        wtxt = f"｜去程 {OUT_WINDOW[0]}–{OUT_WINDOW[1] + 1} 時、回程 {RET_WINDOW[0]}–{RET_WINDOW[1] + 1} 時起飛"
    head = f"{ADULTS}大{CHILDREN}小｜{OUT_DATE}~{RET_DATE}｜距出發 {days_left} 日｜{CURRENCY} 全家來回{wtxt}"
    cnt = lambda k: sum(1 for _, _, r, _ in results if r["level"] == k)
    verdict = f"Google 判斷（整體）：🔴偏高 {cnt('high')}｜🟡一般 {cnt('typical')}｜🟢偏低 {cnt('low')} 條路線"
    parts = [
        f"<div style='font-size:14px;opacity:.8'>{head}</div>",
        f"<div style='font-size:13px;opacity:.7'>{verdict}</div>",
    ]
    if deadline:
        parts.append(f"<div>⏰ 離出發只剩 {days_left} 日，已到最後購買期限。</div>")
    parts += [card(*x) for x in results[:TOP_N]]
    parts.append("<div style='margin-top:12px;font-size:13px;opacity:.7'>各目的地最平（澳門、香港合計）</div>")
    parts += by_dest(results)
    if missing:
        parts.append(f"<div style='font-size:13px;opacity:.7'>冇符合時段／條件：{'、'.join(missing)}</div>")
    if results[TOP_N:]:
        parts.append("<div style='margin-top:12px;font-size:13px;opacity:.7'>其他選擇</div>")
        parts += [
            f"<div style='font-size:14px'>{rt}｜{p:,}（{p // (ADULTS + CHILDREN):,}/人）｜{r['airline']}｜"
            f"{'直飛' if r['stops'] == 0 else str(r['stops']) + '轉'}</div>"
            for p, rt, r, _ in results[TOP_N:]
        ]
    parts.append("<div style='margin-top:12px;font-size:13px;opacity:.7'>各路線最平直飛</div>")
    for p, rt, r, _ in sorted(results, key=lambda x: (x[2]["direct"] is None, (x[2]["direct"] or {}).get("price", 0))):
        d = r["direct"]
        text = (
            f"{d['price']:,}（{d['price'] // (ADULTS + CHILDREN):,}/人）｜{d['airline']}｜{d['dep']} 起飛 {flags(d)}"
            if d else "暫無直飛"
        )
        parts.append(f"<div style='font-size:14px'>{rt}｜{text}</div>")
    body = "".join(parts)
    print(head)
    for p, rt, r, rs in results:
        print(p, rt, r["airline"], r["stops"], r["hours"], r["level"], rs)

    if not results:
        errs = "<br>".join(dict.fromkeys(ERRORS)) or "冇錯誤訊息（所有路線都冇符合條件嘅班次）"
        body = (
            f"<div><b>今次冇搵到任何符合條件嘅班次。</b></div>"
            f"<div style='font-size:13px;margin-top:8px'>API 訊息：<br>{errs}</div>"
            f"<div style='font-size:13px;margin-top:8px'>可嘗試：放寬 OUT_WINDOW／RET_WINDOW，或設為 None。</div>"
        )
        subject = "⚠️ 機票監察｜今次冇結果"
    elif alerts:
        best = results[0]
        subject = f"🔔 機票可以買｜{alerts[0][1]} {alerts[0][0]}"
    elif deadline:
        best = results[0]
        subject = f"⏰ 機票最後期限｜最平 {best[1]} {best[0]}"
    else:
        best = results[0]
        subject = f"機票監察｜最平 {best[1]} {best[0]}（未係買入時機）"

    if DRY_RUN:
        print("\n[DRY_RUN] subject:", subject)
        return
    msg = MIMEText(body, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = os.environ["MAIL_USER"]
    msg["To"] = os.environ["MAIL_TO"]
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(os.environ["MAIL_USER"], os.environ["MAIL_PASS"])
        s.send_message(msg)


if __name__ == "__main__":
    main()
