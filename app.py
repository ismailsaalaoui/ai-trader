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
POSITION_RATIO = 0.20
FEE_RATE = 0.0005       # 0.05% عمولة لكل جهة
MIN_CONFIDENCE = 0.40   # يدخل عند توافق 40% فأكثر
LEARNING_RATE = 0.15

ASSETS = [
    {"symbol": "BTC-USD",  "name": "بيتكوين",     "tp": 0.0040, "sl": 0.0025, "lev": 10},
    {"symbol": "ETH-USD",  "name": "إيثريوم",     "tp": 0.0045, "sl": 0.0028, "lev": 10},
    {"symbol": "GC=F",     "name": "الذهب",       "tp": 0.0020, "sl": 0.0012, "lev": 20},
    {"symbol": "SI=F",     "name": "الفضة",       "tp": 0.0030, "sl": 0.0018, "lev": 15},
    {"symbol": "CL=F",     "name": "البترول",     "tp": 0.0035, "sl": 0.0020, "lev": 15},
    {"symbol": "EURUSD=X", "name": "يورو/دولار",  "tp": 0.0012, "sl": 0.0008, "lev": 30},
    {"symbol": "GBPUSD=X", "name": "باوند/دولار", "tp": 0.0015, "sl": 0.0010, "lev": 30},
    {"symbol": "USDJPY=X", "name": "دولار/ين",    "tp": 0.0015, "sl": 0.0010, "lev": 30},
    {"symbol": "NVDA",     "name": "إنفيديا",     "tp": 0.0040, "sl": 0.0025, "lev": 5},
    {"symbol": "TSLA",     "name": "تسلا",        "tp": 0.0045, "sl": 0.0028, "lev": 5},
    {"symbol": "AAPL",     "name": "أبل",         "tp": 0.0030, "sl": 0.0018, "lev": 5},
]

BULLISH_WORDS = ["surge", "rally", "etf", "approval", "bull", "gain", "high", "rise", "jump", "growth", "profit", "beat"]
BEARISH_WORDS = ["crash", "drop", "hack", "ban", "sec", "lawsuit", "bear", "loss", "fall", "plunge", "inflation", "war"]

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
            death_time TEXT,
            last_action TEXT DEFAULT 'جاري فحص الأسواق...',
            total_fees REAL DEFAULT 0.0
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            asset TEXT DEFAULT 'بيتكوين',
            direction TEXT,
            entry_price REAL,
            exit_price REAL,
            pnl REAL,
            balance_after REAL,
            reason TEXT,
            fee REAL DEFAULT 0.0
        )
    """)
    for sql in [
        "ALTER TABLE agent_state ADD COLUMN last_action TEXT DEFAULT 'جاري فحص الأسواق...'",
        "ALTER TABLE agent_state ADD COLUMN total_fees REAL DEFAULT 0.0",
        "ALTER TABLE trades ADD COLUMN fee REAL DEFAULT 0.0",
        "ALTER TABLE trades ADD COLUMN asset TEXT DEFAULT 'بيتكوين'"
    ]:
        try:
            c.execute(sql)
        except Exception:
            pass

    row = c.execute("SELECT * FROM agent_state WHERE id = 1").fetchone()
    if not row:
        c.execute("""
            INSERT INTO agent_state (id, balance, is_dead, w_rsi, w_ema, w_news, last_news, death_time, last_action, total_fees)
            VALUES (1, ?, 0, 0.4, 0.4, 0.2, 'جاري انتظار الأخبار...', '', 'جاري فحص الأسواق...', 0.0)
        """, (INITIAL_BALANCE,))
    conn.commit()
    conn.close()

def fetch_yahoo_candles(symbol):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=5m&range=1d"
    r = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    timestamps = res.get("timestamp", [])
    if not timestamps or (time.time() - timestamps[-1] > 1200):
        return None, None  # السوق مغلق حالياً
    closes = [float(c) for c in res["indicators"]["quote"][0]["close"] if c is not None]
    if len(closes) < 25:
        return None, None
    spot = float(res["meta"].get("regularMarketPrice", closes[-1]))
    return closes[-30:], spot

def fetch_live_price(symbol):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1m&range=1d"
    r = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    meta = r.json()["chart"]["result"][0]["meta"]
    return float(meta["regularMarketPrice"])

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
    urls = [
        "https://feeds.finance.yahoo.com/rss/2.0/headline?s=GC=F,CL=F,EURUSD=X,NVDA,BTC-USD&region=US&lang=en-US",
        "https://cointelegraph.com/rss"
    ]
    for url in urls:
        try:
            r = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
            root = ET.fromstring(r.content)
            titles = [item.find("title").text for item in root.findall(".//item")[:6] if item.find("title") is not None]
            if not titles:
                continue
            score = 0.0
            for t in titles:
                tl = t.lower()
                score += sum(1 for w in BULLISH_WORDS if w in tl) * 0.20
                score -= sum(1 for w in BEARISH_WORDS if w in tl) * 0.20
            return max(-1.0, min(1.0, score)), titles[0]
        except Exception:
            continue
    return 0.0, "تعذر جلب الأخبار (الاعتماد على التحليل الفني)"

def update_action(text, latest_news=None):
    conn = get_db()
    if latest_news:
        conn.execute("UPDATE agent_state SET last_action = ?, last_news = ? WHERE id = 1", (text, latest_news))
    else:
        conn.execute("UPDATE agent_state SET last_action = ? WHERE id = 1", (text,))
    conn.commit()
    conn.close()

def trading_loop():
    while True:
        conn = get_db()
        state = conn.execute("SELECT * FROM agent_state WHERE id = 1").fetchone()
        conn.close()
        if state["is_dead"] == 1:
            break

        try:
            sig_news, latest_news = fetch_news_sentiment()
            best = None
            open_count = 0

            for asset in ASSETS:
                try:
                    closes, spot = fetch_yahoo_candles(asset["symbol"])
                    if not closes:
                        continue
                    open_count += 1
                    rsi = calc_rsi(closes)
                    ema9 = calc_ema(closes[-15:], 9)
                    ema21 = calc_ema(closes[-25:], 21)

                    sig_rsi = (50 - rsi) / 50.0
                    sig_ema = 1.0 if ema9 > ema21 else -1.0
                    score = (
                        state["w_rsi"] * sig_rsi +
                        state["w_ema"] * sig_ema +
                        state["w_news"] * sig_news
                    )
                    if best is None or abs(score) > abs(best["score"]):
                        best = {
                            "asset": asset, "score": score, "spot": spot,
                            "rsi": rsi, "sig_rsi": sig_rsi, "sig_ema": sig_ema
                        }
                except Exception:
                    continue

            if not best or abs(best["score"]) < MIN_CONFIDENCE:
                msg = f"يفحص {open_count} سوقاً مفتوحاً — أقوى إشارة: {best['asset']['name']} ({abs(best['score'])*100:.0f}%)" if best else "جاري فحص الأسواق المفتوحة..."
                update_action(msg, latest_news)
                time.sleep(60)
                continue

            asset = best["asset"]
            direction = "LONG" if best["score"] > 0 else "SHORT"
            entry_price = best["spot"]
            update_action(f"صفقة مفتوحة: {asset['name']} ({direction}) @ {entry_price:,.4g}", latest_news)

            exit_price = entry_price
            close_reason = "انتهاء الوقت"
            for _ in range(60):
                time.sleep(15)
                try:
                    current_price = fetch_live_price(asset["symbol"])
                except Exception:
                    continue
                move = (current_price - entry_price) / entry_price
                if direction == "SHORT":
                    move = -move
                if move >= asset["tp"]:
                    exit_price = current_price
                    close_reason = "جني أرباح TP"
                    break
                if move <= -asset["sl"]:
                    exit_price = current_price
                    close_reason = "وقف خسارة SL"
                    break
                exit_price = current_price

            pct_change = (exit_price - entry_price) / entry_price
            if direction == "SHORT":
                pct_change = -pct_change

            trade_size = state["balance"] * POSITION_RATIO
            notional = trade_size * asset["lev"]
            fee = notional * FEE_RATE * 2
            net_pnl = (notional * pct_change) - fee
            new_balance = max(0.0, state["balance"] + net_pnl)

            reward = 1.0 if net_pnl > 0 else -1.0
            sign = 1.0 if direction == "LONG" else -1.0

            w_rsi = max(0.05, state["w_rsi"] + LEARNING_RATE * reward * (best["sig_rsi"] * sign))
            w_ema = max(0.05, state["w_ema"] + LEARNING_RATE * reward * (best["sig_ema"] * sign))
            w_news = max(0.05, state["w_news"] + LEARNING_RATE * reward * (sig_news * sign))

            total_w = w_rsi + w_ema + w_news
            w_rsi, w_ema, w_news = w_rsi / total_w, w_ema / total_w, w_news / total_w

            is_dead = 1 if new_balance < 1.0 else 0
            death_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S") if is_dead else ""
            if is_dead:
                new_balance = 0.0

            reason = f"{close_reason} | RSI:{best['rsi']:.0f}"
            conn = get_db()
            conn.execute("""
                INSERT INTO trades (timestamp, asset, direction, entry_price, exit_price, pnl, balance_after, reason, fee)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (datetime.now().strftime("%H:%M:%S"), asset["name"], direction, entry_price, exit_price, net_pnl, new_balance, reason, fee))

            conn.execute("""
                UPDATE agent_state
                SET balance = ?, is_dead = ?, w_rsi = ?, w_ema = ?, w_news = ?, last_news = ?, death_time = ?,
                    last_action = ?, total_fees = total_fees + ?
                WHERE id = 1
            """, (new_balance, is_dead, w_rsi, w_ema, w_news, latest_news, death_time, f"أغلق {asset['name']} ({close_reason})", fee))
            conn.commit()
            conn.close()

            if is_dead:
                break

        except Exception as e:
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
