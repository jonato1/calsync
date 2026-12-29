"""The unattended loop and its alerts."""

import logging

import pytest
import requests
from conftest import A, G, event

from calsync.accounts import Accounts, SetupError
from calsync.config import ConfigError
from calsync.engine import LedgerMissing, Report
from calsync.planner import Plan
from calsync.providers.base import ProviderError
from calsync.service import Monitor, Service

URL = "https://hc-ping.example/secret-uuid"


class Pings:
    def __init__(self):
        self.sent = []
        self.error = None

    def __call__(self, url, timeout):
        self.sent.append("fail" if url.endswith("/fail") else "ok")
        if self.error:
            raise self.error
        response = requests.Response()
        response.status_code = 200
        return response


@pytest.fixture
def service(caplog):
    caplog.set_level(logging.INFO)
    pings = Pings()
    outcomes = []

    def sync():
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    s = Service(sync, Monitor(URL, pings), 300)

    def go(*results):
        outcomes.extend(results)
        return [s.run_once() for _ in results]

    return go, pings


def bad(**plan):
    return Report(Plan(**plan), alerts=["i_home: returned 503"])


def test_success_pings_every_time(service):
    go, pings = service
    assert go(Report(Plan()), Report(Plan())) == [300, 300]
    assert pings.sent == ["ok", "ok"]


def test_passing_trouble_alerts_only_if_it_lasts(service):
    go, pings = service
    go(bad(), ProviderError("timeout"), Report(Plan()))
    assert pings.sent == ["ok"]
    go(bad(), bad(), bad())
    assert pings.sent == ["ok", "fail"]
    go(Report(Plan(), failed=1))
    assert pings.sent[-1] == "fail"


@pytest.mark.parametrize(
    "report",
    [
        bad(guarded={"g": 12}),
        Report(Plan(), alerts=["x"], sign_in_rejected=True),
    ],
)
def test_guard_and_rejected_sign_in_alert_at_once(service, report):
    go, pings = service
    assert go(report) == [300]
    assert pings.sent == ["fail"]


def test_problems_only_a_person_can_fix_alert_and_back_off(service):
    go, pings = service
    waits = go(SetupError("x"), ConfigError(["y"]), *[LedgerMissing("z")] * 6)
    assert waits == [300, 600, 1200, 2400, 3600, 3600, 3600, 3600]
    assert set(pings.sent) == {"fail"}
    assert go(Report(Plan()), SetupError("x")) == [300, 300]


def test_a_bug_neither_stops_the_service_nor_leaks_details(service, caplog):
    go, pings = service
    assert go(KeyError("SECRET title")) == [300]
    assert pings.sent == ["fail"]
    assert "KeyError" in caplog.text and "SECRET" not in caplog.text


def test_monitoring_trouble_is_harmless_and_keeps_the_address_private(service, caplog):
    go, pings = service
    pings.error = requests.ConnectionError(f"cannot reach {URL}")
    assert go(Report(Plan())) == [300]
    assert "could not reach the monitoring service" in caplog.text
    assert "secret-uuid" not in caplog.text
    with pytest.raises(SetupError) as e:
        Monitor("http://hc-ping.example/secret-uuid")
    assert "secret-uuid" not in str(e.value)
    Monitor(None).ping(ok=True)


def test_stopping_ends_the_loop(service):
    pings = Pings()
    calls = []
    s = Service(lambda: calls.append(1) or s.stop.set() or Report(Plan()), Monitor(URL, pings), 300)
    s.run_forever()
    assert calls == [1]


def test_engine_reports_a_rejected_sign_in(world):
    w = world("one_to_one")
    w.put(A, "a", event())
    assert not w.sync().sign_in_rejected
    w.google.auth_ok = False
    assert w.sync().sign_in_rejected
    w.google.auth_ok = True
    assert not w.sync().sign_in_rejected
    assert w.titles(G) == ["Dentist"]


def test_settings_come_from_the_environment_first(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    accounts = Accounts(tmp_path, env)
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)
    assert accounts.setting("HEALTHCHECK_URL") is None
    env.write_text(f"HEALTHCHECK_URL={URL}\n")
    env.chmod(0o600)
    assert accounts.setting("HEALTHCHECK_URL") == URL
    monkeypatch.setenv("HEALTHCHECK_URL", "https://other.example/x")
    assert accounts.setting("HEALTHCHECK_URL") == "https://other.example/x"
