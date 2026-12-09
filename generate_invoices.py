#!/usr/bin/env python3
"""Generate one PDF invoice per business (AWS cost-allocation tag "Client")
for a given month, plus a summary CSV and a report of untagged costs.

Layout:
    invoices/<client>/AWS-YYYYMM-<CLIENT>.pdf     every invoice for that client
    invoices/_reports/YYYY-MM/summary.csv         all invoices of the month
    invoices/_reports/YYYY-MM/untagged_costs.csv  costs not invoiced, by service
    invoices/_reports/YYYY-MM/untagged_by_project.csv  costs not invoiced, by Project tag
    invoices/_reports/YYYY-MM/other_summary.csv  non-AWS charges (config "other_charges")

Usage:
    .venv/bin/python generate_invoices.py              # previous month
    .venv/bin/python generate_invoices.py --month 2026-11
    .venv/bin/python generate_invoices.py --other         # only the "other_charges" invoices
"""
import argparse
import csv
import json
import os
import sys
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import boto3
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from svglib.svglib import svg2rlg

ROOT = Path(__file__).resolve().parent
CENT = Decimal("0.01")
CONFIG_PATH = Path(os.environ.get("INVOICE_CONFIG", ROOT / "config.json"))
INVOICES_DIR = Path(os.environ.get("INVOICES_DIR", ROOT / "invoices"))


def load_config(path=None):
    return json.loads(Path(path or CONFIG_PATH).read_text())


def aws_session(cfg):
    """Use access keys from the environment when present (Docker/NAS),
    otherwise the named AWS profile (Mac)."""
    if os.environ.get("AWS_ACCESS_KEY_ID"):
        return boto3.Session()
    return boto3.Session(profile_name=os.environ.get("AWS_PROFILE", cfg.get("aws_profile")))


def load_logo(path, width):
    """Return the SVG logo as a vector drawing scaled to `width`, or None."""
    if not path or not (ROOT / path).exists():
        return None
    d = svg2rlg(str(ROOT / path))
    k = width / d.width
    d.width, d.height = d.width * k, d.height * k
    d.scale(k, k)
    return d


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


def month_bounds(month: str | None):
    if month:
        y, m = map(int, month.split("-"))
        start = date(y, m, 1)
    else:
        start = (date.today().replace(day=1) - timedelta(days=1)).replace(day=1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return start, end


def fetch_costs(cfg, start, end):
    """Return ({client: {service: Decimal}}, {service: Decimal untagged}, estimated)."""
    ce = aws_session(cfg).client("ce", region_name="us-east-1")
    tag_key = cfg["tag_key"]
    aliases = cfg.get("aliases", {})
    per_client = defaultdict(lambda: defaultdict(Decimal))
    untagged = defaultdict(Decimal)
    estimated = False
    token = None
    while True:
        kw = dict(
            TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
            Granularity="MONTHLY",
            Metrics=["UnblendedCost"],
            GroupBy=[{"Type": "TAG", "Key": tag_key}, {"Type": "DIMENSION", "Key": "SERVICE"}],
        )
        if token:
            kw["NextPageToken"] = token
        resp = ce.get_cost_and_usage(**kw)
        for period in resp["ResultsByTime"]:
            estimated |= period.get("Estimated", False)
            for g in period["Groups"]:
                tag, service = g["Keys"]
                amount = Decimal(g["Metrics"]["UnblendedCost"]["Amount"])
                value = tag.split("$", 1)[1] if "$" in tag else ""
                value = aliases.get(value, value)
                if value:
                    per_client[value][service] += amount
                else:
                    untagged[service] += amount
        token = resp.get("NextPageToken")
        if not token:
            break
    return per_client, untagged, estimated


NO_PROJECT = "(no project tag)"


class ProjectLedger:
    """Not-invoiced cost per (Project tag, service), kept in step with every
    cost the allocation rules move onto a client invoice."""

    def __init__(self, cfg, start, end):
        self.b = defaultdict(Decimal)
        ce = aws_session(cfg).client("ce", region_name="us-east-1")
        token = None
        while True:
            kw = dict(TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
                      Granularity="MONTHLY", Metrics=["UnblendedCost"],
                      Filter={"Tags": {"Key": cfg["tag_key"], "MatchOptions": ["ABSENT"]}},
                      GroupBy=[{"Type": "TAG", "Key": "Project"}, {"Type": "DIMENSION", "Key": "SERVICE"}])
            if token:
                kw["NextPageToken"] = token
            resp = ce.get_cost_and_usage(**kw)
            for period in resp["ResultsByTime"]:
                for g in period["Groups"]:
                    proj = g["Keys"][0].split("$", 1)[1].strip().lower() or NO_PROJECT
                    self.b[(proj, g["Keys"][1])] += Decimal(g["Metrics"]["UnblendedCost"]["Amount"])
            token = resp.get("NextPageToken")
            if not token:
                break

    def take(self, service, amount, prefer=()):
        """Remove `amount` of `service`, from the preferred projects first."""
        order = [p.lower() for p in prefer] + [NO_PROJECT] + sorted(p for p, s in self.b if s == service)
        seen = set()
        for proj in order:
            if amount <= 0 or proj in seen:
                continue
            seen.add(proj)
            have = self.b.get((proj, service), Decimal("0"))
            if have > 0:
                d = min(have, amount)
                self.b[(proj, service)] -= d
                amount -= d

    def by_project(self):
        out = defaultdict(Decimal)
        for (proj, _), v in self.b.items():
            out[proj] += v
        return out


def allocate_project_tags(cfg, start, end, per_client, untagged, ledger=None):
    """Costs with no Client tag but a Project tag that config maps to a client
    (project_to_client, e.g. {"unknown": "blahdwd"}) go on that client's invoice.
    Returns the clients that received costs this way."""
    mapping = cfg.get("project_to_client", {})
    mapping = {k: v for k, v in mapping.items() if not k.startswith("_")}
    if not mapping:
        return []
    ce = aws_session(cfg).client("ce", region_name="us-east-1")
    resp = ce.get_cost_and_usage(
        TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
        Granularity="MONTHLY", Metrics=["UnblendedCost"],
        Filter={"And": [{"Tags": {"Key": cfg["tag_key"], "MatchOptions": ["ABSENT"]}},
                        {"Tags": {"Key": "Project", "Values": list(mapping)}}]},
        GroupBy=[{"Type": "TAG", "Key": "Project"}, {"Type": "DIMENSION", "Key": "SERVICE"}])
    got = set()
    for period in resp["ResultsByTime"]:
        for g in period["Groups"]:
            project = g["Keys"][0].split("$", 1)[1]
            service = g["Keys"][1]
            amount = Decimal(g["Metrics"]["UnblendedCost"]["Amount"])
            client = mapping.get(project)
            if client and amount:
                per_client[client][service] += amount
                untagged[service] -= amount
                if ledger:
                    ledger.take(service, amount, prefer=[project])
                got.add(client)
                print(f"  Project={project}: {service} ${money(amount)} -> {client}")
    return sorted(got)


def apply_fixed_monthly(cfg, ym, per_client, untagged, ledger=None):
    """Known costs AWS has no tag for (config fixed_monthly): bring the client's
    line for that service up to the agreed monthly amount, taking the difference
    from the month's untagged cost of the same service (never more than it).
    Returns {client: [notes]} for the invoice text."""
    notes = {}
    for rule in cfg.get("fixed_monthly", []):
        if not (rule["from"] <= ym <= rule.get("until", "9999-12")):
            continue
        client, service = rule["client"], rule["service"]
        want = Decimal(str(rule["amount"]))
        have = per_client.get(client, {}).get(service, Decimal("0"))
        add = min(want - have, max(untagged.get(service, Decimal("0")), Decimal("0")))
        if add <= Decimal("0.004"):
            continue
        per_client[client][service] += add
        untagged[service] -= add
        if ledger:
            ledger.take(service, add, prefer=[NO_PROJECT])
        notes.setdefault(client, []).append(rule.get("note", f"{service}: {want} per month as agreed."))
        print(f"  fixed: {service} +${money(add)} -> {client} (agreed {want}/month)")
    return notes


def allocate_lightsail(cfg, start, end, per_client, untagged, ledger=None):
    """Every Lightsail cost belongs to the clients that own one server each.
    Split the month's untagged Lightsail cost equally among them:
      - servers (BundleUsage) from before the Client tag existed, and
      - everything else untagged, such as snapshots (never tagged in AWS).

    Only done when the billed server-hours equal exactly one server per
    client running all month, so an equal split is each server's real cost.
    Returns the clients that received an allocation."""
    owners = cfg.get("lightsail_servers", {}).get("clients", [])
    if not owners:
        return []
    ce = aws_session(cfg).client("ce", region_name="us-east-1")

    def lightsail(tagged):
        tag = {"Tags": {"Key": cfg["tag_key"], "MatchOptions": ["ABSENT"]}}
        resp = ce.get_cost_and_usage(
            TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
            Granularity="MONTHLY", Metrics=["UnblendedCost", "UsageQuantity"],
            Filter={"And": [{"Dimensions": {"Key": "SERVICE", "Values": ["Amazon Lightsail"]}},
                            {"Not": tag} if tagged else tag]},
            GroupBy=[{"Type": "DIMENSION", "Key": "USAGE_TYPE"}])
        return [(g["Keys"][0], Decimal(g["Metrics"]["UnblendedCost"]["Amount"]),
                 Decimal(g["Metrics"]["UsageQuantity"]["Amount"]))
                for p in resp["ResultsByTime"] for g in p["Groups"]]

    untagged_rows = lightsail(tagged=False)
    server_cost = sum((c for u, c, _ in untagged_rows if "BundleUsage" in u), Decimal("0"))
    snap_cost = sum((c for u, c, _ in untagged_rows if "Snapshot" in u), Decimal("0"))
    other_cost = sum((c for u, c, _ in untagged_rows
                      if "BundleUsage" not in u and "Snapshot" not in u), Decimal("0"))
    total = server_cost + snap_cost + other_cost
    if total <= 0:
        return []

    hours = sum((h for u, _, h in untagged_rows + lightsail(tagged=True) if "BundleUsage" in u),
                Decimal("0"))
    expected = Decimal(len(owners) * (end - start).days * 24)
    if hours == 0:
        return []  # no client servers this month (e.g. a leftover snapshot); stays untagged
    if abs(hours - expected) > expected * Decimal("0.01"):
        print(f"  WARNING: Lightsail server-hours {hours:.0f} != "
              f"{len(owners)} servers x full month ({expected:.0f}); "
              f"untagged Lightsail ${money(total)} NOT allocated", file=sys.stderr)
        return []
    n = len(owners)
    for c in owners:
        if server_cost:
            per_client[c]["Amazon Lightsail"] += server_cost / n
        if snap_cost:
            per_client[c]["Amazon Lightsail snapshots"] += snap_cost / n
        if other_cost:
            per_client[c]["Amazon Lightsail (other)"] += other_cost / n
    untagged["Amazon Lightsail"] -= total
    if ledger:
        ledger.take("Amazon Lightsail", total, prefer=[NO_PROJECT])
    print(f"  Lightsail: allocated untagged ${money(total)} (servers {money(server_cost)}, "
          f"snapshots {money(snap_cost)}, other {money(other_cost)}) equally to {n} clients")
    return owners


SERVICE_NAMES = {"AmazonWorkMail": "Amazon WorkMail", "AmazonCloudWatch": "Amazon CloudWatch"}


def build_pdf(path, cfg, client_key, lines, inv_no, start, end, issue_date, estimated, allocated=False,
              projects=(), extra_notes=(), note_text=""):
    seller = cfg["seller"]
    client = cfg.get("clients", {}).get(client_key, {})
    client_name = client.get("name", client_key)
    cur = cfg["currency"]
    styles = getSampleStyleSheet()
    small = styles["Normal"].clone("small", fontSize=9, leading=12)

    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=18 * mm, bottomMargin=18 * mm, title=f"Invoice {inv_no}")
    story = []

    brand = colors.HexColor(cfg.get("brand_color", "#232F3E"))
    seller_block = "<br/>".join(
        [f"<b>{seller['name']}</b>", *seller.get("address_lines", []), seller.get("email", "")]
        + ([f"Tax ID: {seller['tax_id']}"] if seller.get("tax_id") else []))
    logo = load_logo(seller.get("logo"), 50 * mm)
    due = issue_date + timedelta(days=cfg.get("payment_terms_days", 15))
    meta = (f"<font size=18 color='{cfg.get("brand_color", "#232F3E")}'><b>INVOICE</b></font><br/><br/>"
            f"Invoice no: <b>{inv_no}</b><br/>Issue date: {issue_date:%d %b %Y}<br/>"
            f"Due date: {due:%d %b %Y}<br/>"
            f"Period: {start:%d %b %Y} – {(end - timedelta(days=1)):%d %b %Y}")
    left = [logo, Spacer(1, 4 * mm)] if logo else []
    left.append(Paragraph(seller_block, small))
    head = Table([[left, Paragraph(meta, small)]], colWidths=[95 * mm, 79 * mm])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story += [head, Spacer(1, 10 * mm)]

    bill_to = "<b>Bill to</b><br/>%s%s" % (
        client_name, "".join(f"<br/>{l}" for l in client.get("address_lines", [])))
    story += [Paragraph(bill_to, small), Spacer(1, 8 * mm)]

    rows = [["Description", f"Amount ({cur})"]]
    for service, amt in lines:
        rows.append([Paragraph(SERVICE_NAMES.get(service, service), small), f"{amt:,.2f}"])
    total = sum((a for _, a in lines), Decimal("0"))
    rows.append(["Total due", f"{total:,.2f}"])
    t = Table(rows, colWidths=[134 * mm, 40 * mm])
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), brand),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("LINEABOVE", (0, -1), (-1, -1), 1, colors.black),
        ("ALIGN", (1, 0), (1, -1), "RIGHT"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#F4F6F8")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story += [t, Spacer(1, 8 * mm)]
    note = note_text or (f"Charges are Amazon Web Services usage for resources tagged "
                         f"<i>{cfg['tag_key']}={client_key}</i>, passed through at cost.")
    if projects:
        note += (" Also includes resources with no client tag that are tagged "
                 + ", ".join(f"<i>Project={p}</i>" for p in projects) + ".")
    for n in extra_notes:
        note += " " + n
    if allocated:
        note += (" Lightsail costs AWS did not tag to a client (server hours before the tag "
                 "was recorded, and snapshot storage) are shared equally between the "
                 "clients that each run one Lightsail server.")
    if estimated:
        note += " <b>AWS marked this period's figures as estimated; final amounts may differ slightly.</b>"
    story.append(Paragraph(note, small))
    doc.build(story)
    return total


def generate_other(cfg, ym, base, issue_date=None):
    """Invoices for non-AWS charges dated in month `ym` (config "other_charges"),
    one per charge, listed in _reports/ym/other_summary.csv."""
    base = Path(base)
    issue_date = issue_date or date.today()
    rows = []
    for ch in cfg.get("other_charges", []):
        if not ch["date"].startswith(ym):
            continue
        key = ch["client"]
        paid_on = date.fromisoformat(ch["date"])
        if "period" in ch:  # explicit [first day, last day]
            period_start = date.fromisoformat(ch["period"][0])
            period_end = date.fromisoformat(ch["period"][1]) + timedelta(days=1)
        else:  # paid_on for period_months (default 1)
            y, m = divmod(paid_on.month - 1 + int(ch.get("period_months", 1)), 12)
            period_start, period_end = paid_on, date(paid_on.year + y, m + 1, min(paid_on.day, 28))
        inv_no = f"{ch['prefix']}-{paid_on:%Y%m}-{key.upper()}"
        client_dir = base / key
        client_dir.mkdir(parents=True, exist_ok=True)
        pdf = client_dir / f"{inv_no}.pdf"
        items = ch.get("lines") or [{"description": ch["description"], "amount": ch["amount"]}]
        lines = [(i["description"], money(Decimal(str(i["amount"])))) for i in items]
        total = build_pdf(pdf, cfg, key, lines, inv_no, period_start, period_end,
                          issue_date, False, note_text=ch.get("note", ""))
        name = cfg.get("clients", {}).get(key, {}).get("name", key)
        rows.append((key, name, inv_no, total, str(pdf.relative_to(base))))
        print(f"  {inv_no:<40} {total:>10,.2f} {cfg['currency']}  (other charge)")
    summary = base / "_reports" / ym / "other_summary.csv"
    if rows:
        summary.parent.mkdir(parents=True, exist_ok=True)
        with open(summary, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["client_tag", "client_name", "invoice_no", f"total_{cfg['currency']}", "file"])
            w.writerows(rows)
    elif summary.exists():
        summary.unlink()
    return rows


def generate(month=None, cfg=None, out=None):
    """Generate one month's invoices. Returns {"month", "invoices", "untagged_total"}."""
    cfg = cfg or load_config()
    start, end = month_bounds(month)
    ym = f"{start:%Y-%m}"
    base = Path(out or INVOICES_DIR)
    reports = base / "_reports" / ym
    reports.mkdir(parents=True, exist_ok=True)
    issue_date = date.today()

    per_client, untagged, estimated = fetch_costs(cfg, start, end)
    ledger = ProjectLedger(cfg, start, end)
    allocated = set(allocate_lightsail(cfg, start, end, per_client, untagged, ledger))
    by_project = set(allocate_project_tags(cfg, start, end, per_client, untagged, ledger))
    fixed_notes = apply_fixed_monthly(cfg, ym, per_client, untagged, ledger)
    client_projects = {}
    for proj, cl in cfg.get("project_to_client", {}).items():
        if not proj.startswith("_"):
            client_projects.setdefault(cl, []).append(proj)
    skip = set(cfg.get("skip_clients", []))
    min_total = Decimal(str(cfg.get("min_invoice_total", 0.01)))
    known = set(cfg.get("clients", {}))

    summary = []
    for key in sorted(per_client):
        if key in skip:
            continue
        lines = [(s, money(a)) for s, a in sorted(per_client[key].items(), key=lambda kv: -kv[1])]
        lines = [(s, a) for s, a in lines if a > 0]
        total = sum((a for _, a in lines), Decimal("0"))
        if total < min_total:
            print(f"  skip {key}: total {total} below minimum")
            continue
        inv_no = f"{cfg['invoice_prefix']}-{start:%Y%m}-{key.upper()}"
        client_dir = base / key
        client_dir.mkdir(parents=True, exist_ok=True)
        pdf = client_dir / f"{inv_no}.pdf"
        build_pdf(pdf, cfg, key, lines, inv_no, start, end, issue_date, estimated, key in allocated,
                  client_projects.get(key, []) if key in by_project else [], fixed_notes.get(key, []))
        name = cfg.get("clients", {}).get(key, {}).get("name", key)
        summary.append((key, name, inv_no, total, str(pdf.relative_to(base))))
        flag = "" if key in known else "   <-- new tag value, add it to config.json clients"
        print(f"  {inv_no:<40} {total:>10,.2f} {cfg['currency']}{flag}")

    with open(reports / "summary.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["client_tag", "client_name", "invoice_no", f"total_{cfg['currency']}", "file"])
        for row in summary:
            w.writerow(row)
        w.writerow([])
        w.writerow(["TOTAL INVOICED", "", "", sum((r[3] for r in summary), Decimal("0")), ""])

    with open(reports / "untagged_costs.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["service", f"amount_{cfg['currency']}"])
        for s, a in sorted(untagged.items(), key=lambda kv: -kv[1]):
            if money(a) != 0:
                w.writerow([s, money(a)])
        w.writerow(["TOTAL UNTAGGED", money(sum(untagged.values(), Decimal("0")))])

    projects = ledger.by_project()
    with open(reports / "untagged_by_project.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["project", f"amount_{cfg['currency']}"])
        for p, a in sorted(projects.items(), key=lambda kv: -kv[1]):
            if money(a) != 0:
                w.writerow([p, money(a)])
        w.writerow(["TOTAL UNTAGGED", money(sum(projects.values(), Decimal("0")))])
    gap = sum(projects.values(), Decimal("0")) - sum(untagged.values(), Decimal("0"))
    if abs(gap) > Decimal("0.05"):
        print(f"  WARNING: project split differs from untagged total by {money(gap)}", file=sys.stderr)

    generate_other(cfg, ym, base, issue_date)

    print(f"\n{len(summary)} invoices for {ym} in {base}/<client>/")
    print(f"Reports: {reports}")
    print(f"Untagged (not invoiced): {money(sum(untagged.values(), Decimal('0')))} {cfg['currency']}")
    if estimated:
        print("WARNING: AWS still marks this period as estimated.", file=sys.stderr)
    return {"month": ym, "estimated": estimated,
            "invoices": [dict(zip(("client_tag", "client_name", "invoice_no", "total", "file"), r))
                         for r in summary],
            "untagged_total": money(sum(untagged.values(), Decimal("0")))}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--month", help="YYYY-MM (default: previous month)")
    ap.add_argument("--config", default=str(CONFIG_PATH))
    ap.add_argument("--out", default=str(INVOICES_DIR))
    ap.add_argument("--other", action="store_true",
                    help='only (re)build the "other_charges" invoices, for every month they cover')
    args = ap.parse_args()
    cfg = load_config(args.config)
    if args.other:
        for ym in sorted({c["date"][:7] for c in cfg.get("other_charges", [])}):
            generate_other(cfg, ym, args.out)
        return
    generate(args.month, cfg, args.out)


if __name__ == "__main__":
    main()
