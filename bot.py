import os, json, requests
import pandas as pd
import google.generativeai as genai

# 1. Load State (Balance & Open Trade)
STATE_FILE = "state.json"
if os.path.exists(STATE_FILE):
    with open(STATE_FILE, "r") as f:
        state = json.load(f)
else:
    state = {"balance": 11271.23, "open_trade": None, "wins": 0, "losses": 0}

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
genai.configure(api_key=os.environ["GEMINI_API_KEY"])

def send_tg(msg):
    url = f"https://telegram.org{TELEGRAM_TOKEN}/sendMessage"
    r = requests.post(url, json={"chat_id": CHAT_ID, "text": msg})
    print("Telegram status:", r.status_code, r.text)

# 2. Fetch Live BTC Data from Kraken API
def get_klines(interval_min, limit=100):
    base_url = "https://kraken.com"
    query_params = {"pair": "XBTUSD", "interval": interval_min}
    res = requests.get(base_url, params=query_params).json()
    pair_key = [k for k in res["result"].keys() if k != "last"][0]
    data = res["result"][pair_key][-limit:]
    df = pd.DataFrame(data, columns=["time","open","high","low","close","vwap","vol","count"])
    for col in ["open","high","low","close"]:
        df[col] = df[col].astype(float)
    return df

df_m15 = get_klines(15)
df_h1  = get_klines(60)
df_h4  = get_klines(240)

price = df_m15["close"].iloc[-1]
high_15 = df_m15["high"].iloc[-1]
low_15  = df_m15["low"].iloc[-1]

# 3. Auto Check Open Trade (Win / Loss Update)
if state["open_trade"]:
    t = state["open_trade"]
    result = None
    if t["direction"] == "BUY":
        if high_15 >= t["tp"]: result = "WIN"
        elif low_15 <= t["sl"]: result = "LOSS"
    else:
        if low_15 <= t["tp"]: result = "WIN"
        elif high_15 >= t["sl"]: result = "LOSS"

    if result:
        pnl = (t["risk"] * 2) if result == "WIN" else -t["risk"]
        state["balance"] = round(state["balance"] + pnl, 2)
        if result == "WIN": state["wins"] += 1
        else: state["losses"] += 1
        state["open_trade"] = None
        total = state["wins"] + state["losses"]
        win_rate = round((state["wins"] / total) * 100, 1)
        send_tg(f"🔔 TRADE CLOSED: {result}\nPnL: ${pnl:+.2f}\nNew Balance: ${state['balance']}\n30-Trade Progress: {total}/30 (Win Rate: {win_rate}%)")

# 4. If No Open Trade, Analyze & Generate New Tip
if not state["open_trade"]:
    ema_m15 = df_m15["close"].ewm(span=50).mean().iloc[-1]
    ema_h1  = df_h1["close"].ewm(span=50).mean().iloc[-1]
    ema_h4  = df_h4["close"].ewm(span=50).mean().iloc[-1]
    
    delta = df_m15["close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
    rsi = round(100 - (100 / (1 + gain.iloc[-1] / loss.iloc[-1])), 1)
    
    atr = round((df_m15["high"] - df_m15["low"]).rolling(14).mean().iloc[-1], 2)
    res = round(df_m15["high"].tail(20).max(), 2)
    sup = round(df_m15["low"].tail(20).min(), 2)

    if price < ema_m15 and price < ema_h1:
        direction = "SELL"
        sl = round(price + (1.5 * atr), 2)
        tp = round(price - (3.0 * atr), 2)
    elif price > ema_m15 and price > ema_h1:
        direction = "BUY"
        sl = round(price - (1.5 * atr), 2)
        tp = round(price + (3.0 * atr), 2)
    else:
        direction = None
        print(f"No clear trend right now. Price: {price}, M15_EMA: {ema_m15:.2f}, H1_EMA: {ema_h1:.2f}")

    if direction:
        risk = round(state["balance"] * 0.0033, 2)
        lot = round(risk / abs(price - sl), 2)
        
        prompt = f"""
        Generate a BTC Paper Trading Tip in exact format below. Keep Hinglish tone sharp and institutional.
        Data: Price={price}, Direction={direction}, Entry={price}, SL={sl}, TP={tp}, Lot={lot}, Risk=${risk}, Balance=${state['balance']}, M15_EMA={ema_m15:.2f}, H1_EMA={ema_h1:.2f}, H4_EMA={ema_h4:.2f}, RSI={rsi}, ATR={atr}, Resistance={res}, Support={sup}.

        Exact Format:
        ₿ BTC PAPER TIP — Funded Agent

        Direction : { 'BUY (Long) 📈' if direction=='BUY' else 'SELL (Short) 📉' }
        Entry     : {price}
        Stop Loss : {sl}
        TP        : {tp} (RR 1:2)
        Lot       : {lot} (paper)
        Risk      : ${risk} (paper)
        Confidence: [Score 60-90]/100

        Agents ki raay:
        - TrendAgent [{direction} [Score]]: Trend: M15 {'up' if price>ema_m15 else 'down'}, H1 {'up' if price>ema_h1 else 'down'}, H4 {'up' if price>ema_h4 else 'down'} — [1 line Hinglish summary].
        - StructureAgent [{direction} [Score]]: Structure: [1 line Hinglish price action/BOS note].
        - MomentumAgent [NEUTRAL/BUY/SELL [Score]]: Momentum: RSI {rsi} — [1 line Hinglish note].
        - VolatilityAgent [NEUTRAL 50]: Volatility: M15 ATR {atr} points — [1 line note].
        - LocationAgent [NEUTRAL 50]: Location note: resistance {res}; support {sup} — [1 line Hinglish savdhaani note].

        Paper balance: ${state['balance']}
        PAPER MODE — unproven prototype, funded live par mat lena
        """
        model = genai.GenerativeModel("gemini-2.5-flash")
        tip_msg = model.generate_content(prompt).text
        send_tg(tip_msg)
        state["open_trade"] = {"direction": direction, "entry": price, "sl": sl, "tp": tp, "risk": risk}

with open(STATE_FILE, "w") as f:
    json.dump(state, f)
