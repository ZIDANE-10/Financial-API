"""Optional unadjusted A-share five-minute bars. Times are local to Shanghai."""

import re
from datetime import date
from threading import Lock

import duckdb
import pandas as pd

_BAO_SESSION = Lock()  # BaoStock maintains a process-wide login and socket.
_FIELDS = ["open", "high", "low", "close", "volume", "amount"]


def _bao(code: str, start: date, end: date) -> pd.DataFrame:
    import baostock as bs

    with _BAO_SESSION:
        login = bs.login()
        if login.error_code != "0":
            raise RuntimeError(login.error_msg)
        try:
            result = bs.query_history_k_data_plus(
                code,
                "date,time,code,open,high,low,close,volume,amount",
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                frequency="5",
                adjustflag="3",
            )
            if result.error_code != "0":
                raise RuntimeError(result.error_msg)
            data = result.get_data()
            if result.error_code != "0":
                raise RuntimeError(result.error_msg)
            if data.empty or not data["code"].eq(code).all():
                raise ValueError("BaoStock returned no matching bars")
            data["bar_end"] = pd.to_datetime(data["time"], format="%Y%m%d%H%M%S%f")
            return data
        finally:
            bs.logout()


def _sina(code: str) -> pd.DataFrame:
    import akshare as ak

    return ak.stock_zh_a_hist_min_sina(symbol=code, period="5", adjust="").rename(
        columns={"day": "bar_end"}
    )


def fetch_5m(thscode: str, start: str, end: str, *, source: str) -> pd.DataFrame:
    """Fetch one symbol, inclusive ISO dates. Inspect actual coverage before use."""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first > last or not re.fullmatch(r"[0-9]{6}\.(SH|SZ)", thscode):
        raise ValueError("Expected ordered dates and a code such as 600519.SH")
    ticker, exchange = thscode.lower().split(".")
    if source == "baostock":
        raw = _bao(f"{exchange}.{ticker}", first, last)
    elif source == "sina":
        raw = _sina(exchange + ticker)
    else:
        raise ValueError("source must be baostock or sina")
    if raw.empty:
        raise ValueError("No bars returned")
    times = pd.to_datetime(raw["bar_end"])
    if times.isna().any():
        raise ValueError("Missing bar timestamp")
    bars = raw.loc[times.dt.date.between(first, last), _FIELDS].apply(pd.to_numeric)
    if bars.empty:
        raise ValueError("No bars in requested range")
    t = times.loc[bars.index]
    minute = t.dt.hour * 60 + t.dt.minute
    valid = (minute.between(575, 690) | minute.between(785, 900)) & t.eq(
        t.dt.floor("5min")
    )
    if t.duplicated().any() or not valid.all():
        raise ValueError("Duplicate or invalid five-minute timestamp")
    if (
        bars.isna().any().any()
        or bars.abs().eq(float("inf")).any().any()
        or (bars["low"] <= 0).any()
        or (bars["low"] > bars[["open", "close"]].min(axis=1)).any()
        or (bars["high"] < bars[["open", "close"]].max(axis=1)).any()
        or (bars[["volume", "amount"]] < 0).any().any()
        or (bars["volume"] % 1 != 0).any()
    ):
        raise ValueError("Invalid OHLC, volume or amount")
    bars.insert(0, "bar_end", t)
    bars.insert(0, "thscode", thscode)
    bars.insert(0, "source", source)
    return bars.sort_values("bar_end", ignore_index=True)


def sync_5m(
    con: duckdb.DuckDBPyConnection, thscode: str, start: str, end: str, *, source: str
) -> pd.DataFrame:
    """Upsert only returned timestamps and report counts for each observed day."""
    bars = fetch_5m(thscode, start, end, source=source)
    con.execute("""
        CREATE TABLE IF NOT EXISTS raw_kline_5m (
            source VARCHAR, thscode VARCHAR, bar_end TIMESTAMP,
            open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
            volume BIGINT, amount DOUBLE,
            PRIMARY KEY (source, thscode, bar_end)
        )
    """)
    con.register("_marketdb_5m_input", bars)
    try:
        con.execute(
            "INSERT OR REPLACE INTO raw_kline_5m BY NAME SELECT * FROM _marketdb_5m_input"
        )
    finally:
        con.unregister("_marketdb_5m_input")
    return (
        bars.groupby(bars.bar_end.dt.date.rename("date"))
        .size()
        .reset_index(name="bars")
    )
