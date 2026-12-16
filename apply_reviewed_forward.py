"""Single-use tariff-only recovery tied to the approved snapshot and batch."""
import contextlib
import io
import os
from decimal import Decimal

import audit_tariffs as audit
import sync_octopus_tado as sync

SAVED = "bae08e77c2684cfc588ac8d1bbfdedace3cbf41252a1323b4891cd96a3e47647"
APPROVED = {"start": "2026-12-16", "end": "2026-12-16", "pence_per_kwh": "8.232"}


def saved_snapshot(client):
    records = sync.get_tado_tariff_history(client)
    rows = sorted(map(audit.normalize_saved, records), key=lambda r: (r["start"], r["record_ref"]))
    return records, rows


class ReviewedTariffs:
    def __init__(self, client, rows, batch):
        self.client = client
        self.rows = rows
        self.batch = batch
        self.verified = 0

    def get_eiq_tariffs(self):
        records, rows = saved_snapshot(self.client)
        if rows != self.rows:
            raise RuntimeError("Saved snapshot changed")
        return records

    def set_eiq_tariff(self, **payload):
        period = self.batch[self.verified]
        if payload != dict(from_date=period["start"], to_date=period["end"],
                           tariff=float(period["pence_per_kwh"]) / 100, unit="kWh", is_period=True):
            raise RuntimeError("Candidate differs from approved period")
        self.get_eiq_tariffs()
        result = sync.call_tado_method(self.client, "set_eiq_tariff", "setEIQTariff", **payload)
        if not isinstance(result, dict) or result.get("code") or not result.get("id"):
            raise RuntimeError("Submission unconfirmed")
        records, after = saved_snapshot(self.client)
        match = [r for r in records if r.get("id") == result["id"]]
        if len(match) != 1:
            raise RuntimeError("Missing accepted record")
        new = audit.normalize_saved(match[0])
        if (new["start"], new["end"]) != (period["start"], period["end"]) or Decimal(
            new["pence_per_kwh"]
        ) != Decimal(period["pence_per_kwh"]):
            raise RuntimeError("Stored dates or price differ")
        if after != sorted(self.rows + [new], key=lambda r: (r["start"], r["record_ref"])):
            raise RuntimeError("Unexpected change to saved history")
        self.rows = after
        self.verified += 1
        return {"id": "verified"}


def main():
    with contextlib.redirect_stdout(io.StringIO()):
        args = [os.environ[n] for n in ("OCTOPUS_API_KEY", "OCTOPUS_ACCOUNT_NUMBER", "OCTOPUS_MPRN", "OCTOPUS_GAS_SERIAL")]
        client = sync.tado_login(os.environ["TADO_EMAIL"], os.environ["TADO_PASSWORD"])
        _, rows = saved_snapshot(client)
        if audit.fingerprint(rows) != SAVED:
            raise RuntimeError("Saved snapshot changed")
        checkpoint = rows[-1]["start"]
        periods, issues = audit.read_source_periods(*args)
        source = sorted(map(audit.normalize_expected, periods), key=lambda r: r["start"])
        batch = [r for r in source if r["start"] > checkpoint]
        if any(not i["agreement_to"] or i["agreement_to"] > checkpoint for i in issues):
            raise RuntimeError("Forward source ambiguity")
        if batch != [APPROVED]:
            raise RuntimeError("Source or batch changed")
        guarded = ReviewedTariffs(client, rows, batch)
        try:
            sync.sync_octopus_tariffs_to_tado(guarded, *args)
            if guarded.verified != len(batch):
                raise RuntimeError("Incomplete batch")
        finally:
            print(f"Verified new records: {guarded.verified}", file=__import__("sys").stderr)
    print(f"Final saved count: {len(guarded.rows)}; SHA256: {audit.fingerprint(guarded.rows)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"Recovery stopped. Error class: {type(exc).__name__}") from None
