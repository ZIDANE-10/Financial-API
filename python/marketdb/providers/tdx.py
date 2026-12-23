"""Recent completed A-share sessions via optional eltdx, with Shanghai local timestamps."""

import re
from datetime import date, datetime, timedelta, timezone

import duckdb
import pandas as pd

_SHANGHAI = timezone(timedelta(hours=8))
_FLOW = {
    "N004": "main_net",
    "N005": "super_large_net",
    "N006": "large_net",
    "N007": "active_buy_net",
}
_PAGE = 800


def _local(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Expected timezone-aware TDX timestamp")
    return value.astimezone(_SHANGHAI).replace(tzinfo=None)


def _daily(client, code, first, last):
    series = client.bars.get(code, period="day", count=65)
    if series.full_code != code or series.adjust_mode != "none" or not series.bars:
        raise ValueError("Missing or mismatched TDX daily reference")
    daily = {_local(b.time).date(): b for b in series.bars}
    if len(daily) != series.count or min(daily) > first:
        raise ValueError("Incomplete daily reference or date outside available window")
    days = {d: b for d, b in daily.items() if first <= d <= last}
    if not days:
        raise ValueError("No completed sessions in the requested range")
    return days


def _flow(client, code, days, first, last):
    series = client.money_flow.history(code, days=60)
    if series.code != code or not series.rows:
        raise ValueError("Missing or mismatched TDX money flow")
    raw = pd.DataFrame(series.rows)
    if not raw["N002"].eq(code[2:]).all():
        raise ValueError("Unexpected symbol in TDX money flow")
    raw["date"] = pd.to_datetime(raw["N001"], format="%Y-%m-%d").dt.date
    flow = raw.loc[raw.date.between(first, last), ["date", *_FLOW]].rename(
        columns=_FLOW
    )
    if flow.date.duplicated().any() or set(flow.date) != set(days):
        raise ValueError("Money flow dates do not match daily bars")
    for col in _FLOW.values():
        flow[col] = pd.to_numeric(flow[col])
        if flow[col].isna().any() or flow[col].abs().eq(float("inf")).any():
            raise ValueError("Invalid TDX money flow")
    return flow.sort_values("date", ignore_index=True)


def _minutes(client, code, days):
    rows = []
    first, last = min(days), max(days)
    # 60 sessions plus the current partial session. Do not download the entire archive.
    for offset in range(0, 61 * 240, _PAGE):
        # In 3.4.2 unshifted SH/SZ 1m timestamps already run 09:31..11:30, 13:01..15:00.
        page = client.bars.get(
            code, period="1m", start=offset, count=_PAGE, bar_time="start"
        )
        if (
            page.full_code != code
            or page.adjust_mode != "none"
            or page.period_name != "1m"
        ):
            raise ValueError("Unexpected TDX minute series")
        if not page.bars:
            break
        for bar in page.bars:
            t = _local(bar.time)
            if first <= t.date() <= last:
                rows.append(
                    (
                        t,
                        bar.open,
                        bar.high,
                        bar.low,
                        bar.close,
                        bar.volume_lots,
                        bar.amount,
                    )
                )
        if _local(page.bars[0].time).date() < first or page.count < _PAGE:
            break
    bars = pd.DataFrame(
        rows,
        columns=["bar_end", "open", "high", "low", "close", "volume_lots", "amount"],
    )
    bars = bars.sort_values("bar_end", ignore_index=True)
    expected = pd.DatetimeIndex(
        [
            datetime.combine(d, datetime.min.time()) + timedelta(minutes=m)
            for d in sorted(days)
            for m in (*range(571, 691), *range(781, 901))
        ]
    )
    if not expected.equals(pd.DatetimeIndex(bars.bar_end)):
        raise ValueError("Expected 240 unique regular-session minutes per trading day")
    if (
        bars.isna().any().any()
        or bars.iloc[:, 1:].abs().eq(float("inf")).any().any()
        or (bars.low <= 0).any()
        or (bars.low > bars[["open", "close"]].min(axis=1)).any()
        or (bars.high < bars[["open", "close"]].max(axis=1)).any()
        or (bars[["volume_lots", "amount"]] < 0).any().any()
    ):
        raise ValueError("Invalid TDX minute bar")
    for d, group in bars.groupby(bars.bar_end.dt.date):
        if group.open.iloc[0] != days[d].open or group.close.iloc[-1] != days[d].close:
            raise ValueError(f"Minute open/close differ from daily reference on {d}")
    return bars


def _window(thscode: str, start: str, end: str):
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", thscode):
        raise ValueError("Expected an SH/SZ symbol such as 600519.SH")
    if first > last or last >= datetime.now(_SHANGHAI).date():
        raise ValueError("Use ordered dates ending before today in Shanghai")
    return thscode[-2:].lower() + thscode[:6], first, last


def fetch_history(
    thscode: str, start: str, end: str
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return validated unadjusted one-minute bars and daily net flows, inclusive dates."""
    code, first, last = _window(thscode, start, end)
    from eltdx import TdxClient

    with TdxClient(probe_hosts=False, server_count=1, timeout=10) as client:
        days = _daily(client, code, first, last)
        flow = _flow(client, code, days, first, last)
        bars = _minutes(client, code, days)
    for frame in (bars, flow):
        frame.insert(0, "thscode", thscode)
        frame.insert(0, "source", "tdx")
    return bars, flow


def sync_history(
    con: duckdb.DuckDBPyConnection, thscode: str, start: str, end: str
) -> tuple[int, int]:
    """Fetch then atomically upsert both series on a connection without an open transaction."""
    bars, flow = fetch_history(thscode, start, end)
    con.begin()
    try:
        con.execute("""
            CREATE TABLE IF NOT EXISTS raw_kline_1m (
                source VARCHAR, thscode VARCHAR, bar_end TIMESTAMP,
                open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
                volume_lots DOUBLE, amount DOUBLE,
                PRIMARY KEY (source, thscode, bar_end)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS raw_capital_flow_daily (
                source VARCHAR, thscode VARCHAR, date DATE,
                main_net DOUBLE, super_large_net DOUBLE, large_net DOUBLE, active_buy_net DOUBLE,
                PRIMARY KEY (source, thscode, date)
            )
        """)
        for table, frame in (("raw_kline_1m", bars), ("raw_capital_flow_daily", flow)):
            con.register("_marketdb_tdx_input", frame)
            try:
                con.execute(
                    f"INSERT OR REPLACE INTO {table} BY NAME SELECT * FROM _marketdb_tdx_input"
                )
            finally:
                con.unregister("_marketdb_tdx_input")
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return len(bars), len(flow)


def _minute_end(tick) -> int:
    """Map the minute of an execution to TDX's right-labelled 1m bar."""
    m = tick.time_minutes
    if tick.is_opening_match and m == 565:
        return 571
    if 570 <= m <= 690:
        return min(m + 1, 690)
    if 780 <= m <= 900:
        return min(m + 1, 900)
    raise ValueError(f"Unexpected trade time in minutes: {m}")


def _estimate_day(page, code, day, bars):
    if page.full_code != code or page.trading_date != day or not page.ticks:
        raise ValueError(f"Missing or mismatched trades on {day}")
    seen = set()
    # price_milli * lots * 100 shares / 1000 = CNY. Accumulate integer tenths.
    totals = {}
    for tick in page.ticks:
        if not tick.is_actual_trade or tick.is_after_hours_fixed_price:
            continue
        if tick.absolute_index in seen:
            raise ValueError(f"Duplicate trade index on {day}")
        seen.add(tick.absolute_index)
        if (
            tick.side not in ("buy", "sell", "neutral")
            or tick.volume < 0
            or tick.price_milli <= 0
        ):
            raise ValueError(f"Invalid trade on {day}")
        minute = _minute_end(tick)
        row = totals.setdefault(
            minute,
            {"lots": 0, "ticks": 0, "buy": 0, "sell": 0, "neutral": 0, "large": 0},
        )
        value = tick.price_milli * tick.volume
        row["lots"] += tick.volume
        row["ticks"] += 1
        row[tick.side] += value
        if value > 2_000_000 and tick.side != "neutral":
            row["large"] += value if tick.side == "buy" else -value

    result = []
    for bar in bars.itertuples(index=False):
        m = bar.bar_end.hour * 60 + bar.bar_end.minute
        row = totals.pop(m, None)
        if row is None:
            if bar.volume_lots or bar.amount:
                raise ValueError(f"Missing trades at {bar.bar_end}")
            result.append((bar.bar_end, 0, 0, 0, 0, 0, 0, 0))
            continue
        if row["lots"] != bar.volume_lots:
            raise ValueError(f"Trade volume differs from 1m bar at {bar.bar_end}")
        result.append(
            (
                bar.bar_end,
                row["ticks"],
                row["lots"],
                row["buy"] / 10,
                row["sell"] / 10,
                row["neutral"] / 10,
                (row["buy"] - row["sell"]) / 10,
                row["large"] / 10,
            )
        )
    if totals or not seen:
        raise ValueError(f"Trades do not match session on {day}")
    return result


def fetch_minute_flow(thscode: str, start: str, end: str) -> pd.DataFrame:
    """Estimate minute net buying from L1 prints, not exchange order-level flow."""
    code, first, last = _window(thscode, start, end)
    from eltdx import TdxClient

    rows = []
    with TdxClient(probe_hosts=False, server_count=1, timeout=10) as client:
        days = _daily(client, code, first, last)
        bars = _minutes(client, code, days)
        for day, group in bars.groupby(bars.bar_end.dt.date):
            page = client.trades.all_history(code, day.isoformat())
            rows.extend(_estimate_day(page, code, day, group))
    flow = pd.DataFrame(
        rows,
        columns=[
            "bar_end",
            "tick_count",
            "volume_lots",
            "buy_cny",
            "sell_cny",
            "neutral_cny",
            "net_buy_cny",
            "large_print_net_cny",
        ],
    )
    flow.insert(0, "thscode", thscode)
    flow.insert(0, "source", "tdx_l1_estimate")
    return flow


def sync_minute_flow(
    con: duckdb.DuckDBPyConnection, thscode: str, start: str, end: str
) -> int:
    """Validate the entire range before upserting the derived rows in one statement."""
    flow = fetch_minute_flow(thscode, start, end)
    con.execute("""
        CREATE TABLE IF NOT EXISTS calc_capital_flow_1m (
            source VARCHAR, thscode VARCHAR, bar_end TIMESTAMP,
            tick_count INTEGER, volume_lots BIGINT, buy_cny DOUBLE, sell_cny DOUBLE,
            neutral_cny DOUBLE, net_buy_cny DOUBLE, large_print_net_cny DOUBLE,
            PRIMARY KEY (source, thscode, bar_end)
        )
    """)
    con.register("_marketdb_tdx_flow", flow)
    try:
        con.execute(
            "INSERT OR REPLACE INTO calc_capital_flow_1m BY NAME SELECT * FROM _marketdb_tdx_flow"
        )
    finally:
        con.unregister("_marketdb_tdx_flow")
    return len(flow)
