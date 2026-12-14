"""Exercise live acquisition and tariff preflight without allowing data writes."""
import io
import os
from contextlib import redirect_stdout

import audit_tariffs as audit
import sync_octopus_tado as sync


class TariffPreview:
    def __init__(self, records):
        self.records = records

    def get_eiq_tariffs(self):
        return self.records

    def set_eiq_tariff(self, **payload):
        return {"id": "offline-preview"}


def main():
    os.environ.pop("GITHUB_STEP_SUMMARY", None)
    env = os.environ
    with redirect_stdout(io.StringIO()) as meter_log:
        client = sync.tado_login(env["TADO_EMAIL"], env["TADO_PASSWORD"], session=audit.ReadOnlyTadoSession())
        result = sync.get_meter_reading_total_consumption(
            env["OCTOPUS_API_KEY"], env["OCTOPUS_MPRN"], env["OCTOPUS_GAS_SERIAL"], tado=client,
            include_reading_date=True, meter_source="calibrated-cumulative",
            source_unit="m3", target_unit="kwh", consumption_multiplier=sync.DEFAULT_M3_TO_KWH_FACTOR,
        )
    with redirect_stdout(io.StringIO()):
        records = sync.get_tado_tariff_history(client)
        proposals = sync.sync_octopus_tariffs_to_tado(
            TariffPreview(records), env["OCTOPUS_API_KEY"], env["OCTOPUS_ACCOUNT_NUMBER"],
            env["OCTOPUS_MPRN"], env["OCTOPUS_GAS_SERIAL"],
        )
    print("Meter deferred:", "Meter deferred:" in meter_log.getvalue())
    print("Meter candidate:", result is not None)
    print("Tariff preflight passed; candidate count:", len(proposals))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"Read-only preview failed: {type(exc).__name__}") from None
