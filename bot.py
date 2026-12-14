import os, json, requests
import pandas as pd
import yfinance as yf
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from datetime import datetime, timezone, timedelta

VERSION = "v2.6-APlus-Forming"
START_BALANCE = 10000
LOT = 0.15
COMMISSION = 6.0
MIN_SL_PTS = 250.0
MIN_QUALITY_SCORE = 85
TARGET_RR = 2.0
MIN_NET_RR = 1.8
MAX_TRADES_PER_DAY = 1
MAX_LOSSES_PER_DAY = 1
ACTIVE_SESSION_IST = (9, 23)
TIME_EXIT_HOURS = 24

TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

def ist_now():
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))

def send_msg(text):
    if not TOKEN or not CHAT_ID:
        print(text)
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"}, timeout=15)
    except Exception as e:
        print("TG error", e)

def send_photo(path, caption):
    if not TOKEN or not CHAT_ID:
        print(caption)
        return
    try:
        with open(path, "rb") as f:
            requests.post(f"https://api.telegram.org/bot{TOKEN}/sendPhoto", data={"chat_id": CHAT_ID, "caption": caption, "parse_mode": "HTML"}, files={"photo": f}, timeout=30)
    except Exception as e:
        print("TG photo error", e)

def load_state():
    default = {"balance": START_BALANCE, "open_trade": None, "last_bias_date": None, "bias": "NEUTRAL", "bias_invalidated": False, "trades_today": 0, "losses_today": 0, "last_trade_date": None, "limit_msg_date": None, "sig_counter": 0, "last_forming_alert": None, "last_forming_zone": None, "no_trade_msg_date": None}
    try:
        with open("state.json", "r") as f:
            s = json.load(f)
        for k, v in default.items():
            if k not in s:
                s[k] = v
        return s
    except:
        return default

def save_state(s):
    with open("state.json", "w") as f:
        json.dump(s, f, indent=2)

def load_log():
    try:
        with open("signals_log.json", "r") as f:
            d = json.load(f)
            return d if isinstance(d, list) else []
    except:
        return []

def save_log(log):
    with open("signals_log.json", "w") as f:
        json.dump(log, f, indent=2)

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

def calc_atr(df, n=14):
    if len(df) < n + 1:
        return 150.0
    h, l, c = df["High"], df["Low"], df["Close"]
    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    v = tr.rolling(n).mean().iloc[-1]
    return float(v) if pd.notna(v) and v > 0 else 150.0

def get_trend(df):
    if len(df) < 55:
        return "NEUTRAL"
    try:
        e20 = df["Close"].ewm(span=20).mean().iloc[-1]
        e50 = df["Close"].ewm(span=50).mean().iloc[-1]
        c = df["Close"].iloc[-1]
        if c > e20 > e50:
            return "UP"
        if c < e20 < e50:
            return "DOWN"
        return "NEUTRAL"
    except:
        return "NEUTRAL"

def find_fvgs(df):
    fvgs = []
    if len(df) < 10:
        return fvgs
    for i in range(2, len(df)):
        try:
            if df["Low"].iloc[i] > df["High"].iloc[i-2]:
                fvgs.append({"top": float(df["Low"].iloc[i]), "bottom": float(df["High"].iloc[i-2]), "dir": "BUY", "idx": i, "mitigated": False})
            if df["High"].iloc[i] < df["Low"].iloc[i-2]:
                fvgs.append({"top": float(df["Low"].iloc[i-2]), "bottom": float(df["High"].iloc[i]), "dir": "SELL", "idx": i, "mitigated": False})
        except:
            pass
    return fvgs[-15:]

def find_obs(df):
    obs = []
    if len(df) < 10:
        return obs
    for i in range(1, len(df)-1):
        try:
            rng = df["High"].iloc[i] - df["Low"].iloc[i]
            if rng <= 0:
                continue
            if df["Close"].iloc[i+1] > df["High"].iloc[i] and df["Close"].iloc[i] < df["Open"].iloc[i]:
                obs.append({"top": float(df["High"].iloc[i]), "bottom": float(df["Low"].iloc[i]), "dir": "BUY"})
            if df["Close"].iloc[i+1] < df["Low"].iloc[i] and df["Close"].iloc[i] > df["Open"].iloc[i]:
                obs.append({"top": float(df["High"].iloc[i]), "bottom": float(df["Low"].iloc[i]), "dir": "SELL"})
        except:
            pass
    return obs[-10:]

def check_bos(df, direction):
    if len(df) < 20:
        return False
    try:
        recent_high = df["High"].iloc[-20:-5].max()
        recent_low = df["Low"].iloc[-20:-5].min()
        last_close = df["Close"].iloc[-1]
        if direction == "BUY" and last_close > recent_high:
            return True
        if direction == "SELL" and last_close < recent_low:
            return True
        return False
    except:
        return False

def impulse_present(df3m, direction):
    if len(df3m) < 15:
        return False
    try:
        atr = calc_atr(df3m, 14)
        last = df3m.iloc[-5:]
        for _, r in last.iterrows():
            body = abs(r["Close"] - r["Open"])
            rng = r["High"] - r["Low"]
            if direction == "BUY" and r["Close"] > r["Open"] and body > 1.2 * atr and rng > 1.5 * atr:
                return True
            if direction == "SELL" and r["Close"] < r["Open"] and body > 1.2 * atr and rng > 1.5 * atr:
                return True
        return False
    except:
        return False

def nearest_poi(price, fvgs, obs, direction):
    best = None
    best_dist = 1e18
    for z in fvgs + obs:
        if z["dir"] != direction:
            continue
        mid = (z["top"] + z["bottom"]) / 2
        d = abs(mid - price)
        if d < best_dist:
            best_dist = d
            best = z
    return best, best_dist

def make_chart(df, entry, sl, tp, direction, zone=None):
    try:
        plt.figure(figsize=(10, 5))
        d = df.tail(80)
        plt.plot(d.index, d["Close"], label="Close", linewidth=1.2)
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

def main():
    state = load_state()
    log = load_log()
    now = ist_now()
    today = now.strftime("%Y-%m-%d")
    if state.get("last_trade_date") != today:
        state["trades_today"] = 0
        state["losses_today"] = 0
        state["last_trade_date"] = today
    print(f"[{VERSION}] Run at {now} Balance {state['balance']}")
    df_mo = fetch("1mo", "1y")
    df_w = fetch("1wk", "6mo")
    df_d = fetch("1d", "3mo")
    df_h4 = fetch("4h", "1mo")
    df_h1 = fetch("1h", "1mo")
    df_m15 = fetch("15m", "15d")
    df_3m = fetch("3m", "2d")
    if len(df_m15) < 30 or len(df_d) < 10:
        print("Data not enough, exit")
        save_state(state)
        return
    price = float(df_m15["Close"].iloc[-1])
    atr15 = calc_atr(df_m15, 14)
    ot = state.get("open_trade")
    if ot:
        entry = ot["entry"]
        sl = ot["sl"]
        tp = ot["tp"]
        d = ot["direction"]
        entry_time = datetime.fromisoformat(ot["entry_time"])
        age_h = (now - entry_time).total_seconds() / 3600
        result = None
        for _, r in df_m15.tail(10).iterrows():
            hi, lo = float(r["High"]), float(r["Low"])
            if d == "BUY":
                sl_hit = lo <= sl
                tp_hit = hi >= tp
            else:
                sl_hit = hi >= sl
                tp_hit = lo <= tp
            if sl_hit and tp_hit:
                result = "AMBIGUOUS"
                break
            if sl_hit:
                result = "LOSS"
                break
            if tp_hit:
                result = "WIN"
                break
        if result is None and age_h > TIME_EXIT_HOURS:
            result = "TIME_EXIT"
        if result:
            if result == "WIN":
                pnl = (tp - entry) * LOT - COMMISSION if d == "BUY" else (entry - tp) * LOT - COMMISSION
            elif result == "LOSS":
                pnl = -((entry - sl) * LOT + COMMISSION) if d == "BUY" else -((sl - entry) * LOT + COMMISSION)
            elif result == "AMBIGUOUS":
                pnl = -COMMISSION
            else:
                pnl = (price - entry) * LOT - COMMISSION if d == "BUY" else (entry - price) * LOT - COMMISSION
            state["balance"] = round(state["balance"] + pnl, 2)
            if result in ("LOSS", "AMBIGUOUS"):
                state["losses_today"] += 1
            log.append({"id": ot["id"], "status": result, "pnl": round(pnl, 2), "close_time": now.isoformat(), "close_price": price})
            send_msg(f"📊 Trade Close [{VERSION}]\nID: {ot['id']} | {d}\nResult: {result}\nPnL: ${round(pnl,2)}\nBalance: ${state['balance']}")
            state["open_trade"] = None
            save_state(state)
            save_log(log)
            return
        else:
            print(f"Open trade active {ot['id']} {d} entry {entry} price {price}")
            save_state(state)
            return
    m_tr = get_trend(df_mo)
    w_tr = get_trend(df_w)
    d_tr = get_trend(df_d)
    h4_tr = get_trend(df_h4)
    h1_tr = get_trend(df_h1)
    try:
        prev_high = float(df_d["High"].iloc[-2])
        prev_low = float(df_d["Low"].iloc[-2])
    except:
        prev_high, prev_low = price, price
    bias = d_tr
    if state.get("bias") == "UP" and price < prev_low:
        bias = "NEUTRAL"
        state["bias_invalidated"] = True
    elif state.get("bias") == "DOWN" and price > prev_high:
        bias = "NEUTRAL"
        state["bias_invalidated"] = True
    else:
        bias = d_tr
    state["bias"] = bias
    if state.get("last_bias_date") != today and now.hour >= 8:
        fvgs_h4 = find_fvgs(df_h4)
        obs_h4 = find_obs(df_h4)
        below, _ = nearest_poi(price, fvgs_h4, obs_h4, "BUY")
        above, _ = nearest_poi(price, fvgs_h4, obs_h4, "SELL")
        below_txt = f"{below['bottom']:.0f}-{below['top']:.0f}" if below else "N/A"
        above_txt = f"{above['bottom']:.0f}-{above['top']:.0f}" if above else "N/A"
        inv = f"Daily close below {prev_low:.0f}" if bias == "UP" else (f"Daily close above {prev_high:.0f}" if bias == "DOWN" else "NEUTRAL - No trade")
        msg = (f"🌅 AAJ KA BIAS — {bias}\n"
               f"📅 Monthly: {m_tr} | Weekly: {w_tr} | Daily: {d_tr}\n"
               f"📊 Prev High: {prev_high:.0f} | Prev Low: {prev_low:.0f}\n"
               f"⬇️ Neeche POI: {below_txt}\n"
               f"⬆️ Upar POI: {above_txt}\n"
               f"❌ Invalidation: {inv}\n"
               f"📌 Action: Sirf A+ (85+) setup mile to hi 1 trade, warna NO TRADE\n"
               f"[{VERSION}]")
        send_msg(msg)
        state["last_bias_date"] = today
    if now.hour >= 22 and state["trades_today"] == 0 and state.get("no_trade_msg_date") != today:
        send_msg(f"📭 Aaj koi A+ setup nahi bana — NO TRADE DAY\nBias: {bias} | Price: {price:.0f}\nKal phir check hoga. [{VERSION}]")
        state["no_trade_msg_date"] = today
    if state["trades_today"] >= MAX_TRADES_PER_DAY:
        if state.get("limit_msg_date") != today:
            send_msg(f"✅ Aaj ka 1 A+ trade ho gaya hai. Ab aur trade nahi. Kal phir check hoga. [{VERSION}]")
            state["limit_msg_date"] = today
        save_state(state)
        save_log(log)
        return
    if state["losses_today"] >= MAX_LOSSES_PER_DAY:
        save_state(state)
        return
    if not (ACTIVE_SESSION_IST[0] <= now.hour < ACTIVE_SESSION_IST[1]):
        print("Outside session")
        save_state(state)
        return
    fvgs = find_fvgs(df_m15)
    obs = find_obs(df_m15)
    last_candle = df_m15.iloc[-2]
    o, c = float(last_candle["Open"]), float(last_candle["Close"])
    lo_c, hi_c = float(last_candle["Low"]), float(last_candle["High"])
    candidates = []
    for z in fvgs:
        if z["mitigated"]:
            continue
        mid = (z["top"] + z["bottom"]) / 2
        if abs(mid - price) > 3 * atr15:
            continue
        candidates.append(z)
    if not candidates:
        print("No fresh FVG near price")
        save_state(state)
        save_log(log)
        return
    for z in candidates:
        direction = z["dir"]
        entry = (z["top"] + z["bottom"]) / 2
        block = None
        score = 0
        if bias == "NEUTRAL":
            block = "DAILY_NEUTRAL"
        elif (bias == "UP" and direction != "BUY") or (bias == "DOWN" and direction != "SELL"):
            block = "COUNTER_DAILY"
        else:
            score += 20
        if not block:
            if (h4_tr == "UP" and direction != "BUY") or (h4_tr == "DOWN" and direction != "SELL"):
                block = "COUNTER_H4"
            elif h4_tr == "NEUTRAL":
                score += 5
            else:
                score += 20
        if not block:
            if (h1_tr == "UP" and direction != "BUY") or (h1_tr == "DOWN" and direction != "SELL"):
                block = "COUNTER_H1"
            elif h1_tr == "NEUTRAL":
                score += 5
            else:
                score += 10
        if not block:
            if impulse_present(df_3m, direction):
                score += 15
            else:
                block = "NO_IMPULSE"
        if not block:
            size = z["top"] - z["bottom"]
            if size > 0.3 * atr15:
                score += 15
            else:
                score += 5
        if not block:
            has_ob = any(ob["dir"] == direction and not (ob["top"] < z["bottom"] or ob["bottom"] > z["top"]) for ob in obs)
            has_bos = check_bos(df_m15, direction)
            if has_ob:
                score += 10
            if has_bos:
                score += 10
            if not has_ob and not has_bos:
                block = "NO_OB_BOS"
        if not block:
            inside = (lo_c <= z["top"] and hi_c >= z["bottom"])
            if direction == "BUY":
                if not (inside and c > o):
                    block = "NO_CONFIRMATION"
            else:
                if not (inside and c < o):
                    block = "NO_CONFIRMATION"
        if direction == "BUY":
            swing = float(df_m15["Low"].iloc[-10:].min())
            struct_sl = swing - 0.2 * atr15
            sl_pts = max(MIN_SL_PTS, 1.5 * atr15, abs(entry - struct_sl))
            sl = entry - sl_pts
            tp = entry + sl_pts * TARGET_RR
        else:
            swing = float(df_m15["High"].iloc[-10:].max())
            struct_sl = swing + 0.2 * atr15
            sl_pts = max(MIN_SL_PTS, 1.5 * atr15, abs(struct_sl - entry))
            sl = entry + sl_pts
            tp = entry - sl_pts * TARGET_RR
        if not block:
            if sl_pts / atr15 < 1.2:
                block = "SL_TOO_TIGHT"
        if not block:
            gross_p = sl_pts * TARGET_RR * LOT
            gross_l = sl_pts * LOT
            net_rr = (gross_p - COMMISSION) / (gross_l + COMMISSION) if (gross_l + COMMISSION) > 0 else 0
            if net_rr < MIN_NET_RR:
                block = "LOW_RR"
        if not block:
            if direction == "BUY":
                magnet = float(df_m15["High"].iloc[-20:].max())
                if abs(magnet - sl) < 1.0 * sl_pts:
                    block = "MAGNET_NEAR"
            else:
                magnet = float(df_m15["Low"].iloc[-20:].min())
                if abs(magnet - sl) < 1.0 * sl_pts:
                    block = "MAGNET_NEAR"
        if not block:
            opp_dir = "SELL" if direction == "BUY" else "BUY"
            opp, opp_dist = nearest_poi(entry, fvgs, obs, opp_dir)
            if opp and opp_dist < 1.0 * sl_pts:
                block = "OPP_POI_NEAR"
        if not block and score < MIN_QUALITY_SCORE:
            block = f"LOW_SCORE_{score}"
        state["sig_counter"] += 1
        sig_id = f"SIG-{state['sig_counter']}"
        if block:
            print(f"{sig_id} BLOCKED {direction} score {score} reason {block}")
            log.append({"id": sig_id, "status": "BLOCKED", "direction": direction, "entry": round(entry, 2), "score": score, "reason": block, "time": now.isoformat()})
            try:
                if score >= 60 and block not in ("COUNTER_DAILY", "COUNTER_H4", "COUNTER_H1", "DAILY_NEUTRAL", "MAGNET_NEAR", "OPP_POI_NEAR"):
                    zone_key = f"{direction}_{int(z['top'])}"
                    last_t = state.get("last_forming_alert")
                    last_z = state.get("last_forming_zone")
                    recent = False
                    if last_t and last_z == zone_key:
                        try:
                            if (now - datetime.fromisoformat(last_t)).total_seconds() < 7200:
                                recent = True
                        except:
                            pass
                    if not recent:
                        if block == "NO_CONFIRMATION":
                            missing = "Confirmation candle ka wait hai"
                        elif str(block).startswith("LOW_SCORE"):
                            missing = f"Score {score}/85 hai, A+ ke liye aur points chahiye"
                        else:
                            missing = f"Abhi {block} hai, A+ nahi bana"
                        dist = abs(entry - price)
                        send_msg(f"👀 SETUP BAN RAHA HAI — Dhyan Do!\nDirection: {direction}\nZone: {z['bottom']:.0f}-{z['top']:.0f}\nPrice: {price:.0f} ({dist:.0f} pts door)\nScore: {score}/85\nKya baki hai: {missing}\nA+ bane to turant 🔥 SIGNAL aayega\n[{VERSION}]")
                        state["last_forming_alert"] = now.isoformat()
                        state["last_forming_zone"] = zone_key
            except Exception as e:
                print("forming alert error", e)
            continue
        grade = "A+"
        state["open_trade"] = {"id": sig_id, "direction": direction, "entry": round(entry, 2), "sl": round(sl, 2), "tp": round(tp, 2), "entry_time": now.isoformat(), "score": score, "grade": grade}
        state["trades_today"] += 1
        log.append({"id": sig_id, "status": "EXECUTED", "direction": direction, "entry": round(entry, 2), "sl": round(sl, 2), "tp": round(tp, 2), "score": score, "grade": grade, "time": now.isoformat()})
        chart = make_chart(df_m15, entry, sl, tp, direction, z)
        caption = (f"🔥 A+ SIGNAL [{VERSION}]\nID: {sig_id} | {direction}\n"
                   f"Entry: {entry:.0f} | SL: {sl:.0f} | TP: {tp:.0f}\n"
                   f"Score: {score}/100 Grade: {grade}\n"
                   f"Balance: ${state['balance']} | Aaj ka trade: {state['trades_today']}/1")
        if chart:
            send_photo(chart, caption)
        else:
            send_msg(caption)
        save_state(state)
        save_log(log)
        return
    save_state(state)
    save_log(log)

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        traceback.print_exc()
        send_msg(f"❌ Bot Error [{VERSION}]: {e}")
