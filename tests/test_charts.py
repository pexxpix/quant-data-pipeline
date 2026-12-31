import os

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, text

import backtest
import charts
import indicators

DB = os.environ.get("TEST_DATABASE_URL")


def results(ci_low=-0.004):
    rows = []
    for h in backtest.HORIZONS:
        base = {"horizon": h, "skipped_ceiling": 75, "skipped_no_trade": 123, "locked_exits": 9,
                "win_rate": 0.4567, "mean_net": 0.0123, "data_to": "2026-12-25"}
        rows.append({**base, "year": None, "n_trades": 13216, "mean_excess": 0.0021,
                     "ci_low": ci_low, "ci_high": 0.008})
        rows += [{**base, "year": y, "n_trades": 1000, "mean_excess": 0.0345, "ci_low": None, "ci_high": None}
                 for y in (2025, 2026)]
    return pd.DataFrame(rows).astype({"year": "Int64", "ci_low": float, "ci_high": float})


def test_no_results_no_card():
    assert charts.backtest_card(None) == ""
    assert charts.backtest_card(pd.DataFrame()) == ""


def test_card_shows_numbers_and_limits():
    page = charts.backtest_card(results())
    for shown in ["13,216", "45.7%", "+1.23%", "+0.21%", "-0.40%", "+0.80%", "+3.45%", "2025", "2026-12-25",
                  "hủy niêm yết", "75"]:
        assert shown in page
    assert ">Chưa có bằng chứng<" in page and ">Có ích<" not in page


def test_card_says_when_signal_is_useful():
    assert ">Có ích<" in charts.backtest_card(results(ci_low=0.001))


def test_card_survives_a_horizon_not_computed_yet():
    old = results()
    page = charts.backtest_card(old[old["horizon"] != 20])
    assert "10 phiên" in page and "20 phiên" not in page


@pytest.mark.skipif(not DB, reason="cần TEST_DATABASE_URL trỏ tới Postgres dùng để test")
def test_page_builds_with_and_without_backtest_table(tmp_path, monkeypatch):
    engine = create_engine(DB)
    with engine.begin() as conn:
        for t in ("daily_prices", "indicators", backtest.TABLE):
            conn.execute(text(f"DROP TABLE IF EXISTS {t}"))
    close = 20 + np.sin(np.arange(120) / 5)
    pd.concat([pd.DataFrame({
        "ticker": t, "trading_date": pd.bdate_range("2026-06-01", periods=120).date, "open": close, "high": close + 0.2,
        "low": close - 0.2, "close": close, "volume": 1000, "source": "test",
        "snapshot_date": pd.Timestamp("2026-12-26").date()}) for t in ("AAA", "BBB")]
    ).to_sql("daily_prices", engine, index=False)
    indicators.run(engine)
    monkeypatch.setattr(charts, "OUTPUT_DIR", str(tmp_path))

    page = open(charts.run(engine), encoding="utf-8").read()
    assert 'id="backtest"' not in page and "__BACKTEST__" not in page

    results().to_sql(backtest.TABLE, engine, index=False)
    page = open(charts.run(engine), encoding="utf-8").read()
    assert 'id="backtest"' in page and ">2025<" in page  # Postgres trả năm về dạng 2025.0
