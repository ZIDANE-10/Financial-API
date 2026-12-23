import sys
from types import SimpleNamespace

import pandas as pd
import pytest
from marketdb.providers import minute

DAY = "2026-11-23"
ARGS = ("600519.SH", DAY, DAY)


@pytest.fixture
def frame():
    return pd.DataFrame(
        {
            "day": [DAY + " 09:35:00", DAY + " 09:40:00", "2026-11-24 09:35:00"],
            "open": [12] * 3,
            "high": [13] * 3,
            "low": [10] * 3,
            "close": [11] * 3,
            "volume": [100] * 3,
            "amount": [1100] * 3,
        }
    )


def test_sync_keeps_sources_separate_and_replaces_bars(fresh_db, monkeypatch, frame):
    calls = []

    def sina(**kwargs):
        calls.append(kwargs)
        return frame

    monkeypatch.setitem(
        sys.modules, "akshare", SimpleNamespace(stock_zh_a_hist_min_sina=sina)
    )
    count = minute.sync_5m(fresh_db, *ARGS, source="sina")
    assert count.bars.tolist() == [2]
    assert calls == [{"symbol": "sh600519", "period": "5", "adjust": ""}]
    frame.loc[0, "close"] = 12
    minute.sync_5m(fresh_db, *ARGS, source="sina")
    assert fresh_db.execute(
        "select count(*), sum(close) from raw_kline_5m"
    ).fetchone() == (2, 23)

    def query(code, fields, **kwargs):
        assert code == "sh.600519"
        assert kwargs == {
            "start_date": DAY,
            "end_date": DAY,
            "adjustflag": "3",
            "frequency": "5",
        }
        data = frame.assign(
            code=code, time=pd.to_datetime(frame.day).dt.strftime("%Y%m%d%H%M%S000")
        )
        return SimpleNamespace(error_code="0", get_data=lambda: data.astype(str))

    bs = SimpleNamespace(
        login=lambda: SimpleNamespace(error_code="0"),
        logout=lambda: calls.append("logout"),
        query_history_k_data_plus=query,
    )
    monkeypatch.setitem(sys.modules, "baostock", bs)
    minute.sync_5m(fresh_db, *ARGS, source="baostock")
    assert fresh_db.execute("select count(*) from raw_kline_5m").fetchone() == (4,)
    assert calls[-1] == "logout"


@pytest.mark.parametrize(
    "field, value",
    [
        ("close", 15),
        ("volume", -1),
        ("amount", None),
        ("day", DAY + " 09:40:00"),
        ("day", DAY + " 12:05:00"),
        ("day", DAY + " 10:03:00"),
    ],
)
def test_reject_bad_bar(monkeypatch, frame, field, value):
    frame.loc[0, field] = value
    monkeypatch.setattr(
        minute, "_sina", lambda code: frame.rename(columns={"day": "bar_end"})
    )
    with pytest.raises(ValueError):
        minute.fetch_5m(*ARGS, source="sina")


def test_empty_range_and_invalid_inputs(monkeypatch, frame):
    monkeypatch.setattr(
        minute, "_sina", lambda code: frame.rename(columns={"day": "bar_end"})
    )
    with pytest.raises(ValueError, match="No bars"):
        minute.fetch_5m("600519.SH", "2025-01-01", "2025-01-02", source="sina")
    with pytest.raises(ValueError, match="source"):
        minute.fetch_5m(*ARGS, source="unknown")
    with pytest.raises(ValueError, match="code"):
        minute.fetch_5m("600519", DAY, DAY, source="sina")


def test_bao_page_error_logs_out_without_persisting(fresh_db, monkeypatch, frame):
    events = []
    result = SimpleNamespace(error_code="0", error_msg="page failed")

    def get_data():
        result.error_code = "1"
        return frame

    result.get_data = get_data
    bs = SimpleNamespace(
        login=lambda: SimpleNamespace(error_code="0"),
        logout=lambda: events.append("logout"),
        query_history_k_data_plus=lambda *args, **kwargs: result,
    )
    monkeypatch.setitem(sys.modules, "baostock", bs)
    with pytest.raises(RuntimeError, match="page failed"):
        minute.sync_5m(fresh_db, *ARGS, source="baostock")
    assert events == ["logout"]
    assert ("raw_kline_5m",) not in fresh_db.execute("SHOW TABLES").fetchall()
