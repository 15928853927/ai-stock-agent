"""A 股交易时段与策略委托窗口判断（骨架）。"""
from __future__ import annotations

from datetime import datetime, time as dtime


def _parse_hm(s: str) -> dtime:
    hh, mm = s.strip().split(":")
    return dtime(int(hh), int(mm))


def in_windows(now: datetime, windows: list[str] | None) -> bool:
    """判断 now 是否落在若干 'HH:MM-HH:MM' 时间窗内（含端点）。"""
    if not windows:
        return False
    t = now.time()
    for w in windows:
        try:
            a, b = w.split("-")
            if _parse_hm(a) <= t <= _parse_hm(b):
                return True
        except (ValueError, AttributeError):
            continue
    return False


def is_weekday(now: datetime) -> bool:
    return now.weekday() < 5


def is_continuous_session(now: datetime) -> bool:
    if not is_weekday(now):
        return False
    return in_windows(now, ["09:30-11:30", "13:00-15:00"])


def is_sell_session(now: datetime) -> bool:
    if not is_weekday(now):
        return False
    return in_windows(now, ["09:30-11:30", "13:00-15:00"])


def session_phase(now: datetime) -> str:
    if not is_weekday(now):
        return "closed"
    if in_windows(now, ["09:15-09:25"]):
        return "call_auction_open"
    if in_windows(now, ["09:25-09:30"]):
        return "pre_open"
    if in_windows(now, ["09:30-11:30"]):
        return "morning"
    if in_windows(now, ["11:30-13:00"]):
        return "lunch"
    if in_windows(now, ["13:00-14:57"]):
        return "afternoon"
    if in_windows(now, ["14:57-15:00"]):
        return "call_auction_close"
    return "closed"
