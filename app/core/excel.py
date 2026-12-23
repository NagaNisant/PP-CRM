"""excel.py - one function that turns headers + rows into a styled .xlsx download."""
import re
from datetime import date, datetime
from io import BytesIO
from flask import Response
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from .util import parse_date

FILLS = {"row-green": "C6EFCE", "row-yellow": "FFEB9C", "row-red": "FFC7CE"}


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
DUMMY_FONT = Font(color="7C3AED", italic=True)   # purple = auto-filled dummy value


def xlsx_response(filename, headers, rows, sheet="Data", row_classes=None, money_cols=(), title=None,
                  dummy_cells=None, sheet_names=None):
    """dummy_cells: optional list (one entry per row) of 0-based column indices whose
    value was auto-filled with dummy data; those cells are shown in purple italic.
    sheet_names: optional list (one entry per row) naming the tab each row goes on;
    tabs appear in the order their names first occur."""
    wb = Workbook()
    wb.remove(wb.active)
    tabs = {}
    for i in range(len(rows)):
        tabs.setdefault(sheet_names[i] if sheet_names else sheet, []).append(i)
    for name, idx in (tabs or {sheet: []}).items():
        pick = lambda values: [values[i] for i in idx] if values else None
        _write_sheet(wb.create_sheet(name[:31]), headers, pick(rows) or [], pick(row_classes), money_cols, title,
                     pick(dummy_cells))
    buf = BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % filename})


def _write_sheet(ws, headers, rows, row_classes, money_cols, title, dummy_cells):
    r0 = 1
    if title:
        ws.cell(row=1, column=1, value=title).font = Font(bold=True, size=13)
        r0 = 3
    for c, h in enumerate(headers, 1):
        cell = ws.cell(row=r0, column=c, value=h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F3A5F")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    for i, row in enumerate(rows):
        fill = FILLS.get((row_classes or [None] * (i + 1))[i])
        for c, v in enumerate(row, 1):
            cell = ws.cell(row=r0 + 1 + i, column=c, value=v)
            if isinstance(v, (date, datetime)):
                cell.number_format = "DD-MM-YYYY"
            elif isinstance(v, float) or (c - 1) in money_cols:
                cell.number_format = "#,##0.00"
            if fill:
                cell.fill = PatternFill("solid", fgColor=fill)
            if dummy_cells and i < len(dummy_cells) and (c - 1) in dummy_cells[i]:
                cell.font = DUMMY_FONT
    for c, h in enumerate(headers, 1):
        longest = max([len(str(h))] + [len(str(r[c - 1])) for r in rows[:200] if c - 1 < len(r) and r[c - 1] is not None])
        ws.column_dimensions[get_column_letter(c)].width = min(max(10, longest + 2), 48)
    ws.freeze_panes = ws.cell(row=r0 + 1, column=1)
    if rows:
        ws.auto_filter.ref = "A%d:%s%d" % (r0, get_column_letter(len(headers)), r0 + len(rows))


def _natural(value):
    """Sort key that puts 0999 before 1000 and 1000 before 1000A."""
    return [(0, int(p), "") if p.isdecimal() else (1, 0, p.lower()) for p in re.split(r"(\d+)", str(value or "")) if p]


def _month_tab(value):
    d = parse_date(value + "-01") if value else None
    return "%s-%02d" % (MONTHS[d.month - 1], d.year % 100) if d else None


def module_export(module, user, args, filename=None):
    """Export a module's list honouring the same filters the user sees on screen."""
    dummy_cells = sheet_names = None
    if module.export_override:
        headers, rows = module.export_override(user, args)
        classes = None
    else:
        data = module.query(user, filters=args, sort=args.get("sort"), direction=args.get("dir", "asc"))
        fields = module.export_fields
        by = module.export_month_field
        if by:      # one tab per month, oldest first; rows without a date go last on their own tab
            # Months in order; inside a month keep the sort chosen on screen, else go by record number.
            if not args.get("sort") and module.export_order_field:
                data["rows"].sort(key=lambda r: _natural(r.get(module.export_order_field)))
            month = module.export_month or (lambda r: (r.get(by) or "")[:7])
            data["rows"].sort(key=lambda r: month(r) or "9999")
            sheet_names = [_month_tab(month(r)) or "No %s" % module.by_name[by].label.lower() for r in data["rows"]]
        headers = [module.export_headers.get(f.name, f.label) for f in fields]
        value = module.export_value or (lambda row, f, v: v)
        rows = [[value(row, f, row.get(f.name + "__label") if f.kind == "ref" else f.excel(row.get(f.name)))
                 for f in fields] for row in data["rows"]]
        classes = [module.row_class(r) if module.row_class else None for r in data["rows"]]
        # Mark auto-filled (dummy) cells so they export in purple, mirroring the UI.
        dummy_cells = [
            {i for i, f in enumerate(fields) if f.name in set((row.get("dummy_fields") or "").split(","))}
            for row in data["rows"]
        ]
    return xlsx_response(filename or "%s.xlsx" % module.slug, headers, rows, sheet=module.plural,
                         row_classes=classes, dummy_cells=dummy_cells, sheet_names=sheet_names)
