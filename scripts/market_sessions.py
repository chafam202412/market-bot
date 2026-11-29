"""Trade-date checks for the Telegram market reports."""
from datetime import timedelta
from functools import lru_cache
from time import sleep
from zoneinfo import ZoneInfo

import exchange_calendars as xc


@lru_cache(maxsize=2)
def calendar(code):
    return xc.get_calendar(code)


def session_status(now, code):
    local = now.astimezone(ZoneInfo("Asia/Seoul" if code == "XKRX" else "America/New_York"))
    day = local.date()
    # A US report delayed past New York midnight still describes the prior session.
    if code == "XNYS" and local.hour < 9:
        day -= timedelta(days=1)
    cal = calendar(code)
    date_key = day.isoformat()
    if not cal.is_session(date_key):
        return day, "휴장", cal.date_to_session(date_key, direction="previous").date()
    if now < cal.session_close(date_key):
        return day, "마감 전", None
    return day, None, None


def same_day(item, day):
    return item is not None and item["last_date"].date() == day


def fetch_with_retry(fetch, mandatory, target, delays=(45, 90)):
    """Retry delayed values without discarding observations that already arrived."""
    data = {}
    for delay in (0, *delays):
        if delay:
            pending = [key for key in mandatory if not same_day(data.get(key), target)]
            print(f"  {target} 미갱신: {', '.join(pending)}; {delay}초 뒤 재조회")
            sleep(delay)
        latest, _ = fetch()
        for key, row in latest.items():
            day = row["last_date"].date()
            if day > target and key in mandatory:
                continue
            if key not in data or day >= data[key]["last_date"].date():
                data[key] = row
        if all(same_day(data.get(key), target) for key in mandatory):
            break
    return data
