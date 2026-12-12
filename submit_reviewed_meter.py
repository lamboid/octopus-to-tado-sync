"""One approved meter update, gated by fresh calculation and exact read-back."""
import io
import os
from contextlib import redirect_stdout
from decimal import Decimal

import audit_tariffs as audit
import sync_octopus_tado as sync

BEFORE = "92070d76e2a1001091b3b48d423076d4b9cf440e548628f9852fc18e95f1c9d0"
APPROVED = "79c2157fb48206c3a88c28ba740195aa039eec20c9f541a64d89f97c4de86fc5"


def snapshot(client):
    return [[str(sync.parse_api_date(row["date"])), row["reading"]]
            for row in sync.get_tado_meter_readings(client)]


def update(client):
    before = snapshot(client)
    if audit.fingerprint(before) != BEFORE:
        raise ValueError("Checkpoint changed")
    candidate = sync.get_meter_reading_total_consumption(
        os.environ["OCTOPUS_API_KEY"], os.environ["OCTOPUS_MPRN"],
        os.environ["OCTOPUS_GAS_SERIAL"], tado=client, include_reading_date=True,
        consumption_multiplier=sync.DEFAULT_M3_TO_KWH_FACTOR,
        source_unit="m3", target_unit="kwh", meter_source="calibrated-cumulative",
    )
    if candidate is None:
        raise ValueError("No proposal")
    total, day = candidate
    value = int(total + 0.5)
    if audit.fingerprint([str(day), value]) != APPROVED or snapshot(client) != before:
        raise ValueError("Proposal or checkpoint changed")
    sync.send_reading_to_tado_client(client, total, day)
    after = snapshot(client)
    if (not after or after[1:] != before or after[0][0] != str(day)
            or Decimal(str(after[0][1])) != value):
        raise RuntimeError("Exact read-back failed")
    return audit.fingerprint(after)


if __name__ == "__main__":
    os.environ.pop("GITHUB_STEP_SUMMARY", None)
    try:
        with redirect_stdout(io.StringIO()):
            client = sync.tado_login(os.environ["TADO_EMAIL"], os.environ["TADO_PASSWORD"])
            verified = update(client)
    except Exception as exc:
        raise SystemExit(f"Stopped; inspect a fresh read-only snapshot. {type(exc).__name__}") from None
    print("Verified exact approved meter entry and prior history. SHA256=" + verified)
