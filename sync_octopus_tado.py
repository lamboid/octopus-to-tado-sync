import argparse
import asyncio
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlencode

import requests
from dateutil.tz import gettz
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright
from PyTado.interface import Tado
from requests.auth import HTTPBasicAuth

import check_octopus_kwh as octopus_probe

DEFAULT_M3_TO_KWH_FACTOR = 11.1868
MAX_ALLOCATION_DAYS = 5


class TadoLoginSession(requests.Session):
    """Bound requests used by PyTado's OAuth flow without retrying token POSTs."""

    def __init__(self):
        super().__init__()
        self.last_http_status = None

    def request(self, method, url, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = (10, 30)
        self.last_http_status = None
        response = super().request(method, url, **kwargs)
        self.last_http_status = response.status_code
        return response


def tado_login_failure_kind(error, http_status):
    """Classify wrapped failures without including messages, URLs or tokens."""
    pending, seen = [error], set()
    types = []
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        types.append(current)
        pending.extend(
            child
            for child in (current.__cause__, current.__context__, *current.args)
            if isinstance(child, BaseException)
        )
    if any(
        isinstance(item, (requests.Timeout, PlaywrightTimeoutError)) for item in types
    ):
        return "request or browser timeout"
    if any(isinstance(item, requests.ConnectionError) for item in types):
        return "connection failure; no HTTP response confirmed"
    if http_status == 429:
        return "HTTP 429 rate limit"
    if http_status in (400, 401, 403):
        return f"authentication response HTTP {http_status}"
    return "authorization did not complete"


def accumulation_effective_date(reading):
    """Return the consumption date represented by an accumulation interval end."""
    timestamp = reading.get("intervalEnd") or reading.get("intervalStart")
    if not timestamp:
        return None
    return parse_api_date(timestamp) - timedelta(days=1)


def reconcile_calibration_samples(samples, factor):
    """Reconcile exact adjacent settlements, without accepting overlapping spans."""
    pairs = []
    used = set()
    unresolved = []
    for index, sample in enumerate(samples):
        if index in used or abs(sample["ratio"] - factor) <= Decimal("0.01"):
            continue
        for neighbor in (index - 1, index + 1):
            if neighbor < 0 or neighbor >= len(samples) or neighbor in used:
                continue
            first, second = sorted((index, neighbor))
            left, right = samples[first], samples[second]
            if parse_api_date(right["end_date"]) - parse_api_date(
                left["end_date"]
            ) != timedelta(days=1):
                continue
            left_error = left["delta"] - factor * left["usage"]
            right_error = right["delta"] - factor * right["usage"]
            if left_error * right_error < 0 and left_error + right_error == 0:
                pairs.append((first, second))
                used.update((first, second))
                break
        else:
            unresolved.append(index)
    # A later pairing may have resolved a previously unmatched sample.
    unresolved = set(unresolved) - used
    triples = []
    for first in range(len(samples) - 2):
        group = (first, first + 1, first + 2)
        if used.intersection(group) or not unresolved.intersection(group):
            continue
        days = [parse_api_date(samples[i]["end_date"]) for i in group]
        if days[1] - days[0] != timedelta(days=1) or days[2] - days[1] != timedelta(
            days=1
        ):
            continue
        errors = [samples[i]["delta"] - factor * samples[i]["usage"] for i in group]
        # Two shifts in the same direction must settle in full on the third day.
        if errors[0] * errors[1] > 0 and sum(errors) == 0:
            triples.append(group)
    for group in triples:
        if any(set(group).intersection(other) for other in triples if other != group):
            continue
        pairs.append(group)
        used.update(group)
        unresolved.difference_update(group)

    # Longer allocations must settle exactly, have no previously settled
    # interior boundary, and be unambiguous. Do not absorb an ambiguous triple.
    longer = []
    for length in range(4, MAX_ALLOCATION_DAYS + 1):
        for first in range(len(samples) - length + 1):
            group = tuple(range(first, first + length))
            if used.intersection(group) or not unresolved.intersection(group):
                continue
            if any(set(group).intersection(triple) for triple in triples):
                continue
            days = [parse_api_date(samples[i]["end_date"]) for i in group]
            if any(b - a != timedelta(days=1) for a, b in zip(days, days[1:])):
                continue
            errors = [samples[i]["delta"] - factor * samples[i]["usage"] for i in group]
            # Require genuinely displaced endpoints. Do not extend a failed
            # shorter settlement using a tiny, within-tolerance remainder.
            if (
                abs(samples[group[0]]["ratio"] - factor) <= Decimal("0.01")
                or abs(samples[group[-1]]["ratio"] - factor) <= Decimal("0.01")
                or sum(errors) != 0
            ):
                continue
            if any(sum(errors[:i]) == 0 for i in range(1, length)):
                continue
            longer.append(group)
    for group in longer:
        if any(set(group).intersection(other) for other in longer if other != group):
            continue
        pairs.append(group)
        unresolved.difference_update(group)
    return pairs, sorted(unresolved)


class MeterCalibrationError(RuntimeError):
    """Octopus evidence does not support submitting a cumulative meter reading."""

    def __init__(self, *args, reason=None):
        super().__init__(*args)
        self.reason = reason


class PendingAllocation(MeterCalibrationError):
    """Only the last two consumption days still have unmatched allocations."""


def get_calibrated_cumulative_delta(
    api_key, mprn, checkpoint_dates, cutoff_date, calibration_days=14
):
    """Return a guarded physical-register delta from Octopus accumulation data."""
    query_start = min(
        min(checkpoint_dates) - timedelta(days=2),
        cutoff_date - timedelta(days=calibration_days + MAX_ALLOCATION_DAYS),
    )
    query_end = cutoff_date + timedelta(days=2)
    token = octopus_probe.obtain_token(api_key)
    variables = {
        "mprn": mprn,
        "start": datetime.combine(
            query_start, datetime.min.time(), tzinfo=timezone.utc
        ).isoformat(),
        "end": datetime.combine(
            query_end, datetime.min.time(), tzinfo=timezone.utc
        ).isoformat(),
    }
    interval_data = octopus_probe.graphql_request(
        octopus_probe.READINGS_QUERY, variables, token=token
    )
    accumulation_data = octopus_probe.graphql_request(
        octopus_probe.ACCUMULATION_QUERY, variables, token=token
    )
    interval_supply = interval_data.get("supplyPoint")
    accumulation_supply = accumulation_data.get("supplyPoint")
    if not isinstance(interval_supply, dict) or not isinstance(
        accumulation_supply, dict
    ):
        raise RuntimeError("Octopus returned no matching cumulative gas supply point")

    interval_readings = octopus_probe.extract_readings(interval_supply, "m3")
    accumulation_readings = octopus_probe.extract_readings(
        accumulation_supply, "accumulation"
    )
    calibration_start = cutoff_date - timedelta(days=calibration_days - 1)
    # Reject ambiguous or invalid source dates before the sample builder can
    # silently coalesce duplicates. Preserve missing-register-day handling.
    for readings in (interval_readings, accumulation_readings):
        seen = set()
        for reading in readings:
            day = accumulation_effective_date(reading)
            if (
                day is None
                or day < calibration_start - timedelta(days=MAX_ALLOCATION_DAYS)
                or day > cutoff_date
            ):
                continue
            try:
                value = Decimal(str(reading["value"]))
            except (KeyError, InvalidOperation, TypeError, ValueError):
                raise MeterCalibrationError(
                    "Invalid daily source reading", reason="source-invalid"
                ) from None
            if day in seen or not value.is_finite() or value < 0:
                raise MeterCalibrationError(
                    "Invalid or duplicate daily source reading",
                    reason="source-duplicate",
                )
            seen.add(day)
    samples = [
        sample
        for sample in octopus_probe.accumulation_delta_samples(
            interval_readings, accumulation_readings
        )
        if calibration_start - timedelta(days=MAX_ALLOCATION_DAYS - 1)
        <= parse_api_date(sample["end_date"]) - timedelta(days=1)
        <= cutoff_date
    ]
    dates = [parse_api_date(s["end_date"]) - timedelta(days=1) for s in samples]
    ratios = [s["ratio"] for s, day in zip(samples, dates) if day >= calibration_start]
    factor = octopus_probe.decimal_median(ratios)
    groups, unresolved = (
        reconcile_calibration_samples(samples, factor)
        if factor is not None and factor != 0
        else ([], [])
    )
    # Earlier samples may complete an exact group crossing the window boundary.
    # They cannot vote on the median or count toward the minimum evidence.
    groups = [g for g in groups if dates[g[-1]] >= calibration_start]
    unresolved = [i for i in unresolved if dates[i] >= calibration_start]
    independent_groups = len(ratios) - sum(
        sum(dates[i] >= calibration_start for i in group) - 1 for group in groups
    )
    reasons = []
    if len(ratios) < 3:
        reasons.append("insufficient matched days (at least 3 required)")
    if factor is None or factor == 0:
        reasons.append("missing or zero calibration factor")
    elif unresolved:
        reasons.append("inconsistent ratios (tolerance 0.01 from median)")
    if groups and independent_groups < 3:
        reasons.append(
            "insufficient independent calibration groups (at least 3 required)"
        )
    diagnostics = [
        ("Status", "; ".join(reasons) if reasons else "Passed"),
        ("Query start", query_start.isoformat()),
        ("Query end", query_end.isoformat()),
        ("Calibration consumption dates", f"{calibration_start} to {cutoff_date}"),
        ("Interval records", len(interval_readings)),
        ("Cumulative records", len(accumulation_readings)),
        ("Matched days", len(ratios)),
        ("Median ratio", str(factor)),
        ("Independent calibration groups", independent_groups),
    ]
    for group in groups:
        diagnostics.append(
            (
                "Exactly reconciled interval ends",
                " and ".join(samples[i]["end_date"] for i in group),
            )
        )
    for sample in samples:
        diagnostics.append(
            (
                sample["end_date"],
                f"ratio={sample['ratio']:.6f}; elapsed={sample['elapsed_hours']:g}h",
            )
        )
    append_github_step_summary("Octopus cumulative calibration", diagnostics)
    for label, value in diagnostics:
        print(f"Calibration {label}: {value}")
    if reasons:
        if (
            len(reasons) == 1
            and unresolved
            and independent_groups >= 3
            and all(dates[i] >= cutoff_date - timedelta(days=1) for i in unresolved)
        ):
            raise PendingAllocation(
                "Calibration not stable: inconsistent ratios on recent days"
            )
        raise MeterCalibrationError(
            "Octopus cumulative calibration was not stable across at least 3 days: "
            + "; ".join(reasons),
            reason="unstable",
        )

    by_date = {}
    duplicate_dates = set()
    for reading in accumulation_readings:
        effective_date = accumulation_effective_date(reading)
        if effective_date is not None:
            if effective_date in by_date:
                duplicate_dates.add(effective_date)
            by_date[effective_date] = reading

    available_dates = [day for day in by_date if day <= cutoff_date]
    if not available_dates:
        raise MeterCalibrationError(
            "Octopus returned no cumulative data before the cutoff",
            reason="no-register",
        )
    reading_date = max(available_dates)
    # Only the closing register of a reconciled span has fully settled.
    shifted_dates = {
        parse_api_date(samples[i]["end_date"]) - timedelta(days=1)
        for group in groups
        for i in group[:-1]
    }
    if reading_date in shifted_dates:
        raise MeterCalibrationError(
            "Latest cumulative date is inside a reconciled allocation group",
            reason="allocation-group",
        )
    shared_dates = [
        day
        for day in checkpoint_dates
        if day in by_date and day < reading_date and day not in shifted_dates
    ]
    if not shared_dates:
        raise MeterCalibrationError(
            "Tado and Octopus have no shared cumulative checkpoint before the cutoff",
            reason="no-common-date",
        )
    checkpoint_date = max(shared_dates)
    checkpoint = by_date[checkpoint_date]
    if any(checkpoint_date <= day <= reading_date for day in duplicate_dates):
        raise MeterCalibrationError(
            "Ambiguous cumulative register dates", reason="ambiguous"
        )

    latest = by_date[reading_date]
    aggregate_delta = Decimal(str(latest["value"])) - Decimal(str(checkpoint["value"]))
    if aggregate_delta <= 0:
        raise MeterCalibrationError(
            "Octopus cumulative register did not increase", reason="not-increasing"
        )
    if any(len(group) >= 3 for group in groups) or checkpoint_date < calibration_start:
        # Independently corroborate the complete proposed delta, including days
        # outside the calibration window. Old shifts cannot simply age out.
        daily_usage = {}
        for reading in interval_readings:
            day = accumulation_effective_date(reading)
            if day is not None and checkpoint_date < day <= reading_date:
                value = Decimal(str(reading["value"]))
                if day in daily_usage or not value.is_finite() or value < 0:
                    raise MeterCalibrationError(
                        "Invalid or duplicate daily interval volume",
                        reason="interval-invalid",
                    )
                daily_usage[day] = value
        if (
            len(daily_usage) != (reading_date - checkpoint_date).days
            or sum(daily_usage.values()) * factor != aggregate_delta
        ):
            raise MeterCalibrationError(
                "Daily interval volumes do not confirm the complete register delta",
                reason="interval-mismatch",
            )
    return (
        float(aggregate_delta / factor),
        reading_date,
        factor,
        len(ratios),
        checkpoint_date,
    )


def get_consumption_unit_multiplier(source_unit, target_unit, m3_to_kwh_factor):
    """Return the multiplier needed to convert Octopus usage to Tado's unit."""
    source_unit = source_unit.lower()
    target_unit = target_unit.lower()
    if source_unit == target_unit:
        return 1.0
    if source_unit == "m3" and target_unit == "kwh":
        return m3_to_kwh_factor
    if source_unit == "kwh" and target_unit == "m3":
        return 1.0 / m3_to_kwh_factor
    raise ValueError(
        f"Unsupported consumption unit conversion: {source_unit} to {target_unit}"
    )


def append_github_step_summary(title, rows):
    """Append a Markdown value table to the GitHub Actions job summary."""
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    with open(summary_path, "a", encoding="utf-8") as summary:
        summary.write(f"## {title}\n\n")
        summary.write("| Value | Result |\n|---|---|\n")
        for label, value in rows:
            safe_value = str(value).replace("|", "\\|").replace("\n", " ")
            summary.write(f"| {label} | {safe_value} |\n")
        summary.write("\n")


def call_tado_method(tado, *method_names, **kwargs):
    """Call the first available Tado client method from a list of candidates."""
    for method_name in method_names:
        method = getattr(tado, method_name, None)
        if callable(method):
            return method(**kwargs)

    raise AttributeError(
        f"None of the Tado methods exist on the client: {', '.join(method_names)}"
    )


def parse_api_date(value):
    """Parse a date or datetime value from Octopus/Tado API responses."""
    if value is None:
        return None

    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    if isinstance(value, str):
        normalized_value = value.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized_value).date()

    raise TypeError(f"Unsupported date value: {value!r}")


def format_api_date(value):
    """Format a date-like value as YYYY-MM-DD."""
    return parse_api_date(value).isoformat()


def fetch_paginated_results(url, api_key):
    """Fetch all results from a paginated Octopus endpoint."""
    results = []

    while url:
        response = requests.get(url, auth=HTTPBasicAuth(api_key, ""), timeout=30)

        if response.status_code != 200:
            raise RuntimeError(
                "Failed to retrieve data from Octopus. "
                f"Status code: {response.status_code}, Message: {response.text}"
            )

        payload = response.json()
        results.extend(payload.get("results", []))
        url = payload.get("next")

    return results


def get_octopus_account_details(api_key, account_number):
    """Retrieve Octopus account details, including active meter agreements."""
    url = f"https://api.octopus.energy/v1/accounts/{account_number}/"
    response = requests.get(url, auth=HTTPBasicAuth(api_key, ""), timeout=30)

    if response.status_code != 200:
        raise RuntimeError(
            "Failed to retrieve Octopus account details. "
            f"Status code: {response.status_code}, Message: {response.text}"
        )

    return response.json()


def derive_product_code_from_tariff_code(tariff_code):
    """Extract a product from modern or legacy Octopus fuel tariff codes."""
    parts = tariff_code.split("-")
    if len(parts) < 3 or parts[0] not in ("G", "E"):
        raise ValueError(f"Unsupported Octopus tariff code format: {tariff_code}")
    product_parts = parts[1:]
    if product_parts[0] in ("1R", "2R"):
        product_parts = product_parts[1:]
    if product_parts and len(product_parts[-1]) == 1 and product_parts[-1].isalpha():
        product_parts = product_parts[:-1]
    if not product_parts or any(not part for part in product_parts):
        raise ValueError(f"No product code in Octopus tariff: {tariff_code}")
    return "-".join(product_parts)


def get_octopus_gas_agreements(account_details, mprn, gas_serial_number):
    """Extract matching gas agreements from Octopus account details."""
    matching_agreements = []

    for property_info in account_details.get("properties", []):
        for gas_meter_point in property_info.get("gas_meter_points", []):
            meter_point_mprn = gas_meter_point.get("mprn")
            if mprn and meter_point_mprn != mprn:
                continue

            meters = gas_meter_point.get("meters", [])
            if gas_serial_number:
                serial_numbers = {
                    meter.get("serial_number") or meter.get("serialNumber")
                    for meter in meters
                }
                serial_numbers.discard(None)
                if serial_numbers and gas_serial_number not in serial_numbers:
                    continue

            matching_agreements.extend(gas_meter_point.get("agreements", []))

    return matching_agreements


def get_octopus_standard_unit_rates(api_key, product_code, tariff_code):
    """Retrieve all unit-rate periods for a gas tariff."""
    encoded_tariff_code = quote(tariff_code, safe="")
    url = (
        f"https://api.octopus.energy/v1/products/{product_code}/gas-tariffs/"
        f"{encoded_tariff_code}/standard-unit-rates/"
    )
    try:
        return fetch_paginated_results(url, api_key)
    except RuntimeError as exc:
        raise RuntimeError(
            f"Octopus gas unit-rate lookup failed for product {product_code}, "
            f"tariff {tariff_code}: {exc}"
        ) from exc


def parse_tariff_boundary(value):
    """Return a UK calendar boundary, refusing unsupported intraday prices."""
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    parsed = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(value.replace("Z", "+00:00"))
    )
    london = gettz("Europe/London")
    if london is None:
        raise RuntimeError("Europe/London timezone data is unavailable")
    local = (
        parsed.replace(tzinfo=london)
        if parsed.tzinfo is None
        else parsed.astimezone(london)
    )
    if local.time() != datetime.min.time():
        raise ValueError(
            "Intraday gas tariff changes cannot be represented as Tado daily periods"
        )
    return local.date()


def build_octopus_tariff_periods(agreement, unit_rates):
    """Convert Octopus unit-rate records into Tado-friendly tariff periods."""
    agreement_start = parse_tariff_boundary(agreement.get("valid_from")) or date.min
    agreement_end = parse_tariff_boundary(agreement.get("valid_to"))

    raw_periods = []
    for rate in unit_rates:
        tariff_pence = rate.get("value_inc_vat")
        rate_start = parse_tariff_boundary(rate.get("valid_from"))
        rate_end = parse_tariff_boundary(rate.get("valid_to"))

        if tariff_pence is None or rate_start is None:
            continue

        start_date = max(agreement_start, rate_start)
        ends = [end for end in (agreement_end, rate_end) if end is not None]
        end_exclusive = min(ends) if ends else None
        if end_exclusive is not None and start_date >= end_exclusive:
            continue

        raw_periods.append(
            {
                "start_date": start_date,
                "tariff_pence_per_kwh": tariff_pence,
                "unit": "kWh",
                "end_date": (
                    end_exclusive - timedelta(days=1) if end_exclusive else None
                ),
            }
        )

    raw_periods.sort(key=lambda period: period["start_date"])

    distinct_periods = []
    for period in raw_periods:
        if (
            distinct_periods
            and distinct_periods[-1]["start_date"] == period["start_date"]
        ):
            if distinct_periods[-1] != period:
                raise RuntimeError("Ambiguous Octopus gas rates share a start date")
            continue
        distinct_periods.append(period)
    merged_periods = []
    for index, period in enumerate(distinct_periods):
        if index + 1 < len(distinct_periods):
            next_end = distinct_periods[index + 1]["start_date"] - timedelta(days=1)
            period["end_date"] = (
                min(period["end_date"], next_end) if period["end_date"] else next_end
            )
        if (
            merged_periods
            and merged_periods[-1]["end_date"] is not None
            and merged_periods[-1]["end_date"] + timedelta(days=1)
            == period["start_date"]
            and merged_periods[-1]["tariff_pence_per_kwh"]
            == period["tariff_pence_per_kwh"]
        ):
            merged_periods[-1]["end_date"] = period["end_date"]
        else:
            merged_periods.append(period)
    return merged_periods


def get_tado_tariff_history(tado):
    """Read tariff history once, refusing blind tariff backfills."""
    try:
        tariff_data = call_tado_method(tado, "get_eiq_tariffs", "getEIQTariffs")

        if isinstance(tariff_data, dict):
            if tariff_data.get("code") or "tariffs" not in tariff_data:
                raise RuntimeError("Tado did not return tariff history")
            tariffs = tariff_data["tariffs"]
        elif isinstance(tariff_data, list):
            tariffs = tariff_data
        else:
            raise RuntimeError("Unexpected Tado tariff history response")
        if not isinstance(tariffs, list):
            raise RuntimeError("Unexpected Tado tariff history entries")
        return tariffs
    except Exception as e:
        raise RuntimeError(
            "Could not retrieve Tado tariff history; refusing blind tariff backfill"
        ) from e


def get_tado_last_tariff_checkpoint(tado, tariffs=None):
    """Return the most recent tariff start date stored in Tado, if any."""
    try:
        if tariffs is None:
            tariffs = get_tado_tariff_history(tado)

        latest_start_date = None
        for tariff in tariffs:
            start_value = (
                tariff.get("startDate")
                or tariff.get("start_date")
                or tariff.get("date")
                or tariff.get("fromDate")
                or tariff.get("from_date")
            )

            if not start_value:
                continue

            start_date = parse_api_date(start_value)
            if latest_start_date is None or start_date > latest_start_date:
                latest_start_date = start_date

        if latest_start_date is not None:
            print(f"Last Tado tariff starts on: {latest_start_date.isoformat()}")

        return latest_start_date
    except Exception as e:
        raise RuntimeError(
            "Could not retrieve Tado tariff history; refusing blind tariff backfill"
        ) from e


def discover_octopus_tariff_periods(
    api_key, account_number, mprn, gas_serial_number, since_date=None
):
    """Discover Octopus gas tariff periods that should be sent to Tado."""
    account_details = get_octopus_account_details(api_key, account_number)
    agreements = get_octopus_gas_agreements(account_details, mprn, gas_serial_number)

    if not agreements:
        raise RuntimeError(
            "No matching gas agreements found in Octopus account details for the "
            "provided MPRN / gas serial number."
        )

    periods_to_sync = []
    sorted_agreements = sorted(
        agreements,
        key=lambda agreement: parse_api_date(agreement.get("valid_from")) or date.min,
    )

    for agreement in sorted_agreements:
        agreement_end = parse_tariff_boundary(agreement.get("valid_to"))
        if (
            since_date is not None
            and agreement_end is not None
            and agreement_end <= since_date
        ):
            continue
        tariff_code = agreement.get("tariff_code") or agreement.get("tariffCode")
        if not tariff_code:
            continue

        product_code = agreement.get(
            "product_code"
        ) or derive_product_code_from_tariff_code(tariff_code)
        unit_rates = get_octopus_standard_unit_rates(api_key, product_code, tariff_code)
        agreement_periods = build_octopus_tariff_periods(agreement, unit_rates)

        for period in agreement_periods:
            if since_date is not None and period["start_date"] <= since_date:
                continue
            periods_to_sync.append(period)

    periods_to_sync.sort(key=lambda period: period["start_date"])
    for previous, current in zip(periods_to_sync, periods_to_sync[1:]):
        if (
            previous["end_date"] is None
            or previous["end_date"] >= current["start_date"]
        ):
            raise RuntimeError(
                "Overlapping Octopus gas tariff periods; refusing submission"
            )
    return periods_to_sync


def sync_octopus_tariffs_to_tado(
    tado, api_key, account_number, mprn, gas_serial_number
):
    """Sync missing Octopus gas tariff periods into Tado Energy IQ."""
    saved_tariffs = get_tado_tariff_history(tado)
    last_tado_tariff_start = get_tado_last_tariff_checkpoint(tado, saved_tariffs)
    tariff_periods = discover_octopus_tariff_periods(
        api_key,
        account_number,
        mprn,
        gas_serial_number,
        since_date=last_tado_tariff_start,
    )

    if not tariff_periods:
        print("No Octopus tariff changes need to be synced to Tado")
        return []

    # A start-date checkpoint does not imply the preceding saved period ended.
    # Validate the whole batch before the first POST; repairs stay explicit.
    for record in saved_tariffs:
        start = parse_api_date(record.get("startDate"))
        end = parse_api_date(record.get("endDate"))
        if start is None or (end is not None and end < start):
            raise RuntimeError("Invalid saved Tado tariff dates; audit required")
        for period in tariff_periods:
            if start <= (period["end_date"] or date.max) and (
                end is None or end >= period["start_date"]
            ):
                append_github_step_summary(
                    "Tado tariff preflight",
                    [
                        (
                            "Status",
                            "Saved tariff overlaps source; no tariffs submitted",
                        ),
                        ("Saved start", start),
                        ("Saved end", end or "open-ended"),
                        ("Proposed start", period["start_date"]),
                    ],
                )
                raise RuntimeError(
                    f"Saved Tado tariff {start} to {end or 'open-ended'} "
                    f"overlaps proposed {period['start_date']}; "
                    "explicit boundary repair required before tariff submission"
                )

    synced_periods = []
    for period in tariff_periods:
        payload = {
            "from_date": format_api_date(period["start_date"]),
            "tariff": period["tariff_pence_per_kwh"] / 100,
            "unit": period["unit"],
        }

        if period["end_date"] is not None:
            payload["to_date"] = format_api_date(period["end_date"])
            payload["is_period"] = True
        else:
            payload["is_period"] = False

        result = call_tado_method(tado, "set_eiq_tariff", "setEIQTariff", **payload)
        if not isinstance(result, dict) or result.get("code") or not result.get("id"):
            code = (
                result.get("code", "unconfirmed_response")
                if isinstance(result, dict)
                else "unconfirmed_response"
            )
            append_github_step_summary(
                "Tado tariff submission",
                [
                    ("Status", "Rejected or unconfirmed; stopped"),
                    ("Accepted before stop", len(synced_periods)),
                    ("Failed start date", payload["from_date"]),
                ],
            )
            raise RuntimeError(
                f"Tado tariff submission failed on {payload['from_date']}: {code}"
            )
        print(f"Synced tariff period to Tado: {payload} -> {result}")
        synced_periods.append(payload)

    return synced_periods


def get_tado_meter_readings(tado):
    """Return valid Tado meter readings, newest first."""
    try:
        eiq_data = call_tado_method(
            tado, "get_eiq_meter_readings", "getEIQMeterReadings"
        )
        if not isinstance(eiq_data, dict):
            return []

        readings = []
        for reading in eiq_data.get("readings", []):
            if reading.get("reading") is None or reading.get("date") is None:
                continue
            readings.append(reading)

        return sorted(
            readings, key=lambda reading: parse_api_date(reading["date"]), reverse=True
        )
    except Exception as e:
        print(f"Could not retrieve Tado meter readings: {e}")
        return []


def get_tado_last_meter_reading(tado):
    """
    Retrieves the last meter reading that was sent to Tado.

    Returns: A tuple of (reading_value, datetime_of_reading) or (None, None) if no reading exists.
    """
    readings = get_tado_meter_readings(tado)
    if readings:
        latest_reading = readings[0]
        reading_value = latest_reading["reading"]
        reading_date = latest_reading["date"]
        print(f"Last Tado meter reading: {reading_value} (date: {reading_date})")
        return reading_value, reading_date

    return None, None


def get_consumption_since_date(
    api_key,
    mprn,
    gas_serial_number,
    since_datetime,
    until_datetime=None,
    include_interval_count=False,
):
    """
    Retrieves gas consumption from Octopus Energy API since a specific date.

    Args:
        api_key: Octopus API key
        mprn: Meter Point Reference Number
        gas_serial_number: Gas meter serial number
        since_datetime: datetime object or ISO string - only get consumption after this date
        until_datetime: optional exclusive end date
        include_interval_count: also return the number of source intervals

    Returns:
        Total consumption, optionally with the source interval count
    """
    query = {"period_from": format_api_date(since_datetime), "order_by": "period"}
    if until_datetime is not None:
        query["period_to"] = format_api_date(until_datetime)
    url = (
        f"https://api.octopus.energy/v1/gas-meter-points/{mprn}/meters/"
        f"{gas_serial_number}/consumption/?{urlencode(query)}"
    )
    consumption_delta = 0.0
    interval_count = 0

    while url:
        response = requests.get(url, auth=HTTPBasicAuth(api_key, ""))

        if response.status_code == 200:
            meter_readings = response.json()
            intervals = meter_readings.get("results", [])
            consumption_delta += sum(interval["consumption"] for interval in intervals)
            interval_count += len(intervals)
            url = meter_readings.get("next", "")
        else:
            raise RuntimeError(
                "Failed to retrieve Octopus consumption delta. "
                f"MPRN: {mprn}, Gas serial number: {gas_serial_number}, "
                f"Status code: {response.status_code}, Message: {response.text}"
            )

    if include_interval_count:
        return consumption_delta, interval_count
    return consumption_delta


def get_tado_meter_checkpoint(readings):
    """Choose a checkpoint, rewinding a flat latest streak when possible."""
    if not readings:
        return None

    latest_value = float(readings[0]["reading"])
    for reading in readings[1:]:
        if float(reading["reading"]) != latest_value:
            return reading

    return readings[0]


def get_meter_reading_total_consumption(
    api_key,
    mprn,
    gas_serial_number,
    tado=None,
    today=None,
    data_delay_days=2,
    include_reading_date=False,
    consumption_multiplier=1.0,
    source_unit="source units",
    target_unit="target units",
    meter_source="consumption-delta",
    allow_stale_preview=False,
    on_skip=None,
):
    """
    Retrieves total gas consumption and calculates the delta since last Tado reading.

    Strategy:
    1. Only query up to a delayed cutoff, so late Octopus data has time to arrive
    2. If Tado has a previous reading, add consumption since its checkpoint
    3. Rewind a flat latest streak to recover data skipped by older versions
    4. If no previous reading exists, use the last 3 years from Octopus

    This approach works around the API history limit by only syncing the delta,
    allowing cumulative values to grow indefinitely in Tado without needing local cache.
    """
    today = today or date.today()
    cutoff_date = today - timedelta(days=data_delay_days)

    if tado is not None:
        readings = get_tado_meter_readings(tado)
        if readings:
            latest_tado_date = parse_api_date(readings[0]["date"])
            if cutoff_date <= latest_tado_date and not allow_stale_preview:
                print(
                    "No complete new Octopus period is available: "
                    f"cutoff {cutoff_date} is not after latest Tado reading "
                    f"{latest_tado_date}. Skipping meter update."
                )
                append_github_step_summary(
                    "Meter sync",
                    [
                        ("Status", "Skipped - waiting for a complete new period"),
                        (
                            "Latest Tado reading",
                            f'{readings[0]["reading"]} {target_unit} on {latest_tado_date}',
                        ),
                        ("Octopus cutoff", cutoff_date),
                        ("Octopus API queried", "No"),
                    ],
                )
                if on_skip is not None:
                    on_skip("cutoff-covered")
                return None

            checkpoint = get_tado_meter_checkpoint(readings)
            checkpoint_value = float(checkpoint["reading"])
            checkpoint_date = parse_api_date(checkpoint["date"])
            if checkpoint is not readings[0]:
                print(
                    "Detected a flat Tado reading streak; rewinding checkpoint to "
                    f"{checkpoint_value} on {checkpoint_date} to recover delayed data."
                )
            print(f"Using delta sync: checkpoint Tado reading was {checkpoint_value}")

            if meter_source == "calibrated-cumulative":
                try:
                    cumulative_update = get_calibrated_cumulative_delta(
                        api_key,
                        mprn,
                        [parse_api_date(reading["date"]) for reading in readings],
                        cutoff_date,
                    )
                except PendingAllocation:
                    if cutoff_date - latest_tado_date > timedelta(days=2):
                        raise
                    message = "Meter deferred: waiting for recent Octopus allocations to settle"
                    print(message)
                    append_github_step_summary(
                        "Meter sync",
                        [
                            ("Status", message),
                            ("Latest saved date", latest_tado_date),
                            ("Octopus cutoff", cutoff_date),
                        ],
                    )
                    if on_skip is not None:
                        on_skip("allocation-pending")
                    return None
                if cumulative_update is None:
                    print(
                        "No newer calibrated Octopus cumulative reading is available. "
                        "Skipping meter update."
                    )
                    if on_skip is not None:
                        on_skip("no-new-register")
                    return None
                (
                    raw_consumption_delta,
                    reading_date,
                    factor,
                    matched_days,
                    checkpoint_date,
                ) = cumulative_update
                checkpoint = next(
                    reading
                    for reading in readings
                    if parse_api_date(reading["date"]) == checkpoint_date
                )
                checkpoint_value = float(checkpoint["reading"])
                print(
                    "Using shared Tado/Octopus cumulative checkpoint: "
                    f"{checkpoint_value} on {checkpoint_date}"
                )
                stale_preview = reading_date <= latest_tado_date
                if stale_preview and not allow_stale_preview:
                    print(
                        "The newest calibrated Octopus cumulative reading is not "
                        "newer than Tado. Skipping meter update."
                    )
                    if on_skip is not None:
                        on_skip("register-covered")
                    return None
                if stale_preview:
                    print(
                        "Dry-run historical preview: the proposed reading date is "
                        "not newer than Tado and must not be submitted."
                    )
                consumption_delta = raw_consumption_delta * consumption_multiplier
                total_consumption = checkpoint_value + consumption_delta
                if not stale_preview and total_consumption < float(
                    readings[0]["reading"]
                ):
                    raise MeterCalibrationError(
                        "Proposed cumulative reading would decrease", reason="decrease"
                    )
                print(
                    "Using calibrated Octopus cumulative register delta: "
                    f"{raw_consumption_delta} {source_unit}"
                )
                append_github_step_summary(
                    "Meter sync calculation",
                    [
                        (
                            "Status",
                            (
                                "Dry-run historical preview - must not submit"
                                if stale_preview
                                else "Ready to submit from calibrated cumulative data"
                            ),
                        ),
                        (
                            "Tado checkpoint",
                            f"{checkpoint_value:.3f} {target_unit} on {checkpoint_date}",
                        ),
                        ("Matched calibration days", matched_days),
                        ("Observed aggregate factor", factor),
                        (
                            "Corrected cumulative delta",
                            f"{raw_consumption_delta:.3f} {source_unit}",
                        ),
                        ("Conversion multiplier", f"{consumption_multiplier:.6f}"),
                        (
                            "Proposed Tado reading",
                            f"{total_consumption:.3f} {target_unit} on {reading_date}",
                        ),
                    ],
                )
                if include_reading_date:
                    return total_consumption, reading_date
                return total_consumption

            consumption_delta, interval_count = get_consumption_since_date(
                api_key,
                mprn,
                gas_serial_number,
                checkpoint_date,
                cutoff_date,
                include_interval_count=True,
            )
            if interval_count == 0:
                print("Octopus returned no complete intervals. Skipping meter update.")
                append_github_step_summary(
                    "Meter sync",
                    [
                        ("Status", "Skipped - Octopus returned no intervals"),
                        (
                            "Tado checkpoint",
                            f"{checkpoint_value} {target_unit} on {checkpoint_date}",
                        ),
                        ("Octopus period", f"{checkpoint_date} to {cutoff_date}"),
                        ("Octopus intervals", 0),
                    ],
                )
                return None

            raw_consumption_delta = consumption_delta
            consumption_delta *= consumption_multiplier
            if consumption_multiplier != 1.0:
                print(
                    f"Converted consumption delta: {raw_consumption_delta} -> "
                    f"{consumption_delta}"
                )
            total_consumption = checkpoint_value + consumption_delta
            print(f"Consumption delta since last reading: {consumption_delta}")
            print(f"New total consumption: {total_consumption}")

            append_github_step_summary(
                "Meter sync calculation",
                [
                    ("Status", "Ready to submit"),
                    (
                        "Tado checkpoint",
                        f"{checkpoint_value:.3f} {target_unit} on {checkpoint_date}",
                    ),
                    ("Octopus period", f"{checkpoint_date} to {cutoff_date}"),
                    ("Octopus intervals", interval_count),
                    (
                        "Raw Octopus usage",
                        f"{raw_consumption_delta:.3f} {source_unit}",
                    ),
                    ("Conversion multiplier", f"{consumption_multiplier:.6f}"),
                    ("Converted usage", f"{consumption_delta:.3f} {target_unit}"),
                    (
                        "Proposed Tado reading",
                        f"{total_consumption:.3f} {target_unit} on {cutoff_date}",
                    ),
                ],
            )
            if include_reading_date:
                return total_consumption, cutoff_date
            return total_consumption

    if meter_source == "calibrated-cumulative":
        print(
            "No previous Tado reading is available to anchor the calibrated "
            "cumulative series. Skipping meter update."
        )
        append_github_step_summary(
            "Meter sync",
            [
                ("Status", "Skipped - no Tado checkpoint for cumulative sync"),
                ("Octopus API queried", "No"),
            ],
        )
        raise MeterCalibrationError(
            "No Tado checkpoint available for cumulative sync", reason="no-checkpoint"
        )

    print(
        "No previous Tado reading found, falling back to last 3 years of Octopus data"
    )
    period_from = cutoff_date - timedelta(days=1095)
    query = {
        "period_from": period_from.isoformat(),
        "period_to": cutoff_date.isoformat(),
        "order_by": "period",
    }
    url = (
        f"https://api.octopus.energy/v1/gas-meter-points/{mprn}/meters/"
        f"{gas_serial_number}/consumption/?{urlencode(query)}"
    )

    total_consumption = 0.0
    interval_count = 0

    while url:
        response = requests.get(url, auth=HTTPBasicAuth(api_key, ""))

        if response.status_code == 200:
            meter_readings = response.json()
            intervals = meter_readings.get("results", [])
            total_consumption += sum(interval["consumption"] for interval in intervals)
            interval_count += len(intervals)
            url = meter_readings.get("next", "")
        else:
            raise RuntimeError(
                "Failed to retrieve Octopus consumption data. "
                f"MPRN: {mprn}, Gas serial number: {gas_serial_number}, "
                f"Status code: {response.status_code}, Message: {response.text}"
            )

    if interval_count == 0:
        print("Octopus returned no complete intervals. Skipping meter update.")
        append_github_step_summary(
            "Meter sync",
            [
                ("Status", "Skipped - Octopus returned no intervals"),
                ("Octopus period", f"{period_from} to {cutoff_date}"),
                ("Octopus intervals", 0),
            ],
        )
        return None

    total_consumption *= consumption_multiplier
    print(
        "Total consumption (fallback - all available Octopus data): "
        f"{total_consumption}"
    )
    append_github_step_summary(
        "Meter sync calculation",
        [
            ("Status", "Ready to submit using fallback baseline"),
            ("Octopus period", f"{period_from} to {cutoff_date}"),
            ("Octopus intervals", interval_count),
            ("Conversion multiplier", f"{consumption_multiplier:.6f}"),
            (
                "Proposed Tado reading",
                f"{total_consumption:.3f} {target_unit} on {cutoff_date}",
            ),
        ],
    )
    if include_reading_date:
        return total_consumption, cutoff_date
    return total_consumption


async def browser_login(url, username, password):

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True
        )  # Set to True if you don't want a browser window
        context = await browser.new_context()
        page = await context.new_page()

        await page.goto(url)

        # Click the "Submit" button before login
        await page.wait_for_selector('text="Submit"', timeout=5000)
        await page.click('text="Submit"')

        # Wait for the login form to appear
        await page.wait_for_selector('input[name="loginId"]')

        # Replace with actual selectors for your site
        await page.fill('input[id="loginId"]', username)
        await page.fill('input[name="password"]', password)

        await page.click('button.c-btn--primary:has-text("Sign in")')

        # Optionally take a screenshot
        await page.screenshot(path="screenshot.png")

        await page.wait_for_selector(
            ".text-center.message-screen.b-bubble-screen__spaced", timeout=10000
        )

        # Take a screenshot (optional)
        await page.screenshot(path="after-message.png")
        await browser.close()


def tado_login(username, password, session=None):
    session = session if session is not None else TadoLoginSession()
    phase = "client initialization"
    try:
        print(f"Tado login phase: {phase}")
        tado = Tado(token_file_path="/tmp/tado_refresh_token", http_session=session)
        status = tado.device_activation_status()
        if status == "PENDING":
            phase = "browser authorization"
            print(f"Tado login phase: {phase}")
            url = tado.device_verification_url()
            asyncio.run(browser_login(url, username, password))
            phase = "device token activation"
            print(f"Tado login phase: {phase}")
            tado.device_activation()
            status = tado.device_activation_status()
        if status != "COMPLETED":
            raise RuntimeError("Tado activation incomplete")
        print("Login successful")
        return tado
    except Exception as error:
        kind = tado_login_failure_kind(error, session.last_http_status)
        session.close()
        append_github_step_summary(
            "Tado login",
            [("Status", "Failed before sync"), ("Phase", phase), ("Failure", kind)],
        )
        # Requests exceptions may contain device codes in the URL. Suppress
        # the original exception chain rather than leaking it into job logs.
        raise RuntimeError(f"Tado login failed during {phase}: {kind}") from None


def send_reading_to_tado(username, password, reading, reading_date=None):
    """
    Sends the total consumption reading to Tado using its Energy IQ feature.
    """

    tado = tado_login(username=username, password=password)

    payload = {"reading": int(reading + 0.5)}
    if reading_date is not None:
        payload["date"] = format_api_date(reading_date)

    result = call_tado_method(
        tado,
        "set_eiq_meter_readings",
        "setEIQMeterReadings",
        **payload,
    )
    print(result)


def send_reading_to_tado_client(tado, reading, reading_date=None):
    """Send the total consumption reading to an authenticated Tado client."""
    payload = {"reading": int(reading + 0.5)}
    if reading_date is not None:
        payload["date"] = format_api_date(reading_date)

    call_tado_method(
        tado,
        "set_eiq_meter_readings",
        "setEIQMeterReadings",
        **payload,
    )
    # Never retry the write. Confirm the new date and exact rounded value by
    # reading back from Tado, so an HTTP response alone cannot count as success.
    if reading_date is not None:
        saved = get_tado_meter_readings(tado)
        if not any(
            parse_api_date(item["date"]) == parse_api_date(reading_date)
            and Decimal(str(item["reading"])) == Decimal(payload["reading"])
            for item in saved
        ):
            raise RuntimeError("Tado meter submission could not be verified")
    print("Tado meter submission confirmed")
    append_github_step_summary(
        "Tado submission",
        [
            ("Status", "Submitted"),
            ("Reading", payload["reading"]),
            ("Reading date", payload.get("date", "today")),
        ],
    )


def parse_args():
    """
    Parses command-line arguments for Tado and Octopus API credentials and meter details.
    """
    parser = argparse.ArgumentParser(
        description="Tado and Octopus API Interaction Script"
    )

    # Tado API arguments
    parser.add_argument("--tado-email", required=True, help="Tado account email")
    parser.add_argument("--tado-password", required=True, help="Tado account password")

    # Octopus API arguments
    parser.add_argument(
        "--mprn",
        required=True,
        help="MPRN (Meter Point Reference Number) for the gas meter",
    )
    parser.add_argument(
        "--gas-serial-number", required=True, help="Gas meter serial number"
    )
    parser.add_argument("--octopus-api-key", required=True, help="Octopus API key")
    parser.add_argument(
        "--octopus-account-number",
        default=os.getenv("OCTOPUS_ACCOUNT_NUMBER"),
        help=(
            "Octopus account number. Required when --update-tariff is enabled; "
            "can also be supplied via OCTOPUS_ACCOUNT_NUMBER."
        ),
    )
    parser.add_argument(
        "--update-tariff",
        action="store_true",
        help="Also sync Octopus gas tariff periods to Tado Energy IQ.",
    )
    parser.add_argument(
        "--octopus-consumption-unit",
        choices=("m3", "kwh"),
        default=os.getenv("OCTOPUS_CONSUMPTION_UNIT", "m3").lower(),
        help="Unit returned by the Octopus gas consumption API (default: m3).",
    )
    parser.add_argument(
        "--tado-reading-unit",
        choices=("m3", "kwh"),
        default=os.getenv("TADO_READING_UNIT", "kwh").lower(),
        help="Meter-reading unit configured in Tado Energy IQ (default: kwh).",
    )
    parser.add_argument(
        "--meter-source",
        choices=("consumption-delta", "calibrated-cumulative"),
        default=os.getenv("METER_SOURCE", "consumption-delta").lower(),
        help=(
            "Use REST interval deltas or guarded GraphQL cumulative-register deltas "
            "(default: consumption-delta)."
        ),
    )
    parser.add_argument(
        "--dry-run-meter",
        action="store_true",
        help="Calculate and report the meter update without submitting it to Tado.",
    )
    parser.add_argument(
        "--m3-to-kwh-factor",
        type=float,
        default=float(os.getenv("M3_TO_KWH_FACTOR", str(DEFAULT_M3_TO_KWH_FACTOR))),
        help=(
            "Conversion factor when Octopus returns m3 and Tado expects kWh "
            f"(default: {DEFAULT_M3_TO_KWH_FACTOR})."
        ),
    )

    return parser.parse_args()


def sync_meter(tado, args):
    consumption_multiplier = get_consumption_unit_multiplier(
        args.octopus_consumption_unit,
        args.tado_reading_unit,
        args.m3_to_kwh_factor,
    )
    skip_reasons = []
    meter_update = get_meter_reading_total_consumption(
        args.octopus_api_key,
        args.mprn,
        args.gas_serial_number,
        tado=tado,
        include_reading_date=True,
        consumption_multiplier=consumption_multiplier,
        source_unit=args.octopus_consumption_unit,
        target_unit=args.tado_reading_unit,
        meter_source=args.meter_source,
        allow_stale_preview=args.dry_run_meter,
        on_skip=skip_reasons.append,
    )

    if meter_update is not None:
        consumption, reading_date = meter_update
        if args.dry_run_meter:
            print(
                "Meter dry run: calculated reading was not submitted to Tado: "
                f"{consumption:.3f} {args.tado_reading_unit} on {reading_date}"
            )
            append_github_step_summary(
                "Tado submission",
                [
                    ("Status", "Dry run - not submitted"),
                    (
                        "Calculated reading",
                        f"{consumption:.3f} {args.tado_reading_unit}",
                    ),
                    ("Reading date", reading_date),
                ],
            )
            return "dry-run"
        else:
            send_reading_to_tado_client(tado, consumption, reading_date)
            return "submitted"
    return skip_reasons[0] if skip_reasons else "no-new-reading"


def sync_requested_tariff(tado, args):
    if not args.update_tariff:
        return
    if not args.octopus_account_number:
        raise RuntimeError(
            "--update-tariff was enabled but no Octopus account number was "
            "provided. Set OCTOPUS_ACCOUNT_NUMBER or use "
            "--octopus-account-number."
        )
    try:
        sync_octopus_tariffs_to_tado(
            tado,
            args.octopus_api_key,
            args.octopus_account_number,
            args.mprn,
            args.gas_serial_number,
        )
    except Exception as e:
        append_github_step_summary(
            "Tado tariff sync",
            [
                (
                    "Status",
                    "Failed; any earlier meter submission is not rolled back",
                )
            ],
        )
        raise RuntimeError(f"Tariff sync failed: {e}") from e


def main():
    args = parse_args()
    tado = tado_login(args.tado_email, args.tado_password)
    try:
        meter_status = sync_meter(tado, args)
    except MeterCalibrationError as error:
        append_github_step_summary(
            "Meter sync", [("Status", "Blocked by calibration"), ("Reason", str(error))]
        )
        sync_requested_tariff(tado, args)
        raise
    sync_requested_tariff(tado, args)
    return meter_status


if __name__ == "__main__":
    main()
