"""Tests for ping and speedtest metrics; no network or real CLI is used."""

import importlib.util
import json
import math
import subprocess
from pathlib import Path
from types import SimpleNamespace

import icmplib
import pytest

spec = importlib.util.spec_from_file_location(
    "dns_tracer", Path(__file__).parent.parent / "dns-tracer.py"
)
assert spec is not None and spec.loader is not None
dns_tracer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dns_tracer)

BASE_CONFIG = {
    "servers": [{"name": "a", "address": "1.1.1.1"}],
    "queries": [{"name": "google.com", "type": "A"}],
}

OOKLA_RESULT = {
    "ping": {"jitter": 1.5, "latency": 12.0},
    "download": {"bandwidth": 12_500_000},  # bytes/s = 100 Mbit/s
    "upload": {"bandwidth": 1_250_000},  # 10 Mbit/s
    "packetLoss": 2.5,
}


class StopLoop(Exception):
    """Raised from a patched sleep to break out of an infinite loop."""


def gauge(exporter, key, **labels):
    metric = exporter.metrics[key]
    return (metric.labels(**labels) if labels else metric)._value.get()


@pytest.fixture
def exporter(monkeypatch):
    # Fresh registry per test so metric names can be re-registered
    from prometheus_client import CollectorRegistry

    registry = CollectorRegistry()
    original_gauge, original_counter = dns_tracer.Gauge, dns_tracer.Counter
    monkeypatch.setattr(
        dns_tracer, "Gauge", lambda *a, **k: original_gauge(*a, registry=registry, **k)
    )
    monkeypatch.setattr(
        dns_tracer, "Counter", lambda *a, **k: original_counter(*a, registry=registry, **k)
    )
    return dns_tracer.DNSTraceExporter(
        {**BASE_CONFIG, "ping_targets": [{"name": "cf", "address": "1.1.1.1"}]}
    )


def test_validate_accepts_config_without_new_sections():
    dns_tracer.validate_config(BASE_CONFIG)


@pytest.mark.parametrize(
    "extra",
    [
        {"ping_targets": [{"name": "x"}]},
        {"ping_targets": ["1.1.1.1"]},
        {"ping_targets": [{"name": 1234, "address": "1.1.1.1"}]},
        {"ping_targets": [{"name": "x", "address": 1}]},
        {
            "ping_targets": [
                {"name": "x", "address": "1.1.1.1"},
                {"name": "x", "address": "8.8.8.8"},
            ]
        },
        {"speedtest": "yes"},
        {"speedtest": {"enabled": "yes"}},
        {"speedtest": {"interval": 0}},
        {"speedtest": {"interval": True}},
    ],
)
def test_validate_rejects_bad_new_sections(extra):
    with pytest.raises(ValueError):
        dns_tracer.validate_config({**BASE_CONFIG, **extra})


def test_record_speedtest_converts_units(exporter):
    exporter.record_speedtest(OOKLA_RESULT)
    assert gauge(exporter, "speedtest_download") == 100_000_000
    assert gauge(exporter, "speedtest_upload") == 10_000_000
    assert gauge(exporter, "speedtest_ping") == pytest.approx(0.012)
    assert gauge(exporter, "speedtest_jitter") == pytest.approx(0.0015)
    assert gauge(exporter, "speedtest_packet_loss") == pytest.approx(0.025)
    assert gauge(exporter, "speedtest_last_success") > 0


@pytest.mark.parametrize("without_loss", [{}, {"packetLoss": None}])
def test_record_speedtest_missing_packet_loss_clears_old_value(exporter, without_loss):
    exporter.record_speedtest(OOKLA_RESULT)
    result = {k: v for k, v in OOKLA_RESULT.items() if k != "packetLoss"} | without_loss
    exporter.record_speedtest(result)
    assert math.isnan(gauge(exporter, "speedtest_packet_loss"))
    assert gauge(exporter, "speedtest_download") == 100_000_000


def test_record_speedtest_malformed_result_changes_no_gauge(exporter):
    exporter.record_speedtest(OOKLA_RESULT)
    broken = {**OOKLA_RESULT, "ping": {"latency": 1.0}}  # jitter missing
    broken["download"] = {"bandwidth": 1}
    with pytest.raises(KeyError):
        exporter.record_speedtest(broken)
    assert gauge(exporter, "speedtest_download") == 100_000_000


def test_run_speedtest_parses_cli_json(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout=json.dumps(OOKLA_RESULT)),
    )
    assert dns_tracer.run_speedtest() == OOKLA_RESULT


def test_speedtest_failure_is_counted_not_swallowed(exporter, monkeypatch):
    def boom():
        raise FileNotFoundError("speedtest")

    monkeypatch.setattr(dns_tracer, "run_speedtest", boom)

    def stop_loop(_seconds):
        raise StopLoop

    monkeypatch.setattr(dns_tracer.time, "sleep", stop_loop)
    with pytest.raises(StopLoop):
        exporter.speedtest_loop()
    assert gauge(exporter, "speedtest_failed_total") == 1
    assert gauge(exporter, "speedtest_download") == 0


CF_TARGET = {"name": "cf", "address": "1.1.1.1"}


def test_ping_records_seconds_and_loss(exporter, monkeypatch):
    host = SimpleNamespace(avg_rtt=20.0, jitter=2.0, packet_loss=0.2, is_alive=True)
    monkeypatch.setattr(dns_tracer, "probe_ping", lambda address: host)
    exporter.probe_ping_target(CF_TARGET)
    assert gauge(exporter, "ping_rtt", target="cf") == pytest.approx(0.02)
    assert gauge(exporter, "ping_jitter", target="cf") == pytest.approx(0.002)
    assert gauge(exporter, "ping_packet_loss", target="cf") == pytest.approx(0.2)


def test_ping_total_loss_clears_old_rtt(exporter, monkeypatch):
    alive = SimpleNamespace(avg_rtt=20.0, jitter=2.0, packet_loss=0.0, is_alive=True)
    dead = SimpleNamespace(avg_rtt=0.0, jitter=0.0, packet_loss=1.0, is_alive=False)
    monkeypatch.setattr(dns_tracer, "probe_ping", lambda address: alive)
    exporter.probe_ping_target(CF_TARGET)
    monkeypatch.setattr(dns_tracer, "probe_ping", lambda address: dead)
    exporter.probe_ping_target(CF_TARGET)
    assert gauge(exporter, "ping_packet_loss", target="cf") == 1.0
    assert math.isnan(gauge(exporter, "ping_rtt", target="cf"))
    assert math.isnan(gauge(exporter, "ping_jitter", target="cf"))


def test_ping_error_is_counted_and_clears_old_readings(exporter, monkeypatch):
    alive = SimpleNamespace(avg_rtt=20.0, jitter=2.0, packet_loss=0.0, is_alive=True)
    monkeypatch.setattr(dns_tracer, "probe_ping", lambda address: alive)
    exporter.probe_ping_target(CF_TARGET)

    def boom(address):
        raise icmplib.NameLookupError(address)

    monkeypatch.setattr(dns_tracer, "probe_ping", boom)
    exporter.probe_ping_target(CF_TARGET)
    assert gauge(exporter, "ping_failed_total", target="cf") == 1
    for key in ("ping_rtt", "ping_jitter", "ping_packet_loss"):
        assert math.isnan(gauge(exporter, key, target="cf"))


def test_speedtest_runs_are_scheduled_from_start_time(exporter, monkeypatch):
    clock = {"now": 1000.0}
    sleeps = []

    def fake_run_speedtest():
        clock["now"] += 40  # the test itself takes 40s
        return OOKLA_RESULT

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise StopLoop
        clock["now"] += seconds

    monkeypatch.setattr(dns_tracer, "run_speedtest", fake_run_speedtest)
    monkeypatch.setattr(dns_tracer.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(dns_tracer.time, "sleep", fake_sleep)
    exporter.speedtest_interval = 3600
    with pytest.raises(StopLoop):
        exporter.speedtest_loop()
    assert sleeps == [3560, 3560]
