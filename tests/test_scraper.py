from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from scraper import VN_TZ, drop_unfinished

df = pd.DataFrame({"trading_date": ["2026-12-10", "2026-12-11"], "close": [20.0, 20.15]})


def vn(*args):
    return datetime(*args, tzinfo=ZoneInfo(VN_TZ))


def test_drops_today_before_close():
    assert list(drop_unfinished(df, vn(2026, 12, 11, 10, 33)).trading_date) == ["2026-12-10"]


def test_keeps_today_after_close():
    assert len(drop_unfinished(df, vn(2026, 12, 11, 15, 0))) == 2


def test_keeps_yesterday_in_the_morning():
    assert len(drop_unfinished(df, vn(2026, 12, 12, 0, 15))) == 2


def test_accepts_other_time_zones():
    assert len(drop_unfinished(df, datetime(2026, 12, 11, 3, 33, tzinfo=ZoneInfo("UTC")))) == 1
