import os

import pandas as pd
import pytest
from sqlalchemy import create_engine, text

import history

DB = os.environ.get("TEST_DATABASE_URL")


def prices(ticker, closes, volumes=None):
    n = len(closes)
    return pd.DataFrame({
        "trading_date": pd.bdate_range("2026-01-05", periods=n).strftime("%Y-%m-%d"),
        "open": closes, "high": closes, "low": closes, "close": closes,
        "volume": volumes or [1000] * n,
        "ticker": ticker, "source": "test", "snapshot_date": "2026-12-26",
    })


def test_clean_drops_zero_volume_and_bad_prices():
    df = prices("AAA", [10.0, 10.0, 0.0, 10.5], volumes=[1000, 0, 1000, 1000])
    assert list(history.clean(df)["close"]) == [10.0, 10.5]


def test_warns_on_jump():
    warnings = history.price_warnings(prices("AAA", [10.0, 12.0, 12.0]))
    assert len(warnings) == 1
    assert "AAA" in warnings[0] and "2026-01-06" in warnings[0]
    assert history.price_warnings(prices("AAA", [10.0, 11.5])) == []


@pytest.mark.skipif(not DB, reason="cần TEST_DATABASE_URL trỏ tới Postgres dùng để test")
def test_failed_ticker_keeps_old_rows(monkeypatch):
    engine = create_engine(DB)
    with engine.begin() as conn:
        conn.execute(text(f"DROP TABLE IF EXISTS {history.TABLE}"))
    fetched = {"AAA": prices("AAA", [10.0, 10.1]), "BBB": prices("BBB", [20.0, 20.1])}
    monkeypatch.setenv("DATABASE_URL", DB)
    monkeypatch.setattr(history, "WATCH_LIST", ["AAA", "BBB"])
    monkeypatch.setattr(history.time, "sleep", lambda s: None)
    monkeypatch.setattr(history, "get_stock_data", lambda t, *a, **k: fetched[t])
    history.main()

    fetched["AAA"] = pd.DataFrame()
    fetched["BBB"] = prices("BBB", [21.0, 21.1, 21.2])
    with pytest.raises(SystemExit) as stop:
        history.main()
    assert stop.value.code == 1

    with engine.connect() as conn:
        rows = conn.execute(text(f"SELECT ticker, close FROM {history.TABLE} ORDER BY ticker, trading_date"))
        assert [tuple(r) for r in rows] == [
            ("AAA", 10.0), ("AAA", 10.1), ("BBB", 21.0), ("BBB", 21.1), ("BBB", 21.2)]
