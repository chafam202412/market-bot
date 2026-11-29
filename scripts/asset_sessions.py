"""Daily close conventions for the Yahoo symbols collected by market-bot."""
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

import pandas_market_calendars as pmc

from market_sessions import calendar, session_status

NY = ZoneInfo("America/New_York")
CHICAGO = ZoneInfo("America/Chicago")
LONDON = ZoneInfo("Europe/London")
KST = ZoneInfo("Asia/Seoul")
UTC = timezone.utc
DAY = timedelta(days=1)

# Each entry is (Yahoo symbol, observation convention). Daily labels are kept in
# the feed's own timezone; they must never be converted to KST before taking .date().
INSTRUMENTS = {
    "S&P500": ("^GSPC", "XNYS"), "NASDAQ": ("^IXIC", "XNYS"),
    "DOW": ("^DJI", "XNYS"), "RUSSELL2000": ("^RUT", "XNYS"),
    "VIX": ("^VIX", "CBOE_RTH"),
    "US5Y": ("^FVX", "US_YIELD"), "US10Y": ("^TNX", "US_YIELD"),
    "US30Y": ("^TYX", "US_YIELD"),
    "DXY": ("DX-Y.NYB", "ICE_DXY"), "USDKRW": ("KRW=X", "YAHOO_FX"),
    "WTI": ("CL=F", "CME_ENERGY_METALS"), "GOLD": ("GC=F", "CME_ENERGY_METALS"),
    "BTC": ("BTC-USD", "UTC_24_7"),
    "XLK": ("XLK", "XNYS"), "XLF": ("XLF", "XNYS"),
    "XLE": ("XLE", "XNYS"), "SMH": ("SMH", "XNYS"),
}


FUTURES = {"CL=F": ("CL", "NYM"), "GC=F": ("GC", "CMX")}
MONTH_CODES = dict(zip("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), "FGHJKMNQUVXZ"))


def named_contract(symbol, meta):
    """Resolve the named delivery month without pairing two continuous-contract quotes."""
    root, venue = FUTURES[symbol]
    for field in ("shortName", "longName"):
        match = re.search(r"\b(" + "|".join(MONTH_CODES) + r")[a-z]*\s+(\d{4}|\d{2})\b",
                          str(meta.get(field, "")), flags=re.I)
        if match:
            month = MONTH_CODES[match[1].title()]
            return f"{root}{month}{match[2][-2:]}.{venue}"
    return None


def fixed_contract(symbol):
    return isinstance(symbol, str) and re.fullmatch(r"(?:CL[FGHJKMNQUVXZ]\d{2}\.NYM|GC[FGHJKMNQUVXZ]\d{2}\.CMX)", symbol) is not None


@lru_cache(maxsize=32)
def year_ends(code, year):
    schedule = pmc.get_calendar(code).schedule(f"{year}-01-01", f"{year}-12-31")
    return {stamp.date(): close.to_pydatetime() for stamp, close in schedule.market_close.items()}


@lru_cache(maxsize=1024)
def cme_trade_date(label):
    """Clearing date assigned to a Globex schedule day with actual trading."""
    if label not in year_ends("CMEGlobex_EnergyAndMetals", label.year):
        return None
    day = label
    while day not in year_ends("CME_TradeDate", day.year):
        day += DAY
    return day


def overnight_trade_date(instant):
    local = instant.astimezone(CHICAGO)
    label = local.date()
    if local.time() >= time(17):
        label += DAY
    close = year_ends("CMEGlobex_EnergyAndMetals", label.year).get(label)
    if close and datetime.combine(label - DAY, time(17), CHICAGO) <= instant <= close:
        return cme_trade_date(label)
    return None


def fx_business_day(day):
    # ICE's observed Christmas/New Year rule. Use the same two closures as a
    # conservative OTC feed convention; KRW=X is not the Seoul onshore fixing.
    if day.weekday() >= 5:
        return False
    for neighbor in (day - DAY, day, day + DAY):
        if (neighbor.month, neighbor.day) in ((1, 1), (12, 25)):
            observed = neighbor + timedelta(days={5: -1, 6: 1}.get(neighbor.weekday(), 0))
            if day == observed:
                return False
    return True


@lru_cache(maxsize=8192)
def close_at(rule, day):
    """Earliest calendar close gate for a daily bar, or None for no daily close."""
    if rule in ("XNYS", "CBOE_RTH"):
        cal = calendar("XNYS")
        if not cal.is_session(day.isoformat()):
            return None
        end = cal.session_close(day.isoformat()).to_pydatetime()
        return end + timedelta(minutes=15) if rule == "CBOE_RTH" else end
    if rule == "US_YIELD":
        end = year_ends("SIFMA_US", day.year).get(day)
        # Yahoo quotes Cboe yield indices. 15:00 ET is a reporting guard for
        # the index; a later feed period end still has to pass in observations.py.
        return min(end, datetime.combine(day, time(15), NY)) if end else None
    if rule == "CME_ENERGY_METALS":
        # A Globex holiday can have trades but no separate clearing trade date.
        if day not in year_ends("CME_TradeDate", day.year):
            return None
        return year_ends("CMEGlobex_EnergyAndMetals", day.year).get(day)
    if rule == "UTC_24_7":
        return datetime.combine(day + DAY, time.min, UTC)
    if rule not in ("ICE_DXY", "YAHOO_FX"):
        raise ValueError(f"unknown observation convention: {rule}")
    if not fx_business_day(day):
        return None
    if rule == "ICE_DXY":
        return datetime.combine(day, time(17) if day.weekday() == 4 else time(19, 15), NY)
    # A Yahoo currency daily bar is labelled in London. On Friday the FX week
    # ends at 17:00 New York. Mon–Thu wait through the London day boundary.
    if day.weekday() == 4:
        return datetime.combine(day, time(17), NY)
    return datetime.combine(day + DAY, time.min, LONDON)


@lru_cache(maxsize=4096)
def previous_session(rule, day):
    candidate = day - DAY
    while close_at(rule, candidate) is None:
        candidate -= DAY
    return candidate


@dataclass(frozen=True)
class Window:
    target: date
    expected: date
    phase: str
    close: datetime | None


def window(rule, now):
    if now.utcoffset() is None:
        raise ValueError("as-of time must include a timezone")
    # Preserve macro-report-bot's New York before-09:00 report-day rule.
    if rule == "UTC_24_7":
        target = now.astimezone(UTC).date() - DAY
        return Window(target, target, "due", close_at(rule, target))
    target, equity_state, prior = session_status(now, "XNYS")
    end = close_at(rule, target)
    if rule == "XNYS" and equity_state == "휴장":
        return Window(target, prior, "holiday", None)
    if end is None:
        return Window(target, previous_session(rule, target), "holiday", None)
    if now < end:
        return Window(target, previous_session(rule, target), "before_close", end)
    return Window(target, target, "due", end)


def change(rule, last, previous):
    if rule == "US_YIELD":
        return {"chg_bp": round((last - previous) * 100, 1)}
    if previous > 0:
        return {"chg_pct": round((last / previous - 1) * 100, 3)}
    return {}
