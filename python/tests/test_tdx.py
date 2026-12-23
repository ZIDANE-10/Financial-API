import sys
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import duckdb
import pytest
from marketdb.providers import tdx

ARGS = ("600519.SH", "2025-04-01", "2025-04-01")


@pytest.fixture
def sample(monkeypatch):
    day = datetime(2025, 4, 1, tzinfo=timezone(timedelta(hours=8)))
    bars = [
        NS(
            time=day + timedelta(minutes=minute),
            open=10,
            high=11,
            low=9,
            close=10,
            volume_lots=5,
            amount=5000,
        )
        for minute in [*range(571, 691), *range(781, 901)]
    ]
    flow = [
        {
            "N001": ARGS[1],
            "N002": "600519",
            "N004": -5,
            "N005": -7,
            "N006": 2,
            "N007": 1,
        }
    ]
    offsets = []

    def get(code, period, count, **kwargs):
        assert code == "sh600519"
        if period == "day":
            rows = [NS(time=day, open=10, close=10)]
        else:
            assert period == "1m" and kwargs["bar_time"] == "start"
            start = kwargs["start"]
            offsets.append(start)
            stop = len(bars) - start
            rows = bars[max(0, stop - count) : stop] if stop > 0 else []
        return NS(
            full_code=code,
            adjust_mode="none",
            bars=rows,
            count=len(rows),
            period_name=period,
        )

    client = NS(
        bars=NS(get=get),
        money_flow=NS(history=lambda code, days: NS(code=code, rows=flow)),
    )
    monkeypatch.setitem(
        sys.modules, "eltdx", NS(TdxClient=lambda **kw: nullcontext(client))
    )
    return NS(bars=bars, flow=flow, offsets=offsets, client=client)


def test_history_paging_and_idempotence(sample, fresh_db, monkeypatch):
    monkeypatch.setattr(tdx, "_PAGE", 130)
    assert tdx.sync_history(fresh_db, *ARGS) == (240, 1)
    assert sample.offsets == [0, 130]
    sample.flow[0]["N004"] = -3
    tdx.sync_history(fresh_db, *ARGS)
    assert fresh_db.execute(
        "select main_net from raw_capital_flow_daily"
    ).fetchall() == [(-3,)]
    n, first, last = fresh_db.execute(
        "select count(*), min(bar_end), max(bar_end) from raw_kline_1m"
    ).fetchone()
    assert n == 240
    assert (first.strftime("%H:%M"), last.strftime("%H:%M")) == ("09:31", "15:00")


@pytest.mark.parametrize(
    "problem",
    [
        "missing",
        "duplicate",
        "bad_price",
        "shift",
        "wrong_code",
        "null_flow",
        "duplicate_flow",
        "wrong_day",
        "bad_close",
    ],
)
def test_refuse_partial_or_corrupt_data(sample, problem):
    if problem == "missing":
        sample.bars.pop()
    elif problem == "duplicate":
        sample.bars[3] = sample.bars[2]
    elif problem == "bad_price":
        sample.bars[0].high = 0
    elif problem == "shift":
        sample.bars[119].time += timedelta(minutes=1)
    elif problem == "wrong_code":
        sample.flow[0]["N002"] = "600000"
    elif problem == "null_flow":
        sample.flow[0]["N004"] = None
    elif problem == "duplicate_flow":
        sample.flow.append(sample.flow[0])
    elif problem == "wrong_day":
        sample.flow[0]["N001"] = "2025-04-02"
    else:
        sample.bars[-1].close = 11
    with pytest.raises(ValueError):
        tdx.fetch_history(*ARGS)


def test_rollback_if_flow_write_fails(sample, fresh_db):
    fresh_db.execute("create table raw_capital_flow_daily (unrelated int)")
    with pytest.raises(duckdb.Error):
        tdx.sync_history(fresh_db, *ARGS)
    assert ("raw_kline_1m",) not in fresh_db.execute("show tables").fetchall()


def test_future_request_is_rejected_before_connecting():
    with pytest.raises(ValueError, match="before today"):
        tdx.fetch_history(ARGS[0], ARGS[1], "2999-01-01")


@pytest.fixture
def tick_sample(sample):
    client = sample.client
    ticks = []

    def add(m, lots, side, **flags):
        ticks.append(
            NS(
                time_minutes=m,
                absolute_index=len(ticks),
                price_milli=10000,
                volume=lots,
                side=side,
                is_actual_trade=flags.get("actual", True),
                is_after_hours_fixed_price=flags.get("post", False),
                is_opening_match=(m == 565),
            )
        )

    for bar in sample.bars:
        bar.volume_lots = bar.amount = 0
    add(560, 999, "buy", actual=False)
    add(565, 3, "neutral")
    add(570, 201, "buy")
    add(570, 200, "sell")
    add(690, 2, "sell")
    add(780, 5, "buy")
    add(900, 202, "sell")
    add(905, 40, "status_5", post=True)
    for index, lots in [(0, 404), (119, 2), (120, 5), (239, 202)]:
        sample.bars[index].volume_lots = lots
        sample.bars[index].amount = lots * 1000
    page = NS(
        full_code="sh600519", trading_date=sample.bars[0].time.date(), ticks=ticks
    )
    client.trades = NS(all_history=lambda code, day: page)
    return page


def test_minute_flow_buckets_and_upsert(tick_sample, fresh_db):
    df = tdx.fetch_minute_flow(*ARGS)
    assert len(df) == 240
    assert df.tick_count.sum() == 6
    assert df.loc[0, "neutral_cny"] == 3000
    assert df.loc[0, "net_buy_cny"] == 1000
    assert df.loc[0, "large_print_net_cny"] == 201000
    assert df.loc[119, "net_buy_cny"] == -2000
    assert df.loc[120, "net_buy_cny"] == 5000
    assert df.loc[239, "large_print_net_cny"] == -202000
    assert df.loc[1, "tick_count"] == 0
    for _ in range(2):
        assert tdx.sync_minute_flow(fresh_db, *ARGS) == 240
    assert fresh_db.execute("select count(*) from calc_capital_flow_1m").fetchone() == (
        240,
    )


@pytest.mark.parametrize(
    "problem", ["symbol", "date", "volume", "missing", "duplicate", "side", "time"]
)
def test_minute_flow_refuses_unverified_data(tick_sample, fresh_db, problem):
    if problem == "symbol":
        tick_sample.full_code = "sh600000"
    elif problem == "date":
        tick_sample.trading_date += timedelta(days=1)
    elif problem == "volume":
        tick_sample.ticks[2].volume += 1
    elif problem == "missing":
        tick_sample.ticks.pop(4)
    elif problem == "duplicate":
        tick_sample.ticks.append(tick_sample.ticks[1])
    elif problem == "side":
        tick_sample.ticks[2].side = "unknown"
    else:
        tick_sample.ticks[2].time_minutes = 750
    with pytest.raises(ValueError):
        tdx.sync_minute_flow(fresh_db, *ARGS)
    assert ("calc_capital_flow_1m",) not in fresh_db.execute("show tables").fetchall()
