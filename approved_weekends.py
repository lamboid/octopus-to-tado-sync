"""Apply the two November extensions approved against audit 49089923287."""
import os
from datetime import date
from decimal import Decimal
from urllib.parse import quote

import audit_tariffs as audit
import repair_tariff_boundary as boundary
import sync_octopus_tado as sync

PERIODS = [
    ("2026-11-07", "2026-11-08", "9.8595", ("9f4b1d0f5f9eeb19", "bc60187b05912000", "cbda45344c50ac6a")),
]
BEFORE = "847dcebe5d71ef2feff2773401d0423bf857d48a5e8bff41d96e8dc38b2eafc5"


def ordered(rows):
    return sorted(rows, key=lambda r: str(r["id"]))


def prepare(records, source, spec):
    start, end, price, refs = spec
    dated = sorted(records, key=lambda r: r["startDate"])
    for i, row in enumerate(dated):
        if row["startDate"] == start:
            break
    else:
        raise ValueError("Missing reviewed record")
    adjacent = tuple(audit.normalize_saved(r)["record_ref"] for r in dated[i-1:i+2])
    if adjacent != refs or row["endDate"] != start or Decimal(str(row["tariffInCents"])) != Decimal(price):
        raise ValueError("Reviewed record or neighbours changed")
    for other in dated:
        if other is not row and other["startDate"] <= end and (other["endDate"] or "9999") >= start:
            raise ValueError("Proposed period overlaps saved history")
    matching = [p for p in source if str(p["start_date"]) <= end and str(p["end_date"] or "9999") >= start]
    if len(matching) != 1 or audit.normalize_expected(matching[0]) != dict(start=start, end=end, pence_per_kwh=price):
        raise ValueError("Source period changed")
    return row, dict(unit="kWh", startDate=start, endDate=end, tariffInCents=row["tariffInCents"])


def main():
    session = boundary.BoundaryRepairSession()
    client = sync.tado_login(os.environ["TADO_EMAIL"], os.environ["TADO_PASSWORD"], session=session)
    args = [os.environ[n] for n in ("OCTOPUS_API_KEY", "OCTOPUS_ACCOUNT_NUMBER", "OCTOPUS_MPRN", "OCTOPUS_GAS_SERIAL")]
    history = ordered(sync.get_tado_tariff_history(client))
    normal = sorted(map(audit.normalize_saved, history), key=lambda r: (r["start"], r["record_ref"]))
    if audit.fingerprint(normal) != BEFORE:
        raise ValueError("Snapshot changed")
    for spec in PERIODS:
        source = sync.discover_octopus_tariff_periods(*args, since_date=date(2026, 10, 28))
        fresh = ordered(sync.get_tado_tariff_history(client))
        if fresh != history:
            raise ValueError("Concurrent tariff change")
        row, payload = prepare(fresh, source, spec)
        request = boundary.TadoRequest(endpoint=boundary.Endpoint.EIQ, command="tariffs/" + quote(str(row["id"]), safe=""), action=boundary.Action.CHANGE, payload=payload)
        session.approved_url = client._http._configure_url(request)
        session.approved_payload = payload
        try:
            client._http.request(request)
        except Exception:
            # An ambiguous response must be resolved by reading, never replaying.
            print("Checking saved outcome independently after unconfirmed response")
        finally:
            session.approved_url = None
        history = ordered(sync.get_tado_tariff_history(client))
        expected = [dict(r, endDate=spec[1]) if r["id"] == row["id"] else r for r in fresh]
        if history != expected:
            raise RuntimeError("Exact saved history read-back differs")
        print(f"Verified {spec[0]} through {spec[1]} at {spec[2]}p/kWh; {len(history)} records")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"Stopped; re-audit before retry. {type(exc).__name__}") from None
