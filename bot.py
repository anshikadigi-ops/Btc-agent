"""
ICT Quality Sniper — Paper & Chart Analysis Bot (v2.3-ICT-Quality)
Env vars: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
Deps: yfinance pandas requests matplotlib

v2.3 Upgrades over v2.2:
 1. Multi-Timeframe Context (M, W, D, H4, H1, M15) via Swing Fractals
 2. Daily Morning Bias Briefing (once daily after 00:00 UTC / 05:30 IST) + Invalidation check
 3. HTF POI Magnet (H4/Daily untouched FVG/OB near or beyond SL) + H1-Monthly opposing POI warnings
 4. Quality Gates & Scoring (0-100):
    - Max 2 quality trades/day + 2-loss daily stop
    - Active Session Filter (09:00 - 22:59 IST; off-hours shadow-tracked silently)
    - Hard block when BOTH Daily & H4 oppose trade direction, or Quality Score < 55
    - Single-TF conflicts, HTF opposing POIs, wick/ATR notes logged in Warning Mode
 5. Deep Diagnostics Logging: MFE/MAE (in pts & R), SL/ATR ratio, exact exit time & duration,
    plus post-TP trailing simulation
 6. Delayed-cron BOS safety (checks last 2 closed M15 candles with duplicate tracking)
 7. Annotated dark-mode Candlestick Chart PNG sent to Telegram on Setup & Entry alerts
"""
import os
import json
import time
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timezone, timedelta

VERSION = "v2.3-ICT-Quality"
IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = "state.json"
LOG_FILE = "signals_log.json"
CHART_FILE = "chart_tmp.png"

START_BALANCE = 10000.00
LOT = 0.15
COMMISSION = 6.00
MIN_SL_PTS = 200.0
MIN_NET_RR = 1.50
TARGET_RR = 2.0

# Quality & Risk Controls (1-2 quality trades/day)
MAX_TRADES_PER_DAY = 2
MAX_LOSSES_PER_DAY = 2
MIN_QUALITY_SCORE = 55
ACTIVE_SESSION_IST = (9, 23)  # 09:00 IST inclusive to 23:00 IST exclusive (09:00-22:59)
BLOCK_COUNTER_BOTH_HTF = True
SILENT_OFF_HOURS_BLOCK = True

# Structure & Zone Thresholds
IMPULSE_BODY_ATR = 1.2
IMPULSE_BODY_RANGE = 0.60
ENTRY_FVG_MIN_ATR = 0.30
ZONE_MIN_ATR = 0.40
TP_BUFFER = 10.0
PENDING_EXPIRY_M15 = 6
SHADOW_MAX_HOURS = 72
TRAILING_MAX_HOURS = 24
REPORT_AT = 50
MAX_LOGS = 3000

ARROW = {"UP": "↑", "DOWN": "↓", "RANGE": "↔"}

state = None
logs = None


# ----------------------------------------------------------------- utils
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
    upgraded = False
    if os.path.exists(STATE_FILE) and os.path.getsize(STATE_FILE) > 0:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        if st.get("version") != VERSION:
            st = default_state()
            upgraded = True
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
    return st, upgraded


def load_logs():
    if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 0:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_all():
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, default=str)
    with open(LOG_FILE, "w", encoding="utf-8") as f:
        json.dump(logs[-MAX_LOGS:], f, indent=1, default=str)


def send_tg(msg):
    try:
        token = os.environ["TELEGRAM_TOKEN"].strip()
        chat = os.environ["TELEGRAM_CHAT_ID"].strip()
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": msg},
            timeout=15,
        )
    except Exception as e:
        print("telegram error:", e)


def send_tg_with_chart(msg, chart_path=None, caption=None):
    """Send chart image (if rendered) followed by or with full analysis text."""
    sent_photo = False
    if chart_path and os.path.exists(chart_path):
        try:
            token = os.environ["TELEGRAM_TOKEN"].strip()
            chat = os.environ["TELEGRAM_CHAT_ID"].strip()
            cap = (caption or msg)[:950]
            with open(chart_path, "rb") as img:
                resp = requests.post(
                    f"https://api.telegram.org/bot{token}/sendPhoto",
                    data={"chat_id": chat, "caption": cap},
                    files={"photo": img},
                    timeout=20,
                )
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


# ----------------------------------------------------------------- data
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
    return (
        df.resample(rule, origin="epoch")
        .agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"})
        .dropna()
    )


def upto(df, minutes, t):
    return df[df.index + pd.Timedelta(minutes=minutes) <= t]


def atr_series(df, n=14):
    pc = df["Close"].shift(1)
    tr = pd.concat(
        [df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()],
        axis=1,
    ).max(axis=1)
    return tr.rolling(n).mean()


def latest_atr(df, n=14):
    if df is None or len(df) < n + 1:
        return 0.0
    v = atr_series(df, n).iloc[-1]
    return 0.0 if pd.isna(v) else float(v)


# -------------------------------------------------------- structure & MTF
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
    """Determine trend bias from last 2 swing highs and 2 swing lows."""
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
    """Find untouched FVG and Order Block zones. Returns (bull_zones, bear_zones)."""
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
    """Check last 2 closed M15 candles (newest first) so delayed GitHub runs don't miss setups."""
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
    """Find impulsive candle + closed untouched FVG behind it."""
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
        return {
            "tf": tf,
            "time": str(df.index[i]),
            "body": r2(body),
            "atr": r2(a),
            "body_atr": round(body / a, 2),
            "opp_wick_pct": opp_wick_pct,
            "fvg_zone": [r2(gap_low), r2(gap_high)],
            "sl_base": r2(sl_base),
        }
    return None


# --------------------------------------------------- Daily Bias Briefing
def format_poi_summary(zones, price, side_label, limit=2):
    if not zones:
        return f"{side_label}: koi nazdeeki untouched POI nahi"
    parts = []
    for z in zones[:limit]:
        dist = round(abs(price - (z["high"] if price > z["high"] else z["low"])), 0)
        parts.append(f"{z['tf']} {z['kind']} {z['low']:,.0f}-{z['high']:,.0f} ({dist:.0f} pts)")
    return f"{side_label}: " + " | ".join(parts)


def manage_daily_brief(df_d1, df_w1, df_mo, h4c, df_m1, now):
    """Compute Daily/Weekly/Monthly bias once per UTC day (after 00:00 UTC / 05:30 IST)."""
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

        brief = {
            "date_utc": today_utc,
            "date_ist": now.tz_convert(IST).strftime("%Y-%m-%d"),
            "created_utc": str(now),
            "bias": bias,
            "m_dir": m_dir,
            "w_dir": w_dir,
            "d_dir": d_dir,
            "prev_high": prev_hi,
            "prev_low": prev_lo,
            "inv_level": inv_level,
            "invalidated": False,
            "h4_warned": False,
            "htf_pois": tracked_pois,
            "daily_bull_zones": b_d,
            "daily_bear_zones": s_d,
            "weekly_bull_zones": b_w,
            "weekly_bear_zones": s_w,
        }
        state["daily_brief"] = brief

        action_note = (
            "Aaj BUY setup 'saath' gine jayenge, SELL par ⚠️ warning."
            if bias == "BULLISH"
            else "Aaj SELL setup 'saath' gine jayenge, BUY par ⚠️ warning."
            if bias == "BEARISH"
            else "Daily range me hai — dono taraf H4/H1 ke hisaab se savdhani."
        )
        inv_txt = (
            f"Bias invalid tab hoga jab Daily close {inv_level:,.2f} ke {'neeche' if bias == 'BULLISH' else 'upar'} band ho."
            if inv_level
            else "Clear invalidation level nahi (RANGE day)."
        )
        send_tg(
            f"🌅 AAJ KA BIAS — {bias} ({brief['date_ist']})\n\n"
            f"Monthly {ARROW[m_dir]} | Weekly {ARROW[w_dir]} | Daily {ARROW[d_dir]}\n"
            + (f"⚠️ {conflict}\n" if conflict else "")
            + f"Kal ki High / Low : {prev_hi:,.2f} / {prev_lo:,.2f}\n"
            f"{format_poi_summary(below_pois, price, 'Neeche POI')}\n"
            f"{format_poi_summary(above_pois, price, 'Upar POI')}\n"
            f"{inv_txt}\n"
            f"{action_note}\n[{VERSION}]"
        )
        return

    created_ts = pd.Timestamp(brief["created_utc"])
    sub_m1 = df_m1[df_m1.index >= created_ts]
    if not sub_m1.empty:
        lo_since, hi_since = float(sub_m1["Low"].min()), float(sub_m1["High"].max())
        zone_lists = [
            brief.get("htf_pois", []),
            brief.get("daily_bull_zones", []),
            brief.get("daily_bear_zones", []),
            brief.get("weekly_bull_zones", []),
            brief.get("weekly_bear_zones", []),
        ]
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
                send_tg(
                    f"⚠️ INTRADAY STRUCTURE WARNING\n"
                    f"H4 candle ne Daily invalidation level ({inv:,.2f}) ke paar close diya (Close: {lc:,.2f}).\n"
                    f"Aaj ke {b} bias par ab extra savdhani rakho."
                )


# ---------------------------------------------- Quality & HTF Evaluation
def evaluate_quality(direction, entry, sl, tp12, sl_pts, impulse, bos_swept, m15_atr,
                     fractals, htf_zones, ev_time):
    """Score setup 0-100, detect HTF Magnet / opposing POIs, and decide hard-blocks vs warnings."""
    warnings = []
    score = 0
    brief = state.get("daily_brief") or {}
    d_bias = brief.get("bias", "NEUTRAL")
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
    elif BLOCK_COUNTER_BOTH_HTF and both_htf_opp:
        block_reason = "COUNTER_BOTH_DAILY_AND_H4"
    elif score < MIN_QUALITY_SCORE:
        block_reason = f"LOW_QUALITY_SCORE ({score}/{MIN_QUALITY_SCORE})"

    return {
        "score": score,
        "grade": grade,
        "bias_aligned": bias_aligned,
        "daily_bias": d_bias,
        "in_session": in_session,
        "sl_m15_atr": sl_atr,
        "magnet": magnet_info,
        "opposing_htf": opp_poi,
        "warnings": warnings,
        "block_reason": block_reason,
    }


# ------------------------------------------- diagnostics & outcome checking
def check_since_with_diag(direction, entry, sl, tp, since_ts, df_m1):
    """Scan M1 candles after since_ts for SL/TP hit + MFE/MAE + exact exit time."""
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

        if sl_hit or tp_hit:
            res = "LOSS" if sl_hit else "WIN"
            exit_ts = ts + pd.Timedelta(minutes=1)
            dur_mins = int((exit_ts - since_ts).total_seconds() // 60)
            return {
                "outcome": res,
                "exit_candle_utc": str(ts),
                "exit_time_utc": str(exit_ts),
                "exit_time_ist": ist_str(exit_ts),
                "duration_mins": max(1, dur_mins),
                "mfe_pts": r2(mfe_pts),
                "mae_pts": r2(mae_pts),
                "mfe_rr": round(mfe_pts / risk_pts, 2),
                "mae_rr": round(mae_pts / risk_pts, 2),
            }
    return None


def add_shadow(log_id, direction, entry, sl, tp, since_ts, field):
    state["shadow_trades"].append({
        "log_id": log_id, "direction": direction, "entry": r2(entry),
        "sl": r2(sl), "tp": r2(tp),
        "sl_pts": r2(abs(entry - sl)), "tp_pts": r2(abs(tp - entry)),
        "since": str(since_ts), "field": field,
    })


def update_shadows(df_m1):
    keep = []
    for sh in state["shadow_trades"]:
        since = pd.Timestamp(sh["since"])
        diag = check_since_with_diag(sh["direction"], sh["entry"], sh["sl"], sh["tp"], since, df_m1)
        if diag is None and (pd.Timestamp(now_utc()) - since) > pd.Timedelta(hours=SHADOW_MAX_HOURS):
            diag = {"outcome": "NO_RESULT"}
        if diag:
            res = diag["outcome"]
            pnl = None
            if res in ("WIN", "LOSS"):
                pts = sh["tp_pts"] if res == "WIN" else -sh["sl_pts"]
                pnl = round(pts * LOT - COMMISSION, 2)
            for lg in logs:
                if lg.get("id") == sh["log_id"]:
                    lg[sh["field"]] = res
                    lg[sh["field"] + "_pnl"] = pnl
                    if sh["field"] == "hypothetical_outcome" and res in ("WIN", "LOSS"):
                        lg["hypo_diag"] = diag
        else:
            keep.append(sh)
    state["shadow_trades"] = keep


def add_trailing_sim(log_id, direction, entry, sl_pts, tp_hit_ts, m15_atr):
    """Simulate holding past 1:2 TP by locking +1.2R and trailing by 1.5 * M15 ATR."""
    trail_dist = max(150.0, round(1.5 * m15_atr, 2)) if m15_atr > 0 else 250.0
    tp12 = entry + TARGET_RR * sl_pts if direction == "BUY" else entry - TARGET_RR * sl_pts
    init_stop = entry + 1.2 * sl_pts if direction == "BUY" else entry - 1.2 * sl_pts
    state["trailing_sims"].append({
        "log_id": log_id,
        "direction": direction,
        "entry": r2(entry),
        "sl_pts": r2(sl_pts),
        "tp_hit_ts": str(tp_hit_ts),
        "trail_dist": trail_dist,
        "peak_price": r2(tp12),
        "trail_stop": r2(init_stop),
        "last_checked": str(tp_hit_ts),
    })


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
                    done_price = tr["trail_stop"]
                    break
                if hi > tr["peak_price"]:
                    tr["peak_price"] = r2(hi)
                    tr["trail_stop"] = max(tr["trail_stop"], r2(hi - tr["trail_dist"]))
            else:
                if hi >= tr["trail_stop"]:
                    done_price = tr["trail_stop"]
                    break
                if lo < tr["peak_price"]:
                    tr["peak_price"] = r2(lo)
                    tr["trail_stop"] = min(tr["trail_stop"], r2(lo + tr["trail_dist"]))
            tr["last_checked"] = str(ts)

        if done_price is None and (now - start_ts) > pd.Timedelta(hours=TRAILING_MAX_HOURS):
            done_price = float(df_m1["Close"].iloc[-1])

        if done_price is not None:
            pts = (done_price - tr["entry"]) if d == "BUY" else (tr["entry"] - done_price)
            trail_rr = round(pts / max(1e-6, tr["sl_pts"]), 2)
            trail_pnl = round(pts * LOT - COMMISSION, 2)
            for lg in logs:
                if lg.get("id") == tr["log_id"]:
                    lg["trailing_result"] = {
                        "exit_price": r2(done_price),
                        "peak_price": tr["peak_price"],
                        "trailing_rr": trail_rr,
                        "trailing_pnl": trail_pnl,
                    }
        else:
            keep.append(tr)
    state["trailing_sims"] = keep


# ---------------------------------------------------------- open trade
def manage_open_trade(df_m1, m15_atr):
    t = state["open_trade"]
    if not t:
        return
    diag = check_since_with_diag(t["direction"], t["entry"], t["sl"], t["tp"], pd.Timestamp(t["entry_time"]), df_m1)
    if not diag:
        return
    result = diag["outcome"]
    gross = abs(t["tp"] - t["entry"]) if result == "WIN" else -abs(t["entry"] - t["sl"])
    net_pnl = round(gross * LOT - COMMISSION, 2)
    state["balance"] = round(state["balance"] + net_pnl, 2)
    if result == "WIN":
        state["wins"] += 1
        add_trailing_sim(t["log_id"], t["direction"], t["entry"], abs(t["entry"] - t["sl"]), diag["exit_candle_utc"], m15_atr)
    else:
        state["losses"] += 1
        td = state.get("trades_today") or {}
        if td.get("date") == t.get("trade_date_ist"):
            td["losses"] = td.get("losses", 0) + 1
            state["trades_today"] = td

    for lg in logs:
        if lg.get("id") == t["log_id"]:
            lg["actual_outcome"] = result
            lg["net_pnl"] = net_pnl
            lg["trade_diag"] = diag
            if lg.get("fixed_1_2_outcome") == "SAME_AS_ACTUAL":
                lg["fixed_1_2_outcome"] = result

    state["open_trade"] = None
    tot = state["wins"] + state["losses"]
    wr = round(state["wins"] / tot * 100, 1) if tot else 0
    send_tg(
        f"🔔 TRADE CLOSED: {'✅ WIN' if result == 'WIN' else '❌ LOSS'}\n"
        f"{t['direction']} (Grade {t.get('grade', '?')}) | Entry {t['entry']:,.2f} | SL {t['sl']:,.2f} | TP {t['tp']:,.2f}\n"
        f"Net PnL (after ${COMMISSION:.0f} comm): ${net_pnl:+.2f}\n"
        f"Time: {diag['duration_mins']} min | Exit: {diag['exit_time_ist']}\n"
        f"MFE: +{diag['mfe_rr']}R ({diag['mfe_pts']:.0f} pts) | MAE: -{diag['mae_rr']}R ({diag['mae_pts']:.0f} pts)\n"
        f"Paper Balance: ${state['balance']:,.2f} | WR: {wr}% ({state['wins']}W / {state['losses']}L)\n"
        f"Signals: {state['total_signals']}/{REPORT_AT} | [{VERSION}]"
    )


def format_context_lines(fractals, qual):
    frac_str = " | ".join(f"{tf} {ARROW[dr]}" for tf, dr in fractals.items())
    warn_str = "\n⚠️ Warnings: " + " | ".join(qual["warnings"]) if qual["warnings"] else "\n✅ Clean Quality Setup"
    bias_tag = "✅ saath" if qual["bias_aligned"] == "saath" else "⚠️ khilaaf" if qual["bias_aligned"] == "khilaaf" else "↔ neutral"
    return frac_str, warn_str, bias_tag


# ------------------------------------------------------ chart rendering
def render_chart_png(df_candles, direction, bos_level, fvg_zone, entry, sl, tp, title_line, magnet=None):
    """Render a clean dark-mode candlestick chart with BOS, FVG, Entry, SL, TP, and HTF Magnet."""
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
        fig.patch.set_facecolor("#0f172a")
        ax.set_facecolor("#0f172a")

        for i, (_, row) in enumerate(sub.iterrows()):
            o, h, l, c = float(row["Open"]), float(row["High"]), float(row["Low"]), float(row["Close"])
            col = "#22c55e" if c >= o else "#ef4444"
            ax.plot([i, i], [l, h], color=col, linewidth=1.0, zorder=2)
            body_lo, body_h = min(o, c), max(abs(c - o), 1.0)
            ax.add_patch(patches.Rectangle((i - 0.32, body_lo), 0.64, body_h, facecolor=col, edgecolor=col, zorder=3))

        n = len(sub)
        z_lo, z_hi = fvg_zone
        ax.axhspan(z_lo, z_hi, color="#6366f1", alpha=0.22, label=f"FVG {z_lo:,.0f}-{z_hi:,.0f}")
        ax.axhline(bos_level, color="#94a3b8", linestyle=":", linewidth=1.1, label=f"BOS {bos_level:,.0f}")
        ax.axhline(entry, color="#38bdf8", linestyle="--", linewidth=1.3, label=f"Entry {entry:,.0f}")
        ax.axhline(sl, color="#ef4444", linestyle="--", linewidth=1.3, label=f"SL {sl:,.0f}")
        ax.axhline(tp, color="#22c55e", linestyle="--", linewidth=1.3, label=f"TP {tp:,.0f}")

        if magnet:
            ax.axhspan(magnet["low"], magnet["high"], color="#f59e0b", alpha=0.18,
                       label=f"Magnet {magnet['tf']} {magnet['kind']}")

        step = max(1, n // 6)
        ticks = list(range(0, n, step))
        labels = [sub.index[t].tz_convert(IST).strftime("%d %b %H:%M") for t in ticks]
        ax.set_xticks(ticks)
        ax.set_xticklabels(labels, color="#cbd5e1", fontsize=8)
        ax.tick_params(axis="y", colors="#cbd5e1", labelsize=8)
        ax.grid(True, color="#1e293b", linestyle="-", linewidth=0.6)
        for sp in ax.spines.values():
            sp.set_color("#334155")

        ax.set_title(title_line, color="#f8fafc", fontsize=10.5, pad=10, fontweight="bold")
        ax.legend(loc="upper left", fontsize=7.5, facecolor="#1e293b", edgecolor="#334155", labelcolor="#f1f5f9")
        plt.tight_layout()
        fig.savefig(CHART_FILE, facecolor=fig.get_facecolor())
        plt.close(fig)
        return CHART_FILE
    except Exception as e:
        print("chart render error:", e)
        return None


# ------------------------------------------------------ pending setups
def record_missed(p, reason):
    sig_id = next_sig_id()
    d = p["direction"]
    entry = p["market_entry"]
    sl_pts = max(MIN_SL_PTS, abs(entry - p["sl"]))
    sl = entry - sl_pts if d == "BUY" else entry + sl_pts
    tp = entry + TARGET_RR * sl_pts if d == "BUY" else entry - TARGET_RR * sl_pts
    log_decision({
        "id": sig_id, "status": "MISSED", "reason": reason, "counts_as_signal": True,
        "direction": d, "bos_level": p["bos_level"], "impulse": p["impulse"],
        "fvg_zone": p["fvg_zone"], "quality": p.get("quality"), "fractals": p.get("fractals"),
        "hypothetical_entry": r2(entry), "hypothetical_outcome": "PENDING",
    })
    add_shadow(sig_id, d, entry, sl, tp, pd.Timestamp(p["created"]), "hypothetical_outcome")
    state["pending_setup"] = None
    why = {
        "BOS_INVALIDATED": "BOS toot gaya (M15 close wapas level ke paar)",
        "ZONE_BROKEN": "price FVG ko cheerkar paar nikal gaya",
        "EXPIRED_6_M15_CANDLES": "6 M15 candles me price FVG tak nahi lauta",
    }.get(reason, reason)
    send_tg(
        f"❎ SETUP CANCEL ({d})\n{why}.\n"
        f"Signals: {state['total_signals']}/{REPORT_AT} | [{VERSION}]"
    )


def resolve_pending(df_m1c, df_m5c, df_m15c, fractals, htf_zones):
    p = state["pending_setup"]
    d = p["direction"]
    z_low, z_high = p["fvg_zone"]
    created = pd.Timestamp(p["created"])
    bos_close = pd.Timestamp(p["bos_close_time"])
    expire_time = bos_close + pd.Timedelta(minutes=15 * PENDING_EXPIRY_M15)
    now = pd.Timestamp(now_utc())
    events = []

    for ts, c in df_m15c[df_m15c.index >= bos_close].iterrows():
        bad = (d == "BUY" and c["Close"] < p["bos_level"]) or (d == "SELL" and c["Close"] > p["bos_level"])
        if bad:
            events.append((ts + pd.Timedelta(minutes=15), 0, "BOS_INVALIDATED", None))
            break

    for ts, c in df_m1c[df_m1c.index >= created].iterrows():
        t_close = ts + pd.Timedelta(minutes=1)
        if t_close > expire_time:
            break
        if d == "BUY" and c["Low"] <= z_high:
            if c["Close"] >= z_low:
                events.append((t_close, 1, "FILL", (ts, z_high)))
            else:
                events.append((t_close, 1, "ZONE_BROKEN", None))
            break
        if d == "SELL" and c["High"] >= z_low:
            if c["Close"] <= z_high:
                events.append((t_close, 1, "FILL", (ts, z_low)))
            else:
                events.append((t_close, 1, "ZONE_BROKEN", None))
            break

    if now >= expire_time:
        events.append((expire_time, 2, "EXPIRED_6_M15_CANDLES", None))

    if not events:
        return
    events.sort(key=lambda e: (e[0], e[1]))
    ev_time, _, ev_type, payload = events[0]

    if ev_type != "FILL":
        record_missed(p, ev_type)
        return

    fill_candle_ts, entry = payload
    sig_id = next_sig_id()
    fill_date = ev_time.tz_convert(IST).strftime("%Y-%m-%d")

    final_sl_pts = max(MIN_SL_PTS, round(abs(entry - p["sl"]), 2))
    sl = r2(entry - final_sl_pts if d == "BUY" else entry + final_sl_pts)
    tp12 = r2(entry + TARGET_RR * final_sl_pts if d == "BUY" else entry - TARGET_RR * final_sl_pts)

    m15_slice = upto(df_m15c, 15, ev_time)
    m15_atr = latest_atr(m15_slice)
    qual = evaluate_quality(
        d, entry, sl, tp12, final_sl_pts, p["impulse"], p.get("bos_swept", False),
        m15_atr, fractals, htf_zones, ev_time,
    )

    filters = {"M15_BOS": "PASS", "IMPULSE_FVG": "PASS", "QUALITY_SCORE": f"{qual['grade']} ({qual['score']}/100)"}
    base = {
        "id": sig_id, "counts_as_signal": True, "direction": d, "bos_level": p["bos_level"],
        "impulse": p["impulse"], "fvg_zone": p["fvg_zone"], "entry": r2(entry),
        "fractals": fractals, "quality": qual, "bos_swept": p.get("bos_swept", False),
    }

    n_today, losses_today = today_stats(fill_date)
    if MAX_TRADES_PER_DAY and n_today >= MAX_TRADES_PER_DAY:
        filters["DAILY_LIMIT"] = "BLOCK"
        log_decision({**base, "status": "BLOCKED", "reason": "DAILY_TRADE_LIMIT",
                      "filters": filters, "sl": sl, "tp": tp12, "hypothetical_outcome": "PENDING"})
        add_shadow(sig_id, d, entry, sl, tp12, fill_candle_ts, "hypothetical_outcome")
        state["pending_setup"] = None
        send_tg(f"🚫 SETUP SKIPPED ({d}): Aaj ke {MAX_TRADES_PER_DAY} quality trades ho chuke.")
        return

    if MAX_LOSSES_PER_DAY and losses_today >= MAX_LOSSES_PER_DAY:
        filters["DAILY_LOSS_STOP"] = "BLOCK"
        log_decision({**base, "status": "BLOCKED", "reason": "DAILY_LOSS_STOP",
                      "filters": filters, "sl": sl, "tp": tp12, "hypothetical_outcome": "PENDING"})
        add_shadow(sig_id, d, entry, sl, tp12, fill_candle_ts, "hypothetical_outcome")
        state["pending_setup"] = None
        send_tg(f"🚫 SETUP SKIPPED ({d}): Aaj {losses_today} losses ho chuke — capital protection active.")
        return

    if qual["block_reason"]:
        filters["QUALITY_GATE"] = f"BLOCK ({qual['block_reason']})"
        log_decision({**base, "status": "BLOCKED", "reason": qual["block_reason"],
                      "filters": filters, "sl": sl, "tp": tp12, "hypothetical_outcome": "PENDING"})
        add_shadow(sig_id, d, entry, sl, tp12, fill_candle_ts, "hypothetical_outcome")
        state["pending_setup"] = None
        if not (SILENT_OFF_HOURS_BLOCK and not qual["in_session"]):
            send_tg(
                f"🚫 LOW QUALITY SETUP BLOCKED ({d} | {qual['grade']} {qual['score']}/100)\n"
                f"Reason: {qual['block_reason']}\n"
                + ("Warnings: " + "; ".join(qual["warnings"]) if qual["warnings"] else "")
            )
        return

    b5, s5 = find_zones(upto(df_m5c, 5, ev_time), "M5", limit=45)
    b15, s15 = find_zones(m15_slice, "M15", limit=45)
    capped, cap_note, tp = False, "Clean path to 1:2", tp12
    if d == "BUY":
        barriers = [z for z in (s5 + s15) if entry < z["low"] < tp12]
        if barriers:
            z = min(barriers, key=lambda x: x["low"])
            tp, capped = r2(z["low"] - TP_BUFFER), True
            cap_note = f"Capped before {z['tf']} {z['kind']} ({z['low']}-{z['high']})"
    else:
        barriers = [z for z in (b5 + b15) if tp12 < z["high"] < entry]
        if barriers:
            z = max(barriers, key=lambda x: x["high"])
            tp, capped = r2(z["high"] + TP_BUFFER), True
            cap_note = f"Capped above {z['tf']} {z['kind']} ({z['low']}-{z['high']})"

    net_risk = round(final_sl_pts * LOT + COMMISSION, 2)
    reward_pts = max(0.0, (tp - entry) if d == "BUY" else (entry - tp))
    net_reward = round(reward_pts * LOT - COMMISSION, 2)
    net_rr = round(net_reward / net_risk, 2) if net_risk > 0 else 0

    if net_rr < MIN_NET_RR:
        filters["NET_RR_CHECK"] = f"BLOCK ({net_rr} < {MIN_NET_RR})"
        log_decision({**base, "status": "BLOCKED", "reason": "NET_RR_TOO_LOW", "filters": filters,
                      "sl": sl, "tp": tp, "capped": capped, "cap_note": cap_note, "net_rr": net_rr,
                      "hypothetical_outcome": "PENDING", "fixed_1_2_outcome": "PENDING"})
        add_shadow(sig_id, d, entry, sl, tp, fill_candle_ts, "hypothetical_outcome")
        add_shadow(sig_id, d, entry, sl, tp12, fill_candle_ts, "fixed_1_2_outcome")
        state["pending_setup"] = None
        send_tg(f"🚫 SETUP BLOCK ({d}): Net RR {net_rr} < {MIN_NET_RR} ({cap_note}).")
        return

    state["trades_today"] = {"date": fill_date, "n": n_today + 1, "losses": losses_today}
    state["open_trade"] = {
        "log_id": sig_id, "direction": d, "entry": r2(entry), "sl": sl, "tp": tp,
        "tp_1_to_2": tp12, "entry_time": str(fill_candle_ts), "capped": capped,
        "net_rr": net_rr, "lot": LOT, "grade": qual["grade"], "score": qual["score"],
        "trade_date_ist": fill_date,
    }
    log_decision({**base, "status": "EXECUTED", "filters": filters, "sl": sl, "tp": tp,
                  "tp_1_to_2": tp12, "capped": capped, "cap_note": cap_note, "net_rr": net_rr,
                  "actual_outcome": "PENDING",
                  "fixed_1_2_outcome": "PENDING" if capped else "SAME_AS_ACTUAL"})
    if capped:
        add_shadow(sig_id, d, entry, sl, tp12, fill_candle_ts, "fixed_1_2_outcome")
    state["pending_setup"] = None

    frac_str, warn_str, bias_tag = format_context_lines(fractals, qual)
    chart_path = render_chart_png(
        df_m15c, d, p["bos_level"], p["fvg_zone"], entry, sl, tp,
        f"BTC-USD | {d} ENTRY | Grade {qual['grade']} ({qual['score']}/100) | {VERSION}",
        magnet=qual.get("magnet"),
    )
    msg = (
        f"🚨 ENTRY TRIGGERED — {d} {'📈' if d == 'BUY' else '📉'} [Grade {qual['grade']} • {qual['score']}/100]\n\n"
        f"Entry     : {entry:,.2f} (FVG edge)\n"
        f"Stop Loss : {sl:,.2f} ({final_sl_pts:.0f} pts | SL/ATR: {qual['sl_m15_atr']}x)\n"
        f"Target TP : {tp:,.2f} (Net RR 1:{net_rr})\n"
        f"TP Note   : {cap_note}\n"
        f"Fractal   : {frac_str}\n"
        f"Daily Bias: {qual['daily_bias']} ({bias_tag})\n"
        f"Impulse   : {p['impulse']['tf']} ({p['impulse'].get('body_atr')}x ATR) | BOS {'Sweep ✅' if p.get('bos_swept') else 'Break'}\n"
        f"Entry Time: {ev_time.tz_convert(IST).strftime('%d %b %H:%M')} IST"
        f"{warn_str}\n\n"
        f"Balance: ${state['balance']:,.2f} | Signals: {state['total_signals']}/{REPORT_AT} | [{VERSION}]"
    )
    send_tg_with_chart(msg, chart_path, caption=f"🚨 {d} ENTRY | Grade {qual['grade']} ({qual['score']}/100) | Entry {entry:,.2f} | SL {sl:,.2f} | TP {tp:,.2f}")


# ------------------------------------------------------- setup detection
def detect_setup(df_m1c, df_m3c, df_m15c, fractals, htf_zones):
    processed = state.get("processed_bos") or []
    bos = detect_bos(df_m15c, processed)
    if not bos:
        return
    key = str(bos["candle"])
    processed.append(key)
    state["processed_bos"] = processed[-24:]

    d = bos["direction"]
    bos_close = bos["candle"] + pd.Timedelta(minutes=15)
    min_time = bos["candle"] - pd.Timedelta(minutes=15)

    diag3, diag1 = {}, {}
    found = find_impulse_fvg(df_m3c, d, "3m", min_time, 30, diag3)
    if not found:
        found = find_impulse_fvg(df_m1c, d, "1m", min_time, 90, diag1)
    if not found:
        log_decision({
            "id": f"EVT-{int(now_utc().timestamp())}", "status": "NO_SETUP",
            "reason": "BOS mila par impulse+untouched FVG nahi", "counts_as_signal": False,
            "direction": d, "bos_level": bos["level"], "diag": {"3m": diag3, "1m": diag1},
        })
        return

    z_low, z_high = found["fvg_zone"]
    est_entry = z_high if d == "BUY" else z_low
    est_sl_pts = max(MIN_SL_PTS, abs(est_entry - found["sl_base"]))
    est_sl = est_entry - est_sl_pts if d == "BUY" else est_entry + est_sl_pts
    est_tp = est_entry + TARGET_RR * est_sl_pts if d == "BUY" else est_entry - TARGET_RR * est_sl_pts

    now_ts = pd.Timestamp(now_utc())
    m15_atr = latest_atr(df_m15c)
    qual = evaluate_quality(
        d, est_entry, est_sl, est_tp, est_sl_pts, found, bos.get("swept", False),
        m15_atr, fractals, htf_zones, now_ts,
    )

    today_ist = now_ts.tz_convert(IST).strftime("%Y-%m-%d")
    n_today, losses_today = today_stats(today_ist)
    if (MAX_TRADES_PER_DAY and n_today >= MAX_TRADES_PER_DAY) or (MAX_LOSSES_PER_DAY and losses_today >= MAX_LOSSES_PER_DAY):
        return

    if qual["block_reason"] and SILENT_OFF_HOURS_BLOCK and not qual["in_session"]:
        sig_id = next_sig_id()
        mkt = r2(df_m1c["Close"].iloc[-1])
        log_decision({
            "id": sig_id, "status": "BLOCKED", "reason": "OFF_SESSION_HOURS",
            "counts_as_signal": True, "direction": d, "bos_level": bos["level"],
            "impulse": found, "fvg_zone": found["fvg_zone"], "entry": r2(est_entry),
            "sl": r2(est_sl), "tp": r2(est_tp), "fractals": fractals, "quality": qual,
            "hypothetical_entry": mkt, "hypothetical_outcome": "PENDING",
        })
        add_shadow(sig_id, d, est_entry, est_sl, est_tp, now_ts, "hypothetical_outcome")
        return

    created = df_m1c.index[-1] + pd.Timedelta(minutes=1)
    state["pending_setup"] = {
        "direction": d, "bos_level": bos["level"], "bos_close_time": str(bos_close),
        "bos_swept": bos.get("swept", False), "created": str(created),
        "market_entry": r2(df_m1c["Close"].iloc[-1]), "fvg_zone": found["fvg_zone"],
        "sl": found["sl_base"], "impulse": found, "quality": qual, "fractals": fractals,
    }
    log_decision({
        "id": f"EVT-{int(now_utc().timestamp())}", "status": "SETUP_FOUND",
        "counts_as_signal": False, "direction": d, "bos_level": bos["level"],
        "impulse": found, "fvg_zone": found["fvg_zone"], "quality": qual, "fractals": fractals,
    })

    if qual["block_reason"]:
        return

    expiry = (bos_close + pd.Timedelta(minutes=15 * PENDING_EXPIRY_M15)).tz_convert(IST).strftime("%H:%M IST")
    frac_str, warn_str, bias_tag = format_context_lines(fractals, qual)
    chart_path = render_chart_png(
        df_m15c, d, bos["level"], found["fvg_zone"], est_entry, est_sl, est_tp,
        f"BTC-USD | {d} SETUP WATCH | Grade {qual['grade']} ({qual['score']}/100) | {VERSION}",
        magnet=qual.get("magnet"),
    )
    msg = (
        f"👀 QUALITY SETUP BAN RAHA HAI ({d}) [Grade {qual['grade']} • {qual['score']}/100]\n\n"
        f"Abhi entry NAHI hui — FVG pullback ka wait.\n"
        f"Entry Zone : {z_low:,.2f} - {z_high:,.2f} (kinara: {est_entry:,.2f})\n"
        f"SL (est)   : {est_sl:,.2f} ({est_sl_pts:.0f} pts)\n"
        f"TP (1:2)   : {est_tp:,.2f}\n"
        f"Fractal    : {frac_str}\n"
        f"Daily Bias : {qual['daily_bias']} ({bias_tag})\n"
        f"Valid Till : {expiry} | Price abhi: {float(df_m1c['Close'].iloc[-1]):,.2f}"
        f"{warn_str}\n[{VERSION}]"
    )
    send_tg_with_chart(msg, chart_path, caption=f"👀 {d} SETUP WATCH | Grade {qual['grade']} ({qual['score']}/100) | Zone {z_low:,.0f}-{z_high:,.0f}")


# ----------------------------------------------------------------- report
def build_report(target_n):
    def summ(items, field):
        w = sum(1 for l in items if l.get(field) == "WIN")
        lo = sum(1 for l in items if l.get(field) == "LOSS")
        pnl = round(sum((l.get(field + "_pnl") or 0) for l in items), 2)
        wr = round(w / (w + lo) * 100, 1) if (w + lo) else 0
        return w, lo, wr, pnl

    ex = [l for l in logs if l.get("status") == "EXECUTED"]
    bl = [l for l in logs if l.get("status") == "BLOCKED"]
    ms = [l for l in logs if l.get("status") == "MISSED"]

    ew = sum(1 for l in ex if l.get("actual_outcome") == "WIN")
    el = sum(1 for l in ex if l.get("actual_outcome") == "LOSS")
    ewr = round(ew / (ew + el) * 100, 1) if (ew + el) else 0
    bw, bl_, bwr, bpnl = summ(bl, "hypothetical_outcome")
    mw, ml, mwr, mpnl = summ(ms, "hypothetical_outcome")

    saath = [l for l in ex if (l.get("quality") or {}).get("bias_aligned") == "saath"]
    khilaaf = [l for l in ex if (l.get("quality") or {}).get("bias_aligned") == "khilaaf"]
    sw = sum(1 for l in saath if l.get("actual_outcome") == "WIN")
    sl_ = sum(1 for l in saath if l.get("actual_outcome") == "LOSS")
    kw = sum(1 for l in khilaaf if l.get("actual_outcome") == "WIN")
    kl = sum(1 for l in khilaaf if l.get("actual_outcome") == "LOSS")

    tr_done = [l.get("trailing_result") for l in ex if l.get("trailing_result")]
    tr_pnl = round(sum(t.get("trailing_pnl", 0) for t in tr_done), 2)
    net = round(state["balance"] - START_BALANCE, 2)

    return (
        f"📊 {VERSION} — {target_n} SIGNAL QUALITY REPORT\n\n"
        f"EXECUTED: {len(ex)} | {ew}W/{el}L | WR {ewr}% | Net ${net:+,.2f}\n"
        f"  Bias Saath: {sw}W/{sl_}L | Bias Khilaaf: {kw}W/{kl}L\n"
        f"  Post-TP Trailing ({len(tr_done)} wins): ${tr_pnl:+,.2f} vs fixed 1:2\n"
        f"BLOCKED (Low Quality/Off-Hours): {len(bl)} | Hypo {bw}W/{bl_}L | WR {bwr}% | ${bpnl:+,.2f}\n"
        f"MISSED: {len(ms)} | Hypo {mw}W/{ml}L | WR {mwr}% | ${mpnl:+,.2f}\n\n"
        f"PAPER MODE — {VERSION}"
    )


# ------------------------------------------------------------------- main
def main():
    global state, logs
    state, upgraded = load_state()
    logs = [] if upgraded else load_logs()
    try:
        df_m1 = fetch("5d", "1m")
        df_m5 = fetch("5d", "5m")
        df_m15 = fetch("5d", "15m")
        df_h1 = fetch("60d", "1h")

        if any(d is None for d in (df_m1, df_m5, df_m15, df_h1)):
            print("DATA_FAIL: yfinance se data nahi mila")
            return

        now = pd.Timestamp(now_utc())
        today_utc = now.strftime("%Y-%m-%d")
        need_htf = not state.get("daily_brief") or state["daily_brief"].get("date_utc") != today_utc
        df_d1 = fetch("1y", "1d") if need_htf else None
        df_w1 = fetch("3y", "1wk") if need_htf else None
        df_mo = fetch("5y", "1mo") if need_htf else None
        if need_htf and any(d is None for d in (df_d1, df_w1, df_mo)):
            print("DATA_FAIL: HTF yfinance data nahi mila")
            return

        m1c = closed_only(df_m1, 1, now)
        m5c = closed_only(df_m5, 5, now)
        m15c = closed_only(df_m15, 15, now)
        m3c = closed_only(resample_ohlc(m1c, "3min"), 3, now)
        h1c = closed_only(df_h1, 60, now)
        h4c = closed_only(resample_ohlc(h1c, "4h"), 240, now)

        if len(m1c) < 60 or len(m15c) < 30 or len(h4c) < 15:
            print("DATA_FAIL: data bahut kam")
            return

        manage_daily_brief(df_d1, df_w1, df_mo, h4c=h4c, df_m1=df_m1, now=now)
        brief = state.get("daily_brief") or {}

        fractals = {
            "M": brief.get("m_dir", "RANGE"),
            "W": brief.get("w_dir", "RANGE"),
            "D": brief.get("d_dir", "RANGE"),
            "H4": fractal_bias(h4c, k=2)[0],
            "H1": fractal_bias(h1c, k=3)[0],
            "M15": fractal_bias(m15c, k=3)[0],
        }
        b_h1, s_h1 = find_zones(h1c, "H1", limit=55)
        b_h4, s_h4 = find_zones(h4c, "H4", limit=50)
        b_d1 = [z for z in brief.get("daily_bull_zones", []) if not z.get("touched")]
        s_d1 = [z for z in brief.get("daily_bear_zones", []) if not z.get("touched")]
        b_w1 = [z for z in brief.get("weekly_bull_zones", []) if not z.get("touched")]
        s_w1 = [z for z in brief.get("weekly_bear_zones", []) if not z.get("touched")]
        htf_zones = {
            "bull_htf": b_h4 + b_d1,
            "bear_htf": s_h4 + s_d1,
            "bull_all_htf": b_h1 + b_h4 + b_d1 + b_w1,
            "bear_all_htf": s_h1 + s_h4 + s_d1 + s_w1,
        }

        m15_atr = latest_atr(m15c)
        update_shadows(df_m1)
        update_trailing_sims(df_m1)
        manage_open_trade(df_m1, m15_atr)

        if not state["open_trade"] and state["pending_setup"]:
            resolve_pending(m1c, m5c, m15c, fractals, htf_zones)
            if state["open_trade"]:
                manage_open_trade(df_m1, m15_atr)

        if not state["open_trade"] and not state["pending_setup"]:
            detect_setup(m1c, m3c, m15c, fractals, htf_zones)

        if (state["total_signals"] >= 30 and not state.get("report_sent_30")
                and not state["open_trade"] and not state["pending_setup"]):
            send_tg(build_report(30))
            state["report_sent_30"] = True

        if (state["total_signals"] >= REPORT_AT and not state["report_sent_50"]
                and not state["open_trade"] and not state["pending_setup"]
                and not state["shadow_trades"]):
            send_tg(build_report(REPORT_AT))
            state["report_sent_50"] = True
    finally:
        save_all()


if __name__ == "__main__":
    main()
