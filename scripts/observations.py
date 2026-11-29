"""Date and finality checks for one instrument's Yahoo daily series."""
from datetime import date, datetime, timedelta
from math import isclose, isfinite

import pandas as pd

from asset_sessions import UTC, NY, LONDON, calendar, change, close_at, cme_trade_date, fixed_contract, overnight_trade_date, previous_session, window


def timestamp(value):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, UTC)
        stamp = pd.Timestamp(value)
        return stamp.to_pydatetime() if not pd.isna(stamp) and stamp.tzinfo else None
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def finite(value):
    try:
        return not isinstance(value, bool) and isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def date_value(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def close_proof(rule, day, value, cutoff, now, meta):
    """Check the last daily bar against a same-feed end-of-session quote."""
    quote = timestamp(meta.get("regularMarketTime"))
    price = meta.get("regularMarketPrice")
    if not quote or quote > now or not finite(price) or not isclose(value, float(price), rel_tol=1e-6, abs_tol=1e-6):
        return None
    zone = {"YAHOO_FX": LONDON, "UTC_24_7": UTC}.get(rule, NY)
    # Midnight-terminated bars can have their last tick just before midnight.
    if quote.astimezone(zone).date() != day and quote != cutoff:
        return None
    if rule == "CME_ENERGY_METALS" and overnight_trade_date(quote) not in (None, day):
        return None
    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    start, end = timestamp(regular.get("start")), timestamp(regular.get("end"))
    if start and start > cutoff:
        if quote >= start:
            return None  # the quote is from a new session
        end = None  # a next-session timetable does not invalidate an old closing tick
    # A same-day yield index publication can finish after the SIFMA early close.
    if rule == "US_YIELD" and end and end.astimezone(NY).date() == day:
        cutoff = max(cutoff, end)
    if now < cutoff:
        return None
    if quote >= cutoff:
        return "closing_quote"
    # Some indices end at e.g. 14:59:54. Require the feed's matching period
    # boundary AND price AND 15 minutes for late prints. Older ticks stay pending.
    if end == cutoff and cutoff - timedelta(minutes=1) <= quote and now >= cutoff + timedelta(minutes=15):
        return "closing_minute"
    return None


def pack(rule, series, meta, fetched):
    session = window(rule, fetched)
    row = {"calendar": rule, "fetched_at": fetched.isoformat(),
           "target_date": str(session.target), "expected_date": str(session.expected),
           "observation_date": None, "prev_observation_date": None, "last": None,
           "status": session.phase if session.phase != "due" else "pending"}
    if series is None or series.empty:
        return row
    zone = getattr(series.index, "tz", None)
    if zone is None:
        raise ValueError("ticker daily index is missing its source timezone")
    row["source_timezone"] = str(zone)
    if rule == "YAHOO_FX" and str(zone) not in ("Europe/London", "GB", "GB-Eire"):
        raise ValueError(f"unexpected KRW=X daily-bar timezone: {zone}")
    if rule == "UTC_24_7" and str(zone) not in ("UTC", "Etc/UTC", "GMT"):
        raise ValueError(f"unexpected BTC-USD daily-bar timezone: {zone}")
    wall_day = fetched.astimezone(zone).date()
    by_day = {}
    source_quote = timestamp(meta.get("regularMarketTime"))
    if source_quote and source_quote <= fetched:
        row["source_quote_at"] = source_quote.isoformat()
    regular_end = timestamp(((meta.get("currentTradingPeriod") or {}).get("regular") or {}).get("end"))
    if regular_end:
        row["source_period_end"] = regular_end.isoformat()
    overnight = None
    if rule == "CME_ENERGY_METALS" and source_quote and source_quote <= fetched:
        overnight = overnight_trade_date(source_quote)
    for stamp, value in series.sort_index(kind="stable").items():
        if pd.isna(stamp) or not finite(value):
            continue
        label = stamp.date()
        if label > wall_day or stamp > fetched:
            # A Friday trade-date label may legitimately arrive Wednesday night.
            # Require an already traded, matching quote, never the label alone.
            price = meta.get("regularMarketPrice")
            if overnight != label or not finite(price) or not isclose(float(value), float(price), rel_tol=1e-6):
                continue
        by_day[label] = float(value)  # last revision of the same source day
    valid = [d for d in sorted(by_day) if close_at(rule, d) is not None]
    if rule == "CME_ENERGY_METALS":
        if fixed_contract(meta.get("symbol")):
            row["contract"] = meta["symbol"]
        else:
            valid = []  # unverifiable delivery month: provisional level only
    if rule in ("XNYS", "CBOE_RTH"):
        valid = [d for d in valid if calendar("XNYS").session_open(d.isoformat()) <= fetched]
    completed = []
    for idx, day in enumerate(valid):
        cutoff = close_at(rule, day)
        if day > session.expected or cutoff > fetched:
            continue
        # A later, already started daily bar supersedes the previous one. Do
        # not allow a holiday placeholder or a future-labelled row as this proof.
        proof = "next_bar" if idx + 1 < len(valid) else close_proof(rule, day, by_day[day], cutoff, fetched, meta)
        if proof:
            completed.append((day, by_day[day], proof))
    if completed:
        day, last, proof = completed[-1]
        row.update(observation_date=str(day), last=round(last, 4), close_evidence=proof)
        if session.phase == "due" and day == session.target:
            row["status"] = "confirmed"
        if len(completed) >= 2:
            prev_day, prev, _ = completed[-2]
            if prev_day == previous_session(rule, day):
                row.update(prev_observation_date=str(prev_day), prev_close=round(prev, 4))
                if row["status"] == "confirmed":
                    row.update(change(rule, row["last"], row["prev_close"]))
    # Retain the latest source observation even when it cannot be a daily close.
    if by_day:
        latest = max(by_day)
        if str(latest) != row["observation_date"]:
            sample = {"source_date": str(latest), "value": round(by_day[latest], 4)}
            if rule == "CME_ENERGY_METALS":
                price = meta.get("regularMarketPrice")
                same_tick = finite(price) and isclose(by_day[latest], float(price), rel_tol=1e-6)
                assigned = overnight if same_tick and overnight else cme_trade_date(latest)
                if assigned:
                    sample["trade_date"] = str(assigned)
            row["provisional"] = sample
    return row
