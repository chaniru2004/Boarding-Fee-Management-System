from __future__ import annotations

import base64
import csv
import hmac
import io
import os
import re
import ssl
import urllib.parse
import zipfile

from datetime import date, datetime

from decimal import Decimal, ROUND_HALF_UP

from pathlib import Path

import pg8000.dbapi
from PIL import Image, ImageOps, UnidentifiedImageError

try:
    import scramp

    _orig_scram_init = scramp.ScramClient.__init__

    def _patched_scram_init(self, mechanisms, username, password, channel_binding=None, *args, **kwargs):
        try:
            return _orig_scram_init(
                self, mechanisms, username, password, channel_binding=channel_binding, *args, **kwargs
            )
        except Exception as exc:
            if "peer certificate" in str(exc).lower() and "SCRAM-SHA-256" in mechanisms:
                fallback_mechs = [m for m in mechanisms if not m.endswith("-PLUS")]
                return _orig_scram_init(
                    self, fallback_mechs, username, password, channel_binding=None, *args, **kwargs
                )
            raise

    scramp.ScramClient.__init__ = _patched_scram_init
except ImportError:
    pass

from flask import Flask, flash, g, redirect, render_template, request, send_file, session, url_for

BASE_DIR = Path(__file__).resolve().parent

env_file = BASE_DIR / ".env"
if env_file.exists():
    with open(env_file, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'").strip('"'))

DATABASE_URL = os.environ.get("DATABASE_URL")

PAYMENT_METHODS = ("Cash", "Bank Transfer", "Online/Mobile Transfer", "Other")
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "Admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "Chan@123")
MAX_RESIDENT_PHOTO_BYTES = 2 * 1024 * 1024
MAX_RESIDENT_UPLOAD_BYTES = 12 * 1024 * 1024
ALLOWED_RESIDENT_PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


def normalize_photo_orientation(photo_data: str | None) -> str | None:
    """Apply EXIF orientation to a base64 data URL image if needed."""
    if not photo_data or not isinstance(photo_data, str) or ";base64," not in photo_data:
        return photo_data
    try:
        header, b64_payload = photo_data.split(";base64,", 1)
        raw_bytes = base64.b64decode(b64_payload)
        with Image.open(io.BytesIO(raw_bytes)) as img:
            exif = img.getexif()
            orientation = exif.get(274, 1) if exif else 1
            if orientation == 1:
                return photo_data
            transposed = ImageOps.exif_transpose(img)
            out = io.BytesIO()
            fmt = "PNG" if "png" in header.lower() else "JPEG"
            if fmt == "JPEG" and transposed.mode not in ("RGB", "L"):
                transposed = transposed.convert("RGB")
            transposed.save(out, format=fmt, quality=88, optimize=True)
            mime = "image/png" if fmt == "PNG" else "image/jpeg"
            return f"data:{mime};base64,{base64.b64encode(out.getvalue()).decode('ascii')}"
    except Exception:
        return photo_data


def resident_photo_from_upload(file_storage):
    """Return a data URL, fixing EXIF orientation and compressing oversized photos."""
    if not file_storage or not file_storage.filename:
        return None
    content_type = (file_storage.mimetype or "").lower()
    if content_type not in ALLOWED_RESIDENT_PHOTO_TYPES:
        raise ValueError("Please upload a JPG, PNG, WEBP, or GIF image.")
    photo_bytes = file_storage.read(MAX_RESIDENT_UPLOAD_BYTES + 1)
    if len(photo_bytes) > MAX_RESIDENT_UPLOAD_BYTES:
        raise ValueError("Resident photos must be 12 MB or smaller before compression.")
    if not photo_bytes:
        return None
    try:
        with Image.open(io.BytesIO(photo_bytes)) as image:
            exif = image.getexif()
            orientation = exif.get(274, 1) if exif else 1
            needs_reencode = len(photo_bytes) > MAX_RESIDENT_PHOTO_BYTES or orientation != 1
            if needs_reencode:
                image = ImageOps.exif_transpose(image)
                if image.mode not in ("RGB", "L"):
                    image = image.convert("RGB")
                compressed = io.BytesIO()
                compressed_photo = None
                for max_dimension in (1600, 1280, 1024, 800):
                    copy_img = image.copy()
                    copy_img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
                    for quality in range(85, 35, -5):
                        compressed.seek(0)
                        compressed.truncate(0)
                        copy_img.save(compressed, format="JPEG", quality=quality, optimize=True)
                        if compressed.tell() <= MAX_RESIDENT_PHOTO_BYTES:
                            compressed_photo = compressed.getvalue()
                            break
                    if compressed_photo is not None:
                        break
                if compressed_photo is None:
                    raise ValueError("This image could not be compressed below 2 MB.")
                photo_bytes = compressed_photo
                content_type = "image/jpeg"
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("The uploaded file is not a valid image.") from exc
    return f"data:{content_type};base64,{base64.b64encode(photo_bytes).decode('ascii')}"

def create_app(test_config: dict | None = None) -> Flask:

    app = Flask(__name__)

    app.config.from_mapping(

        SECRET_KEY=os.environ.get("SECRET_KEY", "change-this-secret-key"),

        DATABASE_URL=DATABASE_URL,

    )

    if test_config:

        app.config.update(test_config)

    @app.before_request

    def before_request() -> None:

        g.db = get_db()

        if request.path.startswith("/admin") and request.endpoint != "admin_login":

            if not session.get("admin_logged_in"):

                return redirect(url_for("admin_login", next=request.full_path.rstrip("?")))

    @app.teardown_appcontext

    def close_db(error: Exception | None = None) -> None:

        db = g.pop("db", None)

        if db is not None:

            db.close()

    @app.context_processor

    def inject_helpers() -> dict:

        return {

            "money": money,

            "today": date.today().isoformat(),

            "payment_methods": PAYMENT_METHODS,

            "format_month": format_month_label,

            "month_options": get_month_options(),

            "current_month": current_month(),

            "admin_username": session.get("admin_username"),

        }

    @app.route("/")

    def client_details():

        status_filter = (request.args.get("status") or "").strip()

        search_query = (request.args.get("q") or "").strip()

        month = (request.args.get("month") or current_month()).strip()

        if month != "all" and re.match(r"^\d{4}-\d{2}$", month):

            ensure_monthly_fees(month)

            refresh_all_statuses(month)

        if month == "all":

            month_totals = g.db.execute(

                """

                SELECT

                    COALESCE(SUM(GREATEST(mf.amount_due - mf.amount_paid, 0)), 0) AS due,

                    COALESCE(SUM(mf.amount_paid), 0) AS paid,

                    COALESCE(SUM(mf.balance), 0) AS balance

                FROM monthly_fees mf

                JOIN residents r ON r.id = mf.resident_id

                WHERE NOT (

                    r.status = 'Left'

                    AND r.left_date IS NOT NULL

                    AND mf.month != 'Admission'

                    AND mf.month > to_char(r.left_date, 'YYYY-MM')

                )

                """

            ).fetchone()

        else:

            month_totals = g.db.execute(

                """

                SELECT

                    COALESCE(SUM(GREATEST(mf.amount_due - mf.amount_paid, 0)), 0) AS due,

                    COALESCE(SUM(mf.amount_paid), 0) AS paid,

                    COALESCE(SUM(mf.balance), 0) AS balance

                FROM monthly_fees mf

                JOIN residents r ON r.id = mf.resident_id

                WHERE mf.month = %s

                  AND NOT (

                      r.status = 'Left'

                      AND r.left_date IS NOT NULL

                      AND mf.month != 'Admission'

                      AND mf.month > to_char(r.left_date, 'YYYY-MM')

                  )

                """,

                (month,),

            ).fetchone()

        residents_rows = g.db.execute(

            """

            SELECT r.*,

                   rooms.room_number,

                   rooms.floor AS room_floor,

                   prev_rooms.room_number AS previous_room_number

            FROM residents r

            LEFT JOIN rooms ON rooms.id = r.room_id

            LEFT JOIN rooms prev_rooms ON prev_rooms.id = r.previous_room_id

            ORDER BY

                CASE r.status

                    WHEN 'Active' THEN 0

                    WHEN 'Soon to Arrive' THEN 1

                    WHEN 'Left' THEN 2

                    ELSE 3

                END,

                LOWER(r.full_name) ASC

            """

        ).fetchall()

        all_fees = g.db.execute(

            """

            SELECT * FROM monthly_fees

            ORDER BY CASE WHEN month = 'Admission' THEN 0 ELSE 1 END, month DESC

            """

        ).fetchall()

        all_payments = g.db.execute(

            """

            SELECT p.*, mf.resident_id, mf.month

            FROM payments p

            JOIN monthly_fees mf ON mf.id = p.monthly_fee_id

            ORDER BY p.payment_date DESC, p.created_at DESC

            """

        ).fetchall()

        fees_by_resident: dict[int, list[dict]] = {}

        for fee in all_fees:

            fees_by_resident.setdefault(fee["resident_id"], []).append(fee)

        payments_by_resident: dict[int, list[dict]] = {}

        for payment in all_payments:

            payments_by_resident.setdefault(payment["resident_id"], []).append(payment)

        counts = {

            "total": len(residents_rows),

            "active": 0,

            "soon": 0,

            "left": 0,

            "other": 0,

        }

        profiles = []

        q_lower = search_query.lower()

        for r in residents_rows:

            r_status = r["status"] or "Active"

            if r_status == "Active":

                counts["active"] += 1

            elif r_status == "Soon to Arrive":

                counts["soon"] += 1

            elif r_status == "Left":

                counts["left"] += 1

            else:

                counts["other"] += 1

            if status_filter and r_status != status_filter:

                continue

            if q_lower:

                haystack = " ".join(

                    str(v or "")

                    for v in (

                        r["full_name"],

                        r["room_number"],

                        r["previous_room_number"],

                        r["nic"],

                        r["phone"],

                        r["faculty"],

                        r_status,

                    )

                ).lower()

                if q_lower not in haystack:

                    continue

            r_fees = []

            for f in fees_by_resident.get(r["id"], []):

                f_copy = dict(f)

                f_due = Decimal(str(f_copy.get("amount_due") or 0))

                f_paid = Decimal(str(f_copy.get("amount_paid") or 0))

                f_copy["remaining_due"] = max(f_due - f_paid, Decimal("0"))

                r_fees.append(f_copy)

            r_payments = payments_by_resident.get(r["id"], [])

            if r.get("photo_data"):

                r = dict(r)

                r["photo_data"] = normalize_photo_orientation(r["photo_data"])

            total_due = sum((f["remaining_due"] for f in r_fees), Decimal("0"))

            total_paid = sum((Decimal(str(f["amount_paid"] or 0)) for f in r_fees), Decimal("0"))

            total_balance = sum((Decimal(str(f["balance"] or 0)) for f in r_fees), Decimal("0"))

            if month == "all":

                display_due = total_due

                display_paid = total_paid

                display_balance = total_balance

            else:

                month_fees = [f for f in r_fees if f["month"] == month]

                display_due = sum((f["remaining_due"] for f in month_fees), Decimal("0"))

                display_paid = sum((Decimal(str(f["amount_paid"] or 0)) for f in month_fees), Decimal("0"))

                display_balance = sum((Decimal(str(f["balance"] or 0)) for f in month_fees), Decimal("0"))

            current_fee = next((f for f in r_fees if f["month"] == month), None)

            profiles.append(

                {

                    "resident": r,

                    "fees": r_fees,

                    "payments": r_payments,

                    "total_due": total_due,

                    "total_paid": total_paid,

                    "total_balance": total_balance,

                    "display_due": display_due,

                    "display_paid": display_paid,

                    "display_balance": display_balance,

                    "current_fee": current_fee,

                }

            )

        return render_template(

            "client_view.html",

            profiles=profiles,

            counts=counts,

            month_totals=month_totals,

            status_filter=status_filter,

            search_query=search_query,

            month=month,

            client_month_options=get_month_options(selected_month=month),

        )

    @app.route("/login")

    def login_redirect():

        return redirect(url_for("admin_login"))

    @app.route("/admin/login", methods=["GET", "POST"])

    def admin_login():

        if session.get("admin_logged_in"):

            return redirect(url_for("dashboard"))

        error = None

        next_url = request.args.get("next") or request.form.get("next") or ""

        if request.method == "POST":

            username = (request.form.get("username") or "").strip()

            password = request.form.get("password") or ""

            expected_user = app.config.get("ADMIN_USERNAME", ADMIN_USERNAME)

            expected_pass = app.config.get("ADMIN_PASSWORD", ADMIN_PASSWORD)

            if hmac.compare_digest(username, expected_user) and hmac.compare_digest(password, expected_pass):

                session["admin_logged_in"] = True

                session["admin_username"] = expected_user

                flash("Signed in to Admin Panel.", "success")

                if next_url and next_url.startswith("/admin"):

                    return redirect(next_url)

                return redirect(url_for("dashboard"))

            error = "Invalid username or password."

        return render_template("login.html", error=error, next_url=next_url)

    @app.route("/admin/logout", methods=["POST", "GET"])

    def admin_logout():

        session.pop("admin_logged_in", None)

        session.pop("admin_username", None)

        flash("You have been signed out.", "info")

        return redirect(url_for("admin_login"))

    @app.route("/admin")

    @app.route("/admin/")

    def dashboard():

        month = request.args.get("month") or current_month()

        ensure_monthly_fees(month)

        refresh_all_statuses(month)

        totals = g.db.execute(

            """

            SELECT

                COUNT(*) AS count,

                COALESCE(SUM(mf.amount_due), 0) AS due,

                COALESCE(SUM(mf.amount_paid), 0) AS paid,

                COALESCE(SUM(mf.balance), 0) AS balance

            FROM monthly_fees mf

            JOIN residents r ON r.id = mf.resident_id

            WHERE mf.month = %s
              AND NOT (
                  r.status = 'Left'
                  AND r.left_date IS NOT NULL
                  AND mf.month != 'Admission'
                  AND mf.month > to_char(r.left_date, 'YYYY-MM')
              )

            """,

            (month,),

        ).fetchone()

        statuses = g.db.execute(

            """
            SELECT mf.status, COUNT(*) AS count
            FROM monthly_fees mf
            JOIN residents r ON r.id = mf.resident_id
            WHERE mf.month = %s
              AND NOT (
                  r.status = 'Left'
                  AND r.left_date IS NOT NULL
                  AND mf.month != 'Admission'
                  AND mf.month > to_char(r.left_date, 'YYYY-MM')
              )
            GROUP BY mf.status
            """,

            (month,),

        ).fetchall()

        recent_payments = g.db.execute(

            """

            SELECT p.*, COALESCE(p.payment_month, mf.month) AS payment_month, r.full_name, mf.month

            FROM payments p

            JOIN monthly_fees mf ON mf.id = p.monthly_fee_id

            JOIN residents r ON r.id = mf.resident_id

            ORDER BY p.created_at DESC

            LIMIT 8

            """

        ).fetchall()

        breakdown = collection_breakdown(month)

        fees = fee_rows(month)

        return render_template(

            "dashboard.html",

            active="dashboard",

            month=month,

            totals=totals,

            statuses={row["status"]: row["count"] for row in statuses},

            recent_payments=recent_payments,

            breakdown=breakdown,

            fees=fees,

        )

    @app.route("/admin/residents", methods=["GET", "POST"])

    def residents():

        if request.method == "POST":
            try:
                resident_photo = resident_photo_from_upload(request.files.get("resident_photo"))
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("residents"))
            status = request.form.get("status", "Active")
            room_id = value_or_none(request.form.get("room_id"))
            previous_room_id = None
            left_date = None
            if status == "Left":
                previous_room_id = room_id
                room_id = None
                left_date = request.form.get("left_date") or date.today().isoformat()
            elif status == "Not Coming":
                previous_room_id = room_id
                room_id = None
                left_date = None

            joined_date = request.form.get("joined_date") or None
            expected_arrival_date = request.form.get("expected_arrival_date") or None
            if status == "Active" and not joined_date:
                joined_date = date.today().isoformat()
            elif status == "Soon to Arrive" and not expected_arrival_date and joined_date:
                expected_arrival_date = joined_date

            admission_fee = decimal_string(request.form.get("admission_fee", "0"))
            admission_fee_paid = decimal_string(request.form.get("admission_fee_paid", "0"))
            admission_fee_status = "Unpaid"
            if Decimal(admission_fee) > Decimal("0"):
                if Decimal(admission_fee_paid) >= Decimal(admission_fee):
                    admission_fee_status = "Paid"
                elif Decimal(admission_fee_paid) > Decimal("0"):
                    admission_fee_status = "Part Paid"

            cur = g.db.execute(
                """
                INSERT INTO residents (
                    full_name, phone, nic, date_of_birth, address, faculty,
                    guardian_name, guardian_phone, room_id, monthly_fee, status,
                    left_date, previous_room_id, joined_date,
                    expected_arrival_date, admission_fee, admission_fee_paid, admission_fee_status,
                    photo_data
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    request.form["full_name"].strip(),
                    request.form.get("phone", "").strip(),
                    request.form.get("nic", "").strip(),
                    request.form.get("date_of_birth") or None,
                    request.form.get("address", "").strip(),
                    request.form.get("faculty", "").strip(),
                    request.form.get("guardian_name", "").strip(),
                    request.form.get("guardian_phone", "").strip(),
                    room_id,
                    decimal_string(request.form.get("monthly_fee", "0")),
                    status,
                    left_date,
                    previous_room_id,
                    joined_date,
                    expected_arrival_date,
                    admission_fee,
                    admission_fee_paid,
                    admission_fee_status,
                    resident_photo,
                ),
            )
            new_res_id = cur.fetchone()["id"]

            if Decimal(admission_fee) > Decimal("0"):
                due_d = expected_arrival_date or joined_date or date.today().isoformat()
                bal = max(Decimal("0"), Decimal(admission_fee) - Decimal(admission_fee_paid))
                g.db.execute(
                    """
                    INSERT INTO monthly_fees (resident_id, month, due_date, amount_due, amount_paid, balance, status)
                    VALUES (%s, 'Admission', %s, %s, %s, %s, %s)
                    ON CONFLICT (resident_id, month) DO UPDATE
                    SET amount_due = EXCLUDED.amount_due,
                        due_date = EXCLUDED.due_date
                    """,
                    (new_res_id, due_d, admission_fee, admission_fee_paid, str(bal), admission_fee_status),
                )

            g.db.commit()

            if status == "Soon to Arrive":
                flash("Soon-to-arrive resident saved and room booked successfully.", "success")
            else:
                flash("Resident saved successfully.", "success")

            return redirect(url_for("residents", status=status if status in ("Active", "Soon to Arrive", "Left", "Not Coming") else "all"))

        status_filter = request.args.get("status", "all")
        where_clause = ""
        params = []
        if status_filter != "all":
            where_clause = "WHERE r.status = %s"
            params.append(status_filter)

        rows = g.db.execute(
            f"""
            SELECT r.*,
                   rooms.room_number,
                   prev_rooms.room_number AS previous_room_number
            FROM residents r
            LEFT JOIN rooms ON rooms.id = r.room_id
            LEFT JOIN rooms prev_rooms ON prev_rooms.id = r.previous_room_id
            {where_clause}
            ORDER BY
                CASE
                    WHEN r.status = 'Active' THEN 1
                    WHEN r.status = 'Soon to Arrive' THEN 2
                    WHEN r.status = 'Left' THEN 3
                    WHEN r.status = 'Not Coming' THEN 4
                    WHEN r.status = 'Inactive' THEN 5
                    ELSE 6
                END,
                r.full_name
            """,
            tuple(params),
        ).fetchall()

        counts = g.db.execute(
            """
            SELECT
                COUNT(*) AS total,
                COUNT(*) FILTER (WHERE status = 'Active') AS active_count,
                COUNT(*) FILTER (WHERE status = 'Soon to Arrive') AS soon_count,
                COUNT(*) FILTER (WHERE status = 'Left') AS left_count,
                COUNT(*) FILTER (WHERE status = 'Not Coming') AS not_coming_count,
                COUNT(*) FILTER (WHERE status = 'Inactive') AS inactive_count
            FROM residents
            """
        ).fetchone()

        rooms = g.db.execute(
            """
            SELECT rooms.*,
                   COUNT(r.id) FILTER (WHERE r.status = 'Active') AS active_count,
                   COUNT(r.id) FILTER (WHERE r.status = 'Soon to Arrive') AS booked_count,
                   COUNT(r.id) FILTER (WHERE r.status IN ('Active', 'Soon to Arrive')) AS occupied,
                   (COALESCE(rooms.capacity, 1) - COUNT(r.id) FILTER (WHERE r.status IN ('Active', 'Soon to Arrive'))) AS available_beds
            FROM rooms
            LEFT JOIN residents r ON r.room_id = rooms.id AND r.status IN ('Active', 'Soon to Arrive')
            GROUP BY rooms.id
            ORDER BY rooms.room_number
            """
        ).fetchall()

        total_available_beds = sum(max(0, int(r.get("available_beds") or 0)) for r in rooms)

        active_residents = [r for r in rows if r["status"] == "Active"]
        soon_residents = [r for r in rows if r["status"] == "Soon to Arrive"]
        left_residents = [r for r in rows if r["status"] == "Left"]
        not_coming_residents = [r for r in rows if r["status"] == "Not Coming"]
        inactive_residents = [r for r in rows if r["status"] == "Inactive"]

        return render_template(
            "residents.html",
            active="residents",
            residents=rows,
            active_residents=active_residents,
            soon_residents=soon_residents,
            left_residents=left_residents,
            not_coming_residents=not_coming_residents,
            inactive_residents=inactive_residents,
            rooms=rooms,
            status_filter=status_filter,
            counts=counts,
            total_available_beds=total_available_beds,
        )

    @app.route("/admin/residents/<int:resident_id>")
    def resident_profile(resident_id: int):
        resident = get_one(
            """
            SELECT r.*, rooms.room_number,
                   prev_rooms.room_number AS previous_room_number
            FROM residents r
            LEFT JOIN rooms ON rooms.id = r.room_id
            LEFT JOIN rooms prev_rooms ON prev_rooms.id = r.previous_room_id
            WHERE r.id = %s
            """,
            (resident_id,),
        )
        if not resident:
            flash("Resident not found.", "warning")
            return redirect(url_for("residents"))

        fees = g.db.execute(
            """
            SELECT * FROM monthly_fees
            WHERE resident_id = %s
            ORDER BY CASE WHEN month = 'Admission' THEN 0 ELSE 1 END, month DESC
            """,
            (resident_id,),
        ).fetchall()
        payments = g.db.execute(
            """
            SELECT p.*, mf.month
            FROM payments p
            JOIN monthly_fees mf ON mf.id = p.monthly_fee_id
            WHERE mf.resident_id = %s
            ORDER BY p.payment_date DESC, p.created_at DESC
            LIMIT 12
            """,
            (resident_id,),
        ).fetchall()

        return render_template(
            "resident_profile.html",
            active="residents",
            resident=resident,
            fees=fees,
            payments=payments,
        )

    @app.route("/admin/residents/<int:resident_id>/check-in", methods=["POST"])
    def check_in_resident(resident_id: int):
        resident = get_one(
            """
            SELECT r.*, rooms.room_number
            FROM residents r
            LEFT JOIN rooms ON rooms.id = r.room_id
            WHERE r.id = %s
            """,
            (resident_id,),
        )
        if not resident:
            flash("Resident not found.", "warning")
            return redirect(url_for("residents"))

        today_str = date.today().isoformat()
        joined_date = request.form.get("joined_date") or resident.get("expected_arrival_date") or today_str

        g.db.execute(
            """
            UPDATE residents
            SET status = 'Active',
                joined_date = %s
            WHERE id = %s
            """,
            (joined_date, resident_id),
        )
        room_info = f"in Room '{resident['room_number']}'" if resident.get("room_number") else "with no room assigned"
        log_audit(
            "CHECK_IN",
            "residents",
            str(resident_id),
            resident.get("status") or "Soon to Arrive",
            f"Checked in {resident['full_name']} as Active resident {room_info} on {joined_date}",
        )
        g.db.commit()

        # Ensure current month fee is generated for this new active resident
        ensure_monthly_fees(current_month())

        flash(
            f"Resident '{resident['full_name']}' has been checked in as an Active resident {room_info}.",
            "success",
        )
        return redirect(url_for("residents"))

    @app.route("/admin/residents/<int:resident_id>/leave", methods=["POST"])
    def mark_resident_left(resident_id: int):
        resident = get_one(
            """
            SELECT r.*, rooms.room_number
            FROM residents r
            LEFT JOIN rooms ON rooms.id = r.room_id
            WHERE r.id = %s
            """,
            (resident_id,),
        )
        room_id = resident.get("room_id")
        room_number = resident.get("room_number") or "No room"
        left_date = request.form.get("left_date") or date.today().isoformat()

        g.db.execute(
            """
            UPDATE residents
            SET status = 'Left',
                previous_room_id = COALESCE(room_id, previous_room_id),
                room_id = NULL,
                left_date = %s
            WHERE id = %s
            """,
            (left_date, resident_id),
        )
        log_audit(
            "UPDATE",
            "residents",
            str(resident_id),
            f"Active in {room_number}",
            f"Marked as Left boarding on {left_date}; room {room_number} vacated",
        )
        g.db.commit()
        if room_id:
            flash(
                f"Resident '{resident['full_name']}' was marked as Left Boarding. "
                f"Room '{room_number}' has been vacated and is now ready for new members.",
                "success",
            )
        else:
            flash(
                f"Resident '{resident['full_name']}' was marked as Left Boarding.",
                "success",
            )
        return redirect(url_for("residents"))

    @app.route("/admin/residents/<int:resident_id>/not-coming", methods=["POST"])
    def mark_resident_not_coming(resident_id: int):
        resident = get_one(
            """
            SELECT r.*, rooms.room_number
            FROM residents r
            LEFT JOIN rooms ON rooms.id = r.room_id
            WHERE r.id = %s
            """,
            (resident_id,),
        )
        room_id = resident.get("room_id")
        room_number = resident.get("room_number") or "No room"

        g.db.execute(
            """
            UPDATE residents
            SET status = 'Not Coming',
                previous_room_id = COALESCE(room_id, previous_room_id),
                room_id = NULL,
                left_date = NULL
            WHERE id = %s
            """,
            (resident_id,),
        )
        log_audit(
            "UPDATE",
            "residents",
            str(resident_id),
            resident.get("status") or "Soon to Arrive",
            f"Marked as Not Coming; room {room_number} released",
        )
        g.db.commit()
        if room_id:
            flash(
                f"Resident '{resident['full_name']}' was marked as Not Coming. "
                f"Booked room '{room_number}' has been released.",
                "success",
            )
        else:
            flash(
                f"Resident '{resident['full_name']}' was marked as Not Coming.",
                "success",
            )
        return redirect(url_for("residents", status="Not Coming"))

    @app.route("/admin/residents/<int:resident_id>/reactivate", methods=["POST"])
    def reactivate_resident(resident_id: int):
        resident = get_one("SELECT * FROM residents WHERE id = %s", (resident_id,))
        room_id = value_or_none(request.form.get("room_id"))
        g.db.execute(
            """
            UPDATE residents
            SET status = 'Active',
                room_id = %s,
                left_date = NULL
            WHERE id = %s
            """,
            (room_id, resident_id),
        )
        log_audit(
            "UPDATE",
            "residents",
            str(resident_id),
            resident.get("status") or "Left",
            f"Reactivated resident '{resident['full_name']}' as Active",
        )
        g.db.commit()
        flash(f"Resident '{resident['full_name']}' was reactivated as an Active member.", "success")
        return redirect(url_for("residents"))

    @app.route("/admin/residents/<int:resident_id>/edit", methods=["GET", "POST"])

    def edit_resident(resident_id: int):

        resident = get_one(
            """
            SELECT r.*,
                   rooms.room_number,
                   prev_rooms.room_number AS previous_room_number
            FROM residents r
            LEFT JOIN rooms ON rooms.id = r.room_id
            LEFT JOIN rooms prev_rooms ON prev_rooms.id = r.previous_room_id
            WHERE r.id = %s
            """,
            (resident_id,),
        )

        if request.method == "POST":
            remove_photo = request.form.get("remove_photo") == "1"
            try:
                uploaded_photo = resident_photo_from_upload(request.files.get("resident_photo"))
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("edit_resident", resident_id=resident_id))
            resident_photo = uploaded_photo if uploaded_photo is not None else (None if remove_photo else resident.get("photo_data"))
            new_status = request.form.get("status", "Active")
            room_id = value_or_none(request.form.get("room_id"))
            left_date = request.form.get("left_date") or None
            previous_room_id = resident.get("previous_room_id")

            if new_status == "Left":
                if room_id:
                    previous_room_id = room_id
                elif resident.get("room_id"):
                    previous_room_id = resident["room_id"]
                room_id = None
                if not left_date:
                    left_date = resident.get("left_date") or date.today().isoformat()
            elif new_status == "Not Coming":
                if room_id:
                    previous_room_id = room_id
                elif resident.get("room_id"):
                    previous_room_id = resident["room_id"]
                room_id = None
                left_date = None
            elif new_status in ("Active", "Soon to Arrive"):
                left_date = None

            joined_date = request.form.get("joined_date") or resident.get("joined_date") or None
            expected_arrival_date = request.form.get("expected_arrival_date") or resident.get("expected_arrival_date") or None
            admission_fee = decimal_string(request.form.get("admission_fee", "0"))
            admission_fee_paid = decimal_string(request.form.get("admission_fee_paid", "0"))
            admission_fee_status = request.form.get("admission_fee_status", "Unpaid")

            adm_fee_dec = Decimal(admission_fee)
            adm_paid_dec = Decimal(admission_fee_paid)
            if adm_fee_dec > Decimal("0"):
                if adm_paid_dec >= adm_fee_dec:
                    admission_fee_status = "Paid"
                elif adm_paid_dec > Decimal("0"):
                    admission_fee_status = "Part Paid"
                elif admission_fee_status not in ("Paid", "Part Paid"):
                    admission_fee_status = "Unpaid"
            else:
                admission_fee_status = "Unpaid"

            g.db.execute(
                """
                UPDATE residents
                SET full_name = %s, phone = %s, nic = %s, date_of_birth = %s, address = %s, faculty = %s,
                    guardian_name = %s, guardian_phone = %s, room_id = %s, monthly_fee = %s, status = %s,
                    left_date = %s, previous_room_id = %s, joined_date = %s,
                    expected_arrival_date = %s, admission_fee = %s, admission_fee_paid = %s, admission_fee_status = %s,
                    photo_data = %s
                WHERE id = %s
                """,
                (
                    request.form["full_name"].strip(),
                    request.form.get("phone", "").strip(),
                    request.form.get("nic", "").strip(),
                    request.form.get("date_of_birth") or None,
                    request.form.get("address", "").strip(),
                    request.form.get("faculty", "").strip(),
                    request.form.get("guardian_name", "").strip(),
                    request.form.get("guardian_phone", "").strip(),
                    room_id,
                    decimal_string(request.form.get("monthly_fee", "0")),
                    new_status,
                    left_date,
                    previous_room_id,
                    joined_date,
                    expected_arrival_date,
                    admission_fee,
                    admission_fee_paid,
                    admission_fee_status,
                    resident_photo,
                    resident_id,
                ),
            )

            if adm_fee_dec > Decimal("0"):
                due_d = expected_arrival_date or joined_date or date.today().isoformat()
                bal = max(Decimal("0"), adm_fee_dec - adm_paid_dec)
                g.db.execute(
                    """
                    INSERT INTO monthly_fees (resident_id, month, due_date, amount_due, amount_paid, balance, status)
                    VALUES (%s, 'Admission', %s, %s, %s, %s, %s)
                    ON CONFLICT (resident_id, month) DO UPDATE
                    SET amount_due = EXCLUDED.amount_due,
                        due_date = EXCLUDED.due_date,
                        amount_paid = EXCLUDED.amount_paid,
                        balance = EXCLUDED.balance,
                        status = EXCLUDED.status
                    """,
                    (resident_id, due_d, admission_fee, admission_fee_paid, str(bal), admission_fee_status),
                )

            g.db.commit()

            flash("Resident updated.", "success")

            return redirect(url_for("residents"))

        rooms = g.db.execute(
            """
            SELECT rooms.*,
                   COUNT(r.id) FILTER (WHERE r.status = 'Active') AS active_count,
                   COUNT(r.id) FILTER (WHERE r.status = 'Soon to Arrive') AS booked_count,
                   COUNT(r.id) FILTER (WHERE r.status IN ('Active', 'Soon to Arrive')) AS occupied,
                   (COALESCE(rooms.capacity, 1) - COUNT(r.id) FILTER (WHERE r.status IN ('Active', 'Soon to Arrive'))) AS available_beds
            FROM rooms
            LEFT JOIN residents r ON r.room_id = rooms.id AND r.status IN ('Active', 'Soon to Arrive')
            GROUP BY rooms.id
            ORDER BY rooms.room_number
            """
        ).fetchall()

        return render_template("resident_form.html", active="residents", resident=resident, rooms=rooms)

    @app.route("/admin/residents/<int:resident_id>/delete", methods=["POST"])
    def delete_resident(resident_id: int):
        resident = get_one("SELECT * FROM residents WHERE id = %s", (resident_id,))
        with g.db.cursor() as cur:
            # Delete payments associated with this resident's monthly fees
            cur.execute(
                """
                DELETE FROM payments
                WHERE monthly_fee_id IN (
                    SELECT id FROM monthly_fees WHERE resident_id = %s
                )
                """,
                (resident_id,),
            )
            # Delete monthly fees for this resident
            cur.execute(
                "DELETE FROM monthly_fees WHERE resident_id = %s",
                (resident_id,),
            )
            # Delete resident
            cur.execute(
                "DELETE FROM residents WHERE id = %s",
                (resident_id,),
            )
        log_audit(
            "DELETE",
            "residents",
            str(resident_id),
            resident["full_name"],
            "Deleted resident and all related monthly fee and payment records",
        )
        g.db.commit()
        flash(f"Resident '{resident['full_name']}' was deleted successfully.", "success")
        return redirect(url_for("residents"))

    @app.route("/admin/rooms", methods=["GET", "POST"])

    def rooms():

        if request.method == "POST":

            g.db.execute(

                "INSERT INTO rooms (room_number, floor, capacity, notes) VALUES (%s, %s, %s, %s)",

                (

                    request.form["room_number"].strip(),

                    request.form.get("floor", "").strip(),

                    int(request.form.get("capacity") or 1),

                    request.form.get("notes", "").strip(),

                ),

            )

            g.db.commit()

            flash("Room saved successfully.", "success")

            return redirect(url_for("rooms"))

        rows = g.db.execute(
            """
            SELECT rooms.*,
                   COUNT(residents.id) FILTER (WHERE residents.status = 'Active') AS active_count,
                   COUNT(residents.id) FILTER (WHERE residents.status = 'Soon to Arrive') AS booked_count,
                   COUNT(residents.id) FILTER (WHERE residents.status IN ('Active', 'Soon to Arrive')) AS occupied,
                   (COALESCE(rooms.capacity, 1) - COUNT(residents.id) FILTER (WHERE residents.status IN ('Active', 'Soon to Arrive'))) AS available_beds,
                   STRING_AGG(
                       CASE
                           WHEN residents.status = 'Active' THEN residents.full_name
                           WHEN residents.status = 'Soon to Arrive' THEN residents.full_name || ' (Booked)'
                           ELSE NULL
                       END,
                       ', ' ORDER BY residents.full_name
                   ) AS occupants
            FROM rooms
            LEFT JOIN residents ON residents.room_id = rooms.id AND residents.status IN ('Active', 'Soon to Arrive')
            GROUP BY rooms.id
            ORDER BY rooms.room_number
            """
        ).fetchall()

        return render_template("rooms.html", active="rooms", rooms=rows)

    @app.route("/admin/rooms/<int:room_id>/edit", methods=["GET", "POST"])
    def edit_room(room_id: int):
        room = get_one("SELECT * FROM rooms WHERE id = %s", (room_id,))
        if request.method == "POST":
            room_number = request.form["room_number"].strip()
            floor = request.form.get("floor", "").strip()
            capacity = int(request.form.get("capacity") or 1)
            notes = request.form.get("notes", "").strip()
            g.db.execute(
                """
                UPDATE rooms
                SET room_number = %s, floor = %s, capacity = %s, notes = %s
                WHERE id = %s
                """,
                (room_number, floor, capacity, notes, room_id),
            )
            log_audit("UPDATE", "rooms", str(room_id), room["room_number"], f"Updated room {room_number}")
            g.db.commit()
            flash(f"Room '{room_number}' updated successfully.", "success")
            return redirect(url_for("rooms"))

        occupied_count = g.db.execute(
            "SELECT COUNT(*) AS count FROM residents WHERE room_id = %s AND status IN ('Active', 'Soon to Arrive')",
            (room_id,),
        ).fetchone()["count"]
        return render_template("room_form.html", active="rooms", room=room, occupied=occupied_count)

    @app.route("/admin/rooms/<int:room_id>/delete", methods=["POST"])
    def delete_room(room_id: int):
        room = get_one("SELECT * FROM rooms WHERE id = %s", (room_id,))
        if not room:
            flash("Room not found.", "warning")
            return redirect(url_for("rooms"))
        with g.db.cursor() as cur:
            cur.execute("UPDATE residents SET room_id = NULL WHERE room_id = %s", (room_id,))
            try:
                cur.execute("UPDATE residents SET previous_room_id = NULL WHERE previous_room_id = %s", (room_id,))
            except Exception:
                pass
            cur.execute("DELETE FROM rooms WHERE id = %s", (room_id,))
        log_audit("DELETE", "rooms", str(room_id), room["room_number"], "Deleted room; unassigned associated residents")
        g.db.commit()
        flash(f"Room '{room['room_number']}' deleted successfully.", "success")
        return redirect(url_for("rooms"))

    @app.route("/admin/fees", methods=["GET", "POST"])

    def fees():

        month = request.values.get("month") or current_month()
        adm_month = request.values.get("adm_month", "").strip() if month == "Admission" else ""

        if request.method == "POST":

            ensure_monthly_fees(month)

            for key, value in request.form.items():

                if key.startswith("due_date_"):

                    fee_id = int(key.replace("due_date_", ""))

                    amount = decimal_string(request.form.get(f"amount_due_{fee_id}", "0"))

                    g.db.execute(

                        "UPDATE monthly_fees SET due_date = %s, amount_due = %s WHERE id = %s",

                        (value, amount, fee_id),

                    )

            g.db.commit()

            refresh_all_statuses(month)

            flash("Monthly fees updated.", "success")

            return redirect(url_for("fees", month=month, adm_month=adm_month or None))

        ensure_monthly_fees(month)

        refresh_all_statuses(month)

        return render_template(
            "fees.html",
            active="fees",
            month=month,
            adm_month=adm_month,
            current_month=current_month(),
            fees=fee_rows(month, adm_month),
        )

    @app.route("/admin/fees/<int:fee_id>/edit", methods=["GET", "POST"])
    def edit_fee(fee_id: int):
        fee = get_one(
            """
            SELECT mf.*, r.full_name, r.phone, r.nic, rooms.room_number
            FROM monthly_fees mf
            JOIN residents r ON r.id = mf.resident_id
            LEFT JOIN rooms ON rooms.id = r.room_id
            WHERE mf.id = %s
            """,
            (fee_id,),
        )
        if request.method == "POST":
            due_date = request.form["due_date"].strip()
            amount_due = decimal_string(request.form.get("amount_due", "0"))
            before_val = f"Due: {fee['amount_due']}, Due Date: {fee['due_date']}"
            after_val = f"Due: {amount_due}, Due Date: {due_date}"

            g.db.execute(
                "UPDATE monthly_fees SET due_date = %s, amount_due = %s WHERE id = %s",
                (due_date, amount_due, fee_id),
            )
            g.db.commit()
            update_fee_status(fee_id)
            log_audit("UPDATE", "monthly_fees", str(fee_id), before_val, after_val)
            g.db.commit()
            flash(f"Fee for '{fee['full_name']}' ({fee['month']}) updated successfully.", "success")
            return redirect(url_for("fees", month=fee["month"]))

        return render_template("fee_form.html", active="fees", fee=fee)

    @app.route("/admin/payments", methods=["GET", "POST"])

    def payments():

        month = request.values.get("month")
        if not month:
            month = current_month()
        adm_month = request.values.get("adm_month", "").strip() if month == "Admission" else ""

        if month != "all" and month != "Admission":
            ensure_monthly_fees(month)
            refresh_all_statuses(month)

        if request.method == "POST":

            method = request.form["payment_method"]

            if method not in PAYMENT_METHODS:

                flash("Choose a valid payment method.", "error")

                return redirect(url_for("payments", month=month))

            if method in ("Bank Transfer", "Online/Mobile Transfer") and not request.form.get("transaction_reference", "").strip():

                flash("Transaction/reference is required for bank or online/mobile transfers.", "error")

                return redirect(url_for("payments", month=month))

            fee_type = request.form.get("fee_type", "monthly")
            is_admission = (fee_type == "admission") or (request.form.get("payment_month", "").strip() in ("Admission", "Admission Fee"))

            if "resident_id" in request.form and request.form["resident_id"]:
                resident_id = int(request.form["resident_id"])
                res_info = g.db.execute("SELECT * FROM residents WHERE id = %s", (resident_id,)).fetchone()

                if is_admission:
                    payment_month = "Admission Fee"
                    fee = g.db.execute(
                        "SELECT id FROM monthly_fees WHERE resident_id = %s AND month = 'Admission'",
                        (resident_id,),
                    ).fetchone()
                    if not fee:
                        adm_fee = res_info["admission_fee"] if (res_info and res_info.get("admission_fee")) else request.form["amount"]
                        due_date = res_info.get("expected_arrival_date") or res_info.get("joined_date") or date.today().isoformat()
                        fee = g.db.execute(
                            """
                            INSERT INTO monthly_fees (resident_id, month, due_date, amount_due, balance, status)
                            VALUES (%s, 'Admission', %s, %s, %s, 'Unpaid')
                            RETURNING id
                            """,
                            (resident_id, due_date, adm_fee, adm_fee),
                        ).fetchone()
                    monthly_fee_id = fee["id"]
                else:
                    payment_month = request.form.get("payment_month", "").strip() or (month if month != "all" else current_month())
                    ensure_monthly_fees(payment_month)
                    fee = g.db.execute(
                        "SELECT id FROM monthly_fees WHERE resident_id = %s AND month = %s",
                        (resident_id, payment_month),
                    ).fetchone()
                    if not fee:
                        due_date = f"{payment_month}-10"
                        fee_due = res_info["monthly_fee"] if res_info else "0"
                        fee = g.db.execute(
                            """
                            INSERT INTO monthly_fees (resident_id, month, due_date, amount_due, balance, status)
                            VALUES (%s, %s, %s, %s, %s, 'Unpaid')
                            RETURNING id
                            """,
                            (resident_id, payment_month, due_date, fee_due, fee_due),
                        ).fetchone()
                    monthly_fee_id = fee["id"]
            elif "monthly_fee_id" in request.form and request.form["monthly_fee_id"]:
                monthly_fee_id = int(request.form["monthly_fee_id"])
                fee = g.db.execute("SELECT resident_id, month FROM monthly_fees WHERE id = %s", (monthly_fee_id,)).fetchone()
                if fee and fee["month"] == "Admission":
                    payment_month = "Admission Fee"
                else:
                    payment_month = request.form.get("payment_month", "").strip() or (fee["month"] if fee else current_month())
            else:
                flash("Please select a resident.", "error")
                return redirect(url_for("payments", month=month))

            receipt_number = next_receipt_number()

            g.db.execute(

                """

                INSERT INTO payments

                    (monthly_fee_id, receipt_number, amount, payment_method, bank_name,

                     transaction_reference, payment_date, payment_month, notes, created_at)

                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)

                """,

                (

                    monthly_fee_id,

                    receipt_number,

                    decimal_string(request.form["amount"]),

                    method,

                    request.form.get("bank_name", "").strip(),

                    request.form.get("transaction_reference", "").strip(),

                    request.form.get("payment_date") or date.today().isoformat(),

                    payment_month,

                    request.form.get("notes", "").strip(),

                    now(),

                ),

            )

            log_audit("CREATE_PAYMENT", "payments", receipt_number, "", f"Recorded {receipt_number} for {payment_month}")

            g.db.commit()

            update_fee_status(monthly_fee_id)

            flash(f"Payment recorded for {payment_month}. Receipt {receipt_number} created.", "success")

            return redirect(url_for("receipt", receipt_number=receipt_number))

        history = payment_history(month, adm_month)
        active_residents = g.db.execute(
            """
            SELECT r.id, r.full_name, r.monthly_fee, r.admission_fee, r.admission_fee_paid,
                   r.admission_fee_status, rooms.room_number, r.status
            FROM residents r
            LEFT JOIN rooms ON rooms.id = r.room_id
            WHERE r.status IN ('Active', 'Soon to Arrive') OR EXISTS (
                SELECT 1 FROM monthly_fees mf
                WHERE mf.resident_id = r.id
                  AND mf.balance > 0
                  AND NOT (
                      r.status = 'Left'
                      AND r.left_date IS NOT NULL
                      AND mf.month != 'Admission'
                      AND mf.month > to_char(r.left_date, 'YYYY-MM')
                  )
            )
            ORDER BY
                CASE
                    WHEN r.status = 'Active' THEN 1
                    WHEN r.status = 'Soon to Arrive' THEN 2
                    ELSE 3
                END,
                r.full_name
            """
        ).fetchall()
        fees_data = fee_rows(month if month not in ("all", "Admission") else current_month())

        selected_resident_id = request.args.get("resident_id", type=int)
        selected_fee_type = request.args.get("fee_type", "monthly")
        prefill_amount = ""
        if selected_resident_id and selected_fee_type == "admission":
            res_target = next((r for r in active_residents if r["id"] == selected_resident_id), None)
            if res_target:
                adm_due = Decimal(str(res_target.get("admission_fee") or 0))
                adm_paid = Decimal(str(res_target.get("admission_fee_paid") or 0))
                rem = max(Decimal("0"), adm_due - adm_paid)
                if rem > Decimal("0"):
                    prefill_amount = str(rem)
                elif adm_due > Decimal("0"):
                    prefill_amount = str(adm_due)

        return render_template(
            "payments.html",
            active="payments",
            month=month,
            adm_month=adm_month,
            current_month=current_month(),
            residents=active_residents,
            fees=fees_data,
            payments=history,
            selected_resident_id=selected_resident_id,
            selected_fee_type=selected_fee_type,
            prefill_amount=prefill_amount,
        )

    @app.route("/admin/payments/<int:payment_id>/edit", methods=["GET", "POST"])

    def edit_payment(payment_id: int):

        payment = payment_detail(payment_id)

        if not payment:
            flash("Payment not found.", "error")
            return redirect(url_for("payments"))

        if payment["is_reversed"]:

            flash("Reversed payments cannot be edited.", "error")

            return redirect(url_for("payments", month=payment.get("payment_month") or payment["month"]))

        if request.method == "POST":

            method = request.form["payment_method"]

            if method not in PAYMENT_METHODS:

                flash("Choose a valid payment method.", "error")

                return redirect(url_for("edit_payment", payment_id=payment_id))

            new_month = request.form.get("payment_month", "").strip() or payment.get("payment_month") or payment["month"]
            target_fee_id = payment["monthly_fee_id"]
            old_fee_id = payment["monthly_fee_id"]

            if new_month in ("Admission", "Admission Fee"):
                new_month = "Admission Fee"
                target_fee = g.db.execute(
                    "SELECT id FROM monthly_fees WHERE resident_id = %s AND month = 'Admission'",
                    (payment["resident_id"],),
                ).fetchone()
                if not target_fee:
                    fee_res = g.db.execute("SELECT admission_fee, expected_arrival_date, joined_date FROM residents WHERE id = %s", (payment["resident_id"],)).fetchone()
                    due_amt = fee_res["admission_fee"] if fee_res else "0"
                    due_date = fee_res.get("expected_arrival_date") or fee_res.get("joined_date") or date.today().isoformat()
                    target_fee = g.db.execute(
                        """
                        INSERT INTO monthly_fees (resident_id, month, due_date, amount_due, balance, status)
                        VALUES (%s, 'Admission', %s, %s, %s, 'Unpaid')
                        RETURNING id
                        """,
                        (payment["resident_id"], due_date, due_amt, due_amt),
                    ).fetchone()
                target_fee_id = target_fee["id"]
            elif new_month != (payment.get("payment_month") or payment["month"]):
                ensure_monthly_fees(new_month)
                target_fee = g.db.execute(
                    "SELECT id FROM monthly_fees WHERE resident_id = %s AND month = %s",
                    (payment["resident_id"], new_month),
                ).fetchone()
                if not target_fee:
                    due_date = f"{new_month}-10"
                    fee_res = g.db.execute("SELECT monthly_fee FROM residents WHERE id = %s", (payment["resident_id"],)).fetchone()
                    due_amt = fee_res["monthly_fee"] if fee_res else "0"
                    target_fee = g.db.execute(
                        """
                        INSERT INTO monthly_fees (resident_id, month, due_date, amount_due, balance, status)
                        VALUES (%s, %s, %s, %s, %s, 'Unpaid')
                        RETURNING id
                        """,
                        (payment["resident_id"], new_month, due_date, due_amt, due_amt),
                    ).fetchone()
                target_fee_id = target_fee["id"]

            before = dict(payment)

            g.db.execute(

                """

                UPDATE payments

                SET monthly_fee_id = %s, payment_month = %s, amount = %s, payment_method = %s,
                    bank_name = %s, transaction_reference = %s, payment_date = %s, notes = %s, updated_at = %s

                WHERE id = %s

                """,

                (

                    target_fee_id,

                    new_month,

                    decimal_string(request.form["amount"]),

                    method,

                    request.form.get("bank_name", "").strip(),

                    request.form.get("transaction_reference", "").strip(),

                    request.form.get("payment_date") or date.today().isoformat(),

                    request.form.get("notes", "").strip(),

                    now(),

                    payment_id,

                ),

            )

            after = dict(payment_detail(payment_id, fresh=False))

            log_audit("EDIT_PAYMENT", "payments", payment["receipt_number"], str(before), str(after))

            g.db.commit()

            update_fee_status(old_fee_id)
            if target_fee_id != old_fee_id:
                update_fee_status(target_fee_id)

            flash("Payment updated and audit trail recorded.", "success")

            return redirect(url_for("payments", month=new_month))

        return render_template("payment_form.html", active="payments", payment=payment)

    @app.route("/admin/payments/<int:payment_id>/reverse", methods=["POST"])

    def reverse_payment(payment_id: int):

        payment = payment_detail(payment_id)

        reason = request.form.get("reason", "").strip() or "No reason provided"

        g.db.execute(

            "UPDATE payments SET is_reversed = 1, reversal_reason = %s, updated_at = %s WHERE id = %s",

            (reason, now(), payment_id),

        )

        log_audit("REVERSE_PAYMENT", "payments", payment["receipt_number"], "", reason)

        g.db.commit()

        update_fee_status(payment["monthly_fee_id"])

        flash("Payment reversed. The original record remains in history.", "success")

        return redirect(url_for("payments", month=payment.get("payment_month") or payment["month"]))

    @app.route("/admin/receipt/<receipt_number>")

    def receipt(receipt_number: str):

        payment = g.db.execute(

            """

            SELECT p.*, COALESCE(p.payment_month, mf.month) AS payment_month,
                   mf.month, mf.amount_due, mf.amount_paid, mf.balance,

                   r.full_name, r.phone, rooms.room_number

            FROM payments p

            JOIN monthly_fees mf ON mf.id = p.monthly_fee_id

            JOIN residents r ON r.id = mf.resident_id

            LEFT JOIN rooms ON rooms.id = r.room_id

            WHERE p.receipt_number = %s

            """,

            (receipt_number,),

        ).fetchone()

        if not payment:

            flash("Receipt not found.", "error")

            return redirect(url_for("payments"))

        return render_template("receipt.html", active="payments", payment=payment)

    @app.route("/admin/reminders")
    def reminders():
        month = request.args.get("month") or current_month()
        ensure_monthly_fees(month)
        refresh_all_statuses(month)
        rows = g.db.execute(
            """
            SELECT mf.*, r.full_name, r.phone, r.nic, rooms.room_number
            FROM monthly_fees mf
            JOIN residents r ON r.id = mf.resident_id
            LEFT JOIN rooms ON rooms.id = r.room_id
            WHERE mf.month = %s
              AND mf.status IN ('Unpaid', 'Part Paid', 'Overdue')
              AND NOT (
                  r.status = 'Left'
                  AND r.left_date IS NOT NULL
                  AND mf.month != 'Admission'
                  AND mf.month > to_char(r.left_date, 'YYYY-MM')
              )
            ORDER BY mf.status, r.full_name
            """,
            (month,),
        ).fetchall()
        enriched = []
        for row in rows:
            row_dict = dict(row)
            row_dict["whatsapp_message"] = build_whatsapp_notice(row_dict)
            row_dict["whatsapp_url"] = generate_whatsapp_url(row_dict.get("phone"), row_dict["whatsapp_message"])
            enriched.append(row_dict)
        return render_template("reminders.html", active="reminders", month=month, reminders=enriched)

    @app.route("/admin/reports")

    def reports():

        month = request.args.get("month") or current_month()
        adm_month = request.args.get("adm_month", "").strip() if month == "Admission" else ""

        ensure_monthly_fees(month)

        refresh_all_statuses(month)

        return render_template(

            "reports.html",

            active="reports",

            month=month,

            adm_month=adm_month,

            current_month=current_month(),

            fees=fee_rows(month, adm_month),

            payments=payment_history(month, adm_month),

            breakdown=collection_breakdown(month, adm_month),

        )

    @app.route("/admin/audit")

    def audit():

        rows = g.db.execute("SELECT * FROM audit_log ORDER BY created_at DESC, id DESC LIMIT 100").fetchall()

        return render_template("audit.html", active="audit", audits=rows)

    @app.route("/admin/download-database")

    def download_database():

        return send_postgres_backup()

    @app.cli.command("cleanup-demo-data")
    def cleanup_demo_data_command():
        with app.app_context():
            with get_db() as db:
                cleanup_demo_data(db)
        print("Demo data successfully removed from PostgreSQL.")

    @app.cli.command("import-form-data")
    def import_form_data_command():
        with app.app_context():
            with get_db() as db:
                import_form_residents(db)
                ensure_monthly_fees_db(db, current_month())
                refresh_all_statuses_db(db, current_month())
        print("Form residents and rooms successfully imported.")

    @app.cli.command("seed-data")
    def seed_data_command():
        with app.app_context():
            with get_db() as db:
                seed_data(db)
        print("Demo data seeded.")

    @app.cli.command("import-payments")
    def import_payments_command():
        with app.app_context():
            with get_db() as db:
                import_form_payments(db)
        print("Real payments imported successfully into PostgreSQL.")

    with app.app_context():
        if app.config.get("DATABASE_URL"):
            init_db()

    return app

class _DictCursor:
    """Wrap a pg8000 DB-API cursor to return dict rows like psycopg's dict_row."""

    def __init__(self, cursor) -> None:
        self._cursor = cursor

    def execute(self, sql: str, params=None):
        if params is None:
            self._cursor.execute(sql)
        else:
            self._cursor.execute(sql, params)
        return self

    def _row_to_dict(self, row):
        if row is None:
            return None
        columns = [col[0] for col in (self._cursor.description or ())]
        return dict(zip(columns, row))

    def fetchone(self):
        return self._row_to_dict(self._cursor.fetchone())

    def fetchall(self):
        rows = self._cursor.fetchall()
        if not rows:
            return []
        columns = [col[0] for col in (self._cursor.description or ())]
        return [dict(zip(columns, row)) for row in rows]

    def fetchmany(self, size=None):
        rows = self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)
        if not rows:
            return []
        columns = [col[0] for col in (self._cursor.description or ())]
        return [dict(zip(columns, row)) for row in rows]

    def __iter__(self):
        columns = [col[0] for col in (self._cursor.description or ())]
        for row in self._cursor:
            yield dict(zip(columns, row))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._cursor.close()

    def __getattr__(self, name: str):
        return getattr(self._cursor, name)


class _PgConnection:
    """Wrap a pg8000 DB-API connection with psycopg-compatible execute() and context manager."""

    def __init__(self, conn) -> None:
        self._conn = conn

    def cursor(self):
        return _DictCursor(self._conn.cursor())

    def execute(self, sql: str, params=None):
        cur = self.cursor()
        cur.execute(sql, params)
        return cur

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._conn.close()

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def _connect_pg(database_url: str) -> _PgConnection:
    parsed = urllib.parse.urlparse(database_url)
    query = urllib.parse.parse_qs(parsed.query)
    sslmode = (query.get("sslmode", ["require"])[0] or "require").lower()
    ssl_context = None if sslmode == "disable" else ssl.create_default_context()

    conn = pg8000.dbapi.connect(
        user=urllib.parse.unquote(parsed.username or ""),
        password=urllib.parse.unquote(parsed.password or ""),
        host=parsed.hostname or "localhost",
        port=parsed.port or 5432,
        database=(parsed.path or "").lstrip("/"),
        ssl_context=ssl_context,
    )
    return _PgConnection(conn)


def get_db():

    database_url = current_app_database_url()

    return _connect_pg(database_url)

def current_app_database_url() -> str:

    from flask import current_app

    database_url = current_app.config.get("DATABASE_URL") or os.environ.get("DATABASE_URL")

    if not database_url:

        raise RuntimeError("DATABASE_URL is not set. Add the Neon PostgreSQL DATABASE_URL environment variable.")

    return database_url

def execute_script(db, script: str) -> None:

    with db.cursor() as cursor:

        for statement in [part.strip() for part in script.split(";") if part.strip()]:

            cursor.execute(statement)

def init_db() -> None:

    with _connect_pg(current_app_database_url()) as db:

        execute_script(

            db,

            """

            CREATE TABLE IF NOT EXISTS rooms (

                id SERIAL PRIMARY KEY,

                room_number TEXT NOT NULL UNIQUE,

                floor TEXT,

                capacity INTEGER NOT NULL DEFAULT 1,

                notes TEXT

            );

            CREATE TABLE IF NOT EXISTS residents (

                id SERIAL PRIMARY KEY,

                full_name TEXT NOT NULL,

                phone TEXT,

                nic TEXT,

                date_of_birth DATE,

                address TEXT,

                faculty TEXT,

                guardian_name TEXT,

                guardian_phone TEXT,

                room_id INTEGER REFERENCES rooms(id),

                monthly_fee NUMERIC(12, 2) NOT NULL DEFAULT 0,

                status TEXT NOT NULL DEFAULT 'Active',

                joined_date DATE,

                left_date DATE,

                previous_room_id INTEGER,

                expected_arrival_date DATE,

                admission_fee NUMERIC(12, 2) NOT NULL DEFAULT 0,

                admission_fee_paid NUMERIC(12, 2) NOT NULL DEFAULT 0,

                admission_fee_status TEXT NOT NULL DEFAULT 'Unpaid',

                photo_data TEXT

            );

            CREATE TABLE IF NOT EXISTS monthly_fees (

                id SERIAL PRIMARY KEY,

                resident_id INTEGER NOT NULL REFERENCES residents(id),

                month TEXT NOT NULL,

                due_date DATE NOT NULL,

                amount_due NUMERIC(12, 2) NOT NULL,

                amount_paid NUMERIC(12, 2) NOT NULL DEFAULT 0,

                balance NUMERIC(12, 2) NOT NULL DEFAULT 0,

                status TEXT NOT NULL DEFAULT 'Unpaid',

                UNIQUE (resident_id, month)

            );

            CREATE TABLE IF NOT EXISTS payments (

                id SERIAL PRIMARY KEY,

                monthly_fee_id INTEGER NOT NULL REFERENCES monthly_fees(id),

                receipt_number TEXT NOT NULL UNIQUE,

                amount NUMERIC(12, 2) NOT NULL,

                payment_method TEXT NOT NULL,

                bank_name TEXT,

                transaction_reference TEXT,

                payment_date DATE NOT NULL,

                payment_month TEXT,

                notes TEXT,

                is_reversed INTEGER NOT NULL DEFAULT 0,

                reversal_reason TEXT,

                created_at TIMESTAMP NOT NULL,

                updated_at TIMESTAMP

            );

            CREATE TABLE IF NOT EXISTS audit_log (

                id SERIAL PRIMARY KEY,

                action TEXT NOT NULL,

                table_name TEXT NOT NULL,

                record_key TEXT NOT NULL,

                before_value TEXT,

                after_value TEXT,

                created_at TIMESTAMP NOT NULL

            );

            ALTER TABLE residents ADD COLUMN IF NOT EXISTS nic TEXT;
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS date_of_birth DATE;
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS address TEXT;
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS faculty TEXT;
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS left_date DATE;
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS previous_room_id INTEGER;
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS joined_date DATE;
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS expected_arrival_date DATE;
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS admission_fee NUMERIC(12, 2) NOT NULL DEFAULT 0;
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS admission_fee_paid NUMERIC(12, 2) NOT NULL DEFAULT 0;
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS admission_fee_status TEXT NOT NULL DEFAULT 'Unpaid';
            ALTER TABLE residents ADD COLUMN IF NOT EXISTS photo_data TEXT;
            ALTER TABLE payments ADD COLUMN IF NOT EXISTS payment_month TEXT;
            UPDATE payments p
            SET payment_month = mf.month
            FROM monthly_fees mf
            WHERE mf.id = p.monthly_fee_id
              AND (p.payment_month IS NULL OR p.payment_month = '');

            """,

        )

        db.commit()

        ensure_monthly_fees_db(db, current_month())

def cleanup_demo_data(db) -> None:
    demo_residents = ["Amani Perera", "Nuwan Silva", "Kavindi Fernando", "Rashid Khan"]
    demo_rooms = ["A101", "A102", "B201", "B202"]

    with db.cursor() as cur:
        # 1. Delete payments tied to demo residents' monthly fees
        cur.execute(
            """
            DELETE FROM payments
            WHERE monthly_fee_id IN (
                SELECT mf.id
                FROM monthly_fees mf
                JOIN residents r ON r.id = mf.resident_id
                WHERE r.full_name = ANY(%s)
            )
            """,
            (demo_residents,),
        )

        # 2. Delete monthly fees for demo residents
        cur.execute(
            """
            DELETE FROM monthly_fees
            WHERE resident_id IN (
                SELECT id FROM residents WHERE full_name = ANY(%s)
            )
            """,
            (demo_residents,),
        )

        # 3. Delete demo residents
        cur.execute(
            "DELETE FROM residents WHERE full_name = ANY(%s)",
            (demo_residents,),
        )

        # 4. Delete demo rooms if no other residents are assigned to them
        cur.execute(
            """
            DELETE FROM rooms
            WHERE room_number = ANY(%s)
              AND id NOT IN (
                SELECT DISTINCT room_id FROM residents WHERE room_id IS NOT NULL
              )
            """,
            (demo_rooms,),
        )

    db.commit()


FORM_ROOMS = [
    {"room_number": "Ground Floor Room 1", "floor": "Ground", "capacity": 2, "notes": "Ground floor room 1"},
    {"room_number": "Ground Floor Room 3", "floor": "Ground", "capacity": 2, "notes": "Ground floor room 3"},
    {"room_number": "1st Floor", "floor": "1", "capacity": 2, "notes": "First floor"},
    {"room_number": "Room 3", "floor": "1", "capacity": 2, "notes": "First floor, third room"},
    {"room_number": "Room 2", "floor": "2", "capacity": 2, "notes": "Second floor"},
    {"room_number": "Room 4", "floor": "2", "capacity": 2, "notes": "Second floor, room no 04"},
    {"room_number": "Room 6", "floor": "2", "capacity": 2, "notes": "Second floor, room no 06"},
    {"room_number": "2nd Floor", "floor": "2", "capacity": 4, "notes": "Second floor shared"},
    {"room_number": "2nd Floor Room 1", "floor": "2", "capacity": 2, "notes": "Second floor room 1"},
    {"room_number": "2nd Floor Master Bed Room", "floor": "2", "capacity": 4, "notes": "Second floor master bedroom"},
    {"room_number": "Room 1", "floor": "3", "capacity": 1, "notes": "Third floor single room"},
    {"room_number": "3rd Floor", "floor": "3", "capacity": 4, "notes": "Third floor shared"},
]

FORM_RESIDENTS = [
    {
        "full_name": "Ranthotuwila Patabendige Thesanya Sanugi Rathnayaka",
        "phone": "0774419567",
        "nic": "200278302070",
        "date_of_birth": "2002-10-09",
        "address": "No 72, Yatiyana road , Weligama",
        "faculty": "Faculty of Law",
        "guardian_name": "RPR Rathnayaka",
        "guardian_phone": "0714469567",
        "room_number": "3rd Floor",
        "monthly_fee": "14000.00",
    },
    {
        "full_name": "Algewaththage Sudeepa Lakshani",
        "phone": "0759578629",
        "nic": "998032423V",
        "date_of_birth": "1999-10-29",
        "address": "No.06, Ranawiru Priyadarshani Mawatha, Walgama, Matara",
        "faculty": "Faculty of Law",
        "guardian_name": "A.W. Sumith Wsantha",
        "guardian_phone": "0743036808",
        "room_number": "2nd Floor",
        "monthly_fee": "15000.00",
    },
    {
        "full_name": "Diduli Sumanarathna",
        "phone": "0766173696",
        "nic": "200179004367",
        "date_of_birth": "2001-10-16",
        "address": "No 5G, Mendoraduwa, Katubedda",
        "faculty": "Bachelor of Laws",
        "guardian_name": "M. D. N. P. Sumanarathna",
        "guardian_phone": "0779869869",
        "room_number": "2nd Floor Master Bed Room",
        "monthly_fee": "14000.00",
    },
    {
        "full_name": "Isuri Dhananjana Ranaweera",
        "phone": "0716539207",
        "nic": "200376010898",
        "date_of_birth": "2003-09-16",
        "address": "Welangahawaththa, Welivita",
        "faculty": "FMSH",
        "guardian_name": "Kumaradasa Ranaweera",
        "guardian_phone": "0702607554",
        "room_number": "Room 6",
        "monthly_fee": "14000.00",
    },
    {
        "full_name": "Methmi Hansini Karunanayaka",
        "phone": "0707800755",
        "nic": "200266902550",
        "date_of_birth": "2002-06-17",
        "address": "No.8/A Pallimulla, Matara",
        "faculty": "Faculty of law",
        "guardian_name": "Tilak Karunanayaka",
        "guardian_phone": "0714773653",
        "room_number": "Room 2",
        "monthly_fee": "15000.00",
    },
    {
        "full_name": "P. G. Nipuni Imasha",
        "phone": "0763660049",
        "nic": "200351201825",
        "date_of_birth": "2003-01-12",
        "address": "Mayura Hardware, Kahaduwa",
        "faculty": "Engineering",
        "guardian_name": "P. G.M.P.Kumara",
        "guardian_phone": "0718181456",
        "room_number": "Room 4",
        "monthly_fee": "15500.00",
    },
    {
        "full_name": "Bothalage Dona Isakya Malsandie Darshanapriya",
        "phone": "0771371410",
        "nic": "200581101843",
        "date_of_birth": "2005-11-06",
        "address": "5/A/1, Temple Road, Kalutara",
        "faculty": "Medicine",
        "guardian_name": "Ayesh Darshanapriya",
        "guardian_phone": "0773419914",
        "room_number": "Room 1",
        "monthly_fee": "27000.00",
    },
    {
        "full_name": "Landage Bhashini Dewindi",
        "phone": "0765702665",
        "nic": "200473703846",
        "date_of_birth": "2004-08-24",
        "address": "No 22, Sobanillagama, Ratnapura",
        "faculty": "FDDS (Strategic Studies)",
        "guardian_name": "Landage Bandula",
        "guardian_phone": "0765702665",
        "room_number": "2nd Floor",
        "monthly_fee": "14500.00",
    },
    {
        "full_name": "Yamuditha Heshani Pathirana",
        "phone": "0718992635",
        "nic": "200358400961",
        "date_of_birth": "2003-03-24",
        "address": "Yataththewala, Yakvila",
        "faculty": "Engineering",
        "guardian_name": "WPS Pathirana",
        "guardian_phone": "0718046323",
        "room_number": "1st Floor",
        "monthly_fee": "15500.00",
    },
    {
        "full_name": "Ashanie Sulakkhana Bandara",
        "phone": "+64224322709",
        "nic": "200578805853",
        "date_of_birth": "2005-10-14",
        "address": "Mahasen paya, 1st lane, Hingurakgoda",
        "faculty": "Medicine",
        "guardian_name": "Asanga",
        "guardian_phone": "+64223412441",
        "room_number": "Room 3",
        "monthly_fee": "22000.00",
    },
    {
        "full_name": "Tharushi Ramodya Ranaweera",
        "phone": "0703116438",
        "nic": "200154502582",
        "date_of_birth": "2001-02-14",
        "address": "No 141, Kapugama, Agalawatta",
        "faculty": "Engineering",
        "guardian_name": "Priyantha Ranaweera",
        "guardian_phone": "0761373080",
        "room_number": "3rd Floor",
        "monthly_fee": "14500.00",
    },
    {
        "full_name": "M.W.Dehemi Nethmini Bandara",
        "phone": "0774965908",
        "nic": "200385511645",
        "date_of_birth": "2003-12-20",
        "address": "Kandy road ,Thirappane",
        "faculty": "FMSH, Logistics management",
        "guardian_name": "M.W.S.Bandara",
        "guardian_phone": "0778292608",
        "room_number": "Room 6",
        "monthly_fee": "14000.00",
    },
    {
        "full_name": "Kirinda Liyanarachchige Thashmi Arundi Liyanarachchi",
        "phone": "0769364130",
        "nic": "200459813526",
        "date_of_birth": "2004-04-07",
        "address": "Lumbini, Pinnaduwa, Walahanduwa",
        "faculty": "FDSS / IR",
        "guardian_name": "K.L.B.C.Liyanarachchi",
        "guardian_phone": "0772797059",
        "room_number": "2nd Floor Room 1",
        "monthly_fee": "14500.00",
    },
    {
        "full_name": "Methuli Anujana Ranasinghe",
        "phone": "0771445996",
        "nic": "200578804951",
        "date_of_birth": "2005-08-25",
        "address": "Kurunegala",
        "faculty": "Faculty of Medicine",
        "guardian_name": "Sampath Janaka Ranasinghe",
        "guardian_phone": "00965 51482285",
        "room_number": "Ground Floor Room 1",
        "monthly_fee": "30000.00",
    },
    {
        "full_name": "Siriwardena Mudalige Dona Ishara Sewmini",
        "phone": "0781892027",
        "nic": "200272503682",
        "date_of_birth": "2002-08-12",
        "address": "302, Makandura road, Badalgama",
        "faculty": "Law",
        "guardian_name": "S.M.D.R.D.Cristopher Appuhamy",
        "guardian_phone": "0777986042",
        "room_number": "Ground Floor Room 3",
        "monthly_fee": "14000.00",
    },
]

def import_form_residents(db) -> None:
    with db.cursor() as cur:
        for r in FORM_ROOMS:
            cur.execute(
                """
                INSERT INTO rooms (room_number, floor, capacity, notes)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (room_number) DO NOTHING
                """,
                (r["room_number"], r["floor"], r["capacity"], r["notes"]),
            )

        cur.execute("SELECT id, room_number FROM rooms")
        room_map = {row["room_number"]: row["id"] for row in cur.fetchall()}

        for r in FORM_RESIDENTS:
            nic = r["nic"].strip()
            full_name = r["full_name"].strip()
            room_id = room_map.get(r["room_number"])

            cur.execute(
                """
                SELECT id, room_id FROM residents
                WHERE (nic IS NOT NULL AND nic != '' AND nic = %s)
                   OR LOWER(full_name) = LOWER(%s)
                """,
                (nic, full_name),
            )
            existing = cur.fetchone()

            if existing:
                cur.execute(
                    """
                    UPDATE residents
                    SET full_name = %s,
                        phone = %s,
                        nic = %s,
                        date_of_birth = %s,
                        address = %s,
                        faculty = %s,
                        guardian_name = %s,
                        guardian_phone = %s,
                        monthly_fee = %s
                    WHERE id = %s
                    """,
                    (
                        full_name,
                        r["phone"],
                        nic,
                        r["date_of_birth"],
                        r["address"],
                        r["faculty"],
                        r["guardian_name"],
                        r["guardian_phone"],
                        r["monthly_fee"],
                        existing["id"],
                    ),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO residents (
                        full_name, phone, nic, date_of_birth, address, faculty,
                        guardian_name, guardian_phone, room_id, monthly_fee, status
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Active')
                    """,
                    (
                        full_name,
                        r["phone"],
                        nic,
                        r["date_of_birth"],
                        r["address"],
                        r["faculty"],
                        r["guardian_name"],
                        r["guardian_phone"],
                        room_id,
                        r["monthly_fee"],
                    ),
                )

        # Default amount_due and balance to 0 for fees without any payments
        cur.execute(
            """
            UPDATE monthly_fees
            SET amount_due = 0, balance = 0, status = 'Unpaid'
            WHERE amount_paid = 0
              AND id NOT IN (SELECT DISTINCT monthly_fee_id FROM payments)
            """
        )

    db.commit()

FORM_PAYMENTS = [
    {
        "resident_name": "Ranthotuwila Patabendige Thesanya Sanugi Rathnayaka",
        "payment_month": "2026-06",
        "payment_date": "2026-07-08",
        "amount": "14000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-07-17 12:16:40",
    },
    {
        "resident_name": "Kirinda Liyanarachchige Thashmi Arundi Liyanarachchi",
        "payment_month": "2026-06",
        "payment_date": "2026-07-14",
        "amount": "14000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-07-17 13:53:02",
    },
    {
        "resident_name": "Algewaththage Sudeepa Lakshani",
        "payment_month": "2026-07",
        "payment_date": "2026-07-18",
        "amount": "15000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-07-18 15:33:40",
    },
    {
        "resident_name": "P. G. Nipuni Imasha",
        "payment_month": "2026-07",
        "payment_date": "2026-07-19",
        "amount": "15000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-07-19 17:15:54",
    },
    {
        "resident_name": "Landage Bhashini Dewindi",
        "payment_month": "2026-06",
        "payment_date": "2026-07-19",
        "amount": "14500.00",
        "payment_method": "Cash",
        "notes": "Handed over",
        "created_at": "2026-07-20 22:31:09",
    },
    {
        "resident_name": "Ashanie Sulakkhana Bandara",
        "payment_month": "2026-07",
        "payment_date": "2026-07-20",
        "amount": "22000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-07-26 05:41:39",
    },
    {
        "resident_name": "Methmi Hansini Karunanayaka",
        "payment_month": "2026-07",
        "payment_date": "2026-07-28",
        "amount": "15000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-07-28 00:04:41",
    },
    {
        "resident_name": "Yamuditha Heshani Pathirana",
        "payment_month": "2026-07",
        "payment_date": "2026-08-02",
        "amount": "15500.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-08-02 23:28:33",
    },
    {
        "resident_name": "Tharushi Ramodya Ranaweera",
        "payment_month": "2026-07",
        "payment_date": "2026-08-05",
        "amount": "14500.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-08-05 09:07:03",
    },
    {
        "resident_name": "Kirinda Liyanarachchige Thashmi Arundi Liyanarachchi",
        "payment_month": "2026-07",
        "payment_date": "2026-08-10",
        "amount": "14000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-08-10 22:55:47",
    },
    {
        "resident_name": "Landage Bhashini Dewindi",
        "payment_month": "2026-07",
        "payment_date": "2026-08-11",
        "amount": "14500.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-08-13 09:35:55",
    },
    {
        "resident_name": "P. G. Nipuni Imasha",
        "payment_month": "2026-08",
        "payment_date": "2026-08-13",
        "amount": "15000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-08-13 19:48:21",
    },
    {
        "resident_name": "Algewaththage Sudeepa Lakshani",
        "payment_month": "2026-08",
        "payment_date": "2026-08-20",
        "amount": "15000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-08-21 13:40:22",
    },
    {
        "resident_name": "Methmi Hansini Karunanayaka",
        "payment_month": "2026-08",
        "payment_date": "2026-08-25",
        "amount": "15000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-08-27 22:35:41",
    },
    {
        "resident_name": "Yamuditha Heshani Pathirana",
        "payment_month": "2026-08",
        "payment_date": "2026-08-31",
        "amount": "15500.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-08-31 11:43:02",
    },
    {
        "resident_name": "Tharushi Ramodya Ranaweera",
        "payment_month": "2026-08",
        "payment_date": "2026-09-06",
        "amount": "14500.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-09-06 21:54:10",
    },
    {
        "resident_name": "P. G. Nipuni Imasha",
        "payment_month": "2026-09",
        "payment_date": "2026-09-15",
        "amount": "15500.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-09-15 13:54:32",
    },
    {
        "resident_name": "Methmi Hansini Karunanayaka",
        "payment_month": "2026-09",
        "payment_date": "2026-09-21",
        "amount": "15000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-09-21 22:13:10",
    },
    {
        "resident_name": "Ashanie Sulakkhana Bandara",
        "payment_month": "2026-08",
        "payment_date": "2026-08-20",
        "amount": "22000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "Akki, I couldn't get the transaction receipt pdf from bank",
        "created_at": "2026-09-24 13:39:16",
    },
    {
        "resident_name": "Ashanie Sulakkhana Bandara",
        "payment_month": "2026-09",
        "payment_date": "2026-09-20",
        "amount": "22000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-09-24 13:42:11",
    },
    {
        "resident_name": "Diduli Sumanarathna",
        "payment_month": "2026-07",
        "payment_date": "2026-08-04",
        "amount": "14000.00",
        "payment_method": "Online/Mobile Transfer",
        "notes": "",
        "created_at": "2026-08-04 12:00:00",
    },
]

def import_form_payments(db) -> None:
    with db.cursor() as cur:
        for p in FORM_PAYMENTS:
            canonical_name = p["resident_name"]
            cur.execute("SELECT id, monthly_fee FROM residents WHERE full_name = %s", (canonical_name,))
            res = cur.fetchone()
            if not res:
                continue
            res_id = res["id"]
            pay_month = p["payment_month"]
            amount = Decimal(str(p["amount"]))
            pay_date = p["payment_date"]

            due_date = f"{pay_month}-10"
            cur.execute(
                """
                INSERT INTO monthly_fees (resident_id, month, due_date, amount_due, amount_paid, balance, status)
                VALUES (%s, %s, %s, %s, 0, %s, 'Unpaid')
                ON CONFLICT (resident_id, month) DO UPDATE
                SET amount_due = CASE WHEN monthly_fees.amount_due = 0 THEN EXCLUDED.amount_due ELSE monthly_fees.amount_due END
                RETURNING id
                """,
                (res_id, pay_month, due_date, str(amount), str(amount)),
            )
            fee_id = cur.fetchone()["id"]

            cur.execute(
                """
                SELECT id FROM payments
                WHERE monthly_fee_id = %s
                  AND amount = %s
                  AND payment_date = %s
                """,
                (fee_id, amount, pay_date),
            )
            if cur.fetchone():
                update_fee_status_db(db, fee_id)
                continue

            prefix = f"RCPT-{pay_month.replace('-', '')}"
            cur.execute("SELECT COUNT(*) AS count FROM payments WHERE receipt_number LIKE %s", (f"{prefix}%",))
            count = cur.fetchone()["count"]
            receipt_number = f"{prefix}-{count + 1:04d}"

            cur.execute(
                """
                INSERT INTO payments
                    (monthly_fee_id, receipt_number, amount, payment_method, bank_name,
                     transaction_reference, payment_date, payment_month, notes, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    fee_id,
                    receipt_number,
                    amount,
                    p["payment_method"],
                    "",
                    "",
                    pay_date,
                    pay_month,
                    p["notes"],
                    p["created_at"],
                ),
            )
            db.commit()
            update_fee_status_db(db, fee_id)
        db.commit()

def seed_data(db) -> None:
    import_form_residents(db)
    import_form_payments(db)

def ensure_monthly_fees(month: str) -> None:
    ensure_monthly_fees_db(g.db, month)

def ensure_monthly_fees_db(db, month: str) -> None:
    if not month or month == "all" or len(month.split("-")) != 2:
        return
    with db.cursor() as cur:
        cur.execute("SELECT * FROM residents WHERE status = 'Active'")
        residents = cur.fetchall()
        due_day = 10
        due_date = f"{month}-{due_day:02d}"
        for resident in residents:
            fee_amount = str(resident.get("monthly_fee") or "0")
            cur.execute(
                """
                INSERT INTO monthly_fees (resident_id, month, due_date, amount_due, balance, status)
                VALUES (%s, %s, %s, %s, %s, 'Unpaid')
                ON CONFLICT (resident_id, month) DO NOTHING
                """,
                (resident["id"], month, due_date, fee_amount, fee_amount),
            )
        db.commit()

def update_fee_status(monthly_fee_id: int) -> None:
    update_fee_status_db(g.db, monthly_fee_id)

def update_fee_status_db(db, monthly_fee_id: int) -> None:
    with db.cursor() as cur:
        cur.execute("SELECT * FROM monthly_fees WHERE id = %s", (monthly_fee_id,))
        fee = cur.fetchone()
        if not fee:
            return
        cur.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM payments WHERE monthly_fee_id = %s AND is_reversed = 0",
            (monthly_fee_id,),
        )
        paid = cur.fetchone()["total"]
        due = Decimal(str(fee["amount_due"]))
        paid_decimal = Decimal(str(paid))
        balance = max(Decimal("0"), due - paid_decimal)

        if due == Decimal("0") and paid_decimal == Decimal("0"):
            status = "Unpaid"
        elif paid_decimal >= due and (due > Decimal("0") or paid_decimal > Decimal("0")):
            status = "Paid"
        elif paid_decimal > 0:
            status = "Part Paid"
        elif fee.get("due_date") and fee.get("month") != "Admission" and as_date(fee["due_date"]) < date.today():
            status = "Overdue"
        else:
            status = "Unpaid"

        cur.execute(
            "UPDATE monthly_fees SET amount_paid = %s, balance = %s, status = %s WHERE id = %s",
            (str(paid_decimal), str(balance), status, monthly_fee_id),
        )

        if fee.get("month") == "Admission":
            cur.execute(
                """
                UPDATE residents
                SET admission_fee_paid = %s,
                    admission_fee_status = %s
                WHERE id = %s
                """,
                (str(paid_decimal), status, fee["resident_id"]),
            )
    db.commit()

def refresh_all_statuses(month: str) -> None:
    refresh_all_statuses_db(g.db, month)

def refresh_all_statuses_db(db, month: str) -> None:
    if not month:
        return
    with db.cursor() as cur:
        if month == "all":
            cur.execute("SELECT id FROM monthly_fees")
        else:
            cur.execute("SELECT id FROM monthly_fees WHERE month = %s", (month,))
        rows = cur.fetchall()
        for row in rows:
            update_fee_status_db(db, row["id"])

def fee_rows(month: str, adm_month: str = None):

    if month == "Admission" and adm_month:
        return g.db.execute(
            """
            SELECT mf.*, r.full_name, r.phone, r.nic, rooms.room_number
            FROM monthly_fees mf
            JOIN residents r ON r.id = mf.resident_id
            LEFT JOIN rooms ON rooms.id = r.room_id
            WHERE mf.month = %s AND to_char(mf.due_date, 'YYYY-MM') = %s
            ORDER BY r.full_name
            """,
            (month, adm_month),
        ).fetchall()

    return g.db.execute(

        """

        SELECT mf.*, r.full_name, r.phone, r.nic, rooms.room_number

        FROM monthly_fees mf

        JOIN residents r ON r.id = mf.resident_id

        LEFT JOIN rooms ON rooms.id = r.room_id

        WHERE mf.month = %s
          AND NOT (
              r.status = 'Left'
              AND r.left_date IS NOT NULL
              AND mf.month != 'Admission'
              AND mf.month > to_char(r.left_date, 'YYYY-MM')
          )

        ORDER BY r.full_name

        """,

        (month,),

    ).fetchall()

def payment_history(month: str = None, adm_month: str = None):

    if month in ("Admission", "Admission Fee"):
        if adm_month:
            return g.db.execute(
                """
                SELECT p.*, COALESCE(p.payment_month, mf.month) AS payment_month, mf.month AS fee_month, r.full_name
                FROM payments p
                JOIN monthly_fees mf ON mf.id = p.monthly_fee_id
                JOIN residents r ON r.id = mf.resident_id
                WHERE (COALESCE(p.payment_month, mf.month) IN ('Admission', 'Admission Fee')
                       OR mf.month = 'Admission')
                  AND to_char(p.payment_date, 'YYYY-MM') = %s
                ORDER BY p.payment_date DESC, p.id DESC
                """,
                (adm_month,),
            ).fetchall()
        return g.db.execute(
            """
            SELECT p.*, COALESCE(p.payment_month, mf.month) AS payment_month, mf.month AS fee_month, r.full_name
            FROM payments p
            JOIN monthly_fees mf ON mf.id = p.monthly_fee_id
            JOIN residents r ON r.id = mf.resident_id
            WHERE COALESCE(p.payment_month, mf.month) IN ('Admission', 'Admission Fee')
               OR mf.month = 'Admission'
            ORDER BY p.payment_date DESC, p.id DESC
            """
        ).fetchall()

    if month and month != "all":
        return g.db.execute(

            """

            SELECT p.*, COALESCE(p.payment_month, mf.month) AS payment_month, mf.month AS fee_month, r.full_name

            FROM payments p

            JOIN monthly_fees mf ON mf.id = p.monthly_fee_id

            JOIN residents r ON r.id = mf.resident_id

            WHERE COALESCE(p.payment_month, mf.month) = %s

            ORDER BY p.payment_date DESC, p.id DESC

            """,

            (month,),

        ).fetchall()

    return g.db.execute(

        """

        SELECT p.*, COALESCE(p.payment_month, mf.month) AS payment_month, mf.month AS fee_month, r.full_name

        FROM payments p

        JOIN monthly_fees mf ON mf.id = p.monthly_fee_id

        JOIN residents r ON r.id = mf.resident_id

        ORDER BY p.payment_date DESC, p.id DESC

        """,

    ).fetchall()

def payment_detail(payment_id: int, fresh: bool = True):

    return get_one(

        """

        SELECT p.*, COALESCE(p.payment_month, mf.month) AS payment_month,
               mf.month, mf.amount_due, mf.amount_paid, mf.balance,
               r.id AS resident_id, r.full_name

        FROM payments p

        JOIN monthly_fees mf ON mf.id = p.monthly_fee_id

        JOIN residents r ON r.id = mf.resident_id

        WHERE p.id = %s

        """,

        (payment_id,),

    )

def collection_breakdown(month: str, adm_month: str = None):

    if month in ("Admission", "Admission Fee"):
        if adm_month:
            return g.db.execute(
                """
                SELECT p.payment_method, COALESCE(SUM(p.amount), 0) AS total, COUNT(*) AS count
                FROM payments p
                JOIN monthly_fees mf ON mf.id = p.monthly_fee_id
                WHERE (COALESCE(p.payment_month, mf.month) IN ('Admission', 'Admission Fee')
                       OR mf.month = 'Admission')
                  AND to_char(p.payment_date, 'YYYY-MM') = %s
                  AND p.is_reversed = 0
                GROUP BY p.payment_method
                ORDER BY total DESC
                """,
                (adm_month,),
            ).fetchall()
        return g.db.execute(
            """
            SELECT p.payment_method, COALESCE(SUM(p.amount), 0) AS total, COUNT(*) AS count
            FROM payments p
            JOIN monthly_fees mf ON mf.id = p.monthly_fee_id
            WHERE (COALESCE(p.payment_month, mf.month) IN ('Admission', 'Admission Fee')
                   OR mf.month = 'Admission')
              AND p.is_reversed = 0
            GROUP BY p.payment_method
            ORDER BY total DESC
            """
        ).fetchall()

    if month and month != "all":
        return g.db.execute(

            """

            SELECT p.payment_method, COALESCE(SUM(p.amount), 0) AS total, COUNT(*) AS count

            FROM payments p

            JOIN monthly_fees mf ON mf.id = p.monthly_fee_id

            WHERE COALESCE(p.payment_month, mf.month) = %s AND p.is_reversed = 0

            GROUP BY p.payment_method

            ORDER BY total DESC

            """,

            (month,),

        ).fetchall()

    return g.db.execute(

        """

        SELECT p.payment_method, COALESCE(SUM(p.amount), 0) AS total, COUNT(*) AS count

        FROM payments p

        JOIN monthly_fees mf ON mf.id = p.monthly_fee_id

        WHERE p.is_reversed = 0

        GROUP BY p.payment_method

        ORDER BY total DESC

        """,

    ).fetchall()

def next_receipt_number() -> str:

    prefix = datetime.now().strftime("RCPT-%Y%m")

    count = g.db.execute("SELECT COUNT(*) AS count FROM payments WHERE receipt_number LIKE %s", (f"{prefix}%",)).fetchone()["count"]

    return f"{prefix}-{count + 1:04d}"

def get_one(query: str, params: tuple):

    row = g.db.execute(query, params).fetchone()

    if row is None:

        from flask import abort

        abort(404)

    return row

def log_audit(action: str, table_name: str, record_key: str, before_value: str, after_value: str) -> None:

    g.db.execute(

        """

        INSERT INTO audit_log (action, table_name, record_key, before_value, after_value, created_at)

        VALUES (%s, %s, %s, %s, %s, %s)

        """,

        (action, table_name, record_key, before_value, after_value, now()),

    )

def send_postgres_backup():

    table_names = ["rooms", "residents", "monthly_fees", "payments", "audit_log"]

    output = io.BytesIO()

    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:

        for table_name in table_names:

            rows = g.db.execute(f"SELECT * FROM {table_name} ORDER BY id").fetchall()

            text_output = io.StringIO()

            if rows:

                writer = csv.DictWriter(text_output, fieldnames=list(rows[0].keys()))

                writer.writeheader()

                writer.writerows(rows)

            archive.writestr(f"{table_name}.csv", text_output.getvalue())

    output.seek(0)

    return send_file(output, as_attachment=True, download_name="boarding_fee_postgres_backup.zip", mimetype="application/zip")

def as_date(value) -> date:

    if isinstance(value, date):

        return value

    return date.fromisoformat(str(value))

def current_month() -> str:

    return date.today().strftime("%Y-%m")

def now() -> str:

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def decimal_string(value: str) -> str:

    return str(Decimal(value or "0").quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

def money(value) -> str:

    return f"{Decimal(str(value or 0)):,.2f}"



def format_month_label(month_str: str) -> str:
    if not month_str or month_str == "all":
        return "All Months" if month_str == "all" else "-"
    try:
        return datetime.strptime(month_str, "%Y-%m").strftime("%B %Y")
    except Exception:
        return month_str


def get_month_options(selected_month: str = None) -> list[dict]:
    months_set = {f"2026-{m:02d}" for m in range(1, 13)}
    if hasattr(g, "db") and g.db:
        try:
            cur = g.db.execute(
                """
                SELECT DISTINCT month AS m FROM monthly_fees
                UNION
                SELECT DISTINCT payment_month AS m FROM payments WHERE payment_month IS NOT NULL
                """
            )
            for r in cur.fetchall():
                val = r["m"] if "m" in r else r[0]
                if val and re.match(r"^\d{4}-\d{2}$", val):
                    months_set.add(val)
        except Exception:
            pass
    if selected_month and selected_month != "all" and re.match(r"^\d{4}-\d{2}$", selected_month):
        months_set.add(selected_month)

    sorted_months = sorted(list(months_set), reverse=True)
    options = []
    for ym in sorted_months:
        try:
            label = datetime.strptime(ym, "%Y-%m").strftime("%B %Y")
        except ValueError:
            label = ym
        options.append({"value": ym, "label": label})
    return options


def clean_phone_for_whatsapp(phone: str | None) -> str:
    if not phone:
        return ""
    digits = re.sub(r"\D", "", phone)
    if not digits:
        return ""
    # Sri Lankan domestic format 07XXXXXXXX (10 digits) -> 947XXXXXXXX
    if len(digits) == 10 and digits.startswith("0"):
        return "94" + digits[1:]
    if len(digits) == 9 and digits.startswith("7"):
        return "94" + digits
    return digits


def build_whatsapp_notice(row: dict) -> str:
    resident_name = row.get("full_name") or "Resident"
    month_label = format_month_label(str(row.get("month") or ""))
    balance_val = money(row.get("balance", 0))
    amount_due_val = money(row.get("amount_due", 0))
    amount_paid_val = money(row.get("amount_paid", 0))
    due_date_val = str(row.get("due_date") or "")

    return (
        f"Dear {resident_name}, this is a reminder that your boarding fee for {month_label} "
        f"has an outstanding balance of Rs. {balance_val}.\n\n"
        f"Fee Details:\n"
        f"• Due Date: {due_date_val}\n"
        f"• Total Due: Rs. {amount_due_val}\n"
        f"• Amount Paid: Rs. {amount_paid_val}\n"
        f"• Outstanding Balance: Rs. {balance_val}\n\n"
        f"Please arrange payment at your earliest convenience. "
        f"If payment has already been made, please disregard this message. Thank you."
    )


def generate_whatsapp_url(phone: str | None, message: str) -> str:
    cleaned_phone = clean_phone_for_whatsapp(phone)
    encoded_message = urllib.parse.quote(message)
    if cleaned_phone:
        return f"https://wa.me/{cleaned_phone}?text={encoded_message}"
    return f"https://wa.me/?text={encoded_message}"

def value_or_none(value: str | None):

    return int(value) if value else None

app = create_app()

if __name__ == "__main__":

    app.run(debug=True)
