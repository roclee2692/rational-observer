"""每日采集 (Job 1, Phase 0 骨架)。
遍历 enabled 资产,按 source 调对应 API,写入 L0 时序库。
观察资产(target=0)同样采集 —— 它们进时序库、可分析,只是不计入组合。

国内数据源 (GFW 内直连):
  - sina:   新浪财经 (US股票 gb_xxx, A股 sh/sz 开头)
  - gateio: Gate.io 交易所 (加密币种)
  - manual: 手工录入
"""
from __future__ import annotations
import json
import re
import urllib.request as ureq
from assets import enabled
from db import connect, upsert_price


def _sina_raw(ticker: str) -> str | None:
    """调用新浪行情 API,返回原始 CSV 行 (去掉 var 包裹)。"""
    url = f"https://hq.sinajs.cn/list={ticker}"
    req = ureq.Request(url, headers={"Referer": "https://finance.sina.com.cn"})
    try:
        body = ureq.urlopen(req, timeout=15).read()
    except Exception:
        return None
    text = body.decode("gbk", errors="replace").strip()
    # 格式: var hq_str_xxx="field1,field2,...";
    m = re.search(r'"(.+)"', text)
    return m.group(1) if m else None


def fetch_sina(ticker: str):
    """新浪行情。
    ticker 格式:
      - gb_voo    → US 股票/ETF (字段位置不同)
      - sh518880  → 上交所 A 股
      - sz159920  → 深交所 A 股
    """
    raw = _sina_raw(ticker)
    if not raw:
        return None
    fields = raw.split(",")
    if len(fields) < 10:
        return None

    if ticker.startswith("gb_"):
        # US 股票: 1=现价(盘前/收盘后可能含时间戳), 5=开盘, 6=最高, 7=最低, 10=成交量
        # 字段2/3可能是涨跌额/时间戳, 实际现价在1
        c = _f(fields[1])
        o = _f(fields[5])
        h = _f(fields[6])
        l = _f(fields[7])
        v = _f(fields[10], intify=True) if len(fields) > 10 else 0.0
    elif ticker.startswith(("sh", "sz")):
        # A 股: 3=现价, 1=开盘, 4=最高, 5=最低, 8=成交量(股)
        # 未开盘时 c=0，跳过避免错误写入 0 值导致假暴跌
        c = _f(fields[3])
        o = _f(fields[1])
        h = _f(fields[4])
        l = _f(fields[5])
        v = _f(fields[8], intify=True) if len(fields) > 8 else 0.0
        if c == 0 and o == 0:  # 未开盘/休市，无有效数据
            return None
    else:
        return None

    if c is None or c <= 0:
        return None
    return dict(o=o or c, h=h or c, l=l or c, c=c, v=v or 0.0)


def fetch_gateio(pair: str):
    """Gate.io 行情 (国内可直连)。
    pair 格式: btc_usdt, eth_usdt, tao_usdt, ...
    """
    url = f"https://data.gateapi.io/api2/1/ticker/{pair}"
    try:
        body = ureq.urlopen(url, timeout=15).read()
        d = json.loads(body)
    except Exception:
        return None
    last = _f(d.get("last"))
    high = _f(d.get("high24hr"))
    low = _f(d.get("low24hr"))
    if last is None:
        return None
    return dict(o=last, h=high or last, l=low or last, c=last, v=0.0)


def _f(val: str | float | None, intify: bool = False) -> float | None:
    """安全的浮点数转换"""
    if val is None:
        return None
    try:
        v = float(val)
        return float(v) if not intify else float(int(v))
    except (ValueError, TypeError):
        return None


def run(today: str | None = None):
    today = today or __import__("datetime").date.today().isoformat()
    con = connect()
    ok = skip = 0
    for a in enabled():
        src = a["source"]
        if src == "manual":
            continue  # CASH 等手工资产不抓
        try:
            if src == "sina":
                d = fetch_sina(a["ticker"])
            elif src == "gateio":
                d = fetch_gateio(a["ticker"])
            else:
                d = None
            if d:
                upsert_price(con, today, a["id"], d["o"], d["h"], d["l"], d["c"], d["v"])
                print(f"  ✓ {a['id']:7} {d['c']:.2f}")
                ok += 1
            else:
                print(f"  ⚠ {a['id']:7} 无数据")
                skip += 1
        except Exception as e:
            print(f"  ✗ {a['id']:7} {e}")
            skip += 1
    print(f"采集完成 {today}: 成功 {ok} / 跳过 {skip}")


if __name__ == "__main__":
    run()