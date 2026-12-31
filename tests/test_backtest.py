import os

import numpy as np
import pandas as pd
import pytest
from pytest import approx
from sqlalchemy import create_engine

import backtest as bt
import indicators


def cell(x):
    """Một con số thành bảng 1 phiên x 1 mã, đúng dạng mà các hàm nhận."""
    return pd.DataFrame({"AAA": [x]}, index=pd.to_datetime(["2026-01-05"]), dtype=float)


# ---------------------------------------------------------------------------
# Quy tắc mua bán
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("open_next, band, expected", [
    (10.60, 0.07, True),     # mở cửa +6%: mua được
    (9.50, 0.07, True),      # mở cửa giảm: mua được
    (10.70, 0.07, False),    # giá trần HOSE
    (10.66, 0.07, False),    # trần thật bị làm tròn xuống theo bước giá, vẫn là trần
    (10.70, 0.10, True),     # HNX biên độ 10%: +7% chưa phải trần
    (np.nan, 0.07, False),   # phiên đó mã không giao dịch
])
def test_can_buy(open_next, band, expected):
    assert bool(bt.can_buy(cell(open_next), cell(10), cell(band)).iloc[0, 0]) is expected


def test_net_return():
    # mua 10, bán 11: bỏ ra 10 x 1,0015; nhận về 11 x (1 - 0,0015 - 0,001)
    assert bt.net_return(cell(10), cell(11)).iloc[0, 0] == approx(11 * 0.9975 / (10 * 1.0015) - 1)


def test_net_return_flat_price_loses_costs():
    assert bt.net_return(cell(10), cell(10)).iloc[0, 0] == approx(-0.004, abs=1e-4)


def test_net_return_uses_given_costs():
    assert bt.net_return(cell(10), cell(11), fee=0, tax=0).iloc[0, 0] == approx(0.10)


def test_excess_return():
    days = pd.to_datetime(["2026-01-05", "2026-01-06"])
    gross = pd.DataFrame({"AAA": [0.02, 0.00], "BBB": [0.04, 0.10], "CCC": [0.30, 0.20]}, index=days)
    buyable = pd.DataFrame({"AAA": [True, True], "BBB": [True, True], "CCC": [False, True]}, index=days)
    net = gross - 0.004
    out = bt.excess_return(net, gross, buyable)
    # ngày 1: CCC không mua được nên mốc = (2% + 4%) / 2 = 3%; ngày 2: mốc = (0 + 10% + 20%) / 3 = 10%
    assert out.loc[days[0], "AAA"] == approx(0.016 - 0.03)
    assert out.loc[days[1], "BBB"] == approx(0.096 - 0.10)


# ---------------------------------------------------------------------------
# Phần khung: dùng bản giả của ba hàm trên để không phụ thuộc vào chúng
# ---------------------------------------------------------------------------
@pytest.fixture
def simple_rules(monkeypatch):
    monkeypatch.setattr(bt, "can_buy", lambda o, p, band: o.notna() & (o / p < 1.065))
    monkeypatch.setattr(bt, "net_return", lambda buy, sell, fee=0, tax=0: sell / buy - 1)
    monkeypatch.setattr(bt, "excess_return", lambda net, gross, buyable: net - 1)


def long_prices(n=300, seed=1, tickers=("AAA", "BBB")):
    rng = np.random.default_rng(seed)
    frames = []
    for t in tickers:
        close = 20 * np.exp(np.cumsum(rng.normal(0, 0.015, n)))
        frames.append(pd.DataFrame({
            "ticker": t, "trading_date": pd.bdate_range("2025-01-01", periods=n),
            "open": close * 0.999, "high": close * 1.01, "low": close * 0.99, "close": close, "volume": 1000}))
    return pd.concat(frames, ignore_index=True)


def wide(prices, col="close"):
    return prices.pivot(index="trading_date", columns="ticker", values=col)


def force_signal(monkeypatch, *positions):
    """Đặt tín hiệu ở đúng các phiên cho trước của mã AAA."""
    def fake(close):
        out = pd.DataFrame(False, index=close.index, columns=close.columns)
        for i in positions:
            out.iloc[i, 0] = True
        return out
    monkeypatch.setattr(bt, "signals", fake)


def test_no_lookahead():
    close = wide(long_prices())
    changed = close.copy()
    changed.iloc[201:] *= 1.5
    before, after = bt.signals(close), bt.signals(changed)
    assert before.to_numpy().any()
    pd.testing.assert_frame_equal(before.iloc[:201], after.iloc[:201])


def test_signal_matches_page():
    prices = long_prices()
    page = indicators.compute(prices.assign(snapshot_date="2026-12-26"))
    page["trading_date"] = pd.to_datetime(page["trading_date"])
    page_up = page.pivot(index="trading_date", columns="ticker", values="macd_cross") == "up"
    ours = bt.signals(wide(prices))
    assert not ours.iloc[:bt.WARMUP].to_numpy().any()
    assert (ours.iloc[bt.WARMUP:].to_numpy() == page_up.iloc[bt.WARMUP:].to_numpy()).all()


def test_short_history_has_no_signal():
    assert not bt.signals(wide(long_prices(n=60))).to_numpy().any()


def test_buy_next_open_sell_close_after_h(simple_rules, monkeypatch):
    prices = long_prices()
    force_signal(monkeypatch, 150)
    trades, skipped = bt.build_trades(prices)
    o, c = wide(prices, "open")["AAA"], wide(prices)["AAA"]
    assert list(trades["horizon"]) == list(bt.HORIZONS) and skipped.empty
    assert set(trades["buy_date"]) == {o.index[151]}
    for r in trades.itertuples():
        assert r.net == approx(c.iloc[151 + r.horizon] / o.iloc[151] - 1)


def test_last_session_signal_is_pending(simple_rules, monkeypatch):
    force_signal(monkeypatch, 299)
    trades, skipped = bt.build_trades(long_prices())
    assert trades.empty and skipped.empty


def test_unfinished_holding_is_left_out(simple_rules, monkeypatch):
    force_signal(monkeypatch, 292)  # mua ở 293, chỉ còn 6 phiên sau đó
    trades, _ = bt.build_trades(long_prices())
    assert list(trades["horizon"]) == [3, 5]


def test_halted_exit_sells_next_traded_close(simple_rules, monkeypatch):
    prices = long_prices()
    force_signal(monkeypatch, 150)
    days = wide(prices).index
    halted = (prices["ticker"] == "AAA") & prices["trading_date"].isin(days[154:156])  # nghỉ đúng phiên bán T+3
    trades, _ = bt.build_trades(prices[~halted])
    c, o = wide(prices)["AAA"], wide(prices, "open")["AAA"]
    assert trades.set_index("horizon").at[3, "net"] == approx(c.iloc[156] / o.iloc[151] - 1)


def test_skipped_reasons(simple_rules, monkeypatch):
    prices = long_prices()
    force_signal(monkeypatch, 150, 170)
    days = wide(prices).index
    aaa = prices["ticker"] == "AAA"
    prices.loc[aaa & (prices["trading_date"] == days[151]), "open"] = wide(prices)["AAA"].iloc[150] * 1.07
    prices = prices[~(aaa & (prices["trading_date"] == days[171]))]
    trades, skipped = bt.build_trades(prices)
    assert trades.empty
    assert list(skipped["reason"]) == ["trần", "không giao dịch"]


def test_hnx_band_changes_on_2026_12_28():
    b = bt.bands(pd.to_datetime(["2026-12-23", "2026-12-28"]), ["HPG", "SHS", "VGI"])
    assert b.values.tolist() == [[0.07, 0.10, 0.15], [0.07, 0.07, 0.15]]


def test_locked_floor_exit_is_flagged(simple_rules, monkeypatch):
    prices = long_prices()
    force_signal(monkeypatch, 150)
    days = wide(prices).index
    floor = wide(prices)["AAA"].iloc[153] * 0.93
    row = (prices["ticker"] == "AAA") & (prices["trading_date"] == days[154])
    prices.loc[row, ["open", "high", "low", "close"]] = floor
    trades, _ = bt.build_trades(prices)
    assert list(trades["locked_exit"]) == [True, False, False, False]


# ---------------------------------------------------------------------------
# Tổng hợp kết quả
# ---------------------------------------------------------------------------
def trade_list(excess, dates, horizon=5):
    excess = np.asarray(excess, dtype=float)
    dates = pd.to_datetime(dates)
    return pd.DataFrame({"ticker": "AAA", "signal_date": dates, "buy_date": dates, "horizon": horizon,
                         "net": excess + 0.01, "excess": excess, "locked_exit": False})


def test_summary_counts_and_means():
    trades = trade_list([0.02, -0.04, 0.03, 0.01], ["2024-03-01", "2024-05-02", "2025-02-03", "2025-02-04"])
    trades.loc[0, "locked_exit"] = True
    skipped = pd.DataFrame({"ticker": "AAA", "signal_date": pd.to_datetime(["2024-06-03", "2025-06-03", "2025-06-04"]),
                            "reason": ["trần", "trần", "không giao dịch"]})
    out = bt.summarize(trades, skipped)
    total = out[(out["horizon"] == 5) & out["year"].isna()].iloc[0]
    assert total["n_trades"] == 4 and total["win_rate"] == 0.75
    assert total["mean_net"] == approx(0.015) and total["mean_excess"] == approx(0.005)
    assert (total["skipped_ceiling"], total["skipped_no_trade"], total["locked_exits"]) == (2, 1, 1)
    assert total["ci_low"] <= total["mean_excess"] <= total["ci_high"]
    y2025 = out[(out["horizon"] == 5) & (out["year"] == 2025)].iloc[0]
    assert y2025["n_trades"] == 2 and y2025["mean_excess"] == approx(0.02) and y2025["skipped_ceiling"] == 1
    assert pd.isna(y2025["ci_low"])


def test_bootstrap_is_repeatable():
    trades = trade_list(np.linspace(-0.05, 0.06, 60), pd.date_range("2020-01-01", periods=60, freq="MS"))
    assert bt.month_bootstrap(trades) == bt.month_bootstrap(trades)


def test_bootstrap_wider_when_signals_cluster():
    values = np.repeat([-0.05, 0.01, 0.06], 20)
    spread = trade_list(values, pd.date_range("2020-01-01", periods=60, freq="MS"))
    clustered = trade_list(values, np.repeat(["2020-01-02", "2020-02-03", "2020-03-02"], 20))
    width = [high - low for low, high in (bt.month_bootstrap(clustered), bt.month_bootstrap(spread))]
    assert width[0] > 1.5 * width[1]


@pytest.mark.parametrize("ci_low, yearly, expected", [
    (0.001, [0.01, 0.02, -0.01], True),
    (-0.001, [0.01, 0.02, 0.01], False),   # khoảng tin cậy chạm 0
    (0.001, [0.09, -0.01], False),         # chỉ nhờ một nửa số năm
])
def test_is_useful_needs_both_conditions(ci_low, yearly, expected):
    summary = pd.DataFrame({"horizon": 5, "year": [None, *range(2020, 2020 + len(yearly))],
                            "mean_excess": [0.01, *yearly], "ci_low": [ci_low] + [None] * len(yearly)})
    assert bt.is_useful(summary, 5) is expected


@pytest.mark.skipif("TEST_DATABASE_URL" not in os.environ, reason="cần TEST_DATABASE_URL trỏ tới Postgres dùng để test")
def test_main_saves_results_and_can_rerun(simple_rules, monkeypatch):
    url = os.environ["TEST_DATABASE_URL"]
    engine = create_engine(url)
    prices = long_prices()
    prices.assign(trading_date=prices["trading_date"].dt.date).to_sql("price_history", engine, index=False,
                                                                       if_exists="replace")
    monkeypatch.setenv("DATABASE_URL", url)
    bt.main()
    bt.main()
    saved = pd.read_sql(f"SELECT * FROM {bt.TABLE}", engine)
    assert sorted(saved.loc[saved["year"].isna(), "horizon"]) == list(bt.HORIZONS)
    assert set(saved["data_to"]) == {prices["trading_date"].max().date()}
