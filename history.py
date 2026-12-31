"""Tải lịch sử giá dài (từ 2013) của mọi mã trong WATCH_LIST vào bảng price_history.

Dùng cho backtest, chạy bằng tay khi cần. Bảng daily_prices (340 phiên, dùng cho trang hằng ngày)
không bị đụng tới.
"""
import os
import sys
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

from scraper import VN_TZ, WATCH_LIST, get_stock_data, make_engine

TABLE = "price_history"
MAX_SESSIONS = 6000        # nhiều hơn số phiên VNDirect có (~3.500), tức là lấy hết
MAX_CALENDAR_DAYS = 6000   # ~16 năm; VNDirect chỉ có từ 02/01/2013
JUMP_LIMIT = 0.155         # biên độ rộng nhất là 15% (UPCoM); vượt mức này là đáng ngờ

DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    ticker        TEXT             NOT NULL,
    trading_date  DATE             NOT NULL,
    open          DOUBLE PRECISION NOT NULL,
    high          DOUBLE PRECISION NOT NULL,
    low           DOUBLE PRECISION NOT NULL,
    close         DOUBLE PRECISION NOT NULL,
    volume        BIGINT           NOT NULL,
    source        TEXT,
    snapshot_date DATE,
    PRIMARY KEY (ticker, trading_date)
)
"""


def clean(df):
    """Bỏ phiên không giao dịch và dòng giá hỏng.

    Khi mã không giao dịch, VNDirect vẫn trả nến giả: thường là nến phẳng có khối lượng 0, đôi khi
    lặp lại nến cuối (cùng khối lượng) với giá chưa điều chỉnh, vd HHV 10-19/01/2022. Giữ lại thì
    backtest sẽ tưởng là mua bán được trong phiên đó."""
    ok = (df[["open", "high", "low", "close"]] > 0).all(axis=1) & (df["volume"] > 0).fillna(False)
    df = df[ok.astype(bool)].reset_index(drop=True)
    bars, prev = df[["open", "high", "low", "close"]], df[["open", "high", "low", "close"]].shift(1)
    same_price = (bars == prev).all(axis=1)
    jump = (bars["close"] / prev["close"] - 1).abs() > JUMP_LIMIT
    repeated = (df["volume"] == df["volume"].shift(1)).fillna(False).astype(bool) & (same_price | jump)
    return df[~repeated].reset_index(drop=True)


def price_warnings(df):
    """Các bước nhảy giá lớn hơn mọi biên độ sàn: thường do giá chưa điều chỉnh hoặc ngày đầu lên sàn."""
    change = df["close"].pct_change()
    return [
        f"{df.at[i, 'ticker']} ngày {df.at[i, 'trading_date']}: giá đổi {change[i]:+.1%} so với phiên trước"
        for i in change.index[change.abs() > JUMP_LIMIT]
    ]


def save_ticker(df, engine):
    """Thay toàn bộ lịch sử của một mã trong một transaction, để giá điều chỉnh luôn nhất quán."""
    with engine.begin() as conn:
        conn.execute(text(f"DELETE FROM {TABLE} WHERE ticker = :t"), {"t": df.at[0, "ticker"]})
        df.to_sql(TABLE, conn, if_exists="append", index=False, method="multi", chunksize=1000)


def loses_history(df, engine):
    """True nếu bản mới bắt đầu muộn hơn bản đang lưu quá 30 ngày: nguồn trả thiếu, hoặc phải dùng
    nguồn dự phòng có lịch sử ngắn. Khi đó giữ bản cũ."""
    with engine.connect() as conn:
        first = conn.execute(text(f"SELECT MIN(trading_date) FROM {TABLE} WHERE ticker = :t"),
                             {"t": df.at[0, "ticker"]}).scalar()
    return first is not None and date.fromisoformat(df.at[0, "trading_date"]) > first + timedelta(days=30)


def main():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("LỖI: Chưa cấu hình DATABASE_URL.")
        sys.exit(1)
    engine = make_engine(database_url)
    with engine.begin() as conn:
        conn.execute(text(DDL))

    snapshot_date = datetime.now(ZoneInfo(VN_TZ)).date()
    failed, warnings = [], []
    for ticker in WATCH_LIST:
        df = get_stock_data(ticker, snapshot_date, keep=MAX_SESSIONS, calendar_days=MAX_CALENDAR_DAYS)
        if not df.empty:
            df = clean(df)
        if df.empty or loses_history(df, engine):
            failed.append(ticker)
        else:
            warnings += price_warnings(df)
            save_ticker(df, engine)
            print(f"   {ticker:<6} {len(df):>5} phiên, từ {df.at[0, 'trading_date']}")
        time.sleep(0.5)

    print(f"Đã lưu {len(WATCH_LIST) - len(failed)}/{len(WATCH_LIST)} mã vào bảng {TABLE}.")
    for w in warnings:
        print(f"CẢNH BÁO: {w}")
    if failed:
        print(f"CẢNH BÁO: không tải được đủ, giữ lịch sử cũ của: {', '.join(failed)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
