"""Read the two Octopus series for the incident window. Emit encrypted daily evidence."""
import base64
import io
import json
import os
import subprocess
from contextlib import redirect_stdout
from datetime import date, timedelta

import check_octopus_kwh as probe


def read_rows():
    token = probe.obtain_token(os.environ["OCTOPUS_API_KEY"])
    variables = {
        "mprn": os.environ["OCTOPUS_MPRN"],
        "start": "2026-11-12T00:00:00Z",
        "end": "2026-12-12T00:00:00Z",
    }
    days = {}
    for query, unit in [(probe.READINGS_QUERY, "m3"), (probe.ACCUMULATION_QUERY, "accumulation")]:
        supply = probe.graphql_request(query, variables, token=token)["supplyPoint"]
        for record in probe.extract_readings(supply, unit):
            end = record.get("intervalEnd") or record["intervalStart"]
            day = str(date.fromisoformat(end[:10]) - timedelta(days=1))
            days.setdefault(day, {}).setdefault(unit, []).append(str(record["value"]))
    return sorted(days.items())


if __name__ == "__main__":
    try:
        with redirect_stdout(io.StringIO()):
            rows = read_rows()
        for row in rows:
            envelope = subprocess.run(
                ["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", "audit_recipient.pem",
                 "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256"],
                input=json.dumps(row).encode(), capture_output=True, check=True,
            )
            print("CAL_DAY=" + base64.b64encode(envelope.stdout).decode())
    except Exception as exc:
        raise SystemExit(f"Read stopped: {type(exc).__name__}") from None
