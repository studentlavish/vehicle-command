"""Designed report exports: shared summary numbers, PDF and Excel with charts."""
import io
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import openpyxl

import report_export as rx

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 11, 25, 9, 30, tzinfo=timezone.utc)  # 15:00 IST


def _row(plate, entry, minutes=None, camera="CAM-01"):
    out = entry + timedelta(minutes=minutes) if minutes is not None else None
    return {"vehicle_number": plate, "owner_name": "Owner & Co", "contact_number": "", "vehicle_model": "Creta",
            "entry_time": entry.isoformat(), "exit_time": out.isoformat() if out else None,
            "duration_seconds": minutes * 60 if minutes is not None else None,
            "status": "exited" if minutes is not None else "inside", "entry_camera": camera, "exit_camera": ""}


def _week_rows():
    return [
        _row("HR26AB1111", NOW - timedelta(days=1, hours=2), 10),
        _row("HR26AB1111", NOW - timedelta(days=3), 45),
        _row("HR26AB2222", NOW - timedelta(days=3, hours=1), 150, camera="CAM-02"),
        _row("HR26AB3333", NOW - timedelta(minutes=20)),  # still inside
    ]


def test_summary_numbers():
    s = rx.summarize(_week_rows(), IST, NOW - timedelta(days=7), NOW, NOW, previous_visits=2)
    k = s["kpis"]
    assert (k["visits"], k["unique_vehicles"], k["returning_vehicles"], k["still_inside"]) == (4, 3, 1, 1)
    assert k["visits_change"] == 100.0
    assert k["avg_stay"] == (10 + 45 + 150) * 60 // 3 and k["longest_stay"] == 150 * 60
    assert s["unit"] == "day" and len(s["traffic"]) == 8
    assert sum(t["entries"] for t in s["traffic"]) == 4 and sum(t["exits"] for t in s["traffic"]) == 3
    assert [b["visits"] for b in s["stay"]] == [1, 0, 1, 0, 1]
    assert s["status"] == [{"label": "Exited", "visits": 3}, {"label": "Still inside", "visits": 1}]
    assert s["cameras"][0] == {"label": "CAM-01", "entries": 3}
    assert s["top_vehicles"][0]["vehicle_number"] == "HR26AB1111" and s["top_vehicles"][0]["visits"] == 2
    # Busy hours are local time (NOW is 15:00 IST): 13:00, 15:00, 14:00 and 14:40.
    assert [s["busy_hours"][h]["entries"] for h in (13, 14, 15)] == [1, 2, 1]


def test_daily_summary_is_hourly_and_skips_empty_morning():
    start = NOW.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    s = rx.summarize([_row("HR26AB1111", NOW - timedelta(hours=2), 30)], IST, start, NOW, NOW)
    assert s["unit"] == "hour"
    assert s["traffic"][0]["label"] == "12:00"  # one empty hour before the first entry at 13:00 IST
    assert s["traffic"][1]["entries"] == 1


def test_long_ranges_group_by_week():
    s = rx.summarize(_week_rows(), IST, NOW - timedelta(days=180), NOW, NOW)
    assert s["unit"] == "week" and all(t["label"].startswith("w/c ") for t in s["traffic"])


def test_pdf_and_xlsx_build_with_and_without_data():
    for rows in (_week_rows(), []):
        s = rx.summarize(rows, IST, NOW - timedelta(days=7), NOW, NOW)
        assert rx.build_pdf(s, "Weekly report", "All vehicles").startswith(b"%PDF")
        wb = openpyxl.load_workbook(io.BytesIO(rx.build_xlsx(s, "Weekly report", "All vehicles")))
        assert wb.sheetnames == ["Summary", "Visits"]
        assert len(wb["Summary"]._charts) == 5
        assert wb["Visits"].max_row == len(rows) + 1


def _insert(db, plate, entry, minutes=None):
    doc = {"id": f"{plate}-{entry.timestamp()}", "vehicle_number": plate, "entry_time": entry.isoformat(),
           "visit_date": entry.date().isoformat(), "entry_camera": "CAM-01", "status": "active"}
    if minutes is not None:
        doc.update(exit_time=(entry + timedelta(minutes=minutes)).isoformat(), duration_seconds=minutes * 60, status="completed")
    db.visit_sessions.insert_one(doc)


def test_report_export_endpoint_formats(client, db, admin_headers):
    n = datetime.now(timezone.utc)
    _insert(db, "HR26AB1111", n - timedelta(days=2), 30)
    _insert(db, "HR26AB2222", n - timedelta(hours=1))
    db.vehicle_masters.insert_one({"vehicle_number": "HR26AB1111", "owner_name": "Asha", "phone_number": "1", "vehicle_model": "Venue"})

    r = client.get("/api/reports/export", params={"period": "weekly", "format": "pdf"}, headers=admin_headers)
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content.startswith(b"%PDF")

    r = client.get("/api/reports/export", params={"period": "weekly", "format": "xlsx"}, headers=admin_headers)
    assert r.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r.content))
    visits = wb["Visits"]
    assert visits.max_row == 3
    rows = {visits.cell(row=i, column=1).value: i for i in (2, 3)}
    assert visits.cell(row=rows["HR26AB1111"], column=2).value == "Asha"
    assert isinstance(visits.cell(row=rows["HR26AB1111"], column=5).value, datetime)
    assert visits.cell(row=rows["HR26AB2222"], column=9).value == "Inside"

    r = client.get("/api/reports/export", params={"period": "weekly", "format": "csv"}, headers=admin_headers)
    assert r.status_code == 200 and r.text.splitlines()[0].startswith("Vehicle #,Owner,Contact")

    assert client.get("/api/reports/export", params={"format": "doc"}, headers=admin_headers).status_code == 400


def test_visit_export_filters_one_vehicle(client, db, admin_headers):
    n = datetime.now(timezone.utc)
    _insert(db, "HR26AB1111", n - timedelta(days=2), 30)
    _insert(db, "HR26AB2222", n - timedelta(days=1), 15)
    r = client.get("/api/visits/export", params={"format": "xlsx", "range": "30d", "vehicle_number": "HR26AB2222"},
                   headers=admin_headers)
    assert r.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(r.content))
    assert wb["Visits"].max_row == 2 and wb["Visits"]["A2"].value == "HR26AB2222"
    assert "Vehicle HR26AB2222" in wb["Summary"]["B3"].value
    r = client.get("/api/visits/export", params={"format": "pdf", "range": "all"}, headers=admin_headers)
    assert r.status_code == 200 and r.content.startswith(b"%PDF")
