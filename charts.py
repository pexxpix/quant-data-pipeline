"""Vẽ biểu đồ giá (kèm MA50), RSI, MFI, CMF, ADX của từng mã và độ rộng thị trường từ bảng indicators.

Kết quả là một trang web duy nhất: site/index.html
- Độ rộng thị trường: số mã lập đỉnh / đáy 52 tuần mỗi phiên
- Bảng tổng quan phiên gần nhất (bấm vào một mã để xem biểu đồ của mã đó)
- Ô chọn mã và biểu đồ 5 tầng: giá đóng cửa, RSI, MFI, CMF, ADX (+DI / -DI)
Chỉ báo được tính trên toàn bộ lịch sử đã lưu, nhưng chỉ vẽ DISPLAY_SESSIONS phiên gần nhất.

Chạy sau indicators.py. Trên GitHub Actions, thư mục site/ được đăng lên GitHub Pages.
"""
import html
import json
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
from plotly.offline import get_plotlyjs_version
from plotly.subplots import make_subplots
from sqlalchemy import inspect, text

from backtest import FEE, TAX, is_useful
from backtest import TABLE as BACKTEST_TABLE
# Dùng chung ngưỡng và cách kết nối với indicators.py để hai file luôn khớp nhau
from indicators import (
    ADX_NO_TREND,
    ADX_TREND,
    CMF_THRESHOLD,
    HIGH_LOW_LOOKBACK,
    MA_FAST,
    MA_PERIOD,
    MA_SLOW,
    MACD_FAST,
    MACD_SIGNAL,
    MACD_SLOW,
    MFI_OVERBOUGHT,
    MFI_OVERSOLD,
    RSI_OVERBOUGHT,
    RSI_OVERSOLD,
    make_engine,
)

OUTPUT_DIR = "site"
VN_TZ = "Asia/Ho_Chi_Minh"
DISPLAY_SESSIONS = 90  # số phiên gần nhất được vẽ trên biểu đồ

# Số phiên lịch sử (tính từ phiên đầu tiên có dữ liệu của mã) trước khi chỉ báo ổn định.
# Thử trên 300 chuỗi giá mô phỏng: RSI và +DI/-DI khớp với giá trị tính từ lịch sử dài
# (sai lệch < 2 điểm, 95% trường hợp) sau ~45 phiên; ADX làm mượt hai lần nên cần ~70 phiên.
# Với lịch sử dài (scraper giữ 340 phiên) cả 90 phiên hiển thị đều đã ổn định; nét đứt mờ
# chỉ còn xuất hiện ở mã mới niêm yết, chưa đủ lịch sử.
RSI_RELIABLE_AFTER = 45
ADX_RELIABLE_AFTER = 70
DI_RELIABLE_AFTER = 45

QUERY = """
SELECT ticker, trading_date, close, rsi_14, mfi_14, cmf_20,
       adx_14, plus_di_14, minus_di_14, ma_50, above_ma50, ma_10, ma_20, ma_cross,
       macd, macd_signal, macd_hist, macd_cross,
       rsi_zone, mfi_zone, cmf_signal, adx_signal,
       new_high_52w, new_low_52w
FROM indicators
ORDER BY ticker, trading_date
"""

# Bộ lọc "Top biến động + thanh khoản": chỉnh các con số ở đây
SCREEN_SESSIONS = 3       # so giá hiện tại với giá đóng cửa N phiên trước + KL trung bình N phiên gần nhất
SCREEN_BASE_SESSIONS = 5  # khối lượng nền: trung bình M phiên ngay trước N phiên đó (không chồng lấn)
SCREEN_VOL_MULT = 1.5     # KL trung bình N phiên gần nhất >= hệ số này x KL nền
SCREEN_TOP = 20           # số mã hiển thị

# Lấy từ daily_prices (giá gốc), cùng logic với truy vấn chạy tay trên Neon SQL Editor
SCREEN_QUERY = """
WITH p AS (
    SELECT ticker, trading_date, close, volume,
           ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY trading_date DESC) AS rn
    FROM daily_prices
),
agg AS (
    SELECT ticker,
           MAX(trading_date) FILTER (WHERE rn = 1)       AS last_date,
           MAX(close)        FILTER (WHERE rn = 1)       AS close_now,
           MAX(close)        FILTER (WHERE rn = :n + 1)  AS close_before,
           AVG(volume)       FILTER (WHERE rn <= :n)     AS vol_recent,
           AVG(volume)       FILTER (WHERE rn >  :n)     AS vol_base,
           COUNT(*)                                      AS n_rows
    FROM p
    WHERE rn <= :n + :base
    GROUP BY ticker
)
SELECT ticker,
       last_date,
       close_before,
       close_now,
       100 * (close_now / close_before - 1)  AS pct,
       vol_recent,
       vol_base,
       vol_recent / vol_base                 AS vol_ratio,
       close_now * vol_recent / 1e6          AS value_bn
FROM agg
WHERE n_rows = :n + :base                -- chỉ xét mã có đủ dữ liệu
  AND vol_base > 0
  AND vol_recent >= :mult * vol_base     -- điều kiện thanh khoản
  AND close_before > 0
ORDER BY pct DESC                        -- tăng mạnh nhất lên đầu
LIMIT :top
"""

# Bộ lọc "Top tăng giá phiên hôm nay": so với giá đóng cửa phiên liền trước.
# Mã "đột biến" = tăng >= GAINER_SURGE_PCT, KL >= GAINER_VOL_MULT x TB KL GAINER_VOL_SESSIONS phiên trước
# (không tính phiên hôm nay) và đóng cửa ở nửa trên cây nến. Mã đột biến luôn được hiện, kể cả ngoài top.
GAINER_TOP = 20
GAINER_SURGE_PCT = 4.0
GAINER_VOL_SESSIONS = 10
GAINER_VOL_MULT = 2.0
GAINER_CLOSE_POS = 0.5    # (giá đóng cửa - thấp nhất) / (cao nhất - thấp nhất)

GAINER_QUERY = """
WITH p AS (
    SELECT ticker, trading_date, high, low, close, volume,
           LAG(close) OVER w                                                AS prev_close,
           AVG(volume) OVER (w ROWS BETWEEN :vol_n PRECEDING AND 1 PRECEDING) AS vol_base,
           COUNT(*)    OVER (w ROWS BETWEEN :vol_n PRECEDING AND 1 PRECEDING) AS n_base
    FROM daily_prices
    WINDOW w AS (PARTITION BY ticker ORDER BY trading_date)
),
today AS (
    SELECT ticker, trading_date AS last_date, prev_close, close AS close_now, volume,
           100 * (close / prev_close - 1)                              AS pct,
           CASE WHEN n_base = :vol_n AND vol_base > 0 THEN volume / vol_base END AS vol_ratio,
           close * volume / 1e6                                        AS value_bn,
           -- high = low (trần trắng bên bán) coi như đóng cửa ở đỉnh nến
           COALESCE((close - low) / NULLIF(high - low, 0), 1)          AS close_pos
    FROM p
    WHERE trading_date = (SELECT MAX(trading_date) FROM daily_prices)  -- mã thiếu phiên mới nhất bị loại
      AND prev_close > 0
),
ranked AS (
    SELECT *,
           (pct >= :surge_pct AND vol_ratio >= :mult AND close_pos >= :close_pos) AS surge,
           ROW_NUMBER() OVER (ORDER BY pct DESC)                            AS rank_pct
    FROM today
)
SELECT ticker, last_date, prev_close, close_now, pct, volume, vol_ratio, value_bn, surge
FROM ranked
WHERE rank_pct <= :top OR surge
ORDER BY pct DESC                        -- tăng mạnh nhất lên đầu
"""

# Bộ lọc "Tăng giá liên tiếp": mã có giá đóng cửa tăng ít nhất STREAK_MIN phiên liền, tính đến phiên mới nhất
STREAK_MIN = 3

STREAK_QUERY = """
WITH p AS (
    SELECT ticker, trading_date, close, volume,
           close > LAG(close) OVER (PARTITION BY ticker ORDER BY trading_date) AS tang,
           ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY trading_date DESC)  AS rn
    FROM daily_prices
),
streak AS (
    -- chuỗi tăng tính ngược từ phiên mới nhất, dừng ở phiên đầu tiên không tăng
    SELECT ticker, MIN(rn) FILTER (WHERE tang IS NOT TRUE) - 1 AS so_phien_tang
    FROM p
    GROUP BY ticker
)
SELECT s.ticker,
       now_.trading_date                      AS last_date,
       s.so_phien_tang                        AS streak,
       start_.close                           AS close_start,
       now_.close                             AS close_now,
       100 * (now_.close / start_.close - 1)  AS pct,
       now_.close * now_.volume / 1e6         AS value_bn
FROM streak s
JOIN p now_   ON now_.ticker   = s.ticker AND now_.rn   = 1
JOIN p start_ ON start_.ticker = s.ticker AND start_.rn = s.so_phien_tang + 1
WHERE s.so_phien_tang >= :min_streak
ORDER BY s.so_phien_tang DESC, pct DESC
"""

COLORS = {"price": "#2563eb", "rsi": "#7c3aed", "mfi": "#0891b2", "up": "#16a34a", "down": "#dc2626",
          "adx": "#1e293b", "ma": "#d97706", "ma_fast": "#db2777", "ma_slow": "#0d9488"}


def build_figure(df: pd.DataFrame) -> go.Figure:
    x = df["trading_date"]
    fig = make_subplots(
        rows=5, cols=1, shared_xaxes=True, vertical_spacing=0.05,
        row_heights=[0.32, 0.17, 0.17, 0.17, 0.17],
        subplot_titles=(
            f"Giá đóng cửa (nghìn đồng) · <span style='color:{COLORS['ma_fast']}'>MA{MA_FAST}</span> "
            f"<span style='color:{COLORS['ma_slow']}'>MA{MA_SLOW}</span> "
            f"<span style='color:{COLORS['ma']}'>MA{MA_PERIOD}</span> · "
            f"<span style='color:{COLORS['up']}'>▲</span> MA{MA_FAST} cắt lên MA{MA_SLOW}",
            f"RSI 14 phiên (quá mua ≥ {RSI_OVERBOUGHT}, quá bán ≤ {RSI_OVERSOLD})",
            f"MFI 14 phiên (quá mua ≥ {MFI_OVERBOUGHT}, quá bán ≤ {MFI_OVERSOLD})",
            "CMF 20 phiên (dương = tiền vào, âm = tiền ra)",
            f"ADX 14 phiên (≥ {ADX_TREND}: có xu hướng) · "
            "<span style='color:#16a34a'>+DI</span>/<span style='color:#dc2626'>−DI</span>",
        ),
    )

    # 1) Giá + đường MA50 (cam)
    fig.add_trace(go.Scatter(x=x, y=df["ma_50"], name=f"MA{MA_PERIOD}", mode="lines",
                             line=dict(color=COLORS["ma"], width=1.8)), row=1, col=1)
    fig.add_trace(go.Scatter(x=x, y=df["ma_20"], name=f"MA{MA_SLOW}", mode="lines",
                             line=dict(color=COLORS["ma_slow"], width=1.4)), row=1, col=1)
    fig.add_trace(go.Scatter(x=x, y=df["ma_10"], name=f"MA{MA_FAST}", mode="lines",
                             line=dict(color=COLORS["ma_fast"], width=1.4)), row=1, col=1)
    fig.add_trace(go.Scatter(x=x, y=df["close"], name="Giá", mode="lines",
                             line=dict(color=COLORS["price"], width=2)), row=1, col=1)
    # đánh dấu các phiên MA10 cắt lên MA20 (tam giác xanh dưới đường MA20)
    ups = df[df["ma_cross"] == "up"]
    if not ups.empty:
        fig.add_trace(go.Scatter(x=ups["trading_date"], y=ups["ma_20"], name=f"MA{MA_FAST} cắt lên MA{MA_SLOW}",
                                 mode="markers", marker=dict(symbol="triangle-up", size=11, color=COLORS["up"],
                                                             line=dict(color="#fff", width=1))), row=1, col=1)

    # 2) RSI: phần đầu cửa sổ (chưa ổn định) vẽ nét đứt mờ, phần sau vẽ nét liền
    add_warmup_line(fig, df, "rsi_14", "RSI", COLORS["rsi"], 2, RSI_RELIABLE_AFTER, row=2)
    add_zone_lines(fig, row=2, low=RSI_OVERSOLD, high=RSI_OVERBOUGHT)

    # 3) MFI
    fig.add_trace(go.Scatter(x=x, y=df["mfi_14"], name="MFI", mode="lines",
                             line=dict(color=COLORS["mfi"], width=2)), row=3, col=1)
    add_zone_lines(fig, row=3, low=MFI_OVERSOLD, high=MFI_OVERBOUGHT)

    # 4) CMF: cột xanh khi dương, đỏ khi âm
    bar_colors = [COLORS["up"] if v >= 0 else COLORS["down"] for v in df["cmf_20"].fillna(0)]
    fig.add_trace(go.Bar(x=x, y=df["cmf_20"], name="CMF", marker_color=bar_colors), row=4, col=1)
    fig.add_hline(y=0, line_color="#6b7280", line_width=1, row=4, col=1)
    for level in (CMF_THRESHOLD, -CMF_THRESHOLD):
        fig.add_hline(y=level, line_color="#9ca3af", line_width=1, line_dash="dot", row=4, col=1)

    # 5) ADX: +DI xanh, -DI đỏ, ADX đậm nằm trên cùng; dải xám 20-25 là vùng chuyển tiếp
    #    (vẽ dải sau khi có đường: Plotly bỏ qua đường ngang trên tầng chưa có dữ liệu)
    add_warmup_line(fig, df, "plus_di_14", "+DI", COLORS["up"], 1.5, DI_RELIABLE_AFTER, row=5)
    add_warmup_line(fig, df, "minus_di_14", "−DI", COLORS["down"], 1.5, DI_RELIABLE_AFTER, row=5)
    add_warmup_line(fig, df, "adx_14", "ADX", COLORS["adx"], 2.5, ADX_RELIABLE_AFTER, row=5)
    add_zone_lines(fig, row=5, low=ADX_NO_TREND, high=ADX_TREND)

    fig.update_yaxes(range=[0, 100], row=2, col=1)
    fig.update_yaxes(range=[0, 100], row=3, col=1)
    dmi_max = df[["adx_14", "plus_di_14", "minus_di_14"]].max().max()
    fig.update_yaxes(range=[0, max(50, (0 if pd.isna(dmi_max) else dmi_max) + 5)], row=5, col=1)

    # Ẩn khoảng trống cuối tuần và ngày nghỉ lễ để các phiên nằm liền nhau
    dates = pd.to_datetime(x)
    weekdays = pd.bdate_range(dates.min(), dates.max())
    holidays = [d.strftime("%Y-%m-%d") for d in weekdays.difference(dates)]
    fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"]), dict(values=holidays)])

    fig.update_layout(
        height=1040, showlegend=False, template="plotly_white", hovermode="x unified",
        margin=dict(l=55, r=20, t=40, b=30), bargap=0.15,
    )
    for ann in fig.layout.annotations:  # tiêu đề từng tầng: canh trái, chữ nhỏ
        ann.update(x=0, xanchor="left", font=dict(size=13))
    return fig


def add_warmup_line(fig, df, col, name, color, width, reliable_after, row):
    """Vẽ một đường chỉ báo: các phiên mà mã chưa có đủ `reliable_after` phiên lịch sử
    (cột `pos`, đếm từ phiên đầu tiên của mã) vẽ nét đứt mờ, phần sau nét liền."""
    early = df[df["pos"] <= reliable_after]
    late = df[df["pos"] >= reliable_after]
    if early[col].notna().any():
        fig.add_trace(go.Scatter(x=early["trading_date"], y=early[col], name=f"{name} (chưa ổn định)",
                                 mode="lines", opacity=0.45,
                                 line=dict(color=color, width=max(width - 0.5, 1), dash="dot")), row=row, col=1)
    fig.add_trace(go.Scatter(x=late["trading_date"], y=late[col], name=name, mode="lines",
                             line=dict(color=color, width=width)), row=row, col=1)


def ticker_list(tickers, limit=12):
    tickers = sorted(tickers)
    if not tickers:
        return "–"
    shown = ", ".join(tickers[:limit])
    return shown + (f" +{len(tickers) - limit} mã" if len(tickers) > limit else "")


def breadth_table(data: pd.DataFrame) -> pd.DataFrame:
    """Mỗi phiên: số mã lập đỉnh / đáy 52 tuần, số mã đủ dữ liệu để xét, và tên các mã."""
    eligible = data[data["new_high_52w"].notna()]
    if eligible.empty:
        return pd.DataFrame()
    is_high = eligible["new_high_52w"].fillna(False).astype(bool)
    is_low = eligible["new_low_52w"].fillna(False).astype(bool)
    g = eligible.groupby("trading_date")
    out = pd.DataFrame({
        "highs": is_high.groupby(eligible["trading_date"]).sum(),
        "lows": is_low.groupby(eligible["trading_date"]).sum(),
        "eligible": g.size(),
        "high_names": eligible[is_high].groupby("trading_date")["ticker"].apply(list),
        "low_names": eligible[is_low].groupby("trading_date")["ticker"].apply(list),
    })
    for col in ("high_names", "low_names"):
        out[col] = out[col].apply(lambda v: v if isinstance(v, list) else [])
    return out.sort_index().tail(DISPLAY_SESSIONS).reset_index()


def build_breadth_figure(b: pd.DataFrame) -> go.Figure:
    x = b["trading_date"]
    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=x, y=b["highs"], name="Lập đỉnh 52 tuần", marker_color=COLORS["up"],
        customdata=list(zip(b["eligible"], b["high_names"].apply(ticker_list))),
        hovertemplate="%{y} mã lập đỉnh / %{customdata[0]} mã<br>%{customdata[1]}<extra></extra>",
    ))
    fig.add_trace(go.Bar(
        x=x, y=-b["lows"], name="Lập đáy 52 tuần", marker_color=COLORS["down"],
        customdata=list(zip(b["eligible"], b["low_names"].apply(ticker_list), b["lows"])),
        hovertemplate="%{customdata[2]} mã lập đáy / %{customdata[0]} mã<br>%{customdata[1]}<extra></extra>",
    ))
    fig.add_hline(y=0, line_color="#6b7280", line_width=1)
    dates = pd.to_datetime(x)
    weekdays = pd.bdate_range(dates.min(), dates.max())
    holidays = [d.strftime("%Y-%m-%d") for d in weekdays.difference(dates)]
    fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"]), dict(values=holidays)])
    peak = max(5, int(b["highs"].max()), int(b["lows"].max()))
    fig.update_yaxes(range=[-peak * 1.15, peak * 1.15], tickformat="d",
                     title=dict(text="đáy  ←  số mã  →  đỉnh", font=dict(size=11)))
    fig.update_layout(
        height=280, barmode="relative", showlegend=False, template="plotly_white",
        hovermode="x unified", margin=dict(l=55, r=20, t=10, b=30), bargap=0.15,
    )
    return fig


def market_breadth_table(data: pd.DataFrame) -> pd.DataFrame:
    """Độ rộng thị trường mỗi phiên (DISPLAY_SESSIONS phiên gần nhất): số mã tăng (adv),
    giảm (dec), đứng giá (unch) so với giá đóng cửa phiên trước của chính mã đó."""
    d = data[["ticker", "trading_date", "close"]].copy()
    d["chg"] = d.groupby("ticker")["close"].diff()
    d = d.dropna(subset=["chg"])
    if d.empty:
        return pd.DataFrame()
    g = d.groupby("trading_date")["chg"]
    out = pd.DataFrame({
        "adv": g.apply(lambda c: int((c > 0).sum())),
        "dec": g.apply(lambda c: int((c < 0).sum())),
        "unch": g.apply(lambda c: int((c == 0).sum())),
    })
    return out.sort_index().tail(DISPLAY_SESSIONS).reset_index()


def build_market_breadth_figure(m: pd.DataFrame) -> go.Figure:
    """Mỗi phiên: cột xanh (hướng lên) = số mã tăng, cột đỏ (hướng xuống) = số mã giảm."""
    x = m["trading_date"]
    info = list(zip(m["adv"], m["dec"], m["unch"], m["adv"] + m["dec"] + m["unch"]))
    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=x, y=m["adv"], name="Số mã tăng", marker_color=COLORS["up"], customdata=info,
        hovertemplate="<b>%{customdata[0]} mã tăng</b> · %{customdata[1]} mã giảm · "
                      "%{customdata[2]} đứng giá (trên %{customdata[3]} mã)<extra></extra>",
    ))
    fig.add_trace(go.Bar(
        x=x, y=-m["dec"], name="Số mã giảm", marker_color=COLORS["down"], hoverinfo="skip",
    ))
    fig.add_hline(y=0, line_color="#6b7280", line_width=1)
    dates = pd.to_datetime(x)
    weekdays = pd.bdate_range(dates.min(), dates.max())
    holidays = [d.strftime("%Y-%m-%d") for d in weekdays.difference(dates)]
    fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"]), dict(values=holidays)])
    peak = int(max(m["adv"].max(), m["dec"].max(), 5))
    step = 10 if peak <= 60 else 20 if peak <= 120 else 50
    ticks = list(range(-((peak // step) + 1) * step, ((peak // step) + 1) * step + 1, step))
    fig.update_yaxes(range=[-peak * 1.1, peak * 1.1], tickvals=ticks, ticktext=[str(abs(t)) for t in ticks],
                     title=dict(text="giảm  ←  số mã  →  tăng", font=dict(size=11)))
    fig.update_layout(height=320, barmode="relative", showlegend=False, template="plotly_white",
                      hovermode="x unified", margin=dict(l=55, r=20, t=10, b=30), bargap=0.15)
    return fig


def market_breadth_headline(m: pd.DataFrame) -> str:
    if m.empty:
        return ""
    last = m.iloc[-1]
    total = int(last["adv"] + last["dec"] + last["unch"])
    avg_adv = m["adv"].mean()
    avg_dec = m["dec"].mean()
    return (
        f'Phiên {html.escape(str(last["trading_date"]))}: '
        f'<span class="tag in">{int(last["adv"])} mã tăng</span> '
        f'<span class="tag out">{int(last["dec"])} mã giảm</span> '
        f'<span class="tag">{int(last["unch"])} đứng giá</span> '
        f'<span class="muted">trên {total} mã · trung bình {len(m)} phiên: '
        f'{avg_adv:.0f} tăng / {avg_dec:.0f} giảm mỗi phiên</span>'
    )


def breadth_headline(b: pd.DataFrame) -> str:
    if b.empty:
        return ("Chưa đủ dữ liệu: cần ít nhất "
                f"{HIGH_LOW_LOOKBACK + 1} phiên lịch sử mỗi mã để xét đỉnh/đáy 52 tuần.")
    last = b.iloc[-1]
    return (
        f'Phiên {html.escape(str(last["trading_date"]))}: '
        f'<span class="tag in">{int(last["highs"])} mã lập đỉnh</span> '
        f'<span class="tag out">{int(last["lows"])} mã lập đáy</span> '
        f'<span class="muted">trên {int(last["eligible"])} mã đủ 1 năm dữ liệu</span>'
    )


def ma_breadth_headline(data: pd.DataFrame) -> str:
    """Số mã đóng cửa trên MA50 ở phiên mới nhất (chỉ xét mã có đủ dữ liệu tính MA50)."""
    day = data[data["trading_date"] == data["trading_date"].max()]
    eligible = day["above_ma50"].notna().sum()
    if not eligible:
        return ""
    above = int(day["above_ma50"].fillna(False).astype(bool).sum())
    return (f'<span class="tag">{above}/{eligible} mã ({100 * above / eligible:.0f}%) '
            f'trên MA{MA_PERIOD}</span>')


def ma_cells(r) -> str:
    """Hai ô của bảng tổng quan: khoảng cách giá so với MA50 (%) và nhãn trên/dưới."""
    ma, close = r["ma_50"], r["close"]
    if pd.isna(ma) or pd.isna(close) or ma == 0:
        return '<td class="num">–</td><td><span class="tag">–</span></td>'
    gap = 100 * (close / ma - 1)
    if is_true(r["above_ma50"]):
        tag = '<span class="tag in">trên</span>'
    else:
        tag = '<span class="tag out">dưới</span>'
    title = f'MA{MA_PERIOD} = {ma:.2f}'
    return f'<td class="num" title="{title}">{gap:+.1f}%</td><td>{tag}</td>'


def add_zone_lines(fig, row, low, high):
    fig.add_hrect(y0=low, y1=high, fillcolor="#e5e7eb", opacity=0.35, line_width=0, row=row, col=1)
    for level in (low, high):
        fig.add_hline(y=level, line_color="#9ca3af", line_width=1, line_dash="dash", row=row, col=1)


def zone_class(label):
    return {"quá mua": "hot", "quá bán": "cold", "dòng tiền vào": "in", "dòng tiền ra": "out",
            "xu hướng tăng": "in", "xu hướng giảm": "out"}.get(label, "")


def fmt(value, digits):
    return "–" if pd.isna(value) else f"{value:.{digits}f}"


def adx_trend_arrow(now, before):
    """Mũi tên cho biết ADX đang mạnh lên hay yếu đi so với 3 phiên trước."""
    if pd.isna(now) or pd.isna(before) or abs(now - before) < 0.5:
        return ""
    if now > before:
        return ' <span class="arrow" title="ADX tăng so với 3 phiên trước: xu hướng mạnh lên">↑</span>'
    return ' <span class="arrow" title="ADX giảm so với 3 phiên trước: xu hướng yếu đi">↓</span>'


def is_true(value) -> bool:
    """True chỉ khi giá trị đúng là True (cột BOOLEAN có thể là None / NA)."""
    return not pd.isna(value) and bool(value)


def high_low_tag(r) -> str:
    if is_true(r["new_high_52w"]):
        return '<span class="tag in">đỉnh 52T</span>'
    if is_true(r["new_low_52w"]):
        return '<span class="tag out">đáy 52T</span>'
    return ""


def summary_rows(latest: pd.DataFrame) -> str:
    rows = []
    for _, r in latest.iterrows():
        t = html.escape(r["ticker"])
        rows.append(
            f'<tr data-ticker="{t}"><td class="tk">{t}</td><td>{r["trading_date"]}</td>'
            f'<td class="num">{fmt(r["close"], 2)}</td><td>{high_low_tag(r)}</td>'
            f'{ma_cells(r)}'
            f'<td class="num">{fmt(r["rsi_14"], 1)}</td><td><span class="tag {zone_class(r["rsi_zone"])}">{r["rsi_zone"] or "–"}</span></td>'
            f'<td class="num">{fmt(r["mfi_14"], 1)}</td><td><span class="tag {zone_class(r["mfi_zone"])}">{r["mfi_zone"] or "–"}</span></td>'
            f'<td class="num">{fmt(r["cmf_20"], 3)}</td><td><span class="tag {zone_class(r["cmf_signal"])}">{r["cmf_signal"] or "–"}</span></td>'
            f'<td class="num">{fmt(r["adx_14"], 1)}{adx_trend_arrow(r["adx_14"], r["adx_3_ago"])}</td>'
            f'<td><span class="tag {zone_class(r["adx_signal"])}">{r["adx_signal"] or "–"}</span></td></tr>'
        )
    return "\n".join(rows)


PAGE = """<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Chỉ báo cổ phiếu</title>
<script src="__PLOTLY_SRC__"></script>
<style>
  body { font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; margin: 0; background: #f8fafc; color: #0f172a; }
  main { max-width: 1100px; margin: 0 auto; padding: 20px 16px 40px; }
  h1 { font-size: 22px; margin: 0 0 4px; }
  .sub { color: #64748b; font-size: 13px; margin-bottom: 18px; }
  .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px; margin-bottom: 16px; }
  /* ~100 mã: bảng cuộn trong khung riêng để biểu đồ không bị đẩy xuống quá xa */
  .scroll { overflow: auto; max-height: 440px; position: relative; padding-top: 0; }
  thead th { position: sticky; top: 0; z-index: 1; background: #fff; box-shadow: inset 0 -1px 0 #e2e8f0; }
  table { border-collapse: collapse; width: 100%; font-size: 14px; }
  th, td { padding: 7px 8px; border-bottom: 1px solid #f1f5f9; text-align: left; white-space: nowrap; }
  th { color: #64748b; font-weight: 600; font-size: 12px; }
  td.num { text-align: right; font-variant-numeric: tabular-nums; }
  tr[data-ticker] { cursor: pointer; }
  tr[data-ticker]:hover, tr.active { background: #eff6ff; }
  .tk { font-weight: 700; }
  .tag { font-size: 12px; padding: 2px 8px; border-radius: 999px; background: #f1f5f9; color: #475569; }
  .tag.hot { background: #fee2e2; color: #b91c1c; } .tag.cold { background: #dbeafe; color: #1d4ed8; }
  .tag.in { background: #dcfce7; color: #15803d; } .tag.out { background: #fee2e2; color: #b91c1c; }
  .bar { display: flex; align-items: center; gap: 10px; margin-bottom: 6px; }
  select { font-size: 15px; padding: 6px 10px; border-radius: 8px; border: 1px solid #cbd5e1; }
  .note { color: #64748b; font-size: 12px; line-height: 1.5; }
  .arrow { color: #64748b; font-weight: 700; }
  h2 { font-size: 15px; margin: 0 0 6px; }
  .muted { color: #64748b; font-size: 12px; }
  .hscroll { overflow-x: auto; }
  th.r { text-align: right; }
  .pos { color: #15803d; font-weight: 600; } .neg { color: #b91c1c; font-weight: 600; }
  .empty { color: #64748b; font-size: 13px; padding: 10px; white-space: normal; }
  .headline { font-size: 14px; display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-bottom: 4px; }
</style>
</head>
<body>
<main>
  <h1>Chỉ báo cổ phiếu</h1>
  <div class="sub">Cập nhật lúc __UPDATED__ · biểu đồ __DISPLAY__ phiên gần nhất, chỉ báo tính trên toàn bộ lịch sử đã lưu</div>

  <div class="card">
    <h2>Độ rộng thị trường __DISPLAY__ phiên</h2>
    <div class="headline">__MKT_HEADLINE__</div>
    <div id="mktbreadth"></div>
    <p class="note">Cột xanh: số mã tăng giá so với phiên trước; cột đỏ (hướng xuống): số mã giảm giá.
      Rê chuột vào cột để xem cả số mã đứng giá. Nhiều phiên liền cột xanh áp đảo: đà tăng lan rộng;
      chỉ số tăng mà số mã giảm vẫn nhiều hơn số mã tăng: đà tăng chỉ tập trung ở ít mã.</p>
  </div>

  <div class="card">
    <h2>Độ rộng thị trường: số mã lập đỉnh / đáy 52 tuần · số mã trên MA__MA__</h2>
    <div class="headline">__BREADTH_HEADLINE__ __MA_BREADTH__</div>
    <div id="breadth"></div>
    <p class="note">Cột xanh: số mã có giá cao nhất phiên vượt đỉnh của 250 phiên trước đó; cột đỏ: số mã thủng đáy 250 phiên.
      Rê chuột vào cột để xem tên mã. VN-Index tăng mà số mã lập đỉnh giảm dần là dấu hiệu đà tăng đang hẹp lại.</p>
  </div>

  <div class="card" id="screen">
    <h2>Top biến động giá __SCREEN_N__ phiên kèm thanh khoản tăng</h2>
    <div class="muted" style="margin-bottom:6px">% giá: giá hiện tại so với giá đóng cửa __SCREEN_N__ phiên trước ·
      khối lượng trung bình __SCREEN_N__ phiên gần nhất ≥ __SCREEN_MULT__ lần trung bình __SCREEN_BASE__ phiên trước đó ·
      xếp theo % thay đổi giá, tăng mạnh nhất lên đầu · bấm vào mã để xem biểu đồ</div>
    <div class="hscroll">
    <table>
      <thead><tr><th>Mã</th><th>Phiên</th><th class="r">Giá __SCREEN_N__ phiên trước</th><th class="r">Giá hiện tại</th>
        <th class="r">% __SCREEN_N__ phiên</th><th class="r">KL TB __SCREEN_N__ phiên</th><th class="r">KL TB __SCREEN_BASE__ phiên trước</th>
        <th class="r">Tỷ lệ KL</th><th class="r">GTGD TB (tỷ đồng)</th></tr></thead>
      <tbody>__SCREEN_ROWS__</tbody>
    </table>
    </div>
  </div>

  <div class="card" id="gainers">
    <h2>Top tăng giá phiên hôm nay</h2>
    <div class="muted" style="margin-bottom:6px">% giá: giá đóng cửa so với phiên liền trước · xếp theo % tăng ·
      <span class="tag hot">đột biến</span>: tăng ≥ __GAINER_PCT__%, khối lượng ≥ __GAINER_MULT__ lần trung bình
      __GAINER_VOL_N__ phiên trước và đóng cửa ở nửa trên cây nến (luôn hiện, kể cả ngoài top __GAINER_TOP__) ·
      bấm vào mã để xem biểu đồ</div>
    <div class="hscroll">
    <table>
      <thead><tr><th>Mã</th><th>Phiên</th><th class="r">Giá hôm trước</th><th class="r">Giá hiện tại</th>
        <th class="r">% phiên</th><th class="r">Khối lượng</th><th class="r">KL / TB __GAINER_VOL_N__ phiên</th>
        <th class="r">GTGD (tỷ đồng)</th><th></th></tr></thead>
      <tbody>__GAINER_ROWS__</tbody>
    </table>
    </div>
  </div>

  <div class="card" id="macross">
    <h2>MA__MAF__ cắt lên MA__MAS__ trong phiên hôm nay</h2>
    <div class="muted" style="margin-bottom:6px">Phiên trước MA__MAF__ ≤ MA__MAS__, phiên mới nhất MA__MAF__ &gt; MA__MAS__ ·
      xếp theo khoảng cách MA__MAF__ so với MA__MAS__ · cột cuối: giá đang trên hay dưới MA__MA__ · bấm vào mã để xem biểu đồ</div>
    <div class="hscroll">
    <table>
      <thead><tr><th>Mã</th><th>Phiên</th><th class="r">Giá</th><th class="r">MA__MAF__</th><th class="r">MA__MAS__</th>
        <th class="r">MA__MAF__ vs MA__MAS__</th><th>Giá vs MA__MA__</th></tr></thead>
      <tbody>__CROSS_ROWS__</tbody>
    </table>
    </div>
  </div>

  <div class="card" id="macdcross">
    <h2>MACD cắt lên đường tín hiệu trong phiên hôm nay</h2>
    <div class="muted" style="margin-bottom:6px">MACD (__MACD__) · phiên trước MACD ≤ đường tín hiệu, phiên mới nhất MACD &gt; đường tín hiệu
      (đường xanh cắt lên đường cam trên TradingView) · cột "Dưới 0": cắt lên khi MACD còn âm, tức đà tăng mới chớm
      sau một nhịp giảm · bấm vào mã để xem biểu đồ</div>
    <div class="hscroll">
    <table>
      <thead><tr><th>Mã</th><th>Phiên</th><th class="r">Giá</th><th class="r">MACD</th><th class="r">Tín hiệu</th>
        <th class="r">Histogram</th><th>Vị trí so với 0</th><th>Giá vs MA__MA__</th></tr></thead>
      <tbody>__MACD_ROWS__</tbody>
    </table>
    </div>
  </div>

__BACKTEST__
  <div class="card" id="streak">
    <h2>Tăng giá liên tiếp từ __STREAK_MIN__ phiên trở lên</h2>
    <div class="muted" style="margin-bottom:6px">Giá đóng cửa tăng so với phiên trước liên tục đến phiên mới nhất
      (phiên đứng giá làm chuỗi dừng lại) · xếp theo số phiên tăng, rồi theo % cả chuỗi · bấm vào mã để xem biểu đồ</div>
    <div class="hscroll">
    <table>
      <thead><tr><th>Mã</th><th>Phiên</th><th class="r">Số phiên tăng</th><th class="r">Giá trước chuỗi tăng</th>
        <th class="r">Giá hiện tại</th><th class="r">% cả chuỗi</th><th class="r">GTGD hôm nay (tỷ đồng)</th></tr></thead>
      <tbody>__STREAK_ROWS__</tbody>
    </table>
    </div>
  </div>

  <div class="card scroll">
    <table>
      <thead><tr><th>Mã</th><th>Phiên</th><th>Giá</th><th>52T</th><th title="Giá đóng cửa so với MA__MA__">vs MA__MA__</th><th></th><th>RSI</th><th></th><th>MFI</th><th></th><th>CMF</th><th></th><th>ADX</th><th></th></tr></thead>
      <tbody>__ROWS__</tbody>
    </table>
  </div>

  <div class="card">
    <div class="bar"><label for="ticker"><b>Mã:</b></label><select id="ticker">__OPTIONS__</select></div>
    <div id="chart"></div>
    <p class="note">Đường cam: MA__MA__ (trung bình giá đóng cửa __MA__ phiên). Giá nằm trên MA__MA__ thường được xem là xu hướng
      trung hạn đang tăng; cột "vs MA__MA__" ở bảng tổng quan là khoảng cách giá so với đường này.
      Nét đứt mờ: mã mới niêm yết chưa đủ lịch sử nên RSI/ADX ở đoạn đó chưa ổn định, chưa đáng tin.
      ADX chỉ đo độ mạnh của xu hướng (≥ 25: có xu hướng, &lt; 20: đi ngang, dải xám ở giữa là vùng chuyển tiếp);
      hướng xem +DI (xanh) so với −DI (đỏ). Mũi tên ↑/↓: ADX so với 3 phiên trước.
      Các chỉ báo là công cụ theo dõi, không phải tín hiệu mua bán.</p>
  </div>
</main>
<script>
const FIGS = __FIGS__;
const BREADTH = __BREADTH__;
const MKT = __MKT__;
if (MKT) Plotly.newPlot("mktbreadth", MKT.data, MKT.layout, {responsive: true, displaylogo: false});
if (BREADTH) Plotly.newPlot("breadth", BREADTH.data, BREADTH.layout, {responsive: true, displaylogo: false});
const select = document.getElementById("ticker");
function show(ticker) {
  if (!FIGS[ticker]) ticker = Object.keys(FIGS)[0];
  const fig = FIGS[ticker];
  Plotly.react("chart", fig.data, fig.layout, {responsive: true, displaylogo: false});
  select.value = ticker;
  document.querySelectorAll("tr[data-ticker]").forEach(r => r.classList.toggle("active", r.dataset.ticker === ticker));
  // cuộn khung bảng tổng quan (không cuộn cả trang) để dòng đang chọn luôn nhìn thấy
  const row = document.querySelector('.scroll tr[data-ticker="' + ticker + '"]');
  const box = row && row.closest(".scroll");
  if (box && (row.offsetTop < box.scrollTop + 40 || row.offsetTop > box.scrollTop + box.clientHeight - 40))
    box.scrollTop = row.offsetTop - box.clientHeight / 2;
  history.replaceState(null, "", "#" + ticker);
}
select.addEventListener("change", e => show(e.target.value));
document.querySelectorAll("tr[data-ticker]").forEach(r =>
  r.addEventListener("click", () => { show(r.dataset.ticker); document.getElementById("chart").scrollIntoView({behavior: "smooth"}); }));
show(decodeURIComponent(location.hash.slice(1)));
</script>
</body>
</html>
"""


def screen_rows(screen) -> str:
    if screen is None or screen.empty:
        return ('<tr><td colspan="9" class="empty">Hôm nay không có mã nào thỏa điều kiện '
                '(thanh khoản chưa tăng đủ mạnh).</td></tr>')
    rows = []
    for _, r in screen.iterrows():
        t = html.escape(str(r["ticker"]))
        pct = r["pct"]
        cls = "pos" if pct > 0 else "neg" if pct < 0 else ""
        rows.append(
            f'<tr data-ticker="{t}"><td class="tk">{t}</td><td>{r["last_date"]}</td>'
            f'<td class="num">{fmt(r["close_before"], 2)}</td><td class="num">{fmt(r["close_now"], 2)}</td>'
            f'<td class="num {cls}">{pct:+.2f}%</td>'
            f'<td class="num">{r["vol_recent"]:,.0f}</td><td class="num">{r["vol_base"]:,.0f}</td>'
            f'<td class="num">{fmt(r["vol_ratio"], 2)}×</td><td class="num">{fmt(r["value_bn"], 1)}</td></tr>'
        )
    return "\n".join(rows)


def gainer_rows(gainers) -> str:
    if gainers is None or gainers.empty:
        return '<tr><td colspan="9" class="empty">Chưa có dữ liệu phiên hôm nay.</td></tr>'
    rows = []
    for _, r in gainers.iterrows():
        t = html.escape(str(r["ticker"]))
        pct = r["pct"]
        cls = "pos" if pct > 0 else "neg" if pct < 0 else ""
        ratio = "–" if pd.isna(r["vol_ratio"]) else f'{fmt(r["vol_ratio"], 2)}×'
        tag = '<span class="tag hot">đột biến</span>' if is_true(r["surge"]) else ""
        rows.append(
            f'<tr data-ticker="{t}"><td class="tk">{t}</td><td>{r["last_date"]}</td>'
            f'<td class="num">{fmt(r["prev_close"], 2)}</td><td class="num">{fmt(r["close_now"], 2)}</td>'
            f'<td class="num {cls}">{pct:+.2f}%</td><td class="num">{r["volume"]:,.0f}</td>'
            f'<td class="num">{ratio}</td><td class="num">{fmt(r["value_bn"], 1)}</td><td>{tag}</td></tr>'
        )
    return "\n".join(rows)


def ma50_tag(r) -> str:
    if pd.isna(r["ma_50"]):
        return '<span class="tag">–</span>'
    if is_true(r["above_ma50"]):
        return f'<span class="tag in">trên MA{MA_PERIOD}</span>'
    return f'<span class="tag out">dưới MA{MA_PERIOD}</span>'


def cross_rows(data: pd.DataFrame) -> str:
    """Các mã có MA10 cắt lên MA20 đúng ở phiên mới nhất của toàn bảng."""
    last_day = data["trading_date"].max()
    day = data[(data["trading_date"] == last_day) & (data["ma_cross"] == "up")].copy()
    if day.empty:
        return (f'<tr><td colspan="7" class="empty">Phiên {html.escape(str(last_day))} không có mã nào '
                f'có MA{MA_FAST} cắt lên MA{MA_SLOW}.</td></tr>')
    day["gap"] = 100 * (day["ma_10"] / day["ma_20"] - 1)
    rows = []
    for _, r in day.sort_values("gap", ascending=False).iterrows():
        t = html.escape(str(r["ticker"]))
        rows.append(
            f'<tr data-ticker="{t}"><td class="tk">{t}</td><td>{r["trading_date"]}</td>'
            f'<td class="num">{fmt(r["close"], 2)}</td><td class="num">{fmt(r["ma_10"], 2)}</td>'
            f'<td class="num">{fmt(r["ma_20"], 2)}</td><td class="num">{r["gap"]:+.2f}%</td>'
            f'<td>{ma50_tag(r)}</td></tr>'
        )
    return "\n".join(rows)


def macd_cross_rows(data: pd.DataFrame) -> str:
    """Các mã có MACD cắt lên đường tín hiệu đúng ở phiên mới nhất của toàn bảng."""
    last_day = data["trading_date"].max()
    day = data[(data["trading_date"] == last_day) & (data["macd_cross"] == "up")]
    if day.empty:
        return (f'<tr><td colspan="8" class="empty">Phiên {html.escape(str(last_day))} không có mã nào '
                f'có MACD cắt lên đường tín hiệu.</td></tr>')
    rows = []
    for _, r in day.sort_values("macd").iterrows():  # cắt lên từ vùng âm sâu nhất lên đầu
        t = html.escape(str(r["ticker"]))
        below = r["macd"] < 0
        zero_tag = '<span class="tag in">dưới 0</span>' if below else '<span class="tag">trên 0</span>'
        rows.append(
            f'<tr data-ticker="{t}"><td class="tk">{t}</td><td>{r["trading_date"]}</td>'
            f'<td class="num">{fmt(r["close"], 2)}</td><td class="num">{fmt(r["macd"], 3)}</td>'
            f'<td class="num">{fmt(r["macd_signal"], 3)}</td><td class="num pos">{fmt(r["macd_hist"], 3)}</td>'
            f'<td>{zero_tag}</td><td>{ma50_tag(r)}</td></tr>'
        )
    return "\n".join(rows)


def pct_cell(value) -> str:
    return f'<td class="num {"pos" if value > 0 else "neg" if value < 0 else ""}">{100 * value:+.2f}%</td>'


def backtest_card(results) -> str:
    """Khung kết quả backtest MACD cắt lên. Chưa chạy backtest lần nào thì không hiện khung."""
    if results is None or results.empty:
        return ""
    total = results[results["year"].isna()].set_index("horizon")
    horizons = list(total.index)  # theo bảng đã lưu, để đổi HORIZONS không làm hỏng trang
    yearly = results[results["year"].notna()].pivot(index="year", columns="horizon", values="mean_excess")
    rows = []
    for h in horizons:
        r = total.loc[h]
        verdict = ('<span class="tag in">Có ích</span>' if is_useful(results, h)
                   else '<span class="tag">Chưa có bằng chứng</span>')
        rows.append(
            f'<tr><td class="tk">{h} phiên</td><td class="num">{r["n_trades"]:,}</td>'
            f'<td class="num">{100 * r["win_rate"]:.1f}%</td>{pct_cell(r["mean_net"])}{pct_cell(r["mean_excess"])}'
            f'<td class="num">{100 * r["ci_low"]:+.2f}% đến {100 * r["ci_high"]:+.2f}%</td><td>{verdict}</td></tr>')
    year_rows = "".join(
        f'<tr><td class="tk">{int(year)}</td>'
        + "".join('<td class="num">–</td>' if pd.isna(v) else pct_cell(v) for v in row.reindex(horizons)) + "</tr>"
        for year, row in yearly.iterrows())
    first = total.iloc[0]
    return f"""
  <div class="card" id="backtest">
    <h2>Kiểm định quá khứ: mua khi MACD cắt lên có lãi không?</h2>
    <div class="muted" style="margin-bottom:6px">Mua giá mở cửa phiên sau tín hiệu, bán giá đóng cửa sau N phiên ·
      đã trừ phí {100 * FEE:g}% mỗi chiều và thuế {100 * TAX:g}% khi bán · dữ liệu đến {first["data_to"]}</div>
    <div class="hscroll">
    <table>
      <thead><tr><th>Thời gian giữ</th><th class="r">Số lệnh</th><th class="r">Tỷ lệ thắng</th>
        <th class="r">Lãi TB sau phí</th><th class="r">Hơn mức chung</th><th class="r">Khoảng tin cậy 95%</th>
        <th>Kết luận</th></tr></thead>
      <tbody>{"".join(rows)}</tbody>
    </table>
    </div>
    <h2 style="margin-top:14px">Hơn mức chung, theo từng năm</h2>
    <div class="hscroll">
    <table>
      <thead><tr><th>Năm</th>{"".join(f'<th class="r">{h} phiên</th>' for h in horizons)}</tr></thead>
      <tbody>{year_rows}</tbody>
    </table>
    </div>
    <p class="note">Mức chung là lãi trung bình của mọi mã trong danh sách, mua và bán cùng ngày, chưa trừ phí.
      "Có ích" khi khoảng tin cậy nằm trên 0 và hơn mức chung ở đa số các năm.<br>
      Hạn chế: danh sách mã chọn theo hiện tại nên thiếu các mã đã sa sút hoặc hủy niêm yết, lãi tuyệt đối vì vậy đẹp hơn
      thực tế. Giả định mua đúng giá mở cửa và bán đúng giá đóng cửa. Giá trần tính theo sàn hiện tại của mã.
      Đã bỏ {first["skipped_ceiling"]} tín hiệu vì mở cửa ở giá trần và {first["skipped_no_trade"]} vì mã không giao dịch;
      số lệnh có phiên bán bị khóa sàn: {", ".join(f'{total.at[h, "locked_exits"]} (giữ {h} phiên)' for h in horizons)}.</p>
  </div>
"""


def streak_rows(streak) -> str:
    if streak is None or streak.empty:
        return (f'<tr><td colspan="7" class="empty">Hôm nay không có mã nào tăng giá '
                f'{STREAK_MIN} phiên liên tiếp trở lên.</td></tr>')
    rows = []
    for _, r in streak.iterrows():
        t = html.escape(str(r["ticker"]))
        rows.append(
            f'<tr data-ticker="{t}"><td class="tk">{t}</td><td>{r["last_date"]}</td>'
            f'<td class="num"><b>{int(r["streak"])}</b></td>'
            f'<td class="num">{fmt(r["close_start"], 2)}</td><td class="num">{fmt(r["close_now"], 2)}</td>'
            f'<td class="num pos">{r["pct"]:+.2f}%</td><td class="num">{fmt(r["value_bn"], 1)}</td></tr>'
        )
    return "\n".join(rows)


def build_page(data: pd.DataFrame, screen: pd.DataFrame = None, streak: pd.DataFrame = None,
               gainers: pd.DataFrame = None, backtest: pd.DataFrame = None) -> str:
    data = data.sort_values(["ticker", "trading_date"]).reset_index(drop=True)
    data["trading_date"] = pd.to_datetime(data["trading_date"]).dt.strftime("%Y-%m-%d")
    data["pos"] = data.groupby("ticker").cumcount()  # phiên thứ mấy trong lịch sử của mã
    data["adx_3_ago"] = data.groupby("ticker")["adx_14"].shift(3)

    figs = {}
    for ticker, df in data.groupby("ticker"):
        shown = df.tail(DISPLAY_SESSIONS).reset_index(drop=True)
        figs[ticker] = json.loads(build_figure(shown).to_json())
    latest = data.groupby("ticker").tail(1).sort_values("ticker")

    breadth = breadth_table(data)
    mkt = market_breadth_table(data)
    mkt_fig = json.loads(build_market_breadth_figure(mkt).to_json()) if not mkt.empty else None
    breadth_fig = json.loads(build_breadth_figure(breadth).to_json()) if not breadth.empty else None

    options = "".join(f'<option value="{html.escape(t)}">{html.escape(t)}</option>' for t in figs)
    updated = datetime.now(ZoneInfo(VN_TZ)).strftime("%H:%M ngày %d/%m/%Y")

    def to_js(obj):
        return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")

    return (
        PAGE.replace("__PLOTLY_SRC__", f"https://cdn.plot.ly/plotly-{get_plotlyjs_version()}.min.js")
        .replace("__UPDATED__", updated)
        .replace("__DISPLAY__", str(DISPLAY_SESSIONS))
        .replace("__BREADTH_HEADLINE__", breadth_headline(breadth))
        .replace("__MA_BREADTH__", ma_breadth_headline(data))
        .replace("__MA__", str(MA_PERIOD))
        .replace("__SCREEN_ROWS__", screen_rows(screen))
        .replace("__BACKTEST__", backtest_card(backtest))
        .replace("__STREAK_ROWS__", streak_rows(streak))
        .replace("__GAINER_ROWS__", gainer_rows(gainers))
        .replace("__GAINER_PCT__", f"{GAINER_SURGE_PCT:g}")
        .replace("__GAINER_MULT__", f"{GAINER_VOL_MULT:g}")
        .replace("__GAINER_VOL_N__", str(GAINER_VOL_SESSIONS))
        .replace("__GAINER_TOP__", str(GAINER_TOP))
        .replace("__CROSS_ROWS__", cross_rows(data))
        .replace("__MACD_ROWS__", macd_cross_rows(data))
        .replace("__MACD__", f"{MACD_FAST}, {MACD_SLOW}, {MACD_SIGNAL}")
        .replace("__MAF__", str(MA_FAST))
        .replace("__MAS__", str(MA_SLOW))
        .replace("__STREAK_MIN__", str(STREAK_MIN))
        .replace("__SCREEN_N__", str(SCREEN_SESSIONS))
        .replace("__SCREEN_BASE__", str(SCREEN_BASE_SESSIONS))
        .replace("__SCREEN_MULT__", f"{SCREEN_VOL_MULT:g}")
        .replace("__ROWS__", summary_rows(latest))
        .replace("__OPTIONS__", options)
        .replace("__MKT_HEADLINE__", market_breadth_headline(mkt))
        .replace("__MKT__", to_js(mkt_fig))
        .replace("__BREADTH__", to_js(breadth_fig))
        .replace("__FIGS__", to_js(figs))
    )


def run(engine):
    with engine.connect() as conn:
        data = pd.read_sql(text(QUERY), conn)
        screen = pd.read_sql(text(SCREEN_QUERY), conn, params={
            "n": SCREEN_SESSIONS, "base": SCREEN_BASE_SESSIONS,
            "mult": SCREEN_VOL_MULT, "top": SCREEN_TOP,
        })
        streak = pd.read_sql(text(STREAK_QUERY), conn, params={"min_streak": STREAK_MIN})
        gainers = pd.read_sql(text(GAINER_QUERY), conn, params={
            "vol_n": GAINER_VOL_SESSIONS, "surge_pct": GAINER_SURGE_PCT, "mult": GAINER_VOL_MULT,
            "close_pos": GAINER_CLOSE_POS, "top": GAINER_TOP,
        })
        # bảng này chỉ có sau khi chạy workflow Backtest
        backtest = (pd.read_sql(text(f"SELECT * FROM {BACKTEST_TABLE}"), conn)
                    if inspect(conn).has_table(BACKTEST_TABLE) else None)
    if data.empty:
        print("LỖI: bảng indicators chưa có dữ liệu. Hãy chạy indicators.py trước.")
        sys.exit(1)
    print(f"Top biến động {SCREEN_SESSIONS} phiên kèm thanh khoản: {len(screen)} mã"
          + (f" ({', '.join(screen['ticker'])})" if not screen.empty else ""))
    print(f"Tăng giá liên tiếp >= {STREAK_MIN} phiên: {len(streak)} mã"
          + (f" ({', '.join(streak['ticker'])})" if not streak.empty else ""))
    surge = gainers[gainers["surge"].fillna(False).astype(bool)] if not gainers.empty else gainers
    print(f"Tăng đột biến kèm thanh khoản hôm nay: {len(surge)} mã"
          + (f" ({', '.join(surge['ticker'])})" if not surge.empty else ""))
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    path = os.path.join(OUTPUT_DIR, "index.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(build_page(data, screen, streak, gainers, backtest))
    print(f"Đã vẽ biểu đồ cho {data['ticker'].nunique()} mã -> {path}")
    return path


def main():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("LỖI: Chưa cấu hình DATABASE_URL.")
        sys.exit(1)
    try:
        run(make_engine(database_url))
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        print(f"LỖI khi vẽ biểu đồ: {type(e).__name__}: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
