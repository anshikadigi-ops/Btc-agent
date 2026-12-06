import os, json, requests
import yfinance as yf
import pandas as pd
from google import genai

# 1. Load State
STATE_FILE = "state.json"
if os.path.exists(STATE_FILE):
    with open(STATE_FILE, "r") as f:
        state = json.load(f)
else:
    state = {"balance": 11271.23, "open_trade": None, "wins": 0, "losses": 0}

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
client = genai.Client(api_key=os.environ["GEMINI_API_KEY"].strip())

def send_tg(msg):
    host = "api.telegram.org"
    url = f"https://{host}/bot{TELEGRAM_TOKEN}/sendMessage"
    r = requests.post(url, json={"chat_id": CHAT_ID, "text": msg})
    print("Telegram:", r.status_code, r.text)


# 2. Fetch Live BTC Data via Yahoo Finance (Never Blocks)
btc = yf.Ticker("BTC-USD")
df_m15 = btc.history(period="5d", interval="15m")
df_h1  = btc.history(period="1mo", interval="1h")
df_h4  = btc.history(period="3mo", interval="1h").resample("4h").agg({
    "Open": "first", "High": "max", "Low": "min", "Close": "last"
}).dropna()

price = round(float(df_m15["Close"].iloc[-1]), 2)
high_15 = round(float(df_m15["High"].iloc[-1]), 2)
low_15  = round(float(df_m15["Low"].iloc[-1]), 2)
print(f"Live BTC Price: {price}")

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
    ema_m15 = float(df_m15["Close"].ewm(span=50).mean().iloc[-1])
    ema_h1  = float(df_h1["Close"].ewm(span=50).mean().iloc[-1])
    ema_h4  = float(df_h4["Close"].ewm(span=50).mean().iloc[-1])
    
    delta = df_m15["Close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
    rsi = round(float(100 - (100 / (1 + gain.iloc[-1] / loss.iloc[-1]))), 1)
    
    atr = round(float((df_m15["High"] - df_m15["Low"]).rolling(14).mean().iloc[-1]), 2)
    res = round(float(df_m15["High"].tail(20).max()), 2)
    sup = round(float(df_m15["Low"].tail(20).min()), 2)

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
        print(f"Sideways market. Price:{price}, M15_EMA:{ema_m15:.2f}, H1_EMA:{ema_h1:.2f}")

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
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=prompt
        )
        send_tg(response.text)
        state["open_trade"] = {"direction": direction, "entry": price, "sl": sl, "tp": tp, "risk": risk}

with open(STATE_FILE, "w") as f:
    json.dump(state, f)
