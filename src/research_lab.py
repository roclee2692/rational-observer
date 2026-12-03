"""Opt-in forecast research. Never imports the live observer or its databases."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path

APP_ID = 0x524C4142  # RLAB
SCHEMA_VERSION = 1
EVIDENCE_KINDS = ("fact", "academic_result", "market_opinion", "ai_inference",
                  "user_judgment", "unverified_hypothesis")
SCHEMA = """
CREATE TABLE hypotheses (
    id INTEGER PRIMARY KEY, registered TEXT NOT NULL, question TEXT NOT NULL,
    falsifier TEXT NOT NULL
);
CREATE TABLE evidence (
    id INTEGER PRIMARY KEY, hypothesis_id INTEGER NOT NULL REFERENCES hypotheses,
    recorded TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL, note TEXT NOT NULL
);
CREATE TABLE forecasts (
    id INTEGER PRIMARY KEY, hypothesis_id INTEGER NOT NULL REFERENCES hypotheses,
    registered TEXT NOT NULL, asset TEXT NOT NULL, event_date TEXT NOT NULL,
    operator TEXT NOT NULL CHECK(operator IN ('ge', 'le')), threshold REAL NOT NULL,
    probability REAL NOT NULL, baseline REAL NOT NULL, baseline_source TEXT NOT NULL,
    author TEXT NOT NULL, observation_source TEXT NOT NULL
);
CREATE TABLE updates (
    id INTEGER PRIMARY KEY, forecast_id INTEGER NOT NULL REFERENCES forecasts,
    recorded TEXT NOT NULL, probability REAL NOT NULL, reason TEXT NOT NULL,
    source TEXT NOT NULL
);
CREATE TABLE outcomes (
    forecast_id INTEGER PRIMARY KEY REFERENCES forecasts, recorded TEXT NOT NULL,
    observed REAL NOT NULL, outcome INTEGER NOT NULL CHECK(outcome IN (0, 1)),
    source TEXT NOT NULL, sha256 TEXT NOT NULL
);
"""


class ResearchError(ValueError):
    """Invalid input or an operation outside the preregistered workflow."""


def timestamp(now=None):
    now = now if now is not None else dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ResearchError("clock must be timezone-aware")
    return now.astimezone(dt.timezone.utc).isoformat(timespec="microseconds")


def iso_date(value):
    try:
        date = dt.date.fromisoformat(value)
        if date.isoformat() != value:
            raise ValueError
        return date
    except (TypeError, ValueError) as exc:
        raise ResearchError("date must be YYYY-MM-DD") from exc


def finite(value):
    try:
        number = float(value)
    except (ValueError, TypeError) as exc:
        raise ResearchError("expected a finite number") from exc
    if not math.isfinite(number):
        raise ResearchError("expected a finite number")
    return number


def probability(value):
    value = finite(value)
    if not 0 <= value <= 1:
        raise ResearchError("probabilities must be between 0 and 1")
    return value


def required(value):
    value = value.strip()
    if not value:
        raise ResearchError("text fields must not be empty")
    return value


def path_uri(path, mode):
    return Path(path).resolve().as_uri() + "?mode=" + mode


def init(path):
    path = Path(path)
    # Exclusive creation, even if the caller supplies a legacy database path.
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path_uri(path, "rw"), uri=True)) as con:
        con.executescript(
            f"BEGIN; {SCHEMA} PRAGMA user_version={SCHEMA_VERSION}; "
            f"PRAGMA application_id={APP_ID}; COMMIT;"
        )


def connect(path, *, write=False):
    con = sqlite3.connect(path_uri(path, "rw" if write else "ro"), uri=True,
                          isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        if con.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
            raise ResearchError("not a Research Lab database; use init with a new file")
        if con.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise ResearchError("unsupported Research Lab schema version")
        con.execute("PRAGMA foreign_keys=ON")
    except Exception:
        con.close()
        raise
    return con


def hypothesis(con, question, falsifier, *, now=None):
    return con.execute(
        "INSERT INTO hypotheses(registered,question,falsifier) VALUES(?,?,?)",
        (timestamp(now), required(question), required(falsifier)),
    ).lastrowid


def evidence(con, hypothesis_id, kind, source, note, *, now=None):
    if kind not in EVIDENCE_KINDS:
        raise ResearchError("unknown evidence type")
    return con.execute(
        "INSERT INTO evidence(hypothesis_id,recorded,kind,source,note) VALUES(?,?,?,?,?)",
        (hypothesis_id, timestamp(now), kind, required(source), required(note)),
    ).lastrowid


def forecast(con, hypothesis_id, asset, event_date, operator, threshold, p,
             baseline, baseline_source, author, observation_source, *, now=None):
    recorded = timestamp(now)
    if iso_date(event_date) <= iso_date(recorded[:10]):
        raise ResearchError("register the forecast before the target UTC date")
    if operator not in ("ge", "le"):
        raise ResearchError("operator must be ge or le")
    asset, author, threshold = required(asset), required(author), finite(threshold)
    with con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute(
            """SELECT 1 FROM forecasts WHERE hypothesis_id=? AND asset=? AND event_date=?
               AND operator=? AND threshold=? AND author=?""",
            (hypothesis_id, asset, event_date, operator, threshold, author),
        ).fetchone():
            raise ResearchError("this author already registered the event; use revise")
        return con.execute(
            """INSERT INTO forecasts(hypothesis_id,registered,asset,event_date,operator,
               threshold,probability,baseline,baseline_source,author,observation_source)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (hypothesis_id, recorded, asset, event_date, operator, threshold,
             probability(p), probability(baseline), required(baseline_source), author,
             required(observation_source)),
        ).lastrowid


def get_forecast(con, forecast_id):
    row = con.execute("SELECT * FROM forecasts WHERE id=?", (forecast_id,)).fetchone()
    if row is None:
        raise ResearchError(f"unknown forecast: {forecast_id}")
    return row


def revise(con, forecast_id, p, reason, source, *, now=None):
    recorded = timestamp(now)
    with con:
        con.execute("BEGIN IMMEDIATE")
        row = get_forecast(con, forecast_id)
        last = con.execute("SELECT max(recorded) FROM updates WHERE forecast_id=?",
                           (forecast_id,)).fetchone()[0] or row["registered"]
        if not (last < recorded and recorded[:10] < row["event_date"]):
            raise ResearchError("update must follow prior entry and precede target UTC date")
        if con.execute("SELECT 1 FROM outcomes WHERE forecast_id=?", (forecast_id,)).fetchone():
            raise ResearchError("forecast already settled")
        return con.execute(
            "INSERT INTO updates(forecast_id,recorded,probability,reason,source) VALUES(?,?,?,?,?)",
            (forecast_id, recorded, probability(p), required(reason), required(source)),
        ).lastrowid


def settle(con, forecast_id, observations, source, *, now=None):
    """Settle using an exact (asset, date) row. Missing data leaves no outcome."""
    recorded = timestamp(now)
    row = get_forecast(con, forecast_id)
    if recorded[:10] <= row["event_date"]:
        raise ResearchError("settle only after the target UTC date has ended")
    source = required(source)
    if source != row["observation_source"]:
        raise ResearchError("source does not match the preregistered observation source")
    with con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM outcomes WHERE forecast_id=?", (forecast_id,)).fetchone():
            raise ResearchError("forecast already settled")
        data = Path(observations).read_bytes()
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
        if reader.fieldnames != ["date", "asset", "close"]:
            raise ResearchError("expected CSV header date,asset,close")
        matches = []
        for actual in reader:
            if None in actual or any(v is None for v in actual.values()):
                raise ResearchError("malformed CSV row")
            if (actual["date"], actual["asset"]) == (row["event_date"], row["asset"]):
                matches.append(actual["close"])
        if not matches:
            return {"status": "pending_data", "forecast_id": forecast_id}
        if len(matches) != 1:
            raise ResearchError("duplicate observations for forecast's asset and date")
        observed = finite(matches[0])
        result = int(observed >= row["threshold"] if row["operator"] == "ge"
                     else observed <= row["threshold"])
        digest = hashlib.sha256(data).hexdigest()
        con.execute("INSERT INTO outcomes VALUES(?,?,?,?,?,?)",
                    (forecast_id, recorded, observed, result, source, digest))
        return {"status": "settled", "forecast_id": forecast_id, "outcome": result,
                "observed": observed, "source_sha256": digest}


def calibration(samples):
    """Five fixed bins plus Brier and log loss for paired binary observations."""
    bins = [{"lower": i / 5, "upper": (i + 1) / 5, "count": 0,
             "mean_probability": None, "event_rate": None} for i in range(5)]
    groups = [[] for _ in bins]
    brier, loss = [], []
    for p, outcome in samples:
        groups[min(4, math.floor(p * 5))].append((p, outcome))
        brier.append((p - outcome) ** 2)
        assigned = p if outcome else 1 - p
        loss.append(-math.log(max(1e-15, assigned)))
    for bucket, group in zip(bins, groups):
        if group:
            n = len(group)
            bucket.update(count=n, mean_probability=math.fsum(p for p, _ in group) / n,
                          event_rate=sum(y for _, y in group) / n)
    return {"count": len(brier), "brier": math.fsum(brier) / len(brier) if brier else None,
            "log_loss": math.fsum(loss) / len(loss) if loss else None, "bins": bins}


def report(con, hypothesis_id, author=None):
    if not con.execute("SELECT 1 FROM hypotheses WHERE id=?", (hypothesis_id,)).fetchone():
        raise ResearchError(f"unknown hypothesis: {hypothesis_id}")
    author = required(author) if author is not None else None
    rows = con.execute(
        """SELECT f.id, f.author, f.asset, f.event_date, f.operator, f.threshold,
           f.probability AS initial, f.baseline,
           COALESCE((SELECT u.probability FROM updates u WHERE u.forecast_id=f.id
                     ORDER BY u.recorded DESC, u.id DESC LIMIT 1), f.probability) AS latest,
           o.outcome FROM forecasts f LEFT JOIN outcomes o ON o.forecast_id=f.id
           WHERE f.hypothesis_id=? AND (? IS NULL OR f.author=?) ORDER BY f.id""",
        (hypothesis_id, author, author),
    ).fetchall()
    authors = {r["author"] for r in rows}
    if len(authors) > 1:
        raise ResearchError("multiple authors; select one with report --author")
    if author is None:
        author = next(iter(authors), None)
    done = [r for r in rows if r["outcome"] is not None]
    events = {(r["asset"], r["event_date"], r["operator"], r["threshold"]) for r in done}
    if len(events) != len(done):
        raise ResearchError("duplicate settled events in legacy research data; no scores produced")
    return {
        "hypothesis_id": hypothesis_id, "author": author,
        "scoring_unit": "distinct settled event definitions within one hypothesis and author",
        "registered": len(rows), "settled": len(done),
        "unsettled": [r["id"] for r in rows if r["outcome"] is None],
        "scored_forecasts": [r["id"] for r in done],
        **{label: calibration([(r[label], r["outcome"]) for r in done])
           for label in ("initial", "latest", "baseline")},
    }


def history(con, hypothesis_id):
    def query(sql, value):
        return [dict(r) for r in con.execute(sql, (value,))]
    rows = query("SELECT * FROM hypotheses WHERE id=?", hypothesis_id)
    if not rows:
        raise ResearchError(f"unknown hypothesis: {hypothesis_id}")
    item = rows[0]
    item["evidence"] = query("SELECT * FROM evidence WHERE hypothesis_id=? ORDER BY id",
                             hypothesis_id)
    item["forecasts"] = query("SELECT * FROM forecasts WHERE hypothesis_id=? ORDER BY id",
                              hypothesis_id)
    for row in item["forecasts"]:
        ident = row["id"]
        row["updates"] = query("SELECT * FROM updates WHERE forecast_id=? ORDER BY id", ident)
        outcomes = query("SELECT * FROM outcomes WHERE forecast_id=?", ident)
        row["outcome"] = outcomes[0] if outcomes else None
    return item


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", required=True, type=Path, help="dedicated Research Lab SQLite path")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    h = sub.add_parser("hypothesis")
    h.add_argument("question")
    h.add_argument("--falsifier", required=True)
    e = sub.add_parser("evidence")
    e.add_argument("hypothesis_id", type=int)
    e.add_argument("--kind", choices=EVIDENCE_KINDS, required=True)
    e.add_argument("--source", required=True)
    e.add_argument("--note", required=True)
    f = sub.add_parser("forecast")
    f.add_argument("hypothesis_id", type=int)
    for key in ("asset", "event-date", "baseline-source", "author", "observation-source"):
        f.add_argument("--" + key, required=True)
    for key in ("threshold", "p", "baseline"):
        f.add_argument("--" + key, type=float, required=True)
    f.add_argument("--operator", choices=("ge", "le"), required=True)
    u = sub.add_parser("revise")
    u.add_argument("forecast_id", type=int)
    u.add_argument("--p", type=float, required=True)
    u.add_argument("--reason", required=True)
    u.add_argument("--source", required=True)
    s = sub.add_parser("settle")
    s.add_argument("forecast_id", type=int)
    s.add_argument("--observations", type=Path, required=True)
    s.add_argument("--source", required=True)
    rp = sub.add_parser("report")
    rp.add_argument("hypothesis_id", type=int)
    rp.add_argument("--author")
    sub.add_parser("history").add_argument("hypothesis_id", type=int)
    args = vars(p.parse_args())
    key = args.pop("command")
    db = args.pop("db")
    try:
        if key == "init":
            init(db)
            result = {"status": "initialized"}
        else:
            operations = {fn.__name__: fn for fn in
                          (hypothesis, evidence, forecast, revise, settle, report, history)}
            with closing(connect(db, write=key not in ("history", "report"))) as con:
                result = operations[key](con, **args)
            if isinstance(result, int):
                result = {"id": result}
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except (ResearchError, sqlite3.Error, OSError, UnicodeError, csv.Error) as exc:
        p.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    main()
