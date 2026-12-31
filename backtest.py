"""Backtest tín hiệu MACD cắt lên đường tín hiệu, trên bảng price_history (chạy history.py trước).

Giá được xếp thành bảng rộng: mỗi dòng là một phiên, mỗi cột là một mã. Nhờ vậy "phiên sau" của
cả thị trường chỉ là dịch bảng đi một dòng: shift(-1).
"""
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sqlalchemy import text

from indicators import VN_TZ, ma_cross, macd, make_engine

SOURCE_TABLE = "price_history"
TABLE = "backtest_results"

# ---------------------------------------------------------------------------
# THIẾT LẬP: chốt trước khi xem kết quả, không chỉnh lại cho đẹp
# ---------------------------------------------------------------------------
HORIZONS = (3, 5, 10, 20)   # bán ở giá đóng cửa sau N phiên kể từ phiên mua
FEE = 0.0015                # phí môi giới mỗi chiều
TAX = 0.001                 # thuế thu nhập cá nhân, tính trên giá trị bán
WARMUP = 100                # bỏ các phiên đầu của mỗi mã: EMA chưa ổn định

CEILING_TOLERANCE = 0.005   # giá trần bị làm tròn theo bước giá nên thường thấp hơn đúng 7% một chút
HNX_MOVE = "2026-12-28"     # từ ngày này cổ phiếu niêm yết HNX chuyển sang HOSE, biên độ 7%
HNX = {"KSF", "KSV", "MBS", "PVS", "SHS", "HUT", "NTP", "TNG", "NVB", "THD"}
UPCOM = {"VGI", "ACV", "MVN", "MSR", "VEA", "FOX", "DRI", "QNS", "TVN", "PHP", "OIL", "DDV", "VGT"}
# shortcut: dùng sàn hiện tại (12/2026) cho cả quá khứ, cần bảng lịch sử chuyển sàn nếu muốn chính xác hơn


# ---------------------------------------------------------------------------
# QUY TẮC MUA BÁN
# Tham số ghi "Bảng" là DataFrame: dòng = phiên có tín hiệu, cột = mã.
# Phép tính pandas chạy trên cả bảng cùng lúc, không cần vòng lặp.
# ---------------------------------------------------------------------------
def can_buy(open_next, prev_close, band):
    """Có mua được ở giá mở cửa phiên sau không?

    open_next:  Bảng giá mở cửa phiên sau (trống nếu mã không giao dịch phiên đó)
    prev_close: Bảng giá đóng cửa phiên có tín hiệu
    band:       Bảng biên độ của phiên sau (0.07, 0.10 hoặc 0.15)
    Trả về Bảng True/False. False khi mở cửa ở giá trần (tăng >= band - CEILING_TOLERANCE)
    hoặc khi mã không giao dịch."""
    gain = open_next / prev_close - 1
    return gain < band - CEILING_TOLERANCE  # ô trống so sánh luôn ra False


def net_return(buy, sell, fee=FEE, tax=TAX):
    """Lãi của lệnh sau phí và thuế, dạng 0.05 = 5%.

    buy, sell: Bảng giá mua và Bảng giá bán
    Mua: trả tiền cổ phiếu cộng phí. Bán: nhận tiền cổ phiếu trừ phí và trừ thuế."""
    paid = buy * (1 + fee)
    received = sell * (1 - fee - tax)
    return received / paid - 1


def excess_return(net, gross, buyable):
    """Lãi của mỗi lệnh hơn mức chung của thị trường bao nhiêu?

    net:     Bảng lãi sau phí
    gross:   Bảng lãi trước phí của mọi mã, mua và bán cùng ngày
    buyable: Bảng True/False từ can_buy
    Mốc của mỗi phiên = trung bình `gross` của các mã mua được trong phiên đó.
    Trả về Bảng net trừ mốc của đúng phiên đó."""
    benchmark = gross.where(buyable).mean(axis=1)
    return net.sub(benchmark, axis=0)


# ---------------------------------------------------------------------------
# Khung backtest
# ---------------------------------------------------------------------------
def signals(close):
    """Bảng True ở phiên MACD cắt lên. Dùng đúng công thức của trang (indicators.py)."""
    out = pd.DataFrame(False, index=close.index, columns=close.columns)
    for ticker in close.columns:
        traded = close[ticker].dropna()
        line, signal, _ = macd(traded)
        up = ma_cross(line, signal) == "up"
        up.iloc[:WARMUP] = False
        out.loc[up.index[up], ticker] = True
    return out


def bands(dates, tickers):
    """Bảng biên độ giá có hiệu lực ở từng phiên."""
    out = pd.DataFrame(0.07, index=dates, columns=tickers)
    out.loc[out.index < HNX_MOVE, out.columns.isin(HNX)] = 0.10
    out.loc[:, out.columns.isin(UPCOM)] = 0.15
    return out


def build_trades(prices):
    """Dựng mọi lệnh từ bảng giá dài. Trả về (các lệnh, các tín hiệu bị bỏ).

    Mỗi tín hiệu cho tối đa 4 lệnh, một lệnh cho mỗi thời gian giữ."""
    table = prices.pivot(index="trading_date", columns="ticker", values=["open", "high", "low", "close"])
    open_, high, low, close = (table[c] for c in ["open", "high", "low", "close"])
    band = bands(close.index, close.columns)
    last_close = close.ffill()

    signal = signals(close)
    buy = open_.shift(-1)
    buyable = can_buy(buy, last_close, band.shift(-1))

    drop = close / last_close.shift(1) - 1
    locked = ((high == low) & (drop <= -(band - CEILING_TOLERANCE))).astype(float).where(close.notna())

    next_day = pd.Series(close.index, index=close.index).shift(-1)
    frames = []
    for h in HORIZONS:
        # mã nghỉ giao dịch đúng phiên bán: bfill lấy giá đóng cửa của phiên giao dịch kế tiếp
        sell = close.bfill().shift(-1 - h)
        net = net_return(buy, sell)
        excess = excess_return(net, sell / buy - 1, buyable)
        done = (signal & buyable & sell.notna()).stack()
        picked = done.index[done]
        frames.append(pd.DataFrame({
            "ticker": picked.get_level_values(1),
            "signal_date": picked.get_level_values(0),
            "buy_date": next_day.reindex(picked.get_level_values(0)).to_numpy(),
            "horizon": h,
            "net": net.stack().reindex(picked).to_numpy(),
            "excess": excess.stack().reindex(picked).to_numpy(),
            "locked_exit": (locked.bfill().shift(-1 - h).stack().reindex(picked) == 1).to_numpy(),
        }))

    # phiên cuối cùng chưa có phiên sau để mua: không tính là bị bỏ
    missed = (signal & ~buyable).iloc[:-1].stack()
    missed = missed.index[missed]
    traded_next = buy.notna().stack().reindex(missed).to_numpy(dtype=bool)
    skipped = pd.DataFrame({
        "ticker": missed.get_level_values(1),
        "signal_date": missed.get_level_values(0),
        "reason": ["trần" if t else "không giao dịch" for t in traded_next],
    })
    return pd.concat(frames, ignore_index=True), skipped


# ---------------------------------------------------------------------------
# Tổng hợp
# ---------------------------------------------------------------------------
def month_bootstrap(trades, n=2000, seed=0):
    """Khoảng tin cậy 95% của phần chênh lệch trung bình.

    Tín hiệu hay xuất hiện cùng lúc ở nhiều mã, nên các lệnh trong một tháng không độc lập. Vì vậy
    bốc lại cả tháng thay vì từng lệnh; bốc từng lệnh sẽ cho khoảng hẹp giả tạo."""
    month = trades["signal_date"].dt.to_period("M")
    by_month = trades.groupby(month)["excess"].agg(["sum", "count"]).to_numpy()
    picks = np.random.default_rng(seed).integers(len(by_month), size=(n, len(by_month)))
    totals = by_month[picks].sum(axis=1)
    low, high = np.percentile(totals[:, 0] / totals[:, 1], [2.5, 97.5])
    return float(low), float(high)


def summarize(trades, skipped):
    """Mỗi thời gian giữ có một dòng tổng (year trống) và mỗi năm một dòng."""
    rows = []
    for horizon, group in trades.groupby("horizon"):
        years = sorted(group["signal_date"].dt.year.unique())
        for year in [None, *years]:
            t = group if year is None else group[group["signal_date"].dt.year == year]
            s = skipped if year is None else skipped[skipped["signal_date"].dt.year == year]
            low, high = month_bootstrap(t) if year is None else (None, None)
            rows.append({
                "horizon": horizon, "year": year, "n_trades": len(t),
                "skipped_ceiling": int((s["reason"] == "trần").sum()),
                "skipped_no_trade": int((s["reason"] == "không giao dịch").sum()),
                "locked_exits": int(t["locked_exit"].sum()),
                "win_rate": (t["net"] > 0).mean(),
                "mean_net": t["net"].mean(), "mean_excess": t["excess"].mean(),
                "ci_low": low, "ci_high": high,
            })
    return pd.DataFrame(rows).astype({"year": "Int64", "ci_low": float, "ci_high": float})


def is_useful(summary, horizon):
    """Tiêu chí chốt trước khi xem kết quả: khoảng tin cậy nằm trên 0 VÀ dương ở đa số các năm."""
    rows = summary[summary["horizon"] == horizon]
    total, yearly = rows[rows["year"].isna()].iloc[0], rows[rows["year"].notna()]
    return bool(total["ci_low"] > 0 and (yearly["mean_excess"] > 0).mean() > 0.5)


def run(engine):
    with engine.connect() as conn:
        prices = pd.read_sql(text(f"SELECT ticker, trading_date, open, high, low, close FROM {SOURCE_TABLE}"), conn)
    if prices.empty:
        print(f"LỖI: bảng {SOURCE_TABLE} chưa có dữ liệu. Hãy chạy history.py trước.")
        sys.exit(1)
    prices["trading_date"] = pd.to_datetime(prices["trading_date"])

    trades, skipped = build_trades(prices)
    if trades.empty:
        print("LỖI: không có lệnh nào để tổng hợp.")
        sys.exit(1)
    summary = summarize(trades, skipped)
    summary["data_to"] = prices["trading_date"].max().date()
    summary["computed_at"] = datetime.now(ZoneInfo(VN_TZ)).replace(tzinfo=None)
    with engine.begin() as conn:
        summary.to_sql(TABLE, conn, if_exists="replace", index=False)

    print(summary.drop(columns=["data_to", "computed_at"]).to_string(index=False))
    for h in HORIZONS:
        print(f"Giữ {h} phiên: {'CÓ ÍCH' if is_useful(summary, h) else 'chưa có bằng chứng là có ích'}")
    # vài lệnh bất kỳ để đối chiếu tay với bảng giá
    print("\nĐối chiếu tay 3 lệnh:")
    print(trades.sample(min(3, len(trades)), random_state=0).to_string(index=False))


def main():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("LỖI: Chưa cấu hình DATABASE_URL.")
        sys.exit(1)
    run(make_engine(database_url))


if __name__ == "__main__":
    main()
