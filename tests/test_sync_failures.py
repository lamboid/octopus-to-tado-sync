"""Failures must remain visible without repeating a meter submission."""

from argparse import Namespace
from unittest.mock import Mock

import pytest

import sync_octopus_tado as sync


@pytest.mark.parametrize("lag,defers", [(1, True), (2, True), (3, False)])
def test_recent_allocation_only_defers_for_a_bounded_checkpoint_lag(
    monkeypatch, lag, defers
):
    from datetime import date, timedelta

    cutoff = date(2026, 12, 12)
    client = Mock()
    client.get_eiq_meter_readings.return_value = {
        "readings": [{"date": str(cutoff - timedelta(days=lag)), "reading": 1000}]
    }
    monkeypatch.setattr(
        sync,
        "get_calibrated_cumulative_delta",
        Mock(side_effect=sync.PendingAllocation("pending")),
    )
    args = dict(
        tado=client,
        today=cutoff + timedelta(days=2),
        meter_source="calibrated-cumulative",
    )
    if defers:
        assert sync.get_meter_reading_total_consumption("k", "m", "s", **args) is None
    else:
        with pytest.raises(sync.PendingAllocation):
            sync.get_meter_reading_total_consumption("k", "m", "s", **args)
    client.set_eiq_meter_readings.assert_not_called()


@pytest.fixture
def cli_args(monkeypatch):
    args = Namespace(
        tado_email="test",
        tado_password="test",
        octopus_api_key="test",
        mprn="test",
        gas_serial_number="test",
        octopus_account_number="A-TEST",
        octopus_consumption_unit="m3",
        tado_reading_unit="kwh",
        m3_to_kwh_factor=sync.DEFAULT_M3_TO_KWH_FACTOR,
        meter_source="calibrated-cumulative",
        dry_run_meter=False,
        update_tariff=True,
    )
    monkeypatch.setattr(sync, "parse_args", lambda: args)
    monkeypatch.setattr(sync, "tado_login", Mock(return_value=object()))
    return args


@pytest.mark.parametrize("tariffs_enabled", [False, True])
@pytest.mark.parametrize("failure", [sync.MeterCalibrationError, sync.PendingAllocation])
def test_blocked_calibration_only_runs_requested_tariffs(
    monkeypatch, cli_args, tariffs_enabled, failure
):
    cli_args.update_tariff = tariffs_enabled
    monkeypatch.setattr(
        sync, "get_meter_reading_total_consumption", Mock(side_effect=failure("unstable"))
    )
    meter = Mock()
    tariff = Mock()
    monkeypatch.setattr(sync, "send_reading_to_tado_client", meter)
    monkeypatch.setattr(sync, "sync_octopus_tariffs_to_tado", tariff)
    with pytest.raises(failure, match="unstable"):
        sync.main()
    meter.assert_not_called()
    assert tariff.call_count == int(tariffs_enabled)


def test_tariff_rejection_remains_visible_after_calibration_failure(monkeypatch, cli_args):
    meter = Mock(side_effect=sync.MeterCalibrationError("unstable"))
    tariff = Mock(side_effect=ValueError("saved overlap"))
    monkeypatch.setattr(sync, "get_meter_reading_total_consumption", meter)
    monkeypatch.setattr(sync, "sync_octopus_tariffs_to_tado", tariff)
    submit = Mock()
    monkeypatch.setattr(sync, "send_reading_to_tado_client", submit)
    with pytest.raises(RuntimeError, match="Tariff sync failed: saved overlap"):
        sync.main()
    submit.assert_not_called()
    tariff.assert_called_once()


@pytest.mark.parametrize("account", ["A-TEST", None])
def test_tariff_failure_propagates_after_meter_submission(
    monkeypatch, tmp_path, account, cli_args
):
    cli_args.octopus_account_number = account
    monkeypatch.setattr(
        sync,
        "get_meter_reading_total_consumption",
        Mock(return_value=(123, "2026-10-25")),
    )
    submit = Mock()
    monkeypatch.setattr(sync, "send_reading_to_tado_client", submit)
    tariff = Mock(side_effect=RuntimeError("unit-rate HTTP 404"))
    monkeypatch.setattr(sync, "sync_octopus_tariffs_to_tado", tariff)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    with pytest.raises(
        RuntimeError, match="Tariff sync failed" if account else "account number"
    ):
        sync.main()
    submit.assert_called_once()
    if account:
        tariff.assert_called_once()
        assert "not rolled back" in summary.read_text()
    else:
        tariff.assert_not_called()


def test_rate_failure_identifies_public_tariff_not_account(monkeypatch):
    monkeypatch.setattr(
        sync,
        "fetch_paginated_results",
        Mock(side_effect=RuntimeError("Status code: 404")),
    )
    with pytest.raises(
        RuntimeError, match="product TEST-PRODUCT, tariff G-1R-TEST-PRODUCT-J"
    ):
        sync.get_octopus_standard_unit_rates(
            "private-api-key", "TEST-PRODUCT", "G-1R-TEST-PRODUCT-J"
        )


@pytest.mark.parametrize(
    "lag, result, expected, code",
    [
        (0, None, "cutoff-covered", 10),
        (1, sync.PendingAllocation("pending"), "allocation-pending", 11),
        (1, None, "no-new-register", 12),
        (1, "covered", "register-covered", 13),
    ],
)
def test_scheduled_reasons(monkeypatch, cli_args, lag, result, expected, code):
    from datetime import date, timedelta

    current = date.today() - timedelta(days=2 + lag)
    saved = [{"date": str(current), "reading": 1000}]
    monkeypatch.setattr(sync, "get_tado_meter_readings", Mock(return_value=saved))
    if result == "covered":
        result = (0, current, 1, 3, current)
    calc = Mock(return_value=result)
    if isinstance(result, Exception):
        calc.side_effect = result
    monkeypatch.setattr(sync, "get_calibrated_cumulative_delta", calc)
    meter, tariff = Mock(), Mock()
    monkeypatch.setattr(sync, "send_reading_to_tado_client", meter)
    monkeypatch.setattr(sync, "sync_octopus_tariffs_to_tado", tariff)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    assert sync.main() == expected
    meter.assert_not_called()
    tariff.assert_called_once()
    assert calc.call_count == int(bool(lag))
    monkeypatch.setattr(sync, "main", lambda: expected)
    line = run_wrapper(code)
    assert (
        "No submission." in line
        and "$" not in line
        and "Tariff sync successful" in line
    )


@pytest.mark.parametrize(
    "reason, code",
    [
        ("source-invalid", 20),
        ("source-duplicate", 21),
        ("unstable", 22),
        ("no-register", 23),
        ("allocation-group", 24),
        ("no-common-date", 25),
        ("ambiguous", 26),
        ("not-increasing", 27),
        ("interval-invalid", 28),
        ("interval-mismatch", 29),
        ("decrease", 30),
        ("no-checkpoint", 31),
        ("private-unknown", 4),
        (None, 4),
    ],
)
def test_public_block_codes(monkeypatch, reason, code, capsys):
    error = sync.MeterCalibrationError("private-detail", reason=reason)
    monkeypatch.setattr(sync, "main", Mock(side_effect=error))
    line = run_wrapper(code)
    assert "exit 1" in line and "$" not in line and "private" not in line
    assert capsys.readouterr() == ("", "")


def run_wrapper(code):
    from pathlib import Path
    from textwrap import dedent

    workflow = Path(__file__).parents[1] / ".github/workflows/schedule_sync.yml"
    body = workflow.read_text(encoding="utf8")
    wrapper = body.split("python -c '", 1)[1].split("'", 1)[0]
    with pytest.raises(SystemExit) as status:
        exec(dedent(wrapper), {})
    assert status.value.code == code
    return next(
        s.strip() for s in body.splitlines() if s.strip().startswith(f"{code})")
    )


@pytest.mark.parametrize("lag,code", [(2, 11), (3, 32)])
def test_allocation_window_status(monkeypatch, cli_args, lag, code):
    from datetime import date, timedelta

    saved = [{"date": str(date.today() - timedelta(days=lag + 2)), "reading": 1000}]
    monkeypatch.setattr(sync, "get_tado_meter_readings", Mock(return_value=saved))
    monkeypatch.setattr(
        sync,
        "get_calibrated_cumulative_delta",
        Mock(side_effect=sync.PendingAllocation("private-detail")),
    )
    meter, tariff = Mock(), Mock()
    monkeypatch.setattr(sync, "send_reading_to_tado_client", meter)
    monkeypatch.setattr(sync, "sync_octopus_tariffs_to_tado", tariff)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    line = run_wrapper(code)
    assert ("exit 1" in line) == (lag > 2)
    assert "private" not in line
    meter.assert_not_called()
    tariff.assert_called_once()
