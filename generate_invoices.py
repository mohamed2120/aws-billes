#!/usr/bin/env python3
"""Generate one PDF invoice per business (AWS cost-allocation tag "Client")
for a given month, plus a summary CSV and a report of untagged costs.

Layout:
    invoices/<client>/AWS-YYYYMM-<CLIENT>.pdf     every invoice for that client
    invoices/_reports/YYYY-MM/summary.csv         all invoices of the month
    invoices/_reports/YYYY-MM/untagged_costs.csv  costs not invoiced

Usage:
    .venv/bin/python generate_invoices.py              # previous month
    .venv/bin/python generate_invoices.py --month 2026-11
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


def allocate_lightsail(cfg, start, end, per_client, untagged):
    """Months before the Client tag existed: split untagged Lightsail server
    (BundleUsage) cost equally among the clients that own one server each.

    Only done when the billed server-hours equal exactly one server per
    client running all month, so an equal split is that server's real cost.
    Returns the clients that received an allocation."""
    ls = cfg.get("lightsail_servers", {})
    owners = ls.get("clients", [])
    if not owners:
        return []
    ce = aws_session(cfg).client("ce", region_name="us-east-1")
    resp = ce.get_cost_and_usage(
        TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
        Granularity="MONTHLY", Metrics=["UnblendedCost", "UsageQuantity"],
        Filter={"And": [
            {"Dimensions": {"Key": "SERVICE", "Values": ["Amazon Lightsail"]}},
            {"Tags": {"Key": cfg["tag_key"], "MatchOptions": ["ABSENT"]}}]},
        GroupBy=[{"Type": "DIMENSION", "Key": "USAGE_TYPE"}])
    cost = hours = Decimal("0")
    for period in resp["ResultsByTime"]:
        for g in period["Groups"]:
            if "BundleUsage" in g["Keys"][0]:
                cost += Decimal(g["Metrics"]["UnblendedCost"]["Amount"])
                hours += Decimal(g["Metrics"]["UsageQuantity"]["Amount"])
    if cost <= 0:
        return []
    # Untagged hours + tagged hours must equal len(owners) servers x full month.
    tagged_hours = Decimal("0")
    resp = ce.get_cost_and_usage(
        TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
        Granularity="MONTHLY", Metrics=["UsageQuantity"],
        Filter={"And": [
            {"Dimensions": {"Key": "SERVICE", "Values": ["Amazon Lightsail"]}},
            {"Not": {"Tags": {"Key": cfg["tag_key"], "MatchOptions": ["ABSENT"]}}}]},
        GroupBy=[{"Type": "DIMENSION", "Key": "USAGE_TYPE"}])
    for period in resp["ResultsByTime"]:
        for g in period["Groups"]:
            if "BundleUsage" in g["Keys"][0]:
                tagged_hours += Decimal(g["Metrics"]["UsageQuantity"]["Amount"])
    expected = Decimal(len(owners) * (end - start).days * 24)
    if abs(hours + tagged_hours - expected) > expected * Decimal("0.01"):
        print(f"  WARNING: Lightsail server-hours {hours + tagged_hours:.0f} != "
              f"{len(owners)} servers x full month ({expected:.0f}); "
              f"untagged Lightsail ${money(cost)} NOT allocated", file=sys.stderr)
        return []
    share = cost / len(owners)
    for c in owners:
        per_client[c]["Amazon Lightsail"] += share
    untagged["Amazon Lightsail"] -= cost
    print(f"  Lightsail: allocated untagged ${money(cost)} ({hours:.0f} server-hours) "
          f"equally to {len(owners)} clients")
    return owners


def build_pdf(path, cfg, client_key, lines, inv_no, start, end, issue_date, estimated, allocated=False):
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
        rows.append([Paragraph(service, small), f"{amt:,.2f}"])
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
    note = (f"Charges are Amazon Web Services usage for resources tagged "
            f"<i>{cfg['tag_key']}={client_key}</i>, passed through at cost.")
    if allocated:
        note += (" Lightsail server charges from before the tag was recorded are "
                 "this client's server's billed hours for the month.")
    if estimated:
        note += " <b>AWS marked this period's figures as estimated; final amounts may differ slightly.</b>"
    story.append(Paragraph(note, small))
    doc.build(story)
    return total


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
    allocated = set(allocate_lightsail(cfg, start, end, per_client, untagged))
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
        build_pdf(pdf, cfg, key, lines, inv_no, start, end, issue_date, estimated, key in allocated)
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
    args = ap.parse_args()
    generate(args.month, load_config(args.config), args.out)


if __name__ == "__main__":
    main()
