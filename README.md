# aws-billes

Monthly AWS invoices for ServiceAMX clients, one PDF per business (cost-allocation tag `Client`), passed through at cost in USD, plus a web dashboard to track payments.

## Dashboard (Docker, for the NAS)

Sign in, see every invoice, mark invoices paid or unpaid (one at a time or in bulk, with paid date and note), filter by month, company, group and status, export CSV, and group companies under one name with combined totals and a statement PDF. The container also generates last month's invoices on the 5th of each month (`SCHEDULE_DAY` / `SCHEDULE_HOUR`), and **Generate** runs any month on demand.

Everything is stored locally in `./data` on the NAS:

```
data/
  billing.db       payment status, notes, groups, run history
  invoices/        PDFs, one folder per client, plus _reports/YYYY-MM/
  secret_key       login session key (created on first start)
```

### Install on the NAS

1. Copy or clone this repo onto the NAS, e.g. `/volume1/docker/aws-billes`.
2. Copy the invoices you already have into `data/invoices/` (same layout as `invoices/` on the Mac).
3. Create `.env` from the example and fill it in:
   ```bash
   cp .env.example .env
   ```
   - `ADMIN_USER` / `ADMIN_PASSWORD`: the dashboard login.
   - `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`: access keys of the read-only IAM user `serviceamx-billing-reader` (needs `ce:GetCostAndUsage`).
   - `PUID` / `PGID`: the NAS user that owns the folder (run `id` on the NAS; on Synology the first admin is often `1026` / `100`).
   - `TZ`, `SCHEDULE_DAY`, `SCHEDULE_HOUR`, `PORT` as you like.
4. Start it:
   ```bash
   docker compose up -d --build
   ```
   On Synology you can instead use **Container Manager → Project → Create**, point it at this folder, and it uses `docker-compose.yml`.
5. Open `http://<nas-ip>:8080` and sign in.

Update later with `git pull && docker compose up -d --build`. Client display names come from `config.json`, which is mounted into the container, so edit it and restart (`docker compose restart`) without rebuilding.

**Security:** keep it on your LAN or VPN. To reach it from outside, put it behind your NAS reverse proxy with HTTPS and set `COOKIE_SECURE=true`. Five wrong passwords from one address lock that address out for 5 minutes.

## Run the generator by hand (Mac)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python generate_invoices.py              # previous month
.venv/bin/python generate_invoices.py --month 2026-11
```

Uses the AWS profile `serviceamx-billing` unless AWS access keys are set in the environment.

Output, one folder per client (named by its `Client` tag):

```
invoices/
  drytech/AWS-202611-DRYTECH.pdf, AWS-202612-DRYTECH.pdf, ...
  infinity-power/AWS-202611-INFINITY-POWER.pdf, ...
  _reports/YYYY-MM/summary.csv          every invoice of the month with its total
  _reports/YYYY-MM/untagged_costs.csv   costs with no Client tag (not invoiced)
```

## Config (`config.json`)

- `seller`: company name, email and logo (`assets/serviceamx-logo.svg`) printed on every invoice
- `brand_color`: table header and title colour (ServiceAMX green `#007567`)
- `clients`: tag value → display name (and optional `address_lines`)
- `aliases`: merge old tag spellings into one client
- `lightsail_servers`: clients that each own one Lightsail server; their untagged server cost before the tag existed (Sept 2026) is split equally, only when billed hours prove one full server each
- `skip_clients`, `min_invoice_total`

## Mac schedule (until the NAS takes over)

A Claude desktop scheduled task (`aws-monthly-client-invoices`) runs the generator on the 5th of each month at 09:00. Turn it off once the NAS container is running, so invoices are not made twice.
