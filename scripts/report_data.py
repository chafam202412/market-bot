"""Read-only, as-of view shared by the report, publisher and charts."""
import hashlib
import json
import sys
from html import escape
from pathlib import Path

from asset_sessions import INSTRUMENTS, KST, change, close_at, fixed_contract, previous_session, window
from observations import date_value, finite, timestamp

CORE = ("S&P500", "NASDAQ", "US10Y")
PROOFS = {"next_bar", "closing_quote", "closing_minute"}
STATUS = {
    "confirmed": "마감값 확인",
    "holiday": "휴장 · 이전 거래일 수치",
    "before_close": "마감 전 · 이전 거래일 수치",
    "pending": "최신값 미확인 · 이전 거래일 수치",
}


def records(directory, asof):
    for path in sorted(directory.glob("????-??-??.jsonl")):
        if not date_value(path.stem) or path.stem > str(asof.astimezone(KST).date()):
            continue
        with path.open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                try:
                    rec = json.loads(line)
                    stored = timestamp(rec.get("ts_kst"))
                    if stored and stored <= asof and isinstance(rec.get("data"), dict):
                        yield stored, rec
                except (ValueError, AttributeError, TypeError) as exc:
                    print(f"[skip] {path.name}:{number} {type(exc).__name__}", file=sys.stderr)


def build_view(asof, directory=Path("snapshots"), history_days=6):
    if asof.utcoffset() is None:
        raise ValueError("as-of time must include a timezone")
    windows = {r: window(r, asof) for r in {rule for _, rule in INSTRUMENTS.values()}}
    bars, legacy, provisional = {}, {}, {}
    latest_collection = None
    for stored, rec in records(directory, asof):
        latest_collection = max(stored, latest_collection or stored)
        for name, raw in rec["data"].items():
            if name not in INSTRUMENTS or not isinstance(raw, dict):
                continue
            rule = INSTRUMENTS[name][1]
            if rec.get("schema_version", 1) == 1:
                if finite(raw.get("last")) and (name not in legacy or stored >= legacy[name][0]):
                    legacy[name] = (stored, float(raw["last"]))
                continue
            if rec.get("schema_version") != 2 or raw.get("calendar") != rule:
                continue
            fetched = timestamp(raw.get("fetched_at"))
            if not fetched or fetched > stored:
                continue
            part = raw.get("provisional") or {}
            source_day = date_value(part.get("source_date"))
            active_overnight = (rule == "CME_ENERGY_METALS" and source_day
                                and part.get("trade_date") == str(source_day))
            if (source_day and (source_day <= asof.astimezone(KST).date() or active_overnight)
                    and finite(part.get("value"))
                    and (name not in provisional or fetched >= provisional[name][0])):
                provisional[name] = (fetched, source_day, part["value"], date_value(part.get("trade_date")))
            day = date_value(raw.get("observation_date"))
            if not day or day > windows[rule].expected or raw.get("close_evidence") not in PROOFS:
                continue
            end = close_at(rule, day)
            if not end or end > fetched or not finite(raw.get("last")):
                continue
            cell = {"observation_date": str(day), "last": float(raw["last"]), "fetched_at": fetched.isoformat()}
            if rule == "CME_ENERGY_METALS":
                contract = raw.get("contract")
                if not fixed_contract(contract) or not contract.startswith(INSTRUMENTS[name][0][:2]):
                    continue
                cell["contract"] = contract
            prev_day = date_value(raw.get("prev_observation_date"))
            if prev_day == previous_session(rule, day) and finite(raw.get("prev_close")):
                cell["prev_observation_date"] = str(prev_day)
                # Recompute from the stored levels, never reuse a legacy raw return.
                cell.update(change(rule, cell["last"], float(raw["prev_close"])))
            key = (name, day)
            old = bars.get(key)
            if old is None or fetched >= old[0]:
                if (old and old[1]["last"] == cell["last"] and old[1].get("contract") == cell.get("contract")
                        and "prev_observation_date" not in cell):
                    cell = {**old[1], **cell}
                bars[key] = (fetched, cell)

    rows, trend = {}, {}
    for name, (_, rule) in INSTRUMENTS.items():
        w = windows[rule]
        available = sorted((day, cell) for (key, day), (_, cell) in bars.items() if key == name)
        status = w.phase if w.phase != "due" else "pending"
        row = {"target_date": str(w.target), "expected_date": str(w.expected),
               "observation_date": None, "last": None}
        if available:
            day, saved = available[-1]
            row.update(saved)
            if w.phase == "due" and day == w.target:
                status = "confirmed"
            else:
                row.pop("chg_pct", None)
                row.pop("chg_bp", None)
            # Each date occurs once for this instrument, even after retries,
            # holidays, within-session updates or corrected closes.
            trend[name] = [c for _, c in available[-history_days:]] if history_days else []
        elif name in legacy:
            when, last = legacy[name]
            row.update(last=last, fetched_at=when.isoformat(), legacy=True)
        row["status"] = status
        if name in provisional:
            when, source_day, value, trade_day = provisional[name]
            # Avoid presenting yesterday's provisional quote as a live tick.
            if (when.astimezone(KST).date() == asof.astimezone(KST).date()
                    and (not row["observation_date"] or str(source_day) > row["observation_date"])):
                row["provisional"] = {"source_date": str(source_day), "value": value,
                                      "fetched_at": when.isoformat()}
                if rule == "CME_ENERGY_METALS" and trade_day:
                    row["provisional"]["trade_date"] = str(trade_day)
        rows[name] = row

    us = windows["XNYS"]
    return {"asof": asof.astimezone(KST).isoformat(), "latest_collection": latest_collection,
            "us_day": str(us.target), "us_phase": us.phase, "us_close": us.close,
            "rows": rows, "history": trend}


def verified_moves(view):
    fields = ("observation_date", "prev_observation_date", "last", "chg_pct", "chg_bp", "contract")
    return {name: {k: row[k] for k in fields if k in row}
            for name, row in view["rows"].items() if row["status"] == "confirmed"
            and ("chg_pct" in row or "chg_bp" in row)}


def can_review(view):
    moves = verified_moves(view)
    return view["us_phase"] == "due" and all(name in moves for name in CORE)


def model_data(view):
    moves = verified_moves(view)
    # Stale, provisional and undated levels never enter the narrative or mover ranking.
    history = {}
    for name, row in moves.items():
        expected = row["prev_observation_date"]
        prior = []
        for cell in reversed(view["history"].get(name, [])):
            date_label = cell["observation_date"]
            if date_label >= row["observation_date"]:
                continue
            if date_label != expected or cell.get("contract") != row.get("contract"):
                break
            prior.append(cell)
            expected = cell.get("prev_observation_date")
        history[name] = list(reversed(prior))
    return {"미국_정규장": view["us_day"], "확인된_일별_등락": moves, "과거_관측일별_추이": history}


def describe(name, row):
    status = row["status"]
    if row.get("legacy"):
        prefix = {"holiday": "휴장 · 이전 수집값", "before_close": "마감 전 · 이전 수집값"}.get(status, "이전 수집값")
        return f"{prefix} · 관측일 미확인"
    if row["last"] is None:
        return {"holiday": "휴장", "before_close": "마감 전"}.get(status, "갱신 대기") + " · 확인값 없음"
    if status == "confirmed" and "prev_observation_date" not in row:
        return "마감값 확인 · 직전 관측 누락"
    if name in ("WTI", "GOLD") and status == "holiday":
        return "별도 일간 마감 없음 · 이전 거래일 수치"
    if name == "BTC" and status == "confirmed":
        return "UTC 일봉 마감값 확인"
    return STATUS[status]


def format_level(name, value):
    if value is None:
        return "—"
    return f"{value:.3f}%" if INSTRUMENTS[name][1] == "US_YIELD" else f"{value:,.2f}"


def format_move(row):
    if "chg_bp" in row:
        return f"{row['chg_bp']:+.1f}bp"
    if "chg_pct" in row:
        return f"{row['chg_pct']:+.3f}%"
    return "—"


def fact_table(view):
    header = "<tr><td>지표</td><td>관측일</td><td>수치</td><td>직전 관측일 대비</td><td>상태</td></tr>"
    lines, partial = [], []
    for name, row in view["rows"].items():
        label = f"{name} ({row['contract']})" if row.get("contract") else name
        cells = (label, row["observation_date"] or "미확인", format_level(name, row["last"]),
                 format_move(row), describe(name, row))
        lines.append("<tr>" + "".join(f"<td>{escape(s)}</td>" for s in cells) + "</tr>")
        if (p := row.get("provisional")):
            basis = p["source_date"]
            if p.get("trade_date") and p["trade_date"] != basis:
                basis += f" (거래일 {p['trade_date']})"
            partial.append(f"{name} {basis} {format_level(name, p['value'])}")
    note = ("<p>공급자 잠정값(일간 등락 제외) · " + escape(" / ".join(partial)) + "</p>") if partial else ""
    stamp = view["latest_collection"]
    collected = stamp.astimezone(KST).strftime("%Y-%m-%d %H:%M KST") if stamp else "없음"
    return f"<p>최근 수집 {collected} · 미국장 대상일 {view['us_day']}</p><table>{header}{''.join(lines)}</table>{note}"


def status_report(view):
    phase = {"holiday": "미국 주식 정규장 휴장", "before_close": "미국 주식 정규장 마감 전",
             "due": "미국 시장 마감자료 확인 대기"}[view["us_phase"]]
    moves = verified_moves(view)
    lines = [f"{name} · {row['observation_date']} · {format_move(row)}"
             for name, row in moves.items()]
    if not lines:
        lines = ["확인된 당기 등락 없음"]
    return {"title": f"{view['us_day']} {phase}", "html": fact_table(view),
            "summary3": [phase, *lines[:2]], "labels": []}


def chart_path(kind, view, directory=Path("charts")):
    names = ("S&P500", "NASDAQ") if kind == "equity" else ("US10Y",)
    rows = [view["rows"][n] for n in names]
    if any(r["status"] != "confirmed" for r in rows):
        return None
    data = [(n, r["observation_date"], r["last"]) for n, r in zip(names, rows)]
    digest = hashlib.sha256(json.dumps(data).encode()).hexdigest()[:12]
    return directory / f"{view['us_day']}-{kind}-{digest}.png"
