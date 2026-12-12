"""One-time guarded reading for the December incident. Emits encrypted evidence."""
import base64
import io
import json
import os
import subprocess
from contextlib import redirect_stdout
from datetime import date, timedelta

import audit_tariffs as audit
import sync_octopus_tado as sync


def snapshot():
    tado = sync.tado_login(
        os.environ["TADO_EMAIL"],
        os.environ["TADO_PASSWORD"],
        session=audit.ReadOnlyTadoSession(),
    )
    readings = sync.get_tado_meter_readings(tado)
    if not readings:
        raise ValueError("No readable meter checkpoint")
    dates = [sync.parse_api_date(r["date"]) for r in readings]
    result = {
        "date": str(dates[0]),
        "kwh": float(readings[0]["reading"]),
        "sha256": audit.fingerprint([[str(d), r["reading"]] for d, r in zip(dates, readings)]),
    }
    try:
        delta = sync.get_calibrated_cumulative_delta(
            os.environ["OCTOPUS_API_KEY"], os.environ["OCTOPUS_MPRN"],
            dates, date.today() - timedelta(days=2),
        )
        if delta:
            volume, end, factor, days, start = delta
            result.update(start=str(start), end=str(end), factor=str(factor), days=days)
            if end > dates[0]:
                anchor = float(readings[dates.index(start)]["reading"])
                result["proposal_kwh"] = int(anchor + volume * sync.DEFAULT_M3_TO_KWH_FACTOR + 0.5)
    except Exception as exc:
        result["error"] = type(exc).__name__
        for reason in ("insufficient matched days", "inconsistent ratios", "no shared cumulative checkpoint",
                       "register did not increase", "inside a reconciled allocation pair"):
            if reason in str(exc):
                result["reason"] = reason
    return result


if __name__ == "__main__":
    # Existing calibration helpers write job summaries. Keep this evidence private.
    os.environ.pop("GITHUB_STEP_SUMMARY", None)
    try:
        with redirect_stdout(io.StringIO()):
            result = snapshot()
    except Exception as exc:
        raise SystemExit(f"Guarded meter read stopped: {type(exc).__name__}") from None
    envelope = subprocess.run(
        ["openssl", "pkeyutl", "-encrypt", "-pubin", "-inkey", "audit_recipient.pem",
         "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256"],
        input=json.dumps(result, separators=(",", ":")).encode(), capture_output=True, check=True,
    )
    print("METER_SNAPSHOT=" + base64.b64encode(envelope.stdout).decode())
