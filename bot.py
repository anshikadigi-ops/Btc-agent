import os, json, traceback
import requests
import pandas as pd
import yfinance as yf
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from datetime import datetime, timezone, timedelta

# =====================================================
#  BTC Paper Tip Bot  v3.0-Alerts
#  Maksad: market up/down/range kuch bhi ho, roz kam se kam 1-2 alert aaye.
#  Alert ke 4 raaste: 🌅 Daily Bias, 👀 Setup ban raha hai, 🚨 TIP (A+ ya B),
#  📭 Raat ki summary. Trade sirf paper pe hota hai.
# =====================================================

VERSION = "v3.0-Alerts"
START_BALANCE = 10000
LOT = 0.15
COMMISSION = 6.0
MIN_SL_PTS = 200.0
MAX_SL_PTS = 500.0
TARGET_RR = 2.0
MIN_NET_RR = 1.5

SCORE_A = 75            # A+ tip
SCORE_B = 55            # B tip (chhota grade, phir bhi tip)
WATCH_SCORE = 40        # 👀 alert ke liye
WATCH_SCORE_LATE = 30   # din me ek bhi alert na aaya ho to
MAX_TIPS_PER_DAY = 2
MAX_LOSSES_PER_DAY = 2
MAX_WATCH_PER_DAY = 3
SESSION_IST = (8, 23)
PENDING_EXPIRE_H = 6
TIME_EXIT_H = 24
TIP_DIST_ATR = 2.0      # tip ke liye zone price se itna paas ho
WATCH_DIST_ATR = 2.5
WATCH_DIST_LATE = 5.0
LATE_HOUR = 15          # is ke baad tak koi alert nahi to filter dheela
BIAS_TIME = (5, 30)     # IST
REPORT_EVERY = 50

TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")


# ---------------- helpers ----------------
def ist_now():
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))


def send_msg(text):
    if not TOKEN or not CHAT_ID:
        print(text)
        return
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                          json={"chat_id": CHAT_ID, "text": text}, timeout=15)
        if r.status_code != 200:
            print("TG error", r.status_code, r.text[:200])
    except Exception as e:
        print("TG error", e)


def send_photo(path, caption):
    if not TOKEN or not CHAT_ID:
        print(caption)
        return
    try:
        with open(path, "rb") as f:
            r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
                              data={"chat_id": CHAT_ID, "caption": caption},
                              files={"photo": f}, timeout=30)
        if r.status_code != 200:
            print("TG photo error", r.status_code, r.text[:200])
            send_msg(caption)
    except Exception as e:
        print("TG photo error", e)
        send_msg(caption)


DEFAULT_STATE = {
    "balance": START_BALANCE, "open_trade": None, "pending": None, "bias": "NEUTRAL",
    "last_bias_date": None, "last_day": None, "trades_today": 0, "losses_today": 0,
    "tips_today": 0, "watch_today": 0, "alerts_today": 0, "zones_today": [],
    "last_watch_key": None, "last_watch_time": None, "no_tip_msg_date": None,
    "last_error_time": None, "sig_counter": 0, "report_from": None, "reports_sent": 0,
}


def load_state():
    s = {}
    try:
        with open("state.json", "r") as f:
            s = json.load(f)
    except Exception:
        pass
    for k, v in DEFAULT_STATE.items():
        if k not in s:
            s[k] = list(v) if isinstance(v, list) else v
    return s


def save_state(s):
    with open("state.json", "w") as f:
        json.dump(s, f, indent=2)


def load_log():
    try:
        with open("signals_log.json", "r") as f:
            d = json.load(f)
        if not isinstance(d, list):
            return []
        # purane BLOCKED kachre hata do, log chhota rahega
        d = [e for e in d if e.get("status") != "BLOCKED"]
        return d[-1000:]
    except Exception:
        return []


def save_log(log):
    with open("signals_log.json", "w") as f:
        json.dump(log[-1000:], f, indent=2)


def utc(ts):
    t = pd.Timestamp(ts)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def candles_since(df, t):
    t = utc(t).floor("5min")
    idx = df.index
    if idx.tz is None:
        idx = idx.tz_localize("UTC")
    return df[idx >= t]


# ---------------- data ----------------
def fetch(interval, period):
    try:
        df = yf.download("BTC-USD", interval=interval, period=period, progress=False, auto_adjust=False)
        if df is None or len(df) == 0:
            return pd.DataFrame()
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        return df.dropna()
    except Exception as e:
        print("fetch error", interval, e)
        return pd.DataFrame()


def to_h4(df1h):
    try:
        return df1h.resample("4h").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    except Exception as e:
        print("h4 error", e)
        return pd.DataFrame()


def calc_atr(df, n=14):
    if len(df) < n + 1:
        return 150.0
    h, l, c = df["High"], df["Low"], df["Close"]
    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    v = tr.rolling(n).mean().iloc[-1]
    return float(v) if pd.notna(v) and v > 0 else 150.0


def get_trend(df, min_len=55):
    """Dheela trend: EMA20/EMA50 ki dishaa + close EMA50 ke kis taraf. Rangebound ho to hi NEUTRAL."""
    if len(df) < min_len:
        return "NEUTRAL"
    try:
        e20 = float(df["Close"].ewm(span=20).mean().iloc[-1])
        e50 = float(df["Close"].ewm(span=50).mean().iloc[-1])
        c = float(df["Close"].iloc[-1])
        if e20 > e50 and c > e50:
            return "UP"
        if e20 < e50 and c < e50:
            return "DOWN"
        return "NEUTRAL"
    except Exception:
        return "NEUTRAL"


def overall_bias(d, h4, h1):
    votes = [d, h4, h1]
    up, dn = votes.count("UP"), votes.count("DOWN")
    if up > dn:
        return "UP"
    if dn > up:
        return "DOWN"
    return d if d != "NEUTRAL" else "NEUTRAL"


# ---------------- zones ----------------
def find_fvgs(df, lookback=96):
    """Sirf wo FVG jo abhi poori tarah bhare nahi (unmitigated)."""
    n = len(df)
    if n < 10:
        return []
    H = df["High"].to_numpy(dtype=float)
    L = df["Low"].to_numpy(dtype=float)
    out = []
    for i in range(max(2, n - lookback), n):
        if L[i] > H[i - 2]:
            bottom, top, d = H[i - 2], L[i], "BUY"
            filled = any(L[j] <= bottom for j in range(i + 1, n))
        elif H[i] < L[i - 2]:
            bottom, top, d = H[i], L[i - 2], "SELL"
            filled = any(H[j] >= top for j in range(i + 1, n))
        else:
            continue
        if not filled:
            out.append({"top": float(top), "bottom": float(bottom), "dir": d, "idx": i})
    return out


def find_obs(df, lookback=60):
    n = len(df)
    obs = []
    if n < 10:
        return obs
    O = df["Open"].to_numpy(dtype=float)
    C = df["Close"].to_numpy(dtype=float)
    H = df["High"].to_numpy(dtype=float)
    L = df["Low"].to_numpy(dtype=float)
    for i in range(max(1, n - lookback), n - 1):
        if C[i] < O[i] and C[i + 1] > H[i]:
            obs.append({"top": float(H[i]), "bottom": float(L[i]), "dir": "BUY"})
        elif C[i] > O[i] and C[i + 1] < L[i]:
            obs.append({"top": float(H[i]), "bottom": float(L[i]), "dir": "SELL"})
    return obs


def has_bos(df15, d):
    if len(df15) < 60:
        return False
    hi = float(df15["High"].iloc[-48:-16].max())
    lo = float(df15["Low"].iloc[-48:-16].min())
    closes = df15["Close"].iloc[-16:]
    return bool((closes > hi).any()) if d == "BUY" else bool((closes < lo).any())


def has_impulse(df5, d, atr5):
    if len(df5) < 30:
        return False
    for _, r in df5.iloc[-24:].iterrows():
        body = float(r["Close"] - r["Open"])
        if d == "BUY" and body > 1.0 * atr5:
            return True
        if d == "SELL" and -body > 1.0 * atr5:
            return True
    return False


def tf_pts(tr, d, full):
    want = "UP" if d == "BUY" else "DOWN"
    if tr == want:
        return full
    if tr == "NEUTRAL":
        return full / 2.0
    return 0.0


def evaluate(z, c):
    """Ek zone ka score, SL/TP aur kya baaki hai."""
    d = z["dir"]
    price, a15 = c["price"], c["atr15"]
    size = z["top"] - z["bottom"]
    if size < 0.1 * a15:
        return None
    if d == "BUY":
        dist = max(0.0, price - z["top"])
        entry = min(z["top"], price)
    else:
        dist = max(0.0, z["bottom"] - price)
        entry = max(z["bottom"], price)
    r = {"zone": z, "dir": d, "dist": dist, "dist_atr": dist / a15, "entry": entry, "block": None, "missing": []}

    opp_tr = "DOWN" if d == "BUY" else "UP"
    if c["h4"] == opp_tr and c["h1"] == opp_tr:
        r["block"] = "COUNTER_TREND"
    if size > 2.5 * a15:
        r["block"] = r["block"] or "ZONE_TOO_BIG"

    # SL / TP
    if d == "BUY":
        swing = float(c["df15"]["Low"].iloc[-8:].min())
        sl = min(z["bottom"], swing) - 0.25 * a15
        sl_pts = max(entry - sl, MIN_SL_PTS)
        sl = entry - sl_pts
        tp = entry + sl_pts * TARGET_RR
        cuts = [o["bottom"] for o in c["opp_zones"] if o["dir"] == "SELL" and entry < o["bottom"] < tp]
        if cuts:
            tp = min(cuts)
    else:
        swing = float(c["df15"]["High"].iloc[-8:].max())
        sl = max(z["top"], swing) + 0.25 * a15
        sl_pts = max(sl - entry, MIN_SL_PTS)
        sl = entry + sl_pts
        tp = entry - sl_pts * TARGET_RR
        cuts = [o["top"] for o in c["opp_zones"] if o["dir"] == "BUY" and tp < o["top"] < entry]
        if cuts:
            tp = max(cuts)
    reward = abs(tp - entry) * LOT - COMMISSION
    risk = sl_pts * LOT + COMMISSION
    net_rr = reward / risk if risk > 0 else 0
    if sl_pts > MAX_SL_PTS:
        r["block"] = r["block"] or "SL_WIDE"
    if net_rr < MIN_NET_RR - 1e-9:
        r["block"] = r["block"] or "LOW_RR"

    # Score (max 100)
    score = tf_pts(c["d"], d, 20) + tf_pts(c["h4"], d, 20) + tf_pts(c["h1"], d, 15)
    if has_bos(c["df15"], d):
        score += 15
    else:
        r["missing"].append("M15 BOS nahi mila")
    if has_impulse(c["df5"], d, c["atr5"]):
        score += 10
    else:
        r["missing"].append("5m impulse candle nahi aayi")
    if any(o["dir"] == d and not (o["top"] < z["bottom"] or o["bottom"] > z["top"]) for o in c["obs"]):
        score += 10
    else:
        r["missing"].append("zone ke saath OB nahi")
    if 0.25 * a15 <= size <= 1.5 * a15:
        score += 10
    else:
        r["missing"].append("zone ka size theek nahi")
    if dist > 0:
        r["missing"].append(f"price ko zone tak pullback chahiye ({dist:.0f} pts)")
    want = "UP" if d == "BUY" else "DOWN"
    if c["h4"] != want:
        r["missing"].append(f"H4 {c['h4']}")
    if c["d"] != want:
        r["missing"].append(f"Daily {c['d']}")

    r.update({"score": round(score), "sl": sl, "tp": tp, "sl_pts": sl_pts, "net_rr": net_rr})
    return r


def zone_key(z):
    return f"{z['dir']}_{int(z['top'])}"


def make_chart(df, entry, sl, tp, direction, zone=None):
    try:
        plt.figure(figsize=(10, 5))
        dd = df.tail(80)
        plt.plot(dd.index, dd["Close"], label="Close", linewidth=1.2)
        plt.axhline(entry, color="blue", linestyle="--", label="Entry")
        plt.axhline(sl, color="red", linestyle="--", label="SL")
        plt.axhline(tp, color="green", linestyle="--", label="TP")
        if zone:
            plt.axhspan(zone["bottom"], zone["top"], color="orange", alpha=0.25)
        plt.legend()
        plt.title(f"BTC {direction} {VERSION}")
        plt.tight_layout()
        plt.savefig("chart.png")
        plt.close()
        return "chart.png"
    except Exception as e:
        print("chart error", e)
        return None


def closed_trades(log):
    return [e for e in log if e.get("status") in ("WIN", "LOSS")]


def maybe_report(state, log):
    cl = closed_trades(log)
    if state.get("report_from") is None:
        state["report_from"] = len(cl)
    n = len(cl) - state["report_from"]
    if n >= REPORT_EVERY * (state["reports_sent"] + 1):
        batch = cl[state["report_from"] + REPORT_EVERY * state["reports_sent"]:
                   state["report_from"] + REPORT_EVERY * (state["reports_sent"] + 1)]
        wins = sum(1 for e in batch if e["status"] == "WIN")
        pnl = sum(e.get("pnl", 0) for e in batch)
        wr = wins / len(batch) * 100
        send_msg(f"📈 {REPORT_EVERY} TRADE REPORT [{VERSION}]\nJeet: {wins} | Haar: {len(batch)-wins}\n"
                 f"Win rate: {wr:.0f}% (barabari ka bindu lagbhag 40%)\nPnL: ${pnl:.2f}\n"
                 f"Balance: ${state['balance']}")
        state["reports_sent"] += 1


# ---------------- trade management ----------------
def close_trade(state, log, ot, result, pnl, price, now):
    state["balance"] = round(state["balance"] + pnl, 2)
    if result == "LOSS":
        state["losses_today"] += 1
    sl_pts = abs(ot["entry"] - ot["sl"]) or 1
    log.append({"id": ot["id"], "status": result, "direction": ot["direction"], "entry": ot["entry"],
                "sl": ot["sl"], "tp": ot["tp"], "score": ot.get("score"), "grade": ot.get("grade"),
                "pnl": round(pnl, 2), "mfe_R": round(ot.get("mfe", 0) / sl_pts, 2),
                "mae_R": round(ot.get("mae", 0) / sl_pts, 2), "open_time": ot.get("fill_time") or ot.get("entry_time"),
                "close_time": now.isoformat(), "close_price": round(price, 2)})
    icon = {"WIN": "✅ TP HIT", "LOSS": "❌ SL HIT"}.get(result, "⏱ TIME EXIT")
    send_msg(f"🔔 {icon} [{VERSION}]\nID: {ot['id']} | {ot['direction']}\nPnL: ${round(pnl, 2)}\nBalance: ${state['balance']}")
    if result == "WIN":
        send_msg("➡️ Aage kya? Manual trade me ho to profit book karo ya SL entry ke upar le jao. "
                 "Naya tip tabhi aayega jab naya setup bane.")
    state["open_trade"] = None
    maybe_report(state, log)


def manage(state, log, df5, price, now):
    p = state.get("pending")
    if p:
        d, entry, sl, tp = p["direction"], p["entry"], p["sl"], p["tp"]
        placed = datetime.fromisoformat(p["placed_time"])
        fill_ts = None
        cancel = None
        for ts, r in candles_since(df5, placed).iterrows():
            hi, lo = float(r["High"]), float(r["Low"])
            if d == "BUY":
                if hi >= tp and lo > entry:
                    cancel = "TP pehle chhoo gaya, entry nahi mili"
                    break
                if lo <= entry:
                    fill_ts = utc(ts)
                    break
            else:
                if lo <= tp and hi < entry:
                    cancel = "TP pehle chhoo gaya, entry nahi mili"
                    break
                if hi >= entry:
                    fill_ts = utc(ts)
                    break
        if fill_ts is None and cancel is None and (now - placed).total_seconds() / 3600 > PENDING_EXPIRE_H:
            cancel = f"{PENDING_EXPIRE_H} ghante me entry nahi mili"
        if cancel:
            send_msg(f"❎ TIP CANCEL [{VERSION}]\nID: {p['id']} | {d}\nWajah: {cancel}")
            state["pending"] = None
            state["tips_today"] = max(0, state["tips_today"] - 1)
            return
        if fill_ts is None:
            print(f"Pending {p['id']} {d} entry {entry}, price {price}")
            return
        state["open_trade"] = {"id": p["id"], "direction": d, "entry": entry, "sl": sl, "tp": tp,
                               "entry_time": p["placed_time"], "fill_time": fill_ts.isoformat(),
                               "score": p["score"], "grade": p["grade"], "mfe": 0.0, "mae": 0.0, "flags": []}
        state["pending"] = None
        state["trades_today"] += 1
        send_msg(f"✅ ENTRY LAG GAYI [{VERSION}]\nID: {p['id']} | {d}\nEntry: {entry:.0f} | SL: {sl:.0f} | TP: {tp:.0f}")

    ot = state.get("open_trade")
    if not ot:
        return
    d, entry, sl, tp = ot["direction"], ot["entry"], ot["sl"], ot["tp"]
    ft_raw = ot.get("fill_time") or ot["entry_time"]
    fill_t = datetime.fromisoformat(ft_raw)
    fill_idx = utc(fill_t)
    sl_pts = abs(entry - sl) or 1
    ot.setdefault("mfe", 0.0)
    ot.setdefault("mae", 0.0)
    ot.setdefault("flags", [])
    for ts, r in candles_since(df5, fill_t).iterrows():
        hi, lo = float(r["High"]), float(r["Low"])
        if d == "BUY":
            fav, adv, sl_hit, tp_hit = hi - entry, entry - lo, lo <= sl, hi >= tp
        else:
            fav, adv, sl_hit, tp_hit = entry - lo, hi - entry, hi >= sl, lo <= tp
        ot["mfe"] = max(ot["mfe"], fav)
        ot["mae"] = max(ot["mae"], adv)
        if utc(ts) == fill_idx:
            tp_hit = False  # entry wali candle me pehle kya hua pata nahi, TP nahi gino
        if sl_hit:  # SL aur TP dono ek candle me ho to bhi LOSS (surakshit tareeka)
            pnl = -(sl_pts * LOT + COMMISSION)
            close_trade(state, log, ot, "LOSS", pnl, price, now)
            return
        if tp_hit:
            pnl = abs(tp - entry) * LOT - COMMISSION
            close_trade(state, log, ot, "WIN", pnl, price, now)
            return
    age_h = (now - fill_t).total_seconds() / 3600
    if age_h > TIME_EXIT_H:
        pnl = ((price - entry) if d == "BUY" else (entry - price)) * LOT - COMMISSION
        close_trade(state, log, ot, "TIME_EXIT", pnl, price, now)
        return
    r_now = ot["mfe"] / sl_pts
    if r_now >= 1.0 and "R1" not in ot["flags"]:
        ot["flags"].append("R1")
        sign = 40 if d == "BUY" else -40
        send_msg(f"🔔 +1R HO GAYA [{VERSION}]\nID: {ot['id']} | {d}\nManual trade ho to SL ko {entry + sign:.0f} par le jao "
                 f"(entry + 40 pts). Paper trade me SL nahi badalta.")
    if r_now >= 1.5 and "R15" not in ot["flags"]:
        ot["flags"].append("R15")
        lvl = entry + 0.5 * sl_pts if d == "BUY" else entry - 0.5 * sl_pts
        send_msg(f"🔔 +1.5R HO GAYA [{VERSION}]\nID: {ot['id']} | {d}\nManual trade ho to SL ko {lvl:.0f} par le jao (+0.5R).")
    print(f"Open trade {ot['id']} {d} entry {entry} price {price} mfe {r_now:.2f}R")


# ---------------- messages ----------------
def poi_text(price, fvgs):
    below = [z for z in fvgs if z["dir"] == "BUY" and z["top"] <= price]
    above = [z for z in fvgs if z["dir"] == "SELL" and z["bottom"] >= price]
    b = max(below, key=lambda z: z["top"]) if below else None
    a = min(above, key=lambda z: z["bottom"]) if above else None
    bt = f"{b['bottom']:.0f}-{b['top']:.0f}" if b else "nahi mila"
    at = f"{a['bottom']:.0f}-{a['top']:.0f}" if a else "nahi mila"
    return bt, at


def send_bias(state, price, d_tr, h4_tr, h1_tr, dfd, df1h, atr1h, today):
    dfw = fetch("1wk", "2y")
    dfm = fetch("1mo", "5y")
    w_tr = get_trend(dfw, 30)
    m_tr = get_trend(dfm, 25)
    bias = overall_bias(d_tr, h4_tr, h1_tr)
    state["bias"] = bias
    try:
        ph, pl = float(dfd["High"].iloc[-2]), float(dfd["Low"].iloc[-2])
    except Exception:
        ph, pl = price, price
    fv = [z for z in find_fvgs(df1h, 200) if (z["top"] - z["bottom"]) <= 3 * atr1h]
    bt, at = poi_text(price, fv)
    plan = {"UP": "BUY wale pullback zones dekho", "DOWN": "SELL wale pullback zones dekho",
            "NEUTRAL": "Range jaisa hai, dono taraf ke zone dekho (tip B grade ho sakte hain)"}[bias]
    send_msg(f"🌅 AAJ KA BIAS — {bias} [{VERSION}]\n"
             f"Monthly: {m_tr} | Weekly: {w_tr} | Daily: {d_tr}\n"
             f"H4: {h4_tr} | H1: {h1_tr}\n"
             f"Price: {price:.0f} | Kal ka High: {ph:.0f} | Low: {pl:.0f}\n"
             f"⬇️ Neeche BUY zone: {bt}\n⬆️ Upar SELL zone: {at}\n"
             f"Plan: {plan}\nAaj kam se kam 1-2 alert (👀 ya 🚨) aayenge.")
    state["last_bias_date"] = today
    state["alerts_today"] += 1


def tip_message(sig_id, r, grade, state):
    d = r["dir"]
    return (f"🚨 TIP [{grade}] [{VERSION}]\nID: {sig_id} | {d}\n"
            f"Limit order: {r['entry']:.0f}\nSL: {r['sl']:.0f} ({r['sl_pts']:.0f} pts)\nTP: {r['tp']:.0f}\n"
            f"Net RR: {r['net_rr']:.2f} | Score: {r['score']}/100\n"
            f"Order {PENDING_EXPIRE_H} ghante tak valid. Entry lagte hi ✅ message aayega.\n"
            f"Balance: ${state['balance']} | Aaj ke tip: {state['tips_today']}/{MAX_TIPS_PER_DAY}")


# ---------------- main ----------------
def main():
    state = load_state()
    log = load_log()
    now = ist_now()
    today = now.strftime("%Y-%m-%d")
    if state.get("last_day") != today:
        state.update({"trades_today": 0, "losses_today": 0, "tips_today": 0, "watch_today": 0,
                      "alerts_today": 0, "zones_today": [], "last_day": today})
    if state.get("report_from") is None:
        state["report_from"] = len(closed_trades(log))
    print(f"[{VERSION}] Run at {now} Balance {state['balance']}")

    df5 = fetch("5m", "5d")
    df15 = fetch("15m", "15d")
    df1h = fetch("1h", "3mo")
    dfd = fetch("1d", "6mo")
    if len(df5) < 50 or len(df15) < 60 or len(df1h) < 60 or len(dfd) < 30:
        print("Data kam hai, exit")
        save_state(state)
        save_log(log)
        return
    df4h = to_h4(df1h)
    price = float(df5["Close"].iloc[-1])
    atr15, atr5, atr1h = calc_atr(df15), calc_atr(df5), calc_atr(df1h)
    d_tr, h4_tr, h1_tr = get_trend(dfd), get_trend(df4h), get_trend(df1h)

    # 1) Roz ka bias (guaranteed alert)
    if state.get("last_bias_date") != today and (now.hour, now.minute) >= BIAS_TIME:
        send_bias(state, price, d_tr, h4_tr, h1_tr, dfd, df1h, atr1h, today)

    fvgs = find_fvgs(df15, 96)
    obs = find_obs(df15, 60)

    # 2) Raat ki summary agar koi tip nahi bana
    if now.hour >= 22 and state["tips_today"] == 0 and not state.get("open_trade") \
            and not state.get("pending") and state.get("no_tip_msg_date") != today:
        bt, at = poi_text(price, fvgs)
        send_msg(f"📭 Aaj koi tip nahi bana [{VERSION}]\nPrice: {price:.0f}\nDaily: {d_tr} | H4: {h4_tr} | H1: {h1_tr}\n"
                 f"⬇️ Neeche BUY zone: {bt}\n⬆️ Upar SELL zone: {at}\nKal phir check hoga.")
        state["no_tip_msg_date"] = today

    # 3) Pending / open trade sambhalo
    if state.get("pending") or state.get("open_trade"):
        manage(state, log, df5, price, now)
        save_state(state)
        save_log(log)
        return

    # 4) Limits aur session
    if state["tips_today"] >= MAX_TIPS_PER_DAY or state["losses_today"] >= MAX_LOSSES_PER_DAY:
        save_state(state)
        save_log(log)
        return
    if not (SESSION_IST[0] <= now.hour < SESSION_IST[1]):
        print("Session ke bahar")
        save_state(state)
        save_log(log)
        return

    # 5) Zones evaluate karo
    ctx = {"price": price, "atr15": atr15, "atr5": atr5, "d": d_tr, "h4": h4_tr, "h1": h1_tr,
           "df15": df15, "df5": df5, "obs": obs, "opp_zones": fvgs + obs}
    results = []
    for z in fvgs:
        if zone_key(z) in state["zones_today"]:
            continue
        r = evaluate(z, ctx)
        if r:
            results.append(r)

    # 5a) TIP
    tips = [r for r in results if not r["block"] and r["score"] >= SCORE_B and r["dist_atr"] <= TIP_DIST_ATR]
    if tips:
        best = max(tips, key=lambda r: (r["score"], -r["dist"]))
        grade = "A+" if best["score"] >= SCORE_A else "B"
        state["sig_counter"] += 1
        sig_id = f"SIG-{state['sig_counter']}"
        state["tips_today"] += 1
        state["alerts_today"] += 1
        state["zones_today"].append(zone_key(best["zone"]))
        state["pending"] = {"id": sig_id, "direction": best["dir"], "entry": round(best["entry"], 2),
                            "sl": round(best["sl"], 2), "tp": round(best["tp"], 2), "placed_time": now.isoformat(),
                            "score": best["score"], "grade": grade}
        log.append({"id": sig_id, "status": "TIP", "direction": best["dir"], "entry": round(best["entry"], 2),
                    "sl": round(best["sl"], 2), "tp": round(best["tp"], 2), "score": best["score"],
                    "grade": grade, "time": now.isoformat()})
        caption = tip_message(sig_id, best, grade, state)
        chart = make_chart(df15, best["entry"], best["sl"], best["tp"], best["dir"], best["zone"])
        if chart:
            send_photo(chart, caption)
        else:
            send_msg(caption)
        save_state(state)
        save_log(log)
        return

    # 5b) 👀 WATCH alert
    late = now.hour >= LATE_HOUR and state["alerts_today"] == 0
    wscore = WATCH_SCORE_LATE if late else WATCH_SCORE
    wdist = WATCH_DIST_LATE if late else WATCH_DIST_ATR
    watch = [r for r in results if not r["block"] and r["score"] >= wscore and r["dist_atr"] <= wdist]
    if watch and state["watch_today"] < MAX_WATCH_PER_DAY:
        best = max(watch, key=lambda r: (r["score"], -r["dist"]))
        key = zone_key(best["zone"])
        recent = False
        if state.get("last_watch_key") == key and state.get("last_watch_time"):
            try:
                recent = (now - datetime.fromisoformat(state["last_watch_time"])).total_seconds() < 3 * 3600
            except Exception:
                pass
        if not recent:
            z = best["zone"]
            miss = "; ".join(best["missing"][:3]) or "bas confirmation ka wait"
            if best["score"] >= SCORE_B:
                need = "score tip layak hai, bas price ko zone ke paas aana baaki"
            else:
                need = f"tip ke liye {SCORE_B}+ chahiye"
            send_msg(f"👀 SETUP BAN RAHA HAI [{VERSION}]\nDirection: {best['dir']}\n"
                     f"Zone: {z['bottom']:.0f}-{z['top']:.0f}\nPrice: {price:.0f} ({best['dist']:.0f} pts door)\n"
                     f"Score: {best['score']}/100 ({need})\n"
                     f"Daily: {d_tr} | H4: {h4_tr} | H1: {h1_tr}\nKya baaki hai: {miss}")
            state["watch_today"] += 1
            state["alerts_today"] += 1
            state["last_watch_key"] = key
            state["last_watch_time"] = now.isoformat()

    save_state(state)
    save_log(log)


def notify_error(e):
    try:
        state = load_state()
        now = ist_now()
        last = state.get("last_error_time")
        if last and (now - datetime.fromisoformat(last)).total_seconds() < 3600:
            return
        send_msg(f"❌ Bot Error [{VERSION}]: {e}")
        state["last_error_time"] = now.isoformat()
        save_state(state)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        traceback.print_exc()
        notify_error(e)
