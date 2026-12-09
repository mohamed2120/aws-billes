# aws-billes

Monthly AWS invoices, one PDF per business (cost-allocation tag `Client`), passed through at cost in USD.

## Run manually

```bash
.venv/bin/python generate_invoices.py              # previous month
.venv/bin/python generate_invoices.py --month 2026-11
```

Output goes to `invoices/YYYY-MM/`:
- `AWS-YYYYMM-<CLIENT>.pdf`: one invoice per client
- `summary.csv`: every invoice with its total
- `untagged_costs.csv`: costs with no `Client` tag (not invoiced)

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install boto3 reportlab
```

Uses the AWS profile `serviceamx-billing` (needs `ce:GetCostAndUsage`).

## Config (`config.json`)

- `seller`: your company details printed on every invoice
- `clients`: tag value → display name (and optional `address_lines`)
- `aliases`: merge old tag spellings into one client
- `skip_clients`, `min_invoice_total`

## Schedule

A Claude desktop scheduled task (`aws-monthly-client-invoices`) runs this on the 5th of each month at 09:00.
A launchd job can't be used, because macOS blocks background jobs from reading the external `Backup_Work` volume.
