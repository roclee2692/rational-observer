# Research Lab 首版：独立的预测台账与评分

它记录问题、证据与概率预测，并按事前写好的条件核对结果。它不会生成投资建议或执行交易。现有 L4 自由文本台账、L0 数据库、Hermes、飞书、定时任务和配置均不变。新工具不会自动启动，也不需要额外的 Python 软件包。

## 为什么独立存储

当前 `src/ledger.py` 保存自由文本、整数置信度和人工复盘，这些记录不能事后当成概率预测评分。Research Lab 使用一个显式指定的新 SQLite 文件，不导入或升级既有台账。它拒绝覆盖已有文件，也拒绝把其他 SQLite 文件当作研究库。运行时请使用自己指定的独立目录；备份该文件可保留研究记录，停用只需停止调用，无需迁移或回滚现网数据。

## 手动试跑

在仓库根目录执行，先建立 `data` 目录（仓库已忽略这个目录）。例子使用虚构资产和虚构概率，不是市场结论。把下面的日期换成未来实际要验证的 UTC 日期。

```sh
mkdir -p data
python src/research_lab.py --db data/research-lab.sqlite init
python src/research_lab.py --db data/research-lab.sqlite hypothesis \
  '虚构指数 DEMO 是否达到阈值？' --falsifier '指定日收盘低于 100'
python src/research_lab.py --db data/research-lab.sqlite evidence 1 \
  --kind unverified_hypothesis --source 'demo:note-1' --note '演示先验，不是市场证据'
python src/research_lab.py --db data/research-lab.sqlite forecast 1 \
  --asset DEMO --event-date 2030-01-10 --operator ge --threshold 100 \
  --p 0.70 --baseline 0.50 --baseline-source '仅为演示的固定先验' \
  --observation-source 'demo-data-v1' --author demo
python src/research_lab.py --db data/research-lab.sqlite revise 1 \
  --p 0.80 --reason '示例中的新证据' --source 'demo:note-2'
python src/research_lab.py --db data/research-lab.sqlite history 1
python src/research_lab.py --db data/research-lab.sqlite report 1
```

到期次日（UTC）或更晚，准备只含 `date,asset,close` 三列的 UTF-8 CSV；仅按资产与目标日精确匹配。比如首行是 `date,asset,close`，某条观测可写成 `2030-01-10,DEMO,105`。

```sh
python src/research_lab.py --db data/research-lab.sqlite settle 1 \
  --observations /path/to/research-observations.csv --source 'demo-data-v1'
python src/research_lab.py --db data/research-lab.sqlite report 1
```

- `ge` / `le` 含等号。预测和更新在目标 UTC 日开始前截止；结算要等这一天结束，避免使用尚未完整的日数据。遇休市或缺行时返回 `pending_data`，不会拿前后一天替代，也不算预测失败。重复观测、来源不符和重复结算会报错。
- 第一次概率不覆盖，每条调整带上时刻、证据和理由。已结算结果不覆盖。记录的数据来源标签和 CSV 的 SHA-256 用于对照，并不证明 CSV 来自该提供方或是当时已发布的版本。
- 报告按假设和预测主体，在同一批已结算事件上分别计算初始、最后一次更新和事先登记的基线。事件标识为资产、目标日、比较符和阈值。每位主体对同一事件只能登记一次，后续用 `revise`；有多个主体时用 `report 1 --author demo`，不会混合评分。若旧版试用库已重复结算同一事件，报告会拒绝评分，不会删除旧记录。比较不跨未结算事件；空样本时分数为 `null`。Brier 和自然对数 Log Loss 越低越好；后者对赋给实际结果的概率使用 `1e-15` 下限。校准给出五个固定桶的样本数、平均预测概率与实际发生率，不做小样本显著性推断。最后一次更新使用了更多信息，不能当成与初始预测相同提前量下的公平比赛。
- 研究者负责登记基线的估计窗口和来源，并统一标的、单位、收盘定义。当前程序不自动计算历史基率，不判断数据许可，不验证来源真伪，也不对重叠事件或反复试验做统计校正。不同主体可能预测了不同事件，或使用了不同提前量；要横向比较，研究设计仍须锁定相同的事件集合和预测期限。真实研究应保留输入版本、先冻结规则，再基于时间顺序做独立验证。

## 验证范围

`python -m pytest -q` 包含针对这个工具的离线测试：独立数据库、历史保留、结算边界、缺失/重复观测、同样本记分及 CLI 入口。测试只用虚构输入和临时数据库。首版没有历史回测结果，没有线上验证或调度接入，也没有改动现有仓库文件。
