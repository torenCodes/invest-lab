"""
Underdogs — Standalone Scanner
Screens the S&P 500 for high-quality companies with temporarily beaten-up
stocks. Writes TheMarathon/data/deep_value.json.

Until Dec 31 2026 the universe was the top holdings of four ETFs. Yahoo returns
only ten per fund, so the scan chose its 12 names from about 35 mega-caps.

Run locally: python scan.py
Invoked by GitHub Actions every weekday (9:45am ET).
"""

import json
import math
import os
import sys
import time
from datetime import datetime, timezone

try:
    import requests
    import yfinance as yf
except ImportError:
    raise SystemExit("Required packages missing. Run: pip install -r requirements-scan.txt")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
from market_temperature_scan import _fetch_sp500_tickers, _json_safe  # noqa: E402

# ── Config ────────────────────────────────────────────────────────────────────
BASE_DIR       = os.path.dirname(os.path.abspath(__file__))
OUTPUT_FILE    = os.path.join(BASE_DIR, "..", "TheMarathon", "data", "deep_value.json")
INSIDER_FILE   = os.path.join(BASE_DIR, "..", "InsiderBuying", "data", "results.json")
NEXT_SCAN_INFO = "Weekdays 9:45am ET"

# Environment only — no committed fallback (see MarketDashboard/scan.py note).
FINNHUB_KEY = os.environ.get("FINNHUB_KEY", "")

# The S&P 500 lists both share classes of three companies. Keep one of each so
# the same business cannot take two of the 12 places.
SECOND_SHARE_CLASSES = {'GOOG', 'FOX', 'NWS'}

# A list built from half the index would look normal on the page, so the scan
# stops, and yesterday's list stays up, if this much of the data is missing.
MIN_UNIVERSE = 450
MIN_COVERAGE = 0.90

# Sectors that use financial scoring path
FINANCIAL_SECTORS = {'financial services', 'financials', 'finance', 'banks', 'insurance'}

# Minimum thresholds to qualify
MIN_QUALITY_SCORE   = 30
MIN_BEATEN_UP_SCORE = 20
TOP_N               = 12


# ── Universe ──────────────────────────────────────────────────────────────────

def fetch_universe():
    """S&P 500 tickers, one share class per company."""
    tickers = [t for t in _fetch_sp500_tickers() if t not in SECOND_SHARE_CLASSES]
    if len(tickers) < MIN_UNIVERSE:
        raise SystemExit(f"[scan.py] Only {len(tickers)} S&P 500 tickers found, stopping")
    return tickers


def fetch_prices(tickers):
    """{ticker: one year of daily bars}, downloaded in bulk.

    A handful of the 500 fail on most runs for no lasting reason, so whatever is
    missing gets a second try."""
    prices = {}
    for attempt in range(2):
        missing = [t for t in tickers if t not in prices]
        if not missing:
            break
        if attempt:
            print(f"[scan.py] Retrying {len(missing)} without prices...")
            time.sleep(5)
        data = yf.download(missing, period='1y', auto_adjust=True, group_by='ticker',
                           progress=False, threads=True)
        found = set(data.columns.get_level_values(0))
        for t in missing:
            if t in found:
                bars = data[t].dropna(subset=['Close'])
                if len(bars) >= 50:
                    prices[t] = bars
    if len(prices) < MIN_COVERAGE * len(tickers):
        raise SystemExit(f"[scan.py] Prices for only {len(prices)} of {len(tickers)}, stopping")
    return prices


def fetch_info(ticker_sym):
    """Company fundamentals, or None after three tries. The waits are long
    enough for Yahoo's rate limit to ease."""
    for wait in (10, 30, 0):
        try:
            info = yf.Ticker(ticker_sym).info
            if info and info.get('marketCap'):
                return info
            problem = "no market cap"
        except Exception as e:
            problem = str(e)[:80]
        time.sleep(wait)
    print(f"  [{ticker_sym}] info err: {problem}")
    return None


def fetch_fundamentals(tickers):
    """{ticker: info}, one request at a time. Four at once got refused by Yahoo
    in testing; the Insider scan reads about 390 a day at this pace."""
    infos, failed = {}, 0
    for i, t in enumerate(tickers, 1):
        info = fetch_info(t)
        if info:
            infos[t] = info
        else:
            failed += 1
            if failed > (1 - MIN_COVERAGE) * len(tickers):
                raise SystemExit(f"[scan.py] {failed} of the first {i} companies have no "
                                 f"fundamentals, stopping")
        if i % 50 == 0:
            print(f"  Progress: {i}/{len(tickers)}...")
        time.sleep(0.5)
    return infos


# ── Quality Scoring ───────────────────────────────────────────────────────────

def score_quality(info):
    """Standard quality score for non-financial companies (0-85).

    The other 15 points used to reward ETF membership. With only each fund's top
    ten visible, that scored size rather than quality."""
    pts = 0

    # Gross margin (20 pts)
    gm = info.get('grossMargins')
    if gm is not None:
        if gm >= 0.60:   pts += 20
        elif gm >= 0.40: pts += 12
        elif gm >= 0.25: pts += 6

    # Operating margin (20 pts)
    om = info.get('operatingMargins')
    if om is not None:
        if om >= 0.20:   pts += 20
        elif om >= 0.12: pts += 12
        elif om >= 0.05: pts += 6

    # ROE — yfinance returnOnEquity is a decimal (15 pts)
    roe = info.get('returnOnEquity')
    if roe is not None:
        if roe >= 0.20:   pts += 15
        elif roe >= 0.12: pts += 8

    # Revenue growth YoY (12 pts)
    rg = info.get('revenueGrowth')
    if rg is not None:
        if rg >= 0.15:   pts += 12
        elif rg >= 0.08: pts += 7
        elif rg >= 0.03: pts += 3

    # Free cash flow positive (10 pts)
    fcf = info.get('freeCashflow')
    if fcf is not None and fcf > 0:
        pts += 10

    # Debt to equity — yfinance returns as ratio×100 (e.g. 50 = 0.5×) (8 pts)
    de = info.get('debtToEquity')
    if de is not None:
        if de < 50:    pts += 8   # < 0.5×
        elif de < 150: pts += 4   # < 1.5×

    return min(pts, 100)


def score_quality_financial(info):
    """Quality score for financial-sector companies — ROE-primary path (0-90)."""
    pts = 0

    # ROE — primary signal for financials (30 pts)
    roe = info.get('returnOnEquity')
    if roe is not None:
        if roe >= 0.15:   pts += 30
        elif roe >= 0.10: pts += 18
        elif roe >= 0.06: pts += 8

    # Price-to-book ratio (20 pts)
    pb = info.get('priceToBook')
    if pb is not None:
        if 1.0 <= pb <= 3.0:  pts += 20   # fair value range
        elif pb < 1.0:         pts += 12   # below book — deeply discounted
        elif pb <= 5.0:        pts += 8

    # Revenue growth (20 pts)
    rg = info.get('revenueGrowth')
    if rg is not None:
        if rg >= 0.10:   pts += 20
        elif rg >= 0.05: pts += 12
        elif rg >= 0.0:  pts += 5

    # Net income positive (15 pts)
    ni = info.get('netIncomeToCommon')
    if ni is not None and ni > 0:
        pts += 15

    # FCF positive (5 pts)
    fcf = info.get('freeCashflow')
    if fcf is not None and fcf > 0:
        pts += 5

    return min(pts, 100)


# ── Beaten-Up Scoring ────────────────────────────────────────────────────────

def calc_rsi(closes, period=14):
    """Calculate RSI from a list of closing prices using Wilder's smoothing."""
    if len(closes) < period + 1:
        return None
    try:
        deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        gains  = [d if d > 0 else 0.0 for d in deltas]
        losses = [-d if d < 0 else 0.0 for d in deltas]

        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period

        for i in range(period, len(gains)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period

        if avg_loss == 0:
            return 100.0
        rs = avg_gain / avg_loss
        return round(100 - (100 / (1 + rs)), 1)
    except Exception:
        return None


def score_beaten_up(ticker_sym, hist):
    """
    Compute beaten-up score (0-100) from one year of daily bars.
    Returns (score, signals_dict) with raw values for the frontend.
    """
    pts     = 0
    signals = {}

    try:
        closes  = list(hist['Close'])
        current = closes[-1]

        # 52-week high drawdown (30 pts)
        high_52w = max(closes)
        drawdown = (high_52w - current) / high_52w * 100
        signals['drawdown_pct'] = round(drawdown, 1)
        signals['high_52w']     = round(high_52w, 2)
        if drawdown >= 30:   pts += 30
        elif drawdown >= 20: pts += 20
        elif drawdown >= 10: pts += 10

        # 12-month change (25 pts). Was year-to-date until Dec 31 2026, which
        # reset to zero every January and wiped these points off every stock.
        year_pct = (current - closes[0]) / closes[0] * 100
        signals['change_1y_pct'] = round(year_pct, 1)
        if year_pct <= -20:   pts += 25
        elif year_pct <= -10: pts += 15
        elif year_pct <= -5:  pts += 8
        elif year_pct <= 0:   pts += 3

        # RSI 14-day (25 pts)
        rsi = calc_rsi(closes)
        signals['rsi'] = rsi
        if rsi is not None:
            if rsi < 30:   pts += 25
            elif rsi < 40: pts += 15
            elif rsi < 50: pts += 5

        # Price below 200-day MA (20 pts); fallback to 50-day for shorter histories
        if len(closes) >= 200:
            ma200 = sum(closes[-200:]) / 200
            signals['ma200'] = round(ma200, 2)
            if current < ma200:
                pts += 20
        elif len(closes) >= 50:
            ma50 = sum(closes[-50:]) / 50
            signals['ma200'] = None
            if current < ma50:
                pts += 10   # partial credit

    except Exception as e:
        print(f"  [{ticker_sym}] beaten_up err: {e}")

    return min(pts, 100), signals


# ── Recovery Bonus ────────────────────────────────────────────────────────────

def load_insider_tickers():
    """Return set of tickers with recent insider buying from InsiderBuying results.json."""
    try:
        path = os.path.abspath(INSIDER_FILE)
        if not os.path.exists(path):
            print("[insider] File not found — skipping cross-reference")
            return set()
        with open(path, 'r') as f:
            data = json.load(f)
        tickers = set()
        for key in ('cluster_buys', 'csuite_buys', 'big_money', 'recent_feed'):
            for entry in data.get(key, []):
                t = entry.get('ticker', '')
                if t:
                    tickers.add(t.upper())
        print(f"  Loaded {len(tickers)} insider tickers")
        return tickers
    except Exception as e:
        print(f"[insider] load err: {e}")
        return set()


def get_finnhub_earnings_surprise(ticker_sym):
    """Fetch most recent quarterly earnings surprise from Finnhub. Returns % surprise or None."""
    try:
        url = (
            f"https://finnhub.io/api/v1/stock/earnings"
            f"?symbol={ticker_sym}&limit=4&token={FINNHUB_KEY}"
        )
        r = requests.get(url, timeout=10)
        if r.status_code == 429:          # free tier: 60 calls a minute
            time.sleep(20)
            r = requests.get(url, timeout=10)
        if r.status_code != 200:
            return None
        data = r.json()
        if not data:
            return None
        recent   = data[0]
        actual   = recent.get('actual')
        estimate = recent.get('estimate')
        if actual is None or estimate is None or estimate == 0:
            return None
        return round((actual - estimate) / abs(estimate) * 100, 1)
    except Exception:
        return None


def score_recovery_bonus(ticker_sym, insider_tickers, hist, surprise):
    """
    Compute recovery bonus (0-30, capped). `surprise` is the latest earnings
    surprise in percent, or None.
    Returns (bonus_pts, signals_list).
    """
    pts     = 0
    signals = []

    # Insider buying cross-reference (15 pts)
    if ticker_sym.upper() in insider_tickers:
        pts += 15
        signals.append('Insider buying detected')

    # Finnhub earnings surprise (10 pts)
    if surprise is not None and surprise > 0:
        pts += 10
        signals.append(f'Earnings beat +{surprise}%')

    # Price stabilization: one-month range < 10% of low (5 pts)
    month = hist.tail(21)
    lo, hi = float(month['Low'].min()), float(month['High'].max())
    if lo > 0 and (hi - lo) / lo * 100 < 10:
        pts += 5
        signals.append('Price stabilizing')

    return min(pts, 30), signals


# ── Composite Score ───────────────────────────────────────────────────────────

def composite_score(quality, beaten_up, recovery):
    """Weighted composite: quality 45% + beaten-up 40% + recovery bonus (capped 30pts)."""
    return round(quality * 0.45 + beaten_up * 0.40 + recovery, 2)


# ── Main ──────────────────────────────────────────────────────────────────────

def build_candidate(t_sym, info, hist):
    """Score one company before its earnings check. None if it does not qualify."""
    price  = info.get('currentPrice') or info.get('regularMarketPrice')
    sector = info.get('sector', '') or ''
    if not price or price <= 0:
        return None

    is_financial = sector.lower() in FINANCIAL_SECTORS
    q_score = score_quality_financial(info) if is_financial else score_quality(info)
    b_score, b_signals = score_beaten_up(t_sym, hist)
    if q_score < MIN_QUALITY_SCORE or b_score < MIN_BEATEN_UP_SCORE:
        return None

    # Build human-readable signal strings for display
    quality_signals = []
    roe = info.get('returnOnEquity')
    if is_financial:
        if roe is not None:
            quality_signals.append(f'ROE {round(roe * 100, 1)}%')
        pb = info.get('priceToBook')
        if pb is not None:
            quality_signals.append(f'P/B {round(pb, 1)}×')
    else:
        gm = info.get('grossMargins')
        if gm is not None:
            quality_signals.append(f'Gross margin {round(gm * 100, 0):.0f}%')
        if roe is not None:
            quality_signals.append(f'ROE {round(roe * 100, 1)}%')
    rg = info.get('revenueGrowth')
    if rg is not None:
        quality_signals.append(f'Rev growth {rg * 100:+.1f}%')

    beaten_signals = []
    if b_signals.get('drawdown_pct') is not None:
        beaten_signals.append(f"{b_signals['drawdown_pct']}% off 52w high")
    if b_signals.get('change_1y_pct') is not None:
        beaten_signals.append(f"12-month {b_signals['change_1y_pct']:+.1f}%")
    if b_signals.get('rsi') is not None:
        beaten_signals.append(f"RSI {b_signals['rsi']}")

    return {
        'ticker':           t_sym,
        'name':             info.get('longName') or info.get('shortName') or t_sym,
        'sector':           sector,
        'industry':         info.get('industry', ''),
        'price':            round(float(price), 2),
        'market_cap':       info.get('marketCap'),
        'pe':               info.get('trailingPE'),
        'pb':               info.get('priceToBook'),
        'roe':              roe,
        'gross_margin':     info.get('grossMargins'),
        'revenue_growth':   rg,
        'is_financial':     is_financial,
        'quality_score':    q_score,
        'beaten_up_score':  b_score,
        'quality_signals':  quality_signals,
        'beaten_signals':   beaten_signals,
        'rsi':              b_signals.get('rsi'),
        'drawdown_pct':     b_signals.get('drawdown_pct'),
        'change_1y_pct':    b_signals.get('change_1y_pct'),
        'high_52w':         b_signals.get('high_52w'),
    }


def add_recovery(candidates, insider_tickers, prices):
    """Fill in the recovery bonus and composite, best prospects first.

    Finnhub allows 60 calls a minute, so earnings are only looked up while a beat
    (10 points) could still lift a company into the top 12. Every company that
    could make the list is checked, so the 12 come out the same as checking all.
    """
    def apply(c, surprise):
        c['recovery_bonus'], c['recovery_signals'] = score_recovery_bonus(
            c['ticker'], insider_tickers, prices[c['ticker']], surprise)
        c['composite_score'] = composite_score(
            c['quality_score'], c['beaten_up_score'], c['recovery_bonus'])

    for c in candidates:
        apply(c, None)
    candidates.sort(key=lambda c: c['composite_score'], reverse=True)

    checked = 0
    for i, c in enumerate(candidates):
        cutoff = sorted((x['composite_score'] for x in candidates[:i]), reverse=True)[:TOP_N]
        if len(cutoff) == TOP_N and c['composite_score'] + 10 < cutoff[-1]:
            break
        apply(c, get_finnhub_earnings_surprise(c['ticker']))
        checked += 1
        time.sleep(1.05)
    print(f"[scan.py] Checked earnings for {checked} of {len(candidates)}")


def run():
    print("[scan.py] Starting Underdogs scan...")
    start = datetime.now(timezone.utc)

    # Step 1: S&P 500 and a year of prices
    universe = fetch_universe()
    prices   = fetch_prices(universe)
    print(f"[scan.py] Universe: {len(universe)} S&P 500 companies, {len(prices)} with prices")

    # Step 2: Load insider tickers for recovery bonus
    print("[scan.py] Loading insider buying data...")
    insider_tickers = load_insider_tickers()

    # Step 3: Fundamentals, only for stocks that are down enough to qualify
    beaten = [t for t in prices if score_beaten_up(t, prices[t])[0] >= MIN_BEATEN_UP_SCORE]
    print(f"[scan.py] {len(beaten)} beaten up, fetching fundamentals...")
    infos  = fetch_fundamentals(beaten)

    candidates = [c for c in (build_candidate(t, i, prices[t]) for t, i in infos.items()) if c]
    add_recovery(candidates, insider_tickers, prices)

    # Step 4: Rank by composite score, take top N
    candidates.sort(key=lambda x: x['composite_score'], reverse=True)
    top = candidates[:TOP_N]
    for i, c in enumerate(top):
        c['rank'] = i + 1

    print(f"[scan.py] {len(candidates)} candidates qualified → top {len(top)} selected")

    results = {
        'scanned_at':    start.isoformat(),
        'next_scan_info': NEXT_SCAN_INFO,
        'nominees':      top,
        'meta': {
            'universe':             'S&P 500',
            'total_tickers_found':  len(universe),
            'candidates_qualified': len(candidates),
        },
    }

    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    # Serialize first: browsers reject a bare NaN, and a failed write must not
    # leave half a file behind.
    text = json.dumps(_json_safe(results), indent=2, default=str, allow_nan=False)
    with open(OUTPUT_FILE, 'w') as f:
        f.write(text)

    elapsed = (datetime.now(timezone.utc) - start).seconds
    print(f"[scan.py] Done in {elapsed}s — {len(top)} nominees written to {OUTPUT_FILE}")


if __name__ == "__main__":
    run()
