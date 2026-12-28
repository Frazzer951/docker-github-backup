from pathlib import Path

import pytest

from github_backup import cli
from github_backup.config import AppConfig


class StopLoop(Exception):
    pass


def make_config(schedule: int, failure_delay: int) -> AppConfig:
    return AppConfig(
        token="token",
        directory=Path("unused"),
        owners=None,
        extra_orgs=frozenset(),
        concurrency=1,
        schedule_seconds=schedule,
        failure_delay_seconds=failure_delay,
    )


def collect_delays(monkeypatch, config: AppConfig, outcomes: list[int | Exception]) -> list[int]:
    remaining = iter(outcomes)
    delays: list[int] = []

    def run_backup(_config):
        outcome = next(remaining)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def sleep(seconds):
        delays.append(seconds)
        if len(delays) == len(outcomes):
            raise StopLoop

    monkeypatch.setattr(cli, "run_backup", run_backup)
    monkeypatch.setattr(cli.time, "monotonic", lambda: 0)
    monkeypatch.setattr(cli.time, "sleep", sleep)
    with pytest.raises(StopLoop):
        cli.run_loop(config)
    return delays


def test_failures_back_off_up_to_the_schedule_and_reset_on_success(monkeypatch):
    outcomes = [1, 1, RuntimeError("crash"), 1, 1, 0, 1]
    delays = collect_delays(monkeypatch, make_config(3600, 300), outcomes)
    assert delays == [300, 600, 1200, 2400, 3600, 3600, 300]


def test_failure_delay_above_schedule_is_respected(monkeypatch):
    assert collect_delays(monkeypatch, make_config(60, 300), [1, 1, 0]) == [300, 300, 60]
