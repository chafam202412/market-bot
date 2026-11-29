"""Collect dated Yahoo daily bars and keep unresolved observations explicit."""
import json
from datetime import datetime
from pathlib import Path
from time import sleep

from asset_sessions import FUTURES, INSTRUMENTS, KST, UTC, named_contract
from observations import pack

TICKERS = {name: spec[0] for name, spec in INSTRUMENTS.items()}


def daily_history(symbol):
    import yfinance as yf

    # One ticker per response preserves its source-local bar date and links the
    # quote metadata to the matching data fetch. No multi-exchange union index.
    ticker = yf.Ticker(symbol)
    frame = ticker.history(period="1mo", interval="1d", auto_adjust=False, actions=False)
    if frame.empty:
        return None, {}
    try:
        meta = ticker.get_history_metadata() or {}
    except Exception:
        meta = {}  # rolled historical bars can still be verified
    return frame["Close"], meta


def read_yahoo(symbol):
    bars, meta = daily_history(symbol)
    if symbol not in FUTURES or bars is None:
        return bars, meta
    # Continuous front-page quotes and historical closes can belong to different
    # delivery months on a roll. Request BOTH closes from one contract history.
    contract = named_contract(symbol, meta)
    if not contract:
        try:
            import yfinance as yf
            contract = named_contract(symbol, yf.Ticker(symbol).get_info())
        except Exception:
            contract = None
    if contract:
        try:
            same_month, details = daily_history(contract)
            if same_month is not None and details.get("symbol") == contract:
                return same_month, details
        except Exception:
            pass  # retain the raw quote below for reference
    return bars, {**meta, "symbol": symbol}


def utcnow():
    return datetime.now(UTC)


def quality(row):
    return (row["observation_date"] or "", bool(row.get("prev_observation_date")),
            bool(row.get("provisional")), "error" not in row, row["fetched_at"])


def fetch_all(read=read_yahoo, clock=utcnow, delays=(45, 90), wait=sleep, instruments=None):
    instruments = INSTRUMENTS if instruments is None else instruments
    pending = list(instruments)
    best = {}
    for delay in (0, *delays):
        if not pending:
            break
        if delay:
            wait(delay)
        again = []
        for name in pending:
            symbol, rule = instruments[name]
            try:
                series, meta = read(symbol)
                row = pack(rule, series, meta, clock())
            except Exception as exc:
                row = pack(rule, None, {}, clock())
                row["error"] = f"{type(exc).__name__}: {exc}"[:150]
            old = best.get(name)
            # Do not let a sparse response, failure, or older retry erase a good bar.
            if old is None or quality(row) >= quality(old):
                best[name] = row
            # Retry each unresolved due instrument independently. A holiday does
            # not suspend BTC. No sleeps waiting for a scheduled future close.
            if row["status"] == "pending" or (row["status"] == "confirmed" and not row.get("prev_observation_date")):
                again.append(name)
        pending = again
    return best


def main(read=read_yahoo, clock=utcnow, delays=(45, 90), directory=Path("snapshots")):
    data = fetch_all(read=read, clock=clock, delays=delays)
    collected = clock().astimezone(KST)
    rec = {"schema_version": 2, "ts_kst": collected.isoformat(), "data": data}
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{collected:%Y-%m-%d}.jsonl"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(rec, ensure_ascii=False, allow_nan=False) + "\n")
    print(f"[collect] {path} · 확인 {sum(v['status'] == 'confirmed' for v in data.values())}/{len(data)}")
    return rec


if __name__ == "__main__":
    main()
