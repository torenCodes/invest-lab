"""
InsiderBuying -- Standalone Scanner
Reads the last 30 days of open-market insider purchases >= $25k from OpenInsider,
screens them down to the ones worth a look, ranks those by conviction score and
keeps the top 20 (tiers A / B) plus a 'standouts' top 3. Writes data/results.json.

The screen and the evidence for it are in the config block; the score is in
_conviction_score().

Run locally: python scan.py
Invoked by GitHub Actions on schedule (weekdays, matches MarketDashboard cadence).
"""

import json
import os
import re
import time
from collections import Counter, defaultdict
from datetime import datetime

import requests
from bs4 import BeautifulSoup

# ── Config ────────────────────────────────────────────────────────────────────
BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
OUTPUT_FILE = os.path.join(BASE_DIR, "data", "results.json")
MIN_VALUE   = 25_000
LOOKBACK_DAYS = 30

# The screen (Dec 31 2026). The board used to list every company with a $25K
# purchase, 394 of them on one day. The rules were checked on SEC purchases filed
# Jul 2021 - Mar 2026: buy the session after filing, hold 60 sessions, against
# IWM. Each group left out trailed it in both halves (to Jun 2024 / after):
#     only a 10% holder bought                 -1.0% / -2.6%
#     several insiders, same day, same price   -2.5% / -4.2%   (a set-price deal)
#     bought on 4+ days in a month             -1.8% / -3.1%   (a programme)
#     stock 25%+ below its high                -1.8% / -1.3%
# Then this file's own code was replayed on 243 weekly lists. Median stock:
#     the old full list                        -1.4% / -3.4%
#     the 20 shown                             +0.2% / -0.8%
# So this is a filter, not an edge: the short list about matches the index and
# the long one lags it. Averages do not separate the two, because the long list
# has a few huge small-stock winners. MIN_MARKET_CAP is a liquidity choice; the
# replay had no market caps, so it is untested.
MAX_NOMINEES     = 20
MIN_SHARE_PRICE  = 3.0
MIN_MARKET_CAP   = 300_000_000
MAX_BELOW_HIGH   = 0.25       # at the purchase and today
STEADY_DAYS      = 4          # this many buying days in the window = a programme
MIN_SOLO_VALUE   = 100_000    # a lone buyer needs this much; two or more do not
MIN_PRICED_SHARE = 0.60       # below this the price source failed, keep the old file

# Purchases only (xp=1). cnt must be large: the default page size truncates.
OPENINSIDER_URL = (
    "http://openinsider.com/screener?s=&o=&pl=&ph=&ll=&lh=&fd={days}&fdr=&td=0&tdr="
    "&fdlyl=&fdlyh=&daysago=&xp=1&vl=&vh=&ocl=&och=&sic1=-1&sicl=100&sich=9999&grp=0"
    "&nfl=&nfh=&nil=&nih=&nol=&noh=&v2l=&v2h=&oc2l=&oc2h=&sortcol=0&cnt=5000&page=1")

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

# Word-boundary regex — substring matching was incorrectly flagging titles
# like "Director" as C-suite because the substring "cto" appears in
# "director". \b ensures whole-word matches only.
_CSUITE_RE = re.compile(
    r"\b(ceo|cfo|coo|cto|president|chairman|"
    r"chief\s+(executive|financial|operating|technology|revenue|strategy|investment))\b",
    re.IGNORECASE,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def parse_int(s):
    """'$1,234,567' or '1,234,567' -> 1234567"""
    return int(re.sub(r"[^\d]", "", s or "0") or "0")


def parse_float(s):
    """'38.00' -> 38.0"""
    try:
        return float(re.sub(r"[^\d.]", "", s or "0"))
    except ValueError:
        return 0.0


# OpenInsider abbreviates titles ("Dir", "Pres, COB"), but the role matching and
# the C-suite flag look for the full words. Until Dec 31 2026 that scored every
# director as an unknown role (8 points, or 4 for "Dir, 10%", instead of 14).
_TITLE_WORDS = [(re.compile(r"\bDir\b", re.I),  "Director"),
                (re.compile(r"\bPres\b", re.I), "President"),
                (re.compile(r"\bCOB\b", re.I),  "Chairman")]


def expand_title(title):
    """'Dir, 10%' -> 'Director, 10%'. Full titles pass through unchanged."""
    for pattern, word in _TITLE_WORDS:
        title = pattern.sub(word, title or "")
    return title


def is_csuite(title):
    """True if the title is a true C-suite role (CEO, CFO, COO, CTO,
    President, Chairman, or any 'Chief X' role). Uses word boundaries to
    avoid the 'cto in director' substring trap."""
    return bool(_CSUITE_RE.search(title or ""))


# ── Fetch transactions ────────────────────────────────────────────────────────

def _cell(html):
    """Strip tags from one table cell."""
    return re.sub(r"<[^>]+>", "", html).replace(" ", " ").strip()


def _money(s):
    """'+$86,500' -> 86500.0"""
    try:
        return abs(float(re.sub(r"[^0-9.\-]", "", s or "") or 0))
    except ValueError:
        return 0.0


def _pct_own(s):
    """OpenInsider's delta-own column: '+9%', '>999%', 'New'. Returns a float
    percent, treating a brand new position as the strongest possible signal."""
    t = (s or "").strip()
    if not t:
        return None
    if "new" in t.lower():
        return 999.0
    try:
        return abs(float(re.sub(r"[^0-9.\-]", "", t) or 0))
    except ValueError:
        return None


def fetch_transactions():
    """Open-market insider PURCHASES from OpenInsider's screener.

    Replaced the Finviz scrape in Aug 2026. Both ultimately serve SEC Form 4
    data, but this source carries two fields Finviz does not, and they are the
    ones that separate a token purchase from real conviction:

        Owned  - shares the insider holds after the trade
        <Own   - how much that trade INCREASED their position

    A director adding $50k to a $10m stake is noise. A CFO increasing their
    holding by 80% is a statement, and only the second column can tell them
    apart. The ticker is read from the link href rather than the cell text,
    because the cell wraps a JS tooltip whose payload contains angle brackets
    and defeats tag-stripping (the same trap that had Finviz reporting AATMU
    for ATMU).
    """
    url = OPENINSIDER_URL.format(days=LOOKBACK_DAYS)
    html = None
    for attempt in range(4):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=90)
            if resp.status_code == 200:
                html = resp.text
                break
            print(f"[OpenInsider] HTTP {resp.status_code} (attempt {attempt + 1})")
        except Exception as e:
            print(f"[OpenInsider] attempt {attempt + 1} failed: {str(e)[:70]}")
        time.sleep(5 * (attempt + 1))

    if not html:
        print("[OpenInsider] No data after retries")
        return []

    transactions = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if len(cells) < 13:
            continue
        m = re.search(r'href="/([A-Z][A-Z0-9.\-]{0,6})"', cells[3])
        if not m:
            continue
        try:
            ticker  = m.group(1).upper()
            trade   = _cell(cells[2])                       # already ISO: 2026-08-18
            insider = _cell(cells[5])
            title   = expand_title(_cell(cells[6]))
            ttype   = _cell(cells[7])
            if not ttype.upper().startswith("P"):           # purchases only
                continue
            price = _money(_cell(cells[8]))
            qty   = int(_money(_cell(cells[9])))
            owned = int(_money(_cell(cells[10])))
            value = _money(_cell(cells[12]))
            if value < MIN_VALUE or price <= 0:
                continue
            transactions.append({
                "ticker":     ticker,
                "company":    _cell(cells[4]),
                "insider":    insider,
                "title":      title,
                "date":       trade,
                "price":      price,
                "qty":        qty,
                "owned":      owned,
                "delta_own":  _pct_own(_cell(cells[11])),
                "value":      value,
                "filing":     _cell(cells[1])[:10],
                "is_csuite":  is_csuite(title),
            })
        except Exception:
            continue

    if not transactions:
        print("[OpenInsider] Parsed 0 transactions - the markup may have changed")
    else:
        print(f"[OpenInsider] {len(transactions)} purchases >= ${MIN_VALUE:,} "
              f"over {LOOKBACK_DAYS} days")
    return transactions


# ── Enrich tickers ────────────────────────────────────────────────────────────

# Blank-check vehicles. A SPAC sponsor buying units is not the signal this board
# is looking for: there is no operating business to have an opinion about, and
# the purchase is usually structural rather than a view on value. Caught two
# ways because neither alone is enough — Churchill Capital Corp XIII has no
# giveaway word in its name, and some SPACs trade under a plain 4-letter symbol.
_SPAC_NAME = re.compile(r"\b(acquisition|merger|blank check)\b", re.I)
_UNIT_TICKER = re.compile(r"^[A-Z]{4}[UW]$")


def _yf_symbol(ticker):
    """Yahoo writes share classes with a dash, the filings use a dot. Without
    this, BRK.B silently resolved to nothing and Berkshire Hathaway was dropped
    from the board as 'unpriceable'."""
    return (ticker or "").replace(".", "-")


def is_investable(ticker, company, info):
    """Should this name appear on the board at all? Returns (ok, reason)."""
    if _SPAC_NAME.search(company or "") or _UNIT_TICKER.match(ticker or ""):
        return False, "blank-check vehicle"
    qt = (info or {}).get("quoteType") or ""
    if qt and qt.upper() != "EQUITY":
        return False, f"not an operating company ({qt.lower()})"
    px = (info or {}).get("currentPrice") or (info or {}).get("regularMarketPrice") or 0
    if not px:
        return False, "no quote available"
    return True, ""


def enrich_tickers(tickers):
    """Fetch current price, change%, market cap, sector via yfinance, and mark
    anything that should not be scored as a nominee."""
    import yfinance as yf

    enriched = {}
    batch_size = 20

    for i in range(0, len(tickers), batch_size):
        batch = tickers[i:i + batch_size]
        try:
            data = yf.Tickers(" ".join(_yf_symbol(t) for t in batch))
            for ticker in batch:
                try:
                    info = data.tickers[_yf_symbol(ticker)].info
                    change_pct = info.get("regularMarketChangePercent", 0) or 0
                    name = info.get("longName") or info.get("shortName") or ticker
                    ok, reason = is_investable(ticker, name, info)
                    enriched[ticker] = {
                        "current_price": info.get("currentPrice") or info.get("regularMarketPrice") or 0,
                        "change_pct":    round(change_pct, 2),
                        "market_cap":    info.get("marketCap") or 0,
                        "sector":        info.get("sector") or "Unknown",
                        # Price context — the dimension the backtest found does
                        # most of the work. Both come free with the quote.
                        "week52_high":   info.get("fiftyTwoWeekHigh") or 0,
                        "week52_low":    info.get("fiftyTwoWeekLow") or 0,
                        "industry":      info.get("industry") or "",
                        "name":          name,
                        "investable":    ok,
                        "exclude_reason": reason,
                    }
                except Exception:
                    enriched[ticker] = {
                        "current_price": 0, "change_pct": 0,
                        "market_cap": 0, "sector": "Unknown",
                        "industry": "", "name": ticker, "week52_high": 0, "week52_low": 0,
                        "investable": False, "exclude_reason": "no quote available",
                    }
        except Exception as e:
            print(f"[yfinance] Batch error: {e}")
            for ticker in batch:
                enriched[ticker] = {
                    "current_price": 0, "change_pct": 0,
                    "market_cap": 0, "sector": "Unknown",
                    "industry": "", "name": ticker, "week52_high": 0, "week52_low": 0,
                    "investable": False, "exclude_reason": "no quote available",
                }
        time.sleep(0.5)

    return enriched


# ── Build nominees ────────────────────────────────────────────────────────────
# Legacy three-panel builders (build_cluster_buys / build_csuite_buys /
# build_big_money) were removed once the unified conviction-tier nominees
# schema replaced them and all downstream consumers (archive_nominee.py,
# analyst_scan.py) migrated. The single `nominees` list now captures
# every angle (cluster size, C-suite presence, dollar volume, recency)
# in one ranked output.


def _roll_up_by_ticker(transactions, enrichment):
    """Helper — group transactions by ticker (not by ticker+insider), summing
    dollar value across every insider at that company. Each row carries an
    `insiders` list with the per-insider breakdown for the expanded view.
    The top-level `insider` / `title` / `date` / `price` fields surface the
    single largest buyer so cards still have one face to display."""
    groups = defaultdict(lambda: {"value": 0, "qty": 0, "txns": []})
    for t in transactions:
        groups[t["ticker"]]["value"] += t["value"]
        groups[t["ticker"]]["qty"]   += t["qty"]
        groups[t["ticker"]]["txns"].append(t)

    rows = []
    for ticker, g in groups.items():
        # Per-insider rollup within the ticker (one row per unique insider)
        per_insider = defaultdict(lambda: {"value": 0, "qty": 0, "txns": []})
        for t in g["txns"]:
            per_insider[t["insider"]]["value"] += t["value"]
            per_insider[t["insider"]]["qty"]   += t["qty"]
            per_insider[t["insider"]]["txns"].append(t)

        insiders = []
        for name, sub in per_insider.items():
            base = sub["txns"][0]
            insiders.append({
                "name":      name,
                "title":     base["title"],
                "date":      base["date"],
                "price":     base["price"],
                "qty":       sub["qty"],
                "value":     sub["value"],
                "is_csuite": base["is_csuite"],
                "owned":     base.get("owned"),
                "delta_own": max((t.get("delta_own") or 0) for t in sub["txns"]) or None,
            })
        insiders.sort(key=lambda x: x["value"], reverse=True)
        top = insiders[0]
        enr = enrichment.get(ticker, {})

        # Volume-weighted price the insiders actually paid, and where the stock
        # trades against it. Buying below their cost is a genuinely useful edge:
        # the people with the best information paid MORE than you would today.
        spent  = sum(t["value"] for t in g["txns"])
        shares = sum(t["qty"] for t in g["txns"]) or 0
        avg_cost = round(spent / shares, 2) if shares else None
        cur = enr.get("current_price") or 0
        vs_insider = round((cur - avg_cost) / avg_cost * 100, 1) if (avg_cost and cur) else None
        # The source's own company name, used when yfinance returns nothing usable
        # (its fallback is the bare ticker, which reads as a broken card).
        fv_name = next((t.get("company") for t in g["txns"] if t.get("company")), "")

        rows.append({
            "ticker":         ticker,
            "insider":        top["name"],
            "title":          top["title"],
            "date":           top["date"],
            "price":          top["price"],
            "qty":            g["qty"],
            "value":          g["value"],          # total across every insider at this ticker
            "txn_count":      len(g["txns"]),
            "insider_count":  len(insiders),
            "is_csuite":      any(i["is_csuite"] for i in insiders),
            "company":        (enr.get("name") if enr.get("name") and enr.get("name") != ticker
                               else (fv_name or ticker)),
            "sector":         enr.get("sector", "Unknown"),
            "current_price":  enr.get("current_price", 0),
            "change_pct":     enr.get("change_pct", 0),
            "market_cap":     enr.get("market_cap", 0),
            "week52_high":    enr.get("week52_high", 0),
            "week52_low":     enr.get("week52_low", 0),
            "insider_avg_cost": avg_cost,
            "vs_insider_pct":   vs_insider,
            "max_delta_own":    max((i.get("delta_own") or 0) for i in insiders) or None,
            "insiders":       insiders,
        })
    return rows


# ── The screen ────────────────────────────────────────────────────────────────

def _runs_the_company(title):
    """False for a pure 10% holder: usually a fund, not someone inside."""
    return bool(re.sub(r"10%|[\s,]", "", title or ""))


def qualifying_buys(transactions):
    """The purchases that say something: made by an officer or director, on the
    open market, and not one instalment of a steady buying programme."""
    same_deal   = defaultdict(set)      # (ticker, day, price) -> insiders
    buying_days = defaultdict(set)      # (ticker, insider)    -> days
    for t in transactions:
        same_deal[(t["ticker"], t["date"], round(t["price"], 2))].add(t["insider"])
        buying_days[(t["ticker"], t["insider"])].add(t["date"])
    return [t for t in transactions
            if _runs_the_company(t["title"])
            and len(same_deal[(t["ticker"], t["date"], round(t["price"], 2))]) == 1
            and len(buying_days[(t["ticker"], t["insider"])]) < STEADY_DAYS]


def screen_out_reason(row):
    """Why a company with qualifying buys still does not make the board, or ''."""
    price, cost = row.get("current_price") or 0, row.get("insider_avg_cost") or 0
    hi, lo = row.get("week52_high") or 0, row.get("week52_low") or 0
    if price < MIN_SHARE_PRICE:
        return "share price under $3"
    if (row.get("market_cap") or 0) < MIN_MARKET_CAP:
        return "market cap under $300M"
    if not hi or not lo:
        return "no 52-week range"
    # A purchase in the last month has to sit inside the 52-week range. When it
    # does not, the filing is in another currency or share unit (TSM, YSG).
    if not lo * 0.98 <= cost <= hi * 1.02:
        return "purchase price not comparable"
    if min(price, cost) < hi * (1 - MAX_BELOW_HIGH):
        return "more than 25% below its high"
    if row["insider_count"] < 2 and row["value"] < MIN_SOLO_VALUE:
        return "one buyer, under $100K"
    return ""


# ── Phase B: conviction scoring + nominees ────────────────────────────────────
#
# Replaces the three separate panels (cluster / csuite / big money) — which
# always overlapped on top names — with one ranked list of unique tickers.
# Each nominee gets a conviction score combining insider count, C-suite
# presence, dollar volume, and recency. Tier A / B / Watch grades mirror the
# Pattern Scanner UX so users get one coherent leaderboard with a sidebar
# filter chip per tier.

# Recalibrated Aug 2026 alongside the evidence-based rewrite. The new model
# distributes scores differently, and at the old cutoffs 41% of the board
# qualified as Tier A, which makes the label meaningless. Anything under Tier B
# is left off the board; the old Watch tier went when the screen came in.
TIER_A_CUTOFF = 62
TIER_B_CUTOFF = 40


# Role hierarchy. A CEO putting their own money in is the strongest single
# voice; a 10% holder is often a fund rebalancing and says little about the
# business, so it earns almost nothing here.
ROLE_POINTS = [
    (("CHIEF EXECUTIVE", "CEO"),                       25, "CEO"),
    (("CHIEF FINANCIAL", "CFO"),                       22, "CFO"),
    (("CHAIRMAN", "CHAIR"),                            18, "Chairman"),
    (("PRESIDENT",),                                   18, "President"),
    (("CHIEF OPERATING", "COO", "CHIEF TECHNOLOGY",
      "CTO", "CHIEF MEDICAL", "CHIEF SCIENTIFIC",
      "CHIEF BANKING", "CHIEF ACCOUNTING", "OFFICER"), 14, "Officer"),
    (("DIRECTOR",),                                    10, "Director"),
    (("10%", "TEN PERCENT", "BENEFICIAL"),              4, "10% owner"),
]


def _role_points(title):
    t = (title or "").upper()
    for keys, pts, label in ROLE_POINTS:
        if any(k in t for k in keys):
            return pts, label
    return 6, "Insider"


def _parse_trade_date(s):
    """OpenInsider supplies ISO dates. The old Finviz format is still accepted
    so a cached or hand-edited file does not break the scan."""
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%b %d '%y"):
        try:
            return datetime.strptime(s.strip()[:10] if fmt == "%Y-%m-%d" else s.strip(), fmt)
        except ValueError:
            continue
    return None


# Whole words only: "DIRECTOR" contains "CTO", so a plain substring test scores
# every director as an officer. The short forms are how OpenInsider writes
# officers; the backtest counted them all through the SEC's own Officer flag.
_OFFICER_RE = re.compile(
    r"\b(COO|CTO|CAO|CIO|CBO|GC|S?EVP|SVP|VP|VICE PRESIDENT|TREASURER|SECRETARY|OFFICER)\b"
    r"|CHIEF (OPERATING|TECHNOLOGY|BANKING)")


def _conviction_score(row, today=None):
    """Score a deduped ticker row 0-100 and return (score, signal tags).

    REWRITTEN AUG 2026 FROM BACKTEST EVIDENCE, not judgement. The previous
    weights were my informed guesses. Measuring them against 22,600 historical
    buying clusters over five years (insider_backtest.py, benchmarked to IWM
    because this universe is small-cap and SPY flattered nothing) showed the old
    model was ranking names almost exactly backwards: clusters scoring 70-84 ran
    -2.84% against the index at a 39.9% win rate, worse than clusters scoring
    under 40.

    What the measurement actually found:

      PRICE CONTEXT dominates and nothing else came close. Purchases with the
      stock near its 52-week highs returned +0.79% with a 49.9% win rate;
      purchases with it down more than 50% returned -3.17% at 40.1%. Monotonic
      across every bucket. It had a weight of ZERO in the old model.

      CLUSTER SIZE was a confound. Big clusters looked bad only because they
      concentrate in distressed companies — hold price context constant and the
      penalty vanishes. Better still, tight clusters of 3+ insiders in names not
      deeply drawn down produced a 50.9% win rate, the only bucket in the whole
      study above a coin flip. So cluster is scored, but GATED on price health:
      several executives moving together means something when the business is
      sound and means management defending a falling knife when it is not.

      SENIORITY was real but inverted. CFO-led buying beat the index in every
      price band (+1.28% near highs); CEO-led buying trailed in every band
      (-0.38% near highs, -3.24% when deeply down). CEO now scores below CFO,
      officers and directors, which reads oddly and is what the data says.

      DOLLAR SIZE showed no signal in any bucket, so it drops from 15 to 5.

    Recency and entry-vs-insider-cost cannot be judged by a backtest — every
    cluster is equally fresh at its own moment — so they keep modest weights on
    operational grounds rather than evidence.

    Effects are modest and drawn from one regime. 2021-2026 rewarded momentum
    over contrarian buying, and a sustained value cycle could invert the price
    context finding. This ranks candidates for research; it does not forecast.
    """
    today = today or datetime.now()
    signals = []
    score = 0.0

    # ── Price context (35) — the validated backbone ──
    price = row.get("current_price") or 0
    hi, lo = row.get("week52_high") or 0, row.get("week52_low") or 0
    healthy = True          # gates the cluster score below
    if price and hi and lo and hi > lo:
        drawdown = (price / hi - 1.0) * 100.0          # 0 = at the high
        pos52    = (price - lo) / (hi - lo) * 100.0    # 100 = at the high

        if   drawdown > -10: score += 20; signals.append("Trading near its 52-week high")
        elif drawdown > -25: score += 15
        elif drawdown > -50: score += 8
        else:                score += 0; signals.append("Down over 50% from its high")
        healthy = drawdown > -25

        if   pos52 >= 75: score += 15; signals.append("Top quartile of its 52-week range")
        elif pos52 >= 50: score += 11
        elif pos52 >= 25: score += 5
        else:             score += 0
    else:
        score += 12         # unknown price context — neither rewarded nor punished

    # ── Cluster (15), gated on price health ──
    n_ins = row["insider_count"]
    if n_ins >= 5:   base, note = 15, f"{n_ins} insiders buying together"
    elif n_ins == 4: base, note = 13, "4 insiders buying together"
    elif n_ins == 3: base, note = 12, "3 insiders buying together"
    elif n_ins == 2: base, note = 8,  "2 insiders buying"
    else:            base, note = 4,  None
    if not healthy and n_ins >= 2:
        base = round(base * 0.35)      # crowd-buying a broken chart is not conviction
        note = f"{n_ins} insiders buying, but the stock is well off its highs"
    score += base
    if note:
        signals.append(note)

    # ── Role (20) — follows the conditional evidence, CFO over CEO ──
    best_pts, best_title = 0, ""
    for i in row["insiders"]:
        t = (i.get("title") or "").upper()
        if   any(k in t for k in ("CHIEF FINANCIAL", "CFO")):        pts = 20
        elif _OFFICER_RE.search(t):                                  pts = 16
        elif "DIRECTOR" in t:                                        pts = 14
        elif any(k in t for k in ("CHAIRMAN", "CHAIR", "PRESIDENT")): pts = 11
        elif any(k in t for k in ("CHIEF EXECUTIVE", "CEO")):        pts = 10
        elif any(k in t for k in ("10%", "TEN PERCENT", "BENEFICIAL")): pts = 4
        else:                                                        pts = 8
        if pts > best_pts:
            best_pts, best_title = pts, (i.get("title") or "")
    score += best_pts
    primary = best_title.split(",")[0].strip()
    if primary and best_pts >= 14:
        signals.append(f"{primary} bought")

    # ── Position growth (10) ──
    deltas = [i.get("delta_own") for i in row["insiders"] if i.get("delta_own") is not None]
    max_delta = max(deltas) if deltas else None
    if max_delta is not None:
        if   max_delta >= 100: score += 7; signals.append("Insider more than doubled their stake")
        elif max_delta >= 25:  score += 10; signals.append(f"Position up {max_delta:.0f}%")
        elif max_delta >= 5:   score += 10; signals.append(f"Position up {max_delta:.0f}%")
        else:                  score += 5

    # ── Recency (10) — untested by backtest, kept because a stale signal is
    #    useless in practice regardless of what history says ──
    dates = [_parse_trade_date(i.get("date")) for i in row["insiders"]]
    dates = [d for d in dates if d]
    if dates:
        age = (today - max(dates)).days
        if   age <= 2:  score += 10; signals.append("Bought in the last 2 days")
        elif age <= 5:  score += 8;  signals.append("Bought this week")
        elif age <= 10: score += 5
        elif age <= 20: score += 2

    # ── Size (5) — no measurable signal, kept only as a liquidity sanity check ──
    v = row["value"]
    if   v >= 1_000_000: score += 5; signals.append(f"${v/1e6:.1f}M total")
    elif v >= 250_000:   score += 4; signals.append(f"${v/1e3:.0f}K total")
    elif v >= 100_000:   score += 2

    # ── Entry advantage (5) — untested, but a real practical edge ──
    vs = row.get("vs_insider_pct")
    if vs is not None:
        if   vs <= -5: score += 5; signals.append(f"Trading {abs(vs):.0f}% below insider cost")
        elif vs <= 0:  score += 4; signals.append("Still below insider cost")
        elif vs <= 8:  score += 2

    return round(min(score, 100.0), 1), signals


def _build_story(row, signals):
    """One-sentence narrative for the Standouts callout. Reads naturally
    rather than as a list of badges. Falls back to the signal list if we
    don't have enough material for a full sentence."""
    ticker  = row["ticker"]
    n_ins   = row["insider_count"]
    has_cs  = row["is_csuite"]
    v       = row["value"]
    csuite_titles = [i["title"] for i in row["insiders"] if i["is_csuite"]]

    parts = []
    if n_ins >= 3:
        if csuite_titles:
            roles = " and ".join(sorted(set(csuite_titles[:2])))
            parts.append(f"Cluster of {n_ins} buyers including the {roles}")
        else:
            parts.append(f"Cluster of {n_ins} insiders")
    elif n_ins == 2:
        if csuite_titles:
            parts.append(f"Two insiders bought including the {csuite_titles[0]}")
        else:
            parts.append("Two insiders bought")
    else:
        # Single buyer
        i0 = row["insiders"][0]
        if has_cs:
            parts.append(f"The {i0['title']} bought")
        else:
            parts.append(f"{i0['name']} ({i0['title']}) bought")

    # Dollar magnitude
    if   v >= 1_000_000: parts.append(f"${v/1e6:.1f}M total")
    elif v >=   100_000: parts.append(f"${v/1e3:.0f}K total")

    return f"{ticker}: " + ", ".join(parts) + "."


def build_nominees(transactions, enrichment, today=None):
    """The board: companies that pass the screen, ranked by conviction score and
    cut to MAX_NOMINEES. Returns (nominees, standouts, tier_counts, screen),
    where `screen` holds the counts the page quotes."""
    today = today or datetime.now()
    companies = {t["ticker"] for t in transactions}
    excluded, dropped, scored = [], Counter(), []

    for tk in sorted(companies):
        enr = enrichment.get(tk, {})
        if enr.get("investable") is False:
            excluded.append((tk, enr.get("name", ""), enr.get("exclude_reason", "excluded")))
    companies -= {tk for tk, _, _ in excluded}

    buys = [t for t in qualifying_buys(transactions) if t["ticker"] in companies]
    dropped["no qualifying purchase"] = len(companies - {t["ticker"] for t in buys})

    for r in _roll_up_by_ticker(buys, enrichment):
        reason = screen_out_reason(r)
        if reason:
            dropped[reason] += 1
            continue
        score, signals = _conviction_score(r, today=today)
        if score < TIER_B_CUTOFF:
            dropped["score under 40"] += 1
            continue
        r["conviction_score"] = score
        r["tier"]             = "A" if score >= TIER_A_CUTOFF else "B"
        r["signals"]          = signals
        r["story"]            = _build_story(r, signals)
        scored.append(r)

    scored.sort(key=lambda x: x["conviction_score"], reverse=True)
    nominees = scored[:MAX_NOMINEES]

    if excluded:
        print(f"[scan.py] Excluded {len(excluded)} non-investable names:")
        for tk, name, why in excluded[:12]:
            print(f"[scan.py]   {tk:<7} {name[:38]:<38} {why}")
    print(f"[scan.py] Screen: {len(companies)} companies, {len(scored)} passed, {len(nominees)} shown")
    for why, n in dropped.most_common():
        print(f"[scan.py]   {n:>4}  {why}")

    tier_counts = {
        "A":     sum(1 for r in nominees if r["tier"] == "A"),
        "B":     sum(1 for r in nominees if r["tier"] == "B"),
        "total": len(nominees),
    }
    screen = {"companies": len(companies), "passed": len(scored), "shown": len(nominees)}
    return nominees, nominees[:3], tier_counts, screen


# ── Main ───────────────────────────────────────────────────────────────────────

def run():
    print("[scan.py] Starting insider buying scan...")
    start = datetime.now()

    transactions = fetch_transactions()
    if not transactions:
        print("[scan.py] No transactions fetched — aborting.")
        return

    unique_tickers = list({t["ticker"] for t in transactions})
    print(f"[scan.py] Enriching {len(unique_tickers)} unique tickers via yfinance...")
    enrichment = enrich_tickers(unique_tickers)

    # Every rule in the screen needs a price and a 52-week range. If the price
    # source is refusing requests the board would come out thin or empty, so stop
    # before writing: the last good file stays up and the run shows as failed.
    priced = sum(1 for e in enrichment.values() if e.get("current_price") and e.get("week52_high"))
    if priced < MIN_PRICED_SHARE * len(unique_tickers):
        raise SystemExit(f"[scan.py] Only {priced} of {len(unique_tickers)} tickers priced, "
                         "keeping the previous results")

    nominees, standouts, tier_counts, screen = build_nominees(transactions, enrichment)
    recent_feed = transactions[:40]

    # Date range from data
    dates = [t["date"] for t in transactions if t.get("date")]
    date_range = f"{dates[-1]} – {dates[0]}" if dates else "Unknown"

    output = {
        "scan_time":          start.isoformat(),
        "total_transactions": len(transactions),
        "date_range":         date_range,
        "min_value":          MIN_VALUE,
        "nominees":           nominees,
        "standouts":          standouts,
        "tier_counts":        tier_counts,
        "screen":             screen,
        "recent_feed":        recent_feed,
    }

    os.makedirs(os.path.dirname(OUTPUT_FILE), exist_ok=True)
    with open(OUTPUT_FILE, "w") as f:
        json.dump(output, f, indent=2)

    elapsed = (datetime.now() - start).seconds
    print(f"[scan.py] Done in {elapsed}s — "
          f"{tier_counts['total']} nominees ({tier_counts['A']}A / {tier_counts['B']}B), "
          f"{len(recent_feed)} feed items")
    print(f"[scan.py] Results written to {OUTPUT_FILE}")


if __name__ == "__main__":
    run()
