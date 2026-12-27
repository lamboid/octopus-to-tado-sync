# Octopus Energy & Tado Energy IQ Sync Tool

The supplied GitHub Actions workflow checks Octopus Energy smart gas readings
and unit rates daily. It submits a new reading to Tado Energy IQ only when the
Octopus data has settled and the checks below pass.

**Note**: This tool is specifically oriented toward users with smart gas meters
from Octopus Energy.

## Features

- Automatically pulls your gas usage data from Octopus Energy.
- Syncs the data with Tado Energy IQ for better home energy management insights.
- Optionally syncs the current/historical Octopus gas unit tariff into Tado Energy IQ.
- Verifies each submitted reading against the date and value saved by Tado.

## Setup Instructions

Follow these steps to configure the sync for your own Octopus Energy and Tado
accounts:

### 1. Fork This Repository

First, fork this repository to your own GitHub account. This will allow you to
customize the secrets specific to your accounts and run the workflow
independently.

### 2. Configure GitHub Secrets

In order to use the script, you'll need to provide credentials for both your
Tado account and Octopus Energy API. This is done through GitHub secrets.

1. Go to the **Settings** tab of your forked repository.
2. In the left-hand menu, select **Secrets and variables** > **Actions**.
3. Click **New repository secret** and add the following secrets:

| Secret Name              | Description                                                   |
|--------------------------|---------------------------------------------------------------|
| `TADO_EMAIL`             | The email address associated with your Tado account.          |
| `TADO_PASSWORD`          | The password for your Tado account.                           |
| `OCTOPUS_MPRN`           | Your gas MPRN (Meter Point Reference Number).                 |
| `OCTOPUS_GAS_SERIAL`     | The serial number of your gas meter.                          |
| `OCTOPUS_API_KEY`        | Your Octopus Energy API key. You can obtain this from the Octopus Energy developer portal (details below). |
| `OCTOPUS_ACCOUNT_NUMBER` | Your Octopus account number. Required by the supplied workflow, which enables tariff sync. |

### 3. Obtain Your Octopus Energy Details

To find your **API Key**, **Gas MPRN**, and **Gas Serial Number**, follow these
steps:

1. Log into your [Octopus Energy
account](https://octopus.energy/dashboard/new/accounts/personal-details/api-access).
2. Navigate to the "API Access" section of your account. Here, you'll find your
**API Key**.
3. Your **Gas MPRN** and **Gas Serial Number** can also be found in this
section.

These details are necessary to allow the script to pull your gas usage data from
Octopus Energy.

The supplied workflow also needs your **Octopus account number** for tariff
sync. The script uses the account endpoint to discover the active gas
agreement and then fetches the matching unit-rate history.

### 4. Enable the Workflow

After adding the secrets, enable Actions on your fork. The
[sync workflow](.github/workflows/schedule_sync.yml) is scheduled daily at
18:30 UTC (18:30 GMT or 19:30 BST). **Run workflow** starts the same live
sync manually. Both triggers can write meter readings and tariffs.

### 5. (Optional) Customise the Schedule

To change the time, edit the default [cron expression](https://crontab.guru/)
under `on.schedule` in your fork.

```yaml
on:
  schedule:
    - cron: '30 18 * * *'
```

### 6. Monitor the Workflow

In **Actions**, the public log for the sync step shows only a status message.
The wrapper suppresses the script's stdout and stderr and unsets
`GITHUB_STEP_SUMMARY` for the script. This applies to manual runs too.

The codes below are internal wrapper return codes, not the final GitHub Actions
job exit codes. The wrapper prints only fixed, allowlisted messages, not
the private reason details. It maps successful outcomes to a successful step
and every blocked or unexpected outcome to a failing step.

**Successful outcomes:** all messages below confirm tariff sync succeeded.
Only code 0 confirms a new meter reading was saved and verified; codes
3 and 10–13 mean no new meter reading was submitted.

| Wrapper code | Result | Public status (abbreviated) | Meaning |
| --- | --- | --- | --- |
| 0 | `submitted` | New meter reading saved and verified | A new meter reading was submitted, Tado readback matched, and tariff sync succeeded. |
| 3 | `no-new-reading` | No new settled meter reading submitted | Generic successful skip; no meter submission. |
| 10 | `cutoff-covered` | Tado already covers the settlement cutoff | Tado's latest saved date is at or after the settlement cutoff; no new meter data is due. |
| 11 | `allocation-pending` | Recent allocation discrepancy deferred | Recent unresolved allocations meet the short deferral rule below; no meter write. |
| 12 | `no-new-register` | No newer calibrated register available | The calibrated lookup returned no newer reading; no meter write. |
| 13 | `register-covered` | Selected register date already covered by Tado | The selected register date is no newer than Tado's latest reading; no meter write. |

**Blocked meter outcomes:** no meter reading is submitted. The requested
tariff sync is still attempted. Codes 20–32 print "Meter blocked" and
"Tariff status unverified"; code 4 retains the generic calibration/checkpoint
message ("tariff sync attempted"). Do not interpret either as confirmation
of a successful tariff sync. Every blocked code fails the step with exit 1.

| Wrapper code | Reason / exception | Public status (abbreviated) | Meaning |
| --- | --- | --- | --- |
| 20 | `source-invalid` | Invalid daily source data | A daily source reading could not be parsed as a valid numeric value. |
| 21 | `source-duplicate` | Invalid or duplicate daily source data | A daily source date is duplicated or its value is non-finite or negative. |
| 22 | `unstable` | Register calibration unstable | Too few matched days or independent groups, missing/zero factor, or unresolved ratios not eligible for pending-allocation handling. |
| 23 | `no-register` | No eligible register data | No eligible cumulative register date on or before the cutoff. |
| 24 | `allocation-group` | Register date within an allocation group | Latest register is inside a reconciled group, not its settled closing date. |
| 25 | `no-common-date` | No shared checkpoint before cutoff | No earlier settled register date shared by Octopus and Tado. |
| 26 | `ambiguous` | Ambiguous register dates | Duplicate cumulative register dates in the proposed checkpoint-to-reading period. |
| 27 | `not-increasing` | Register did not increase | The physical register delta is zero or negative. |
| 28 | `interval-invalid` | Invalid or duplicate daily volume | Duplicate, non-finite or negative daily volume in the full-delta check. |
| 29 | `interval-mismatch` | Daily volumes do not confirm register delta | Daily volume coverage is incomplete or its sum times the factor does not exactly match the register delta. |
| 30 | `decrease` | Proposed reading would decrease | The proposed Tado total is below the latest saved value. |
| 31 | `no-checkpoint` | No Tado checkpoint available | No saved Tado checkpoint is available for cumulative sync. |
| 32 | `PendingAllocation` | Pending allocation beyond deferral window | Recent discrepancy qualifies as pending, but Tado is more than two days behind the cutoff. |
| 4 | Other/unknown | Meter calibration or checkpoint blocked | Unrecognised or absent reason; generic calibration/checkpoint block. |

Any unexpected result or other failure, including a tariff failure or a failed
meter readback, uses the generic "Sync failed; check privately before retrying
any writes." message and fails the step. A write may already have succeeded.
Verify saved readings and tariffs privately before retrying; never bypass a
calibration or checkpoint guard based on the public status.

### How meter readings are checked

The workflow uses `--meter-source calibrated-cumulative` with Octopus volumes
in m³ and Tado readings in kWh. The cutoff is two days before the run date.

1. **Calibrate.** Compare daily register changes with Octopus usage over the
   14 consumption days ending at the cutoff. Duplicate dates within either
   source or invalid volumes block calibration. Require at least three
   matched days, a non-zero median ratio of register change to usage and
   at least three independent groups.
   Individual ratios must be within 0.01 of the median unless reconciled below.
2. **Reconcile shifted usage.** Discrepancies must cancel exactly against the
   median factor over two to five consecutive days. Check opposite pairs first, then
   unambiguous triples where two shifts in the same direction settle on day
   three. A four- or five-day span must have both endpoints outside tolerance,
   no earlier exact settlement and no competing or overlapping span. It
   cannot absorb an ambiguous triple. Each accepted group counts once.
   Up to four earlier days can complete a group across the window boundary
   without influencing the median or evidence count.
3. **Defer only recent discrepancies.** Unresolved ratios must be the only
   problem and must fall on the cutoff day or the day before. If Tado's
   latest reading is also within two days of the cutoff, skip the meter
   write and check again on the next run (`allocation-pending`, code 11).
   If Tado is more than two days behind the cutoff, the same pending
   allocation blocks submission (code 32). Other unresolved ratios or
   insufficient evidence block submission and fail the job (`unstable`, code 22).
4. **Check the full change.** The latest register on or before the cutoff
   must be settled. Use the most recent earlier settled date shared with
   Tado as the checkpoint. Within a group only the closing register can
   serve as either endpoint. A missing checkpoint, duplicate register dates
   in the proposed period or a non-increasing register block submission.
   For any group of three or more days, or a
   checkpoint before the window, require one valid daily volume for every
   day after the checkpoint through the proposed date. The sum of these
   volumes times the median factor must exactly equal the register increase.
5. **Submit once and verify.** Skip dates no newer than Tado's latest reading.
   Reject a proposed total below the latest saved value. After one write,
   read Tado's history back and require the same date and exact rounded
   integer value. If readback fails or differs, the job fails without a
   second write. Check the saved date and value privately before any rerun.

### Private meter diagnostics

Use an isolated local environment with shell tracing off and credentials
supplied via environment variables. This example logs in and reads live data.
`--dry-run-meter` prevents meter submission only. Omit `--update-tariff` to
prevent tariff writes as well.

```bash
env -u GITHUB_STEP_SUMMARY python sync_octopus_tado.py \
  --tado-email "$TADO_EMAIL" \
  --tado-password "$TADO_PASSWORD" \
  --mprn "$OCTOPUS_MPRN" \
  --gas-serial-number "$OCTOPUS_GAS_SERIAL" \
  --octopus-api-key "$OCTOPUS_API_KEY" \
  --octopus-consumption-unit m3 \
  --tado-reading-unit kwh \
  --meter-source calibrated-cumulative \
  --dry-run-meter
```

Check the matched days, median, independent groups, reconciled dates,
per-day ratios and elapsed hours locally. A dry run can preview a historical
date that a live run would skip. Never submit that preview manually. Keep
credentials, tokens, screenshots, household identifiers, readings and raw
output out of public logs, artefacts and issues.

### Optional Tariff Sync

Pass `--update-tariff` to enable tariff sync. When enabled, the script:

1. Reads the latest tariff history already stored in Tado.
2. Uses the Octopus account API to find the matching gas agreement.
3. Fetches missing tariff periods from Octopus product tariff endpoints.
4. Uploads only the missing tariff periods to Tado.

The supplied workflow enables this option. A meter deferral or calibration
block still allows tariff sync. A failed meter readback stops the run before
tariff sync. A later tariff failure cannot undo an earlier meter write.

> Note: the current implementation syncs the **gas unit rate** only. Octopus
> standing charges are not currently pushed into Tado.

### Troubleshooting

The manual **Check Octopus gas readings API** workflow has an optional
`tariff_audit` mode. It reads saved Tado tariffs and complete Octopus gas rate
history, producing a candidate repair plan with hashed record references and
snapshot fingerprints. It preserves matching saved periods and identifies
date/price mismatches, overlaps, gaps and records outside source validity.
Outside source validity means unverified, not automatically wrong. A transport
guard blocks Tado data writes; only OAuth authorization POSTs and reads are
permitted. The output excludes credentials and household identifiers. It does
not execute repairs; a supported mutation route and exact approval are required.

`plan_tariff_repair.py` turns a confirmed payment-method scenario and matching
redacted saved snapshot into an ordered, review-only plan. It preserves matching
records, maps affected records to corrected fragments using PUT, and uses POST
only for unmatched fragments. It refuses plans requiring deletion, stale input
fingerprints, or overlapping intermediate states. A full simulation must match
the selected source's daily coverage and prices. The generated plan includes a
SHA-256 digest covering every operation; this command has no network or write
capability against Tado.

- **Tado login failures**: Private diagnostics identify client initialisation,
  browser authorization, or device token activation. OAuth requests without an
  explicit timeout use 10 seconds to connect and 30 seconds to read; existing
  explicit library timeouts are retained. The scheduled/manual job has a
  15-minute limit. Login must reach `COMPLETED` before sync starts. Transport
  errors are distinguished from confirmed HTTP 429 responses, without printing
  the original exception chain or device-code URLs. Token exchanges are not
  automatically retried. Token storage remains runner-local, so a fresh GitHub
  runner still performs device authorization.
- **Incorrect credentials**: If the script fails due to incorrect credentials,
  verify the email, password, MPRN, serial number and Octopus API key privately.
- **Tariff failures**: A failed tariff sync fails the job. Check the product
  and tariff codes privately for unit-rate lookup errors such as a 404.
  Both legacy gas codes such as `G-ISDFEDV1023SR1R-J` and newer `G-1R-...`
  codes are supported. Agreements ending at or before the latest stored Tado
  tariff start are skipped before rate lookup. Required history is retained.
- **Tariff date validation**: UTC tariff timestamps are converted to UK calendar
  dates before exclusive Octopus end boundaries become inclusive Tado end
  dates. Each period is limited by both agreement and rate validity. Gaps are
  preserved; overlapping or ambiguous periods and intraday changes stop the
  sync before tariff submission. UK conversion uses the pinned
  `python-dateutil` dependency on Windows and Linux.
- **Tado tariff rejections**: An error response or missing creation ID stops
  submission immediately and fails the job. Check saved periods privately
  before retrying. Unreadable tariff history prevents blind backfill.
  These safeguards do not repair existing tariff records or refill historical
  gaps behind the latest stored checkpoint; those require a separate audit
  and an approved repair plan.

Before any tariff creation, the complete proposed batch is checked against
saved Tado coverage, including open-ended periods. Any overlap stops the entire
batch before the first tariff write.

The manual **Repair reviewed Tado tariff boundary** workflow addresses only
the reviewed record starting 29 October 2026 at 11.2875 p/kWh, whose saved
end date is 29 March 2027. It defaults to review-only. With `apply` selected,
it shortens that record to 29 October 2026, retaining its ID and price.
The exact saved fingerprint and fresh Octopus dates/price must match before
the single PUT is armed. A second saved-history read guards against drift;
the final read must show exactly that end-date change and no others.
Unknown write outcomes are never replayed. This does not execute the broader
historical repair plan or submit meter readings. After the verified repair,
the normal sync can append the newly published daily tariffs.

### Contributions

Feel free to contribute to this project by opening issues or submitting pull
requests. Any improvements, bug fixes, or new feature suggestions are welcome!

### License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file
for details.
