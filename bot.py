"""
ICT Sniper — paper bot (v2.1)
Chalane ke liye env variables: TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
pip: yfinance pandas requests   (Gemini ki ab zaroorat nahi)

Rules (sab code se tay hote hain, koi AI guess nahi):
 1. M15 par BOS (band candle ke close se)
 2. 3m/1m par impulsive candle + uske peeche bana band FVG
 3. Entry sirf tab jab price pullback karke FVG ke andar aaye (kinare par fill)
 4. SL: impulse ke far edge ke peeche, kam se kam 200 pts
 5. TP: 1:2, beech me M5/M15 ke untouched OB/FVG mile to TP wahin se pehle cap
 6. Net RR (commission ke baad) >= 1.5 warna BLOCK
 7. Daily trade limit ab OFF (MAX_TRADES_PER_DAY = 0). Start $10,000, lot 0.15, $6 commission
"""
import os
import json
import time
import requests
import pandas as pd
import yfinance as yf
from datetime import datetime, timezone, timedelta

VERSION = "v2.2-ICT-Sniper"
IST = timezone(timedelta(hours=5, minutes=30))
STATE_FILE = "state.json"
LOG_FILE = "signals_log.json"

START_BALANCE = 10000.00
LOT = 0.15
COMMISSION = 6.00
MIN_SL_PTS = 200.0
MIN_NET_RR = 1.50
MAX_TRADES_PER_DAY = 0      # 0 = koi daily limit nahi (ek din me kitne bhi setup). Limit chahiye to 2, 3 likho
TARGET_RR = 2.0
IMPULSE_BODY_ATR = 1.2      # body >= 1.2 x ATR
IMPULSE_BODY_RANGE = 0.60   # body >= 60% of candle range
ENTRY_FVG_MIN_ATR = 0.30    # entry FVG ka min size
ZONE_MIN_ATR = 0.40         # TP-cap zones ka min size
TP_BUFFER = 10.0
PENDING_EXPIRY_M15 = 6
SHADOW_MAX_HOURS = 72
REPORT_AT = 50
MAX_LOGS = 3000


# ----------------------------------------------------------------- utils
def now_utc():
    return datetime.now(timezone.utc)


def r2(x):
    return round(float(x), 2)


def default_state():
    return {
        "version": VERSION,
        "balance": START_BALANCE,
        "open_trade": None,
        "pending_setup": None,
        "shadow_trades": [],
        "last_trade_date_ist": "",
        "trades_today": {"date": "", "n": 0},
        "last_bos_candle": "",
        "wins": 0,
        "losses": 0,
        "total_signals": 0,
        "report_sent_50": False,
    }


def load_state():
    # corrupt file par jaan-bujhkar crash hone do, warna balance chupchap reset ho jata
    if os.path.exists(STATE_FILE) and os.path.getsize(STATE_FILE) > 0:
        with open(STATE_FILE, "r") as f:
            st = json.load(f)
    else:
        st = default_state()
    for k, v in default_state().items():
        st.setdefault(k, v)
    # purane format ka pending (m15_elapsed wala) hata do
    p = st.get("pending_setup")
    if p and "created" not in p:
        st["pending_setup"] = None
    st["version"] = VERSION
    return st


def load_logs():
    if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 0:
        with open(LOG_FILE, "r") as f:
            return json.load(f)
    return []


state = None
logs = None


def save_all():
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, default=str)
    with open(LOG_FILE, "w") as f:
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


def ist_str(ts=None):
    t = ts if ts is not None else now_utc()
    return pd.Timestamp(t).tz_convert(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def log_decision(entry):
    entry["time_ist"] = ist_str()
    entry["version"] = VERSION
    logs.append(entry)
    if entry.get("counts_as_signal"):
        state["total_signals"] += 1


def trades_today(date_str):
    td = state.get("trades_today") or {}
    return td.get("n", 0) if td.get("date") == date_str else 0


def next_sig_id():
    return f"SIG-{state['total_signals'] + 1}"


# ----------------------------------------------------------------- data
def fetch(period, interval, tries=3):
    for _ in range(tries):
        try:
            df = yf.Ticker("BTC-USD").history(period=period, interval=interval)
            if df is not None and not df.empty:
                df = df[["Open", "High", "Low", "Close"]].copy()
                idx = pd.to_datetime(df.index)
                df.index = idx.tz_localize("UTC") if idx.tz is None else idx.tz_convert("UTC")
                return df.dropna()
        except Exception as e:
            print("fetch error:", interval, e)
        time.sleep(2)
    return None


def closed_only(df, minutes, now=None):
    """Sirf poori band candles (chalti candle hata do)."""
    now = now if now is not None else pd.Timestamp(now_utc())
    return df[df.index + pd.Timedelta(minutes=minutes) <= now]


def upto(df, minutes, t):
    return df[df.index + pd.Timedelta(minutes=minutes) <= t]


def atr_series(df, n=14):
    pc = df["Close"].shift(1)
    tr = pd.concat(
        [df["High"] - df["Low"], (df["High"] - pc).abs(), (df["Low"] - pc).abs()], axis=1
    ).max(axis=1)
    return tr.rolling(n).mean()


# ------------------------------------------------------------- structure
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


def detect_bos(m15c):
    """Sirf aakhri BAND M15 candle ke close se BOS."""
    if len(m15c) < 30:
        return None
    last, prev = m15c.iloc[-1], m15c.iloc[-2]
    hi, lo = swings(m15c.iloc[:-1], 3)
    bull = [lv for _, lv in hi[-8:] if prev["Close"] <= lv < last["Close"]]
    bear = [lv for _, lv in lo[-8:] if prev["Close"] >= lv > last["Close"]]
    if bull and bear:
        if last["Close"] > last["Open"]:
            bear = []
        else:
            bull = []
    if bull:
        return {"direction": "BUY", "level": r2(max(bull)), "candle": m15c.index[-1]}
    if bear:
        return {"direction": "SELL", "level": r2(min(bear)), "candle": m15c.index[-1]}
    return None


def find_impulse_fvg(df, direction, tf, min_time, lookback, stats=None):
    """Tez (impulsive) candle + uske peeche bana BAND, untouched FVG."""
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
        if pd.isna(a):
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
                continue  # zone pehle hi touch ho chuka
            sl_base = l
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
        else:
            st["wrong_direction"] += 1
            continue
        return {
            "tf": tf,
            "time": str(df.index[i]),
            "body": r2(body),
            "atr": r2(a),
            "fvg_zone": [r2(gap_low), r2(gap_high)],
            "sl_base": r2(sl_base),
        }
    return None


def find_zones(df, limit=45):
    """Untouched FVG + OB. Returns (bull_zones, bear_zones) = (low, high, kind)."""
    sub = df.iloc[-limit:]
    n = len(sub)
    if n < 20:
        return [], []
    atr = atr_series(sub)
    O, H, L, C = (sub[x].values for x in ("Open", "High", "Low", "Close"))
    bull, bear = [], []
    for i in range(2, n):
        a = atr.iloc[i]
        if pd.isna(a):
            continue
        ms = ZONE_MIN_ATR * a
        # FVG
        if L[i] > H[i - 2] and L[i] - H[i - 2] >= ms:
            zl, zh = H[i - 2], L[i]
            if i + 1 >= n or L[i + 1:].min() > zh:
                bull.append((r2(zl), r2(zh), "FVG"))
        if H[i] < L[i - 2] and L[i - 2] - H[i] >= ms:
            zl, zh = H[i], L[i - 2]
            if i + 1 >= n or H[i + 1:].max() < zl:
                bear.append((r2(zl), r2(zh), "FVG"))
    for i in range(1, n - 1):
        a = atr.iloc[i + 1]
        if pd.isna(a):
            continue
        ms = ZONE_MIN_ATR * a
        body_next = abs(C[i + 1] - O[i + 1])
        # bullish OB: bearish candle ke baad tez bullish move
        if C[i] < O[i] and C[i + 1] > H[i] and body_next >= IMPULSE_BODY_ATR * a and H[i] - L[i] >= ms:
            if i + 2 >= n or L[i + 2:].min() > H[i]:
                bull.append((r2(L[i]), r2(H[i]), "OB"))
        # bearish OB
        if C[i] > O[i] and C[i + 1] < L[i] and body_next >= IMPULSE_BODY_ATR * a and H[i] - L[i] >= ms:
            if i + 2 >= n or H[i + 2:].max() < L[i]:
                bear.append((r2(L[i]), r2(H[i]), "OB"))
    return bull, bear


# ------------------------------------------------------ outcome checking
def check_since(direction, sl, tp, since_ts, df_m1):
    """since_ts ke BAAD ki M1 candles me SL/TP dhundo. Ek hi candle me dono to SL pehle."""
    sub = df_m1[df_m1.index > since_ts]
    for _, c in sub.iterrows():
        if direction == "BUY":
            sl_hit, tp_hit = c["Low"] <= sl, c["High"] >= tp
        else:
            sl_hit, tp_hit = c["High"] >= sl, c["Low"] <= tp
        if sl_hit:
            return "LOSS"
        if tp_hit:
            return "WIN"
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
        res = check_since(sh["direction"], sh["sl"], sh["tp"], since, df_m1)
        if res is None and (pd.Timestamp(now_utc()) - since) > pd.Timedelta(hours=SHADOW_MAX_HOURS):
            res = "NO_RESULT"
        if res:
            pnl = None
            if res in ("WIN", "LOSS"):
                pts = sh["tp_pts"] if res == "WIN" else -sh["sl_pts"]
                pnl = round(pts * LOT - COMMISSION, 2)
            for lg in logs:
                if lg.get("id") == sh["log_id"]:
                    lg[sh["field"]] = res
                    lg[sh["field"] + "_pnl"] = pnl
        else:
            keep.append(sh)
    state["shadow_trades"] = keep


# ---------------------------------------------------------- open trade
def manage_open_trade(df_m1):
    t = state["open_trade"]
    if not t:
        return
    result = check_since(t["direction"], t["sl"], t["tp"], pd.Timestamp(t["entry_time"]), df_m1)
    if not result:
        return
    gross = abs(t["tp"] - t["entry"]) if result == "WIN" else -abs(t["entry"] - t["sl"])
    net_pnl = round(gross * LOT - COMMISSION, 2)
    state["balance"] = round(state["balance"] + net_pnl, 2)
    if result == "WIN":
        state["wins"] += 1
    else:
        state["losses"] += 1
    for lg in logs:
        if lg.get("id") == t["log_id"]:
            lg["actual_outcome"] = result
            lg["net_pnl"] = net_pnl
            if lg.get("fixed_1_2_outcome") == "SAME_AS_ACTUAL":
                lg["fixed_1_2_outcome"] = result
    state["open_trade"] = None
    tot = state["wins"] + state["losses"]
    wr = round(state["wins"] / tot * 100, 1) if tot else 0
    send_tg(
        f"🔔 ICT TRADE CLOSED: {'✅ WIN' if result == 'WIN' else '❌ LOSS'}\n"
        f"{t['direction']} | Entry {t['entry']} | SL {t['sl']} | TP {t['tp']}\n"
        f"Net PnL (after ${COMMISSION:.0f} comm): ${net_pnl:+.2f}\n"
        f"Paper Balance: ${state['balance']:,.2f}\n"
        f"Executed Win Rate: {wr}% ({state['wins']}W / {state['losses']}L)\n"
        f"Total Signals Tracked: {state['total_signals']}/{REPORT_AT}\n"
        f"[{VERSION}] PAPER MODE"
    )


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
        "fvg_zone": p["fvg_zone"], "hypothetical_entry": r2(entry),
        "hypothetical_outcome": "PENDING",
        "note": "hypothetical = BOS ke baad market entry, fixed 1:2",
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
        f"Agar limit order laga rakha ho to hata do. Koi trade nahi liya gaya.\n"
        f"Signals: {state['total_signals']}/{REPORT_AT} | {VERSION}"
    )


def resolve_pending(df_m1c, df_m5c, df_m15c):
    p = state["pending_setup"]
    d = p["direction"]
    z_low, z_high = p["fvg_zone"]
    created = pd.Timestamp(p["created"])
    bos_close = pd.Timestamp(p["bos_close_time"])
    expire_time = bos_close + pd.Timedelta(minutes=15 * PENDING_EXPIRY_M15)
    now = pd.Timestamp(now_utc())
    events = []

    # BOS invalidation: band M15 candle ka close tute hue level ke wapas
    for ts, c in df_m15c[df_m15c.index >= bos_close].iterrows():
        bad = (d == "BUY" and c["Close"] < p["bos_level"]) or (d == "SELL" and c["Close"] > p["bos_level"])
        if bad:
            events.append((ts + pd.Timedelta(minutes=15), 0, "BOS_INVALIDATED", None))
            break

    # FVG tap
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
        return  # abhi intezaar
    events.sort(key=lambda e: (e[0], e[1]))
    ev_time, _, ev_type, payload = events[0]

    if ev_type != "FILL":
        record_missed(p, ev_type)
        return

    # ---------------- FILL: filters lagao
    fill_candle_ts, entry = payload
    sig_id = next_sig_id()
    filters = {"M15_BOS": "PASS", "IMPULSE_1M_3M": "PASS", "CLOSED_FVG_PULLBACK": "PASS"}
    fill_date = ev_time.tz_convert(IST).strftime("%Y-%m-%d")
    base = {
        "id": sig_id, "counts_as_signal": True, "direction": d, "bos_level": p["bos_level"],
        "impulse": p["impulse"], "fvg_zone": p["fvg_zone"], "entry": r2(entry),
    }

    final_sl_pts = max(MIN_SL_PTS, round(abs(entry - p["sl"]), 2))
    sl = r2(entry - final_sl_pts if d == "BUY" else entry + final_sl_pts)
    tp12 = r2(entry + TARGET_RR * final_sl_pts if d == "BUY" else entry - TARGET_RR * final_sl_pts)

    if MAX_TRADES_PER_DAY and trades_today(fill_date) >= MAX_TRADES_PER_DAY:
        filters["DAILY_TRADE_LIMIT"] = "BLOCK"
        log_decision({**base, "status": "BLOCKED", "filters": filters, "sl": sl, "tp": tp12,
                      "hypothetical_outcome": "PENDING"})
        add_shadow(sig_id, d, entry, sl, tp12, fill_candle_ts, "hypothetical_outcome")
        state["pending_setup"] = None
        send_tg(f"🚫 SETUP BLOCK ({d}): FVG me price aaya par aaj ke {MAX_TRADES_PER_DAY} trade ho chuke (daily limit). Trade nahi liya.")
        return
    filters["DAILY_TRADE_LIMIT"] = "PASS (no limit)" if not MAX_TRADES_PER_DAY else "PASS"
    filters["MIN_200PT_SL"] = f"PASS ({final_sl_pts} pts)"

    # Dynamic TP: beech me untouched M5/M15 OB/FVG
    b5, s5 = find_zones(upto(df_m5c, 5, ev_time))
    b15, s15 = find_zones(upto(df_m15c, 15, ev_time))
    capped, cap_note, tp = False, "Not capped (clean path to 1:2)", tp12
    if d == "BUY":
        barriers = [z for z in (s5 + s15) if entry < z[0] < tp12]
        if barriers:
            z = min(barriers, key=lambda x: x[0])
            tp, capped = r2(z[0] - TP_BUFFER), True
            cap_note = f"Capped before supply {z[2]} ({z[0]}-{z[1]})"
    else:
        barriers = [z for z in (b5 + b15) if tp12 < z[1] < entry]
        if barriers:
            z = max(barriers, key=lambda x: x[1])
            tp, capped = r2(z[1] + TP_BUFFER), True
            cap_note = f"Capped above demand {z[2]} ({z[0]}-{z[1]})"

    net_risk = round(final_sl_pts * LOT + COMMISSION, 2)
    reward_pts = max(0.0, (tp - entry) if d == "BUY" else (entry - tp))
    net_reward = round(reward_pts * LOT - COMMISSION, 2)
    net_rr = round(net_reward / net_risk, 2) if net_risk > 0 else 0

    if net_rr < MIN_NET_RR:
        filters["NET_RR_1.5_CHECK"] = f"BLOCK (Net RR {net_rr} < {MIN_NET_RR})"
        log_decision({**base, "status": "BLOCKED", "filters": filters, "sl": sl, "tp": tp,
                      "capped": capped, "cap_note": cap_note, "net_rr": net_rr,
                      "hypothetical_outcome": "PENDING", "fixed_1_2_outcome": "PENDING"})
        add_shadow(sig_id, d, entry, sl, tp, fill_candle_ts, "hypothetical_outcome")
        add_shadow(sig_id, d, entry, sl, tp12, fill_candle_ts, "fixed_1_2_outcome")
        state["pending_setup"] = None
        send_tg(f"🚫 SETUP BLOCK ({d}): FVG me price aaya par Net RR {net_rr} < {MIN_NET_RR} ({cap_note}). Trade nahi liya.")
        return
    filters["NET_RR_1.5_CHECK"] = f"PASS (Net RR {net_rr})"

    # ---------------- EXECUTE (paper)
    state["last_trade_date_ist"] = fill_date
    n_today = trades_today(fill_date) + 1
    state["trades_today"] = {"date": fill_date, "n": n_today}
    state["open_trade"] = {
        "log_id": sig_id, "direction": d, "entry": r2(entry), "sl": sl, "tp": tp,
        "tp_1_to_2": tp12, "entry_time": str(fill_candle_ts), "capped": capped,
        "net_rr": net_rr, "lot": LOT,
    }
    log_decision({**base, "status": "EXECUTED", "filters": filters, "sl": sl, "tp": tp,
                  "tp_1_to_2": tp12, "capped": capped, "cap_note": cap_note, "net_rr": net_rr,
                  "actual_outcome": "PENDING",
                  "fixed_1_2_outcome": "PENDING" if capped else "SAME_AS_ACTUAL"})
    if capped:
        add_shadow(sig_id, d, entry, sl, tp12, fill_candle_ts, "fixed_1_2_outcome")
    state["pending_setup"] = None
    send_tg(
        f"🚨 ENTRY TRIGGERED — TRADE EXECUTE (paper) — {VERSION}\n\n"
        f"Direction : {d} {'📈' if d == 'BUY' else '📉'}\n"
        f"Entry     : {entry:,.2f} (FVG edge)\n"
        f"Stop Loss : {sl:,.2f} ({final_sl_pts} pts)\n"
        f"TP        : {tp:,.2f}\n"
        f"TP note   : {cap_note}\n"
        f"Net RR    : 1:{net_rr} (commission ke baad)\n"
        f"Lot       : {LOT} (fixed) | Risk incl. comm: ${net_risk}\n\n"
        f"BOS level : {p['bos_level']} | Impulse: {p['impulse']['tf']} (body {p['impulse']['body']}, ATR {p['impulse']['atr']})\n"
        f"FVG zone  : {z_low} - {z_high}\n"
        f"Entry hui : {ev_time.tz_convert(IST).strftime('%d %b %H:%M')} IST | alert me deri: "
        f"{int((pd.Timestamp(now_utc()) - ev_time).total_seconds() // 60)} min\n"
        f"Filters   : " + ", ".join(f"{k}={v}" for k, v in filters.items()) + "\n\n"
        f"Paper balance: ${state['balance']:,.2f}\n"
        f"Signals: {state['total_signals']}/{REPORT_AT}\n"
        f"PAPER MODE — unproven prototype."
    )


# ------------------------------------------------------- setup detection
def detect_setup(df_m1c, df_m3c, df_m15c):
    bos = detect_bos(df_m15c)
    if not bos:
        return
    key = str(bos["candle"])
    if state["last_bos_candle"] == key:
        return  # is candle ko pehle dekh chuke
    state["last_bos_candle"] = key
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
            "direction": d, "bos_level": bos["level"],
            "diag": {"3m": diag3, "1m": diag1},
        })
        return

    created = df_m1c.index[-1] + pd.Timedelta(minutes=1)
    state["pending_setup"] = {
        "direction": d, "bos_level": bos["level"], "bos_close_time": str(bos_close),
        "created": str(created), "market_entry": r2(df_m1c["Close"].iloc[-1]),
        "fvg_zone": found["fvg_zone"], "sl": found["sl_base"],
        "impulse": {"tf": found["tf"], "time": found["time"], "body": found["body"], "atr": found["atr"]},
    }
    log_decision({
        "id": f"EVT-{int(now_utc().timestamp())}", "status": "SETUP_FOUND", "counts_as_signal": False,
        "direction": d, "bos_level": bos["level"], "impulse": state["pending_setup"]["impulse"],
        "fvg_zone": found["fvg_zone"],
    })
    # --- PEHLE SE ALERT: setup ban gaya, ab entry ka intezaar
    z_low, z_high = found["fvg_zone"]
    est_entry = z_high if d == "BUY" else z_low
    est_sl_pts = max(MIN_SL_PTS, abs(est_entry - found["sl_base"]))
    est_sl = est_entry - est_sl_pts if d == "BUY" else est_entry + est_sl_pts
    est_tp = est_entry + TARGET_RR * est_sl_pts if d == "BUY" else est_entry - TARGET_RR * est_sl_pts
    expiry = (bos_close + pd.Timedelta(minutes=15 * PENDING_EXPIRY_M15)).tz_convert(IST).strftime("%H:%M IST")
    warn = ""
    if MAX_TRADES_PER_DAY and trades_today(now_utc().astimezone(IST).strftime("%Y-%m-%d")) >= MAX_TRADES_PER_DAY:
        warn = "\n⚠️ Aaj ki daily limit poori ho chuki hai — ye setup shayad BLOCK hoga."
    send_tg(
        f"👀 SETUP BAN RAHA HAI ({d}) — {VERSION}\n\n"
        f"Abhi trade NAHI hua. Price is zone me aaye tab entry hogi.\n\n"
        f"Entry zone : {z_low:,.2f} - {z_high:,.2f}\n"
        f"Entry (kinara): {est_entry:,.2f}\n"
        f"SL (anuman): {est_sl:,.2f} ({est_sl_pts:.0f} pts)\n"
        f"TP (1:2, anuman): {est_tp:,.2f}\n"
        f"BOS level  : {bos['level']:,.2f} | Impulse: {found['tf']}\n"
        f"BOS candle band hui: {bos_close.tz_convert(IST).strftime('%H:%M')} IST\n"
        f"Valid till : {expiry} (ya BOS toote to pehle cancel)\n"
        f"Price abhi : {float(df_m1c['Close'].iloc[-1]):,.2f}{warn}\n\n"
        f"Final SL/TP aur TP-cap entry par tay honge. Entry hote hi 'ENTRY TRIGGERED' ka message aayega."
    )


# ----------------------------------------------------------------- report
def build_report():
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
    fw = sum(1 for l in ex if l.get("fixed_1_2_outcome") == "WIN")
    fl = sum(1 for l in ex if l.get("fixed_1_2_outcome") == "LOSS")
    capped = sum(1 for l in ex if l.get("capped"))
    net = round(state["balance"] - START_BALANCE, 2)
    return (
        f"📊 {VERSION} — {REPORT_AT} SIGNAL REPORT\n\n"
        f"EXECUTED: {len(ex)} trades | {ew}W/{el}L | WR {ewr}% | Net ${net:+,.2f}\n"
        f"  TP cap hue trades: {capped} | Agar fixed 1:2 hota: {fw}W/{fl}L\n"
        f"BLOCKED: {len(bl)} | agar liye hote: {bw}W/{bl_}L | WR {bwr}% | ${bpnl:+,.2f}\n"
        f"MISSED (pullback nahi aaya): {len(ms)} | agar BOS par market entry: {mw}W/{ml}L | WR {mwr}% | ${mpnl:+,.2f}\n\n"
        f"Fayda tab maano jab BLOCKED/MISSED ki WR executed se saaf kam ho.\n"
        f"Sample chhota hai — isse pakka saboot mat samjho.\nPAPER MODE"
    )


# ------------------------------------------------------------------- main
def main():
    global state, logs
    state = load_state()
    logs = load_logs()
    try:
        df_m1 = fetch("5d", "1m")
        df_m5 = fetch("5d", "5m")
        df_m15 = fetch("5d", "15m")
        if df_m1 is None or df_m5 is None or df_m15 is None:
            print("DATA_FAIL: yfinance se data nahi mila, is run me kuch nahi hoga")
            return

        now = pd.Timestamp(now_utc())
        m1c = closed_only(df_m1, 1, now)
        m5c = closed_only(df_m5, 5, now)
        m15c = closed_only(df_m15, 15, now)
        m3c = closed_only(
            m1c.resample("3min").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna(),
            3, now,
        )
        if len(m1c) < 60 or len(m15c) < 30:
            print("DATA_FAIL: data bahut kam")
            return

        update_shadows(df_m1)
        manage_open_trade(df_m1)

        if not state["open_trade"] and state["pending_setup"]:
            resolve_pending(m1c, m5c, m15c)
            if state["open_trade"]:
                manage_open_trade(df_m1)  # fill ke baad ka move turant check

        if not state["open_trade"] and not state["pending_setup"]:
            detect_setup(m1c, m3c, m15c)

        if (state["total_signals"] >= REPORT_AT and not state["report_sent_50"]
                and not state["open_trade"] and not state["pending_setup"]
                and not state["shadow_trades"]):
            send_tg(build_report())
            state["report_sent_50"] = True
    finally:
        save_all()


if __name__ == "__main__":
    main()
