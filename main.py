"""
Signals FM - main application (Flask)
---------------------------------------------------------------------------
What decides a signal
  The verdict (LONG / SHORT / WAIT), the confidence, the stop-loss and the
  three targets come from the signal engine (signal_engine.py, v3.2): a model
  trained on 2020-2025 candles and tested on data it never saw (see
  signal_model.json for the test results, README.md for how to read them).

What the "Pro terminal" adds (display only, none of it changes the verdict)
  The analysis functions in this file: Hawkes pressure, Bayesian lean,
  quantile volatility, conformal confidence, Kelly sizing, order-flow and
  VPIN, HMM regime, jump detector, meta-label filter, cross-asset divergence,
  permutation entropy, order-book depth, VWAP deviation, Hurst, wavelet
  denoising, CUSUM breaks, liquidity sweeps and the other liquidity-scanner
  panels. They describe the market; they were not backtested as a trading
  system and must not be read as a win probability.

Routes defined here
  /signal, /api/engine, /candles, /liquidity, /ticker  -> members only,
      rate limited, coin and timeframe checked against the site's lists
  /coins                                               -> public list of names
  plus the pages (landing, login, dashboard, terms, privacy, ...) and the
  registration of every blueprint (auth, trades, watchlist, alerts, autotrade,
  demo trading, signal hub, news, track record, assistant, ...).

Run locally
    pip install -r requirements.txt
    python main.py            ->  http://localhost:5000/
  Deployed with gunicorn (see Procfile) on Railway; settings come from
  environment variables (.env.example lists them).
---------------------------------------------------------------------------
"""

# First, before pandas/numpy load and before any thread starts: fewer malloc arenas and math-library threads
# (memtrim.py; keeps the Railway memory bill down).
import memtrim
memtrim.setup()

import gzip
import hashlib
import math
import os
import threading
import time

from flask import Flask, jsonify, request, render_template, redirect, url_for, session
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import pandas as pd
import numpy as np
import ccxt
import signal_engine

# pandas-ta is optional: it is not published for every Python version, so we
# ship a numpy/pandas fallback for the two indicators generate_signal() needs
# (RSI + MACD) that produces equivalent columns. The verdict/confidence logic
# itself is untouched either way.
try:
    import pandas_ta as ta
    _HAS_PANDAS_TA = True
except ImportError:  # pragma: no cover - exercised only when pandas-ta is absent
    ta = None
    _HAS_PANDAS_TA = False


def _ta_rsi(series, length=14):
    """Wilder-smoothed RSI (same formula as pandas_ta.rsi)."""
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / length, min_periods=length, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - 100 / (1 + rs)
    return rsi.where((avg_loss != 0) | (avg_gain != 0), 100.0)


def _ta_macd(series, fast=12, slow=26, signal=9):
    """EMA-based MACD (same formula as pandas_ta.macd)."""
    ema_fast = series.ewm(span=fast, adjust=False).mean()
    ema_slow = series.ewm(span=slow, adjust=False).mean()
    macd = ema_fast - ema_slow
    signal_line = macd.ewm(span=signal, adjust=False).mean()
    return macd, signal_line

# v4 ke naye concepts ke liye extra libraries
from hmmlearn.hmm import GaussianHMM
from sklearn.ensemble import RandomForestClassifier

from datetime import timedelta
app = Flask(__name__)

# Railway (aur zyada tar hosting platforms) apps ko HTTP proxy ke peeche
# chalate hain, isliye Flask ko batana zaroori hai ke asal request HTTPS
# thi - warna OAuth redirect URIs galti se http:// ban jate hain aur
# Google/X "redirect_uri_mismatch" error deta hai.
from werkzeug.middleware.proxy_fix import ProxyFix
# x_for=1: the visitor's real IP comes from the proxy's X-Forwarded-For header, so rate limits
# (login, contact form) count per visitor instead of treating everyone as the proxy's single IP.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
import secrets as _secrets

# SECRET_KEY hamesha environment variable se aani chahiye (Railway Variables
# mein set karein). Agar set nahi hai, to hum ek random key generate kar dete
# hain (predictable hardcoded string rakhna security risk hai) - lekin is
# soorat mein har restart par purane sessions/cookies invalid ho jayenge,
# isliye SECRET_KEY zaroor set karein.
_secret_key = os.environ.get("SECRET_KEY")
if not _secret_key:
    _secret_key = _secrets.token_hex(32)
    print("[security] WARNING: SECRET_KEY env var set nahi hai - random key "
          "generate ki gayi hai. Isay Railway Variables mein set karein "
          "warna restart hone par sab log out ho jayenge.")
app.secret_key = _secret_key

# Session cookie settings explicitly set karna zaroori hai taake Google/X
# OAuth redirect flow ke dauran cookie sahi se preserve ho (Railway ke
# proxy environment mein implicit defaults kabhi kabhi sahi kaam nahi
# karte, jisse "state not equal" jaisi CSRF mismatch error aati hai).
app.config.update(
    # The browser only keeps a "Secure" cookie over https, so for local testing on http://localhost
    # run with FLASK_DEBUG=1 (login then works there). On Railway it is always on.
    SESSION_COOKIE_SECURE=os.environ.get("FLASK_DEBUG", "0") != "1",
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    # Session persistence fix: without this, Flask issues a browser-session
    # cookie that dies the moment the browser/tab is closed, forcing a
    # fresh login every time. Combined with `session.permanent = True` (set
    # at login, in auth.py/oauth.py), the cookie now carries a real
    # Max-Age/Expires so the user stays logged in across browser restarts
    # for up to 30 days, or until they explicitly log out.
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
)
# CORS ko sirf apni asal domain tak mehdood karte hain - warna koi bhi
# doosri website aapke API/cookies tak access kar sakti thi (security risk).
# Agar aap koi aur domain (misal custom domain) use karein, to
# ALLOWED_ORIGIN environment variable set kar dein.
_rw_domain = (os.environ.get("RAILWAY_PUBLIC_DOMAIN") or "").strip()
_allowed_origin = (os.environ.get("ALLOWED_ORIGIN") or os.environ.get("SITE_URL")
                   or (f"https://{_rw_domain}" if _rw_domain else "https://signalx-app-production.up.railway.app")).rstrip("/")
CORS(app, supports_credentials=True, origins=[_allowed_origin, "http://localhost:5000", "http://127.0.0.1:5000"])

from auth import auth_bp
app.register_blueprint(auth_bp)

# Brute-force/spam se bachne ke liye rate limiting: login/register par
# thori si limit lagate hain (per IP address).
limiter = Limiter(get_remote_address, app=app, storage_uri="memory://")
limiter.limit("10 per minute")(auth_bp)


def _rate_key():
    """Rate-limit key for the data endpoints: the logged-in member (so several people behind one office or
    phone network do not share a limit), otherwise the visitor's address."""
    uid = session.get("user_id")
    return f"u{uid}" if uid else get_remote_address()


# Nothing on this site uploads more than a 3 MB image (admin news), so bigger request bodies are refused.
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024


@app.after_request
def _security_headers(resp):
    """Standard browser protections on every response. (No script-src rule on purpose: the pages use inline
    scripts, which such a rule would break.)"""
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "SAMEORIGIN")
    h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    h.setdefault("Content-Security-Policy", "frame-ancestors 'self'; base-uri 'self'; object-src 'none'; form-action 'self'")
    if request.is_secure:
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    return resp

# ---------------------------------------------------------------------------
# Speed
#   * gzip: a page or script is 100-175 KB of text; compressed it is about a quarter of that.
#   * static files get a content hash in their URL (url_for adds ?v=...), so the browser can keep
#     them for a year and a changed file is fetched again at once.
#   * _shared(): everybody asking for the same exchange data / analysis within a few seconds
#     gets one shared answer instead of each user (and each 3-5 second poll) calling the exchange.
# ---------------------------------------------------------------------------
from werkzeug.security import safe_join

_GZIP_TYPES = ("text/html", "text/css", "text/plain", "text/xml", "application/json", "application/javascript",
               "text/javascript", "application/xml", "application/manifest+json", "image/svg+xml")
_GZIP_STATIC = {}       # (path, etag) -> compressed bytes (static files only, kept small)
_STATIC_HASH = {}       # file name -> (modified time, short content hash)


def _static_hash(filename):
    """Short content hash of a file in /static (changes whenever the file changes)."""
    path = safe_join(app.static_folder or "", filename or "")
    if not path:
        return None
    try:
        mtime = os.path.getmtime(path)
        hit = _STATIC_HASH.get(filename)
        if hit and hit[0] == mtime:
            return hit[1]
        with open(path, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()[:10]
    except OSError:
        return None
    _STATIC_HASH[filename] = (mtime, digest)
    return digest


@app.url_defaults
def _version_static_urls(endpoint, values):
    if endpoint == "static" and "v" not in values:
        v = _static_hash(values.get("filename"))
        if v:
            values["v"] = v


@app.after_request
def _cache_static(resp):
    """A static file requested with its current content hash never changes under that URL: keep it a year."""
    if request.endpoint == "static" and resp.status_code in (200, 304):
        v = request.args.get("v", "")
        if v and v == _static_hash((request.view_args or {}).get("filename")):
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


@app.after_request
def _gzip_response(resp):
    """Compress text responses for browsers that accept gzip. Live streams (the assistant's answer),
    images and partial downloads are left alone."""
    try:
        if (resp.status_code != 200 or resp.headers.get("Content-Encoding")
                or "gzip" not in request.headers.get("Accept-Encoding", "").lower()):
            return resp
        if (resp.mimetype or "").lower() not in _GZIP_TYPES:
            return resp
        resp.headers.add("Vary", "Accept-Encoding")
        is_static = request.endpoint == "static"
        if resp.direct_passthrough:
            if not is_static:
                return resp
            resp.direct_passthrough = False     # a static file: read it whole so it can be compressed
        elif resp.is_streamed:
            return resp
        data = resp.get_data()
        if len(data) < 600:
            return resp
        etag = resp.headers.get("ETag")
        key = (request.path, etag) if (is_static and etag) else None
        packed = _GZIP_STATIC.get(key) if key else None
        if packed is None:
            packed = gzip.compress(data, compresslevel=9 if key else 5, mtime=0)
            if key:
                if len(_GZIP_STATIC) > 60:
                    _GZIP_STATIC.clear()
                _GZIP_STATIC[key] = packed
        resp.set_data(packed)
        resp.headers["Content-Encoding"] = "gzip"
        if etag and not etag.startswith("W/"):
            resp.headers["ETag"] = "W/" + etag     # the compressed copy is not byte-identical to the file
    except Exception as e:                          # never break a page because of compression
        print(f"[gzip] skipped: {type(e).__name__}: {e}")
    return resp


_FLIGHTS = {}
_FLIGHTS_GUARD = threading.Lock()
_SHARED = {}


def _flight_lock(key):
    """One lock per piece of work: when 20 users ask for the same thing at the same moment, one of them does
    the work and the other 19 wait for that answer instead of repeating it."""
    with _FLIGHTS_GUARD:
        if len(_FLIGHTS) > 400:
            _FLIGHTS.clear()
        return _FLIGHTS.setdefault(key, threading.Lock())


def _shared(key, ttl, produce, stale_ok=0):
    """produce()'s result, shared by all users for `ttl` seconds. If produce() fails and the previous result
    is at most `stale_ok` seconds older than that, the previous result is returned instead of an error."""
    hit = _SHARED.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    with _flight_lock(key):
        hit = _SHARED.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            value = produce()
        except Exception:
            if hit and time.time() - hit[0] < ttl + stale_ok:
                return hit[1]
            raise
        _SHARED[key] = (time.time(), value)
        if len(_SHARED) > 300:
            for k, _v in sorted(_SHARED.items(), key=lambda kv: kv[1][0])[:100]:
                _SHARED.pop(k, None)
        return value


from oauth import oauth_bp, init_oauth
init_oauth(app)
app.register_blueprint(oauth_bp)

from trades import trades_bp
app.register_blueprint(trades_bp)

# Phase 1 upgrade: Watchlist + Alerts/Notification Center. Both reuse the
# existing session-based login (session["user_id"]) and MySQL connection
# helper - no new auth system, no new DB engine.
from watchlist import watchlist_bp
app.register_blueprint(watchlist_bp)

from alerts import alerts_bp
app.register_blueprint(alerts_bp)

from chart_drawings import chart_drawings_bp
app.register_blueprint(chart_drawings_bp)

# App start hote hi 'users' table khud ba khud ban jaye (agar pehle se
# maujood nahi hai). Agar DB abhi connect nahi ho pa raha (misal, MySQL
# service abhi tak deploy nahi hui) to sirf warning print hoti hai -
# app crash nahi hota, aur agli request par phir try hoga.
try:
    from db import init_db
    init_db()
except Exception as _db_init_err:
    print(f"[db] WARNING: users table startup par nahi ban saki: {_db_init_err}")

# Login safety (auth.py): session versions, so a password reset logs out other devices, and a one-time
# clean-up of passwords the old sign-up form could add to Google accounts.
import auth as _auth
_auth.init_auth()


@app.before_request
def _end_stale_sessions():
    """Logs this browser out if the account's password was reset after it logged in (checked once a minute)."""
    uid = session.get("user_id")
    if uid and not _auth.session_still_valid(uid, session.get("sv", 0)):
        session.clear()

exchange = ccxt.okx()

# In-memory cache for the "Possible Spoofing" heuristic (Ch.21). Keyed by
# symbol, holds the last order-book snapshot so the NEXT /liquidity request
# can compare against it and see which large resting orders vanished.
# NOTE: this is per-process memory - fine for a single Railway dyno, but
# resets on restart and won't be shared across multiple workers/instances.
_OB_SNAPSHOT_CACHE = {}

# Phase 1 upgrade (watchlist.py / alerts.py): lightweight in-memory cache of
# the LAST /signal result per symbol, so the watchlist row + "new signal"
# alerts can show a direction/confidence without re-running the full
# (expensive) 27-concept engine on every poll. Populated only when a user
# actually requests /signal for that symbol (RUN ANALYSIS, or an alert
# check that needs it) - never force-computed in the background, per the
# performance rules (no excessive polling / no duplicate heavy work).
# NOTE: same per-process-memory caveat as _OB_SNAPSHOT_CACHE above.
_SIGNAL_CACHE = {}
_SIGNAL_CACHE_TTL_SEC = 90


def _cache_signal_result(symbol, result):
    _SIGNAL_CACHE[symbol] = {"result": result, "ts": time.time()}


def get_cached_signal(symbol, max_age_sec=None):
    """Last cached /signal result for `symbol`, or None if missing/stale.
    Used by watchlist.py + alerts.py so they never trigger a fresh heavy
    computation themselves."""
    entry = _SIGNAL_CACHE.get(symbol)
    if not entry:
        return None
    max_age = max_age_sec if max_age_sec is not None else _SIGNAL_CACHE_TTL_SEC
    if time.time() - entry["ts"] > max_age:
        return None
    return entry["result"]

# NOTE: exchange OKX hai. Neeche wali AVAILABLE_COINS list frontend (design.html)
# ke coin-select dropdown se match karti hai. Agar koi coin OKX par USDT pair
# ke sath list nahi hai to /signal us coin ke liye error return karega
# (fetch_ohlcv exception -> already try/except mein handled hai neeche).
# LEO (UNUS SED LEO) is list mein NAHI hai kyunke wo Bitfinex ka apna token
# hai aur OKX par generally available nahi hota - iski jagah DOT (Polkadot)
# rakha gaya hai.
import markets as _markets
AVAILABLE_COINS = list(_markets.CRYPTO_COINS)   # edit the list in markets.py

# Forex pairs and metals (gold, silver, majors, crosses and common
# exotics), used by the new Forex tab in the coin/pair picker
# (templates/design.html + static/script.js). NOTE: this list only
# powers *selection* right now - the actual signal engine below
# (get_candles / generate_signal / order-book stuff) talks to OKX via
# ccxt, which is a crypto exchange and does not carry forex pairs. See
# _is_forex_pair() and its use in /signal, /candles and /liquidity for
# the friendly "coming soon" guard that keeps a Forex selection from
# hitting the crypto-only exchange and blowing up with a raw ccxt error.
FOREX_PAIRS = list(_markets.FOREX_PAIRS)   # edit the list in markets.py


def _is_forex_pair(symbol):
    """True agar symbol FOREX_PAIRS mein hai (case-insensitive)."""
    return (symbol or "").upper() in FOREX_PAIRS


def _forex_yf_symbol(pair):
    """'EUR/USD' -> 'EURUSD=X' (Yahoo Finance ka forex ticker format)."""
    base, quote = pair.upper().split("/")
    return f"{base}{quote}=X"


# timeframe -> (yfinance interval, yfinance lookback period). yfinance
# supports these intervals directly; anything else (3m, 2h, 6h, 12h) is
# built below by resampling a smaller supported interval with pandas.
FOREX_YF_DIRECT = {
    "1m": ("1m", "7d"), "5m": ("5m", "60d"), "15m": ("15m", "60d"),
    "30m": ("30m", "60d"), "1h": ("60m", "730d"), "4h": ("60m", "730d"),
    "1d": ("1d", "10y"), "1w": ("1wk", "10y"), "1M": ("1mo", "max"),
    "3M": ("3mo", "max"),
}
# timeframe not directly supported by yfinance -> (base interval to
# fetch, pandas resample rule to build the target timeframe from it).
FOREX_RESAMPLE = {
    "3m": ("1m", "3min"), "2h": ("60m", "2h"),
    "6h": ("60m", "6h"), "12h": ("60m", "12h"),
}


def get_forex_candles(symbol, timeframe="1h", limit=200, since=None):
    """Forex / gold OHLC candles. forex_data.py uses Twelve Data when
    TWELVEDATA_API_KEY is set (reliable from servers) and Yahoo Finance
    otherwise, with caching so many users on one chart cost one request.
    No order book / funding exists for forex, so only price-based features
    work for these pairs."""
    import forex_data
    df = forex_data.get_candles(symbol, timeframe=timeframe, limit=limit, since=since)
    if df.empty:
        raise ValueError(f"No forex data available for {symbol} ({timeframe})")
    return df


def _clean_order_book(ob):
    """OKX (via ccxt) kabhi kabhi har bid/ask level mein 2 se zyada values
    bhejta hai (e.g. [price, amount, extra_field]). Neeche code mein
    `for price, vol in bids` jaisi unpacking sirf exactly 2 values
    expect karti hai, isliye poore book ko yahan strictly [price, amount]
    tak trim kar dete hain taake koi bhi downstream function crash na ho."""
    def clean_side(levels):
        cleaned = []
        for lvl in levels or []:
            if len(lvl) >= 2:
                cleaned.append([float(lvl[0]), float(lvl[1])])
        return cleaned

    return {
        "bids": clean_side(ob.get("bids")),
        "asks": clean_side(ob.get("asks")),
    }


# seconds per candle, used to work out a `since` timestamp when the
# frontend asks for older history ("before" a given time) so infinite
# scroll-back can page further into the past instead of hitting a wall.
TIMEFRAME_SECONDS = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600, "12h": 43200,
    "1d": 86400, "1w": 604800, "1M": 2592000, "3M": 7776000,
}


def get_candles(symbol="BTC/USDT", timeframe="1h", limit=200, since=None):
    """Exchange se OHLCV candles fetch karta hai. `since` (ms epoch) diya
    jaye to us waqt se aage ki candles milti hain -- older-history
    pagination isi se ban'ti hai.
    Forex pairs (FOREX_PAIRS) OKX par nahi milte, wo Yahoo Finance
    (get_forex_candles) se aate hain - dono same-shaped df return
    karte hain isliye har caller (get_candles ke baad) ko farq nahi
    padta symbol crypto tha ya forex."""
    if _is_forex_pair(symbol):
        return get_forex_candles(symbol, timeframe=timeframe, limit=limit, since=since)
    ohlcv = exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit, since=since)
    df = pd.DataFrame(ohlcv, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
    return df


def get_live_price(asset):
    """Current price - crypto ke liye OKX ticker, forex ke liye Yahoo
    Finance (yfinance) ka last close. trades.py (Active Trade Tracking)
    isay reuse karta hai taake forex trades bhi track ho sakein - pehle
    ye seedha ccxt exchange.fetch_ticker() use karta tha jo forex symbols
    (jaise 'EUR/USD') par fail ho jata tha kyunke OKX crypto-only hai."""
    if _is_forex_pair(asset):
        df = get_forex_candles(asset, timeframe="1m", limit=1)
        return float(df["close"].iloc[-1])
    ticker = exchange.fetch_ticker(asset)
    return float(ticker["last"])


# ============================================================
# 1. HAWKES PROCESS APPROXIMATION  (PURANA - UNCHANGED)
# ============================================================
def hawkes_pressure(df, alpha=0.6, beta=0.4, lookback=40):
    returns = df["close"].pct_change().dropna().tail(lookback).reset_index(drop=True)
    move_threshold = returns.abs().quantile(0.70)

    buy_event_times = []
    sell_event_times = []
    for t, r in enumerate(returns):
        if r > move_threshold:
            buy_event_times.append(t)
        elif r < -move_threshold:
            sell_event_times.append(t)

    now = len(returns) - 1
    mu = 0.1

    def intensity(event_times):
        total = mu
        for ti in event_times:
            total += alpha * np.exp(-beta * (now - ti))
        return total

    buy_intensity = intensity(buy_event_times)
    sell_intensity = intensity(sell_event_times)
    max_possible = mu + alpha * len(returns)
    buying_pressure = min(10, round((buy_intensity / max_possible) * 10, 1))
    selling_pressure = min(10, round((sell_intensity / max_possible) * 10, 1))
    return buying_pressure, selling_pressure


# ============================================================
# 2. BAYESIAN CLASSIFIER (Naive Bayes)  (PURANA - UNCHANGED)
# ============================================================
def bayesian_bullish_bearish(df):
    data = df.copy()
    data["rsi_bucket"] = pd.cut(data["rsi"], bins=[0, 35, 65, 100], labels=["low", "mid", "high"])
    data["macd_state"] = np.where(data["macd"] > data["macd_signal"], "bullish", "bearish")
    # The newest candle has no "next candle" yet: its outcome is unknown (NaN), not "down".
    nxt = data["close"].shift(-1)
    data["next_up"] = np.where(nxt.isna(), np.nan, (nxt > data["close"]).astype(float))

    current = data.iloc[-1]
    current_bucket = current["rsi_bucket"]
    current_macd_state = current["macd_state"]

    matching_rows = data[
        (data["rsi_bucket"] == current_bucket) &
        (data["macd_state"] == current_macd_state)
    ].dropna(subset=["next_up"])

    if len(matching_rows) >= 5:
        bullish_prob = matching_rows["next_up"].mean()
    else:
        bullish_prob = data["next_up"].dropna().mean()

    bullish_pct = round(float(bullish_prob) * 100, 1)
    bearish_pct = round(100 - bullish_pct, 1)
    return bullish_pct, bearish_pct


# ============================================================
# 3. QUANTILE VOLATILITY  (PURANA - UNCHANGED)
# ============================================================
def quantile_volatility(df, current_price, direction):
    returns = df["close"].pct_change().dropna()
    extreme_move = returns.abs().quantile(0.95)
    typical_move = returns.abs().quantile(0.50)

    if direction == "LONG":
        stop_loss = current_price * (1 - extreme_move)
        take_profit = current_price * (1 + extreme_move * 1.5)
    elif direction == "SHORT":
        stop_loss = current_price * (1 + extreme_move)
        take_profit = current_price * (1 - extreme_move * 1.5)
    else:
        stop_loss, take_profit = None, None

    return {
        "expected_volatility_pct": round(float(typical_move) * 100, 2),
        "extreme_volatility_95_pct": round(float(extreme_move) * 100, 2),
        "stop_loss": signal_engine.price_round(float(stop_loss)) if stop_loss else None,
        "take_profit": signal_engine.price_round(float(take_profit)) if take_profit else None,
    }


# ============================================================
# 4. CONFORMAL PREDICTION  (PURANA - UNCHANGED)
# *** FINAL VERDICT + CONFIDENCE ka asal source yahi hai ***
# ============================================================
def conformal_confidence(bullish_pct, buying_pressure, selling_pressure):
    bayesian_says_long = bullish_pct > 50
    hawkes_says_long = buying_pressure > selling_pressure

    votes_long = sum([bayesian_says_long, hawkes_says_long])
    votes_short = 2 - votes_long
    agreement = max(votes_long, votes_short) / 2
    bayesian_strength = abs(bullish_pct - 50) / 50

    confidence = (agreement * 0.6) + (bayesian_strength * 0.4)
    confidence = min(max(confidence, 0), 1)
    decision = "SKIP" if confidence < 0.55 else "TRADE"

    return round(confidence * 100, 1), decision


# ============================================================
# 5. FRACTIONAL KELLY  (PURANA - UNCHANGED)
# ============================================================
def fractional_kelly(win_prob, reward_risk_ratio=1.5, k=0.5):
    b = reward_risk_ratio
    p = win_prob
    q = 1 - p
    f_star = (b * p - q) / b
    f_star = max(f_star, 0)
    fractional = f_star * k
    fractional = min(fractional, 0.05)
    return round(fractional * 100, 2)


# ============================================================
# "ACCURACY SCORE" (Ch.01-19 agreement with the verdict)
# ------------------------------------------------------------
# NOTE: verdict/confidence khud AB BHI sirf 5 concepts (Hawkes +
# Bayesian, Conformal Prediction) se bante hain - ye function usay
# CHANGE nahi karta. Ye sirf ek ALAG display metric hai: baaqi
# concepts (Ch.06-19) ko unke apne output se ek directional "vote"
# (LONG / SHORT / NEUTRAL) diya jata hai, aur phir count kiya jata
# hai ke un 19 mein se kitne is verdict ki taraf ishara kar rahe
# hain. Kai concepts (volatility, kelly sizing, VPIN toxicity,
# entropy, RL agent, hurst memory) apni fitrat mein directional
# nahi hain - unhein hamesha NEUTRAL rakha gaya hai (denominator
# mein shamil hain, lekin kabhi "agree" nahi karte) taake number
# ghalat tareeqe se inflate na ho.
# ============================================================
def _concept_votes(*, buying_pressure, selling_pressure, bullish_pct, bearish_pct,
                    ofi_data, regime_data, jump_data, meta_data, divergence_data,
                    depth_data, vwap_data, wavelet_data, cusum_data, sweep_data,
                    magnet_target_data=None, spoofing_data=None, strength_data=None,
                    trap_squeeze_data=None, target_zones_data=None, funding_data=None,
                    cvd_data=None, crash_risk_data=None):
    votes = []

    def add(ch, name, direction):
        votes.append({"ch": ch, "name": name, "direction": direction})

    # 1. Hawkes Process
    if buying_pressure > selling_pressure:
        add(1, "Hawkes Process", "LONG")
    elif selling_pressure > buying_pressure:
        add(1, "Hawkes Process", "SHORT")
    else:
        add(1, "Hawkes Process", "NEUTRAL")

    # 2. Bayesian Classifier
    if bullish_pct > bearish_pct:
        add(2, "Bayesian Classifier", "LONG")
    elif bearish_pct > bullish_pct:
        add(2, "Bayesian Classifier", "SHORT")
    else:
        add(2, "Bayesian Classifier", "NEUTRAL")

    # 3-5. Not directional signals of their own (volatility sizing, the
    # verdict engine itself, risk sizing) - always neutral.
    add(3, "Quantile Volatility", "NEUTRAL")
    add(4, "Conformal Prediction", "NEUTRAL")
    add(5, "Fractional Kelly", "NEUTRAL")

    # 6. Order Flow Imbalance
    ofi_score = ofi_data.get("ofi_score")
    if ofi_score is None:
        add(6, "Order Flow Imbalance", "NEUTRAL")
    else:
        add(6, "Order Flow Imbalance", "LONG" if ofi_score > 0 else ("SHORT" if ofi_score < 0 else "NEUTRAL"))

    # 7. VPIN - measures toxicity/magnitude only, no direction of its own.
    add(7, "VPIN Toxic Flow", "NEUTRAL")

    # 8. HMM Regime - only has a directional read while actually Trending.
    if regime_data.get("regime") == "Trending" and regime_data.get("state_mean_return_pct") is not None:
        add(8, "HMM Regime", "LONG" if regime_data["state_mean_return_pct"] > 0 else "SHORT")
    else:
        add(8, "HMM Regime", "NEUTRAL")

    # 9. Jump Diffusion - only votes when an actual jump was detected.
    if jump_data.get("jump_detected") and jump_data.get("jump_direction"):
        add(9, "Jump Diffusion", "LONG" if jump_data["jump_direction"] == "UP" else "SHORT")
    else:
        add(9, "Jump Diffusion", "NEUTRAL")

    # 10. Meta-Labeling (win probability vs coin-flip)
    win_p = meta_data.get("meta_win_probability")
    if win_p is None:
        add(10, "Meta-Labeling", "NEUTRAL")
    else:
        add(10, "Meta-Labeling", "LONG" if win_p > 50 else ("SHORT" if win_p < 50 else "NEUTRAL"))

    # 11. Cross-Asset Divergence
    interp = divergence_data.get("interpretation")
    if interp == "ASSET_OUTPERFORMING_BENCHMARK":
        add(11, "Cross-Asset Divergence", "LONG")
    elif interp == "ASSET_UNDERPERFORMING_BENCHMARK":
        add(11, "Cross-Asset Divergence", "SHORT")
    else:
        add(11, "Cross-Asset Divergence", "NEUTRAL")

    # 12. Multi-Timeframe Entropy - measures randomness, not direction.
    add(12, "Multi-Timeframe Entropy", "NEUTRAL")

    # 13. Order Book Depth Profile (wall bias)
    wall = depth_data.get("wall_bias")
    if wall == "BID_WALL_HEAVIER":
        add(13, "Order Book Depth", "LONG")
    elif wall == "ASK_WALL_HEAVIER":
        add(13, "Order Book Depth", "SHORT")
    else:
        add(13, "Order Book Depth", "NEUTRAL")

    # 14. VWAP Deviation - extreme deviation implies mean-reversion the
    # OPPOSITE way (price far above VWAP -> reversion down, and vice versa).
    z = vwap_data.get("vwap_deviation_z")
    if z is not None and z > 2:
        add(14, "VWAP Deviation", "SHORT")
    elif z is not None and z < -2:
        add(14, "VWAP Deviation", "LONG")
    else:
        add(14, "VWAP Deviation", "NEUTRAL")

    # 15. RL Risk Agent - sizes risk, doesn't call direction.
    add(15, "RL Risk Agent", "NEUTRAL")

    # 16. Hurst Exponent - describes memory/regime, not direction.
    add(16, "Hurst Exponent", "NEUTRAL")

    # 17. Wavelet Trend
    wdir = wavelet_data.get("wavelet_trend_direction")
    if wdir == "UP":
        add(17, "Wavelet Trend", "LONG")
    elif wdir == "DOWN":
        add(17, "Wavelet Trend", "SHORT")
    else:
        add(17, "Wavelet Trend", "NEUTRAL")

    # 18. CUSUM Structural Break - direction of whichever side broke.
    if cusum_data.get("structural_break"):
        cusum_pos = cusum_data.get("cusum_pos") or 0
        cusum_neg = cusum_data.get("cusum_neg") or 0
        add(18, "Structural Break", "LONG" if cusum_pos > abs(cusum_neg) else "SHORT")
    else:
        add(18, "Structural Break", "NEUTRAL")

    # 19. Liquidity Sweep
    sdir = sweep_data.get("sweep_direction")
    if sdir == "SWEPT_LOW_REVERSED_UP":
        add(19, "Liquidity Sweep", "LONG")
    elif sdir == "SWEPT_HIGH_REVERSED_DOWN":
        add(19, "Liquidity Sweep", "SHORT")
    else:
        add(19, "Liquidity Sweep", "NEUTRAL")

    # --- Liquidity Scanner concepts (v8, Ch.20-27) ---

    # 20. Liquidity Magnet & Likely Target - "Resistance Sweep" means the
    # highest-scored pull is above price (bullish continuation target),
    # "Support Sweep" means it's below (bearish continuation target).
    magnet_target_data = magnet_target_data or {}
    target_type = (magnet_target_data.get("likely_target") or {}).get("type")
    if target_type == "Resistance Sweep":
        add(20, "Liquidity Magnet & Target", "LONG")
    elif target_type == "Support Sweep":
        add(20, "Liquidity Magnet & Target", "SHORT")
    else:
        add(20, "Liquidity Magnet & Target", "NEUTRAL")

    # 21. Possible Spoofing - anomaly flag only, has no directional
    # opinion of its own (a vanished bid and a vanished ask look the same).
    add(21, "Possible Spoofing", "NEUTRAL")

    # 22. Market Strength Score - already outputs an explicit bias.
    strength_data = strength_data or {}
    strength_bias = strength_data.get("bias")
    if strength_bias == "BUY":
        add(22, "Market Strength", "LONG")
    elif strength_bias == "SELL":
        add(22, "Market Strength", "SHORT")
    else:
        add(22, "Market Strength", "NEUTRAL")

    # 23. Trap & Squeeze Risk - bear-trap/short-squeeze readings lean
    # bullish (trapped shorts / squeezed shorts push price up), bull-trap/
    # long-squeeze readings lean bearish.
    trap_squeeze_data = trap_squeeze_data or {}
    bullish_pressure_ts = (trap_squeeze_data.get("bear_trap", 0) or 0) + (trap_squeeze_data.get("short_squeeze", 0) or 0)
    bearish_pressure_ts = (trap_squeeze_data.get("bull_trap", 0) or 0) + (trap_squeeze_data.get("long_squeeze", 0) or 0)
    if bullish_pressure_ts - bearish_pressure_ts >= 20:
        add(23, "Trap & Squeeze Risk", "LONG")
    elif bearish_pressure_ts - bullish_pressure_ts >= 20:
        add(23, "Trap & Squeeze Risk", "SHORT")
    else:
        add(23, "Trap & Squeeze Risk", "NEUTRAL")

    # 24. Liquidity Target Zones - the single largest resting wall: a
    # BUY_WALL (support) below price leans bullish, a SELL_WALL
    # (resistance) above price leans bearish.
    target_zones_data = target_zones_data or []
    top_zone_side = target_zones_data[0]["side"] if target_zones_data else None
    if top_zone_side == "BUY_WALL":
        add(24, "Liquidity Target Zones", "LONG")
    elif top_zone_side == "SELL_WALL":
        add(24, "Liquidity Target Zones", "SHORT")
    else:
        add(24, "Liquidity Target Zones", "NEUTRAL")

    # 25. Funding Rate + Open Interest - negative funding (shorts paying
    # longs) is a classic contrarian-bullish tell; richly positive
    # funding (crowded longs) is a contrarian-bearish tell.
    funding_data = funding_data or {}
    fr = funding_data.get("funding_rate_pct")
    if funding_data.get("available") and fr is not None:
        if fr < 0:
            add(25, "Funding Rate + OI", "LONG")
        elif fr > 0.05:
            add(25, "Funding Rate + OI", "SHORT")
        else:
            add(25, "Funding Rate + OI", "NEUTRAL")
    else:
        add(25, "Funding Rate + OI", "NEUTRAL")

    # 26. CVD (Cumulative Volume Delta)
    cvd_data = cvd_data or {}
    cvd_trend = cvd_data.get("trend")
    if cvd_trend == "RISING":
        add(26, "CVD Volume Delta", "LONG")
    elif cvd_trend == "FALLING":
        add(26, "CVD Volume Delta", "SHORT")
    else:
        add(26, "CVD Volume Delta", "NEUTRAL")

    # 27. Market Crash Risk - a one-sided (downside-only) stress
    # checklist: an elevated reading is a real bearish tell, but a low
    # reading only means "no elevated downside risk right now", not a
    # bullish vote, so it stays NEUTRAL rather than counting as LONG.
    crash_risk_data = crash_risk_data or {}
    if crash_risk_data.get("label") == "ELEVATED":
        add(27, "Market Crash Risk", "SHORT")
    else:
        add(27, "Market Crash Risk", "NEUTRAL")

    return votes


def concept_accuracy_score(final_verdict, **concept_kwargs):
    votes = _concept_votes(**concept_kwargs)

    # Only concepts that actually cast a directional (LONG/SHORT) vote this
    # time count toward the score. NEUTRAL / non-directional concepts
    # (Quantile Volatility, VPIN, Hurst, Possible Spoofing, etc.) never
    # have an opinion one way or the other, so they shouldn't water down
    # the score as either agreeing or disagreeing - they're just excluded.
    directional_votes = [v for v in votes if v["direction"] in ("LONG", "SHORT")]
    total = len(directional_votes)  # varies signal to signal, out of up to 27

    if final_verdict not in ("LONG", "SHORT") or total == 0:
        # WAIT has no direction to measure agreement against, or nobody
        # is currently signaling a direction at all.
        for v in votes:
            v["agrees"] = False
        return {
            "concept_accuracy_pct": None,
            "concept_agree_count": 0,
            "concept_total": total,
            "concept_votes": votes,
        }

    agree_count = 0
    for v in votes:
        v["agrees"] = v["direction"] == final_verdict
        if v["agrees"]:
            agree_count += 1

    return {
        "concept_accuracy_pct": round((agree_count / total) * 100, 1),
        "concept_agree_count": agree_count,
        "concept_total": total,
        "concept_votes": votes,
    }


# ============================================================
# 6. ORDER FLOW IMBALANCE (OFI)  (v4 - UNCHANGED)
# ============================================================
def order_flow_imbalance(symbol="BTC/USDT", snapshot_gap_sec=1.0):
    ob1 = _clean_order_book(exchange.fetch_order_book(symbol, limit=5))
    time.sleep(snapshot_gap_sec)
    ob2 = _clean_order_book(exchange.fetch_order_book(symbol, limit=5))

    bid1_price, bid1_size = ob1["bids"][0]
    ask1_price, ask1_size = ob1["asks"][0]
    bid2_price, bid2_size = ob2["bids"][0]
    ask2_price, ask2_size = ob2["asks"][0]

    bid_flow = bid2_size if bid2_price >= bid1_price else -bid1_size
    ask_flow = ask2_size if ask2_price <= ask1_price else -ask1_size
    ofi_raw = bid_flow - ask_flow

    scale = max(abs(bid1_size), abs(ask1_size), 1e-9)
    ofi_score = round(float(np.clip((ofi_raw / scale) * 5, -10, 10)), 2)

    return {"ofi_score": ofi_score, "ofi_raw": round(float(ofi_raw), 4)}


# ============================================================
# 7. VPIN - TOXIC FLOW DETECTION  (v4 - UNCHANGED)
# ============================================================
def vpin_toxicity(symbol="BTC/USDT", trade_limit=500, n_buckets=20, trades=None):
    if trades is None:
        trades = exchange.fetch_trades(symbol, limit=trade_limit)
    if not trades:
        return {"vpin_score": None, "toxicity": "NO_DATA"}

    df = pd.DataFrame(trades)
    if "side" not in df.columns or "amount" not in df.columns:
        return {"vpin_score": None, "toxicity": "NO_DATA"}

    df = df.dropna(subset=["side", "amount"])
    total_volume = df["amount"].sum()
    if total_volume <= 0:
        return {"vpin_score": None, "toxicity": "NO_DATA"}

    bucket_size = total_volume / n_buckets
    df["cum_vol"] = df["amount"].cumsum()
    df["bucket"] = (df["cum_vol"] // bucket_size).astype(int)

    imbalances = []
    for _, group in df.groupby("bucket"):
        buy_vol = group.loc[group["side"] == "buy", "amount"].sum()
        sell_vol = group.loc[group["side"] == "sell", "amount"].sum()
        bucket_total = buy_vol + sell_vol
        if bucket_total > 0:
            imbalances.append(abs(buy_vol - sell_vol) / bucket_total)

    if not imbalances:
        return {"vpin_score": None, "toxicity": "NO_DATA"}

    vpin_score = round(float(np.mean(imbalances)), 3)
    if vpin_score > 0.6:
        toxicity = "HIGH_TOXICITY"
    elif vpin_score > 0.35:
        toxicity = "MODERATE_TOXICITY"
    else:
        toxicity = "LOW_TOXICITY"

    return {"vpin_score": vpin_score, "toxicity": toxicity}


# ============================================================
# 8. HMM REGIME DETECTION  (v4 - UNCHANGED)
# ============================================================
def hmm_regime(df, n_states=2):
    returns = df["close"].pct_change().dropna()
    volatility = returns.rolling(5).std()

    features = pd.concat([returns, volatility], axis=1)
    features.columns = ["returns", "volatility"]
    features = features.dropna()

    if len(features) < 30:
        return {"regime": "INSUFFICIENT_DATA", "state": None}

    X = features.values
    model = GaussianHMM(n_components=n_states, covariance_type="diag", n_iter=100, random_state=42)
    model.fit(X)
    hidden_states = model.predict(X)

    current_state = int(hidden_states[-1])
    state_mean_returns = model.means_[:, 0]
    trending_state = int(np.argmax(np.abs(state_mean_returns)))
    regime = "Trending" if current_state == trending_state else "Ranging"

    return {
        "regime": regime,
        "state": current_state,
        "state_mean_return_pct": round(float(state_mean_returns[current_state]) * 100, 3),
    }


# ============================================================
# 9. JUMP DIFFUSION / HAWKES-JUMP DETECTOR  (v4 - UNCHANGED)
# ============================================================
def jump_diffusion_detector(df, lookback=100, jump_zscore=3.0):
    returns = df["close"].pct_change().dropna().tail(lookback)
    if len(returns) < 10:
        return {"jump_detected": False, "jump_zscore": None, "jump_direction": None}

    mean_r = returns.mean()
    std_r = returns.std()
    latest_return = returns.iloc[-1]
    z = float((latest_return - mean_r) / std_r) if std_r > 0 else 0.0

    is_jump = abs(z) > jump_zscore
    jump_direction = "UP" if latest_return > 0 else "DOWN"

    return {
        "jump_detected": bool(is_jump),
        "jump_zscore": round(z, 2),
        "jump_direction": jump_direction if is_jump else None,
    }


# ============================================================
# 10. META-LABELING (Secondary ML Classifier)  (v4 - UNCHANGED)
# ============================================================
def meta_label_filter(df, execute_threshold=0.55):
    data = df.copy()
    data["macd_diff"] = data["macd"] - data["macd_signal"]
    data["future_return"] = data["close"].shift(-3) / data["close"] - 1
    # The last 3 candles have no result yet (NaN): they must not be trained as "lost" trades.
    data["label"] = np.where(data["future_return"].isna(), np.nan, (data["future_return"] > 0).astype(float))
    data = data.dropna(subset=["rsi", "macd_diff", "label"])

    if len(data) < 30:
        return {"meta_win_probability": None, "meta_decision": "INSUFFICIENT_DATA"}

    feature_cols = ["rsi", "macd_diff"]
    X = data[feature_cols].values
    y = data["label"].astype(int).values

    current_row = df.dropna(subset=["rsi", "macd", "macd_signal"]).iloc[-1]
    current_features = np.array([[current_row["rsi"], current_row["macd"] - current_row["macd_signal"]]])

    model = RandomForestClassifier(n_estimators=150, max_depth=4, random_state=42)
    model.fit(X, y)
    win_prob = float(model.predict_proba(current_features)[0][1])
    decision = "EXECUTE" if win_prob >= execute_threshold else "SKIP"

    return {
        "meta_win_probability": round(win_prob * 100, 1),
        "meta_decision": decision,
        "meta_threshold_used_pct": round(execute_threshold * 100, 1),
    }


# ============================================================
# 11. CROSS-ASSET FLOW & INTERMARKET DIVERGENCE  <-- (v6)
# Formula: Divergence_t = Z-Score(P_asset,t) - Z-Score(P_benchmark,t)
#
# LIMITATION (honestly): Doc mein "Total Crypto Market Cap" ya "DXY"
# jaisa proper benchmark maanga gaya tha - ye ccxt/exchange REST se
# directly available nahi hota (ye ek index hai, tradable pair nahi).
# Simple proxy use kiya: agar primary asset BTC nahi to BTC benchmark,
# agar primary khud BTC hai to ETH benchmark. Asal market-wide index
# jitna comprehensive nahi hai.
# ============================================================
def cross_asset_divergence(df, symbol, lookback=50):
    if _is_forex_pair(symbol):
        # Forex benchmark: EUR/USD is the most liquid pair and a common
        # dollar-strength proxy; if the symbol IS EUR/USD, fall back to
        # GBP/USD instead so we're never comparing a pair to itself.
        benchmark_symbol = "GBP/USD" if symbol.upper() == "EUR/USD" else "EUR/USD"
    else:
        benchmark_symbol = "ETH/USDT" if symbol.upper().startswith("BTC") else "BTC/USDT"
    try:
        bench_df = get_candles(symbol=benchmark_symbol, timeframe="1h", limit=max(lookback + 10, 60))
    except Exception as e:
        return {"divergence_score": None, "benchmark": benchmark_symbol, "error": str(e)}

    asset_returns = df["close"].pct_change().dropna().tail(lookback)
    bench_returns = bench_df["close"].pct_change().dropna().tail(lookback)

    n = min(len(asset_returns), len(bench_returns))
    if n < 10:
        return {"divergence_score": None, "benchmark": benchmark_symbol}

    asset_returns = asset_returns.tail(n).reset_index(drop=True)
    bench_returns = bench_returns.tail(n).reset_index(drop=True)

    asset_z = (asset_returns.iloc[-1] - asset_returns.mean()) / (asset_returns.std() + 1e-9)
    bench_z = (bench_returns.iloc[-1] - bench_returns.mean()) / (bench_returns.std() + 1e-9)
    divergence = round(float(asset_z - bench_z), 3)

    if divergence > 1.0:
        interpretation = "ASSET_OUTPERFORMING_BENCHMARK"
    elif divergence < -1.0:
        interpretation = "ASSET_UNDERPERFORMING_BENCHMARK"
    else:
        interpretation = "IN_SYNC_WITH_BENCHMARK"

    return {"divergence_score": divergence, "benchmark": benchmark_symbol, "interpretation": interpretation}


# ============================================================
# 12. MULTI-TIMEFRAME PERMUTATION ENTROPY  <-- (v6)
# Formula: H(d) = - sum( P(pi) * log2(P(pi)) )
#
# LIMITATION (honestly): "Multi-Timeframe" naam hai lekin proper version
# alag timeframes (1h+4h+1d) alag se fetch kar ke combine karta - extra
# API calls + latency add karta. Yahan sirf ek hi timeframe par mukhtalif
# "order" (pattern length 3,4,5) try kar ke average liya - single-
# timeframe multi-order proxy hai.
# ============================================================
def _permutation_entropy(series, order=3, delay=1):
    n = len(series)
    counts = {}
    for i in range(n - (order - 1) * delay):
        window = series[i:i + order * delay:delay]
        pattern = tuple(np.argsort(window))
        counts[pattern] = counts.get(pattern, 0) + 1
    total = sum(counts.values())
    if total == 0:
        return None
    probs = np.array([c / total for c in counts.values()])
    pe = -np.sum(probs * np.log2(probs))
    max_entropy = np.log2(math.factorial(order))
    return pe / max_entropy if max_entropy > 0 else None


def multi_timeframe_entropy(df, orders=(3, 4, 5), lookback=100):
    returns = df["close"].pct_change().dropna().tail(lookback).values
    if len(returns) < 20:
        return {"entropy_avg": None, "regime": "INSUFFICIENT_DATA"}

    entropies = []
    for order in orders:
        try:
            pe = _permutation_entropy(returns, order=order)
            if pe is not None:
                entropies.append(pe)
        except Exception:
            continue

    if not entropies:
        return {"entropy_avg": None, "regime": "INSUFFICIENT_DATA"}

    avg_entropy = round(float(np.mean(entropies)), 3)
    if avg_entropy < 0.60:
        regime = "LOW_ENTROPY_TRENDING"
    elif avg_entropy > 0.85:
        regime = "HIGH_ENTROPY_CHOPPY"
    else:
        regime = "MODERATE_ENTROPY"

    return {"entropy_avg": avg_entropy, "regime": regime}


# ============================================================
# 13. ORDER BOOK DEPTH PROFILING (L2 SLOPE)  <-- (v6)
# Formula: DepthSlope_t = sum( w_i * (BidVol_i - AskVol_i) / Distance_i )
#
# LIMITATION (honestly): Doc mein "L2/L3" likha tha - individual order-
# level (L3) data retail-facing REST APIs se generally milta hi nahi.
# Yahan sirf L2 (aggregated price-level) depth use ho raha hai, "L3"
# sirf naam mein hai.
# ============================================================
def order_book_depth_profile(symbol="BTC/USDT", depth=10, order_book=None):
    try:
        ob = order_book if order_book is not None else exchange.fetch_order_book(symbol, limit=depth)
        ob = _clean_order_book(ob)
    except Exception as e:
        return {"depth_slope": None, "error": str(e)}

    bids = ob.get("bids", [])[:depth]
    asks = ob.get("asks", [])[:depth]
    if not bids or not asks:
        return {"depth_slope": None}

    mid_price = (bids[0][0] + asks[0][0]) / 2
    weighted_sum = 0.0

    for i, (price, vol) in enumerate(bids):
        distance = max(abs(mid_price - price), 1e-9)
        weighted_sum += (1.0 / (i + 1)) * (vol / distance)

    for i, (price, vol) in enumerate(asks):
        distance = max(abs(price - mid_price), 1e-9)
        weighted_sum -= (1.0 / (i + 1)) * (vol / distance)

    depth_slope = round(float(weighted_sum), 4)
    if depth_slope > 0:
        wall_bias = "BID_WALL_HEAVIER"
    elif depth_slope < 0:
        wall_bias = "ASK_WALL_HEAVIER"
    else:
        wall_bias = "BALANCED"

    return {"depth_slope": depth_slope, "wall_bias": wall_bias, "depth_levels_used": len(bids)}


# ============================================================
# 14. VOLUME-SYNCHRONIZED VWAP DEVIATION & TOXICITY  <-- (v6)
# Formula: VWAP_Dev_t = (P_t - VWAP_t) / (sigma_VWAP * sqrt(t))
#
# LIMITATION (honestly): "Volume-synchronized" ka matlab hota hai VWAP
# fixed VOLUME-bars par based ho, time-bars par nahi. Simplicity ke
# liye already-fetched time-based OHLCV candles hi use ho rahe hain -
# asal volume-bar resampling nahi ho rahi.
# ============================================================
def vwap_deviation(df, vpin_score=None):
    typical_price = (df["high"] + df["low"] + df["close"]) / 3
    cum_vol = df["volume"].cumsum()
    cum_vol_price = (typical_price * df["volume"]).cumsum()

    if cum_vol.iloc[-1] == 0:
        return {"vwap_deviation_z": None, "signal": "NO_DATA"}

    vwap = cum_vol_price / cum_vol
    deviation_series = df["close"] - vwap
    std_dev = deviation_series.std()

    if std_dev == 0 or np.isnan(std_dev):
        return {"vwap_deviation_z": None, "signal": "NO_DATA"}

    z = float(deviation_series.iloc[-1] / std_dev)
    toxic_reversion_flag = bool(vpin_score is not None and vpin_score > 0.6 and abs(z) > 2)
    signal = "MEAN_REVERSION_LIKELY" if abs(z) > 2 else "NO_EXTREME_DEVIATION"

    return {"vwap_deviation_z": round(z, 2), "signal": signal, "toxic_reversion_flag": toxic_reversion_flag}


# ============================================================
# 15. RL-STYLE DYNAMIC RISK & ALLOCATION AGENT  <-- (v6)
# Formula (doc): Q(s,a) <- Q(s,a) + alpha[R + gamma*max_a' Q(s',a') - Q(s,a)]
#
# LIMITATION (honestly, IMPORTANT): Ye ASAL Q-Learning training loop
# NAHI hai. Real RL agent ke liye actual trade outcomes (reward) ka
# feedback chahiye hota hai over many episodes, jo is stateless
# request/response API mein maujood nahi. Yahan sirf ek SIMPLIFIED
# HEURISTIC hai jo current volatility "state" ke mutabiq risk scale
# karta hai - "Q-Learning" sirf naam ke tor par hai, koi training
# nahi ho rahi.
# ============================================================
def rl_risk_agent(volatility_pct, base_risk_pct):
    if volatility_pct < 1.0:
        state = "LOW_VOL"
        multiplier = 1.2
    elif volatility_pct < 3.0:
        state = "MED_VOL"
        multiplier = 1.0
    else:
        state = "HIGH_VOL"
        multiplier = 0.6

    adjusted_risk = round(min(base_risk_pct * multiplier, 5.0), 2)
    return {"rl_state": state, "rl_risk_multiplier": multiplier, "rl_adjusted_risk_pct": adjusted_risk}


# ============================================================
# 16. ADAPTIVE HURST EXPONENT  <-- (v6)
# Formula: E[|R(t+tau) - R(t)|] proportional to tau^H
#
# LIMITATION (honestly): Chote lags (2-19) aur ek hi estimator (simple
# variance-scaling method) use ho raha hai - proper Hurst estimation
# ke liye zyada data + multiple estimators (DFA, GHE) cross-check
# karna chahiye. Chota sample noisy H de sakta hai.
# ============================================================
def hurst_exponent(df, lookback=100):
    prices = df["close"].tail(lookback).values
    if len(prices) < 30:
        return {"hurst": None, "memory": "INSUFFICIENT_DATA"}

    # Hurst from the spread of LOG PRICE changes over growing lags (a random walk gives H = 0.5).
    # The root-mean-square change is used (not the standard deviation): on a short window the standard
    # deviation reads too low at long lags and made every random walk look "mean reverting".
    log_prices = np.log(prices)
    lags = list(range(2, 12))
    tau = []
    for lag in lags:
        diffs = log_prices[lag:] - log_prices[:-lag]
        tau.append(np.mean(diffs ** 2) ** 0.25)

    tau = np.array(tau)
    valid = tau > 0
    if valid.sum() < 5:
        return {"hurst": None, "memory": "INSUFFICIENT_DATA"}

    log_lags = np.log(np.array(lags)[valid])
    log_tau = np.log(tau[valid])
    poly = np.polyfit(log_lags, log_tau, 1)
    hurst = round(float(poly[0] * 2), 3)

    if hurst > 0.55:
        memory = "TRENDING_PERSISTENT"
    elif hurst < 0.45:
        memory = "MEAN_REVERTING"
    else:
        memory = "RANDOM_WALK"

    return {"hurst": hurst, "memory": memory}


# ============================================================
# 17. WAVELET TRANSFORM NOISE FILTERING  <-- (v6)
# Formula: W_f(a,b) = (1/sqrt(|a|)) * integral( f(t) * psi*((t-b)/a) dt )
#
# LIMITATION (honestly): Wavelet denoising boundary/edge-effects ka
# shikar hoti hai - series ka bilkul AAKHRI hissa (jahan hume trend
# chahiye) sabse zyada is distortion ka shikar hota hai. Requires
# PyWavelets (pywt) library.
# ============================================================
def wavelet_denoise_trend(df, wavelet="db4", level=2):
    prices = df["close"].tail(128).values
    if len(prices) < 32:
        return {"wavelet_trend_direction": None, "signal": "INSUFFICIENT_DATA"}

    try:
        import pywt
        coeffs = pywt.wavedec(prices, wavelet, level=level)
        threshold = np.std(coeffs[-1]) * 0.6745
        denoised_coeffs = [coeffs[0]] + [pywt.threshold(c, threshold, mode="soft") for c in coeffs[1:]]
        denoised = pywt.waverec(denoised_coeffs, wavelet)[:len(prices)]

        trend_slope = float(denoised[-1] - denoised[-5]) if len(denoised) >= 5 else 0.0
        direction = "UP" if trend_slope > 0 else ("DOWN" if trend_slope < 0 else "FLAT")

        return {
            "wavelet_denoised_last": round(float(denoised[-1]), 2),
            "wavelet_trend_direction": direction,
            "wavelet_trend_slope": round(trend_slope, 4),
        }
    except ImportError:
        return {"wavelet_denoised_last": None, "signal": "PYWT_NOT_INSTALLED"}
    except Exception as e:
        return {"wavelet_denoised_last": None, "error": str(e)}


# ============================================================
# 18. STRUCTURAL BREAK DETECTION (CUSUM TEST)  <-- (v6)
# Formula: S_t = max(0, S_{t-1} + (dy_t - mu0) - threshold)
#
# LIMITATION (honestly): threshold_k manually chuna gaya hai (data se
# calibrate nahi hua), isliye false-positive break-detection rate
# unknown hai bina proper backtesting ke.
# ============================================================
def cusum_structural_break(df, lookback=100, threshold_k=0.5):
    returns = df["close"].pct_change().dropna().tail(lookback)
    if len(returns) < 20:
        return {"structural_break": False, "cusum_pos": None, "cusum_neg": None}

    mu0 = returns.mean()
    std = returns.std()
    threshold = threshold_k * std

    s_pos, s_neg = 0.0, 0.0
    recent_breaks = 0
    for r in returns:
        s_pos = max(0.0, s_pos + (r - mu0) - threshold)
        s_neg = min(0.0, s_neg + (r - mu0) + threshold)
        if s_pos > 4 * std or abs(s_neg) > 4 * std:
            recent_breaks += 1
            s_pos, s_neg = 0.0, 0.0

    structural_break_detected = (s_pos > 4 * std) or (abs(s_neg) > 4 * std)

    return {
        "structural_break": bool(structural_break_detected),
        "cusum_pos": round(float(s_pos), 6),
        "cusum_neg": round(float(s_neg), 6),
        "recent_break_count": recent_breaks,
    }


# ============================================================
# 19. LIQUIDITY SWEEP / STOP-CLUSTER DETECTION  <-- (v6)
# Formula: LiquidityPoolScore = sum( Volume_orders / |P_current - P_level| )
#
# LIMITATION (honestly): "Historical highs/lows" sirf isi fetch kiye
# gaye OHLCV window (last ~50-200 candles) se liye ja rahe hain - asal
# institutional stop-hunt levels aksar bohot purane (weekly/monthly)
# highs-lows par hote hain jo yahan capture nahi ho rahe. Order-book
# cluster wala hissa is function mein duplicate nahi kiya - wo pehle
# se hi concept #13 (Depth Profiling) mein cover ho raha hai.
# ============================================================
def liquidity_sweep_detector(df, lookback=50):
    recent = df.tail(lookback)
    swing_high = float(recent["high"].max())
    swing_low = float(recent["low"].min())
    current_price = float(df["close"].iloc[-1])

    dist_to_high_pct = round(abs(current_price - swing_high) / current_price * 100, 2)
    dist_to_low_pct = round(abs(current_price - swing_low) / current_price * 100, 2)

    sweep_detected = False
    sweep_direction = None

    last_candle = df.iloc[-1]
    prev_candles = df.iloc[-lookback:-1]

    if not prev_candles.empty:
        prev_high = prev_candles["high"].max()
        prev_low = prev_candles["low"].min()

        if last_candle["high"] > prev_high and last_candle["close"] < prev_high:
            sweep_detected = True
            sweep_direction = "SWEPT_HIGH_REVERSED_DOWN"
        elif last_candle["low"] < prev_low and last_candle["close"] > prev_low:
            sweep_detected = True
            sweep_direction = "SWEPT_LOW_REVERSED_UP"

    return {
        "swing_high": float(f"{swing_high:.10g}"),
        "swing_low": float(f"{swing_low:.10g}"),
        "distance_to_high_pct": dist_to_high_pct,
        "distance_to_low_pct": dist_to_low_pct,
        "liquidity_sweep_detected": sweep_detected,
        "sweep_direction": sweep_direction,
    }


# ============================================================
# 21. CANDLESTICK PATTERN RECOGNITION  <-- DISPLAY ONLY
# Classic, human-style price-action reading (Doji, Hammer, Engulfing,
# Stars, Soldiers/Crows) applied to the actual OHLC candles - the way a
# discretionary chart-reading trader would eyeball the last few bars.
#
# IMPORTANT: this is a separate, purely informational panel. It is NOT
# wired into final_verdict, confidence_pct, or concept_accuracy_score -
# those still come ONLY from Hawkes + Bayesian (Conformal Prediction),
# exactly as before. This just shows the user what a classic chart
# reader would also notice on the same candles.
# ============================================================
def detect_candlestick_patterns(df, lookback=5):
    """Looks at the last `lookback` candles and returns a list of
    detected classic candlestick patterns, most-recent-first. Each entry:
    {name, type: BULLISH/BEARISH/NEUTRAL, candles_ago, description}."""
    recent = df.tail(max(lookback, 3)).reset_index(drop=True)
    n = len(recent)
    if n < 1:
        return []

    avg_range = float((recent["high"] - recent["low"]).mean()) or 1e-9
    patterns = []

    def body(c):
        return abs(c["close"] - c["open"])

    def upper_wick(c):
        return c["high"] - max(c["close"], c["open"])

    def lower_wick(c):
        return min(c["close"], c["open"]) - c["low"]

    def rng(c):
        return c["high"] - c["low"] or 1e-9

    def is_bullish(c):
        return c["close"] > c["open"]

    # --- single-candle patterns (checked on each of the last `lookback` bars) ---
    for i in range(n - 1, -1, -1):
        c = recent.iloc[i]
        candles_ago = (n - 1) - i
        b = body(c)
        uw = upper_wick(c)
        lw = lower_wick(c)
        r = rng(c)

        # Doji: body is tiny relative to the bar's own range.
        if b <= r * 0.1:
            patterns.append({
                "name": "Doji",
                "type": "NEUTRAL",
                "candles_ago": candles_ago,
                "description": "Open and close are nearly equal — indecision between buyers and sellers.",
            })
            continue

        # Hammer: small body near the top, long lower wick, little/no upper wick.
        if lw >= b * 2 and uw <= b * 0.5 and b <= r * 0.4:
            patterns.append({
                "name": "Hammer",
                "type": "BULLISH",
                "candles_ago": candles_ago,
                "description": "Long lower wick with a small body near the high — rejection of lower prices.",
            })
            continue

        # Shooting Star / Inverted Hammer: small body near the bottom, long upper wick.
        if uw >= b * 2 and lw <= b * 0.5 and b <= r * 0.4:
            patterns.append({
                "name": "Shooting Star",
                "type": "BEARISH",
                "candles_ago": candles_ago,
                "description": "Long upper wick with a small body near the low — rejection of higher prices.",
            })
            continue

        # Marubozu: body fills almost the entire range (little to no wicks) — strong conviction.
        if b >= r * 0.9:
            patterns.append({
                "name": "Bullish Marubozu" if is_bullish(c) else "Bearish Marubozu",
                "type": "BULLISH" if is_bullish(c) else "BEARISH",
                "candles_ago": candles_ago,
                "description": "Body fills almost the whole candle, barely any wicks — strong one-sided conviction.",
            })

    # --- two-candle patterns ---
    if n >= 2:
        prev, cur = recent.iloc[-2], recent.iloc[-1]
        prev_body_top = max(prev["open"], prev["close"])
        prev_body_bot = min(prev["open"], prev["close"])
        cur_body_top = max(cur["open"], cur["close"])
        cur_body_bot = min(cur["open"], cur["close"])

        # Bullish Engulfing: prior red candle's body fully engulfed by a green candle.
        if (not is_bullish(prev)) and is_bullish(cur) and cur_body_bot <= prev_body_bot and cur_body_top >= prev_body_top:
            patterns.append({
                "name": "Bullish Engulfing",
                "type": "BULLISH",
                "candles_ago": 0,
                "description": "Current green candle's body fully engulfs the prior red candle's body.",
            })

        # Bearish Engulfing: prior green candle's body fully engulfed by a red candle.
        if is_bullish(prev) and (not is_bullish(cur)) and cur_body_bot <= prev_body_bot and cur_body_top >= prev_body_top:
            patterns.append({
                "name": "Bearish Engulfing",
                "type": "BEARISH",
                "candles_ago": 0,
                "description": "Current red candle's body fully engulfs the prior green candle's body.",
            })

    # --- three-candle patterns ---
    if n >= 3:
        c1, c2, c3 = recent.iloc[-3], recent.iloc[-2], recent.iloc[-1]

        # Three White Soldiers: three consecutive strong green candles, each closing higher.
        if is_bullish(c1) and is_bullish(c2) and is_bullish(c3) \
                and c2["close"] > c1["close"] and c3["close"] > c2["close"] \
                and body(c1) >= rng(c1) * 0.5 and body(c2) >= rng(c2) * 0.5 and body(c3) >= rng(c3) * 0.5:
            patterns.append({
                "name": "Three White Soldiers",
                "type": "BULLISH",
                "candles_ago": 0,
                "description": "Three consecutive strong green candles, each closing higher than the last.",
            })

        # Three Black Crows: three consecutive strong red candles, each closing lower.
        if (not is_bullish(c1)) and (not is_bullish(c2)) and (not is_bullish(c3)) \
                and c2["close"] < c1["close"] and c3["close"] < c2["close"] \
                and body(c1) >= rng(c1) * 0.5 and body(c2) >= rng(c2) * 0.5 and body(c3) >= rng(c3) * 0.5:
            patterns.append({
                "name": "Three Black Crows",
                "type": "BEARISH",
                "candles_ago": 0,
                "description": "Three consecutive strong red candles, each closing lower than the last.",
            })

        # Morning Star: red candle, small-bodied middle candle (gap down), then a strong green candle closing well into the first candle's body.
        if (not is_bullish(c1)) and body(c2) <= rng(c2) * 0.35 \
                and is_bullish(c3) and c3["close"] >= (c1["open"] + c1["close"]) / 2:
            patterns.append({
                "name": "Morning Star",
                "type": "BULLISH",
                "candles_ago": 0,
                "description": "Red candle, a small-bodied pause, then a strong green candle reclaiming the range — bottoming reversal.",
            })

        # Evening Star: green candle, small-bodied middle candle, then a strong red candle closing well into the first candle's body.
        if is_bullish(c1) and body(c2) <= rng(c2) * 0.35 \
                and (not is_bullish(c3)) and c3["close"] <= (c1["open"] + c1["close"]) / 2:
            patterns.append({
                "name": "Evening Star",
                "type": "BEARISH",
                "candles_ago": 0,
                "description": "Green candle, a small-bodied pause, then a strong red candle giving back the range — topping reversal.",
            })

    # Most recent first, cap the list so the panel stays readable.
    patterns.sort(key=lambda p: p["candles_ago"])
    return patterns[:8]


# ============================================================
# 20. LIQUIDITY MAGNET + LIKELY TARGET  <-- (v8, LIQUIDITY SCANNER)
# Formula: Magnet = argmax(Price_i * Volume_i) across order-book levels
#          LikelyTarget = argmax( (Price_i * Volume_i) / Distance_i ),
#          nudged toward whichever side liquidity_sweep_detector already
#          flagged as the "continuation" direction.
#
# LIMITATION (honestly): ye sirf currently-fetched top-N order-book levels
# se ban raha hai (retail REST depth) - asal "liquidity magnet" institutional
# desks bohot zyada depth + historical resting-order data se banate hain.
# ============================================================
def liquidity_magnet_and_target(current_price, order_book, sweep_data=None, depth=25):
    bids = order_book.get("bids", [])[:depth]
    asks = order_book.get("asks", [])[:depth]
    if not bids or not asks:
        return {"magnet": None, "likely_target": None}

    clusters = [{"price": p, "usd": p * v, "side": "SUPPORT"} for p, v in bids]
    clusters += [{"price": p, "usd": p * v, "side": "RESISTANCE"} for p, v in asks]

    magnet = max(clusters, key=lambda c: c["usd"])
    magnet_out = {
        "price": round(magnet["price"], 6),
        "usd_size": round(magnet["usd"], 2),
        "side": magnet["side"],
        "distance_pct": round(abs(current_price - magnet["price"]) / current_price * 100, 3),
    }

    def score(c):
        dist = max(abs(current_price - c["price"]), 1e-9)
        s = c["usd"] / dist
        sweep_dir = (sweep_data or {}).get("sweep_direction")
        if sweep_dir == "SWEPT_LOW_REVERSED_UP" and c["side"] == "RESISTANCE":
            s *= 1.25
        if sweep_dir == "SWEPT_HIGH_REVERSED_DOWN" and c["side"] == "SUPPORT":
            s *= 1.25
        return s

    ranked = sorted(clusters, key=score, reverse=True)
    best = ranked[0]
    runner_up = ranked[1] if len(ranked) > 1 else ranked[0]
    s1, s2 = score(best), score(runner_up)
    dominance = (s1 - s2) / s1 if s1 > 0 else 0.0
    target_score = round(60 + dominance * 39, 1)

    target_out = {
        "price": round(best["price"], 6),
        "score": target_score,
        "type": "Resistance Sweep" if best["side"] == "RESISTANCE" else "Support Sweep",
        "distance_pct": round(abs(current_price - best["price"]) / current_price * 100, 3),
    }
    return {"magnet": magnet_out, "likely_target": target_out}


# ============================================================
# 21. POSSIBLE SPOOFING DETECTOR  <-- (v8, LIQUIDITY SCANNER)
# Formula: flags a resting order-book level whose size drops by
#          >= cancel_ratio between two polls without price trading
#          through it.
#
# LIMITATION (honestly): asal spoofing detection order-by-order (L3)
# add/cancel event stream aur trade-tape matching maangta hai. Yahan
# sirf do polled L2 snapshots compare ho rahe hain - ye "order vanish
# hua" dikha sakta hai, lekin ye fill tha ya genuine cancel, ye REST
# API se pakka nahi bataya ja sakta. Isliye heuristic/exploratory hai.
# ============================================================
def possible_spoofing_detector(symbol, order_book, top_n=5, min_elapsed_sec=3, cancel_ratio=0.6):
    now = time.time()
    bids = order_book.get("bids", [])[:top_n]
    asks = order_book.get("asks", [])[:top_n]
    if not bids or not asks:
        return {"available": False, "spoof_detected": False}

    current_levels = {round(p, 6): v for p, v in (bids + asks)}
    mid = (bids[0][0] + asks[0][0]) / 2

    prev = _OB_SNAPSHOT_CACHE.get(symbol)
    _OB_SNAPSHOT_CACHE[symbol] = {"levels": current_levels, "ts": now, "mid": mid}

    if not prev or (now - prev["ts"]) < min_elapsed_sec:
        return {"available": True, "spoof_detected": False, "note": "Collecting baseline snapshot..."}

    vanished = []
    for price, vol in prev["levels"].items():
        if vol <= 0:
            continue
        current_vol = current_levels.get(price, 0.0)
        drop_ratio = (vol - current_vol) / vol
        if drop_ratio >= cancel_ratio:
            vanished.append({
                "price": round(price, 6),
                "usd_size_before": round(price * vol, 2),
                "cancelled_pct": round(min(drop_ratio, 1.0) * 100, 1),
                "seconds_ago": round(now - prev["ts"], 1),
            })

    vanished.sort(key=lambda v: v["usd_size_before"], reverse=True)
    top = vanished[0] if vanished else None
    spoof_score = round(min(100, len(vanished) * 25 + (top["cancelled_pct"] * 0.3 if top else 0)), 1)

    return {
        "available": True,
        "spoof_detected": bool(vanished),
        "spoof_score": spoof_score,
        "top_vanished_level": top,
        "vanished_count": len(vanished),
    }


# ============================================================
# 22. MARKET STRENGTH SCORE  <-- (v8, LIQUIDITY SCANNER)
# Blends Hawkes pressure, OFI and depth-slope into a single 0-100 dial.
# Purely a display convenience - does NOT feed into the Tier 01 verdict.
# ============================================================
def market_strength_score(buying_pressure, selling_pressure, ofi_score, depth_slope, vpin_score):
    bp = ((buying_pressure or 0) - (selling_pressure or 0)) / 10.0
    ofi_n = (ofi_score or 0) / 10.0
    depth_n = float(np.tanh((depth_slope or 0) / 5.0))
    toxicity_penalty = min(0.4, (vpin_score or 0) * 0.3)

    raw = (bp * 0.4 + ofi_n * 0.35 + depth_n * 0.25) * (1 - toxicity_penalty)
    score = round(float(np.clip(50 + raw * 50, 0, 100)), 1)

    if score >= 70:
        label = "STRONG"
    elif score >= 55:
        label = "MODERATE BULLISH"
    elif score > 45:
        label = "NEUTRAL"
    elif score >= 30:
        label = "MODERATE BEARISH"
    else:
        label = "WEAK"

    bias = "BUY" if score >= 55 else ("SELL" if score <= 45 else "NEUTRAL")
    return {"score": score, "label": label, "bias": bias}


# ============================================================
# 23. TRAP & SQUEEZE RISK  <-- (v8, LIQUIDITY SCANNER)
# Heuristic 0-100 bars for Bull Trap / Bear Trap / Short Squeeze / Long
# Squeeze, combining the sweep direction, OFI and order-book wall bias.
# ============================================================
def trap_and_squeeze_risk(sweep_data, ofi_data, depth_data, funding_data=None):
    ofi = ofi_data.get("ofi_score") or 0
    wall = depth_data.get("wall_bias")
    sweep_dir = sweep_data.get("sweep_direction")

    bull_trap = bear_trap = short_squeeze = long_squeeze = 0

    if sweep_dir == "SWEPT_HIGH_REVERSED_DOWN":
        bull_trap += 55
        if ofi < 0:
            bull_trap += 25
        if wall == "ASK_WALL_HEAVIER":
            bull_trap += 10

    if sweep_dir == "SWEPT_LOW_REVERSED_UP":
        bear_trap += 55
        if ofi > 0:
            bear_trap += 25
        if wall == "BID_WALL_HEAVIER":
            bear_trap += 10

    if ofi > 3 and wall == "ASK_WALL_HEAVIER":
        short_squeeze += 50
    if ofi < -3 and wall == "BID_WALL_HEAVIER":
        long_squeeze += 50

    if funding_data and funding_data.get("available") and funding_data.get("funding_rate_pct") is not None:
        fr = funding_data["funding_rate_pct"]
        if fr < 0:
            short_squeeze += 25
        elif fr > 0.05:
            long_squeeze += 20

    clip = lambda v: int(min(100, max(0, v)))
    return {
        "bull_trap": clip(bull_trap),
        "bear_trap": clip(bear_trap),
        "short_squeeze": clip(short_squeeze),
        "long_squeeze": clip(long_squeeze),
    }


# ============================================================
# 24. LIQUIDITY TARGET ZONES  <-- (v8, LIQUIDITY SCANNER)
# Top buy/sell walls straight from the order book, scored relative to
# the largest resting order currently visible.
# ============================================================
def liquidity_target_zones(order_book, current_price, n_levels=4, scan_depth=25):
    bids_all = order_book.get("bids", [])[:scan_depth]
    asks_all = order_book.get("asks", [])[:scan_depth]
    if not bids_all or not asks_all:
        return []

    max_usd = max([p * v for p, v in (bids_all + asks_all)] or [1])

    bids = sorted(bids_all, key=lambda x: x[0] * x[1], reverse=True)[:n_levels]
    asks = sorted(asks_all, key=lambda x: x[0] * x[1], reverse=True)[:n_levels]

    zones = []
    for price, vol in bids:
        usd = price * vol
        zones.append({
            "price": round(price, 6), "side": "BUY_WALL", "usd_size": round(usd, 2),
            "score": round(min(99, (usd / max_usd) * 99), 1),
            "distance_pct": round((current_price - price) / current_price * 100, 3),
        })
    for price, vol in asks:
        usd = price * vol
        zones.append({
            "price": round(price, 6), "side": "SELL_WALL", "usd_size": round(usd, 2),
            "score": round(min(99, (usd / max_usd) * 99), 1),
            "distance_pct": round((price - current_price) / current_price * 100, 3),
        })
    zones.sort(key=lambda z: z["score"], reverse=True)
    return zones


# ============================================================
# 25. FUNDING RATE + OPEN INTEREST  <-- (v8, LIQUIDITY SCANNER)
#
# LIMITATION (honestly): OKX ye sirf PERPETUAL SWAP instruments ke liye
# deta hai, spot pairs ke liye nahi. Har coin ka perp OKX par available
# nahi hota (e.g. kuch chhoti-cap coins) - un ke liye ye gracefully
# "available: false" return karta hai, page crash nahi hoti.
# ============================================================
def funding_open_interest(symbol):
    perp_symbol = symbol if ":" in symbol else f"{symbol}:USDT"

    funding_rate_pct, next_funding_ts = None, None
    try:
        funding = exchange.fetch_funding_rate(perp_symbol)
        rate = funding.get("fundingRate")
        if rate is not None:
            funding_rate_pct = round(float(rate) * 100, 4)
        next_funding_ts = funding.get("fundingTimestamp")
    except Exception:
        pass

    open_interest = None
    try:
        oi = exchange.fetch_open_interest(perp_symbol)
        oi_value = oi.get("openInterestAmount") or oi.get("openInterestValue") or oi.get("openInterest")
        if oi_value is not None:
            open_interest = round(float(oi_value), 2)
    except Exception:
        pass

    return {
        "available": funding_rate_pct is not None or open_interest is not None,
        "funding_rate_pct": funding_rate_pct,
        "open_interest": open_interest,
        "next_funding_ts": next_funding_ts,
        "perp_symbol": perp_symbol,
    }


# ============================================================
# 26. CVD (CUMULATIVE VOLUME DELTA)  <-- (v8, LIQUIDITY SCANNER)
# Formula: delta_i = +Volume_i agar close_i >= open_i warna -Volume_i;
#          CVD_t = cumsum(delta)
#
# LIMITATION (honestly): asal CVD taker buy-volume minus taker
# sell-volume se banta hai (trade-by-trade tape se). Yahan candle
# direction (green/red) ko proxy ke taur par use kiya gaya hai kyunke
# taker-side per-trade data har candle ke liye fetch karna bohot
# zyada API calls maangta - ye ek approximation hai, exact CVD nahi.
# ============================================================
def cvd_volume_delta(df, lookback=50):
    recent = df.tail(lookback).copy()
    recent["delta"] = np.where(recent["close"] >= recent["open"], recent["volume"], -recent["volume"])
    recent["cvd"] = recent["delta"].cumsum()
    series = [round(float(v), 4) for v in recent["cvd"].tolist()][-30:]
    cvd_now = series[-1] if series else 0.0
    cvd_prev = series[-6] if len(series) >= 6 else (series[0] if series else 0.0)
    trend = "RISING" if cvd_now > cvd_prev else ("FALLING" if cvd_now < cvd_prev else "FLAT")
    return {"cvd": round(cvd_now, 2), "trend": trend, "series": series}


# ============================================================
# 27. MARKET CRASH RISK  <-- (v8, LIQUIDITY SCANNER)
# Heuristic 0-100 composite of existing down-side stress signals
# (jump diffusion, structural break, VPIN toxicity, OFI, sweep, CVD).
#
# LIMITATION (honestly): ye koi calibrated/backtested crash-prediction
# model NAHI hai - sirf maujooda display-only signals ko ek weighted
# checklist mein combine kiya gaya hai. Sirf awareness ke liye hai,
# trading decision ke liye nahi.
# ============================================================
def market_crash_risk(jump_data, cusum_data, vpin_data, ofi_data, sweep_data, cvd_data):
    score = 0
    factors = []

    if jump_data.get("jump_detected") and jump_data.get("jump_direction") == "DOWN":
        score += 30
        factors.append("Downside price jump detected (Ch.09)")
    if cusum_data.get("structural_break"):
        score += 20
        factors.append("Structural break in returns (Ch.18)")

    vpin = vpin_data.get("vpin_score")
    if vpin is not None and vpin > 0.6:
        score += 20
        factors.append("High toxic order flow (VPIN)")

    ofi = ofi_data.get("ofi_score")
    if ofi is not None and ofi < -4:
        score += 15
        factors.append("Heavy sell-side order flow")

    if sweep_data.get("sweep_direction") == "SWEPT_HIGH_REVERSED_DOWN":
        score += 10
        factors.append("Liquidity sweep reversal at highs")

    if cvd_data.get("trend") == "FALLING":
        score += 5
        factors.append("Falling cumulative volume delta")

    score = min(100, score)
    if score >= 65:
        label = "ELEVATED"
    elif score >= 35:
        label = "WATCH"
    else:
        label = "LOW"

    return {"score": score, "label": label, "factors": factors}


# ============================================================
# MASTER FUNCTION - sab 27 concepts combine karta hai
# *** FINAL VERDICT + CONFIDENCE ab bhi SIRF Hawkes + Bayesian se
#     bante hain (Conformal Prediction), v4 jaisa hi - ISE CHANGE
#     NAHI KIYA GAYA. Baaqi concepts sirf extra info hain. ***
# ============================================================
def generate_signal(df, symbol="BTC/USDT", include_orderbook=True):
    if _HAS_PANDAS_TA:
        df["rsi"] = ta.rsi(df["close"], length=14)
        macd = ta.macd(df["close"])
        df["macd"] = macd["MACD_12_26_9"]
        df["macd_signal"] = macd["MACDs_12_26_9"]
    else:
        df["rsi"] = _ta_rsi(df["close"], 14)
        macd_line, macd_signal_line = _ta_macd(df["close"])
        df["macd"] = macd_line
        df["macd_signal"] = macd_signal_line
    df = df.dropna(subset=["rsi", "macd", "macd_signal"]).reset_index(drop=True)

    latest = df.iloc[-1]
    current_price = float(latest["close"])

    # --- Display-only pressure / bias readings (no longer decide the verdict) ---
    buying_pressure, selling_pressure = hawkes_pressure(df)
    bullish_pct, bearish_pct = bayesian_bullish_bearish(df)

    # --- VERDICT: signal engine v3 (signal_engine.py) on closed 4h candles ---
    engine = engine_signal(symbol)
    if engine.get("verdict"):
        final_verdict = engine["verdict"]
        confidence_pct = engine["confidence"]
        trend = "Bullish" if engine["p_long"] >= engine["p_short"] else "Bearish"
    else:
        final_verdict, confidence_pct = "WAIT", None
        trend = "Bullish" if bullish_pct > bearish_pct else "Bearish"

    volatility_data = quantile_volatility(df, current_price, "WAIT")
    if engine.get("active"):
        engine["progress"] = signal_engine.progress(
            {k: (float(v) if k in ("entry", "stop_loss", "take_profit") else v) for k, v in engine["active"].items()},
            current_price)
    if final_verdict in ("LONG", "SHORT"):
        volatility_data["stop_loss"] = signal_engine.price_round(engine["stop_loss"])
        volatility_data["take_profit"] = signal_engine.price_round(engine["take_profit"])
    suggested_risk_pct = 1.0 if final_verdict in ("LONG", "SHORT") else 0.0

    # --- v4 ke 4 concepts (display-only, UNCHANGED) ---
    if include_orderbook:
        try:
            ofi_data = order_flow_imbalance(symbol)
        except Exception as e:
            ofi_data = {"ofi_score": None, "ofi_raw": None, "error": str(e)}
        try:
            vpin_data = vpin_toxicity(symbol)
        except Exception as e:
            vpin_data = {"vpin_score": None, "toxicity": "ERROR", "error": str(e)}
    else:
        ofi_data = {"ofi_score": None, "ofi_raw": None}
        vpin_data = {"vpin_score": None, "toxicity": "SKIPPED"}

    regime_data = hmm_regime(df)
    jump_data = jump_diffusion_detector(df)
    meta_data = meta_label_filter(df)

    fake_breakout_warning = False
    if ofi_data.get("ofi_score") is not None:
        if final_verdict == "LONG" and ofi_data["ofi_score"] < 0:
            fake_breakout_warning = True
        elif final_verdict == "SHORT" and ofi_data["ofi_score"] > 0:
            fake_breakout_warning = True

    # --- v6 ke 9 concepts (display-only, verdict ko touch nahi karte) ---
    try:
        divergence_data = cross_asset_divergence(df, symbol)
    except Exception as e:
        divergence_data = {"divergence_score": None, "error": str(e)}

    try:
        entropy_data = multi_timeframe_entropy(df)
    except Exception as e:
        entropy_data = {"entropy_avg": None, "error": str(e)}

    if include_orderbook:
        try:
            depth_data = order_book_depth_profile(symbol)
        except Exception as e:
            depth_data = {"depth_slope": None, "error": str(e)}
    else:
        depth_data = {"depth_slope": None, "wall_bias": "SKIPPED"}

    try:
        vwap_data = vwap_deviation(df, vpin_score=vpin_data.get("vpin_score"))
    except Exception as e:
        vwap_data = {"vwap_deviation_z": None, "error": str(e)}

    try:
        rl_data = rl_risk_agent(
            volatility_pct=volatility_data.get("expected_volatility_pct", 1.0),
            base_risk_pct=suggested_risk_pct,
        )
    except Exception as e:
        rl_data = {"rl_state": None, "error": str(e)}

    try:
        hurst_data = hurst_exponent(df)
    except Exception as e:
        hurst_data = {"hurst": None, "error": str(e)}

    try:
        wavelet_data = wavelet_denoise_trend(df)
    except Exception as e:
        wavelet_data = {"wavelet_trend_direction": None, "error": str(e)}

    try:
        cusum_data = cusum_structural_break(df)
    except Exception as e:
        cusum_data = {"structural_break": None, "error": str(e)}

    try:
        sweep_data = liquidity_sweep_detector(df)
    except Exception as e:
        sweep_data = {"liquidity_sweep_detected": None, "error": str(e)}

    try:
        candlestick_patterns = detect_candlestick_patterns(df)
    except Exception as e:
        candlestick_patterns = []

    # --- v8 Liquidity Scanner concepts (Ch.20-27) - now ALSO computed here
    # (not just in the separate /liquidity endpoint) so they can feed the
    # combined Accuracy Score below. Each is best-effort / try-except: if
    # a fetch fails (e.g. no perp market for this coin, no order book),
    # it degrades to a NEUTRAL/empty vote instead of breaking the signal.
    if include_orderbook:
        try:
            raw_ob_v8 = _clean_order_book(exchange.fetch_order_book(symbol, limit=25))
        except Exception:
            raw_ob_v8 = {"bids": [], "asks": []}
    else:
        raw_ob_v8 = {"bids": [], "asks": []}

    try:
        magnet_target_data = liquidity_magnet_and_target(current_price, raw_ob_v8, sweep_data)
    except Exception as e:
        magnet_target_data = {"magnet": None, "likely_target": None, "error": str(e)}

    try:
        spoofing_data = possible_spoofing_detector(symbol, raw_ob_v8)
    except Exception as e:
        spoofing_data = {"available": False, "spoof_detected": False, "error": str(e)}

    try:
        strength_data = market_strength_score(
            buying_pressure, selling_pressure, ofi_data.get("ofi_score"),
            depth_data.get("depth_slope"), vpin_data.get("vpin_score"))
    except Exception as e:
        strength_data = {"score": None, "label": None, "bias": None, "error": str(e)}

    try:
        funding_data = funding_open_interest(symbol) if include_orderbook else {"available": False}
    except Exception as e:
        funding_data = {"available": False, "error": str(e)}

    try:
        trap_squeeze_data = trap_and_squeeze_risk(sweep_data, ofi_data, depth_data, funding_data)
    except Exception as e:
        trap_squeeze_data = {"bull_trap": 0, "bear_trap": 0, "short_squeeze": 0, "long_squeeze": 0, "error": str(e)}

    try:
        target_zones_data = liquidity_target_zones(raw_ob_v8, current_price)
    except Exception as e:
        target_zones_data = []

    try:
        cvd_data = cvd_volume_delta(df)
    except Exception as e:
        cvd_data = {"cvd": None, "trend": None, "error": str(e)}

    try:
        crash_risk_data = market_crash_risk(jump_data, cusum_data, vpin_data, ofi_data, sweep_data, cvd_data)
    except Exception as e:
        crash_risk_data = {"score": None, "label": None, "factors": [], "error": str(e)}

    # "Accuracy Score" - kitne DIRECTIONAL concepts (jo actually LONG/SHORT
    # bol rahe hain, 27 mein se jitne bhi ho) final_verdict ki taraf ishara
    # kar rahe hain (display metric, verdict khud change nahi hota - dekho
    # concept_accuracy_score() ke comments).
    accuracy_data = concept_accuracy_score(
        final_verdict,
        buying_pressure=buying_pressure, selling_pressure=selling_pressure,
        bullish_pct=bullish_pct, bearish_pct=bearish_pct,
        ofi_data=ofi_data, regime_data=regime_data, jump_data=jump_data,
        meta_data=meta_data, divergence_data=divergence_data,
        depth_data=depth_data, vwap_data=vwap_data, wavelet_data=wavelet_data,
        cusum_data=cusum_data, sweep_data=sweep_data,
        magnet_target_data=magnet_target_data, spoofing_data=spoofing_data,
        strength_data=strength_data, trap_squeeze_data=trap_squeeze_data,
        target_zones_data=target_zones_data, funding_data=funding_data,
        cvd_data=cvd_data, crash_risk_data=crash_risk_data,
    )

    result = {
        "trend": trend,
        "buying_pressure": buying_pressure,
        "selling_pressure": selling_pressure,
        "bullish_pct": bullish_pct,
        "bearish_pct": bearish_pct,
        "confidence_pct": confidence_pct,
        "suggested_risk_pct": suggested_risk_pct,
        "final_verdict": final_verdict,
        "last_price": signal_engine.price_round(float(current_price)),
        "rsi": round(float(latest["rsi"]), 2),
        "macd": round(float(latest["macd"]), 4),

        # v4 concepts (display-only)
        "order_flow": ofi_data,
        "toxic_flow": vpin_data,
        "market_regime": regime_data,
        "jump_shock": jump_data,
        "meta_label": meta_data,
        "fake_breakout_warning": fake_breakout_warning,

        # v6 concepts (display-only)
        "intermarket_divergence": divergence_data,
        "entropy": entropy_data,
        "depth_profile": depth_data,
        "vwap_deviation": vwap_data,
        "rl_risk_agent": rl_data,
        "hurst": hurst_data,
        "wavelet_trend": wavelet_data,
        "structural_break": cusum_data,
        "liquidity_sweep": sweep_data,

        # display-only, human-style chart-reading (does NOT affect final_verdict)
        "candlestick_patterns": candlestick_patterns,

        # v8 Liquidity Scanner concepts (Ch.20-27, display-only, now also
        # returned here so /signal alone reflects everything the accuracy
        # score below is based on)
        "liquidity_magnet_target": magnet_target_data,
        "possible_spoofing": spoofing_data,
        "market_strength": strength_data,
        "trap_squeeze_risk": trap_squeeze_data,
        "liquidity_target_zones": target_zones_data,
        "funding_open_interest": funding_data,
        "cvd_volume_delta": cvd_data,
        "market_crash_risk": crash_risk_data,

        # Accuracy Score widget (agreement among whichever of Ch.01-27 are
        # currently directional, out of up to 27, with the verdict above)
        "concept_accuracy_pct": accuracy_data["concept_accuracy_pct"],
        "concept_agree_count": accuracy_data["concept_agree_count"],
        "concept_total": accuracy_data["concept_total"],
        "concept_votes": accuracy_data["concept_votes"],

        "engine": engine,
        "engine_test": signal_engine.test_stats(),
        "disclaimer": (f"Not financial advice. The verdict comes from signal engine v{signal_engine.ENGINE_VERSION} "
                        "(4-hour candles); confidence is how often similar setups reached target 1 before the stop, "
                        "measured on data the model never saw, after fees. All other panels are display-only."),
    }
    result.update(volatility_data)
    return result


_engine_lock = __import__("threading").Lock()
_engine_instance = None


def get_signal_engine():
    global _engine_instance
    if _engine_instance is None:
        with _engine_lock:
            if _engine_instance is None:
                _engine_instance = signal_engine.LiveEngine(get_candles)
    return _engine_instance


def engine_signal(symbol):
    """Signal engine v3 result for one coin, JSON-ready. Never raises."""
    if _is_forex_pair(symbol):
        return {"error": "Signals cover crypto pairs only."}
    try:
        res = dict(get_signal_engine().signal(symbol))
    except Exception as e:
        print(f"[engine] signal engine failed for {symbol}: {type(e).__name__}: {e}")
        return {"error": "The signal engine is not available right now."}
    return _jsonable(res)


def _jsonable(obj):
    """Datetimes -> ISO strings, prices -> sensible precision (also nested)."""
    import datetime as _dtm
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("entry", "stop_loss", "stop_now", "take_profit", "atr", "exit_price", "last_close", "price") and isinstance(v, float):
                out[k] = signal_engine.price_round(v)
            elif k == "targets" and isinstance(v, list):
                out[k] = [signal_engine.price_round(x) if isinstance(x, float) else x for x in v]
            else:
                out[k] = _jsonable(v)
        return out
    if isinstance(obj, list):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, _dtm.datetime):
        return obj.replace(microsecond=0).isoformat() + "Z"
    return obj


# ============================================================
# ROUTES
# ============================================================
@app.route("/login", methods=["GET"])
def login_page():
    # Agar user pehle se login hai to seedha trading interface pe bhej dein
    if "user_id" in session:
        return redirect(url_for("home"))
    return render_template("login.html")


def _landing_live():
    """Signal engine right now, for the landing page card (counts + newest signals; no levels, no network)."""
    try:
        import signal_hub
        return signal_hub.public_summary()
    except Exception:
        return {"ok": False}


def _landing_tested():
    """Test results of the switched-on tested streams (crypto 15m, 1h and 4h), for the landing page."""
    try:
        import signal_hub
        return signal_hub.tested_summary()
    except Exception:
        return {"streams": [], "signals": 0}


@app.route("/", methods=["GET"])
def home():
    # Logged-in users ko trading interface, baaqi sabko public landing page
    if "user_id" not in session:
        return render_template("landing.html", live=_landing_live(), stats=signal_engine.test_stats(), tested=_landing_tested(),
                               ncoins=len(_markets.CRYPTO_COINS))
    return render_template(
        "dashboard.html",
        user_email=session.get("email", ""),
        user_avatar=session.get("avatar_url"),
        active="home",
    )


@app.route("/advanced", methods=["GET"])
def advanced_dashboard():
    # The full 27-channel analysis view (the previous dashboard).
    if "user_id" not in session:
        return redirect(url_for("login_page"))
    return render_template(
        "design.html",
        user_email=session.get("email", ""),
        user_avatar=session.get("avatar_url"),
        coins=AVAILABLE_COINS,
        forex_pairs=FOREX_PAIRS,
        engine_version=signal_engine.ENGINE_VERSION,
    )


@app.route("/demo-trading", methods=["GET"])
def demo_trading_page():
    if "user_id" not in session:
        return redirect(url_for("login_page"))
    return render_template("demo-trading.html")


@app.route("/reset-password", methods=["GET"])
def reset_password_page():
    return render_template("reset-password.html")


@app.route("/terms", methods=["GET"])
def terms_page():
    return render_template("terms.html")


@app.route("/privacy", methods=["GET"])
def privacy_page():
    return render_template("privacy.html")


def _clean_coin(raw, default="BTC/USDT"):
    """The symbol in upper case when it is one of the site's coins or forex pairs, otherwise None."""
    coin = str(raw or default).strip().upper()
    return coin if (coin in AVAILABLE_COINS or coin in FOREX_PAIRS) else None


def _clean_timeframe(raw, default="1h"):
    tf = str(raw or default).strip()
    return tf if tf in TIMEFRAME_SECONDS else None


def _members_only():
    """These data endpoints each call the exchanges, so they are for logged-in members and rate limited:
    anonymous scripts could otherwise use up the site's exchange quota."""
    if "user_id" not in session:
        return jsonify({"error": "Please log in."}), 401
    return None


def _data_error(where, e):
    """Logs the real error on the server and gives the browser a short safe message (no internals)."""
    import traceback
    print(f"[{where}] {type(e).__name__}: {e}")
    traceback.print_exc()
    return jsonify({"error": "Data is not available right now. Please try again in a moment."}), 502


@app.route("/signal", methods=["GET"])
@limiter.limit("30 per minute", key_func=_rate_key)
def signal_endpoint():
    bad = _members_only()
    if bad:
        return bad
    coin = _clean_coin(request.args.get("coin"))
    timeframe = _clean_timeframe(request.args.get("timeframe"))
    if not coin or not timeframe:
        return jsonify({"error": "Unknown coin or timeframe."}), 400
    if request.args.get("run") == "1":      # the Pro terminal's analysis (opening it or "Run analysis"), for the admin panel
        _admin_tracking.count_analysis(session.get("user_id"))
    orderbook = request.args.get("orderbook", "true").lower() != "false"

    # Forex pairs have no free order-book/funding/OI source (that's
    # crypto-exchange-only data) - so those channels are force-skipped
    # for forex and generate_signal() falls back to its price-action-only
    # channels (RSI/MACD, HMM regime, Hawkes+Bayesian verdict, etc.),
    # same as when a user manually turns "orderbook" off for a crypto pair.
    if _is_forex_pair(coin):
        orderbook = False

    key = (coin, timeframe, orderbook)
    hit = _SIGNAL_RESPONSE_CACHE.get(key)
    if hit and time.time() - hit[0] < _SIGNAL_RESPONSE_TTL:
        return jsonify(hit[1])
    # The analysis (HMM + forest fits) takes a while: when many users open the same coin at once, one of them
    # runs it and the others wait for that result instead of each running it.
    with _flight_lock(("signal",) + key):
        hit = _SIGNAL_RESPONSE_CACHE.get(key)
        if hit and time.time() - hit[0] < _SIGNAL_RESPONSE_TTL:
            return jsonify(hit[1])
        try:
            df = get_candles(symbol=coin, timeframe=timeframe)
            result = generate_signal(df, symbol=coin, include_orderbook=orderbook)
            result["coin"] = coin
            result["timeframe"] = timeframe
            _cache_signal_result(coin, result)
            _SIGNAL_RESPONSE_CACHE[key] = (time.time(), result)
            if len(_SIGNAL_RESPONSE_CACHE) > 300:
                _SIGNAL_RESPONSE_CACHE.clear()
            return jsonify(result)
        except Exception as e:
            return _data_error("signal", e)


# /signal runs ~27 analysis channels (order book, HMM, ...). Many users and the
# dashboard's polling would otherwise recompute them every few seconds.
_SIGNAL_RESPONSE_CACHE = {}
_SIGNAL_RESPONSE_TTL = 30
_PRICE_CACHE = {}


def _live_price_cached(symbol, ttl=10):
    hit = _PRICE_CACHE.get(symbol)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        price = float(get_live_price(symbol))
    except Exception:
        return hit[1] if hit else None
    _PRICE_CACHE[symbol] = (time.time(), price)
    return price


@app.route("/api/engine", methods=["GET"])
@limiter.limit("120 per minute", key_func=_rate_key)
def engine_endpoint():
    """Light endpoint for the dashboard: the v3 engine's state for one symbol
    (active trade with live progress, or WAIT with lean/closeness), plus a
    plain-language market brief. Forex gets the brief and chart only."""
    if "user_id" not in session:                      # signal levels are for members
        return jsonify({"ok": False, "error": "Please log in."}), 401
    coin = _clean_coin(request.args.get("coin"))
    if not coin:
        return jsonify({"ok": False, "error": "Unknown coin or pair."}), 400
    price = _live_price_cached(coin)
    other = _other_active(coin, price)
    if _is_forex_pair(coin):
        try:
            brief = signal_engine.brief_for(get_signal_engine(), coin)
            err = None
        except Exception as e:
            print(f"[engine] forex brief failed for {coin}: {type(e).__name__}: {e}")
            brief, err = None, "Forex data is not available right now."
        return jsonify(_jsonable({"ok": True, "coin": coin, "asset": "forex", "price": price, "brief": brief,
                                  "error": err, "engine": None, "other_active": other}))
    eng = engine_signal(coin)
    if eng.get("active"):
        eng["progress"] = signal_engine.progress(
            {k: (float(v) if k in ("entry", "stop_loss", "take_profit") else v) for k, v in eng["active"].items()},
            price if price is not None else eng.get("last_close"))
    return jsonify(_jsonable({"ok": True, "coin": coin, "asset": "crypto", "price": price, "brief": eng.get("brief"),
                              "engine": eng, "test": signal_engine.test_stats(), "error": eng.get("error"),
                              "tested": coin in signal_engine.signal_coins(), "other_active": other}))


def _other_active(coin, price=None):
    """Active signals of the other streams (15m / 1h, and forex 4h) for this symbol, newest timeframe first,
    so the dashboard shows a live trade instead of 'Wait' when any stream has one."""
    try:
        import signal_hub
        rows = [r for r in signal_hub.active_for(coin) if not ((r.get("market") or "crypto") == "crypto"
                                                                and (r.get("timeframe") or "4h") == "4h")]
        order = {"4h": 0, "1h": 1, "15m": 2}
        rows.sort(key=lambda r: (order.get(r.get("timeframe") or "4h", 3), -(signal_hub._parse(r["bar_time"]) or _dt.min).timestamp()))
        return [signal_hub.signal_json(r, price) for r in rows[:3]]
    except Exception:
        return []


@app.route("/coins", methods=["GET"])
@limiter.limit("60 per minute", key_func=_rate_key)
def available_coins():
    # Grouped by asset type for the picker's Forex/Crypto tabs. Old shape
    # (a flat list) is still available at ?flat=true for any caller that
    # relied on the previous response format.
    if request.args.get("flat", "").lower() == "true":
        return jsonify(AVAILABLE_COINS)
    return jsonify({"crypto": AVAILABLE_COINS, "forex": FOREX_PAIRS})


# ============================================================
# NEW: /ticker  -->  homepage "Awaiting Analysis" strip ke liye
# chand top coins ka live last price + 24h % change deta hai.
# Display-only hai, /signal verdict logic ko bilkul touch nahi karta.
# ============================================================
TICKER_SYMBOLS = [
    "BTC/USDT", "ETH/USDT", "SOL/USDT", "XRP/USDT",
    "ADA/USDT", "DOT/USDT", "XLM/USDT", "DOGE/USDT",
]


@app.route("/ticker", methods=["GET"])
@limiter.limit("60 per minute", key_func=_rate_key)
def ticker_strip():
    bad = _members_only()
    if bad:
        return bad
    try:
        # one exchange call every 5 seconds for ALL users (not one per user per poll)
        tickers = _shared(("ticker",), 5, lambda: exchange.fetch_tickers(TICKER_SYMBOLS), stale_ok=60)
        out = []
        for sym in TICKER_SYMBOLS:
            t = tickers.get(sym)
            if not t:
                continue
            out.append({
                "symbol": sym.split("/")[0],
                "last": t.get("last"),
                "changePercent": t.get("percentage"),
            })
        return jsonify(out)
    except Exception as e:
        return _data_error("ticker", e)


# ============================================================
# /market-pulse: the price strip on the home page and in the terminal.
# Public and read-only: coin names, last price and 24h change, plus a 24-hour price line per coin. A visitor can see
# the market before signing up. It shares the /ticker cache above and keeps each 24-hour line for 5 minutes, so a
# thousand visitors cost the same few exchange calls as one.
# ============================================================
@app.route("/market-pulse", methods=["GET"])
@limiter.limit("30 per minute", key_func=_rate_key)
def market_pulse():
    try:
        tickers = _shared(("ticker",), 5, lambda: exchange.fetch_tickers(TICKER_SYMBOLS), stale_ok=60)
    except Exception as e:
        return _data_error("market-pulse", e)
    items = []
    for sym in TICKER_SYMBOLS:
        t = tickers.get(sym)
        if not t or not isinstance(t.get("last"), (int, float)):
            continue
        items.append({"symbol": sym.split("/")[0], "pair": sym, "last": t["last"], "changePercent": t.get("percentage")})
    return jsonify({"items": items, "source": "OKX", "ts": int(time.time())})


def _pulse_line(sym):
    df = get_candles(symbol=sym, timeframe="1h", limit=24)
    return [_sig(x, 8) for x in df["close"].tail(24).tolist()]


@app.route("/market-pulse/lines", methods=["GET"])
@limiter.limit("10 per minute", key_func=_rate_key)
def market_pulse_lines():
    from concurrent.futures import ThreadPoolExecutor

    def one(sym):
        try:
            return sym.split("/")[0], _shared(("pulse-line", sym), 300, lambda: _pulse_line(sym), stale_ok=3600)
        except Exception:
            return sym.split("/")[0], None

    with ThreadPoolExecutor(max_workers=4) as pool:
        pairs = list(pool.map(one, TICKER_SYMBOLS))
    return jsonify({"lines": {k: v for k, v in pairs if v}, "hours": 24})


# ============================================================
# NEW (v7): /candles  -->  "LIVE CHART" tab ke liye OHLCV series
#
# Frontend har chand second baad (poll) chhote limit ke sath is
# endpoint ko dobara call karta hai taake chart ka AAKHRI candle aur
# current price update hote rahein - is tarah "live" feel milti hai.
# Note: ye ek naya display-only endpoint hai, /signal ke verdict
# logic ko bilkul touch nahi karta.
# ============================================================
def _sig(x, digits=10):
    """A price rounded to `digits` significant digits (not a fixed number of decimals)."""
    x = float(x)
    return float(f"{x:.{digits}g}") if x else 0.0


@app.route("/candles", methods=["GET"])
@limiter.limit("240 per minute", key_func=_rate_key)
def candles_endpoint():
    bad = _members_only()
    if bad:
        return bad
    coin = _clean_coin(request.args.get("coin"))
    timeframe = _clean_timeframe(request.args.get("timeframe"))
    if not coin or not timeframe:
        return jsonify({"error": "Unknown coin or timeframe."}), 400
    try:
        limit = int(request.args.get("limit", 200))
    except ValueError:
        limit = 200
    limit = max(2, min(limit, 1000))

    # infinite scroll-back: frontend sends the oldest candle time it
    # already has as `before` (unix seconds) and we page further into
    # the past from there instead of always returning the latest window.
    # market_tools.candles_before() fills the whole window right up to
    # `before` (exchanges cap one request, OKX history at 100 candles,
    # which used to leave holes) and steps over empty windows.
    before = request.args.get("before")
    before_ts = None
    if before:
        try:
            before_ts = int(before)
        except ValueError:
            before_ts = None

    try:
        # Shared by all users: the live chart polls this every 3-5 seconds, so without this every open chart
        # would call the exchange that often. Polls (a few candles) share a 2 s copy, full loads a 10 s copy,
        # older history (it never changes) a 2 minute copy.
        if before_ts is not None:
            from market_tools import candles_before
            df = _shared(("candles-before", coin, timeframe, limit, before_ts), 120,
                         lambda: candles_before(get_candles, coin, timeframe, limit, before_ts,
                                                TIMEFRAME_SECONDS.get(timeframe, 3600)), stale_ok=120)
        else:
            df = _shared(("candles", coin, timeframe, limit), 2 if limit <= 5 else 10,
                         lambda: get_candles(symbol=coin, timeframe=timeframe, limit=limit), stale_ok=30)

        if df.empty:
            # no more history available further back — let the frontend
            # know cleanly instead of erroring out.
            return jsonify({
                "coin": coin, "timeframe": timeframe, "candles": [],
                "last_price": None, "change_pct": 0.0,
                "server_time": int(time.time()),
            })

        # prices keep 10 significant digits: a fixed 8 decimals flattened the candles of very cheap coins
        # (PEPE, BONK, SHIB ~0.00001) into blocks and dashes
        candles = [
            {
                "time": int(row.timestamp.timestamp()),
                "open": _sig(row.open),
                "high": _sig(row.high),
                "low": _sig(row.low),
                "close": _sig(row.close),
                "volume": round(float(row.volume), 8),
            }
            for row in df.itertuples()
        ]
        last_price = float(df["close"].iloc[-1])
        prev_price = float(df["close"].iloc[-2]) if len(df) > 1 else last_price
        change_pct = round(((last_price - prev_price) / prev_price) * 100, 3) if prev_price else 0.0

        return jsonify({
            "coin": coin,
            "timeframe": timeframe,
            "candles": candles,
            "last_price": _sig(last_price),
            "change_pct": change_pct,
            "server_time": int(time.time()),
        })
    except Exception as e:
        return _data_error("candles", e)


# ============================================================
# NEW (v8): /liquidity  -->  "LIQUIDITY SCANNER" tab (Ch.19-27) ke liye
#
# Ye endpoint /signal se ALAG rakha gaya hai jaan-boojh kar: /signal
# heavy hai (HMM fit + RandomForest fit har baar), jabke ye endpoint
# har ~12-15 sec par frontend se auto-poll ho sakta hai taake scanner
# "dynamic"/live mehsoos ho, bina baar-baar poore 19-channel analysis
# ko dobara chalaye. Verdict/confidence logic ko bilkul touch nahi karta.
#
# PATCH: har sub-calculation ab apne alag try/except mein hai (jaisa
# generate_signal() mein pehle se ho raha tha) - taake ek panel ka
# fail hona poore route ko 400 na de de. Sirf candle-fetch fail hone
# par (invalid coin/timeframe) 400 aata hai, aur us waqt exact wajah
# error message mein saaf batayi jati hai.
# ============================================================
@app.route("/liquidity", methods=["GET"])
@limiter.limit("30 per minute", key_func=_rate_key)
def liquidity_endpoint():
    bad = _members_only()
    if bad:
        return bad
    coin = _clean_coin(request.args.get("coin"))
    timeframe = _clean_timeframe(request.args.get("timeframe"))
    if not coin or not timeframe:
        return jsonify({"error": "Unknown coin or timeframe."}), 400

    try:
        df = get_candles(symbol=coin, timeframe=timeframe, limit=120)
        float(df["close"].iloc[-1])
    except Exception as e:
        return _data_error("liquidity", e)

    return jsonify(build_liquidity_payload(coin, timeframe, df=df))


def build_liquidity_payload(coin, timeframe="1h", df=None, order_book=None, trades=None):
    """Everything the liquidity cards show (Ch.19-27) for one coin, as a dict.
    Used by /liquidity (Pro terminal tab) and by the Liquidity scanner page
    (market_tools.py), which passes the candles, a deeper order book and the
    latest trades it already fetched, so nothing is fetched twice. Each part
    fails on its own (None/error shape); only missing candles raise."""
    is_forex = _is_forex_pair(coin)
    if df is None:
        df = get_candles(symbol=coin, timeframe=timeframe, limit=120)
    current_price = float(df["close"].iloc[-1])

    # Forex: no free order book source, so `ob` stays empty and every
    # order-book-dependent block below (each already in its own
    # try/except) degrades to its error/None shape instead of crashing.
    # The price-action parts (sweep detector, CVD, jump/CUSUM) still run
    # normally off `df`, so the main Liquidity Sweep Scanner visual and
    # a few of the extra cards keep working for forex too.
    if is_forex:
        ob = {"bids": [], "asks": [], "error": "order book not available for forex"}
    elif order_book is not None:
        ob = _clean_order_book(order_book)
    else:
        try:
            ob = _clean_order_book(exchange.fetch_order_book(coin, limit=50))
        except Exception as e:
            import traceback
            traceback.print_exc()
            ob = {"bids": [], "asks": [], "error": str(e)}

    try:
        sweep_data = liquidity_sweep_detector(df)
    except Exception as e:
        sweep_data = {"liquidity_sweep_detected": None, "error": str(e)}

    try:
        buying_pressure, selling_pressure = hawkes_pressure(df)
    except Exception as e:
        buying_pressure, selling_pressure = None, None

    try:
        ofi_data = order_flow_imbalance(coin, snapshot_gap_sec=0.6)
    except Exception as e:
        ofi_data = {"ofi_score": None, "error": str(e)}

    try:
        depth_data = order_book_depth_profile(coin, depth=20, order_book=ob)
    except Exception as e:
        depth_data = {"depth_slope": None, "wall_bias": None, "error": str(e)}

    try:
        vpin_data = vpin_toxicity(coin, trades=trades)
    except Exception as e:
        vpin_data = {"vpin_score": None, "error": str(e)}

    try:
        jump_data = jump_diffusion_detector(df)
    except Exception as e:
        jump_data = {"jump_detected": None, "error": str(e)}

    try:
        cusum_data = cusum_structural_break(df)
    except Exception as e:
        cusum_data = {"structural_break": None, "error": str(e)}

    try:
        cvd_data = cvd_volume_delta(df)
    except Exception as e:
        cvd_data = {"cvd": None, "trend": None, "series": [], "error": str(e)}

    try:
        funding_data = funding_open_interest(coin)
    except Exception as e:
        funding_data = {"available": False, "error": str(e)}

    try:
        magnet_target = liquidity_magnet_and_target(current_price, ob, sweep_data=sweep_data)
    except Exception as e:
        magnet_target = {"magnet": None, "likely_target": None, "error": str(e)}

    try:
        strength_data = market_strength_score(
            buying_pressure, selling_pressure,
            ofi_data.get("ofi_score"), depth_data.get("depth_slope"), vpin_data.get("vpin_score"),
        )
    except Exception as e:
        strength_data = {"score": None, "label": None, "error": str(e)}

    try:
        trap_squeeze_data = trap_and_squeeze_risk(sweep_data, ofi_data, depth_data, funding_data)
    except Exception as e:
        trap_squeeze_data = {"bull_trap": 0, "bear_trap": 0, "short_squeeze": 0, "long_squeeze": 0, "error": str(e)}

    try:
        zones = liquidity_target_zones(ob, current_price)
    except Exception as e:
        zones = []

    try:
        spoof_data = possible_spoofing_detector(coin, ob)
    except Exception as e:
        spoof_data = {"available": False, "spoof_detected": False, "error": str(e)}

    try:
        crash_data = market_crash_risk(jump_data, cusum_data, vpin_data, ofi_data, sweep_data, cvd_data)
    except Exception as e:
        crash_data = {"score": None, "label": None, "factors": [], "error": str(e)}

    return {
        "coin": coin,
        "last_price": round(current_price, 6),
        "liquidity_sweep": sweep_data,
        "magnet": magnet_target.get("magnet"),
        "likely_target": magnet_target.get("likely_target"),
        "market_strength": strength_data,
        "possible_spoofing": spoof_data,
        "trap_squeeze": trap_squeeze_data,
        "liquidity_zones": zones,
        "funding_open_interest": funding_data,
        "cvd": cvd_data,
        "crash_risk": crash_data,
        "server_time": int(time.time()),
    }


# ============================================================
# AUTO-TRADE BOT (Binance) - autotrade.py
# Real Binance orders driven by SignalX signals (Demo + Live accounts).
# Signal functions are injected here to avoid a circular import. The
# background engine takes a MySQL GET_LOCK so only ONE engine runs across
# workers/instances (never duplicate orders).
# ============================================================
from autotrade import autotrade_bp, init_autotrade
app.register_blueprint(autotrade_bp)
limiter.limit("120 per minute")(autotrade_bp)
init_autotrade(
    app,
    get_candles=get_candles,
    generate_signal=generate_signal,
    data_exchange=exchange,
    available_coins=AVAILABLE_COINS,
    engine_signal=engine_signal,
)


# ============================================================
# DEMO TRADING (paper trading) - papertrade.py
# Server-side practice exchange: virtual USDT account, spot + futures,
# limit / stop / trailing orders, TP/SL, fees, funding, liquidation,
# journal and performance stats. Uses the same OKX public prices as the
# charts. Its background engine also takes a MySQL GET_LOCK, so only one
# engine runs across workers/instances.
# ============================================================
from papertrade import paper_bp, init_papertrade
app.register_blueprint(paper_bp)
limiter.limit("300 per minute")(paper_bp)
init_papertrade(app, available_coins=AVAILABLE_COINS)


# ============================================================
# SIGNALS BOARD + SIGNAL ALERTS - signalboard.py
# Reads signal engine v3 for every crypto coin after each 4h close,
# stores every NEW signal once and notifies subscribed users (bell +
# optional email). Page: /signals (login required).
# ============================================================
from signalboard import signalboard_bp, init_signalboard, board_rows as _board_rows
from mailer import send_email as _send_email
import telegram_bot
app.register_blueprint(signalboard_bp)
limiter.limit("60 per minute")(signalboard_bp)
# Telegram alerts (telegram_bot.py): on only when TELEGRAM_BOT_TOKEN is set in Railway Variables.
app.register_blueprint(telegram_bot.telegram_bp)
limiter.limit("120 per minute")(telegram_bot.telegram_bp)


def _ticker_prices(symbols):
    tickers = exchange.fetch_tickers(list(symbols))
    return {s: float(t["last"]) for s, t in tickers.items() if t and t.get("last")}


init_signalboard(app, engine_signal=engine_signal, coins=[c for c in AVAILABLE_COINS if not _is_forex_pair(c)],
                 prices=_ticker_prices, send_email=_send_email, telegram=telegram_bot.notify_users)
telegram_bot.init_telegram(app, board_rows=_board_rows)

# ============================================================
# SIGNAL STREAMS - signal_hub.py + streams.py
# 15m / 1h / 4h signals for crypto and forex (each stream separate), the
# tracker that records every signal's real result, and the signals API.
# ============================================================
import signal_hub
from signal_hub import hub_bp
app.register_blueprint(hub_bp)
limiter.limit("60 per minute")(hub_bp)


def _stream_candles(symbol, timeframe, limit, since=None):
    """Candles for the signal streams (forex waits for a free Twelve Data slot instead of failing)."""
    if _is_forex_pair(symbol):
        import forex_data
        return forex_data.get_candles(symbol, timeframe=timeframe, limit=limit, since=since, wait=50)
    return get_candles(symbol, timeframe=timeframe, limit=limit, since=since)


def _hub_forex_price(symbol):
    try:
        return _live_price_cached(symbol)
    except Exception:
        return None


# ============================================================
# NEWS + ECONOMIC CALENDAR - news.py (licensed APIs + RSS only).
# /news (calendar + news), /news/<slug> (own articles), /admin/news.
# High-impact events pause new forex signals for that currency.
# ============================================================
import news
app.register_blueprint(news.news_bp)
limiter.limit("120 per minute")(news.news_bp)
news.init_news(app, is_admin=lambda: _is_admin())

signal_hub.init_hub(app, get_candles=_stream_candles, notify=__import__("signalboard").notify,
                    crypto_prices=_ticker_prices, forex_price=_hub_forex_price, is_admin=lambda: _is_admin(),
                    blocked=news.blackout_reason, news_for=news.upcoming_for_symbol)

# Premium chart workspace - premium_chart.py (/premium-chart), opened by the "Premium chart Access" button (free
# for every member right now): 16 charts per tab, custom / second / tick intervals, range and price-based charts,
# bar replay, spread charts, CSV export and the bond screener (bonds.py). The workspace polls a few light
# endpoints (one shared price feed for all its charts), so its per-member limit is higher than the other pages'.
import premium_chart
from market_tools import fetch_tickers as _all_tickers   # one exchange call for every coin's price
app.register_blueprint(premium_chart.premium_bp)
limiter.limit("600 per minute", key_func=_rate_key)(premium_chart.premium_bp)
premium_chart.init_premium(app, exchange=exchange, get_candles=get_candles, clean_coin=_clean_coin,
                           is_forex=_is_forex_pair, tickers=_all_tickers,
                           forex_price=lambda s: _live_price_cached(s, ttl=20))

# ============================================================
# PRO INSIGHTS - insights.py (/pro-insights): the ten things a professional checks - funding / open interest, spread and
# slippage, signals that move together, position size, confidence range, results by market condition and session,
# live record against the test, events, losing streaks.
# ============================================================
import insights
insights.init_insights(
    app, get_candles=_stream_candles, funding=funding_open_interest,
    order_book=lambda sym: exchange.fetch_order_book(sym, limit=50),
    calendar=news.calendar,
    calendar_status=lambda: dict(news._status.get("calendar") or {}, configured=news.calendar_provider() is not None))
limiter.limit("60 per minute")(insights.insights_bp)

# ============================================================
# SITE-WIDE AI ASSISTANT - site_assistant.py (chat widget on every main page)
# Claude API (ANTHROPIC_API_KEY, server side), streaming, live context.
# ============================================================
import site_assistant


def _assistant_context(page=None, signal_id=None, symbol=None):
    """Live data for the assistant. Signal levels are members-only, so visitors get results and news only."""
    from datetime import datetime as _d, timedelta as _td
    now = _d.utcnow().replace(microsecond=0)
    ctx = {"now": now.isoformat() + "Z", "page": page, "symbol": symbol}
    member = bool(session.get("user_id"))
    if member:
        try:
            if signal_id:
                ctx["viewing_signal"] = signal_hub.signal_by_id(int(signal_id))
            rows, _n = signal_hub.list_signals(status="active", sort="newest", per_page=8)
            ctx["active_signals"] = [signal_hub.signal_json(r) for r in rows]
        except Exception as e:
            print(f"[assistant] signals context failed: {e}")
    stats = []
    for key in signal_hub.enabled_streams():
        m, tf = key.split("_")
        try:
            st = signal_hub.stream_stats(m, tf) if member else {"windows": {}}
            mt = signal_hub.model_test(m, tf) or {}
            stats.append({"market": m, "timeframe": tf, "windows": st.get("windows"), "test": mt.get("holdout") or {}})
        except Exception:
            continue
    ctx["stream_stats"] = stats
    try:
        ctx["next_events"] = [e for e in news.calendar(now, now + _td(days=3), impacts=["high"])][:6]
        items, _n = news.list_news(per_page=6)
        ctx["headlines"] = items
    except Exception as e:
        print(f"[assistant] news context failed: {e}")
    return ctx


app.register_blueprint(site_assistant.assistant_bp)
limiter.limit("20 per minute")(site_assistant.assistant_bp)
site_assistant.init_site_assistant(app, context=_assistant_context)

# The auto-trade bot takes the site's signals from the hub (every stream, both markets).
import autotrade as _autotrade
_autotrade._hooks.update({"signal_feed": signal_hub.bot_feed, "signal_get": signal_hub.signal_by_id,
                          "forex_price": _hub_forex_price})


# Admin panel (/admin, admin_panel.py) and the records it shows (admin_tracking.py): activity log, online members
# (heartbeat from static/presence.js), visitors, analyses, subscriptions and verified payments. Only the emails in
# ADMIN_EMAILS can open it (checked on the server for every page and API call).
import admin_tracking as _admin_tracking
_admin_tracking.init_tables()
app.register_blueprint(_admin_tracking.tracking_bp)
limiter.limit("20 per minute", key_func=_rate_key)(_admin_tracking.tracking_bp)
app.after_request(_admin_tracking.after_request)
import admin_panel as _admin_panel
app.register_blueprint(_admin_panel.admin_bp)
limiter.limit("240 per minute", key_func=_rate_key)(_admin_panel.admin_bp)


# ============================================================
# TRACK RECORD + PUBLIC PAGES + SEO
# trackrecord.py records every LONG/SHORT the engine gives on a fixed
# coin list (live) and replays the same rule over history (walk-forward
# backtest). It uses the same signal engine instance as /signal
# (signal_engine.py v2). /track-record is login-only until the env var
# TRACK_RECORD_PUBLIC=on is set.
# ============================================================
import re as _re
from datetime import datetime as _dt
from trackrecord import track_bp, init_trackrecord, is_public as _track_public
app.register_blueprint(track_bp)
limiter.limit("60 per minute")(track_bp)
init_trackrecord(app, get_candles=get_candles, engine=get_signal_engine(), available_coins=AVAILABLE_COINS,
                 is_admin=lambda: _is_admin())

# Strategies page: well-known strategies backtested every day on real candles ("By Signals FM") and
# strategies shared by users ("By a user", not tested) - strategies.py + strategy_library.py
from strategies import strategies_bp, init_strategies, sitemap_paths as _strategy_paths
app.register_blueprint(strategies_bp)
limiter.limit("60 per minute")(strategies_bp)
init_strategies(app, get_candles=lambda **kw: _stream_candles(**kw), is_admin=lambda: _is_admin())


def _signal_check():
    """What the tested crypto models check, in the landing page's words ("102 crypto coins every 15 minutes, every hour
    and every 4 hours"), for the app guide. Built from the streams that run, so the guide cannot go stale when a stream
    or the coin list changes. Empty when unknown (the guide then keeps its own wording)."""
    try:
        tfs = [k.split("_", 1)[1] for k in signal_hub._tested_keys() if k.startswith("crypto_")]
        n = {tf: len(_markets.stream_coins("crypto", tf)) for tf in ("15m", "1h", "4h") if tf in tfs}
    except Exception:
        return ""
    if not n:
        return ""
    words = {"15m": "every 15 minutes", "1h": "every hour", "4h": "every 4 hours"}
    if len(set(n.values())) == 1:
        ev = [words[t] for t in ("15m", "1h", "4h") if t in n]
        return f"{max(n.values())} crypto coins " + ((", ".join(ev[:-1]) + " and " + ev[-1]) if len(ev) > 1 else ev[0])
    # streams that check different coin lists: the widest one first, then how many of those each other one checks
    order = sorted(n, key=lambda t: (-n[t], ("4h", "1h", "15m").index(t)))
    rest = [f"{n[t]} of them {words[t]}" for t in order[1:]]
    return f"{n[order[0]]} crypto coins {words[order[0]]}, and " + " and ".join(rest) + " too"


def _site_globals():
    ga = (os.environ.get("GA_MEASUREMENT_ID") or "").strip()
    email = (os.environ.get("SUPPORT_EMAIL") or "").strip()
    site = (os.environ.get("SITE_URL") or "").strip().rstrip("/")
    return {
        "track_record_public": _track_public(),
        "ga_measurement_id": ga if _re.fullmatch(r"G-[A-Z0-9]{4,20}", ga) else "",
        "support_email": email if _re.fullmatch(r"[^@\s<>\"']+@[^@\s<>\"']+\.[A-Za-z]{2,}", email) else "",
        "site_url": site if _re.fullmatch(r"https?://[A-Za-z0-9.\-:]+", site) else "",
        "current_year": _dt.utcnow().year,
        "is_admin": _is_admin(),
        "signal_check": _signal_check(),
    }


def _is_admin():
    """True for the site owner: their login email is listed in ADMIN_EMAILS (comma-separated, Railway Variables)."""
    from flask import session as _session
    email = (_session.get("email") or "").strip().lower()
    admins = {e.strip().lower() for e in (os.environ.get("ADMIN_EMAILS") or "").split(",") if e.strip()}
    return bool(email) and email in admins


app.context_processor(_site_globals)


# Email delivery check for the admin (a box on /admin/news): which email service is set up, how the last email went,
# and a test email to the admin's own address. Railway Hobby / Trial block SMTP, so a missing reset email shows here.
import mailer as _mailer  # noqa: E402


@app.route("/api/admin/mail-status", methods=["GET"])
def admin_mail_status():
    if not _is_admin():
        return jsonify({"ok": False, "error": "Only the site admin can do this."}), 403
    return jsonify(dict(_mailer.status(), ok=True, gmail_message=session.pop("gmail_connect_msg", None)))


@app.route("/admin/mail/gmail/connect", methods=["GET"])
@limiter.limit("10 per hour")
def admin_gmail_connect():
    """Starts "Connect Gmail": Google's page, then back to the Google login's return address (already registered
    with Google), where oauth.py finishes it. The site then sends its emails from that Gmail (mailer.py)."""
    if not session.get("user_id"):
        return redirect("/login")
    if not _is_admin():
        return _error_page(404)
    if not _mailer.gmail_available():
        session["gmail_connect_msg"] = {"ok": False, "text": "Connect Gmail needs the Google login settings "
                                        "GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in the Railway variables."}
        return redirect("/admin/news?gmail=failed")
    redirect_uri = url_for("oauth.google_callback", _external=True)
    state = _secrets.token_urlsafe(24)
    session["gmail_connect"] = {"state": state, "email": (session.get("email") or "").strip().lower(),
                                "redirect_uri": redirect_uri, "at": int(time.time())}
    return redirect(_mailer.gmail_auth_url(redirect_uri, state))


@app.route("/api/admin/mail/gmail/disconnect", methods=["POST"])
def admin_gmail_disconnect():
    if not _is_admin():
        return jsonify({"ok": False, "error": "Only the site admin can do this."}), 403
    try:
        _mailer.gmail_disconnect()
    except Exception as e:
        return jsonify({"ok": False, "error": f"Gmail could not be disconnected: {e}"}), 500
    return jsonify(dict(_mailer.status(), ok=True))


@app.route("/api/admin/mail-test", methods=["POST"])
@limiter.limit("5 per 10 minutes")
def admin_mail_test():
    if not _is_admin():
        return jsonify({"ok": False, "error": "Only the site admin can do this."}), 403
    to = (session.get("email") or "").strip()
    from auth import _email_html
    html = _email_html("Test email", "<p style=\"margin:0\">This test email came from the Signals FM admin page. "
                                     "If you can read it, sign-up links, password resets and signal alerts reach "
                                     "your members too.</p>", "Open Signals FM", _site_base() + "/", "")
    sent = _mailer.send_email(to, "Signals FM test email", html)
    st = _mailer.status()
    if not sent:
        return jsonify(dict(st, ok=False, error="Not sent: " + (st["last"]["error"] or "unknown error"))), 502
    return jsonify(dict(st, ok=True, sent_to=to))


# Friendly error pages (website design + a way back) instead of the plain "Internal Server Error" page.
# API calls (/api/...) get a short JSON error, so the pages' own scripts can show it.
_ERRORS = {
    404: ("Page not found", "This page does not exist or has moved. Check the address, or start again from the home page."),
    429: ("Too many requests", "You did that a lot of times in a short while. Please wait a minute and try again."),
    500: ("Something went wrong", "Sorry, this page hit an error on our side. Please try again in a minute. "
                                  "If it keeps happening, tell us on the contact page."),
}


def _error_page(code):
    from flask import jsonify as _jsonify
    title, text = _ERRORS[code]
    if request.path.startswith("/api/") or request.path.startswith("/telegram/"):
        return _jsonify({"ok": False, "error": title + ". " + text}), code
    try:
        return render_template("message.html", title=title, text=text, action_href="/", action_text="Go to the home page",
                               second_href="/contact", second_text="Contact us"), code
    except Exception:
        return ('<!doctype html><meta charset="utf-8"><title>Signals FM</title><body style="font-family:sans-serif;padding:40px">'
                f'<h1>{title}</h1><p>{text}</p><p><a href="/">Go to the home page</a></p>'), code


@app.errorhandler(404)
def _not_found(e):
    return _error_page(404)


@app.errorhandler(429)
def _too_many(e):
    return _error_page(429)


@app.errorhandler(500)
def _server_error(e):
    return _error_page(500)

# About, FAQ (+ glossary for the "?" buttons), Pricing and Contact pages - pages.py
from pages import pages_bp, init_pages
from mailer import send_email as _pages_send_email
app.register_blueprint(pages_bp)
limiter.limit("5 per hour", methods=["POST"])(pages_bp)     # the contact form
init_pages(app, send_email=_pages_send_email, is_admin=lambda: _is_admin())

# Live chart + Liquidity scanner as their own pages (coin switcher on each page; they no longer open
# the Pro terminal and run its full analysis first), plus the data behind them - market_tools.py
from market_tools import market_bp, init_market_tools
app.register_blueprint(market_bp)
limiter.limit("90 per minute")(market_bp)
init_market_tools(app, exchange=exchange, get_candles=get_candles, liquidity_payload=build_liquidity_payload,
                  coins=AVAILABLE_COINS, forex_pairs=FOREX_PAIRS, is_forex=_is_forex_pair)


def _site_base():
    return _site_globals()["site_url"] or request.url_root.rstrip("/")


@app.route("/tools", methods=["GET"])
def tools_page():
    return render_template("tools.html")


@app.route("/risk-disclosure", methods=["GET"])
def risk_disclosure_page():
    return render_template("risk-disclosure.html")


@app.route("/robots.txt", methods=["GET"])
def robots_txt():
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /api/",
        "Disallow: /auto-trading",
        "Disallow: /demo-trading",
        "Disallow: /reset-password",
        "Disallow: /admin",
        f"Sitemap: {_site_base()}/sitemap.xml",
    ]
    return app.response_class("\n".join(lines) + "\n", mimetype="text/plain")


@app.route("/sitemap.xml", methods=["GET"])
def sitemap_xml():
    base = _site_base()
    pages = [("/", "1.0"), ("/tools", "0.8"), ("/pricing", "0.7"), ("/faq", "0.7"), ("/about", "0.6"), ("/contact", "0.5"),
             ("/risk-disclosure", "0.4"), ("/terms", "0.3"), ("/privacy", "0.3")]
    if _track_public():
        pages.insert(1, ("/track-record", "0.9"))
    pages.insert(1, ("/news", "0.8"))
    today = _dt.utcnow().strftime("%Y-%m-%d")
    urls = "".join(f"<url><loc>{base}{path}</loc><lastmod>{today}</lastmod><priority>{prio}</priority></url>"
                   for path, prio in pages)
    try:      # published articles (news.py)
        for path, mod in news.sitemap_entries():
            urls += f"<url><loc>{base}{path}</loc><lastmod>{mod}</lastmod><priority>0.6</priority></url>"
    except Exception:
        pass
    try:      # strategy library pages (strategies.py)
        for path in _strategy_paths():
            urls += f"<url><loc>{base}{path}</loc><lastmod>{today}</lastmod><priority>0.7</priority></url>"
    except Exception:
        pass
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    return app.response_class(xml, mimetype="application/xml")


# hands freed memory back to the OS every MEMORY_TRIM_SEC seconds (all background jobs live in this process)
memtrim.start()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    # Production mein debug hamesha OFF rehna chahiye - warna crash hone par
    # poora Python code/file paths users ko dikh jate hain (security risk).
    # Local testing ke liye FLASK_DEBUG=1 environment variable set kar sakte hain.
    debug_mode = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug_mode)
