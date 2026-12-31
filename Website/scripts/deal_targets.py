"""
deal_targets.py: is this company being bought?

Once a buyout is agreed, a stock trades on the deal terms and stops making its
own moves. A tight range and drying volume then mean "waiting for the deal to
close", which is exactly what the Pattern Scanner looks for. The 2.5% range rule
in coil_scan.py catches cash deals pinned to a price, but stock deals and loose
cash deals pass it: ROKU was #1 on Jul 2026 lists weeks after agreeing to be bought.

The company's own SEC filings settle it, and also separate the company being
bought from the one buying:
  - SC 14D9 and SC 13E3 are only filed for a target.
  - Form 425 has a cover line, "Subject Company: X". X is the target.
  - The announcement 8-K and the merger proxy say whose shares "will be converted
    into the right to receive" cash or stock.
  - A company that files its own S-4 is issuing shares to pay for a deal, so it
    is the buyer.

Filing lists and text come from Yahoo Finance, so no key is needed. Anything that
cannot be read counts as "not known", never as a deal.
"""

import html
import re
import time
from datetime import date, timedelta

WINDOW_DAYS = 540        # how far back a deal can have been announced (some take over a year to close)
ANNUAL_DAYS = 75         # a DEFA14A this soon after the yearly proxy is meeting mail
MAX_DOCS    = {"425": 4, "DEFA14A": 4, "8-K": 3, "PREM14A": 2, "DEFM14A": 2}
MAX_BYTES   = 700_000

_GENERIC = {"the", "inc", "corp", "corporation", "holdings", "holding", "group", "company", "co", "plc",
            "ltd", "limited", "international", "systems", "industries", "american", "first", "new",
            "united", "global", "national", "general"}
_PAID     = re.compile(r"(?:converted|exchanged|cancell?ed)[^.]{0,160}?right to receive", re.I)
_SHARES   = re.compile(r"\b(?:each|every|all)\b(?:(?!\beach\b|\bevery\b).){0,60}?\b(?:shares?|stock)\b(?: of)?(.{0,170})", re.I)
# The cover line of a 425 runs straight into the file number and the press release.
_SUBJECT  = re.compile(r"subject compan(?:y|ies)\s*:?\s*(.{0,120}?)(?=\(?\s*(?:sec |commission|exchange act)?\s*file n|\bdate\b|$)", re.I)
_AGREED   = re.compile(r"\bmerger agreement\b|\bagreement and plan of merger\b|\btransaction agreement\b|\bbusiness combination agreement\b"
                       r"|\b(?:entered|entry) into (?:a |the )?definitive\b", re.I)
_ACQUIRED = re.compile(r"\bagreement (?:to be|under which it will be) acquired by\b", re.I)
_EXCLUDED = re.compile(r"\(\s*other than|other than|except|excluding", re.I)
_OWN      = r"\bthe company\b|\bcompany(?:[\u2019']s)? (?:class \w )?(?:common|ordinary|capital)|\bcompany shares?\b|\bour (?:class \w )?(?:common|ordinary)"


def _key_word(name):
    """The first distinctive word of a company name: 'Roku', 'Zscaler', 'RXO'."""
    for w in re.findall(r"[A-Za-z0-9&]+", name or ""):
        if w.lower() not in _GENERIC and len(w) > 1:
            return re.escape(w)
    return None


def _own_shares_paid_out(text, word):
    """True when the merger clause pays out this company's own shares, or the
    buyer's shell company merges into this one."""
    own = re.compile(_OWN + (r"|\b" + word + r"\b" if word else ""), re.I)
    clauses = list(_PAID.finditer(text))
    for m in clauses:
        for s in _SHARES.finditer(text[max(0, m.start() - 700):m.start()]):
            if own.search(_EXCLUDED.split(s.group(1))[0]):
                return True
        if word and re.search(r"\b" + word + r"\b(?: class \w)?(?: common)? (?:shares?|stock)\b[^.]{0,60}$",
                              text[max(0, m.start() - 120):m.start()], re.I):
            return True
    into = r"merger sub[^.]{0,120}?\bmerged? (?:with and )?into (?:the company\b" + (r"|" + word + r"\b" if word else "") + ")"
    return bool(clauses and re.search(into, text, re.I))


def is_deal_text(form, text, name):
    """Does this filing say the company that filed it is being bought?"""
    word = _key_word(name)
    if form == "425":
        m = _SUBJECT.search(text[:6000])
        # An agreed deal, not an unsolicited bid (GameStop for eBay) or a split-off
        # exchange (Medtronic and MiniMed), which also name a "subject company".
        return bool(m and word and re.search(r"\b" + word + r"\b", m.group(1), re.I) and _AGREED.search(text))
    if form in ("PREM14A", "DEFM14A"):
        # A merger proxy with a payout clause and no S-4 beside it (see
        # candidate_docs) is the target asking its own holders to vote.
        return bool(_PAID.search(text))
    return bool(_ACQUIRED.search(text)) or _own_shares_paid_out(text, word)


def candidate_docs(filings, today):
    """(certain, docs) from a filing list [(date, form, {exhibit: url})].
    `certain` is a filing date when the form alone settles it. `docs` are the
    filings whose text has to be read, oldest first."""
    lo = today - timedelta(days=WINDOW_DAYS)
    known = sorted((r for r in filings if r[0] <= today), key=lambda r: r[0])
    rows = [r for r in known if r[0] >= lo]
    for d, f, _ in rows:
        if f.replace(" ", "").startswith(("SC14D9", "SC13E3")):
            return d, []
    yearly = [d for d, f, _ in known if f in ("DEF 14A", "PRE 14A")]
    # The buyer registers the shares it pays with a few weeks after announcing.
    buyer = [d for d, f, _ in known if f.startswith(("S-4", "F-4"))]
    docs, seen = [], {}
    for d, f, ex in rows:
        if f not in MAX_DOCS or any(-30 <= (b - d).days <= 150 for b in buyer):
            continue
        if f == "8-K" and not any(k == "EX-2" or k.startswith("EX-2.") for k in ex):
            continue                                   # no merger agreement attached
        if f == "DEFA14A" and any(-3 <= (d - y).days <= ANNUAL_DAYS for y in yearly):
            continue
        seen[f] = seen.get(f, 0) + 1
        if ex.get(f) and seen[f] <= MAX_DOCS[f]:
            docs.append((d, f, ex[f]))
    return None, docs


def strip_html(raw):
    raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw)))


# ── Live lookup ───────────────────────────────────────────────────────────────

class DealChecker:
    """Looks up companies one at a time and remembers the answers.

    Fails open: if Yahoo does not answer, names stay on the list and `working`
    turns False so the scan can say the check was skipped."""

    def __init__(self, today=None, budget_seconds=420):
        self.today    = today or date.today()
        self.deadline = time.time() + budget_seconds
        self.answers  = {}          # ticker -> (date, form) or None
        self.unread   = []
        self.working  = bool(self._filings("AAPL"))      # a company that always has filings

    def _filings(self, ticker):
        import yfinance as yf
        for attempt in (1, 2):
            try:
                rows = yf.Ticker(ticker.replace(".", "-")).sec_filings or []
                if rows or attempt == 2:
                    return [(r["date"], r["type"], r.get("exhibits") or {}) for r in rows
                            if r.get("date") and r.get("type")]
            except Exception as e:
                if attempt == 2:
                    print(f"[deals] {ticker}: filing list unavailable ({type(e).__name__})")
                    return []
            if ticker != "AAPL":
                return []                                # funds have no filings; no need to ask twice
            time.sleep(5)

    @staticmethod
    def _text(url):
        import requests
        for attempt in (1, 2):
            try:
                with requests.get(url, timeout=20, stream=True, headers={"User-Agent": "Mozilla/5.0"}) as r:
                    r.raise_for_status()
                    raw = b""
                    for chunk in r.iter_content(65536):
                        raw += chunk
                        if len(raw) > MAX_BYTES:
                            break
                return strip_html(raw.decode("utf-8", "ignore"))
            except Exception:
                time.sleep(2)
        return None

    def deal(self, ticker, name):
        """(date, form) of the filing that shows a buyout, or None."""
        if ticker in self.answers:
            return self.answers[ticker]
        if not self.working or time.time() > self.deadline:
            self.unread.append(ticker)
            return None
        certain, docs = candidate_docs(self._filings(ticker), self.today)
        found = (certain, "tender or going-private filing") if certain else None
        for d, form, url in ([] if found else docs):
            text = self._text(url)
            if text is None:
                self.unread.append(ticker)
            elif is_deal_text(form, text, name):
                found = (d, form)
                break
        self.answers[ticker] = found
        return found
