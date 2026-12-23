# Python 子项目

`python/` 是同花顺金融数据服务 monorepo 中唯一的 Python 项目根，面向 Python 应用、Notebook、研究脚本和本地 DuckDB 工作流。这里包含远端取数 toolkit、本地 `marketdb` CLI/Python SDK、可执行示例、测试和维护工具。

如果只想通过终端或 Agent 一体化使用远端和本地能力，优先选择 [`hithink-finance` CLI](../hithink-finance-cli/README.md)；如果需要 Python 二次开发或已经使用 marketdb，再进入本目录。

## 目录结构

```text
python/
├── marketdb/          本地 DuckDB 包、CLI、SDK 和 SQL 资产
├── toolkit/
│   ├── fuyao/         远端数据 Python client 与 JSON CLI
│   └── marketdb/      本地数据详细使用文档
├── examples/          可执行 Python 示例
├── tests/             pytest 测试套件
├── tools/             Python 维护工具
├── bootstrap.py       安装、建库和同步入口
└── pyproject.toml     Python 包与依赖配置
```

## 安装

需要 Python 3.11 或更高版本。在 monorepo 根执行：

```bash
python -m pip install -e ./python
```

从旧版根级 Python 布局升级时，先按 [Monorepo 版本升级指南](../docs/monorepo-migration.md) 卸载旧 editable 映射并从 `./python` 重装。根级 `data/market.duckdb`、`.env` 和 `refer-to/data/` 不需要迁移。

## 数据口径与模型输入

以下第三方模块提供 DataFrame 和 DuckDB 表。使用者需要另行选择分析模型，定义特征、预测目标和验证方法。取数校验只检查数据覆盖与一致性，无法证明模型有预测能力。

- 对齐分钟行情与分笔估算时，分别筛选 `source='tdx'` 和 `source='tdx_l1_estimate'`，再按 `thscode` 和北京时间 `bar_end` 关联。成交量 `volume_lots` 的单位是手，五分钟表的 `volume` 单位是股。
- 回测时按数据实际可用时间取值。某分钟结束后才能使用该分钟完整的行情与净买入估算；收盘后发布的日级资金数据不能作为当日盘中已知的输入。
- 保留数据源和计算口径。大额分笔净买入是按成交记录大小估算的指标，不能替代供应商日级主力净额。两个指标应分别验证。

## 通达信分钟行情和日级资金流向

在仓库根目录运行 `python -m pip install -e "./python[tdx]"`。此 Python 模块通过第三方 [eltdx](https://github.com/electkismet/eltdx) 查询通达信，独立于同花顺的服务和凭据。无需配置同花顺 API Key。实际可用范围由上游决定。

```python
from datetime import datetime, timedelta, timezone
from marketdb.db import connection
from marketdb.providers.tdx import sync_history

today = datetime.now(timezone(timedelta(hours=8))).date()
start, end = today - timedelta(days=30), today - timedelta(days=1)
with connection("out/tdx/600519.duckdb") as con:
    bars, flows = sync_history(con, "600519.SH", start.isoformat(), end.isoformat())
    print(bars, flows)
```

- 日期含首尾，限北京时间今天以前的沪深个股。按该股日线核对交易日期，资金流向取最近 60 条，分钟行情按需分页。建议每次查询最近一个月。只在内存中处理可使用 `from marketdb.providers.tdx import fetch_history`，调用 `fetch_history(thscode, start, end)` 返回两个 DataFrame。
- `raw_kline_1m` 为不复权分钟线。`bar_end` 使用北京时间，上午 09:31 至 11:30，下午 13:01 至 15:00。`volume_lots` 为手，汇总换算成股后可能与日线有尾差。保留集合竞价时段上游的零成交记录。
- `raw_capital_flow_daily` 保存日级资金净额。按 [eltdx 字段说明](https://github.com/electkismet/eltdx/blob/main/docs/METHOD_REFERENCE.md)，`main_net`、`super_large_net`、`large_net`、`active_buy_net` 依次取主力净额、超大单净买入、大单净买入、主买净额（N004 至 N007）。保留上游数值，未确认金额单位，不做单位换算或跨供应商拼接。
- `sync_history` 需要未开启事务的连接。若任何一天不足 240 根、时间点异常、开收盘价与日线不符，或资金日期与日线不一致，本次同步会失败。两张表在一个事务内按来源 `tdx`、代码和时间更新，返回本次校验的分钟行数、资金行数。停牌或非标准交易时段可能无法通过校验。

## 用通达信分笔估算分钟净买入

安装上面的 `tdx` 可选依赖后，使用以下 Python 接口查询已结束的沪深 A 股交易日。此功能独立调用 [eltdx 历史分笔接口](https://github.com/electkismet/eltdx/blob/main/docs/METHOD_REFERENCE.md)，不改变 `sync_history` 的结果。

```python
from datetime import datetime, timedelta, timezone
from marketdb.db import connection
from marketdb.providers.tdx import sync_minute_flow

today = datetime.now(timezone(timedelta(hours=8))).date()
start = (today - timedelta(days=30)).isoformat()
end = (today - timedelta(days=1)).isoformat()
with connection("out/tdx/600519.duckdb") as con:
    print(sync_minute_flow(con, "600519.SH", start, end))
```

只需 DataFrame 时，使用同一模块的 `fetch_minute_flow("600519.SH", start, end)`。同步会逐日取分笔，按分钟核对成交量。若缺失有成交的分钟、出现未知方向或交易量不匹配，整段拒绝写入。日期覆盖以可获取的个股日线、分钟线和分笔的交集为限。成功时以来源 `tdx_l1_estimate`、股票代码和分钟终点为键更新 `calc_capital_flow_1m`，返回本次写入的行数。

**数据口径**  每行表示该分钟的增量。通达信 L1 分笔可能合并多笔撮合，无法还原委托单或识别交易者。该估算不能替代日级主力净额，也不应与官方盘中累计值直接比较。

| 字段 | 含义 |
| --- | --- |
| `bar_end` | 北京时间的分钟终点。09:25 开盘撮合并入 09:31，11:30 和 15:00 的成交归入相应收盘分钟。排除未成交竞价快照和盘后固定价格交易。 |
| `tick_count`、`volume_lots` | 分笔记录数、成交手数。仅在对应分钟 K 线量额均为零时允许无分笔。 |
| `buy_cny`、`sell_cny`、`neutral_cny` | 按上游买、卖、中性标记分别累加成交价 × 手数 × 100，单位为元。 |
| `net_buy_cny` | 买入额减卖出额。中性金额单列，不参与净额计算。 |
| `large_print_net_cny` | 仅计算单条分笔估算金额严格大于 20 万元的买入额减卖出额，按分笔大小筛选。 |

## 第三方五分钟行情

在仓库根目录运行 `python -m pip install -e "./python[minute]"`。该可选模块通过 BaoStock 或 AKShare 的新浪接口查询沪深个股不复权 5 分钟 K 线，无需同花顺凭据。Node CLI 和同花顺 REST 接口保持原样。

```python
from datetime import date, timedelta
from marketdb.db import connection
from marketdb.providers.minute import sync_5m

end = date.today() - timedelta(days=1)
start = end - timedelta(days=29)
with connection("out/minute.duckdb") as con:
    counts = sync_5m(con, "600519.SH", start.isoformat(), end.isoformat(), source="baostock")
    print(counts)
```

- 日期含首尾。只取数据时可用 `fetch_5m(thscode, start, end, source="sina")`，返回 DataFrame。BaoStock 按日期请求，新浪只返回近期滚动窗口，再按日期过滤。空区间会报错，非空结果也可能仅覆盖部分日期。
- `sync_5m` 返回实际有数据的日期和根数。常规完整交易日通常有 48 根。请核对首尾、缺日和盘中未完成的记录。BaoStock 的会话由模块负责登录和退出，避免在同一进程中与其他 BaoStock 会话并用。
- DuckDB 表 `raw_kline_5m` 按 `source, thscode, bar_end` 更新，时间为北京时间的周期终点，价格为元，成交量为股，成交额为元。同一时间两家数据源的价格和成交量可能不同，查询时请指定来源。该表与同花顺日线独立，不自动补缺或拼接。

## 选择远端还是本地

| 目标 | 使用 |
| --- | --- |
| 最新行情、集合竞价、财报、财务指标、估值、指数、基金、特色数据、标的检索 | [`toolkit/fuyao/`](toolkit/fuyao/README.md) |
| 历史行情、复权、面板、SQL、研究数据准备 | [`toolkit/marketdb/`](toolkit/marketdb/README.md) |
| 不确定数据在哪或需要组合两者 | [`toolkit/README.md`](toolkit/README.md) |

上游 REST 参数与响应字段统一在 [`../docs/api/`](../docs/api/README.md) 维护；Python 文档只说明函数、脚本和本地处理方式。

## 快速开始

### 远端取数

先从 <https://fuyao.aicubes.cn/admin/> 获取统一 API Key，并设置推荐的用户级环境变量 `HITHINK_FINANCE_API_KEY`。Python 也会读取 `hithink-finance/credentials.env` 用户级凭据文件；`FUYAO_TOKEN` 和 `API_KEY` 仅保留为旧版本兼容来源：

```bash
python python/toolkit/fuyao/scripts/fuyao.py tickers-search --q "贵州茅台"
python python/toolkit/fuyao/scripts/fuyao.py prices-snapshot --thscodes 600519.SH
python python/toolkit/fuyao/scripts/fuyao.py financials-income --thscode 600519.SH --limit 4
python python/toolkit/fuyao/scripts/fuyao.py valuations-snapshot --thscodes 600519.SH,000001.SZ
```

### 本地数据库

```bash
python python/bootstrap.py
marketdb status --json --db data/market.duckdb
marketdb describe --db data/market.duckdb
marketdb validate --json --db data/market.duckdb
```

`bootstrap.py` 会安装 Python 包、初始化数据库并按配置同步数据。日常增量使用：

```bash
marketdb auto-sync --db data/market.duckdb
```

## Python SDK

账户限额触发时，REST 客户端保留业务码 `4001`、`message` 和 `request_id`。秒限时降低请求频率，日限时停止自动重试，明日再试。

远端 client 位于 `toolkit/fuyao/scripts/fuyao_client.py`；本地 SDK 通过 `marketdb.MarketDB` 暴露：

```python
from marketdb import MarketDB

with MarketDB.open("data/market.duckdb") as db:
    daily = db.get_daily("600519.SH", start="2025-01-01", adjust="forward")
    panel = db.get_panel(start="2026-01-01", end="2026-01-31")
```

详细调用方式见 [toolkit 路由](toolkit/README.md)，可运行示例见 [`examples/`](examples/README.md)。

## 验证

从 monorepo 根执行：

```bash
python python/bootstrap.py --help
python python/toolkit/fuyao/scripts/fuyao.py --help
python -m pytest python/tests/
```

测试与示例默认假设当前工作目录是 monorepo 根。大结果写入 `/tmp/`、`out/` 或用户指定路径，不要把全市场、多年或多标的原始结果打印到 Agent 对话。

## 安全

- API Key 可以由用户提供给 Agent 上下文代配，也可通过环境变量、Secret 或隐藏输入传入；Agent 不复述，并提示聊天平台可能保留消息记录。Key 不写入代码、日志或 Git。
- 本地 DuckDB 不存储 API Key。
- 数据分析应标注来源、时间、复权口径和“非投资建议”。
