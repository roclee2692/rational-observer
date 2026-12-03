"""No live market data, observer databases, scheduler, or network."""
import datetime as dt
import hashlib
import json
import math
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

import research_lab as lab

DAY_1 = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
DAY_2 = DAY_1 + dt.timedelta(days=1)
DAY_3 = DAY_1 + dt.timedelta(days=2)
DAY_4 = DAY_1 + dt.timedelta(days=3)
TARGET = DAY_3.date().isoformat()


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "lab.sqlite"
    lab.init(p)
    with closing(lab.connect(p, write=True)) as con:
        lab.hypothesis(con, "Does a fictional index reach 100?", "Close below 100", now=DAY_1)
        yield con


def register(db, p=0.7, baseline=0.5, now=DAY_1):
    return lab.forecast(db, 1, "DEMO", TARGET, "ge", 100, p, baseline,
                        "fixture prior", "human", "demo-data-v1", now=now)


def observations(tmp_path, data):
    path = tmp_path / "observations.csv"
    path.write_text("date,asset,close\n" + data, encoding="utf-8")
    return path


def test_end_to_end_history_and_same_cohort_scores(db, tmp_path):
    lab.evidence(db, 1, "ai_inference", "note:1", "Unverified explanation", now=DAY_1)
    pid = register(db)
    lab.revise(db, pid, 0.8, "New information", "note:2", now=DAY_2)
    unresolved = lab.forecast(db, 1, "ABSENT", TARGET, "le", 10, 0.25, 0.4,
                              "fixture prior", "human", "demo-data-v1", now=DAY_1)
    path = observations(tmp_path, f"{TARGET},DEMO,100\n2026-01-02,DEMO,95\n")
    assert lab.settle(db, unresolved, path, "demo-data-v1", now=DAY_4)["status"] == "pending_data"
    result = lab.settle(db, pid, path, "demo-data-v1", now=DAY_4)
    assert result["outcome"] == 1  # inclusive threshold
    assert result["source_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    scores = lab.report(db, 1)
    assert scores["registered"] == 2
    assert scores["unsettled"] == [unresolved]
    assert scores["scored_forecasts"] == [pid]
    assert scores["initial"]["brier"] == pytest.approx(0.09)
    assert scores["latest"]["brier"] == pytest.approx(0.04)
    assert scores["baseline"]["brier"] == pytest.approx(0.25)
    assert scores["initial"]["log_loss"] == pytest.approx(-math.log(0.7))
    assert scores["latest"]["bins"][4]["event_rate"] == 1
    h = lab.history(db, 1)
    assert h["evidence"][0]["kind"] == "ai_inference"
    assert h["forecasts"][0]["probability"] == 0.7
    assert h["forecasts"][0]["updates"][0]["probability"] == 0.8
    assert h["forecasts"][0]["outcome"]["source"] == "demo-data-v1"


def test_registration_update_and_settlement_cutoffs(db, tmp_path):
    for invalid in (float("nan"), float("inf"), -0.1, 1.01):
        with pytest.raises(lab.ResearchError):
            register(db, p=invalid)
    with pytest.raises(lab.ResearchError):
        register(db, now=DAY_3)
    pid = register(db)
    lab.revise(db, pid, 0.4, "news", "dated source", now=DAY_2)
    with pytest.raises(lab.ResearchError):
        lab.revise(db, pid, 0.5, "duplicate timestamp", "fixture", now=DAY_2)
    with pytest.raises(lab.ResearchError):
        lab.revise(db, pid, 0.5, "too late", "fixture", now=DAY_3)
    path = observations(tmp_path, f"{TARGET},DEMO,99\n")
    with pytest.raises(lab.ResearchError):
        lab.settle(db, pid, path, "demo-data-v1", now=DAY_3)
    with pytest.raises(lab.ResearchError, match="preregistered"):
        lab.settle(db, pid, path, "different-source", now=DAY_4)
    assert lab.settle(db, pid, path, "demo-data-v1", now=DAY_4)["outcome"] == 0
    with pytest.raises(lab.ResearchError, match="already settled"):
        lab.settle(db, pid, path, "demo-data-v1", now=DAY_4)


def test_no_nearest_date_and_duplicate_rows_are_rejected(db, tmp_path):
    pid = register(db)
    path = observations(tmp_path, "2026-01-02,DEMO,100\n2026-01-04,DEMO,104\n")
    assert lab.settle(db, pid, path, "demo-data-v1", now=DAY_4)["status"] == "pending_data"
    path = observations(tmp_path, f"{TARGET},DEMO,99\n{TARGET},DEMO,102\n")
    with pytest.raises(lab.ResearchError, match="duplicate"):
        lab.settle(db, pid, path, "demo-data-v1", now=DAY_4)
    assert lab.report(db, 1)["initial"]["brier"] is None


def test_terminal_probabilities_are_finite():
    score = lab.calibration([(0.0, 1), (1.0, 1)])
    assert score["brier"] == 0.5
    assert score["log_loss"] == pytest.approx(-math.log(1e-15) / 2)
    assert score["bins"][4]["count"] == 1


def test_does_not_overwrite_or_initialize_legacy_database(tmp_path):
    p = tmp_path / "ledger.sqlite"
    with closing(sqlite3.connect(p)) as con:
        con.execute("CREATE TABLE predictions(id INTEGER)")
    before = p.read_bytes()
    with pytest.raises(lab.ResearchError, match="not a Research Lab"):
        lab.connect(p, write=True)
    with pytest.raises(FileExistsError):
        lab.init(p)
    assert p.read_bytes() == before
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(sqlite3.Error):
        lab.connect(missing, write=True)
    assert not missing.exists()


def test_cli_smoke(tmp_path):
    path = tmp_path / "isolated lab.sqlite"
    cli = Path(lab.__file__)
    def run(*args):
        return subprocess.run([sys.executable, str(cli), "--db", str(path), *args],
                              capture_output=True, text=True, check=True)
    assert json.loads(run("init").stdout)["status"] == "initialized"
    args = ("hypothesis", "Synthetic example", "--falsifier", "Fixture veto")
    assert json.loads(run(*args).stdout)["id"] == 1
    target = dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=15)
    assert json.loads(run("forecast", "1", "--asset", "DEMO", "--event-date",
                          str(target), "--operator", "ge", "--threshold", "100",
                          "--p", "0.7", "--baseline", "0.5", "--baseline-source",
                          "fixture prior", "--observation-source", "demo-data-v1",
                          "--author", "demo").stdout)["id"] == 1
    report = json.loads(run("report", "1").stdout)
    assert (report["registered"], report["settled"], report["unsettled"]) == (1, 0, [1])


def test_duplicate_event_cannot_flip_brier_comparison(db, tmp_path):
    first = register(db, p=0.8)
    second = lab.forecast(db, 1, "DEMO", "2026-01-04", "ge", 100, 0.8, 0.5,
                          "fixture prior", "human", "demo-data-v1", now=DAY_1)
    with pytest.raises(lab.ResearchError, match="use revise"):
        register(db, p=0.95, now=DAY_2)
    path = observations(tmp_path, f"{TARGET},DEMO,100\n2026-01-04,DEMO,99\n")
    for forecast_id in (first, second):
        lab.settle(db, forecast_id, path, "demo-data-v1", now=DAY_4 + dt.timedelta(days=1))
    result = lab.report(db, 1)
    assert result["scored_forecasts"] == [first, second]
    assert result["initial"]["brier"] == pytest.approx(0.34)
    assert result["baseline"]["brier"] == pytest.approx(0.25)


def test_report_requires_one_author_for_same_event(db, tmp_path):
    first = register(db)
    second = lab.forecast(db, 1, "DEMO", TARGET, "ge", 100, 0.3, 0.5,
                          "fixture prior", "other", "demo-data-v1", now=DAY_1)
    path = observations(tmp_path, f"{TARGET},DEMO,100\n")
    for forecast_id in (first, second):
        lab.settle(db, forecast_id, path, "demo-data-v1", now=DAY_4)
    with pytest.raises(lab.ResearchError, match="--author"):
        lab.report(db, 1)
    assert lab.report(db, 1, author="human")["scored_forecasts"] == [first]
    assert lab.report(db, 1, author="other")["scored_forecasts"] == [second]


def test_older_draft_database_with_duplicates_is_preserved(db, tmp_path):
    first = register(db)
    duplicate = db.execute(
        """INSERT INTO forecasts SELECT NULL,hypothesis_id,registered,asset,event_date,
           operator,threshold,probability,baseline,baseline_source,author,observation_source
           FROM forecasts WHERE id=?""",
        (first,),
    ).lastrowid
    path = observations(tmp_path, f"{TARGET},DEMO,100\n")
    for forecast_id in (first, duplicate):
        lab.settle(db, forecast_id, path, "demo-data-v1", now=DAY_4)
    with pytest.raises(lab.ResearchError, match="duplicate settled events"):
        lab.report(db, 1)
    assert len(lab.history(db, 1)["forecasts"]) == 2
