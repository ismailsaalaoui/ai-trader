import os
import time
import sqlite3
import threading
import xml.etree.ElementTree as ET
from datetime import datetime
import requests
from flask import Flask, jsonify, render_template

app = Flask(__name__)
DB_PATH = "trader.db"

INITIAL_BALANCE = 100.0
LEVERAGE = 25
POSITION_RATIO = 0.25
LEARNING_RATE = 0.15

BULLISH_WORDS = ["surge", "rally", "etf", "approval", "bull", "gain", "high", "adoption", "buy", "growth"]
BEARISH_WORDS = ["crash", "drop", "hack", "ban", "sec", "lawsuit", "bear", "loss", "fall", "fraud"]

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS agent_state (
            id INTEGER PRIMARY KEY,
            balance REAL,
            is_dead INTEGER,
            w_rsi REAL,
            w_ema REAL,
            w_news REAL,
            last_news TEXT,
            death_time TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            direction TEXT,
            entry_price REAL,
            exit_price REAL,
            pnl REAL,
            balance_after REAL,
            reason TEXT
        )
    """)
    row = c.execute("SELECT * FROM agent_state WHERE id = 1").fetchone()
    if not row:
        c.execute("""
            INSERT INTO agent_state (id, balance, is_dead, w_rsi, w_ema, w_news, last_news, death_time)
            VALUES (1, ?, 0, 0.4, 0.4, 0.2, 'جاري انتظار الأخبار...', '')
        """, (INITIAL_BALANCE,))
    conn.commit()
    conn.close()

def fetch_candles():
    try:
        url = "https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=60"
        r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        data = r.json()
        return [float(k[4]) for k in reversed(data[:30])]
    except Exception:
        url = "https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=1"
        r = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        data = r.json()["result"]["XXBTZUSD"]
        return [float(k[4]) for k in data[-30:]]

def calc_rsi(prices, period=14):
    gains, losses = [], []
    for i in range(1, len(prices)):
        diff = prices[i] - prices[i - 1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))

def calc_ema(prices, period):
    k = 2 / (period + 1)
    ema = prices[0]
    for p in prices[1:]:
        ema = p * k + ema * (1 - k)
    return ema

def fetch_news_sentiment():
    try:
        r = requests.get("https://cointelegraph.com/rss", timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        root = ET.fromstring(r.content)
        titles = [item.find("title").text for item in root.findall(".//item")[:5] if item.find("title") is not None]
        score = 0.0
        for t in titles:
            tl = t.lower()
            score += sum(1 for w in BULLISH_WORDS if w in tl) * 0.25
            score -= sum(1 for w in BEARISH_WORDS if w in tl) * 0.25
        score = max(-1.0, min(1.0, score))
        latest = titles[0] if titles else "لا توجد أخبار حالياً"
        return score, latest
    except Exception:
        return 0.0, "تعذر جلب الأخبار (سيتم الاعتماد على التحليل الفني)"

def trading_loop():
    while True:
        conn = get_db()
        state = conn.execute("SELECT * FROM agent_state WHERE id = 1").fetchone()
        if state["is_dead"] == 1:
            conn.close()
            print("العميل ميت. تم إيقاف التداول نهائياً.")
            break

        try:
            closes = fetch_candles()
            entry_price = closes[-1]
            rsi = calc_rsi(closes)
            ema9 = calc_ema(closes[-15:], 9)
            ema21 = calc_ema(closes[-25:], 21)

            sig_rsi = (50 - rsi) / 50.0
            sig_ema = 1.0 if ema9 > ema21 else -1.0
            sig_news, latest_news = fetch_news_sentiment()

            decision_score = (
                state["w_rsi"] * sig_rsi +
                state["w_ema"] * sig_ema +
                state["w_news"] * sig_news
            )
            direction = "LONG" if decision_score >= 0 else "SHORT"
            print(f"[{datetime.now().strftime('%H:%M:%S')}] فتح صفقة {direction} @ {entry_price} | الرصيد: ${state['balance']:.2f}")

            time.sleep(60)

            new_closes = fetch_candles()
            exit_price = new_closes[-1]
            pct_change = (exit_price - entry_price) / entry_price
            if direction == "SHORT":
                pct_change = -pct_change

            trade_size = state["balance"] * POSITION_RATIO
            pnl = trade_size * pct_change * LEVERAGE
            new_balance = max(0.0, state["balance"] + pnl)

            reward = 1.0 if pnl > 0 else -1.0
            sign = 1.0 if direction == "LONG" else -1.0

            w_rsi = max(0.05, state["w_rsi"] + LEARNING_RATE * reward * (sig_rsi * sign))
            w_ema = max(0.05, state["w_ema"] + LEARNING_RATE * reward * (sig_ema * sign))
            w_news = max(0.05, state["w_news"] + LEARNING_RATE * reward * (sig_news * sign))

            total_w = w_rsi + w_ema + w_news
            w_rsi, w_ema, w_news = w_rsi / total_w, w_ema / total_w, w_news / total_w

            is_dead = 1 if new_balance < 1.0 else 0
            death_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if is_dead else ""
            if is_dead:
                new_balance = 0.0

            reason = f"RSI:{rsi:.1f} | EMA9>{'21' if sig_ema>0 else '21(تحت)'} | News:{sig_news:+.2f}"

            conn.execute("""
                INSERT INTO trades (timestamp, direction, entry_price, exit_price, pnl, balance_after, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (datetime.now().strftime("%H:%M:%S"), direction, entry_price, exit_price, pnl, new_balance, reason))

            conn.execute("""
                UPDATE agent_state
                SET balance = ?, is_dead = ?, w_rsi = ?, w_ema = ?, w_news = ?, last_news = ?, death_time = ?
                WHERE id = 1
            """, (new_balance, is_dead, w_rsi, w_ema, w_news, latest_news, death_time))
            conn.commit()
            conn.close()

            if is_dead:
                print("خسر العميل كامل الرصيد ومات!")
                break

        except Exception as e:
            conn.close()
            print("خطأ مؤقت:", e)
            time.sleep(15)

@app.route("/")
def index():
    conn = get_db()
    state = conn.execute("SELECT * FROM agent_state WHERE id = 1").fetchone()
    conn.close()
    if state["is_dead"] == 1:
        return "<h1 style='text-align:center;margin-top:20%;font-family:sans-serif;color:red'>💀 مات العميل وتم إغلاق الموقع نهائياً</h1>", 410
    return render_template("index.html")

@app.route("/api/status")
def api_status():
    conn = get_db()
    state = dict(conn.execute("SELECT * FROM agent_state WHERE id = 1").fetchone())
    trades = [dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 20").fetchall()]
    conn.close()
    return jsonify({"state": state, "trades": trades})

if __name__ == "__main__":
    init_db()
    t = threading.Thread(target=trading_loop, daemon=True)
    t.start()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
