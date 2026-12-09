# aws-billes

Monthly AWS invoices, one PDF per business (cost-allocation tag `Client`), passed through at cost in USD.

## Run manually

```bash
.venv/bin/python generate_invoices.py              # previous month
.venv/bin/python generate_invoices.py --month 2026-11
```

Output, one folder per client (named by its `Client` tag):

```
invoices/
  drytech/AWS-202611-DRYTECH.pdf, AWS-202612-DRYTECH.pdf, ...
  infinity-power/AWS-202611-INFINITY-POWER.pdf, ...
  _reports/YYYY-MM/summary.csv          every invoice of the month with its total
  _reports/YYYY-MM/untagged_costs.csv   costs with no Client tag (not invoiced)
```

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Uses the AWS profile `serviceamx-billing` (needs `ce:GetCostAndUsage`).

## Config (`config.json`)

- `seller`: company name, email and logo (`assets/serviceamx-logo.svg`) printed on every invoice
- `brand_color`: table header and title colour (ServiceAMX green `#007567`)
- `clients`: tag value → display name (and optional `address_lines`)
- `aliases`: merge old tag spellings into one client
- `skip_clients`, `min_invoice_total`

## Schedule

A Claude desktop scheduled task (`aws-monthly-client-invoices`) runs this on the 5th of each month at 09:00.
A launchd job can't be used, because macOS blocks background jobs from reading the external `Backup_Work` volume.
