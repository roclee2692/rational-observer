"""宏观指标采集 → L0 macro_indicators 表。
VIX(恐慌)/ DXY(美元)/ US10Y(美债收益率) —— 训练宏观直觉、驱动警报。

数据源策略:
  1. 先试 yfinance (带间隔,避免 429)
  2. 回退:用 Sina 上的 ETF 代理估算
  3. 全失败则跳过,不影响日报主体
"""
from __future__ import annotations
import datetime as dt
import re
import time
import urllib.request as ureq
from db import connect

# indicator -> yfinance ticker
YF_INDICATORS = {
    "VIX": "^VIX",        # 恐慌指数
    "DXY": "DX-Y.NYB",    # 美元指数
    "US10Y": "^TNX",      # 美债10年收益率(注意是 x10 的报价)
}

# 新浪国内替代 (ETF 代理,不够精确但国内可直连)
FALLBACK_SINA = {
    "VIX": "gb_vixy",     # VIXY → 跟踪 VIX 期货,价格 ≈ VIX/10 (粗略)
    "DXY": "gb_uup",      # UUP → 美元多头ETF, DXY ≈ UUP * 4
    "US10Y": "gb_tlt",    # TLT → 20+年国债ETF, 收益率可用息率反推
}


def _yf_latest(ticker: str) -> float | None:
    import yfinance as yf
    try:
        h = yf.Ticker(ticker).history(period="1d")
        if not h.empty:
            return float(h.iloc[-1].Close)
    except Exception:
        pass
    return None


def _sina_price(ticker: str) -> float | None:
    """新浪行情单一价格。ticker 格式: gb_vixy 等 US 代码。"""
    url = f"https://hq.sinajs.cn/list={ticker}"
    req = ureq.Request(url, headers={"Referer": "https://finance.sina.com.cn"})
    try:
        body = ureq.urlopen(req, timeout=10).read()
    except Exception:
        return None
    text = body.decode("gbk", errors="replace").strip()
    m = re.search(r'"(.+)"', text)
    if not m:
        return None
    fields = m.group(1).split(",")
    if len(fields) > 1 and ticker.startswith("gb_"):
        try:
            return float(fields[1])
        except ValueError:
            return None
    return None


def _convert(indicator: str, price: float) -> float:
    """ETF 代理价 → 指标近似值 (粗略但量级合理)
    VIXY ≈ VIX × 1.1~1.3 (含期货升水)
    UUP  ≈ DXY / 3.75
    TLT  ≈ US10Y 负相关: 低 TLT = 高 US10Y
    """
    conv = {
        "VIX":   lambda p: round(p / 1.2, 2),   # VIXY$21 → VIX≈17
        "DXY":   lambda p: round(p * 3.76, 2),   # UUP$28 → DXY≈105
        "US10Y": lambda p: round(4.5 + (94 - p) * 0.07, 2),  # TLT$86 → 4.5+0.56=5.06%
    }
    fn = conv.get(indicator)
    return fn(price) if fn else price


def run(today: str | None = None):
    today = today or dt.date.today().isoformat()
    con = connect()
    ok = 0
    values: dict[str, float] = {}

    for name, ticker in YF_INDICATORS.items():
        time.sleep(3)  # 间隔避免 yfinance 429
        val = _yf_latest(ticker)
        if val is not None:
            values[name] = val
            print(f"  ✓ {name:6} {val:.2f} (yfinance)")
            ok += 1
            continue

        # 回退:新浪代理
        fallback_ticker = FALLBACK_SINA.get(name)
        if fallback_ticker:
            fval = _sina_price(fallback_ticker)
            if fval is not None:
                converted = _convert(name, fval)
                values[name] = converted
                print(f"  ⚠ {name:6} {converted:.2f} (Sina {fallback_ticker}={fval} → 估算)")
                ok += 1
                continue

        print(f"  ✗ {name:6} 无数据")

    for name, val in values.items():
        con.execute(
            "INSERT OR REPLACE INTO macro_indicators VALUES (?,?,?)",
            [today, name, val],
        )
    print(f"宏观采集 {today}: {ok}/{len(YF_INDICATORS)}")


if __name__ == "__main__":
    run()