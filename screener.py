import json
import math
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
import pandas as pd
import requests
import yfinance as yf

DATA_FILE = "stocks.json"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}

# 非 28xx 的常見金融股代號，可視需要增補
FINANCE_EXTRA_CODES = {"5880", "5876", "6005", "6024"}

# 技術面預篩條件（避免一次對 Yahoo Finance 抓上千檔遭限流）
TECH_PREFILTER = {
    "max_pe": 25.0,
    "max_pb": 4.0,
    "min_op_margin": 0.0,
    "min_lots": 300,
    "max_tickers": 500,
    "batch_size": 40,
}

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
    # 上櫃無 t187ap17_O，改抓一般業綜合損益表計算營業利益率
    "margin": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap06_O_ci",
}


def to_float(val):
    if val is None:
        return None
    s = str(val).replace(",", "").replace("%", "").strip()
    if s in ("", "-", "--", "---", "----", "N/A", "NaN"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def pick_field(row, exact_keys=(), contains_keys=(), exclude_substrings=()):
    for k in exact_keys:
        if k in row and row[k] not in (None, ""):
            return row[k]
    for sub in contains_keys:
        for k, v in row.items():
            if sub in k and v not in (None, ""):
                if any(ex in k for ex in exclude_substrings):
                    continue
                return v
    return None


def parse_period_num(val):
    if val is None:
        return 0
    digits = "".join(ch for ch in str(val) if ch.isdigit())
    return int(digits) if digits else 0


def index_by_code(rows, code_exact, code_contains=(), period_key_groups=()):
    mapped = {}
    for r in rows:
        code = str(pick_field(r, code_exact, code_contains) or "").strip()
        if not code:
            continue
        if period_key_groups:
            period = tuple(
                parse_period_num(pick_field(r, exact_keys=grp))
                for grp in period_key_groups
            )
            prev = mapped.get(code)
            if prev is None or period >= prev[0]:
                mapped[code] = (period, r)
        else:
            mapped[code] = ((0,), r)
    return {k: v[1] for k, v in mapped.items()}


def fetch_json(url, optional=False, referer=None):
    hdrs = dict(HEADERS)
    if referer:
        hdrs["Referer"] = referer
    try:
        resp = requests.get(url, headers=hdrs, timeout=25)
        if not resp.ok:
            msg = f"HTTP {resp.status_code} ({url})"
            if optional:
                print(f"[警告] 略過選用資料源：{msg}")
                return []
            raise RuntimeError(msg)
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


def extract_op_margin(m_row):
    if not m_row:
        return None
    # 1) 上市營益分析表直接提供營業利益率
    direct = to_float(
        pick_field(
            m_row,
            exact_keys=("營業利益率(%)(營業利益)/(營業收入)", "營業利益率(%)"),
            contains_keys=("營業利益率",),
        )
    )
    if direct is not None:
        return direct

    # 2) 上櫃綜合損益表（mopsfin_t187ap06_O_ci）：以 營業利益 ÷ 營業收入 計算
    rev = to_float(
        pick_field(
            m_row,
            exact_keys=("營業收入", "營業收入合計"),
            contains_keys=("營業收入",),
            exclude_substrings=("外", "增減", "去年", "累計", "前期", "率"),
        )
    )
    op_inc = to_float(
        pick_field(
            m_row,
            exact_keys=("營業利益（損失）", "營業利益(損失)", "營業利益"),
            contains_keys=("營業利益",),
            exclude_substrings=("率", "外"),
        )
    )
    if rev is not None and op_inc is not None and rev > 0:
        return (op_inc / rev) * 100.0
    return None


def fetch_market_stocks(market_name, urls, is_otc=False):
    referer = "https://www.tpex.org.tw/" if is_otc else "https://openapi.twse.com.tw/"
    val_rows = fetch_json(urls["val"], optional=is_otc, referer=referer)
    day_rows = fetch_json(urls["day"], optional=is_otc, referer=referer)
    rev_rows = fetch_json(urls["rev"], optional=True, referer=referer)
    margin_rows = fetch_json(urls["margin"], optional=True, referer=referer)

    debug_keys(f"{market_name}-估值", val_rows)
    debug_keys(f"{market_name}-日收盤", day_rows)
    debug_keys(f"{market_name}-月營收", rev_rows)
    debug_keys(f"{market_name}-營益/損益", margin_rows)

    # 只要估值與日收盤有資料就建立股票池（不因營益表缺漏而放棄整個市場）
    if not (val_rows and day_rows):
        print(f"[提示] {market_name} 估值或日收盤為空，略過該市場。")
        return [], Counter(), Counter(), False

    code_exact = ("SecuritiesCompanyCode", "Code", "公司代號")
    vals = index_by_code(val_rows, code_exact, ("Code", "代號"))
    days = index_by_code(day_rows, code_exact, ("Code", "代號"))
    revs = index_by_code(
        rev_rows,
        ("公司代號", "SecuritiesCompanyCode"),
        ("代號", "Code"),
        period_key_groups=(("資料年月", "Date"),),
    )
    margins = index_by_code(
        margin_rows,
        ("公司代號", "SecuritiesCompanyCode", "Code"),
        ("代號", "Code"),
        period_key_groups=(("年度", "Year"), ("季別", "Season")),
    )

    items = []
    rev_periods = Counter()
    margin_periods = Counter()

    for code, v in vals.items():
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

        # 核心估值與股價必須有效
        if None in (pe, pb, dy, price):
            continue
        if pe <= 0 or pb <= 0 or price <= 0:
            continue

        r_row = revs.get(code, {})
        rev_yoy = to_float(
            pick_field(r_row, ("營業收入-去年同月增減(%)",), ("去年同月增減",))
        )
        rev_ym = str(pick_field(r_row, ("資料年月",), ("年月",)) or "").strip()
        if rev_ym:
            rev_periods[rev_ym] += 1

        m_row = margins.get(code, {})
        op_margin = extract_op_margin(m_row)
        m_year = str(pick_field(m_row, ("年度", "Year")) or "").strip()
        m_qtr = str(pick_field(m_row, ("季別", "Season")) or "").strip()
        m_period = f"{m_year}Q{m_qtr}" if (m_year and m_qtr) else ""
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
                "op_margin": round(op_margin, 2) if op_margin is not None else None,
                "rev_yoy": round(rev_yoy, 2) if rev_yoy is not None else None,
                "lots": int(lots),
                "is_finance": is_finance,
                "tech_status": "未分析",
                "box_amp": None,
                "bias20": None,
                "vol_ratio": None,
            }
        )

    opm_ok = sum(1 for x in items if x["op_margin"] is not None)
    print(f"[結果] {market_name} 基本面池：{len(items)} 檔（含營益率：{opm_ok} 檔）")
    return items, rev_periods, margin_periods, True


def extract_ticker_df(raw_df, ticker):
    if raw_df is None or raw_df.empty:
        return None
    if isinstance(raw_df.columns, pd.MultiIndex):
        lvl0 = raw_df.columns.get_level_values(0)
        lvl1 = raw_df.columns.get_level_values(1)
        if ticker in lvl0:
            sub = raw_df[ticker]
        elif ticker in lvl1:
            sub = raw_df.xs(ticker, axis=1, level=1)
        else:
            return None
    else:
        sub = raw_df

    needed = ["High", "Low", "Close", "Volume"]
    if not all(col in sub.columns for col in needed):
        return None

    clean = pd.DataFrame()
    for col in needed:
        s = sub[col]
        if isinstance(s, pd.DataFrame):
            s = s.iloc[:, 0]
        clean[col] = pd.to_numeric(s, errors="coerce")

    clean = clean.dropna()
    return clean if len(clean) >= 65 else None


def analyze_technical(df):
    close = df["Close"]
    high = df["High"]
    low = df["Low"]
    vol = df["Volume"]

    ma5 = close.rolling(5).mean()
    ma20 = close.rolling(20).mean()
    ma60 = close.rolling(60).mean()

    c = float(close.iloc[-1])
    m5 = float(ma5.iloc[-1])
    m20 = float(ma20.iloc[-1])
    m60 = float(ma60.iloc[-1])
    m20_pre = float(ma20.iloc[-4])
    m60_pre = float(ma60.iloc[-4])
    m60_prev10 = float(ma60.iloc[-11])

    if any(math.isnan(x) or x <= 0 for x in (c, m5, m20, m60, m20_pre, m60_pre, m60_prev10)):
        return None

    base_high = float(high.iloc[-24:-3].max())
    base_low = float(low.iloc[-24:-3].min())
    if base_low <= 0:
        return None

    box_amp = (base_high - base_low) / base_low * 100.0
    ma_gap_pre = abs(m20_pre - m60_pre) / m60_pre * 100.0
    ma_gap_now = abs(m20 - m60) / m60 * 100.0
    ma60_slope = (m60 - m60_prev10) / m60_prev10 * 100.0

    bias20 = (c - m20) / m20 * 100.0
    bias60 = (c - m60) / m60 * 100.0

    vol_ma20 = float(vol.iloc[-24:-4].mean())
    recent_max_vol = float(vol.iloc[-3:].max())
    vol_ratio = (recent_max_vol / vol_ma20) if vol_ma20 > 0 else 0.0

    above_all_ma = (c > m5) and (c > m20) and (c > m60) and (m5 >= m20 * 0.995)
    was_below_ma = bool(
        (close.iloc[-12:-1] < ma20.iloc[-12:-1]).any()
        or (close.iloc[-15:-1] < ma60.iloc[-15:-1]).any()
    )
    breakout_box = (c >= base_high * 0.99) and (float(close.iloc[-4]) <= base_high)
    is_consolidated = (box_amp <= 22.0) and (ma_gap_pre <= 8.0) and (ma60_slope >= -2.0)
    not_overheated = (0.0 <= bias20 <= 8.0) and (0.0 <= bias60 <= 12.0)
    vol_confirmed = vol_ratio >= 1.3

    if above_all_ma and (was_below_ma or breakout_box) and is_consolidated and not_overheated and vol_confirmed:
        status = "剛剛反轉"
    elif (box_amp <= 16.0) and (ma_gap_now <= 5.0) and (-3.5 <= bias20 <= 3.5) and (ma60_slope >= -2.0):
        status = "整理待變"
    elif (c > m20) and (c > m60) and (m20 >= m60):
        status = "多頭延續"
    else:
        status = "偏弱/整理"

    return {
        "tech_status": status,
        "box_amp": round(box_amp, 1),
        "bias20": round(bias20, 1),
        "vol_ratio": round(vol_ratio, 2),
    }


def enrich_technicals(items):
    candidates = [
        x
        for x in items
        if x["pe"] <= TECH_PREFILTER["max_pe"]
        and x["pb"] <= TECH_PREFILTER["max_pb"]
        and x["lots"] >= TECH_PREFILTER["min_lots"]
        and (x["op_margin"] is None or x["op_margin"] >= TECH_PREFILTER["min_op_margin"])
    ]
    candidates.sort(key=lambda x: (x["pe"], -x["lots"]))
    candidates = candidates[: TECH_PREFILTER["max_tickers"]]

    ticker_map = {}
    for x in candidates:
        suffix = ".TW" if x["market"] == "上市" else ".TWO"
        ticker_map[f"{x['code']}{suffix}"] = x

    tickers = list(ticker_map.keys())
    print(f"[技術面] 準備抓取 {len(tickers)} 檔近 6 個月日 K 線...")

    batch_size = TECH_PREFILTER["batch_size"]
    status_counter = Counter()
    ok_count = 0

    for i in range(0, len(tickers), batch_size):
        chunk = tickers[i : i + batch_size]
        try:
            raw = yf.download(
                tickers=chunk,
                period="6mo",
                interval="1d",
                group_by="ticker",
                auto_adjust=True,
                progress=False,
                threads=True,
            )
            for t in chunk:
                sub = extract_ticker_df(raw, t)
                if sub is None:
                    continue
                res = analyze_technical(sub)
                if res:
                    ticker_map[t].update(res)
                    status_counter[res["tech_status"]] += 1
                    ok_count += 1
        except Exception as e:
            print(f"[警告] K 線批次 {i // batch_size + 1} 抓取失敗：{e}")

        if i + batch_size < len(tickers):
            time.sleep(1.5)

    print(f"[技術面] 完成分析 {ok_count}/{len(tickers)} 檔，分布：{dict(status_counter)}")
    return ok_count, dict(status_counter)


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

    tech_count, tech_summary = enrich_technicals(all_items)
    all_items.sort(key=lambda x: x["code"])

    payload = {
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M"),
        "markets": markets_ok,
        "rev_period": rev_periods.most_common(1)[0][0] if rev_periods else "",
        "margin_period": margin_periods.most_common(1)[0][0] if margin_periods else "",
        "total_pool": len(all_items),
        "tech_analyzed": tech_count,
        "tech_summary": tech_summary,
        "items": all_items,
    }

    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

    print(
        f"更新完成：{DATA_FILE}（共 {len(all_items)} 檔，市場：{markets_ok}，"
        f"K 線分析 {tech_count} 檔，剛剛反轉：{tech_summary.get('剛剛反轉', 0)} 檔）"
    )


if __name__ == "__main__":
    main()
