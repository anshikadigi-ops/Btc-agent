"""
ICT Quality Sniper — Paper & Chart Analysis Bot (v2.4-ICT-Quality-Fix)
Env vars: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
Deps: yfinance pandas requests matplotlib
v2.4 Fixes:
 1. Entry confirmation (no fill on dumping candle)
 2. H4 opposite = HARD BLOCK
 3. Only 3m impulse (1m removed)
 4. SL = max(250, 1.5*M15_ATR, Structure+buffer) - no fixed 200
 5. MIN_QUALITY_SCORE 55 -> 70, Magnet/Opposing close = BLOCK
 6. Shadow waiting_fill logic (fake off-hours WIN band), MISSED = NO_FILL
 7. AMBIGUOUS when SL+TP same candle, Open trade 24h timeout
 8. Version upgrade without wipe, atomic save, Daily bias invalidation -> NEUTRAL
 Daily Bias message system unchanged.
"""
import os
import json
import time
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timezone, timedelta
VERSION = "v2.4-ICT-Quality-Fix"
IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = "state.json"
LOG_FILE = "signals_log.json"
CHART_FILE = "chart_tmp.png"
START_BALANCE = 10000.00
LOT = 0.15
COMMISSION = 6.00
MIN_SL_PTS = 250.0
MIN_NET_RR = 1.50
TARGET_RR = 2.0
MAX_TRADES_PER_DAY = 2
MAX_LOSSES_PER_DAY = 2
MIN_QUALITY_SCORE = 70
ACTIVE_SESSION_IST = (9, 23)
BLOCK_COUNTER_BOTH_HTF = True
SILENT_OFF_HOURS_BLOCK = True
IMPULSE_BODY_ATR = 1.2
IMPULSE_BODY_RANGE = 0.60
ENTRY_FVG_MIN_ATR = 0.30
ZONE_MIN_ATR = 0.40
TP_BUFFER = 10.0
PENDING_EXPIRY_M15 = 6
SHADOW_MAX_HOURS = 72
TRAILING_MAX_HOURS = 24
OPEN_TRADE_TIMEOUT_HOURS = 24
REPORT_AT = 50
MAX_LOGS = 3000
ARROW = {"UP": "↑", "DOWN": "↓", "RANGE": "↔"}
state = None
logs = None

def now_utc():
    return datetime.now(timezone.utc)
def r2(x):
    return round(float(x), 2)
def ist_str(ts=None):
    t = ts if ts is not None else now_utc()
    return pd.Timestamp(t).tz_convert(IST).strftime("%Y-%m-%d %H:%M:%S IST")
def default_state():
    return {
        "version": VERSION,
        "balance": START_BALANCE,
        "open_trade": None,
        "pending_setup": None,
        "shadow_trades": [],
        "trailing_sims": [],
        "daily_brief": None,
        "trades_today": {"date": "", "n": 0, "losses": 0},
        "processed_bos": [],
        "wins": 0,
        "losses": 0,
        "total_signals": 0,
        "report_sent_30": False,
        "report_sent_50": False,
    }
def load_state():
    if os.path.exists(STATE_FILE) and os.path.getsize(STATE_FILE) > 0:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
    else:
        st = default_state()
    for k, v in default_state().items():
        st.setdefault(k, v)
    td = st.get("trades_today") or {}
    td.setdefault("losses", 0)
    st["trades_today"] = td
    p = st.get("pending_setup")
    if p and ("created" not in p or "quality" not in p):
        st["pending_setup"] = None
    st["version"] = VERSION
    return st, False
def load_logs():
    if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 0:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []
def save_all():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, default=str)
    os.replace(tmp, STATE_FILE)
    tmp2 = LOG_FILE + ".tmp"
    with open(tmp2, "w", encoding="utf-8") as f:
        json.dump(logs[-MAX_LOGS:], f, indent=1, default=str)
    os.replace(tmp2, LOG_FILE)
def send_tg(msg):
    try:
        token = os.environ["TELEGRAM_TOKEN"].strip()
        chat = os.environ["TELEGRAM_CHAT_ID"].strip()
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat, "text": msg}, timeout=15)
    except Exception as e:
        print("telegram error:", e)
def send_tg_with_chart(msg, chart_path=None, caption=None):
    sent_photo = False
    if chart_path and os.path.exists(chart_path):
        try:
            token = os.environ["TELEGRAM_TOKEN"].strip()
            chat = os.environ["TELEGRAM_CHAT_ID"].strip()
            cap = (caption or msg)[:950]
            with open(chart_path, "rb") as img:
                resp = requests.post(f"https://api.telegram.org/bot{token}/sendPhoto", data={"chat_id": chat, "caption": cap}, files={"photo": img}, timeout=20)
            sent_photo = resp.ok
        except Exception as e:
            print("telegram photo error:", e)
        finally:
            try:
                os.remove(chart_path)
            except OSError:
                pass
    if not sent_photo or (caption is not None and msg != caption):
        send_tg(msg)
def log_decision(entry):
    entry["time_ist"] = ist_str()
    entry["version"] = VERSION
    logs.append(entry)
    if entry.get("counts_as_signal"):
        state["total_signals"] += 1
def today_stats(date_str):
    td = state.get("trades_today") or {}
    if td.get("date") != date_str:
        return 0, 0
    return td.get("n", 0), td.get("losses", 0)
def next_sig_id():
    return f"SIG-{state['total_signals'] + 1}"

def fetch(period, interval, tries=3):
    for _ in range(tries):
        try:
            df = yf.Ticker("BTC-USD").history(period=period, interval=interval)
            if df is not None and not df.empty:
                if isinstance(df.columns, pd.MultiIndex):
                    df.columns = df.columns.get_level_values(0)
                df = df[["Open", "High", "Low", "Close"]].copy()
                idx = pd.to_datetime(df.index)
                df.index = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
                return df.dropna()
        except Exception as e:
            print("fetch error:", interval, e)
        time.sleep(2)
    return None
def closed_only(df, minutes, now=None):
    now = now if now is not None else pd.Timestamp(now_utc())
    return df[df.index + pd.Timedelta(minutes=minutes) <= now]
def closed_monthly(df, now=None):
    now = now if now is not None else pd.Timestamp(now_utc())
    ym_now = now.year * 12 + now.month
    ym_idx = df.index.year * 12 + df.index.month
    return df[ym_idx < ym_now]
def resample_ohlc(df, rule):
    return df.resample(rule, origin="epoch").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
def upto(df, minutes, t):
    return df[df.index + pd.Timedelta(minutes=minutes) <= t]
def atr_series(df, n=14):
    pc = df["Close"].shift(1)
    tr = pd.concat([df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()
def latest_atr(df, n=14):
    if df is None or len(df) < n + 1:
        return 0.0
    v = atr_series(df, n).iloc[-1]
    return 0.0 if pd.isna(v) else float(v)

def swings(df, k=3):
    hi, lo = [], []
    H, L = df["High"].values, df["Low"].values
    for i in range(k, len(df) - k):
        rng = [j for j in range(i - k, i + k + 1) if j != i]
        if all(H[i] > H[j] for j in rng):
            hi.append((i, float(H[i])))
        if all(L[i] < L[j] for j in rng):
            lo.append((i, float(L[i])))
    return hi, lo
def fractal_bias(df, k=3):
    if df is None or len(df) < 10:
        return "RANGE", None, None
    hi, lo = swings(df, k)
    if (len(hi) < 2 or len(lo) < 2) and k > 2:
        hi, lo = swings(df, 2)
    if (len(hi) < 2 or len(lo) < 2) and k > 1:
        hi, lo = swings(df, 1)
    if len(hi) < 2 or len(lo) < 2:
        return "RANGE", None, None
    sh1, sh2 = hi[-2][1], hi[-1][1]
    sl1, sl2 = lo[-2][1], lo[-1][1]
    last_close = float(df["Close"].iloc[-1])
    if (sh2 > sh1 and sl2 > sl1) or (last_close > sh2 and sl2 >= sl1):
        return "UP", r2(sh2), r2(sl2)
    if (sh2 < sh1 and sl2 < sl1) or (last_close < sl2 and sh2 <= sh1):
        return "DOWN", r2(sh2), r2(sl2)
    return "RANGE", r2(sh2), r2(sl2)
def find_zones(df, tf_label="M15", limit=60):
    if df is None or len(df) < 20:
        return [], []
    sub = df.iloc[-limit:]
    n = len(sub)
    atr = atr_series(sub)
    O, H, L, C = (sub[x].values for x in ("Open", "High", "Low", "Close"))
    idx = sub.index
    bull, bear = [], []
    for i in range(2, n):
        a = atr.iloc[i]
        if pd.isna(a) or a <= 0:
            continue
        ms = ZONE_MIN_ATR * a
        if L[i] > H[i - 2] and (L[i] - H[i - 2]) >= ms:
            zl, zh = H[i - 2], L[i]
            if i + 1 >= n or L[i + 1:].min() > zh:
                bull.append({"low": r2(zl), "high": r2(zh), "kind": "FVG", "tf": tf_label, "time": str(idx[i])})
        if H[i] < L[i - 2] and (L[i - 2] - H[i]) >= ms:
            zl, zh = H[i], L[i - 2]
            if i + 1 >= n or H[i + 1:].max() < zl:
                bear.append({"low": r2(zl), "high": r2(zh), "kind": "FVG", "tf": tf_label, "time": str(idx[i])})
    for i in range(1, n - 1):
        a = atr.iloc[i + 1]
        if pd.isna(a) or a <= 0:
            continue
        ms = ZONE_MIN_ATR * a
        body_next = abs(C[i + 1] - O[i + 1])
        if C[i] < O[i] and C[i + 1] > H[i] and body_next >= IMPULSE_BODY_ATR * a and (H[i] - L[i]) >= ms:
            if i + 2 >= n or L[i + 2:].min() > H[i]:
                bull.append({"low": r2(L[i]), "high": r2(H[i]), "kind": "OB", "tf": tf_label, "time": str(idx[i])})
        if C[i] > O[i] and C[i + 1] < L[i] and body_next >= IMPULSE_BODY_ATR * a and (H[i] - L[i]) >= ms:
            if i + 2 >= n or H[i + 2:].max() < L[i]:
                bear.append({"low": r2(L[i]), "high": r2(H[i]), "kind": "OB", "tf": tf_label, "time": str(idx[i])})
    return bull, bear
def detect_bos(m15c, processed_list):
    if len(m15c) < 30:
        return None
    min_pos = max(len(m15c) - 2, 29)
    for pos in range(len(m15c) - 1, min_pos - 1, -1):
        candle_ts = str(m15c.index[pos])
        if candle_ts in processed_list:
            continue
        last, prev = m15c.iloc[pos], m15c.iloc[pos - 1]
        hi, lo = swings(m15c.iloc[:pos], 3)
        bull = [lv for _, lv in hi[-8:] if prev["Close"] <= lv < last["Close"]]
        bear = [lv for _, lv in lo[-8:] if prev["Close"] >= lv > last["Close"]]
        if bull and bear:
            if last["Close"] > last["Open"]:
                bear = []
            else:
                bull = []
        if bull:
            recent_low = float(m15c["Low"].iloc[max(0, pos - 4):pos + 1].min())
            swept = any(recent_low < lv for _, lv in lo[-4:])
            return {"direction": "BUY", "level": r2(max(bull)), "candle": m15c.index[pos], "swept": swept}
        if bear:
            recent_high = float(m15c["High"].iloc[max(0, pos - 4):pos + 1].max())
            swept = any(recent_high > lv for _, lv in hi[-4:])
            return {"direction": "SELL", "level": r2(min(bear)), "candle": m15c.index[pos], "swept": swept}
    return None
def find_impulse_fvg(df, direction, tf, min_time, lookback, stats=None):
    st = stats if stats is not None else {}
    for k in ("candles_scanned", "not_impulsive", "wrong_direction", "fvg_too_small", "fvg_already_touched"):
        st.setdefault(k, 0)
    if len(df) < 30:
        return None
    atr = atr_series(df)
    n = len(df)
    for i in range(n - 2, max(n - lookback, 2), -1):
        if df.index[i] < min_time:
            break
        a = atr.iloc[i]
        if pd.isna(a) or a <= 0:
            continue
        st["candles_scanned"] += 1
        o, h, l, c = (float(df[x].iloc[i]) for x in ("Open", "High", "Low", "Close"))
        body, rng = abs(c - o), h - l
        if rng <= 0 or body < IMPULSE_BODY_ATR * a or body < IMPULSE_BODY_RANGE * rng:
            st["not_impulsive"] += 1
            continue
        if direction == "BUY" and c > o:
            gap_low = float(df["High"].iloc[i - 1])
            gap_high = float(df["Low"].iloc[i + 1])
            if gap_high - gap_low < ENTRY_FVG_MIN_ATR * a:
                st["fvg_too_small"] += 1
                continue
            later = df["Low"].iloc[i + 2:]
            if len(later) and float(later.min()) <= gap_high:
                st["fvg_already_touched"] += 1
                continue
            sl_base = l
            opp_wick_pct = round((h - c) / rng * 100, 1)
        elif direction == "SELL" and c < o:
            gap_high = float(df["Low"].iloc[i - 1])
            gap_low = float(df["High"].iloc[i + 1])
            if gap_high - gap_low < ENTRY_FVG_MIN_ATR * a:
                st["fvg_too_small"] += 1
                continue
            later = df["High"].iloc[i + 2:]
            if len(later) and float(later.max()) >= gap_low:
                st["fvg_already_touched"] += 1
                continue
            sl_base = h
            opp_wick_pct = round((c - l) / rng * 100, 1)
        else:
            st["wrong_direction"] += 1
            continue
        return {"tf": tf, "time": str(df.index[i]), "body": r2(body), "atr": r2(a), "body_atr": round(body / a, 2), "opp_wick_pct": opp_wick_pct, "fvg_zone": [r2(gap_low), r2(gap_high)], "sl_base": r2(sl_base)}
    return None

def format_poi_summary(zones, price, side_label, limit=2):
    if not zones:
        return f"{side_label}: koi nazdeeki untouched POI nahi"
    parts = []
    for z in zones[:limit]:
        dist = round(abs(price - (z["high"] if price > z["high"] else z["low"])), 0)
        parts.append(f"{z['tf']} {z['kind']} {z['low']:,.0f}-{z['high']:,.0f} ({dist:.0f} pts)")
    return f"{side_label}: " + " | ".join(parts)
def manage_daily_brief(df_d1, df_w1, df_mo, h4c, df_m1, now):
    today_utc = now.strftime("%Y-%m-%d")
    brief = state.get("daily_brief")
    if not brief or brief.get("date_utc") != today_utc:
        if df_d1 is None or df_w1 is None or df_mo is None:
            return
        d1c = closed_only(df_d1, 1440, now)
        w1c = closed_only(df_w1, 10080, now)
        moc = closed_monthly(df_mo, now)
        if len(d1c) < 15:
            return
        m_dir, _, _ = fractal_bias(moc, k=2)
        w_dir, _, _ = fractal_bias(w1c, k=2)
        d_dir, d_sh, d_sl = fractal_bias(d1c, k=3)
        if d_dir == "UP":
            bias = "BULLISH"
        elif d_dir == "DOWN":
            bias = "BEARISH"
        elif w_dir == "UP":
            bias = "BULLISH"
        elif w_dir == "DOWN":
            bias = "BEARISH"
        else:
            bias = "NEUTRAL"
        prev_d = d1c.iloc[-1]
        prev_hi, prev_lo = r2(prev_d["High"]), r2(prev_d["Low"])
        price = float(df_m1["Close"].iloc[-1])
        if bias == "BULLISH":
            inv_level = d_sl if (d_sl is not None and d_sl < price) else prev_lo
        elif bias == "BEARISH":
            inv_level = d_sh if (d_sh is not None and d_sh > price) else prev_hi
        else:
            inv_level = None
        b_d, s_d = find_zones(d1c, "D", limit=45)
        b_w, s_w = find_zones(w1c, "W", limit=35)
        b_h4, s_h4 = find_zones(h4c, "H4", limit=50)
        below_pois = sorted([z for z in (b_d + b_h4) if z["high"] < price], key=lambda x: -x["high"])
        above_pois = sorted([z for z in (s_d + s_h4) if z["low"] > price], key=lambda x: x["low"])
        tracked_pois = [{**z, "touched": False} for z in (below_pois[:3] + above_pois[:3])]
        conflict = ""
        if bias == "BULLISH" and w_dir == "DOWN":
            conflict = "Weekly DOWN aur Daily UP — savdhani se BUY (counter-weekly)."
        elif bias == "BEARISH" and w_dir == "UP":
            conflict = "Weekly UP aur Daily DOWN — savdhani se SELL (counter-weekly pullback)."
        brief = {"date_utc": today_utc, "date_ist": now.tz_convert(IST).strftime("%Y-%m-%d"), "created_utc": str(now), "bias": bias, "m_dir": m_dir, "w_dir": w_dir, "d_dir": d_dir, "prev_high": prev_hi, "prev_low": prev_lo, "inv_level": inv_level, "invalidated": False, "h4_warned": False, "htf_pois": tracked_pois, "daily_bull_zones": b_d, "daily_bear_zones": s_d, "weekly_bull_zones": b_w, "weekly_bear_zones": s_w}
        state["daily_brief"] = brief
        action_note = "Aaj BUY setup 'saath' gine jayenge, SELL par ⚠️ warning." if bias == "BULLISH" else "Aaj SELL setup 'saath' gine jayenge, BUY par ⚠️ warning." if bias == "BEARISH" else "Daily range me hai — dono taraf H4/H1 ke hisaab se savdhani."
        inv_txt = f"Bias invalid tab hoga jab Daily close {inv_level:,.2f} ke {'neeche' if bias == 'BULLISH' else 'upar'} band ho." if inv_level else "Clear invalidation level nahi (RANGE day)."
        send_tg(f"🌅 AAJ KA BIAS — {bias} ({brief['date_ist']})\n\nMonthly {ARROW[m_dir]} | Weekly {ARROW[w_dir]} | Daily {ARROW[d_dir]}\n" + (f"⚠️ {conflict}\n" if conflict else "") + f"Kal ki High / Low : {prev_hi:,.2f} / {prev_lo:,.2f}\n{format_poi_summary(below_pois, price, 'Neeche POI')}\n{format_poi_summary(above_pois, price, 'Upar POI')}\n{inv_txt}\n{action_note}\n[{VERSION}]")
        return
    created_ts = pd.Timestamp(brief["created_utc"])
    sub_m1 = df_m1[df_m1.index >= created_ts]
    if not sub_m1.empty:
        lo_since, hi_since = float(sub_m1["Low"].min()), float(sub_m1["High"].max())
        zone_lists = [brief.get("htf_pois", []), brief.get("daily_bull_zones", []), brief.get("daily_bear_zones", []), brief.get("weekly_bull_zones", []), brief.get("weekly_bear_zones", [])]
        for zlist in zone_lists:
            for z in zlist:
                if not z.get("touched") and lo_since <= z["high"] and hi_since >= z["low"]:
                    z["touched"] = True
                    z["touched_ist"] = ist_str()
    inv = brief.get("inv_level")
    if inv and not brief.get("invalidated"):
        b = brief["bias"]
        recent_h4 = h4c[h4c.index + pd.Timedelta(minutes=240) > created_ts]
        if not recent_h4.empty and not brief.get("h4_warned"):
            lc = float(recent_h4["Close"].iloc[-1])
            if (b == "BULLISH" and lc < inv) or (b == "BEARISH" and lc > inv):
                brief["h4_warned"] = True
                brief["invalidated"] = True
                brief["bias"] = "NEUTRAL"
                send_tg(f"⚠️ INTRADAY STRUCTURE WARNING\nH4 candle ne Daily invalidation level ({inv:,.2f}) ke paar close diya (Close: {lc:,.2f}).\nBias INVALIDATED — ab NEUTRAL mana jayega, purana bias apply nahi hoga.")

def evaluate_quality(direction, entry, sl, tp12, sl_pts, impulse, bos_swept, m15_atr, fractals, htf_zones, ev_time):
    warnings = []
    score = 0
    brief = state.get("daily_brief") or {}
    d_bias = brief.get("bias", "NEUTRAL")
    if brief.get("invalidated"):
        d_bias = "NEUTRAL"
        warnings.append("Daily bias INVALIDATED (H4 ne tod diya)")
    h4_dir = fractals.get("H4", "RANGE")
    h1_dir = fractals.get("H1", "RANGE")
    bias_aligned = "neutral"
    if d_bias == "BULLISH":
        bias_aligned = "saath" if direction == "BUY" else "khilaaf"
    elif d_bias == "BEARISH":
        bias_aligned = "saath" if direction == "SELL" else "khilaaf"
    if bias_aligned == "saath":
        score += 20
    elif bias_aligned == "neutral":
        score += 10
        warnings.append("Daily bias NEUTRAL/RANGE")
    else:
        warnings.append(f"Daily bias ({d_bias}) ke khilaaf")
    h4_match = (direction == "BUY" and h4_dir == "UP") or (direction == "SELL" and h4_dir == "DOWN")
    h4_opp = (direction == "BUY" and h4_dir == "DOWN") or (direction == "SELL" and h4_dir == "UP")
    if h4_match:
        score += 20
    elif h4_dir == "RANGE":
        score += 10
        warnings.append("H4 structure RANGE me hai")
    else:
        warnings.append(f"H4 fractal ({ARROW[h4_dir]}) ke khilaaf")
    h1_match = (direction == "BUY" and h1_dir == "UP") or (direction == "SELL" and h1_dir == "DOWN")
    if h1_match:
        score += 15
    elif h1_dir == "RANGE":
        score += 8
    else:
        warnings.append(f"H1 fractal ({ARROW[h1_dir]}) ke khilaaf")
    same_htf = htf_zones["bull_htf"] if direction == "BUY" else htf_zones["bear_htf"]
    reach = max(1200.0, 2.5 * sl_pts)
    magnet_info = None
    if direction == "BUY":
        inside = [z for z in same_htf if sl <= z["high"] <= entry]
        behind = [z for z in same_htf if (sl - reach) <= z["high"] < sl]
        if behind:
            z = max(behind, key=lambda x: x["high"])
            dist = r2(sl - z["high"])
            magnet_info = {**z, "relation": "BEHIND_SL", "dist_from_sl": dist}
            warnings.append(f"HTF Magnet: {z['tf']} Bullish {z['kind']} {z['low']:,.0f}-{z['high']:,.0f} SL ke {dist:.0f} pts neeche")
        elif inside:
            z = max(inside, key=lambda x: x["high"])
            magnet_info = {**z, "relation": "INSIDE_SL", "dist_from_sl": r2(z["low"] - sl)}
            warnings.append(f"HTF POI SL ke andar: {z['tf']} {z['kind']} {z['low']:,.0f}-{z['high']:,.0f}")
    else:
        inside = [z for z in same_htf if entry <= z["low"] <= sl]
        behind = [z for z in same_htf if sl < z["low"] <= (sl + reach)]
        if behind:
            z = min(behind, key=lambda x: x["low"])
            dist = r2(z["low"] - sl)
            magnet_info = {**z, "relation": "BEHIND_SL", "dist_from_sl": dist}
            warnings.append(f"HTF Magnet: {z['tf']} Bearish {z['kind']} {z['low']:,.0f}-{z['high']:,.0f} SL ke {dist:.0f} pts upar")
        elif inside:
            z = min(inside, key=lambda x: x["low"])
            magnet_info = {**z, "relation": "INSIDE_SL", "dist_from_sl": r2(sl - z["high"])}
            warnings.append(f"HTF POI SL ke andar: {z['tf']} {z['kind']} {z['low']:,.0f}-{z['high']:,.0f}")
    if not magnet_info or magnet_info["relation"] != "BEHIND_SL":
        score += 15
    imp_pts = 0
    if impulse.get("tf") == "3m":
        imp_pts += 7
    else:
        imp_pts += 3
        warnings.append("1m impulse (3m se halka signal)")
    if impulse.get("opp_wick_pct", 0) <= 30:
        imp_pts += 5
    else:
        warnings.append(f"Impulse wick bada ({impulse.get('opp_wick_pct')}%)")
    if bos_swept or impulse.get("body_atr", 0) >= 1.5:
        imp_pts += 3
    score += min(15, imp_pts)
    opp_htf = htf_zones["bear_all_htf"] if direction == "BUY" else htf_zones["bull_all_htf"]
    opp_poi = None
    if direction == "BUY":
        blockers = [z for z in opp_htf if entry < z["low"] < tp12]
        if blockers:
            z = min(blockers, key=lambda x: x["low"])
            opp_poi = {**z, "dist_from_entry": r2(z["low"] - entry)}
    else:
        blockers = [z for z in opp_htf if tp12 < z["high"] < entry]
        if blockers:
            z = max(blockers, key=lambda x: x["high"])
            opp_poi = {**z, "dist_from_entry": r2(entry - z["high"])}
    if not opp_poi:
        score += 15
    elif opp_poi["tf"] == "H1":
        score += 8
        warnings.append(f"Raaste me H1 {opp_poi['kind']} ({opp_poi['dist_from_entry']:.0f} pts door)")
    else:
        warnings.append(f"Raaste me {opp_poi['tf']} {opp_poi['kind']} {opp_poi['low']:,.0f}-{opp_poi['high']:,.0f} ({opp_poi['dist_from_entry']:.0f} pts)")
    sl_atr = round(sl_pts / m15_atr, 2) if m15_atr > 0 else 0.0
    if 0 < sl_atr < 1.0:
        warnings.append(f"SL tight hai (SL/M15_ATR = {sl_atr})")
    grade = "A+" if score >= 85 else "A" if score >= 70 else "B" if score >= 55 else "C"
    hr_ist = ev_time.tz_convert(IST).hour
    in_session = ACTIVE_SESSION_IST[0] <= hr_ist < ACTIVE_SESSION_IST[1]
    if not in_session:
        warnings.append(f"Off-hours ({hr_ist:02d}:xx IST — active {ACTIVE_SESSION_IST[0]:02d}:00-{ACTIVE_SESSION_IST[1]:02d}:00)")
    block_reason = None
    both_htf_opp = (bias_aligned == "khilaaf") and h4_opp
    if not in_session:
        block_reason = "OFF_SESSION_HOURS"
    elif h4_opp:
        block_reason = "COUNTER_H4"
    elif BLOCK_COUNTER_BOTH_HTF and both_htf_opp:
        block_reason = "COUNTER_BOTH_DAILY_AND_H4"
    elif magnet_info and magnet_info["relation"] == "BEHIND_SL" and magnet_info["dist_from_sl"] < 0.5 * sl_pts:
        block_reason = "HTF_MAGNET_CLOSE_BEHIND_SL"
    elif opp_poi and opp_poi["dist_from_entry"] < 0.5 * sl_pts:
        block_reason = "OPPOSING_POI_TOO_CLOSE"
    elif sl_atr > 0 and sl_atr < 1.2:
        block_reason = "SL_TOO_TIGHT"
    elif score < MIN_QUALITY_SCORE:
        block_reason = f"LOW_QUALITY_SCORE ({score}/{MIN_QUALITY_SCORE})"
    return {"score": score, "grade": grade, "bias_aligned": bias_aligned, "daily_bias": d_bias, "in_session": in_session, "sl_m15_atr": sl_atr, "magnet": magnet_info, "opposing_htf": opp_poi, "warnings": warnings, "block_reason": block_reason}

def check_since_with_diag(direction, entry, sl, tp, since_ts, df_m1):
    sub = df_m1[df_m1.index > since_ts]
    if sub.empty:
        return None
    risk_pts = max(1e-6, abs(entry - sl))
    mfe_pts = 0.0
    mae_pts = 0.0
    for ts, c in sub.iterrows():
        hi, lo = float(c["High"]), float(c["Low"])
        if direction == "BUY":
            mfe_pts = max(mfe_pts, hi - entry)
            mae_pts = max(mae_pts, entry - lo)
            sl_hit, tp_hit = lo <= sl, hi >= tp
        else:
            mfe_pts = max(mfe_pts, entry - lo)
            mae_pts = max(mae_pts, hi - entry)
            sl_hit, tp_hit = hi >= sl, lo <= tp
        if sl_hit and tp_hit:
            exit_ts = ts + pd.Timedelta(minutes=1)
            dur_mins = int((exit_ts - since_ts).total_seconds() // 60)
            return {"outcome": "AMBIGUOUS", "exit_candle_utc": str(ts), "exit_time_utc": str(exit_ts), "exit_time_ist": ist_str(exit_ts), "duration_mins": max(1, dur_mins), "mfe_pts": r2(mfe_pts), "mae_pts": r2(mae_pts), "mfe_rr": round(mfe_pts / risk_pts, 2), "mae_rr": round(mae_pts / risk_pts, 2)}
        if sl_hit or tp_hit:
            res = "LOSS" if sl_hit else "WIN"
            exit_ts = ts + pd.Timedelta(minutes=1)
            dur_mins = int((exit_ts - since_ts).total_seconds() // 60)
            return {"outcome": res, "exit_candle_utc": str(ts), "exit_time_utc": str(exit_ts), "exit_time_ist": ist_str(exit_ts), "duration_mins": max(1, dur_mins), "mfe_pts": r2(mfe_pts), "mae_pts": r2(mae_pts), "mfe_rr": round(mfe_pts / risk_pts, 2), "mae_rr": round(mae_pts / risk_pts, 2)}
    return None
def add_shadow(log_id, direction, entry, sl, tp, since_ts, field, waiting_fill=False, fvg_zone=None):
    state["shadow_trades"].append({"log_id": log_id, "direction": direction, "entry": r2(entry), "sl": r2(sl), "tp": r2(tp), "sl_pts": r2(abs(entry - sl)), "tp_pts": r2(abs(tp - entry)), "since": str(since_ts), "field": field, "waiting_fill": waiting_fill, "fvg_zone": fvg_zone})
def write_shadow_result(sh, res, pnl, diag=None):
    for lg in logs:
        if lg.get("id") == sh["log_id"]:
            lg[sh["field"]] = res
            lg[sh["field"] + "_pnl"] = pnl
            if diag and sh["field"] == "hypothetical_outcome" and res in ("WIN", "LOSS", "AMBIGUOUS"):
                lg["hypo_diag"] = diag
def update_shadows(df_m1):
    keep = []
    for sh in state["shadow_trades"]:
        since = pd.Timestamp(sh["since"])
        if sh.get("waiting_fill"):
            zone = sh.get("fvg_zone")
            if zone:
                z_low, z_high = zone
                sub = df_m1[df_m1.index > since]
                filled = False
                for ts, c in sub.iterrows():
                    if sh["direction"] == "BUY" and float(c["Low"]) <= z_high and float(c["Close"]) >= z_low and float(c["Close"]) > float(c["Open"]):
                        sh["entry"] = r2(z_high); sh["waiting_fill"] = False; sh["since"] = str(ts); filled = True; break
                    if sh["direction"] == "SELL" and float(c["High"]) >= z_low and float(c["Close"]) <= z_high and float(c["Close"]) < float(c["Open"]):
                        sh["entry"] = r2(z_low); sh["waiting_fill"] = False; sh["since"] = str(ts); filled = True; break
                if not filled:
                    if (pd.Timestamp(now_utc()) - since) > pd.Timedelta(minutes=90):
                        write_shadow_result(sh, "NO_FILL", None)
                    else:
                        keep.append(sh)
                    continue
            else:
                sh["waiting_fill"] = False
        diag = check_since_with_diag(sh["direction"], sh["entry"], sh["sl"], sh["tp"], since, df_m1)
        if diag is None and (pd.Timestamp(now_utc()) - since) > pd.Timedelta(hours=SHADOW_MAX_HOURS):
            diag = {"outcome": "NO_RESULT"}
        if diag:
            res = diag["outcome"]
            pnl = None
            if res == "WIN":
                pnl = round(sh["tp_pts"] * LOT - COMMISSION, 2)
            elif res == "LOSS":
                pnl = round(-sh["sl_pts"] * LOT - COMMISSION, 2)
            elif res == "AMBIGUOUS":
                pnl = None
            write_shadow_result(sh, res, pnl, diag)
        else:
            keep.append(sh)
    state["shadow_trades"] = keep
def add_trailing_sim(log_id, direction, entry, sl_pts, tp_hit_ts, m15_atr, actual_tp=None):
    trail_dist = max(150.0, round(1.5 * m15_atr, 2)) if m15_atr > 0 else 250.0
    tp_start = actual_tp if actual_tp is not None else (entry + TARGET_RR * sl_pts if direction == "BUY" else entry - TARGET_RR * sl_pts)
    init_stop = entry + 1.2 * sl_pts if direction == "BUY" else entry - 1.2 * sl_pts
    state["trailing_sims"].append({"log_id": log_id, "direction": direction, "entry": r2(entry), "sl_pts": r2(sl_pts), "tp_hit_ts": str(tp_hit_ts), "trail_dist": trail_dist, "peak_price": r2(tp_start), "trail_stop": r2(init_stop), "last_checked": str(tp_hit_ts)})
def update_trailing_sims(df_m1):
    keep = []
    now = pd.Timestamp(now_utc())
    for tr in state.get("trailing_sims", []):
        last_ts = pd.Timestamp(tr["last_checked"])
        start_ts = pd.Timestamp(tr["tp_hit_ts"])
        sub = df_m1[df_m1.index > last_ts]
        d = tr["direction"]
        done_price = None
        for ts, c in sub.iterrows():
            hi, lo = float(c["High"]), float(c["Low"])
            if d == "BUY":
                if lo <= tr["trail_stop"]:
                    done_price = tr["trail_stop"]; break
                if hi > tr["peak_price"]:
                    tr["peak_price"] = r2(hi); tr["trail_stop"] = max(tr["trail_stop"], r2(hi - tr["trail_dist"]))
            else:
                if hi >= tr["trail_stop"]:
                    done_price = tr["trail_stop"]; break
                if lo < tr["peak_price"]:
                    tr["peak_price"] = r2(lo); tr["trail_stop"] = min(tr["trail_stop"], r2(lo + tr["trail_dist"]))
            tr["last_checked"] = str(ts)
        if done_price is None and (now - start_ts) > pd.Timedelta(hours=TRAILING_MAX_HOURS):
            done_price = float(df_m1["Close"].iloc[-1])
        if done_price is not None:
            pts = (done_price - tr["entry"]) if d == "BUY" else (tr["entry"] - done_price)
            trail_rr = round(pts / max(1e-6, tr["sl_pts"]), 2)
            trail_pnl = round(pts * LOT - COMMISSION, 2)
            for lg in logs:
                if lg.get("id") == tr["log_id"]:
                    lg["trailing_result"] = {"exit_price": r2(done_price), "peak_price": tr["peak_price"], "trailing_rr": trail_rr, "trailing_pnl": trail_pnl}
        else:
            keep.append(tr)
    state["trailing_sims"] = keep

def manage_open_trade(df_m1, m15_atr):
    t = state["open_trade"]
    if not t:
        return
    entry_time = pd.Timestamp(t["entry_time"])
    if (pd.Timestamp(now_utc()) - entry_time) > pd.Timedelta(hours=OPEN_TRADE_TIMEOUT_HOURS):
        exit_price = float(df_m1["Close"].iloc[-1])
        pts = (exit_price - t["entry"]) if t["direction"] == "BUY" else (t["entry"] - exit_price)
        net_pnl = round(pts * LOT - COMMISSION, 2)
        result = "WIN" if pts > 0 else "LOSS"
        diag = {"outcome": "TIME_EXIT", "exit_time_ist": ist_str(), "duration_mins": int((pd.Timestamp(now_utc()) - entry_time).total_seconds() // 60), "mfe_pts": r2(max(0, pts)), "mae_pts": r2(max(0, -pts)), "mfe_rr": 0, "mae_rr": 0}
        state["balance"] = round(state["balance"] + net_pnl, 2)
        if result == "WIN":
            state["wins"] += 1
        else:
            state["losses"] += 1
            td = state.get("trades_today") or {}
            if td.get("date") == t.get("trade_date_ist"):
                td["losses"] = td.get("losses", 0) + 1; state["trades_today"] = td
        for lg in logs:
            if lg.get("id") == t["log_id"]:
                lg["actual_outcome"] = "TIME_EXIT"; lg["net_pnl"] = net_pnl; lg["trade_diag"] = diag
        state["open_trade"] = None
        send_tg(f"⏰ TRADE TIME EXIT (24h): {t['direction']} | Net PnL: ${net_pnl:+.2f} | Balance: ${state['balance']:,.2f} | [{VERSION}]")
        return
    diag = check_since_with_diag(t["direction"], t["entry"], t["sl"], t["tp"], entry_time, df_m1)
    if not diag:
        return
    raw_result = diag["outcome"]
    result = "LOSS" if raw_result == "AMBIGUOUS" else raw_result
    gross = abs(t["tp"] - t["entry"]) if result == "WIN" else -abs(t["entry"] - t["sl"])
    net_pnl = round(gross * LOT - COMMISSION, 2)
    state["balance"] = round(state["balance"] + net_pnl, 2)
    if result == "WIN":
        state["wins"] += 1
        if not t.get("capped"):
            add_trailing_sim(t["log_id"], t["direction"], t["entry"], abs(t["entry"] - t["sl"]), diag["exit_candle_utc"], m15_atr, actual_tp=t["tp"])
    else:
        state["losses"] += 1
        td = state.get("trades_today") or {}
        if td.get("date") == t.get("trade_date_ist"):
            td["losses"] = td.get("losses", 0) + 1; state["trades_today"] = td
    for lg in logs:
        if lg.get("id") == t["log_id"]:
            lg["actual_outcome"] = raw_result; lg["net_pnl"] = net_pnl; lg["trade_diag"] = diag
            if lg.get("fixed_1_2_outcome") == "SAME_AS_ACTUAL":
                lg["fixed_1_2_outcome"] = raw_result
    state["open_trade"] = None
    tot = state["wins"] + state["losses"]
    wr = round(state["wins"] / tot * 100, 1) if tot else 0
    send_tg(f"🔔 TRADE CLOSED: {'✅ WIN' if result == 'WIN' else '❌ LOSS'}{' (AMBIGUOUS)' if raw_result=='AMBIGUOUS' else ''}\n{t['direction']} (Grade {t.get('grade', '?')}) | Entry {t['entry']:,.2f} | SL {t['sl']:,.2f} | TP {t['tp']:,.2f}\nNet PnL (after ${COMMISSION:.0f} comm): ${net_pnl:+.2f}\nTime: {diag['duration_mins']} min | Exit: {diag['exit_time_ist']}\nMFE: +{diag['mfe_rr']}R ({diag['mfe_pts']:.0f} pts) | MAE: -{diag['mae_rr']}R ({diag['mae_pts']:.0f} pts)\nPaper Balance: ${state['balance']:,.2f} | WR: {wr}% ({state['wins']}W / {state['losses']}L)\nSignals: {state['total_signals']}/{REPORT_AT} | [{VERSION}]")
def format_context_lines(fractals, qual):
    frac_str = " | ".join(f"{tf} {ARROW[dr]}" for tf, dr in fractals.items())
    warn_str = "\n⚠️ Warnings: " + " | ".join(qual["warnings"]) if qual["warnings"] else "\n✅ Clean Quality Setup"
    bias_tag = "✅ saath" if qual["bias_aligned"] == "saath" else "⚠️ khilaaf" if qual["bias_aligned"] == "khilaaf" else "↔ neutral"
    return frac_str, warn_str, bias_tag

def render_chart_png(df_candles, direction, bos_level, fvg_zone, entry, sl, tp, title_line, magnet=None):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import matplotlib.patches as patches
    except ImportError:
        return None
    try:
        sub = df_candles.iloc[-45:].copy()
        if len(sub) < 10:
            return None
        fig, ax = plt.subplots(figsize=(10, 5.5), dpi=130)
        fig.patch.set_facecolor("#0f172a"); ax.set_facecolor("#0f172a")
        for i, (_, row) in enumerate(sub.iterrows()):
            o, h, l, c = float(row["Open"]), float(row["High"]), float(row["Low"]), float(row["Close"])
            col = "#22c55e" if c >= o else "#ef4444"
            ax.plot([i, i], [l, h], color=col, linewidth=1.0, zorder=2)
            body_lo, body_h = min(o, c), max(abs(c - o), 1.0)
            ax.add_patch(patches.Rectangle((i - 0.32, body_lo), 0.64, body_h, facecolor=col, edgecolor=col, zorder=3))
        n = len(sub); z_lo, z_hi = fvg_zone
        ax.axhspan(z_lo, z_hi, color="#6366f1", alpha=0.22, label=f"FVG {z_lo:,.0f}-{z_hi:,.0f}")
        ax.axhline(bos_level, color="#94a3b8", linestyle=":", linewidth=1.1, label=f"BOS {bos_level:,.0f}")
        ax.axhline(entry, color="#38bdf8", linestyle="--", linewidth=1.3, label=f"Entry {entry:,.0f}")
        ax.axhline(sl, color="#ef4444", linestyle="--", linewidth=1.3, label=f"SL {sl:,.0f}")
        ax.axhline(tp, color="#22c55e", linestyle="--", linewidth=1.3, label=f"TP {tp:,.0f}")
        if magnet:
            ax.axhspan(magnet["low"], magnet["high"], color="#f59e0b", alpha=0.18, label=f"Magnet {magnet['tf']} {magnet['kind']}")
        step = max(1, n // 6); ticks = list(range(0, n, step)); labels = [sub.index[t].tz_convert(IST).strftime("%d %b %H:%M") for t in ticks]
        ax.set_xticks(ticks); ax.set_xticklabels(labels, color="#cbd5e1", fontsize=8)
        ax.tick_params(axis="y", colors="#cbd5e1", labelsize=8); ax.grid(True, color="#1e293b", linestyle="-", linewidth=0.6)
        for sp in ax.spines.values():
            sp.set_color("#334155")
        ax.set_title(title_line, color="#f8fafc", fontsize=10.5, pad=10, fontweight="bold")
        ax.legend(loc="upper left", fontsize=7.5, facecolor="#1e293b", edgecolor="#334155", labelcolor="#f1f5f9")
        plt.tight_layout(); fig.savefig(CHART_FILE, facecolor=fig.get_facecolor()); plt.close(fig); return CHART_FILE
    except Exception as e:
        print("chart render error:", e); return None

def record_missed(p, reason):
    sig_id = next_sig_id()
    d = p["direction"]
    log_decision({"id": sig_id, "status": "MISSED", "reason": reason, "counts_as_signal": True, "direction": d, "bos_level": p["bos_level"], "impulse": p["impulse"], "fvg_zone": p["fvg_zone"], "quality": p.get("quality"), "fractals": p.get("fractals"), "hypothetical_entry": p.get("est_entry", p["market_entry"]), "hypothetical_outcome": "NO_FILL"})
    state["pending_setup"] = None
    why = {"BOS_INVALIDATED": "BOS toot gaya (M15 close wapas level ke paar)", "ZONE_BROKEN": "price FVG ko cheerkar paar nikal gaya", "EXPIRED_6_M15_CANDLES": "6 M15 candles me price FVG tak nahi lauta"}.get(reason, reason)
    send_tg(f"❎ SETUP CANCEL ({d})\n{why}.\nSignals: {state['total_signals']}/{REPORT_AT} | [{VERSION}]")
def resolve_pending(df_m1c, df_m5c, df_m15c, fractals, htf_zones):
    p = state["pending_setup"]; d = p["direction"]; z_low, z_high = p["fvg_zone"]; created = pd.Timestamp(p["created"]); bos_close = pd.Timestamp(p["bos_close_time"]); expire_time = bos_close + pd.Timedelta(minutes=15 * PENDING_EXPIRY_M15); now = pd.Timestamp(now_utc()); events = []
    for ts, c in df_m15c[df_m15c.index >= bos_close].iterrows():
        bad = (d == "BUY" and c["Close"] < p["bos_level"]) or (d == "SELL" and c["Close"] > p["bos_level"])
        if bad:
            events.append((ts + pd.Timedelta(minutes=15), 0, "BOS_INVALIDATED", None)); break
    for ts, c in df_m1c[df_m1c.index >= created].iterrows():
        t_close = ts + pd.Timedelta(minutes=1)
        if t_close > expire_time:
            break
        if d == "BUY" and c["Low"] <= z_high:
            if c["Close"] < z_low:
                events.append((t_close, 1, "ZONE_BROKEN", None)); break
            if c["Close"] > c["Open"]:
                events.append((t_close, 1, "FILL", (ts, z_high))); break
            else:
                continue
        if d == "SELL" and c["High"] >= z_low:
            if c["Close"] > z_high:
                events.append((t_close, 1, "ZONE_BROKEN", None)); break
            if c["Close"] < c["Open"]:
                events.append((t_close, 1, "FILL", (ts, z_low))); break
            else:
                continue
    if now >= expire_time:
        events.append((expire_time, 2, "EXPIRED_6_M15_CANDLES", None))
    if not events:
        return
    events.sort(key=lambda e: (e[0], e[1])); ev_time, _, ev_type, payload = events[0]
    if ev_type != "FILL":
        record_missed(p, ev_type); return
    fill_candle_ts, entry = payload; sig_id = next_sig_id(); fill_date = ev_time.tz_convert(IST).strftime("%Y-%m-%d")
    m15_slice = upto(df_m15c, 15, ev_time); m15_atr = latest_atr(m15_slice)
    if d == "BUY":
        struct_low = float(m15_slice["Low"].iloc[-10:].min()) if len(m15_slice) >= 10 else p["sl"]
        struct_sl = struct_low - 0.2 * m15_atr if m15_atr > 0 else struct_low
        struct_pts = abs(entry - struct_sl)
    else:
        struct_high = float(m15_slice["High"].iloc[-10:].max()) if len(m15_slice) >= 10 else p["sl"]
        struct_sl = struct_high + 0.2 * m15_atr if m15_atr > 0 else struct_high
        struct_pts = abs(struct_sl - entry)
    final_sl_pts = round(max(MIN_SL_PTS, 1.5 * m15_atr if m15_atr > 0 else MIN_SL_PTS, struct_pts), 2)
        if d == "BUY":
        sl = r2(entry - final_sl_pts)
        tp12 = r2(entry + TARGET_RR * final_sl_pts)
    else:
        sl = r2(entry + final_sl_pts)
        tp12 = r2(entry - TARGET_RR * final_sl_pts) 
