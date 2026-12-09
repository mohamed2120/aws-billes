"""Group statement PDF: every invoice of the companies in a group, with totals."""
import io
from datetime import date

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

import generate_invoices as gen


def _m(cents):
    return f"{cents / 100:,.2f}"


def _month(ym):
    y, m = map(int, ym.split("-"))
    return date(y, m, 1).strftime("%b %Y")


def build_statement(cfg, group_name, rows, f):
    seller = cfg["seller"]
    cur = cfg.get("currency", "USD")
    brand_hex = cfg.get("brand_color", "#232F3E")
    brand = colors.HexColor(brand_hex)
    small = getSampleStyleSheet()["Normal"].clone("small", fontSize=9, leading=12)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=18 * mm, bottomMargin=18 * mm, title=f"Statement {group_name}")
    story = []

    months = sorted({r["month"] for r in rows})
    period = (f"{_month(months[0])} – {_month(months[-1])}" if months else "–")
    status = {"paid": "Paid invoices only", "unpaid": "Unpaid invoices only"}.get(f.get("status"), "")
    seller_block = "<br/>".join([f"<b>{seller['name']}</b>", *seller.get("address_lines", []),
                                 seller.get("email", "")])
    meta = (f"<font size=18 color='{brand_hex}'><b>STATEMENT</b></font><br/><br/>"
            f"Account: <b>{group_name}</b><br/>Date: {date.today():%d %b %Y}<br/>"
            f"Period: {period}" + (f"<br/>{status}" if status else ""))
    logo = gen.load_logo(seller.get("logo"), 50 * mm)
    left = ([logo, Spacer(1, 4 * mm)] if logo else []) + [Paragraph(seller_block, small)]
    head = Table([[left, Paragraph(meta, small)]], colWidths=[95 * mm, 79 * mm])
    head.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story += [head, Spacer(1, 10 * mm)]

    companies = sorted({r["client_name"] for r in rows})
    story += [Paragraph("<b>Companies</b><br/>" + ", ".join(companies), small), Spacer(1, 6 * mm)]

    data = [["Invoice", "Company", "Month", "Status", f"Amount ({cur})"]]
    for r in sorted(rows, key=lambda r: (r["month"], r["client_name"])):
        data.append([r["invoice_no"], Paragraph(r["client_name"], small), _month(r["month"]),
                     f"Paid {r['paid_date']}" if r["paid"] else "Unpaid", _m(r["total_cents"])])
    total = sum(r["total_cents"] for r in rows)
    paid = sum(r["total_cents"] for r in rows if r["paid"])
    data += [["Total invoiced", "", "", "", _m(total)],
             ["Paid", "", "", "", _m(paid)],
             ["Balance due", "", "", "", _m(total - paid)]]
    t = Table(data, colWidths=[52 * mm, 50 * mm, 22 * mm, 26 * mm, 24 * mm], repeatRows=1)
    n = len(data)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), brand),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8.5),
        ("ALIGN", (-1, 0), (-1, -1), "RIGHT"),
        ("ROWBACKGROUNDS", (0, 1), (-1, n - 4), [colors.white, colors.HexColor("#F4F6F8")]),
        ("LINEABOVE", (0, n - 3), (-1, n - 3), 1, colors.black),
        ("FONTNAME", (0, n - 3), (-1, -1), "Helvetica-Bold"),
        ("SPAN", (0, n - 3), (3, n - 3)), ("SPAN", (0, n - 2), (3, n - 2)), ("SPAN", (0, n - 1), (3, n - 1)),
        ("TEXTCOLOR", (0, n - 1), (-1, n - 1), brand),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(t)
    doc.build(story)
    return buf.getvalue()
