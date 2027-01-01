import json
from collections import Counter
from datetime import datetime, timedelta, timezone
import requests

DATA_FILE = "stocks.json"
HEADERS = {"User-Agent": "Mozilla/5.0"}

# 非 28xx 的常見金融股代號，可視需要增補
FINANCE_EXTRA_CODES = {"5880", "5876", "6005", "6024"}

# 官方 OpenAPI 端點（免金鑰）
TWSE_URLS = {
    "val": "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL",
    "day": "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
    "rev": "https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
    "margin": "https://openapi.twse.com.tw/v1/opendata/t187ap17_L",
}

TPEX_URLS = {
    "val": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis",
    "day": "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes",
    "rev": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O",
    "margin": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap17_O",
}


def to_float(val):
    if val is None:
        return None
    s = str(val).replace(",", "").replace("%", "").strip()
    if s in ("", "-", "--", "N/A", "NaN"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def pick_field(row, exact_keys=(), contains_keys=()):
    for k in exact_keys:
        if k in row and row[k] not in (None, ""):
            return row[k]
    for sub in contains_keys:
        for k, v in row.items():
            if sub in k and v not in (None, ""):
                return v
    return None


def parse_period_num(val):
    if val is None:
        return 0
    digits = "".join(ch for ch in str(val) if ch.isdigit())
    return int(digits) if digits else 0


def index_by_code(rows, code_exact, code_contains=(), period_keys=()):
    mapped = {}
    for r in rows:
        code = str(pick_field(r, code_exact, code_contains) or "").strip()
        if not code:
            continue
        if period_keys:
            period = tuple(parse_period_num(r.get(k)) for k in period_keys)
            prev = mapped.get(code)
            if prev is None or period >= prev[0]:
                mapped[code] = (period, r)
        else:
            mapped[code] = ((0,), r)
    return {k: v[1] for k, v in mapped.items()}


def fetch_json(url, optional=False):
    try:
        resp = requests.get(url, headers=HEADERS, timeout=25)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            print(f"[警告] {url} 回傳非清單格式：{type(data).__name__}")
            return []
        return data
    except Exception as e:
        if optional:
            print(f"[警告] 略過選用資料源 {url}：{e}")
            return []
        raise


def debug_keys(label, rows):
    if rows:
        print(f"[欄位檢查] {label} 共 {len(rows)} 筆，欄位：{list(rows[0].keys())}")
    else:
        print(f"[欄位檢查] {label} 無資料（0 筆）")


def fetch_market_stocks(market_name, urls, is_otc=False):
    val_rows = fetch_json(urls["val"], optional=is_otc)
    day_rows = fetch_json(urls["day"], optional=is_otc)
    rev_rows = fetch_json(urls["rev"], optional=is_otc)
    margin_rows = fetch_json(urls["margin"], optional=is_otc)

    debug_keys(f"{market_name}-估值", val_rows)
    debug_keys(f"{market_name}-日收盤", day_rows)
    debug_keys(f"{market_name}-月營收", rev_rows)
    debug_keys(f"{market_name}-營益分析", margin_rows)

    if not (val_rows and day_rows and rev_rows and margin_rows):
        print(f"[提示] {market_name} 有資料源為空，略過該市場。")
        return [], Counter(), Counter(), False

    code_exact = ("SecuritiesCompanyCode", "Code", "公司代號")
    vals = index_by_code(val_rows, code_exact, ("Code", "代號"))
    days = index_by_code(day_rows, code_exact, ("Code", "代號"))
    revs = index_by_code(rev_rows, ("公司代號",), ("代號",), period_keys=("資料年月",))
    margins = index_by_code(
        margin_rows, ("公司代號",), ("代號",), period_keys=("年度", "季別")
    )

    items = []
    rev_periods = Counter()
    margin_periods = Counter()

    for code, v in vals.items():
        # 僅保留 4 碼一般普通股（排除 ETF、權證、特別股等）
        if not (len(code) == 4 and code.isdigit() and not code.startswith("00")):
            continue

        name = str(
            pick_field(v, ("Name", "CompanyName", "公司名稱"), ("Name", "名稱")) or ""
        ).strip()

        pe = to_float(pick_field(v, ("PEratio", "PriceEarningRatio"), ("PE", "本益比")))
        pb = to_float(pick_field(v, ("PBratio", "PriceBookRatio"), ("PB", "淨值比")))
        dy = to_float(pick_field(v, ("DividendYield", "YieldRatio"), ("Yield", "殖利率")))

        d_row = days.get(code, {})
        price = to_float(
            pick_field(d_row, ("ClosingPrice", "Close"), ("Closing", "Close", "收盤"))
        )
        vol_shares = to_float(
            pick_field(
                d_row,
                ("TradeVolume", "TradingShares"),
                ("Volume", "Shares", "成交股數"),
            )
        )
        lots = round(vol_shares / 1000.0) if vol_shares is not None else 0

        r_row = revs.get(code, {})
        rev_yoy = to_float(
            pick_field(r_row, ("營業收入-去年同月增減(%)",), ("去年同月增減",))
        )
        rev_ym = str(pick_field(r_row, ("資料年月",), ("年月",)) or "").strip()

        m_row = margins.get(code, {})
        op_margin = to_float(
            pick_field(
                m_row,
                ("營業利益率(%)(營業利益)/(營業收入)",),
                ("營業利益率",),
            )
        )
        m_year = str(pick_field(m_row, ("年度",)) or "").strip()
        m_qtr = str(pick_field(m_row, ("季別",)) or "").strip()
        m_period = f"{m_year}Q{m_qtr}" if (m_year and m_qtr) else ""

        # 僅收錄具備正本益比、正淨值比與完整核心欄位的股票
        if None in (pe, pb, dy, price, rev_yoy, op_margin):
            continue
        if pe <= 0 or pb <= 0 or price <= 0:
            continue

        if rev_ym:
            rev_periods[rev_ym] += 1
        if m_period:
            margin_periods[m_period] += 1

        is_finance = code.startswith("28") or (code in FINANCE_EXTRA_CODES)
        items.append(
            {
                "market": market_name,
                "code": code,
                "name": name,
                "price": round(price, 2),
                "pe": round(pe, 2),
                "pb": round(pb, 2),
                "yield": round(dy, 2),
                "op_margin": round(op_margin, 2),
                "rev_yoy": round(rev_yoy, 2),
                "lots": int(lots),
                "is_finance": is_finance,
            }
        )

    print(f"[結果] {market_name} 寫入股票數：{len(items)} 檔")
    return items, rev_periods, margin_periods, True


def main():
    now_tw = datetime.now(timezone(timedelta(hours=8)))
    all_items = []
    rev_periods = Counter()
    margin_periods = Counter()
    markets_ok = []

    for market_name, urls, is_otc in [
        ("上市", TWSE_URLS, False),
        ("上櫃", TPEX_URLS, True),
    ]:
        items, rp, mp, ok = fetch_market_stocks(market_name, urls, is_otc=is_otc)
        if ok:
            markets_ok.append(market_name)
        all_items.extend(items)
        rev_periods.update(rp)
        margin_periods.update(mp)

    if not all_items:
        raise RuntimeError("上市與上櫃皆未取得有效股票資料，保留原 stocks.json 不覆蓋。")

    all_items.sort(key=lambda x: x["code"])

    payload = {
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M"),
        "markets": markets_ok,
        "rev_period": rev_periods.most_common(1)[0][0] if rev_periods else "",
        "margin_period": margin_periods.most_common(1)[0][0] if margin_periods else "",
        "total_pool": len(all_items),
        "items": all_items,
    }

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

    print(
        f"更新完成：{DATA_FILE}（共 {len(all_items)} 檔，市場：{markets_ok}，"
        f"月營收期別：{payload['rev_period']}，營益率期別：{payload['margin_period']}）"
    )


if __name__ == "__main__":
    main()
