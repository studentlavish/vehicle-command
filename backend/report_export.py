"""Designed PDF and Excel exports of visit activity, with charts.

`summarize()` turns a list of visit rows (from `serialize_session_with_master`)
into the numbers and chart series both formats share. `build_pdf()` lays them
out as a branded A4 report; `build_xlsx()` writes a Summary sheet with native
Excel charts plus a filterable Visits sheet.

Colours mirror the dashboard (frontend/src/lib/theme.js): entries are the
primary blue, exits the cyan series colour, which keeps 3:1 contrast on paper.
"""
from __future__ import annotations

import io
import math
from collections import Counter
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape

BRAND = "Vasu Hyundai"

# Palette (hex without '#', shared by PDF and Excel)
C_ENTRY = "2563EB"     # entries — primary blue
C_EXIT = "0891B2"      # exits — cyan series colour
C_INSIDE = "16A34A"    # status: still inside
C_INK = "0F172A"       # primary text
C_INK2 = "475569"      # secondary text
C_MUTED = "64748B"     # captions, axis labels
C_GRID = "E2E8F0"      # grid lines, borders
C_TILE = "F8FAFC"      # tile / zebra background

STAY_BUCKETS: List[Tuple[str, int]] = [
    ("Under 15 min", 15 * 60), ("15–30 min", 30 * 60), ("30–60 min", 60 * 60),
    ("1–2 hours", 2 * 3600), ("Over 2 hours", 10 ** 12),
]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


# ---------------------------------------------------------------- helpers
def _parse(ts: Any, tz: tzinfo) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz)


def fmt_duration(seconds: Any) -> str:
    if not seconds or seconds <= 0:
        return "—"
    seconds = int(seconds)
    h, m = seconds // 3600, (seconds % 3600) // 60
    if h and m:
        return f"{h}h {m}m"
    if h:
        return f"{h}h"
    return f"{max(m, 1)}m"


def _fmt_dt(dt: Optional[datetime]) -> str:
    return dt.strftime("%d %b %Y, %H:%M") if dt else "—"


def _fmt_day(dt: datetime) -> str:
    return dt.strftime("%d %b %Y")


def _status_label(status: str) -> str:
    return "Inside" if status in ("inside", "active") else "Exited" if status in ("exited", "completed") else (status or "—").capitalize()


def _plural(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def _nice_axis(max_value: float) -> Tuple[int, int]:
    """(axis max, step) with about four integer gridlines."""
    if max_value <= 0:
        return 4, 1
    raw = max_value / 4
    mag = 10 ** math.floor(math.log10(raw)) if raw >= 1 else 1
    step = next(f * mag for f in (1, 2, 5, 10) if f * mag >= raw)
    step = max(1, int(step))
    return int(math.ceil(max_value / step) * step), step


# ---------------------------------------------------------------- numbers
def summarize(rows: List[Dict[str, Any]], tz: tzinfo, start: Optional[datetime], end: Optional[datetime],
              now: datetime, previous_visits: Optional[int] = None) -> Dict[str, Any]:
    """Everything the PDF and Excel reports show, computed once."""
    visits = []
    for r in rows:
        visits.append({**r, "_in": _parse(r.get("entry_time"), tz), "_out": _parse(r.get("exit_time"), tz)})

    entries = [v["_in"] for v in visits if v["_in"]]
    lo = start.astimezone(tz) if start else (min(entries) if entries else now.astimezone(tz))
    hi = min(end, now).astimezone(tz) if end else now.astimezone(tz)
    if hi < lo:
        hi = lo

    # Granularity of the traffic chart follows the length of the period.
    span = hi - lo
    if span <= timedelta(days=2):
        unit = "hour"
    elif span <= timedelta(days=45):
        unit = "day"
    else:
        unit = "week"

    def bucket_key(dt: datetime):
        if unit == "hour":
            return dt.replace(minute=0, second=0, microsecond=0)
        d = dt.date()
        return d - timedelta(days=d.weekday()) if unit == "week" else d

    keys: List[Any] = []
    if unit == "hour":
        k = bucket_key(lo)
        while k <= hi:
            keys.append(k)
            k = (k + timedelta(hours=1, minutes=5)).replace(minute=0)  # DST-safe step
    else:
        k = bucket_key(lo)
        last = bucket_key(hi)
        while k <= last:
            keys.append(k)
            k += timedelta(days=7 if unit == "week" else 1)

    ent_c: Counter = Counter(bucket_key(v["_in"]) for v in visits if v["_in"])
    exit_c: Counter = Counter(bucket_key(v["_out"]) for v in visits if v["_out"])

    def label(k) -> str:
        if unit == "hour":
            return k.strftime("%H:00") if len({x.date() for x in keys}) == 1 else k.strftime("%d %b %H:00")
        if unit == "week":
            return "w/c " + k.strftime("%d %b")
        return k.strftime("%a %d") if len(keys) <= 8 else k.strftime("%d %b")

    traffic = [{"label": label(k), "entries": ent_c.get(k, 0), "exits": exit_c.get(k, 0)} for k in keys]
    if unit == "hour":
        first = next((i for i, t in enumerate(traffic) if t["entries"] or t["exits"]), None)
        if first is not None:
            traffic = traffic[max(0, first - 1):]

    hours = Counter(v["_in"].hour for v in visits if v["_in"])
    busy_hours = [{"label": f"{h:02d}:00", "entries": hours.get(h, 0)} for h in range(24)]

    durations = [int(v["duration_seconds"]) for v in visits if (v.get("duration_seconds") or 0) > 0]
    stay = []
    lower = 0
    for name, upper in STAY_BUCKETS:
        stay.append({"label": name, "visits": sum(1 for d in durations if lower <= d < upper)})
        lower = upper

    inside = sum(1 for v in visits if v.get("status") in ("inside", "active"))
    status = [{"label": "Exited", "visits": len(visits) - inside}, {"label": "Still inside", "visits": inside}]

    cams = Counter((v.get("entry_camera") or "Manual / unknown") for v in visits)
    cameras = [{"label": c, "entries": n} for c, n in cams.most_common(6)]

    per_plate: Dict[str, Dict[str, Any]] = {}
    for v in visits:
        p = per_plate.setdefault(v["vehicle_number"], {"vehicle_number": v["vehicle_number"], "owner_name": v.get("owner_name") or "",
                                                       "vehicle_model": v.get("vehicle_model") or "", "visits": 0, "seconds": 0, "last": None})
        p["visits"] += 1
        p["seconds"] += int(v.get("duration_seconds") or 0)
        if v["_in"] and (p["last"] is None or v["_in"] > p["last"]):
            p["last"] = v["_in"]
    top = sorted(per_plate.values(), key=lambda p: (-p["visits"], -(p["last"].timestamp() if p["last"] else 0)))[:10]

    busiest = max(traffic, key=lambda t: t["entries"]) if traffic and any(t["entries"] for t in traffic) else None
    peak_hour = max(busy_hours, key=lambda h: h["entries"]) if hours else None

    change = None
    if previous_visits is not None:
        if previous_visits:
            change = round((len(visits) - previous_visits) / previous_visits * 100, 1)
        elif visits:
            change = 100.0

    return {
        "visits": visits,
        "period_from": lo, "period_to": hi, "unit": unit, "generated_at": now.astimezone(tz),
        "kpis": {
            "visits": len(visits),
            "visits_change": change,
            "previous_visits": previous_visits,
            "unique_vehicles": len(per_plate),
            "returning_vehicles": sum(1 for p in per_plate.values() if p["visits"] > 1),
            "still_inside": inside,
            "avg_stay": int(sum(durations) / len(durations)) if durations else 0,
            "longest_stay": max(durations) if durations else 0,
            "busiest": busiest,
            "peak_hour": peak_hour if peak_hour and peak_hour["entries"] else None,
        },
        "traffic": traffic, "busy_hours": busy_hours, "stay": stay, "status": status,
        "cameras": cameras, "top_vehicles": top,
    }


# ---------------------------------------------------------------- PDF
def build_pdf(s: Dict[str, Any], title: str, scope: str) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.platypus import (CondPageBreak, KeepTogether, Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    hx = colors.HexColor
    INK, INK2, MUTED, GRID, TILE = (hx("#" + c) for c in (C_INK, C_INK2, C_MUTED, C_GRID, C_TILE))
    ENTRY, EXIT, INSIDE = hx("#" + C_ENTRY), hx("#" + C_EXIT), hx("#" + C_INSIDE)

    page_w, page_h = A4
    margin = 16 * mm
    content_w = page_w - 2 * margin
    frame_margin = margin - 6  # platypus frames pad 6pt; keeps flowables flush with the page chrome
    k = s["kpis"]
    period = f"{_fmt_day(s['period_from'])} – {_fmt_day(s['period_to'])}"
    if _fmt_day(s["period_from"]) == _fmt_day(s["period_to"]):
        period = _fmt_day(s["period_from"])
    generated = s["generated_at"].strftime("%d %b %Y, %H:%M")
    tzname = s["generated_at"].tzname() or ""

    def style(name, size, color=INK, bold=False, leading=None, align=TA_LEFT, space_after=0):
        return ParagraphStyle(name, fontName="Helvetica-Bold" if bold else "Helvetica", fontSize=size,
                              leading=leading or size * 1.3, textColor=color, alignment=align, spaceAfter=space_after)

    st = {
        "h1": style("h1", 22, bold=True, leading=26),
        "sub": style("sub", 10, INK2),
        "h2": style("h2", 12.5, bold=True, space_after=2),
        "cap": style("cap", 8.5, MUTED, space_after=6),
        "card_t": style("card_t", 10, bold=True),
        "card_c": style("card_c", 7.5, MUTED),
        "tile_l": style("tile_l", 7.5, MUTED),
        "tile_v": style("tile_v", 15, bold=True, leading=19),
        "tile_s": style("tile_s", 7, MUTED),
        "cell": style("cell", 7.5, INK, leading=9.5),
        "cell_m": style("cell_m", 7.5, INK2, leading=9.5),
        "cell_b": style("cell_b", 7.5, INK, bold=True, leading=9.5),
        "cell_r": style("cell_r", 7.5, INK, leading=9.5, align=TA_RIGHT),
        "cell_in": style("cell_in", 7.5, INSIDE, bold=True, leading=9.5),
    }

    # -- page chrome with "Page x of y" (two-pass canvas)
    class _Canvas(rl_canvas.Canvas):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._pages = []

        def showPage(self):
            self._pages.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total = len(self._pages)
            for state in self._pages:
                self.__dict__.update(state)
                self._chrome(total)
                super().showPage()
            super().save()

        def _chrome(self, total):
            self.saveState()
            self.setFillColor(ENTRY)
            self.rect(0, page_h - 5, page_w, 5, stroke=0, fill=1)
            self.setFont("Helvetica-Bold", 9)
            self.setFillColor(INK)
            self.drawString(margin, page_h - 11 * mm, BRAND.upper())
            self.setFont("Helvetica", 8.5)
            self.setFillColor(MUTED)
            self.drawRightString(page_w - margin, page_h - 11 * mm, f"{title} · {period}")
            self.setStrokeColor(GRID)
            self.setLineWidth(0.6)
            self.line(margin, page_h - 13.5 * mm, page_w - margin, page_h - 13.5 * mm)
            self.line(margin, 12 * mm, page_w - margin, 12 * mm)
            self.setFont("Helvetica", 7.5)
            self.drawString(margin, 8 * mm, f"Generated {generated} {tzname} · Vehicle Command")
            self.drawRightString(page_w - margin, 8 * mm, f"Page {self._pageNumber} of {total}")
            self.restoreState()

    # -- building blocks
    def card(flowables: list, width: float) -> Table:
        t = Table([[f] for f in flowables], colWidths=[width])
        t.setStyle(TableStyle([
            ("BOX", (0, 0), (-1, -1), 0.6, GRID), ("ROUNDEDCORNERS", [6, 6, 6, 6]),
            ("LEFTPADDING", (0, 0), (-1, -1), 10), ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ("TOPPADDING", (0, 0), (-1, 0), 9), ("BOTTOMPADDING", (0, -1), (-1, -1), 9),
        ]))
        return t

    def side_by_side(left, right, gap=10) -> Table:
        w = (content_w - gap) / 2
        t = Table([[left, "", right]], colWidths=[w, gap, w])
        t.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), *[(p, (0, 0), (-1, -1), 0) for p in
                               ("LEFTPADDING", "RIGHTPADDING", "TOPPADDING", "BOTTOMPADDING")]]))
        return t

    def tiles(items: List[Tuple[str, str, str]]) -> Table:
        gap, n = 8, len(items)
        w = (content_w - gap * (n - 1)) / n
        cells = []
        for lab, val, sub in items:
            inner = Table([[Paragraph(escape(lab), st["tile_l"])], [Paragraph(escape(val), st["tile_v"])],
                           [Paragraph(escape(sub) or "&nbsp;", st["tile_s"])]], colWidths=[w])
            inner.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), TILE), ("BOX", (0, 0), (-1, -1), 0.6, GRID),
                ("ROUNDEDCORNERS", [6, 6, 6, 6]),
                ("LEFTPADDING", (0, 0), (-1, -1), 9), ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, 0), 8), ("BOTTOMPADDING", (0, -1), (-1, -1), 8),
            ]))
            cells += [inner, ""]
        t = Table([cells[:-1]], colWidths=[w if i % 2 == 0 else gap for i in range(2 * n - 1)])
        t.setStyle(TableStyle([*[(p, (0, 0), (-1, -1), 0) for p in ("LEFTPADDING", "RIGHTPADDING", "TOPPADDING", "BOTTOMPADDING")]]))
        return t

    def legend_row(drawing, items, y):
        from reportlab.graphics.shapes import Rect, String
        x = 0
        for name, col in items:
            drawing.add(Rect(x, y, 7, 7, fillColor=col, strokeColor=None, rx=1.5, ry=1.5))
            drawing.add(String(x + 11, y + 0.5, name, fontName="Helvetica", fontSize=7.5, fillColor=INK2))
            x += 22 + len(name) * 4.3

    def bar_chart(width, height, labels, series, show_values=True, label_every=1):
        """Vertical bars; series = [(name, colour, values)]."""
        from reportlab.graphics.charts.barcharts import VerticalBarChart
        from reportlab.graphics.shapes import Drawing
        d = Drawing(width, height)
        top_pad = 16 if len(series) > 1 else 4
        if len(series) > 1:
            legend_row(d, [(n, c) for n, c, _ in series], height - 9)
        vmax, step = _nice_axis(max((max(v) if v else 0) for _, _, v in series))
        bc = VerticalBarChart()
        bc.x, bc.y = 24, 16
        bc.width, bc.height = width - bc.x - 2, height - bc.y - top_pad - (8 if show_values else 0)
        bc.data = [list(v) for _, _, v in series]
        bc.strokeColor = None
        for i, (_, col, _) in enumerate(series):
            bc.bars[i].fillColor = col
            bc.bars[i].strokeColor = None
        bc.barWidth = 10
        bc.barSpacing = 1 if len(series) > 1 else 0
        bc.groupSpacing = 9 if len(series) > 1 else 4
        bc.valueAxis.valueMin, bc.valueAxis.valueMax, bc.valueAxis.valueStep = 0, vmax, step
        bc.valueAxis.visibleAxis = 0
        bc.valueAxis.visibleTicks = 0
        bc.valueAxis.visibleGrid = 1
        bc.valueAxis.gridStrokeColor = GRID
        bc.valueAxis.gridStrokeWidth = 0.5
        bc.valueAxis.labels.fontName = "Helvetica"
        bc.valueAxis.labels.fontSize = 7
        bc.valueAxis.labels.fillColor = MUTED
        bc.valueAxis.labelTextFormat = "%d"
        bc.categoryAxis.categoryNames = [lab if i % label_every == 0 else "" for i, lab in enumerate(labels)]
        bc.categoryAxis.strokeColor = GRID
        bc.categoryAxis.strokeWidth = 0.8
        bc.categoryAxis.visibleTicks = 0
        bc.categoryAxis.labels.fontName = "Helvetica"
        bc.categoryAxis.labels.fontSize = 7
        bc.categoryAxis.labels.fillColor = MUTED
        bc.categoryAxis.labels.dy = -3
        if show_values:
            bc.barLabelFormat = lambda v: str(int(v)) if v else ""
            bc.barLabels.fontName = "Helvetica"
            bc.barLabels.fontSize = 6.5
            bc.barLabels.fillColor = INK2
            bc.barLabels.nudge = 5
        d.add(bc)
        return d

    def hbar_chart(width, labels, values, colour, label_w=62):
        """Horizontal bars, first label on top, value printed at the end of each bar."""
        from reportlab.graphics.charts.barcharts import HorizontalBarChart
        from reportlab.graphics.shapes import Drawing
        row_h = 17
        height = row_h * max(1, len(labels)) + 8
        d = Drawing(width, height)
        vmax, step = _nice_axis(max(values or [0]) * 1.12)
        bc = HorizontalBarChart()
        bc.x, bc.y = label_w, 4
        bc.width, bc.height = width - label_w - 4, height - 6
        bc.data = [list(reversed(values))]
        bc.bars[0].fillColor = colour
        bc.bars[0].strokeColor = None
        bc.strokeColor = None
        bc.groupSpacing = 5
        bc.valueAxis.valueMin, bc.valueAxis.valueMax, bc.valueAxis.valueStep = 0, vmax, step
        bc.valueAxis.visible = 0
        bc.categoryAxis.categoryNames = list(reversed(labels))
        bc.categoryAxis.strokeColor = GRID
        bc.categoryAxis.visibleTicks = 0
        bc.categoryAxis.labels.fontName = "Helvetica"
        bc.categoryAxis.labels.fontSize = 7.5
        bc.categoryAxis.labels.fillColor = INK2
        bc.categoryAxis.labels.boxAnchor = "e"
        bc.categoryAxis.labels.dx = -4
        bc.barLabelFormat = lambda v: str(int(v))
        bc.barLabels.fontName = "Helvetica-Bold"
        bc.barLabels.fontSize = 7
        bc.barLabels.fillColor = INK
        bc.barLabels.boxAnchor = "w"
        bc.barLabels.nudge = 4
        d.add(bc)
        return d

    def donut(width, height, items):
        """items = [(name, value, colour)] — donut with total in the middle, legend on the right."""
        from reportlab.graphics.charts.piecharts import Pie
        from reportlab.graphics.shapes import Drawing, Rect, String
        d = Drawing(width, height)
        total = sum(v for _, v, _ in items)
        size = min(height - 8, width * 0.42)
        pie = Pie()
        pie.x, pie.y, pie.width, pie.height = 4, (height - size) / 2, size, size
        pie.data = [v for _, v, _ in items] if total else [1]
        pie.labels = None
        pie.innerRadiusFraction = 0.62
        pie.startAngle, pie.direction = 90, "clockwise"
        pie.slices.strokeColor = colors.white
        pie.slices.strokeWidth = 1.5
        for i, (_, _, col) in enumerate(items if total else [("", 0, GRID)]):
            pie.slices[i].fillColor = col
        d.add(pie)
        cx, cy = pie.x + size / 2, pie.y + size / 2
        d.add(String(cx, cy - 1, f"{total:,}", fontName="Helvetica-Bold", fontSize=15, fillColor=INK, textAnchor="middle"))
        d.add(String(cx, cy - 11, "visits", fontName="Helvetica", fontSize=7, fillColor=MUTED, textAnchor="middle"))
        lx, ly = pie.x + size + 16, cy + 8 * len(items) - 6
        for name, v, col in items:
            d.add(Rect(lx, ly, 7, 7, fillColor=col, strokeColor=None, rx=1.5, ry=1.5))
            d.add(String(lx + 11, ly + 0.5, name, fontName="Helvetica", fontSize=8, fillColor=INK2))
            pct = f"{round(v / total * 100)}%" if total else "—"
            d.add(String(lx + 11, ly - 10, f"{v:,}  ·  {pct}", fontName="Helvetica-Bold", fontSize=8, fillColor=INK))
            ly -= 28
        return d

    def data_table(header, body, widths, align_right=(), style_rows=None):
        t = Table([header] + body, colWidths=widths, repeatRows=1)
        cmds = [
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, 0), 7.5),
            ("TEXTCOLOR", (0, 0), (-1, 0), INK2), ("BACKGROUND", (0, 0), (-1, 0), TILE),
            ("LINEBELOW", (0, 0), (-1, 0), 0.8, GRID), ("LINEBELOW", (0, 1), (-1, -1), 0.4, GRID),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ]
        for c in align_right:
            cmds.append(("ALIGN", (c, 0), (c, -1), "RIGHT"))
        t.setStyle(TableStyle(cmds + (style_rows or [])))
        return t

    # -- content
    els: list = [Spacer(1, 2 * mm), Paragraph(escape(title), st["h1"]),
                 Paragraph(escape(f"{period} · {scope}"), st["sub"]), Spacer(1, 6 * mm)]

    if k["visits_change"] is None:
        visits_sub = ""
    else:
        arrow = "+" if k["visits_change"] > 0 else ""
        visits_sub = f"{arrow}{k['visits_change']:g}% vs prior period"
    busiest = k["busiest"]
    peak = k["peak_hour"]
    if s["unit"] == "hour":
        busy_tile = ("Peak hour", peak["label"] if peak else "—", _plural(peak["entries"], "entry", "entries") if peak else "")
    else:
        busy_tile = ("Busiest " + s["unit"], busiest["label"] if busiest else "—", _plural(busiest["entries"], "entry", "entries") if busiest else "")
    els += [
        tiles([("Visits", f"{k['visits']:,}", visits_sub),
               ("Unique vehicles", f"{k['unique_vehicles']:,}", f"{k['returning_vehicles']} came back" if k["returning_vehicles"] else "none came back"),
               ("Still inside", f"{k['still_inside']:,}", "no exit recorded yet"),
               ("Average stay", fmt_duration(k["avg_stay"]), f"longest {fmt_duration(k['longest_stay'])}" if k["longest_stay"] else ""),
               busy_tile]),
        Spacer(1, 4 * mm),
    ]

    if not s["visits"]:
        els += [Spacer(1, 10 * mm), card([Paragraph("No visits in this period", st["card_t"]),
                                          Paragraph("Charts and the visit log appear here once vehicles are recorded.", st["card_c"])], content_w)]
        buf = io.BytesIO()
        SimpleDocTemplate(buf, pagesize=A4, leftMargin=frame_margin, rightMargin=frame_margin, topMargin=20 * mm,
                          bottomMargin=18 * mm, title=title, author=BRAND).build(els, canvasmaker=_Canvas)
        return buf.getvalue()

    inner_full = content_w - 20
    half = (content_w - 10) / 2
    inner_half = half - 20

    # 1. Entries and exits over time
    tr = s["traffic"]
    n = len(tr)
    traffic_caption = {"hour": "Per hour", "day": "Per day", "week": "Per week (week commencing)"}[s["unit"]]
    els.append(card([
        Paragraph("Entries and exits", st["card_t"]),
        Paragraph(f"{traffic_caption} · {sum(t['entries'] for t in tr)} entries, {sum(t['exits'] for t in tr)} exits", st["card_c"]),
        Spacer(1, 4),
        bar_chart(inner_full, 150, [t["label"] for t in tr],
                  [("Entries", ENTRY, [t["entries"] for t in tr]), ("Exits", EXIT, [t["exits"] for t in tr])],
                  show_values=n <= 16, label_every=max(1, math.ceil(n / (12 if s["unit"] != "hour" else 8)))),
    ], content_w))
    els.append(Spacer(1, 4 * mm))

    # 2. Busy hours + length of stay
    stay = s["stay"]
    stay_card = card([Paragraph("Length of stay", st["card_t"]),
                      Paragraph(f"Completed visits · average {fmt_duration(k['avg_stay'])}", st["card_c"]), Spacer(1, 4),
                      hbar_chart(inner_half, [b["label"] for b in stay], [b["visits"] for b in stay], ENTRY)], half)
    cams = s["cameras"]
    cam_card = card([Paragraph("Entries by camera", st["card_t"]), Paragraph("Where vehicles were first seen", st["card_c"]),
                     Spacer(1, 4), hbar_chart(inner_half, [c["label"][:14] for c in cams], [c["entries"] for c in cams], EXIT, label_w=70)], half)
    if s["unit"] == "hour":
        # The hourly traffic chart already shows the busy hours, and "Still inside" is a tile.
        els += [side_by_side(stay_card, cam_card), Spacer(1, 6 * mm)]
    else:
        bh = s["busy_hours"]
        busy_card = card([Paragraph("Busy hours", st["card_t"]),
                          Paragraph(f"Entries by hour of day · peak {peak['label'] if peak else '—'}", st["card_c"]), Spacer(1, 4),
                          bar_chart(inner_half, 100, [h["label"][:2] for h in bh],
                                    [("Entries", ENTRY, [h["entries"] for h in bh])], show_values=False, label_every=3)], half)
        st_items = [(it["label"], it["visits"], ENTRY if it["label"] == "Exited" else INSIDE) for it in s["status"]]
        status_card = card([Paragraph("Visit status", st["card_t"]), Paragraph("Exited vs still inside", st["card_c"]),
                            Spacer(1, 4), donut(inner_half, 100, st_items)], half)
        els += [side_by_side(busy_card, stay_card), Spacer(1, 4 * mm),
                CondPageBreak(60 * mm), side_by_side(status_card, cam_card), Spacer(1, 6 * mm)]

    # 4. Most frequent vehicles
    top = [p for p in s["top_vehicles"] if p["visits"] > 1]  # nothing to rank when every car came once
    if top:
        body = [[Paragraph(escape(p["vehicle_number"]), st["cell_b"]), Paragraph(escape(p["owner_name"] or "—"), st["cell"]),
                 Paragraph(escape(p["vehicle_model"] or "—"), st["cell_m"]), Paragraph(str(p["visits"]), st["cell_r"]),
                 Paragraph(fmt_duration(p["seconds"]), st["cell_r"]), Paragraph(_fmt_dt(p["last"]), st["cell_m"])] for p in top]
        w = [30 * mm, 42 * mm, 34 * mm, 16 * mm, 22 * mm, content_w - 144 * mm]
        els.append(KeepTogether([Paragraph("Most frequent vehicles", st["h2"]),
                                 Paragraph("Top 10 by number of visits in this period", st["cap"]),
                                 data_table(["Vehicle", "Owner", "Model", "Visits", "Total time", "Last seen"], body, w,
                                            align_right=(3, 4))]))

    # 5. Visit log
    els += [Spacer(1, 6 * mm), CondPageBreak(70 * mm), Paragraph("Visit log", st["h2"]),
            Paragraph(f"All {len(s['visits']):,} visits, newest first · times in {tzname}", st["cap"])]
    w = [27 * mm, 36 * mm, 28 * mm, 29 * mm, 29 * mm, 15 * mm, content_w - 164 * mm]
    rows = s["visits"]
    for start_i in range(0, len(rows), 400):  # chunks keep layout fast on big exports
        body, extra = [], []
        for j, v in enumerate(rows[start_i:start_i + 400], start=1):
            lab = _status_label(v.get("status"))
            body.append([Paragraph(escape(v["vehicle_number"]), st["cell_b"]), Paragraph(escape(v.get("owner_name") or "—"), st["cell"]),
                         Paragraph(escape(v.get("vehicle_model") or "—"), st["cell_m"]), Paragraph(_fmt_dt(v["_in"]), st["cell_m"]),
                         Paragraph(_fmt_dt(v["_out"]), st["cell_m"]), Paragraph(fmt_duration(v.get("duration_seconds")), st["cell_r"]),
                         Paragraph(lab, st["cell_in"] if lab == "Inside" else st["cell_m"])])
            if j % 2 == 0:
                extra.append(("BACKGROUND", (0, j), (-1, j), TILE))
        t = data_table(["Vehicle", "Owner", "Model", "Entry", "Exit", "Stay", "Status"], body, w, align_right=(5,),
                       style_rows=extra)
        els.append(t)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=frame_margin, rightMargin=frame_margin, topMargin=20 * mm,
                            bottomMargin=18 * mm, title=f"{title} — {period}", author=BRAND)
    doc.build(els, canvasmaker=_Canvas)
    return buf.getvalue()


# ---------------------------------------------------------------- Excel
def build_xlsx(s: Dict[str, Any], title: str, scope: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, PieChart, Reference
    from openpyxl.chart.label import DataLabelList
    from openpyxl.chart.series import DataPoint
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    k = s["kpis"]
    tzname = s["generated_at"].tzname() or ""
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws.sheet_view.showGridLines = False

    f_title = Font(name="Calibri", size=18, bold=True, color=C_INK)
    f_sub = Font(name="Calibri", size=10, color=C_MUTED)
    f_h = Font(name="Calibri", size=12, bold=True, color=C_INK)
    f_lab = Font(name="Calibri", size=9, color=C_MUTED)
    f_th = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    fill_th = PatternFill("solid", fgColor=C_ENTRY)
    fill_tile = PatternFill("solid", fgColor=C_TILE)
    line = Side(style="thin", color=C_GRID)
    box = Border(left=line, right=line, top=line, bottom=line)

    widths = {"A": 2, "B": 22, "C": 14, "D": 14, "E": 3}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    for col in range(6, 16):
        ws.column_dimensions[get_column_letter(col)].width = 11

    ws["B1"] = BRAND.upper()
    ws["B1"].font = Font(name="Calibri", size=9, bold=True, color=C_ENTRY)
    ws["B2"] = title
    ws["B2"].font = f_title
    ws.row_dimensions[2].height = 26
    ws["B3"] = (f"{_fmt_day(s['period_from'])} – {_fmt_day(s['period_to'])} · {scope} · "
                f"generated {s['generated_at'].strftime('%d %b %Y, %H:%M')} {tzname}")
    ws["B3"].font = f_sub

    # Key figures: label | value | note
    change = "" if k["visits_change"] is None else f"{'+' if k['visits_change'] > 0 else ''}{k['visits_change']:g}% vs prior period ({k['previous_visits']})"
    busiest, peak = k["busiest"], k["peak_hour"]
    figures = [
        ("Visits", k["visits"], change),
        ("Unique vehicles", k["unique_vehicles"], f"{k['returning_vehicles']} came back" if k["returning_vehicles"] else ""),
        ("Still inside", k["still_inside"], "no exit recorded yet"),
        ("Average stay", fmt_duration(k["avg_stay"]), f"longest {fmt_duration(k['longest_stay'])}" if k["longest_stay"] else ""),
        ("Busiest " + s["unit"], busiest["label"] if busiest else "—", _plural(busiest["entries"], "entry", "entries") if busiest else ""),
        ("Peak hour", peak["label"] if peak else "—", _plural(peak["entries"], "entry", "entries") if peak else ""),
    ]
    ws.cell(row=5, column=2, value="Key figures").font = f_h
    for i, (lab, val, note) in enumerate(figures):
        r = 6 + i
        for c in (2, 3, 4):
            ws.cell(row=r, column=c).fill = fill_tile
            ws.cell(row=r, column=c).border = Border(bottom=line)
        ws.cell(row=r, column=2, value=lab).font = Font(name="Calibri", size=10, color=C_INK2)
        v = ws.cell(row=r, column=3, value=val)
        v.font = Font(name="Calibri", size=12, bold=True, color=C_INK)
        v.alignment = Alignment(horizontal="right")
        ws.cell(row=r, column=4, value=note).font = f_lab
        ws.row_dimensions[r].height = 18
    ws.column_dimensions["D"].width = 26

    def write_table(r0: int, heading: str, header: List[str], data: List[List[Any]]) -> Tuple[int, int]:
        ws.cell(row=r0, column=2, value=heading).font = f_h
        for i, h in enumerate(header):
            c = ws.cell(row=r0 + 1, column=2 + i, value=h)
            c.font, c.fill, c.border = f_th, fill_th, box
        for j, row in enumerate(data):
            for i, val in enumerate(row):
                c = ws.cell(row=r0 + 2 + j, column=2 + i, value=val)
                c.border = box
                c.font = Font(name="Calibri", size=10, color=C_INK)
                if j % 2:
                    c.fill = fill_tile
        return r0 + 1, r0 + 1 + len(data)

    def style_bar(ch, colours):
        ch.style = 10
        if len(colours) > 1:
            ch.legend.position = "t"
        else:
            ch.legend = None
        ch.y_axis.majorGridlines.spPr = None
        ch.y_axis.delete = False
        ch.x_axis.delete = False
        ch.y_axis.numFmt = "0"
        ch.gapWidth = 60
        ch.overlap = -10
        for ser, col in zip(ch.series, colours):
            ser.graphicalProperties.solidFill = col
            ser.graphicalProperties.line.noFill = True

    row = 14
    # 1. Traffic
    tr = s["traffic"]
    hdr, last = write_table(row, "Entries and exits", ["Period", "Entries", "Exits"],
                            [[t["label"], t["entries"], t["exits"]] for t in tr])
    ch = BarChart()
    ch.type = "col"
    ch.title = None
    ch.add_data(Reference(ws, min_col=3, max_col=4, min_row=hdr, max_row=last), titles_from_data=True)
    ch.set_categories(Reference(ws, min_col=2, min_row=hdr + 1, max_row=last))
    style_bar(ch, [C_ENTRY, C_EXIT])
    if len(tr) <= 16:
        ch.dataLabels = DataLabelList()
        ch.dataLabels.showVal = True
    ch.width, ch.height = 22, 8
    ws.add_chart(ch, f"F{row}")
    row = max(last, row + 16) + 3

    # 2. Busy hours
    bh = s["busy_hours"]
    hdr, last = write_table(row, "Busy hours", ["Hour", "Entries"], [[h["label"], h["entries"]] for h in bh])
    ch = BarChart()
    ch.type = "col"
    ch.add_data(Reference(ws, min_col=3, min_row=hdr, max_row=last), titles_from_data=True)
    ch.set_categories(Reference(ws, min_col=2, min_row=hdr + 1, max_row=last))
    style_bar(ch, [C_ENTRY])
    ch.width, ch.height = 22, 8
    ws.add_chart(ch, f"F{row}")
    row = max(last, row + 16) + 3

    # 3. Length of stay
    stay = s["stay"]
    hdr, last = write_table(row, "Length of stay", ["Stay", "Visits"], [[b["label"], b["visits"]] for b in stay])
    ch = BarChart()
    ch.type = "bar"
    ch.add_data(Reference(ws, min_col=3, min_row=hdr, max_row=last), titles_from_data=True)
    ch.set_categories(Reference(ws, min_col=2, min_row=hdr + 1, max_row=last))
    style_bar(ch, [C_ENTRY])
    ch.x_axis.scaling.orientation = "maxMin"  # first bucket on top
    ch.dataLabels = DataLabelList()
    ch.dataLabels.showVal = True
    ch.width, ch.height = 14, 6.5
    ws.add_chart(ch, f"F{row}")
    row = max(last, row + 13) + 3

    # 4. Status
    stt = s["status"]
    hdr, last = write_table(row, "Visit status", ["Status", "Visits"], [[it["label"], it["visits"]] for it in stt])
    pie = PieChart()
    pie.add_data(Reference(ws, min_col=3, min_row=hdr, max_row=last), titles_from_data=True)
    pie.set_categories(Reference(ws, min_col=2, min_row=hdr + 1, max_row=last))
    for i, col in enumerate([C_ENTRY, C_INSIDE]):
        pt = DataPoint(idx=i)
        pt.graphicalProperties.solidFill = col
        pt.graphicalProperties.line.solidFill = "FFFFFF"
        pie.series[0].dPt.append(pt)
    pie.dataLabels = DataLabelList()
    pie.dataLabels.showPercent = True
    pie.legend.position = "r"
    pie.width, pie.height = 12, 6.5
    ws.add_chart(pie, f"F{row}")
    row = max(last, row + 13) + 3

    # 5. Cameras
    cams = s["cameras"] or [{"label": "—", "entries": 0}]
    hdr, last = write_table(row, "Entries by camera", ["Camera", "Entries"], [[c["label"], c["entries"]] for c in cams])
    ch = BarChart()
    ch.type = "bar"
    ch.add_data(Reference(ws, min_col=3, min_row=hdr, max_row=last), titles_from_data=True)
    ch.set_categories(Reference(ws, min_col=2, min_row=hdr + 1, max_row=last))
    style_bar(ch, [C_EXIT])
    ch.x_axis.scaling.orientation = "maxMin"
    ch.dataLabels = DataLabelList()
    ch.dataLabels.showVal = True
    ch.width, ch.height = 14, 6.5
    ws.add_chart(ch, f"F{row}")
    row = max(last, row + 13) + 3

    # 6. Top vehicles
    top = s["top_vehicles"]
    if top:
        ws.column_dimensions["E"].width = 3
        write_table(row, "Most frequent vehicles", ["Vehicle", "Visits", "Total time"],
                    [[p["vehicle_number"], p["visits"], fmt_duration(p["seconds"])] for p in top])

    # ---- Visits sheet
    wv = wb.create_sheet("Visits")
    cols = [("Vehicle #", 14), ("Owner", 22), ("Contact", 15), ("Model", 16), (f"Entry ({tzname})", 18), (f"Exit ({tzname})", 18),
            ("Stay", 10), ("Stay (min)", 10), ("Status", 10), ("Entry camera", 15), ("Exit camera", 15)]
    for i, (name, w) in enumerate(cols, start=1):
        c = wv.cell(row=1, column=i, value=name)
        c.font, c.fill = f_th, fill_th
        c.alignment = Alignment(vertical="center")
        wv.column_dimensions[get_column_letter(i)].width = w
    wv.row_dimensions[1].height = 20
    for r, v in enumerate(s["visits"], start=2):
        secs = v.get("duration_seconds") or 0
        vals = [v["vehicle_number"], v.get("owner_name") or "", v.get("contact_number") or "", v.get("vehicle_model") or "",
                v["_in"].replace(tzinfo=None) if v["_in"] else None, v["_out"].replace(tzinfo=None) if v["_out"] else None,
                fmt_duration(secs), round(secs / 60) if secs > 0 else None, _status_label(v.get("status")),
                v.get("entry_camera") or "", v.get("exit_camera") or ""]
        for i, val in enumerate(vals, start=1):
            c = wv.cell(row=r, column=i, value=val)
            if i in (5, 6):
                c.number_format = "dd mmm yyyy hh:mm"
        if vals[8] == "Inside":
            wv.cell(row=r, column=9).font = Font(bold=True, color=C_INSIDE)
    wv.freeze_panes = "B2"
    if s["visits"]:
        tbl = Table(displayName="Visits", ref=f"A1:{get_column_letter(len(cols))}{len(s['visits']) + 1}")
        tbl.tableStyleInfo = TableStyleInfo(name="TableStyleLight9", showRowStripes=True)
        wv.add_table(tbl)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
