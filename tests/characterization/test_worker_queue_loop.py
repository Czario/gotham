"""Characterization: both workers' queue loops and CLI flags (C13).

Recorded before the shared worker base (``interface/workers/base.py``,
D-69). Each worker's ``main`` runs over a scripted queue: a pop error, an
empty poll, undecodable messages, an unsupported form, a success, a
retryable failure, an exhausted job and (earnings) a non-retryable one. The
golden is the sequence of queue, status, sleep and reconnect calls.
"""

from __future__ import annotations

import json

import pytest

from tests.support.golden import assert_golden_json

POP_ERROR = object()


class FakeQueue:
    def __init__(self, script, log):
        self.script, self.log, self.client = list(script), log, "client-0"

    def pop(self, timeout):
        self.log.append(["pop", timeout])
        if not self.script:
            raise KeyboardInterrupt
        item = self.script.pop(0)
        if item is POP_ERROR:
            raise ConnectionError("down")
        return item

    def ack(self, raw):
        self.log.append(["ack", raw])

    def release(self, raw):
        self.log.append(["release", raw])

    def move_to(self, raw, queue, data):
        self.log.append(["move_to", raw, queue, data])

    def close(self):
        self.log.append(["close"])


def _msg(**kw):
    return json.dumps(kw)


def _setup(monkeypatch, w, script, outcomes):
    log = []
    made = []

    def make_client(url, poll_timeout):
        made.append(url)
        log.append(["make_client", url, poll_timeout, len(made)])
        return f"client-{len(made)}"

    def queue(client, name, dlq, *, max_attempts, on_dead_letter):
        log.append(["queue", client, name, dlq, max_attempts])
        q = FakeQueue(script, log)
        on_dead_letter({"load_request_id": None, "ticker": "DL"})
        return q

    def process(*a, **kw):
        payload = next(x for x in a if isinstance(x, dict))
        result = outcomes[payload["ticker"]]
        log.append(["process", payload["ticker"], sorted(kw)])
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, str):
            payload["last_error"] = result
            return False
        return result

    monkeypatch.setattr(w, "_make_client", make_client)
    monkeypatch.setattr(w, "ReliableQueue", queue)
    monkeypatch.setattr(w, "_process_payload", process)
    monkeypatch.setattr(
        w,
        "_update_load_request_status",
        lambda p, s, period_of_report=None: log.append(
            ["status", p.get("ticker"), s, period_of_report]
        ),
    )
    monkeypatch.setattr(w.time, "sleep", lambda s: log.append(["sleep", s]))
    from gotham.interface.workers import base

    # CONC-4 (D-106): jitter at its midpoint, so a first retry waits exactly
    # --retry-delay, as recorded.
    monkeypatch.setattr(base, "_jitter_source", lambda: 0.5)
    monkeypatch.setattr(w.time, "time", lambda: 1700000000.0)
    monkeypatch.setattr(w.signal, "signal", lambda *a: None)
    import gotham.infrastructure.verification.sec_html_gate as gate

    monkeypatch.setattr(gate, "log_chromium_sandbox_status", lambda *a, **k: None)
    import gotham.interface.composition as composition

    monkeypatch.setattr(composition, "install_run_records", lambda *a, **k: None)
    monkeypatch.setattr(composition, "install_company_lock", lambda *a, **k: None)
    monkeypatch.setattr(
        w,
        "record_run",
        lambda p, *, pipeline, outcome, run_id, started=None, error=None: log.append(
            ["run", pipeline, p.get("ticker"), outcome, p.get("attempts"), bool(run_id)]
        ),
    )
    return log


_COMMON = [
    "--redis-url",
    "redis://x:1/0",
    "--queue-name",
    " q ",
    "--max-attempts",
    "2",
    "--retry-delay",
    "7",
]


def test_xbrl_worker_loop(monkeypatch):
    from gotham.interface.workers import xbrl_worker as w

    class App:
        _last_period_label = "FY2024"

        def cleanup(self):
            log.append(["cleanup"])

    monkeypatch.setattr(w, "_build_app", lambda: App())
    script = [
        POP_ERROR,
        None,
        "not json",
        b'{"ticker": "BYT", "form_type": "10-Q"}',
        _msg(ticker="BAD", form_type="8-K"),
        _msg(ticker="OK", form_type="10-K", load_request_id="x"),
        _msg(ticker="RETRY", filing_type="10-q", attempts=0),
        _msg(ticker="DONE", form_type="10-K", attempts=1),
        _msg(ticker="BOOM", form_type="10-K"),
    ]
    log = _setup(
        monkeypatch,
        w,
        script,
        {
            "OK": True,
            "BYT": True,
            "RETRY": False,
            "DONE": False,
            "BOOM": RuntimeError("kaput"),
        },
    )
    with pytest.raises(KeyboardInterrupt):
        w.main([*_COMMON, "--dead-letter-queue", "dlq"])
    assert_golden_json("characterization/worker_loop_xbrl.json", log)


def test_earnings_worker_loop(monkeypatch):
    from gotham.interface.workers import earnings_worker as w

    monkeypatch.setattr(w, "build_graph", lambda: "graph")
    monkeypatch.setattr(
        w,
        "_cleanup_temporary_filing",
        lambda p: log.append(["cleanup", p.get("ticker")]),
    )
    script = [
        POP_ERROR,
        None,
        "not json",
        _msg(ticker="BAD", form_type="10-K"),
        _msg(ticker="OK", form_type="8-K", _sec_period_label="FY2024 Q1"),
        _msg(ticker="RETRY", filing_type="6-k", attempts=0),
        _msg(ticker="DONE", form_type="8-K", attempts=1),
        _msg(ticker="AUTH", form_type="8-K"),
        _msg(ticker="BOOM", form_type="8-K"),
    ]
    log = _setup(
        monkeypatch,
        w,
        script,
        {
            "OK": True,
            "RETRY": "timeout",
            "DONE": "timeout",
            "AUTH": "Error code: 401 invalid api key",
            "BOOM": RuntimeError("kaput"),
        },
    )
    with pytest.raises(KeyboardInterrupt):
        w.main([*_COMMON, "--dead-letter-queue", "dlq", "-s", "income, balance"])
    assert_golden_json("characterization/worker_loop_earnings.json", log)


@pytest.mark.parametrize("module", ["xbrl_worker", "earnings_worker"])
def test_once_and_shutdown(monkeypatch, module):
    import importlib

    w = importlib.import_module(f"gotham.interface.workers.{module}")
    if module == "xbrl_worker":
        monkeypatch.setattr(
            w, "_build_app", lambda: type("A", (), {"cleanup": lambda s: None})()
        )
    else:
        monkeypatch.setattr(w, "build_graph", lambda: "graph")
    form = "10-K" if module == "xbrl_worker" else "8-K"
    out = {}
    for case, script, outcome in [
        ("empty", [None], True),
        ("bad", ["{"], True),
        ("ok", [_msg(ticker="T", form_type=form)], True),
        ("stop", [_msg(ticker="T", form_type=form)], SystemExit(0)),
    ]:
        log = _setup(monkeypatch, w, script, {"T": outcome})
        try:
            w.main([*_COMMON, "--once"])
        except SystemExit:
            log.append(["exit"])
        out[case] = log
    assert_golden_json(f"characterization/worker_once_{module}.json", out)


@pytest.mark.parametrize("module", ["xbrl_worker", "earnings_worker"])
@pytest.mark.parametrize(
    "env",
    [
        {},
        {
            "REDIS_URL": "redis://env:1/2",
            "REDIS_QUEUE_NAME": "envq",
            "REDIS_DEAD_LETTER_QUEUE": "envdlq",
            "REDIS_MAX_ATTEMPTS": "9",
            "REDIS_RETRY_DELAY_SECONDS": "11",
        },
        {"REDIS_MAX_ATTEMPTS": "0"},
    ],
    ids=["unset", "set", "zero"],
)
def test_cli_flags(monkeypatch, module, env):
    import importlib

    for k in [
        "REDIS_URL",
        "REDIS_QUEUE_NAME",
        "REDIS_DEAD_LETTER_QUEUE",
        "REDIS_MAX_ATTEMPTS",
        "REDIS_RETRY_DELAY_SECONDS",
    ]:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    w = importlib.import_module(f"gotham.interface.workers.{module}")
    ns = vars(w._parse_args([]))
    if module == "earnings_worker" and not env.get("REDIS_URL"):
        from gotham.infrastructure.config.earnings import REDIS_URL

        assert ns["redis_url"] == REDIS_URL
        ns["redis_url"] = "<config REDIS_URL>"
    assert_golden_json(
        f"characterization/worker_flags_{module}_{'_'.join(sorted(env)) or 'unset'}_{env.get('REDIS_MAX_ATTEMPTS', '')}.json",
        ns,
    )


@pytest.mark.parametrize("module", ["xbrl_worker", "earnings_worker"])
def test_cli_help(monkeypatch, module, capsys):
    import importlib

    monkeypatch.setenv("COLUMNS", "100")
    for k in [
        "REDIS_URL",
        "REDIS_QUEUE_NAME",
        "REDIS_DEAD_LETTER_QUEUE",
        "REDIS_MAX_ATTEMPTS",
        "REDIS_RETRY_DELAY_SECONDS",
    ]:
        monkeypatch.delenv(k, raising=False)
    w = importlib.import_module(f"gotham.interface.workers.{module}")
    with pytest.raises(SystemExit):
        w._parse_args(["--help"])
    assert_golden_json(
        f"characterization/worker_help_{module}.json",
        capsys.readouterr().out.splitlines(),
    )


@pytest.mark.parametrize("module", ["xbrl_worker", "earnings_worker"])
def test_load_request_status_update(monkeypatch, module):
    import importlib

    from bson import ObjectId

    w = importlib.import_module(f"gotham.interface.workers.{module}")
    calls = []

    class Coll:
        def update_one(self, flt, upd):
            calls.append(["update", str(flt["_id"]), upd])

    class Mongo:
        def __init__(self, uri, **kw):
            calls.append(["connect", uri, kw])

        def __enter__(self):
            return self

        def __exit__(self, *a):
            calls.append(["closed"])

        def __getitem__(self, name):
            calls.append(["db", name])
            return {"stock_load_requests": Coll()}

    # F8: the worker builds its client through create_mongo_client, which
    # calls pymongo.MongoClient; patch there so the recorded call is unchanged.
    monkeypatch.setattr("pymongo.MongoClient", Mongo)
    monkeypatch.delenv("MONGODB_URI", raising=False)
    monkeypatch.delenv("DATABASE_NAME", raising=False)
    oid = str(ObjectId(b"123456789012"))
    w._update_load_request_status({}, "processing")
    w._update_load_request_status({"load_request_id": oid}, "processing")
    monkeypatch.setenv("MONGODB_URI", "mongodb://m:1/")
    monkeypatch.setenv("DATABASE_NAME", "dbx")
    w._update_load_request_status(
        {"load_request_id": oid}, "completed", period_of_report="FY24"
    )
    w._update_load_request_status({"load_request_id": "not-an-oid"}, "failed")
    assert_golden_json("characterization/worker_load_request_status.json", calls)
