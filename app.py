from datetime import date, datetime, time, timedelta
from functools import wraps

from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from db import ensure_schema, get_db_connection
from services import (
    ATTENDEE_CATEGORIES,
    EXPENSE_CATEGORIES,
    TICKET_TYPES,
    VENDOR_CATEGORIES,
    build_qr_png_bytes,
    build_report_csv,
    build_report_pdf,
    check_budget_alerts,
    generate_contract_id,
    get_analytics_data,
    get_attendance_stats,
    get_financial_summary,
    get_forecasting_data,
    get_optimization_insights,
    get_recommendations_for_event,
    get_smtp_status,
    process_expense_with_automation,
    query_reports,
    register_attendee_record,
    send_and_log_notification,
    upsert_event_budget,
    verify_and_checkin_ticket,
)

app = Flask(__name__)
app.secret_key = "eventsphere_demo_secret"

_schema_checked = False


def _ensure_db_schema_once():
    global _schema_checked
    if not _schema_checked:
        ensure_schema()
        _schema_checked = True


def _parse_time(val):
    if val is None or val == "":
        return None
    if isinstance(val, time):
        return val
    if isinstance(val, timedelta):
        total = int(val.total_seconds())
        return time((total // 3600) % 24, (total % 3600) // 60, total % 60)
    if isinstance(val, str):
        val = val.strip()
        for fmt in ("%H:%M:%S", "%H:%M", "%I:%M %p"):
            try:
                return datetime.strptime(val, fmt).time()
            except ValueError:
                continue
    raise ValueError(f"Invalid time format: {val}")


@app.template_filter("fmt_time")
def fmt_time_filter(val):
    try:
        t = _parse_time(val)
    except ValueError:
        return str(val)
    if t is None:
        return "Not scheduled"
    return datetime.combine(date.today(), t).strftime("%I:%M %p").lstrip("0")


@app.template_filter("fmt_time_input")
def fmt_time_input_filter(val):
    try:
        t = _parse_time(val)
    except ValueError:
        return ""
    return t.strftime("%H:%M") if t else ""


@app.template_filter("fmt_date")
def fmt_date_filter(val):
    if not val:
        return "—"
    if hasattr(val, "strftime"):
        return val.strftime("%d-%b-%Y")
    return str(val)


@app.template_filter("fmt_money")
def fmt_money_filter(val):
    try:
        return f"{float(val):,.0f}"
    except (TypeError, ValueError):
        return "0"


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("logged_in"):
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


@app.before_request
def _before_req():
    if request.endpoint and request.endpoint.startswith("static"):
        return None
    if request.endpoint == "test_db":
        return None
    _ensure_db_schema_once()
    return None


@app.context_processor
def inject_globals():
    return {
        "logged_in": bool(session.get("logged_in")),
        "current_username": session.get("username", "Organizer"),
    }


def _check_venue_and_slot(
    cursor,
    venue_id: int,
    event_date: str,
    start_time_str: str,
    end_time_str: str,
    expected_attendees: int,
    exclude_event_id: int | None = None,
):
    """Validate venue existence, availability, capacity, and overlapping time slots."""
    try:
        start_t = _parse_time(start_time_str)
        end_t = _parse_time(end_time_str)
    except ValueError:
        return False, "Please provide valid Start Time and End Time.", None

    if not event_date or start_t is None or end_t is None:
        return False, "Event Date, Start Time, and End Time are required.", None

    if start_t >= end_t:
        return False, "End time must be later than start time.", None

    cursor.execute("SELECT * FROM venues WHERE venue_id = %s", (venue_id,))
    venue = cursor.fetchone()
    if not venue:
        return False, "Selected venue was not found.", None

    if expected_attendees > int(venue["capacity"] or 0):
        return False, "Selected venue does not have sufficient capacity.", venue

    if not venue["availability"]:
        return (
            False,
            f"Venue Conflict: {venue['venue_name']} is currently marked as Not Available.",
            venue,
        )

    sql = """
        SELECT id, event_name, start_time, end_time
        FROM events
        WHERE venue_id = %s
          AND event_date = %s
          AND start_time IS NOT NULL
          AND end_time IS NOT NULL
          AND start_time < %s
          AND end_time > %s
    """
    params = [venue_id, event_date, end_t.strftime("%H:%M:%S"), start_t.strftime("%H:%M:%S")]
    if exclude_event_id is not None:
        sql += " AND id != %s"
        params.append(exclude_event_id)

    cursor.execute(sql, tuple(params))
    conflict = cursor.fetchone()
    if conflict:
        return (
            False,
            f"Venue Conflict: {venue['venue_name']} is already booked during this time.",
            venue,
        )

    return True, "Venue Available – Booking Confirmed.", venue


def _allocate_resource(cursor, event_id: int, resource_id: int, allocated_quantity: int):
    """Validate availability + overlap conflicts, save allocation, and reduce available quantity."""
    if allocated_quantity <= 0:
        return False, "Allocation quantity must be greater than zero."

    cursor.execute("SELECT * FROM events WHERE id = %s", (event_id,))
    event_row = cursor.fetchone()
    if not event_row:
        return False, "Selected event not found."

    cursor.execute("SELECT * FROM resources WHERE resource_id = %s", (resource_id,))
    resource = cursor.fetchone()
    if not resource:
        return False, "Selected resource not found."

    # Check overlapping event booking conflict for the same resource
    if event_row.get("event_date") and event_row.get("start_time") and event_row.get("end_time"):
        cursor.execute(
            """
            SELECT a.allocation_id, old_event.event_name
            FROM allocations a
            JOIN events old_event ON a.event_id = old_event.id
            WHERE a.resource_id = %s
              AND a.event_id != %s
              AND old_event.event_date = %s
              AND old_event.start_time IS NOT NULL
              AND old_event.end_time IS NOT NULL
              AND old_event.start_time < %s
              AND old_event.end_time > %s
            LIMIT 1
            """,
            (
                resource_id,
                event_id,
                event_row["event_date"],
                _parse_time(event_row["end_time"]).strftime("%H:%M:%S"),
                _parse_time(event_row["start_time"]).strftime("%H:%M:%S"),
            ),
        )
        if cursor.fetchone():
            return False, f"{resource['resource_name']} already allocated during this period."

    avail = int(resource["available_quantity"] or 0)
    if allocated_quantity > avail:
        return (
            False,
            f"Insufficient {resource['resource_name']} available. Only {avail} remaining.",
        )

    cursor.execute(
        """
        INSERT INTO allocations (event_id, resource_id, allocated_quantity)
        VALUES (%s, %s, %s)
        """,
        (event_id, resource_id, allocated_quantity),
    )

    new_avail = avail - allocated_quantity
    new_status = "In Use" if new_avail == 0 else "Available"
    cursor.execute(
        """
        UPDATE resources
        SET available_quantity = %s, status = %s
        WHERE resource_id = %s
        """,
        (new_avail, new_status, resource_id),
    )
    return True, f"Allocated {allocated_quantity} x {resource['resource_name']} to {event_row['event_name']}."


# Home page
@app.route("/")
def home():
    return render_template("index.html", active_page="home")


# Login page
@app.route("/login", methods=["GET", "POST"])
def login():
    error = ""

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        if username in ("organizer", "admin") and password == "admin123":
            session["logged_in"] = True
            session["username"] = username.capitalize()
            flash(f"Welcome back, {session['username']}!", "success")
            return redirect("/dashboard")
        error = "Invalid username or password!"

    return render_template("login.html", error=error)


# Logout
@app.route("/logout")
def logout():
    session.clear()
    flash("Logged out successfully.", "info")
    return redirect("/login")


# Dashboard
@app.route("/dashboard")
@login_required
def dashboard():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    cursor.execute("SELECT COUNT(*) AS cnt FROM events")
    total_events = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM events WHERE event_date >= CURDATE()")
    upcoming_events = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM venues")
    total_venues = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM venues WHERE availability = 1")
    available_venues = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM resources")
    total_resources = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) AS cnt FROM attendees")
    total_attendees = cursor.fetchone()["cnt"]

    cursor.execute(
        """
        SELECT e.*, v.venue_name
        FROM events e
        LEFT JOIN venues v ON e.venue_id = v.venue_id
        ORDER BY e.event_date ASC, e.start_time ASC
        LIMIT 6
        """
    )
    events_list = cursor.fetchall()

    cursor.execute("SELECT * FROM venues ORDER BY venue_id ASC LIMIT 5")
    venues_list = cursor.fetchall()

    cursor.execute("SELECT * FROM resources ORDER BY resource_id ASC LIMIT 5")
    resources_list = cursor.fetchall()

    cursor.execute("SELECT COUNT(*) AS cnt FROM vendors")
    total_vendors = cursor.fetchone()["cnt"]

    fin = get_financial_summary(cursor)
    att_stats = get_attendance_stats(cursor)

    cursor.execute(
        """
        SELECT ex.*, e.event_name
        FROM expenses ex
        JOIN events e ON ex.event_id = e.id
        WHERE ex.status = 'Pending'
        ORDER BY ex.expense_id DESC
        LIMIT 5
        """
    )
    pending_expenses = cursor.fetchall()

    cursor.execute(
        "SELECT * FROM notifications ORDER BY notification_id DESC LIMIT 5"
    )
    recent_notifications = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "dashboard.html",
        active_page="dashboard",
        total_events=total_events,
        upcoming_events=upcoming_events,
        total_venues=total_venues,
        available_venues=available_venues,
        total_resources=total_resources,
        total_attendees=total_attendees,
        total_vendors=total_vendors,
        fin=fin,
        att_stats=att_stats,
        pending_expenses=pending_expenses,
        recent_notifications=recent_notifications,
        events_list=events_list,
        venues_list=venues_list,
        resources_list=resources_list,
    )


# Event management
@app.route("/events", methods=["GET", "POST"])
@login_required
def event_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        name = request.form["name"].strip()
        date_val = request.form["date"]
        event_type = request.form["type"]
        budget = request.form["budget"]
        venue_id = int(request.form["venue_id"])
        expected_attendees = int(request.form["expected_attendees"])
        start_time = request.form["start_time"]
        end_time = request.form["end_time"]

        ok, msg, _ = _check_venue_and_slot(
            cursor, venue_id, date_val, start_time, end_time, expected_attendees
        )
        if not ok:
            flash(msg, "danger")
            cursor.close()
            connection.close()
            return redirect("/events")

        cursor.execute(
            """
            INSERT INTO events
            (event_name, event_date, event_type, budget,
             venue_id, expected_attendees, start_time, end_time, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'Confirmed')
            """,
            (
                name,
                date_val,
                event_type,
                budget,
                venue_id,
                expected_attendees,
                start_time,
                end_time,
            ),
        )
        new_id = cursor.lastrowid
        connection.commit()
        cursor.close()
        connection.close()

        flash(f"Event '{name}' created. {msg}", "success")
        return redirect(url_for("event_details", event_id=new_id))

    cursor.execute("SELECT * FROM venues WHERE availability = 1 ORDER BY venue_name ASC")
    venues = cursor.fetchall()

    cursor.execute(
        """
        SELECT e.id, e.event_name AS name,
               e.event_date AS date,
               e.event_type AS type,
               e.budget, e.expected_attendees,
               e.start_time, e.end_time, e.status,
               v.venue_name
        FROM events e
        LEFT JOIN venues v ON e.venue_id = v.venue_id
        ORDER BY e.event_date ASC, e.id DESC
        """
    )
    events = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "events.html",
        active_page="events",
        events=events,
        venues=venues,
    )


# View Event Details (Day 1 & Day 5)
@app.route("/events/<int:event_id>")
@login_required
def event_details(event_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    cursor.execute(
        """
        SELECT e.*, v.venue_name, v.location AS venue_location,
               v.capacity AS venue_capacity, v.cost_per_day AS venue_cost,
               v.availability AS venue_availability
        FROM events e
        LEFT JOIN venues v ON e.venue_id = v.venue_id
        WHERE e.id = %s
        """,
        (event_id,),
    )
    event = cursor.fetchone()
    if not event:
        cursor.close()
        connection.close()
        flash("Event not found.", "danger")
        return redirect("/events")

    cursor.execute(
        """
        SELECT a.allocation_id, a.allocated_quantity,
               r.resource_id, r.resource_name, r.resource_type, r.available_quantity
        FROM allocations a
        JOIN resources r ON a.resource_id = r.resource_id
        WHERE a.event_id = %s
        """,
        (event_id,),
    )
    allocations = cursor.fetchall()

    cursor.execute("SELECT * FROM resources ORDER BY resource_name ASC")
    resources = cursor.fetchall()

    cursor.execute(
        """
        SELECT a.*, att.check_in_time
        FROM attendees a
        LEFT JOIN attendance att ON a.attendee_id = att.attendee_id
        WHERE a.event_id = %s
        ORDER BY a.attendee_id DESC
        """,
        (event_id,),
    )
    attendees = cursor.fetchall()

    cursor.execute(
        """
        SELECT ev.*, v.vendor_name, v.service_category, v.contact_person, v.phone, v.contract_id
        FROM event_vendors ev
        JOIN vendors v ON ev.vendor_id = v.vendor_id
        WHERE ev.event_id = %s
        ORDER BY ev.id DESC
        """,
        (event_id,),
    )
    assigned_vendors = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "event_details.html",
        active_page="events",
        event=event,
        allocations=allocations,
        resources=resources,
        attendees=attendees,
        assigned_vendors=assigned_vendors,
    )


# Edit event
@app.route("/edit-event/<int:event_id>", methods=["GET", "POST"])
@login_required
def edit_event(event_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        name = request.form["name"].strip()
        date_val = request.form["date"]
        event_type = request.form["type"]
        budget = request.form["budget"]
        venue_id = int(request.form["venue_id"])
        expected_attendees = int(request.form["expected_attendees"])
        start_time = request.form["start_time"]
        end_time = request.form["end_time"]
        status = request.form.get("status", "Confirmed")

        ok, msg, _ = _check_venue_and_slot(
            cursor,
            venue_id,
            date_val,
            start_time,
            end_time,
            expected_attendees,
            exclude_event_id=event_id,
        )
        if not ok:
            flash(msg, "danger")
            cursor.close()
            connection.close()
            return redirect(url_for("edit_event", event_id=event_id))

        cursor.execute(
            """
            UPDATE events
            SET event_name = %s,
                event_date = %s,
                event_type = %s,
                budget = %s,
                venue_id = %s,
                expected_attendees = %s,
                start_time = %s,
                end_time = %s,
                status = %s
            WHERE id = %s
            """,
            (
                name,
                date_val,
                event_type,
                budget,
                venue_id,
                expected_attendees,
                start_time,
                end_time,
                status,
                event_id,
            ),
        )
        connection.commit()
        cursor.close()
        connection.close()

        flash(f"Event '{name}' updated. {msg}", "success")
        return redirect(url_for("event_details", event_id=event_id))

    cursor.execute("SELECT * FROM events WHERE id = %s", (event_id,))
    event = cursor.fetchone()
    if not event:
        cursor.close()
        connection.close()
        flash("Event not found.", "danger")
        return redirect("/events")

    cursor.execute("SELECT * FROM venues ORDER BY venue_name ASC")
    venues = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "edit_event.html",
        active_page="events",
        event=event,
        venues=venues,
    )


# Delete event (restoring resource allocations safely before delete)
@app.route("/delete-event/<int:event_id>")
@login_required
def delete_event(event_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    try:
        cursor.execute(
            "SELECT allocation_id, resource_id, allocated_quantity FROM allocations WHERE event_id = %s",
            (event_id,),
        )
        for alloc in cursor.fetchall():
            cursor.execute(
                """
                UPDATE resources
                SET available_quantity = LEAST(quantity, available_quantity + %s),
                    status = 'Available'
                WHERE resource_id = %s
                """,
                (alloc["allocated_quantity"], alloc["resource_id"]),
            )

        cursor.execute("DELETE FROM allocations WHERE event_id = %s", (event_id,))
        cursor.execute("DELETE FROM attendees WHERE event_id = %s", (event_id,))
        cursor.execute("DELETE FROM events WHERE id = %s", (event_id,))
        connection.commit()
        flash("Event deleted and any allocated resources were restored.", "success")
    except Exception as e:
        connection.rollback()
        flash(f"Delete failed: {e}", "danger")
    finally:
        cursor.close()
        connection.close()

    return redirect("/events")


# Venue management
@app.route("/venues", methods=["GET", "POST"])
@login_required
def venue_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        venue_name = request.form["venue_name"].strip()
        location = request.form["location"].strip()
        capacity = int(request.form["capacity"])
        availability = int(request.form["availability"])
        cost_per_day = request.form["cost_per_day"]

        if capacity <= 0:
            flash("Capacity must be greater than zero.", "danger")
            cursor.close()
            connection.close()
            return redirect("/venues")

        cursor.execute(
            """
            INSERT INTO venues
            (venue_name, location, capacity, availability, cost_per_day)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (venue_name, location, capacity, availability, cost_per_day),
        )
        connection.commit()
        cursor.close()
        connection.close()
        flash(f"Venue '{venue_name}' added successfully.", "success")
        return redirect("/venues")

    cursor.execute("SELECT * FROM venues ORDER BY venue_id ASC")
    venues = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template("venues.html", active_page="venues", venues=venues)


# Edit venue
@app.route("/edit-venue/<int:venue_id>", methods=["GET", "POST"])
@login_required
def edit_venue(venue_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        venue_name = request.form["venue_name"].strip()
        location = request.form["location"].strip()
        capacity = int(request.form["capacity"])
        availability = int(request.form["availability"])
        cost_per_day = request.form["cost_per_day"]

        cursor.execute(
            """
            UPDATE venues
            SET venue_name=%s, location=%s, capacity=%s,
                availability=%s, cost_per_day=%s
            WHERE venue_id=%s
            """,
            (venue_name, location, capacity, availability, cost_per_day, venue_id),
        )
        connection.commit()
        cursor.close()
        connection.close()
        flash(f"Venue '{venue_name}' updated.", "success")
        return redirect("/venues")

    cursor.execute("SELECT * FROM venues WHERE venue_id=%s", (venue_id,))
    venue = cursor.fetchone()
    cursor.close()
    connection.close()

    if not venue:
        flash("Venue not found.", "danger")
        return redirect("/venues")

    return render_template("edit_venue.html", active_page="venues", venue=venue)


# Delete venue
@app.route("/delete-venue/<int:venue_id>")
@login_required
def delete_venue(venue_id):
    connection = get_db_connection()
    cursor = connection.cursor()
    try:
        cursor.execute("DELETE FROM venues WHERE venue_id = %s", (venue_id,))
        connection.commit()
        flash("Venue deleted successfully.", "success")
    except Exception as e:
        connection.rollback()
        flash(f"Could not delete venue: {e}", "danger")
    finally:
        cursor.close()
        connection.close()
    return redirect("/venues")


# Resource management
@app.route("/resources", methods=["GET", "POST"])
@login_required
def resource_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        resource_name = request.form["resource_name"].strip()
        resource_type = request.form["resource_type"].strip()
        quantity = int(request.form["quantity"])
        available_quantity = int(request.form["available_quantity"])

        if available_quantity > quantity or available_quantity < 0:
            flash("Available quantity must be between 0 and Total Quantity.", "danger")
            cursor.close()
            connection.close()
            return redirect("/resources")

        status = "Available" if available_quantity > 0 else "In Use"

        cursor.execute(
            """
            INSERT INTO resources
            (resource_name, resource_type, quantity, available_quantity, status)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (resource_name, resource_type, quantity, available_quantity, status),
        )
        connection.commit()
        cursor.close()
        connection.close()
        flash(f"Resource '{resource_name}' added.", "success")
        return redirect("/resources")

    cursor.execute("SELECT * FROM resources ORDER BY resource_id ASC")
    resources = cursor.fetchall()
    cursor.close()
    connection.close()

    return render_template("resources.html", active_page="resources", resources=resources)


# Edit resource
@app.route("/edit-resource/<int:resource_id>", methods=["GET", "POST"])
@login_required
def edit_resource(resource_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        resource_name = request.form["resource_name"].strip()
        resource_type = request.form["resource_type"].strip()
        quantity = int(request.form["quantity"])
        available_quantity = int(request.form["available_quantity"])

        if available_quantity > quantity or available_quantity < 0:
            flash("Available quantity cannot exceed total quantity.", "danger")
            cursor.close()
            connection.close()
            return redirect(url_for("edit_resource", resource_id=resource_id))

        status = request.form.get("status") or (
            "Available" if available_quantity > 0 else "In Use"
        )

        cursor.execute(
            """
            UPDATE resources
            SET resource_name=%s, resource_type=%s,
                quantity=%s, available_quantity=%s, status=%s
            WHERE resource_id=%s
            """,
            (
                resource_name,
                resource_type,
                quantity,
                available_quantity,
                status,
                resource_id,
            ),
        )
        connection.commit()
        cursor.close()
        connection.close()
        flash(f"Resource '{resource_name}' updated.", "success")
        return redirect("/resources")

    cursor.execute("SELECT * FROM resources WHERE resource_id=%s", (resource_id,))
    resource = cursor.fetchone()
    cursor.close()
    connection.close()

    if not resource:
        flash("Resource not found.", "danger")
        return redirect("/resources")

    return render_template("edit_resource.html", active_page="resources", resource=resource)


# Delete resource
@app.route("/delete-resource/<int:resource_id>")
@login_required
def delete_resource(resource_id):
    connection = get_db_connection()
    cursor = connection.cursor()
    try:
        cursor.execute("DELETE FROM allocations WHERE resource_id = %s", (resource_id,))
        cursor.execute("DELETE FROM resources WHERE resource_id = %s", (resource_id,))
        connection.commit()
        flash("Resource deleted.", "success")
    except Exception as e:
        connection.rollback()
        flash(f"Could not delete resource: {e}", "danger")
    finally:
        cursor.close()
        connection.close()
    return redirect("/resources")


# Resource Allocation
@app.route("/allocations", methods=["GET", "POST"])
@login_required
def allocation_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        event_id = int(request.form["event_id"])
        resource_id = int(request.form["resource_id"])
        allocated_quantity = int(request.form["allocated_quantity"])
        next_url = request.form.get("next") or "/allocations"

        ok, msg = _allocate_resource(cursor, event_id, resource_id, allocated_quantity)
        if ok:
            connection.commit()
            flash(msg, "success")
        else:
            connection.rollback()
            flash(msg, "danger")

        cursor.close()
        connection.close()
        return redirect(next_url)

    cursor.execute(
        "SELECT id, event_name, event_date, start_time, end_time FROM events ORDER BY event_date ASC"
    )
    events = cursor.fetchall()

    cursor.execute("SELECT * FROM resources ORDER BY resource_id ASC")
    resources = cursor.fetchall()

    cursor.execute(
        """
        SELECT a.allocation_id,
               e.id AS event_id,
               e.event_name,
               e.event_date,
               e.start_time,
               e.end_time,
               r.resource_name,
               r.resource_type,
               a.allocated_quantity
        FROM allocations a
        JOIN events e ON a.event_id = e.id
        JOIN resources r ON a.resource_id = r.resource_id
        ORDER BY a.allocation_id DESC
        """
    )
    allocations = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "allocations.html",
        active_page="allocations",
        events=events,
        resources=resources,
        allocations=allocations,
    )


@app.route("/release-allocation/<int:allocation_id>", methods=["POST"])
@login_required
def release_allocation(allocation_id):
    next_url = request.form.get("next") or "/allocations"
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    cursor.execute("SELECT * FROM allocations WHERE allocation_id = %s", (allocation_id,))
    alloc = cursor.fetchone()
    if alloc:
        cursor.execute(
            """
            UPDATE resources
            SET available_quantity = LEAST(quantity, available_quantity + %s),
                status = 'Available'
            WHERE resource_id = %s
            """,
            (alloc["allocated_quantity"], alloc["resource_id"]),
        )
        cursor.execute("DELETE FROM allocations WHERE allocation_id = %s", (allocation_id,))
        connection.commit()
        flash("Resource allocation released and available quantity restored.", "success")
    else:
        flash("Allocation not found.", "danger")

    cursor.close()
    connection.close()
    return redirect(next_url)


# Scheduling & Conflict Detection (Day 4)
@app.route("/scheduling", methods=["GET", "POST"])
@login_required
def scheduling_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        existing_event_id = request.form.get("existing_event_id", "").strip()
        name = request.form.get("name", "").strip()
        event_type = request.form.get("type", "Technical").strip()
        event_date = request.form.get("date", "").strip()
        start_time = request.form.get("start_time", "").strip()
        end_time = request.form.get("end_time", "").strip()
        venue_id = int(request.form["venue_id"])
        expected_attendees = int(request.form.get("expected_attendees") or 0)
        budget = request.form.get("budget") or 0

        exclude_id = int(existing_event_id) if existing_event_id else None
        ok, msg, _ = _check_venue_and_slot(
            cursor,
            venue_id,
            event_date,
            start_time,
            end_time,
            expected_attendees,
            exclude_event_id=exclude_id,
        )

        if not ok:
            flash(msg, "danger")
            cursor.close()
            connection.close()
            return redirect("/scheduling")

        if existing_event_id:
            cursor.execute(
                """
                UPDATE events
                SET venue_id = %s, event_date = %s, start_time = %s, end_time = %s,
                    expected_attendees = %s, status = 'Confirmed'
                WHERE id = %s
                """,
                (
                    venue_id,
                    event_date,
                    start_time,
                    end_time,
                    expected_attendees,
                    int(existing_event_id),
                ),
            )
        else:
            if not name:
                flash("Event Name is required when creating a new scheduled event.", "danger")
                cursor.close()
                connection.close()
                return redirect("/scheduling")
            cursor.execute(
                """
                INSERT INTO events
                (event_name, event_date, event_type, budget, venue_id,
                 expected_attendees, start_time, end_time, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'Confirmed')
                """,
                (
                    name,
                    event_date,
                    event_type,
                    budget,
                    venue_id,
                    expected_attendees,
                    start_time,
                    end_time,
                ),
            )

        connection.commit()
        cursor.close()
        connection.close()
        flash(msg, "success")
        return redirect("/scheduling")

    cursor.execute(
        """
        SELECT e.*, v.venue_name, v.capacity
        FROM events e
        LEFT JOIN venues v ON e.venue_id = v.venue_id
        ORDER BY e.event_date ASC, e.start_time ASC
        """
    )
    scheduled_events = cursor.fetchall()

    cursor.execute("SELECT * FROM venues ORDER BY venue_name ASC")
    venues = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "scheduling.html",
        active_page="scheduling",
        scheduled_events=scheduled_events,
        venues=venues,
    )


@app.route("/api/check-availability", methods=["POST"])
@login_required
def api_check_availability():
    data = request.get_json(silent=True) or request.form
    venue_id = data.get("venue_id")
    event_date = (data.get("date") or "").strip()
    start_time = (data.get("start_time") or "").strip()
    end_time = (data.get("end_time") or "").strip()
    expected_attendees = int(data.get("expected_attendees") or 0)
    exclude_id = data.get("exclude_event_id")
    exclude_id = int(exclude_id) if exclude_id else None

    if not venue_id:
        return jsonify({"ok": False, "message": "Please select a venue."}), 400

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    ok, msg, _ = _check_venue_and_slot(
        cursor,
        int(venue_id),
        event_date,
        start_time,
        end_time,
        expected_attendees,
        exclude_event_id=exclude_id,
    )
    cursor.close()
    connection.close()
    return jsonify({"ok": ok, "message": msg})


# Day 5 Integrated 11-Step Workflow
@app.route("/workflow", methods=["GET", "POST"])
@login_required
def workflow_page():
    draft = session.get("workflow_draft", {})
    step = request.args.get("step", type=int) or int(draft.get("step", 1))
    step = max(1, min(step, 4))

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    cursor.execute("SELECT * FROM venues ORDER BY venue_name ASC")
    venues = cursor.fetchall()

    cursor.execute("SELECT * FROM resources ORDER BY resource_id ASC")
    resources = cursor.fetchall()

    if request.method == "POST":
        action = request.form.get("action", "")

        if action == "reset":
            session.pop("workflow_draft", None)
            cursor.close()
            connection.close()
            return redirect(url_for("workflow_page", step=1))

        # Step 1 (Workflow Steps 3-5): Create Event + Select Venue + Check Capacity
        if action == "step1":
            name = request.form.get("name", "").strip()
            event_type = request.form.get("type", "Technical").strip()
            budget = request.form.get("budget", "0").strip()
            expected_attendees = int(request.form.get("expected_attendees") or 0)
            venue_id = int(request.form["venue_id"])

            cursor.execute("SELECT * FROM venues WHERE venue_id = %s", (venue_id,))
            venue = cursor.fetchone()
            if not venue:
                flash("Selected venue not found.", "danger")
                cursor.close()
                connection.close()
                return redirect(url_for("workflow_page", step=1))

            if expected_attendees > int(venue["capacity"] or 0):
                draft.update(
                    {
                        "step": 1,
                        "name": name,
                        "type": event_type,
                        "budget": budget,
                        "expected_attendees": expected_attendees,
                        "venue_id": venue_id,
                    }
                )
                session["workflow_draft"] = draft
                flash("Selected venue does not have sufficient capacity.", "danger")
                cursor.close()
                connection.close()
                return redirect(url_for("workflow_page", step=1))

            draft.update(
                {
                    "step": 2,
                    "name": name,
                    "type": event_type,
                    "budget": budget,
                    "expected_attendees": expected_attendees,
                    "venue_id": venue_id,
                    "venue_name": venue["venue_name"],
                    "venue_capacity": venue["capacity"],
                }
            )
            session["workflow_draft"] = draft
            flash("Capacity check passed. Proceed to schedule date and time.", "success")
            cursor.close()
            connection.close()
            return redirect(url_for("workflow_page", step=2))

        # Step 2 (Workflow Steps 6-7): Schedule Event + Check Venue Conflict
        if action == "step2":
            if not draft.get("venue_id"):
                cursor.close()
                connection.close()
                return redirect(url_for("workflow_page", step=1))

            event_date = request.form.get("date", "").strip()
            start_time = request.form.get("start_time", "").strip()
            end_time = request.form.get("end_time", "").strip()

            ok, msg, _ = _check_venue_and_slot(
                cursor,
                int(draft["venue_id"]),
                event_date,
                start_time,
                end_time,
                int(draft["expected_attendees"]),
            )
            draft.update({"date": event_date, "start_time": start_time, "end_time": end_time})

            if not ok:
                draft["step"] = 2
                session["workflow_draft"] = draft
                flash(msg, "danger")
                cursor.close()
                connection.close()
                return redirect(url_for("workflow_page", step=2))

            draft["step"] = 3
            session["workflow_draft"] = draft
            flash(msg, "success")
            cursor.close()
            connection.close()
            return redirect(url_for("workflow_page", step=3))

        # Step 3 (Workflow Steps 8-9): Allocate Resources + Check Resource Availability
        if action == "step3":
            if not draft.get("date"):
                cursor.close()
                connection.close()
                return redirect(url_for("workflow_page", step=2))

            selected = []
            for res in resources:
                qty = request.form.get(f"qty_{res['resource_id']}", type=int) or 0
                if qty <= 0:
                    continue

                # Check resource overlap against existing scheduled events
                cursor.execute(
                    """
                    SELECT a.allocation_id
                    FROM allocations a
                    JOIN events old_ev ON a.event_id = old_ev.id
                    WHERE a.resource_id = %s
                      AND old_ev.event_date = %s
                      AND old_ev.start_time IS NOT NULL
                      AND old_ev.end_time IS NOT NULL
                      AND old_ev.start_time < %s
                      AND old_ev.end_time > %s
                    LIMIT 1
                    """,
                    (
                        res["resource_id"],
                        draft["date"],
                        _parse_time(draft["end_time"]).strftime("%H:%M:%S"),
                        _parse_time(draft["start_time"]).strftime("%H:%M:%S"),
                    ),
                )
                if cursor.fetchone():
                    flash(
                        f"{res['resource_name']} already allocated during this period.",
                        "danger",
                    )
                    cursor.close()
                    connection.close()
                    return redirect(url_for("workflow_page", step=3))

                if qty > int(res["available_quantity"] or 0):
                    flash(
                        f"Insufficient {res['resource_name']} available. Only {res['available_quantity']} remaining.",
                        "danger",
                    )
                    cursor.close()
                    connection.close()
                    return redirect(url_for("workflow_page", step=3))

                selected.append(
                    {
                        "resource_id": res["resource_id"],
                        "resource_name": res["resource_name"],
                        "resource_type": res["resource_type"],
                        "quantity": qty,
                    }
                )

            draft["allocations"] = selected
            draft["step"] = 4
            session["workflow_draft"] = draft
            flash("Resource availability verified. Confirm your event booking.", "success")
            cursor.close()
            connection.close()
            return redirect(url_for("workflow_page", step=4))

        # Step 4 (Workflow Steps 10-11): Confirm Event -> Display Event Details
        if action == "confirm":
            ok, msg, _ = _check_venue_and_slot(
                cursor,
                int(draft["venue_id"]),
                draft["date"],
                draft["start_time"],
                draft["end_time"],
                int(draft["expected_attendees"]),
            )
            if not ok:
                flash(msg, "danger")
                cursor.close()
                connection.close()
                return redirect(url_for("workflow_page", step=2))

            cursor.execute(
                """
                INSERT INTO events
                (event_name, event_date, event_type, budget, venue_id,
                 expected_attendees, start_time, end_time, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'Confirmed')
                """,
                (
                    draft["name"],
                    draft["date"],
                    draft["type"],
                    draft["budget"],
                    int(draft["venue_id"]),
                    int(draft["expected_attendees"]),
                    draft["start_time"],
                    draft["end_time"],
                ),
            )
            new_event_id = cursor.lastrowid

            for item in draft.get("allocations", []):
                alloc_ok, alloc_msg = _allocate_resource(
                    cursor,
                    new_event_id,
                    int(item["resource_id"]),
                    int(item["quantity"]),
                )
                if not alloc_ok:
                    connection.rollback()
                    flash(alloc_msg, "danger")
                    cursor.close()
                    connection.close()
                    return redirect(url_for("workflow_page", step=3))

            connection.commit()
            session.pop("workflow_draft", None)
            cursor.close()
            connection.close()
            flash("Venue Available – Booking Confirmed.", "success")
            return redirect(url_for("event_details", event_id=new_event_id))

    prev_allocs = {
        int(item["resource_id"]): int(item["quantity"])
        for item in draft.get("allocations", [])
    }

    cursor.close()
    connection.close()

    return render_template(
        "workflow.html",
        active_page="workflow",
        step=step,
        draft=draft,
        prev_allocs=prev_allocs,
        venues=venues,
        resources=resources,
    )


# Attendee management (Milestone 2: Categories, Validation, Duplicate Prevention & Tickets)
@app.route("/attendees", methods=["GET", "POST"])
@login_required
def attendee_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        event_id = request.form.get("event_id", type=int) or 0
        attendee_name = request.form.get("attendee_name", "")
        email = request.form.get("email", "")
        phone = request.form.get("phone", "")
        category = request.form.get("category", "General")
        ticket_type = request.form.get("ticket_type", "Standard")

        ok, msg, created = register_attendee_record(
            cursor, event_id, attendee_name, email, phone, category, ticket_type
        )
        if ok:
            if created:
                send_and_log_notification(
                    cursor,
                    recipient=created["email"],
                    notification_type="Registration",
                    subject=f"Registration Confirmed: {created['event_name']} ({created['ticket_id']})",
                    message=(
                        f"Hello {created['attendee_name']}, your registration for {created['event_name']} "
                        f"is confirmed! Ticket ID: {created['ticket_id']} ({created['category']})."
                    ),
                    event_id=event_id,
                )
            connection.commit()
            flash(msg, "success")
            cursor.close()
            connection.close()
            if request.form.get("open_ticket") == "1" and created:
                return redirect(url_for("view_ticket", ticket_id=created["ticket_id"]))
            return redirect("/attendees")

        connection.rollback()
        flash(msg, "danger")
        cursor.close()
        connection.close()
        return redirect("/attendees")

    search = request.args.get("q", "").strip()
    filter_event = request.args.get("event_id", type=int)
    filter_category = request.args.get("category", "").strip()
    filter_status = request.args.get("status", "").strip()

    query = """
        SELECT a.*, e.event_name, e.event_date,
               CASE WHEN att.attendance_id IS NOT NULL THEN 1 ELSE 0 END AS is_checked_in,
               att.check_in_time
        FROM attendees a
        LEFT JOIN events e ON a.event_id = e.id
        LEFT JOIN attendance att ON a.attendee_id = att.attendee_id
        WHERE 1=1
    """
    params = []
    if search:
        query += " AND (a.attendee_name LIKE %s OR a.email LIKE %s OR a.ticket_id LIKE %s)"
        like = f"%{search}%"
        params.extend([like, like, like])
    if filter_event:
        query += " AND a.event_id = %s"
        params.append(filter_event)
    if filter_category:
        query += " AND a.category = %s"
        params.append(filter_category)
    if filter_status:
        query += " AND a.status = %s"
        params.append(filter_status)
    query += " ORDER BY a.attendee_id DESC"

    cursor.execute(query, tuple(params))
    attendees = cursor.fetchall()

    stats = get_attendance_stats(cursor, filter_event)

    cursor.execute(
        "SELECT COUNT(*) AS vip_cnt FROM attendees WHERE category = 'VIP' AND status != 'Cancelled'"
    )
    vip_count = cursor.fetchone()["vip_cnt"]

    cursor.execute("SELECT id, event_name, event_date FROM events ORDER BY event_date ASC")
    events = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "attendees.html",
        active_page="attendees",
        attendees=attendees,
        events=events,
        categories=ATTENDEE_CATEGORIES,
        ticket_types=TICKET_TYPES,
        stats=stats,
        vip_count=vip_count,
        search=search,
        filter_event=filter_event,
        filter_category=filter_category,
        filter_status=filter_status,
    )


@app.route("/edit-attendee/<int:attendee_id>", methods=["GET", "POST"])
@login_required
def edit_attendee(attendee_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        event_id = request.form.get("event_id", type=int) or 0
        attendee_name = request.form.get("attendee_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        category = request.form.get("category", "General").strip()
        ticket_type = request.form.get("ticket_type", "Standard").strip()
        status = request.form.get("status", "Active").strip()

        if not attendee_name or not email or not phone:
            flash("Name, Email, and Phone are required.", "danger")
            cursor.close()
            connection.close()
            return redirect(url_for("edit_attendee", attendee_id=attendee_id))

        cursor.execute(
            """
            SELECT attendee_id FROM attendees
            WHERE event_id = %s AND LOWER(email) = %s AND status != 'Cancelled' AND attendee_id != %s
            LIMIT 1
            """,
            (event_id, email, attendee_id),
        )
        if status != "Cancelled" and cursor.fetchone():
            flash("Duplicate registration: Another active attendee with this email exists for the event.", "danger")
            cursor.close()
            connection.close()
            return redirect(url_for("edit_attendee", attendee_id=attendee_id))

        cursor.execute(
            """
            UPDATE attendees
            SET event_id = %s, attendee_name = %s, email = %s, phone = %s,
                category = %s, ticket_type = %s, status = %s
            WHERE attendee_id = %s
            """,
            (event_id, attendee_name, email, phone, category, ticket_type, status, attendee_id),
        )
        connection.commit()
        cursor.close()
        connection.close()
        flash("Attendee updated successfully.", "success")
        return redirect("/attendees")

    cursor.execute("SELECT * FROM attendees WHERE attendee_id = %s", (attendee_id,))
    attendee = cursor.fetchone()
    if not attendee:
        cursor.close()
        connection.close()
        flash("Attendee not found.", "danger")
        return redirect("/attendees")

    cursor.execute("SELECT id, event_name FROM events ORDER BY event_date ASC")
    events = cursor.fetchall()
    cursor.close()
    connection.close()

    return render_template(
        "edit_attendee.html",
        active_page="attendees",
        attendee=attendee,
        events=events,
        categories=ATTENDEE_CATEGORIES,
        ticket_types=TICKET_TYPES,
    )


@app.route("/cancel-attendee/<int:attendee_id>", methods=["POST"])
@login_required
def cancel_attendee(attendee_id):
    next_url = request.form.get("next") or "/attendees"
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute("SELECT attendee_name, ticket_id FROM attendees WHERE attendee_id = %s", (attendee_id,))
    row = cursor.fetchone()
    if row:
        cursor.execute("UPDATE attendees SET status = 'Cancelled' WHERE attendee_id = %s", (attendee_id,))
        connection.commit()
        flash(f"Registration cancelled for {row['attendee_name']} ({row['ticket_id']}). Ticket is now inactive.", "warning")
    else:
        flash("Attendee not found.", "danger")
    cursor.close()
    connection.close()
    return redirect(next_url)


@app.route("/reactivate-attendee/<int:attendee_id>", methods=["POST"])
@login_required
def reactivate_attendee(attendee_id):
    next_url = request.form.get("next") or "/attendees"
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute("SELECT * FROM attendees WHERE attendee_id = %s", (attendee_id,))
    row = cursor.fetchone()
    if row:
        cursor.execute("UPDATE attendees SET status = 'Active' WHERE attendee_id = %s", (attendee_id,))
        connection.commit()
        flash(f"Registration reactivated for {row['attendee_name']} ({row['ticket_id']}).", "success")
    cursor.close()
    connection.close()
    return redirect(next_url)


@app.route("/delete-attendee/<int:attendee_id>", methods=["POST"])
@login_required
def delete_attendee(attendee_id):
    connection = get_db_connection()
    cursor = connection.cursor()
    cursor.execute("DELETE FROM attendance WHERE attendee_id = %s", (attendee_id,))
    cursor.execute("DELETE FROM attendees WHERE attendee_id = %s", (attendee_id,))
    connection.commit()
    cursor.close()
    connection.close()
    flash("Attendee record deleted.", "success")
    return redirect("/attendees")


# Digital Tickets, QR Codes & Verification (Milestone 2 Day 2)
@app.route("/qr/<ticket_id>.png")
@login_required
def ticket_qr_image(ticket_id):
    png_bytes = build_qr_png_bytes(f"EVENTSPHERE|{ticket_id.strip().upper()}")
    return Response(png_bytes, mimetype="image/png")


@app.route("/tickets")
@login_required
def tickets_list():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute(
        """
        SELECT a.*, e.event_name, e.event_date, v.venue_name,
               CASE WHEN att.attendance_id IS NOT NULL THEN 1 ELSE 0 END AS is_checked_in
        FROM attendees a
        LEFT JOIN events e ON a.event_id = e.id
        LEFT JOIN venues v ON e.venue_id = v.venue_id
        LEFT JOIN attendance att ON a.attendee_id = att.attendee_id
        ORDER BY a.attendee_id DESC
        """
    )
    tickets = cursor.fetchall()
    cursor.close()
    connection.close()
    return render_template("verify_ticket.html", active_page="tickets", tickets=tickets, result=None)


@app.route("/tickets/<ticket_id>")
@login_required
def view_ticket(ticket_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    ok, msg, ticket = verify_and_checkin_ticket(cursor, ticket_id, perform_checkin=False)
    cursor.close()
    connection.close()

    if not ticket:
        flash(msg, "danger")
        return redirect("/attendees")

    return render_template(
        "ticket.html",
        active_page="tickets",
        ticket=ticket,
        verify_ok=ok,
        verify_message=msg,
    )


@app.route("/verify-ticket", methods=["GET", "POST"])
@login_required
def verify_ticket():
    result = None
    query_ticket = (request.values.get("ticket_id") or "").strip()

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if query_ticket:
        ok, msg, ticket = verify_and_checkin_ticket(cursor, query_ticket, perform_checkin=False)
        result = {"ok": ok, "message": msg, "ticket": ticket, "query": query_ticket}

    cursor.execute(
        """
        SELECT a.*, e.event_name, e.event_date, v.venue_name,
               CASE WHEN att.attendance_id IS NOT NULL THEN 1 ELSE 0 END AS is_checked_in
        FROM attendees a
        LEFT JOIN events e ON a.event_id = e.id
        LEFT JOIN venues v ON e.venue_id = v.venue_id
        LEFT JOIN attendance att ON a.attendee_id = att.attendee_id
        ORDER BY a.attendee_id DESC
        """
    )
    tickets = cursor.fetchall()
    cursor.close()
    connection.close()

    return render_template(
        "verify_ticket.html",
        active_page="tickets",
        tickets=tickets,
        result=result,
    )


# Attendance Tracking & QR Check-in (Milestone 2 Day 3)
@app.route("/attendance", methods=["GET", "POST"])
@login_required
def attendance_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    last_scan = None
    if request.method == "POST":
        raw_qr = request.form.get("ticket_id", "").strip()
        ok, msg, ticket = verify_and_checkin_ticket(cursor, raw_qr, perform_checkin=True)
        if ok:
            connection.commit()
            flash(msg, "success")
        else:
            connection.rollback()
            flash(msg, "danger")
        last_scan = {"ok": ok, "message": msg, "ticket": ticket}

    filter_event = request.args.get("event_id", type=int)
    search = request.args.get("q", "").strip()

    stats = get_attendance_stats(cursor, filter_event)

    rec_query = """
        SELECT att.attendance_id, att.ticket_id, att.check_in_time, att.status,
               a.attendee_id, a.attendee_name, a.email, a.category,
               e.id AS event_id, e.event_name, e.event_date
        FROM attendance att
        JOIN attendees a ON att.attendee_id = a.attendee_id
        JOIN events e ON att.event_id = e.id
        WHERE 1=1
    """
    params = []
    if filter_event:
        rec_query += " AND att.event_id = %s"
        params.append(filter_event)
    if search:
        rec_query += " AND (a.attendee_name LIKE %s OR a.email LIKE %s OR att.ticket_id LIKE %s)"
        like = f"%{search}%"
        params.extend([like, like, like])
    rec_query += " ORDER BY att.check_in_time DESC"

    cursor.execute(rec_query, tuple(params))
    records = cursor.fetchall()

    # Also list active non-checked-in registrations for quick cancellation / management
    reg_query = """
        SELECT a.*, e.event_name,
               CASE WHEN att.attendance_id IS NOT NULL THEN 1 ELSE 0 END AS is_checked_in
        FROM attendees a
        LEFT JOIN events e ON a.event_id = e.id
        LEFT JOIN attendance att ON a.attendee_id = att.attendee_id
        WHERE 1=1
    """
    reg_params = []
    if filter_event:
        reg_query += " AND a.event_id = %s"
        reg_params.append(filter_event)
    reg_query += " ORDER BY a.attendee_id DESC"
    cursor.execute(reg_query, tuple(reg_params))
    registrations = cursor.fetchall()

    cursor.execute("SELECT id, event_name, event_date FROM events ORDER BY event_date ASC")
    events = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "attendance.html",
        active_page="attendance",
        stats=stats,
        records=records,
        registrations=registrations,
        events=events,
        filter_event=filter_event,
        search=search,
        last_scan=last_scan,
    )


# Vendor Management & Event Assignments (Milestone 2 Day 4)
@app.route("/vendors", methods=["GET", "POST"])
@login_required
def vendor_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        vendor_name = request.form.get("vendor_name", "").strip()
        service_category = request.form.get("service_category", "").strip()
        contact_person = request.form.get("contact_person", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()
        address = request.form.get("address", "").strip()
        contract_id = request.form.get("contract_id", "").strip().upper()
        contract_start = request.form.get("contract_start") or None
        contract_end = request.form.get("contract_end") or None
        payment_terms = request.form.get("payment_terms", "").strip()
        contract_status = request.form.get("contract_status", "Active").strip()
        status = request.form.get("status", "Active").strip()

        if not vendor_name or not service_category or not contact_person or not email or not phone:
            flash("Vendor Name, Category, Contact Person, Email, and Phone are required.", "danger")
            cursor.close()
            connection.close()
            return redirect("/vendors")

        if not contract_id:
            contract_id = generate_contract_id(cursor)

        cursor.execute(
            """
            INSERT INTO vendors (
                vendor_name, service_category, contact_person, email, phone, address,
                contract_id, contract_start, contract_end, payment_terms, contract_status, status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                vendor_name,
                service_category,
                contact_person,
                email,
                phone,
                address,
                contract_id,
                contract_start,
                contract_end,
                payment_terms,
                contract_status,
                status,
            ),
        )
        connection.commit()
        cursor.close()
        connection.close()
        flash(f"Vendor '{vendor_name}' ({contract_id}) added successfully.", "success")
        return redirect("/vendors")

    search = request.args.get("q", "").strip()
    cat_filter = request.args.get("category", "").strip()

    v_query = "SELECT * FROM vendors WHERE 1=1"
    v_params = []
    if search:
        v_query += " AND (vendor_name LIKE %s OR contact_person LIKE %s OR email LIKE %s OR contract_id LIKE %s)"
        like = f"%{search}%"
        v_params.extend([like, like, like, like])
    if cat_filter:
        v_query += " AND service_category = %s"
        v_params.append(cat_filter)
    v_query += " ORDER BY vendor_id DESC"

    cursor.execute(v_query, tuple(v_params))
    vendors = cursor.fetchall()

    cursor.execute(
        """
        SELECT
            COUNT(*) AS total_vendors,
            SUM(CASE WHEN status = 'Active' THEN 1 ELSE 0 END) AS active_vendors,
            SUM(CASE WHEN contract_status IN ('Expiring Soon', 'Pending') THEN 1 ELSE 0 END) AS attention_contracts
        FROM vendors
        """
    )
    v_stats = cursor.fetchone() or {}

    cursor.execute("SELECT COUNT(DISTINCT vendor_id) AS assigned_cnt FROM event_vendors")
    assigned_vendor_count = cursor.fetchone()["assigned_cnt"]

    cursor.execute(
        """
        SELECT ev.*, e.event_name, e.event_date, v.vendor_name, v.service_category, v.contract_id, v.contract_status
        FROM event_vendors ev
        JOIN events e ON ev.event_id = e.id
        JOIN vendors v ON ev.vendor_id = v.vendor_id
        ORDER BY ev.assigned_at DESC
        """
    )
    assignments = cursor.fetchall()

    cursor.execute("SELECT id, event_name, event_date FROM events ORDER BY event_date ASC")
    events = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "vendors.html",
        active_page="vendors",
        vendors=vendors,
        v_stats=v_stats,
        assigned_vendor_count=assigned_vendor_count,
        assignments=assignments,
        events=events,
        vendor_categories=VENDOR_CATEGORIES,
        search=search,
        cat_filter=cat_filter,
    )


@app.route("/edit-vendor/<int:vendor_id>", methods=["GET", "POST"])
@login_required
def edit_vendor(vendor_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        cursor.execute(
            """
            UPDATE vendors
            SET vendor_name = %s, service_category = %s, contact_person = %s,
                email = %s, phone = %s, address = %s,
                contract_id = %s, contract_start = %s, contract_end = %s,
                payment_terms = %s, contract_status = %s, status = %s
            WHERE vendor_id = %s
            """,
            (
                request.form.get("vendor_name", "").strip(),
                request.form.get("service_category", "").strip(),
                request.form.get("contact_person", "").strip(),
                request.form.get("email", "").strip(),
                request.form.get("phone", "").strip(),
                request.form.get("address", "").strip(),
                request.form.get("contract_id", "").strip().upper(),
                request.form.get("contract_start") or None,
                request.form.get("contract_end") or None,
                request.form.get("payment_terms", "").strip(),
                request.form.get("contract_status", "Active"),
                request.form.get("status", "Active"),
                vendor_id,
            ),
        )
        connection.commit()
        cursor.close()
        connection.close()
        flash("Vendor and contract details updated.", "success")
        return redirect("/vendors")

    cursor.execute("SELECT * FROM vendors WHERE vendor_id = %s", (vendor_id,))
    vendor = cursor.fetchone()
    cursor.close()
    connection.close()
    if not vendor:
        flash("Vendor not found.", "danger")
        return redirect("/vendors")

    return render_template(
        "edit_vendor.html",
        active_page="vendors",
        vendor=vendor,
        vendor_categories=VENDOR_CATEGORIES,
    )


@app.route("/delete-vendor/<int:vendor_id>", methods=["POST"])
@login_required
def delete_vendor(vendor_id):
    connection = get_db_connection()
    cursor = connection.cursor()
    cursor.execute("DELETE FROM vendors WHERE vendor_id = %s", (vendor_id,))
    connection.commit()
    cursor.close()
    connection.close()
    flash("Vendor deleted.", "success")
    return redirect("/vendors")


@app.route("/assign-vendor", methods=["POST"])
@login_required
def assign_vendor():
    event_id = request.form.get("event_id", type=int)
    vendor_id = request.form.get("vendor_id", type=int)
    agreed_cost = request.form.get("agreed_cost") or 0
    service_notes = request.form.get("service_notes", "").strip()
    next_url = request.form.get("next") or "/vendors"

    if not event_id or not vendor_id:
        flash("Please select both an Event and a Vendor.", "danger")
        return redirect(next_url)

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute(
        "SELECT id FROM event_vendors WHERE event_id = %s AND vendor_id = %s",
        (event_id, vendor_id),
    )
    if cursor.fetchone():
        cursor.close()
        connection.close()
        flash("This vendor is already assigned to the selected event.", "warning")
        return redirect(next_url)

    cursor.execute("SELECT event_name FROM events WHERE id = %s", (event_id,))
    ev = cursor.fetchone()
    cursor.execute("SELECT vendor_name, email FROM vendors WHERE vendor_id = %s", (vendor_id,))
    vn = cursor.fetchone()

    cursor.execute(
        """
        INSERT INTO event_vendors (event_id, vendor_id, service_notes, agreed_cost, assignment_status)
        VALUES (%s, %s, %s, %s, 'Assigned')
        """,
        (event_id, vendor_id, service_notes, agreed_cost),
    )
    if ev and vn:
        cursor.execute(
            """
            INSERT INTO notifications (event_id, recipient, notification_type, subject, message, delivery_status)
            VALUES (%s, %s, 'Vendor Update', %s, %s, 'Logged')
            """,
            (
                event_id,
                vn["email"],
                f"Event Assignment: {ev['event_name']}",
                f"Vendor {vn['vendor_name']} has been assigned to {ev['event_name']}. Notes: {service_notes or 'Standard contract scope'}.",
            ),
        )
    connection.commit()
    cursor.close()
    connection.close()
    flash("Vendor assigned to event successfully!", "success")
    return redirect(next_url)


@app.route("/unassign-vendor/<int:assignment_id>", methods=["POST"])
@login_required
def unassign_vendor(assignment_id):
    next_url = request.form.get("next") or "/vendors"
    connection = get_db_connection()
    cursor = connection.cursor()
    cursor.execute("DELETE FROM event_vendors WHERE id = %s", (assignment_id,))
    connection.commit()
    cursor.close()
    connection.close()
    flash("Vendor assignment removed.", "success")
    return redirect(next_url)


# ---------------------------------------------------------------------------
# Milestone 3: Budget Tracking, Expenses, Sponsorships, Approvals & Automation
# ---------------------------------------------------------------------------


@app.route("/budget", methods=["GET", "POST"])
@login_required
def budget_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        event_id = request.form.get("event_id", type=int) or 0
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "Others").strip()
        amount_raw = request.form.get("amount", "0").strip()
        expense_date = request.form.get("expense_date") or date.today().isoformat()
        requested_by = request.form.get("requested_by", "").strip() or session.get("username", "Organizer")
        status = request.form.get("status", "Pending").strip()

        try:
            amount = float(amount_raw)
        except ValueError:
            amount = -1

        if not event_id or not description or amount <= 0:
            flash("Please provide a valid Event, Description, and positive Amount.", "danger")
            cursor.close()
            connection.close()
            return redirect("/budget")

        try:
            _, final_status, msg = process_expense_with_automation(
                cursor, event_id, description, category, amount, expense_date, requested_by, status
            )
            connection.commit()
            flash(msg, "warning" if "Warning:" in msg else "success")
        except ValueError as exc:
            connection.rollback()
            flash(str(exc), "danger")

        cursor.close()
        connection.close()
        return redirect(f"/budget?event_id={event_id}")

    filter_event = request.args.get("event_id", type=int)
    fin = get_financial_summary(cursor, filter_event)

    exp_query = """
        SELECT ex.*, e.event_name
        FROM expenses ex
        JOIN events e ON ex.event_id = e.id
        WHERE 1=1
    """
    params = []
    if filter_event:
        exp_query += " AND ex.event_id = %s"
        params.append(filter_event)
    exp_query += " ORDER BY ex.expense_date DESC, ex.expense_id DESC"

    cursor.execute(exp_query, tuple(params))
    expenses = cursor.fetchall()

    cursor.execute(
        """
        SELECT e.id, e.event_name, e.event_date,
               COALESCE(b.allocated_budget, e.budget, 0) AS budget,
               COALESCE(b.alert_threshold_pct, 80) AS alert_threshold_pct,
               COALESCE(b.auto_approve_limit, 0) AS auto_approve_limit
        FROM events e
        LEFT JOIN budgets b ON e.id = b.event_id
        ORDER BY e.event_date ASC
        """
    )
    events = cursor.fetchall()

    alert_query = """
        SELECT n.*, e.event_name
        FROM notifications n
        LEFT JOIN events e ON n.event_id = e.id
        WHERE n.notification_type IN ('Budget Alert', 'Expense Approval')
    """
    alert_params = []
    if filter_event:
        alert_query += " AND n.event_id = %s"
        alert_params.append(filter_event)
    alert_query += " ORDER BY n.notification_id DESC LIMIT 6"
    cursor.execute(alert_query, tuple(alert_params))
    budget_alerts = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "budget.html",
        active_page="budget",
        fin=fin,
        expenses=expenses,
        events=events,
        budget_alerts=budget_alerts,
        expense_categories=EXPENSE_CATEGORIES,
        filter_event=filter_event,
        today=date.today().isoformat(),
    )


@app.route("/budget/set", methods=["POST"])
@login_required
def set_event_budget():
    event_id = request.form.get("event_id", type=int) or 0
    budget_raw = request.form.get("budget", "0").strip()
    threshold_pct = request.form.get("alert_threshold_pct", 80, type=int) or 80
    auto_limit_raw = request.form.get("auto_approve_limit", "0").strip() or "0"
    notes = request.form.get("notes", "").strip()

    try:
        budget_val = float(budget_raw)
        auto_limit = float(auto_limit_raw)
    except ValueError:
        budget_val = -1
        auto_limit = 0.0

    if not event_id or budget_val < 0 or auto_limit < 0:
        flash("Please select an event and enter valid non-negative budget values.", "danger")
        return redirect("/budget")

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    upsert_event_budget(cursor, event_id, budget_val, threshold_pct, auto_limit, notes)
    check_budget_alerts(cursor, event_id)
    connection.commit()
    cursor.close()
    connection.close()
    flash("Event budget and automation rules updated successfully.", "success")
    return redirect(f"/budget?event_id={event_id}")


@app.route("/edit-expense/<int:expense_id>", methods=["GET", "POST"])
@login_required
def edit_expense(expense_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        event_id = request.form.get("event_id", type=int) or 0
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "Others").strip()
        amount = float(request.form.get("amount") or 0)
        expense_date = request.form.get("expense_date") or date.today().isoformat()
        requested_by = request.form.get("requested_by", "Organizer").strip()
        status = request.form.get("status", "Pending").strip()

        if not description or amount <= 0:
            flash("Description and positive amount are required.", "danger")
            cursor.close()
            connection.close()
            return redirect(url_for("edit_expense", expense_id=expense_id))

        cursor.execute(
            """
            UPDATE expenses
            SET event_id = %s, description = %s, category = %s, amount = %s,
                expense_date = %s, requested_by = %s, status = %s
            WHERE expense_id = %s
            """,
            (event_id, description, category, amount, expense_date, requested_by, status, expense_id),
        )
        connection.commit()
        cursor.close()
        connection.close()
        flash("Expense updated successfully.", "success")
        return redirect("/budget")

    cursor.execute("SELECT * FROM expenses WHERE expense_id = %s", (expense_id,))
    expense = cursor.fetchone()
    if not expense:
        cursor.close()
        connection.close()
        flash("Expense not found.", "danger")
        return redirect("/budget")

    cursor.execute("SELECT id, event_name FROM events ORDER BY event_date ASC")
    events = cursor.fetchall()
    cursor.close()
    connection.close()

    return render_template(
        "edit_expense.html",
        active_page="budget",
        expense=expense,
        events=events,
        expense_categories=EXPENSE_CATEGORIES,
    )


@app.route("/delete-expense/<int:expense_id>", methods=["POST"])
@login_required
def delete_expense(expense_id):
    connection = get_db_connection()
    cursor = connection.cursor()
    cursor.execute("DELETE FROM expenses WHERE expense_id = %s", (expense_id,))
    connection.commit()
    cursor.close()
    connection.close()
    flash("Expense deleted.", "success")
    return redirect("/budget")


@app.route("/sponsorships", methods=["GET", "POST"])
@login_required
def sponsorships_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        event_id = request.form.get("event_id", type=int) or 0
        sponsor_name = request.form.get("sponsor_name", "").strip()
        contact_email = request.form.get("contact_email", "").strip()
        contact_phone = request.form.get("contact_phone", "").strip()
        category = request.form.get("category", "Gold").strip()
        amount_raw = request.form.get("amount", "0").strip()
        status = request.form.get("status", "Received").strip()

        try:
            amount = float(amount_raw)
        except ValueError:
            amount = -1

        if not event_id or not sponsor_name or amount <= 0:
            flash("Event, Sponsor Name, and positive Amount are required.", "danger")
            cursor.close()
            connection.close()
            return redirect("/sponsorships")

        cursor.execute(
            """
            INSERT INTO sponsorships (event_id, sponsor_name, contact_email, contact_phone, category, amount, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (event_id, sponsor_name, contact_email, contact_phone, category, amount, status),
        )
        connection.commit()
        cursor.close()
        connection.close()
        flash(f"Sponsor '{sponsor_name}' (₹{amount:,.0f}) recorded.", "success")
        return redirect("/sponsorships")

    filter_event = request.args.get("event_id", type=int)
    fin = get_financial_summary(cursor, filter_event)

    sp_query = """
        SELECT s.*, e.event_name
        FROM sponsorships s
        JOIN events e ON s.event_id = e.id
        WHERE 1=1
    """
    params = []
    if filter_event:
        sp_query += " AND s.event_id = %s"
        params.append(filter_event)
    sp_query += " ORDER BY s.sponsor_id DESC"

    cursor.execute(sp_query, tuple(params))
    sponsors = cursor.fetchall()

    cursor.execute("SELECT id, event_name FROM events ORDER BY event_date ASC")
    events = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "sponsorships.html",
        active_page="sponsorships",
        fin=fin,
        sponsors=sponsors,
        events=events,
        filter_event=filter_event,
    )


@app.route("/sponsorships/<int:sponsor_id>/toggle", methods=["POST"])
@login_required
def toggle_sponsor_status(sponsor_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute("SELECT status FROM sponsorships WHERE sponsor_id = %s", (sponsor_id,))
    row = cursor.fetchone()
    if row:
        new_status = "Pending" if row["status"] == "Received" else "Received"
        cursor.execute(
            "UPDATE sponsorships SET status = %s WHERE sponsor_id = %s",
            (new_status, sponsor_id),
        )
        connection.commit()
        flash(f"Sponsorship status updated to {new_status}.", "success")
    cursor.close()
    connection.close()
    return redirect("/sponsorships")


@app.route("/edit-sponsor/<int:sponsor_id>", methods=["GET", "POST"])
@login_required
def edit_sponsor(sponsor_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        event_id = request.form.get("event_id", type=int) or 0
        sponsor_name = request.form.get("sponsor_name", "").strip()
        contact_email = request.form.get("contact_email", "").strip()
        contact_phone = request.form.get("contact_phone", "").strip()
        category = request.form.get("category", "Gold").strip()
        amount = float(request.form.get("amount") or 0)
        status = request.form.get("status", "Received").strip()

        if not sponsor_name or amount <= 0:
            flash("Sponsor Name and positive Amount are required.", "danger")
            cursor.close()
            connection.close()
            return redirect(url_for("edit_sponsor", sponsor_id=sponsor_id))

        cursor.execute(
            """
            UPDATE sponsorships
            SET event_id=%s, sponsor_name=%s, contact_email=%s, contact_phone=%s,
                category=%s, amount=%s, status=%s
            WHERE sponsor_id=%s
            """,
            (event_id, sponsor_name, contact_email, contact_phone, category, amount, status, sponsor_id),
        )
        connection.commit()
        cursor.close()
        connection.close()
        flash("Sponsorship updated successfully.", "success")
        return redirect("/sponsorships")

    cursor.execute("SELECT * FROM sponsorships WHERE sponsor_id = %s", (sponsor_id,))
    sponsor = cursor.fetchone()
    if not sponsor:
        cursor.close()
        connection.close()
        flash("Sponsor not found.", "danger")
        return redirect("/sponsorships")

    cursor.execute("SELECT id, event_name FROM events ORDER BY event_date ASC")
    events = cursor.fetchall()
    cursor.close()
    connection.close()
    return render_template("edit_sponsor.html", active_page="sponsorships", sponsor=sponsor, events=events)


@app.route("/delete-sponsor/<int:sponsor_id>", methods=["POST"])
@login_required
def delete_sponsor(sponsor_id):
    connection = get_db_connection()
    cursor = connection.cursor()
    cursor.execute("DELETE FROM sponsorships WHERE sponsor_id = %s", (sponsor_id,))
    connection.commit()
    cursor.close()
    connection.close()
    flash("Sponsorship removed.", "success")
    return redirect("/sponsorships")


@app.route("/approvals")
@login_required
def approvals_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    fin = get_financial_summary(cursor)
    cursor.execute(
        """
        SELECT ex.*, e.event_name, e.budget AS event_budget
        FROM expenses ex
        JOIN events e ON ex.event_id = e.id
        ORDER BY FIELD(ex.status, 'Pending', 'Approved', 'Rejected'), ex.expense_id DESC
        """
    )
    expenses = cursor.fetchall()
    cursor.close()
    connection.close()

    return render_template(
        "approvals.html",
        active_page="approvals",
        fin=fin,
        expenses=expenses,
    )


@app.route("/approvals/<int:expense_id>/approve", methods=["POST"])
@login_required
def approve_expense(expense_id):
    note = request.form.get("decision_note", "").strip() or "Approved by organizer"
    next_url = request.form.get("next") or "/approvals"
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute(
        """
        SELECT ex.*, e.event_name
        FROM expenses ex
        JOIN events e ON ex.event_id = e.id
        WHERE ex.expense_id = %s
        """,
        (expense_id,),
    )
    ex = cursor.fetchone()
    if not ex:
        cursor.close()
        connection.close()
        flash("Expense request not found.", "danger")
        return redirect(next_url)

    cursor.execute(
        "UPDATE expenses SET status = 'Approved', decision_note = %s WHERE expense_id = %s",
        (note, expense_id),
    )
    send_and_log_notification(
        cursor,
        recipient=ex["requested_by"] or "organizer@eventsphere.local",
        notification_type="Expense Approval",
        subject=f"Expense Approved: {ex['description']} (₹{float(ex['amount']):,.0f})",
        message=f"Expense '{ex['description']}' for {ex['event_name']} (₹{float(ex['amount']):,.0f}) was Approved. Note: {note}",
        event_id=ex["event_id"],
    )
    alerts = check_budget_alerts(cursor, ex["event_id"])
    connection.commit()
    cursor.close()
    connection.close()
    flash(f"Expense '{ex['description']}' approved.", "success")
    for al in alerts:
        flash(al, "warning")
    return redirect(next_url)


@app.route("/approvals/<int:expense_id>/reject", methods=["POST"])
@login_required
def reject_expense(expense_id):
    note = request.form.get("decision_note", "").strip() or "Exceeds allocated budget"
    next_url = request.form.get("next") or "/approvals"
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute(
        """
        SELECT ex.*, e.event_name
        FROM expenses ex
        JOIN events e ON ex.event_id = e.id
        WHERE ex.expense_id = %s
        """,
        (expense_id,),
    )
    ex = cursor.fetchone()
    if not ex:
        cursor.close()
        connection.close()
        flash("Expense request not found.", "danger")
        return redirect(next_url)

    cursor.execute(
        "UPDATE expenses SET status = 'Rejected', decision_note = %s WHERE expense_id = %s",
        (note, expense_id),
    )
    send_and_log_notification(
        cursor,
        recipient=ex["requested_by"] or "organizer@eventsphere.local",
        notification_type="Expense Approval",
        subject=f"Expense Rejected: {ex['description']}",
        message=f"Expense '{ex['description']}' for {ex['event_name']} (₹{float(ex['amount']):,.0f}) was Rejected. Reason: {note}",
        event_id=ex["event_id"],
    )
    connection.commit()
    cursor.close()
    connection.close()
    flash(f"Expense '{ex['description']}' rejected.", "warning")
    return redirect(next_url)


@app.route("/notifications", methods=["GET", "POST"])
@login_required
def notifications_page():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        recipient = request.form.get("recipient", "").strip()
        notification_type = request.form.get("notification_type", "Event Reminder").strip()
        subject = request.form.get("subject", "").strip()
        message = request.form.get("message", "").strip()
        event_id = request.form.get("event_id", type=int)

        if not recipient or not subject or not message:
            flash("Recipient, Subject, and Message are required.", "danger")
        else:
            status = send_and_log_notification(
                cursor, recipient, notification_type, subject, message, event_id
            )
            connection.commit()
            flash(f"Notification processed ({status}).", "success")

    cursor.execute(
        """
        SELECT n.*, e.event_name
        FROM notifications n
        LEFT JOIN events e ON n.event_id = e.id
        ORDER BY n.notification_id DESC
        LIMIT 50
        """
    )
    notifications = cursor.fetchall()

    cursor.execute("SELECT id, event_name, event_date FROM events WHERE event_date >= CURDATE() ORDER BY event_date ASC")
    upcoming_events = cursor.fetchall()

    cursor.execute("SELECT id, event_name, event_date FROM events ORDER BY event_date ASC")
    events = cursor.fetchall()

    cursor.execute(
        """
        SELECT
            SUM(CASE WHEN notification_type = 'Event Reminder' THEN 1 ELSE 0 END) AS reminder_count,
            SUM(CASE WHEN notification_type = 'Expense Approval' THEN 1 ELSE 0 END) AS approval_count
        FROM notifications
        """
    )
    notif_counts = cursor.fetchone() or {}

    cursor.close()
    connection.close()

    return render_template(
        "notifications.html",
        active_page="notifications",
        notifications=notifications,
        upcoming_events=upcoming_events,
        events=events,
        reminder_count=int(notif_counts.get("reminder_count") or 0),
        approval_count=int(notif_counts.get("approval_count") or 0),
        smtp=get_smtp_status(),
    )


@app.route("/notifications/test-reminder", methods=["POST"])
@login_required
def send_test_reminder():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute(
        "SELECT id, event_name, event_date FROM events WHERE event_date >= CURDATE() ORDER BY event_date ASC LIMIT 1"
    )
    ev = cursor.fetchone()
    if not ev:
        cursor.execute("SELECT id, event_name, event_date FROM events ORDER BY event_date DESC LIMIT 1")
        ev = cursor.fetchone()

    ev_name = ev["event_name"] if ev else "EventSphere Upcoming Event"
    ev_date = str(ev["event_date"]) if ev else date.today().isoformat()
    ev_id = ev["id"] if ev else None

    status = send_and_log_notification(
        cursor,
        recipient=request.form.get("recipient", "").strip() or "organizer@eventsphere.local",
        notification_type="Event Reminder",
        subject=f"Test Reminder: {ev_name} ({ev_date})",
        message=f"Automated test reminder for '{ev_name}' scheduled on {ev_date}.",
        event_id=ev_id,
    )
    connection.commit()
    cursor.close()
    connection.close()
    flash(f"Test reminder processed ({status}).", "success")
    return redirect("/notifications")


@app.route("/notifications/send-reminders", methods=["POST"])
@login_required
def send_event_reminders():
    event_id = request.form.get("event_id", type=int)
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if event_id:
        cursor.execute(
            """
            SELECT a.attendee_name, a.email, a.ticket_id, e.id AS event_id, e.event_name, e.event_date
            FROM attendees a
            JOIN events e ON a.event_id = e.id
            WHERE a.event_id = %s AND a.status != 'Cancelled'
            """,
            (event_id,),
        )
    else:
        cursor.execute(
            """
            SELECT a.attendee_name, a.email, a.ticket_id, e.id AS event_id, e.event_name, e.event_date
            FROM attendees a
            JOIN events e ON a.event_id = e.id
            WHERE e.event_date >= CURDATE() AND a.status != 'Cancelled'
            """
        )

    recipients = cursor.fetchall()
    sent_count = 0
    for r in recipients:
        send_and_log_notification(
            cursor,
            recipient=r["email"],
            notification_type="Event Reminder",
            subject=f"Event Reminder: {r['event_name']} on {r['event_date']}",
            message=f"Hello {r['attendee_name']}, reminder for {r['event_name']} on {r['event_date']}. Keep Ticket {r['ticket_id']} ready.",
            event_id=r["event_id"],
        )
        sent_count += 1

    if sent_count == 0 and event_id:
        cursor.execute("SELECT id, event_name, event_date FROM events WHERE id = %s", (event_id,))
        ev = cursor.fetchone()
        if ev:
            send_and_log_notification(
                cursor,
                recipient="organizer@eventsphere.local",
                notification_type="Event Reminder",
                subject=f"Organizer Reminder: {ev['event_name']} on {ev['event_date']}",
                message=f"Upcoming event '{ev['event_name']}' is scheduled on {ev['event_date']}.",
                event_id=ev["id"],
            )
            sent_count = 1

    connection.commit()
    cursor.close()
    connection.close()
    flash(f"Processed {sent_count} automated event reminder notification(s).", "success")
    return redirect("/notifications")


# ---------------------------------------------------------------------------
# Milestone 3 REST APIs (Events, Attendees, Budgets, Expenses, Sponsorships)
# ---------------------------------------------------------------------------


def _serialize_row(row: dict) -> dict:
    out = {}
    for k, v in row.items():
        if isinstance(v, (date, datetime)):
            out[k] = v.isoformat()
        elif isinstance(v, timedelta):
            out[k] = _parse_time(v).strftime("%H:%M:%S")
        elif hasattr(v, "__float__") and not isinstance(v, (int, float, bool)):
            out[k] = float(v)
        else:
            out[k] = v
    return out


@app.route("/api/events", methods=["GET", "POST"])
def api_events():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "GET":
        cursor.execute(
            """
            SELECT e.*, v.venue_name, v.location AS venue_location
            FROM events e
            LEFT JOIN venues v ON e.venue_id = v.venue_id
            ORDER BY e.event_date ASC, e.id DESC
            """
        )
        rows = [_serialize_row(r) for r in cursor.fetchall()]
        cursor.close()
        connection.close()
        return jsonify({"success": True, "count": len(rows), "data": rows}), 200

    data = request.get_json(silent=True) or {}
    name = (data.get("event_name") or data.get("name") or "").strip()
    event_date = (data.get("event_date") or data.get("date") or "").strip()
    event_type = (data.get("event_type") or data.get("type") or "").strip()
    budget = data.get("budget")
    venue_id = data.get("venue_id")
    expected_attendees = int(data.get("expected_attendees") or 0)
    start_time = (data.get("start_time") or "").strip()
    end_time = (data.get("end_time") or "").strip()
    status = (data.get("status") or "Planned").strip()

    if not name or not event_date or not event_type or budget is None:
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "event_name, event_date, event_type, and budget are required."}), 400

    try:
        budget_val = float(budget)
    except (TypeError, ValueError):
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "budget must be numeric."}), 400

    if venue_id is not None and venue_id != "":
        venue_id = int(venue_id)
        if start_time and end_time:
            ok, msg, _ = _check_venue_and_slot(
                cursor, venue_id, event_date, start_time, end_time, expected_attendees
            )
            if not ok:
                cursor.close()
                connection.close()
                code = 409 if "Conflict" in msg else 400
                return jsonify({"success": False, "error": msg}), code
        else:
            cursor.execute("SELECT capacity FROM venues WHERE venue_id = %s", (venue_id,))
            v = cursor.fetchone()
            if not v:
                cursor.close()
                connection.close()
                return jsonify({"success": False, "error": "Selected venue not found."}), 404
            if expected_attendees > int(v["capacity"] or 0):
                cursor.close()
                connection.close()
                return jsonify({"success": False, "error": "Selected venue does not have sufficient capacity."}), 400
    else:
        venue_id = None

    cursor.execute(
        """
        INSERT INTO events (event_name, event_date, event_type, budget, venue_id, expected_attendees, start_time, end_time, status)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            name,
            event_date,
            event_type,
            budget_val,
            venue_id,
            expected_attendees,
            start_time or None,
            end_time or None,
            status,
        ),
    )
    new_id = cursor.lastrowid
    connection.commit()
    cursor.execute("SELECT * FROM events WHERE id = %s", (new_id,))
    created = _serialize_row(cursor.fetchone())
    cursor.close()
    connection.close()
    return jsonify({"success": True, "message": "Event created.", "data": created}), 201


@app.route("/api/events/<int:event_id>", methods=["GET", "PUT", "DELETE"])
def api_event_detail(event_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    cursor.execute("SELECT * FROM events WHERE id = %s", (event_id,))
    existing = cursor.fetchone()
    if not existing:
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "Event not found."}), 404

    if request.method == "GET":
        cursor.close()
        connection.close()
        return jsonify({"success": True, "data": _serialize_row(existing)}), 200

    if request.method == "DELETE":
        cursor.execute(
            "SELECT resource_id, allocated_quantity FROM allocations WHERE event_id = %s",
            (event_id,),
        )
        for alloc in cursor.fetchall():
            cursor.execute(
                "UPDATE resources SET available_quantity = LEAST(quantity, available_quantity + %s), status = 'Available' WHERE resource_id = %s",
                (alloc["allocated_quantity"], alloc["resource_id"]),
            )
        cursor.execute("DELETE FROM allocations WHERE event_id = %s", (event_id,))
        cursor.execute("DELETE FROM attendees WHERE event_id = %s", (event_id,))
        cursor.execute("DELETE FROM events WHERE id = %s", (event_id,))
        connection.commit()
        cursor.close()
        connection.close()
        return jsonify({"success": True, "message": "Event deleted."}), 200

    data = request.get_json(silent=True) or {}
    name = (data.get("event_name") or data.get("name") or existing["event_name"]).strip()
    event_date = str(data.get("event_date") or existing["event_date"])
    event_type = (data.get("event_type") or existing["event_type"]).strip()
    budget_val = float(data["budget"]) if "budget" in data else float(existing["budget"] or 0)
    venue_id = data.get("venue_id", existing["venue_id"])
    expected_attendees = int(data.get("expected_attendees", existing["expected_attendees"] or 0))
    start_time = data.get("start_time", existing["start_time"])
    end_time = data.get("end_time", existing["end_time"])
    status = (data.get("status") or existing.get("status") or "Planned").strip()

    if venue_id is not None and start_time and end_time:
        ok, msg, _ = _check_venue_and_slot(
            cursor,
            int(venue_id),
            event_date,
            start_time if isinstance(start_time, str) else _parse_time(start_time).strftime("%H:%M:%S"),
            end_time if isinstance(end_time, str) else _parse_time(end_time).strftime("%H:%M:%S"),
            expected_attendees,
            exclude_event_id=event_id,
        )
        if not ok:
            cursor.close()
            connection.close()
            code = 409 if "Conflict" in msg else 400
            return jsonify({"success": False, "error": msg}), code

    cursor.execute(
        """
        UPDATE events
        SET event_name=%s, event_date=%s, event_type=%s, budget=%s, venue_id=%s,
            expected_attendees=%s, start_time=%s, end_time=%s, status=%s
        WHERE id=%s
        """,
        (
            name,
            event_date,
            event_type,
            budget_val,
            venue_id,
            expected_attendees,
            start_time if isinstance(start_time, str) or start_time is None else _parse_time(start_time).strftime("%H:%M:%S"),
            end_time if isinstance(end_time, str) or end_time is None else _parse_time(end_time).strftime("%H:%M:%S"),
            status,
            event_id,
        ),
    )
    connection.commit()
    cursor.execute("SELECT * FROM events WHERE id = %s", (event_id,))
    updated = _serialize_row(cursor.fetchone())
    cursor.close()
    connection.close()
    return jsonify({"success": True, "message": "Event updated.", "data": updated}), 200


@app.route("/api/attendees", methods=["GET", "POST"])
def api_attendees():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "GET":
        event_id = request.args.get("event_id", type=int)
        category = request.args.get("category", "").strip()
        status = request.args.get("status", "").strip()
        q = """
            SELECT a.*, e.event_name
            FROM attendees a
            LEFT JOIN events e ON a.event_id = e.id
            WHERE 1=1
        """
        params = []
        if event_id:
            q += " AND a.event_id = %s"
            params.append(event_id)
        if category:
            q += " AND a.category = %s"
            params.append(category)
        if status:
            q += " AND a.status = %s"
            params.append(status)
        q += " ORDER BY a.attendee_id DESC"
        cursor.execute(q, tuple(params))
        rows = [_serialize_row(r) for r in cursor.fetchall()]
        cursor.close()
        connection.close()
        return jsonify({"success": True, "count": len(rows), "data": rows}), 200

    data = request.get_json(silent=True) or {}
    event_id = data.get("event_id")
    attendee_name = data.get("attendee_name") or data.get("name") or ""
    email = data.get("email") or ""
    phone = data.get("phone") or ""
    category = data.get("category") or "General"
    ticket_type = data.get("ticket_type") or "Standard"

    ok, msg, created = register_attendee_record(
        cursor, int(event_id) if event_id else 0, attendee_name, email, phone, category, ticket_type
    )
    if not ok:
        connection.rollback()
        cursor.close()
        connection.close()
        code = 409 if "Duplicate" in msg else 400
        return jsonify({"success": False, "error": msg}), code

    send_and_log_notification(
        cursor,
        recipient=created["email"],
        notification_type="Registration",
        subject=f"Registration Confirmed: {created['event_name']} ({created['ticket_id']})",
        message=f"Registered {created['attendee_name']} with Ticket {created['ticket_id']}.",
        event_id=created["event_id"],
    )
    connection.commit()
    out = _serialize_row(created)
    cursor.close()
    connection.close()
    return jsonify({"success": True, "message": msg, "data": out}), 201


@app.route("/api/attendees/<int:attendee_id>", methods=["GET", "PUT", "DELETE"])
def api_attendee_detail(attendee_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    cursor.execute(
        """
        SELECT a.*, e.event_name
        FROM attendees a
        LEFT JOIN events e ON a.event_id = e.id
        WHERE a.attendee_id = %s
        """,
        (attendee_id,),
    )
    existing = cursor.fetchone()
    if not existing:
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "Attendee not found."}), 404

    if request.method == "GET":
        cursor.close()
        connection.close()
        return jsonify({"success": True, "data": _serialize_row(existing)}), 200

    if request.method == "DELETE":
        mode = request.args.get("mode", "delete")
        if mode == "cancel":
            cursor.execute("UPDATE attendees SET status = 'Cancelled' WHERE attendee_id = %s", (attendee_id,))
            msg = "Attendee registration cancelled."
        else:
            cursor.execute("DELETE FROM attendance WHERE attendee_id = %s", (attendee_id,))
            cursor.execute("DELETE FROM attendees WHERE attendee_id = %s", (attendee_id,))
            msg = "Attendee removed."
        connection.commit()
        cursor.close()
        connection.close()
        return jsonify({"success": True, "message": msg}), 200

    data = request.get_json(silent=True) or {}
    attendee_name = (data.get("attendee_name") or existing["attendee_name"]).strip()
    email = (data.get("email") or existing["email"]).strip().lower()
    phone = (data.get("phone") or existing["phone"]).strip()
    category = (data.get("category") or existing["category"]).strip()
    ticket_type = (data.get("ticket_type") or existing["ticket_type"]).strip()
    status = (data.get("status") or existing["status"]).strip()

    from services import validate_email, validate_phone
    if not attendee_name or not validate_email(email) or not validate_phone(phone):
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "Valid attendee_name, email, and phone are required."}), 400
    if category not in ATTENDEE_CATEGORIES:
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": f"Invalid category. Choose from: {', '.join(ATTENDEE_CATEGORIES)}"}), 400

    cursor.execute(
        """
        SELECT attendee_id FROM attendees
        WHERE event_id = %s AND LOWER(email) = %s AND status != 'Cancelled' AND attendee_id != %s
        LIMIT 1
        """,
        (existing["event_id"], email, attendee_id),
    )
    if status != "Cancelled" and cursor.fetchone():
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "Duplicate email for this event."}), 409

    cursor.execute(
        """
        UPDATE attendees
        SET attendee_name=%s, email=%s, phone=%s, category=%s, ticket_type=%s, status=%s
        WHERE attendee_id=%s
        """,
        (attendee_name, email, phone, category, ticket_type, status, attendee_id),
    )
    connection.commit()
    cursor.execute("SELECT * FROM attendees WHERE attendee_id = %s", (attendee_id,))
    updated = _serialize_row(cursor.fetchone())
    cursor.close()
    connection.close()
    return jsonify({"success": True, "message": "Attendee updated.", "data": updated}), 200


@app.route("/api/budgets", methods=["GET", "POST"])
def api_budgets():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        event_id = data.get("event_id")
        budget_val = data.get("budget")
        if not event_id or budget_val is None or float(budget_val) < 0:
            cursor.close()
            connection.close()
            return jsonify({"success": False, "error": "Valid event_id and non-negative budget required."}), 400
        upsert_event_budget(
            cursor,
            int(event_id),
            float(budget_val),
            int(data.get("alert_threshold_pct") or 80),
            float(data.get("auto_approve_limit") or 0),
            (data.get("notes") or "").strip(),
        )
        check_budget_alerts(cursor, int(event_id))
        connection.commit()
        fin = get_financial_summary(cursor, int(event_id))
        fin["event_budgets"] = [_serialize_row(eb) for eb in fin.get("event_budgets", [])]
        cursor.close()
        connection.close()
        return jsonify({"success": True, "data": fin}), 200

    event_id = request.args.get("event_id", type=int)
    fin = get_financial_summary(cursor, event_id)
    fin["event_budgets"] = [_serialize_row(eb) for eb in fin.get("event_budgets", [])]
    cursor.close()
    connection.close()
    return jsonify({"success": True, "data": fin}), 200


@app.route("/api/expenses", methods=["GET", "POST"])
def api_expenses():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "GET":
        cursor.execute(
            "SELECT ex.*, e.event_name FROM expenses ex JOIN events e ON ex.event_id = e.id ORDER BY ex.expense_id DESC"
        )
        rows = [_serialize_row(r) for r in cursor.fetchall()]
        cursor.close()
        connection.close()
        return jsonify({"success": True, "count": len(rows), "data": rows}), 200

    data = request.get_json(silent=True) or {}
    event_id = data.get("event_id")
    description = (data.get("description") or "").strip()
    category = (data.get("category") or "Others").strip()
    amount = float(data.get("amount") or 0)
    expense_date = data.get("expense_date") or date.today().isoformat()
    requested_by = (data.get("requested_by") or "Organizer").strip()
    status = (data.get("status") or "Pending").strip()

    if not event_id or not description or amount <= 0:
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "event_id, description, and positive amount are required."}), 400

    try:
        new_id, _, msg = process_expense_with_automation(
            cursor, int(event_id), description, category, amount, expense_date, requested_by, status
        )
    except ValueError as exc:
        connection.rollback()
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": str(exc)}), 404

    connection.commit()
    cursor.execute("SELECT * FROM expenses WHERE expense_id = %s", (new_id,))
    created = _serialize_row(cursor.fetchone())
    cursor.close()
    connection.close()
    return jsonify({"success": True, "message": msg, "data": created}), 201


@app.route("/api/sponsorships", methods=["GET", "POST"])
def api_sponsorships():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    if request.method == "GET":
        cursor.execute(
            "SELECT s.*, e.event_name FROM sponsorships s JOIN events e ON s.event_id = e.id ORDER BY s.sponsor_id DESC"
        )
        rows = [_serialize_row(r) for r in cursor.fetchall()]
        cursor.close()
        connection.close()
        return jsonify({"success": True, "count": len(rows), "data": rows}), 200

    data = request.get_json(silent=True) or {}
    event_id = data.get("event_id")
    sponsor_name = (data.get("sponsor_name") or "").strip()
    amount = float(data.get("amount") or 0)
    if not event_id or not sponsor_name or amount <= 0:
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "event_id, sponsor_name, and positive amount are required."}), 400

    cursor.execute(
        """
        INSERT INTO sponsorships (event_id, sponsor_name, contact_email, contact_phone, category, amount, status)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            int(event_id),
            sponsor_name,
            (data.get("contact_email") or "").strip(),
            (data.get("contact_phone") or "").strip(),
            (data.get("category") or "Gold").strip(),
            amount,
            (data.get("status") or "Received").strip(),
        ),
    )
    new_id = cursor.lastrowid
    connection.commit()
    cursor.execute("SELECT * FROM sponsorships WHERE sponsor_id = %s", (new_id,))
    created = _serialize_row(cursor.fetchone())
    cursor.close()
    connection.close()
    return jsonify({"success": True, "data": created}), 201


@app.route("/api/expenses/<int:expense_id>", methods=["PUT", "DELETE"])
def api_expense_detail(expense_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute("SELECT * FROM expenses WHERE expense_id = %s", (expense_id,))
    existing = cursor.fetchone()
    if not existing:
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "Expense not found."}), 404

    if request.method == "DELETE":
        cursor.execute("DELETE FROM expenses WHERE expense_id = %s", (expense_id,))
        connection.commit()
        cursor.close()
        connection.close()
        return jsonify({"success": True, "message": "Expense deleted."}), 200

    data = request.get_json(silent=True) or {}
    description = (data.get("description") or existing["description"]).strip()
    category = (data.get("category") or existing["category"]).strip()
    amount = float(data.get("amount", existing["amount"]))
    status = (data.get("status") or existing["status"]).strip()
    decision_note = (data.get("decision_note") or existing.get("decision_note") or "").strip()
    if not description or amount <= 0:
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "Valid description and positive amount required."}), 400

    cursor.execute(
        "UPDATE expenses SET description=%s, category=%s, amount=%s, status=%s, decision_note=%s WHERE expense_id=%s",
        (description, category, amount, status, decision_note, expense_id),
    )
    connection.commit()
    cursor.execute("SELECT * FROM expenses WHERE expense_id = %s", (expense_id,))
    updated = _serialize_row(cursor.fetchone())
    cursor.close()
    connection.close()
    return jsonify({"success": True, "data": updated}), 200


@app.route("/api/sponsorships/<int:sponsor_id>", methods=["PUT", "DELETE"])
def api_sponsor_detail(sponsor_id):
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute("SELECT * FROM sponsorships WHERE sponsor_id = %s", (sponsor_id,))
    existing = cursor.fetchone()
    if not existing:
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "Sponsorship not found."}), 404

    if request.method == "DELETE":
        cursor.execute("DELETE FROM sponsorships WHERE sponsor_id = %s", (sponsor_id,))
        connection.commit()
        cursor.close()
        connection.close()
        return jsonify({"success": True, "message": "Sponsorship deleted."}), 200

    data = request.get_json(silent=True) or {}
    sponsor_name = (data.get("sponsor_name") or existing["sponsor_name"]).strip()
    amount = float(data.get("amount", existing["amount"]))
    category = (data.get("category") or existing["category"]).strip()
    status = (data.get("status") or existing["status"]).strip()
    if not sponsor_name or amount <= 0:
        cursor.close()
        connection.close()
        return jsonify({"success": False, "error": "Valid sponsor_name and positive amount required."}), 400

    cursor.execute(
        "UPDATE sponsorships SET sponsor_name=%s, amount=%s, category=%s, status=%s WHERE sponsor_id=%s",
        (sponsor_name, amount, category, status, sponsor_id),
    )
    connection.commit()
    cursor.execute("SELECT * FROM sponsorships WHERE sponsor_id = %s", (sponsor_id,))
    updated = _serialize_row(cursor.fetchone())
    cursor.close()
    connection.close()
    return jsonify({"success": True, "data": updated}), 200


# ---------------------------------------------------------------------------
# Milestone 4: Analytics, Reports (PDF/CSV), Optimization & Forecasting
# ---------------------------------------------------------------------------


@app.route("/analytics")
@login_required
def analytics_page():
    date_range = request.args.get("range", "all").strip()
    if date_range not in ("all", "6m", "30d", "upcoming"):
        date_range = "all"

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    data = get_analytics_data(cursor, date_range=date_range)

    cursor.execute(
        """
        SELECT e.*, v.venue_name
        FROM events e
        LEFT JOIN venues v ON e.venue_id = v.venue_id
        WHERE e.event_date >= CURDATE()
        ORDER BY e.event_date ASC
        LIMIT 5
        """
    )
    upcoming_list = cursor.fetchall()
    cursor.close()
    connection.close()

    return render_template(
        "analytics.html",
        active_page="analytics",
        data=data,
        upcoming_list=upcoming_list,
        date_range=date_range,
    )


@app.route("/api/analytics")
def api_analytics():
    date_range = request.args.get("range", "all").strip()
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    data = get_analytics_data(cursor, date_range=date_range)
    cursor.close()
    connection.close()
    return jsonify({"success": True, "data": data}), 200


def _extract_report_payload(cursor, report_type: str, event_id, venue_id, start_date: str, end_date: str):
    reports = query_reports(cursor, event_id, venue_id, start_date, end_date)
    if report_type == "attendees":
        title = "Attendee Registration Report"
        headers = ["Ticket ID", "Attendee Name", "Email", "Phone", "Event", "Category", "Ticket Type", "Status", "Check-in"]
        rows = [
            [
                r["ticket_id"],
                r["attendee_name"],
                r["email"],
                r["phone"],
                r["event_name"],
                r["category"],
                r["ticket_type"],
                r["status"],
                r["checkin_status"],
            ]
            for r in reports["attendee_report"]
        ]
    elif report_type == "budget":
        title = "Event-wise Budget Report"
        headers = ["Event Name", "Event Date", "Budget (INR)", "Approved Expenses", "Pending Expenses", "Remaining", "Utilization %", "Sponsorship"]
        rows = [
            [
                r["event_name"],
                str(r["event_date"]),
                f"{float(r['budget']):.2f}",
                f"{float(r['approved_expenses']):.2f}",
                f"{float(r['pending_expenses']):.2f}",
                f"{float(r['remaining_budget']):.2f}",
                f"{r['utilization_pct']}%",
                f"{float(r['sponsorship_revenue']):.2f}",
            ]
            for r in reports["budget_report"]
        ]
    elif report_type == "vendors":
        title = "Vendor Performance Report"
        headers = ["Vendor Name", "Service Category", "Contact", "Contract ID", "Contract Status", "Status", "Assigned Events", "Total Agreed Cost"]
        rows = [
            [
                r["vendor_name"],
                r["service_category"],
                r["contact_person"],
                r["contract_id"],
                r["contract_status"],
                r["status"],
                r["assigned_events"],
                f"{float(r['total_agreed_cost']):.2f}",
            ]
            for r in reports["vendor_report"]
        ]
    else:
        title = "Event Performance Report"
        headers = ["Event Name", "Type", "Date", "Venue", "Expected", "Registered", "Checked In", "Attendance %", "Budget", "Status"]
        rows = [
            [
                r["event_name"],
                r["event_type"],
                str(r["event_date"]),
                r["venue_name"],
                r["expected_attendees"],
                r["registered_count"],
                r["checked_in_count"],
                f"{r['attendance_pct']}%",
                f"{float(r['budget']):.2f}",
                r["status"] or "Planned",
            ]
            for r in reports["event_performance"]
        ]
    return title, headers, rows


@app.route("/reports")
@login_required
def reports_page():
    report_type = request.args.get("report_type", "performance")
    event_id = request.args.get("event_id", type=int)
    venue_id = request.args.get("venue_id", type=int)
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    reports = query_reports(cursor, event_id, venue_id, start_date, end_date)
    analytics = get_analytics_data(cursor)

    cursor.execute("SELECT id, event_name FROM events ORDER BY event_date ASC")
    events = cursor.fetchall()
    cursor.execute("SELECT venue_id, venue_name FROM venues ORDER BY venue_name ASC")
    venues = cursor.fetchall()

    cursor.close()
    connection.close()

    return render_template(
        "reports.html",
        active_page="reports",
        report_type=report_type,
        reports=reports,
        analytics=analytics,
        events=events,
        venues=venues,
        filter_event=event_id,
        filter_venue=venue_id,
        start_date=start_date,
        end_date=end_date,
    )


@app.route("/reports/export/csv")
@login_required
def export_report_csv():
    report_type = request.args.get("report_type", "performance")
    event_id = request.args.get("event_id", type=int)
    venue_id = request.args.get("venue_id", type=int)
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    title, headers, rows = _extract_report_payload(
        cursor, report_type, event_id, venue_id, start_date, end_date
    )
    cursor.close()
    connection.close()

    csv_text = build_report_csv(title, headers, rows)
    filename = f"EventSphere_{report_type}_report.csv"
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/reports/export/pdf")
@login_required
def export_report_pdf():
    report_type = request.args.get("report_type", "performance")
    event_id = request.args.get("event_id", type=int)
    venue_id = request.args.get("venue_id", type=int)
    start_date = request.args.get("start_date", "").strip()
    end_date = request.args.get("end_date", "").strip()

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    title, headers, rows = _extract_report_payload(
        cursor, report_type, event_id, venue_id, start_date, end_date
    )
    cursor.close()
    connection.close()

    subtitle = f"Generated on {date.today().isoformat()} | Filters: Event={event_id or 'All'}, Venue={venue_id or 'All'}, Range={start_date or 'Start'} to {end_date or 'End'}"
    pdf_bytes = build_report_pdf(title, subtitle, headers, rows)
    filename = f"EventSphere_{report_type}_report.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@app.route("/optimization")
@login_required
def optimization_page():
    selected_event_id = request.args.get("event_id", type=int)
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    insights = get_optimization_insights(cursor)
    cursor.execute("SELECT id, event_name, event_date FROM events ORDER BY event_date ASC")
    events = cursor.fetchall()

    if not selected_event_id and events:
        selected_event_id = events[0]["id"]

    recommendations = (
        get_recommendations_for_event(cursor, selected_event_id)
        if selected_event_id
        else {"event": None, "recommended_venues": [], "recommended_resources": []}
    )

    cursor.close()
    connection.close()

    return render_template(
        "optimization.html",
        active_page="optimization",
        insights=insights,
        events=events,
        selected_event_id=selected_event_id,
        recommendations=recommendations,
    )


@app.route("/api/optimization")
def api_optimization():
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    insights = get_optimization_insights(cursor)
    cursor.close()
    connection.close()
    return jsonify({"success": True, "data": _serialize_row({"avg_resource_util": insights["avg_resource_util"], "avg_venue_load": insights["avg_venue_load"], "unused_count": len(insights["unused_resources"]), "low_count": len(insights["low_resources"]), "alerts": insights["overbooked_alerts"]})}), 200


@app.route("/optimization/assign-venue", methods=["POST"])
@login_required
def optimization_assign_venue():
    event_id = request.form.get("event_id", type=int)
    venue_id = request.form.get("venue_id", type=int)
    if not event_id or not venue_id:
        flash("Please select a valid event and venue.", "danger")
        return redirect("/optimization")

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    cursor.execute("SELECT * FROM events WHERE id = %s", (event_id,))
    ev = cursor.fetchone()
    if not ev:
        cursor.close()
        connection.close()
        flash("Event not found.", "danger")
        return redirect("/optimization")

    if ev.get("event_date") and ev.get("start_time") and ev.get("end_time"):
        ok, msg, _ = _check_venue_and_slot(
            cursor,
            venue_id,
            str(ev["event_date"]),
            _parse_time(ev["start_time"]).strftime("%H:%M:%S"),
            _parse_time(ev["end_time"]).strftime("%H:%M:%S"),
            int(ev.get("expected_attendees") or 0),
            exclude_event_id=event_id,
        )
        if not ok:
            cursor.close()
            connection.close()
            flash(msg, "danger")
            return redirect(f"/optimization?event_id={event_id}")

    cursor.execute("UPDATE events SET venue_id = %s WHERE id = %s", (venue_id, event_id))
    connection.commit()
    cursor.close()
    connection.close()
    flash("Recommended venue assigned to event!", "success")
    return redirect(f"/optimization?event_id={event_id}")


@app.route("/forecasting")
@login_required
def forecasting_page():
    horizon = request.args.get("horizon", 6, type=int)
    if horizon not in (3, 6, 12):
        horizon = 6
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    forecast = get_forecasting_data(cursor, horizon_months=horizon)
    cursor.close()
    connection.close()

    return render_template(
        "forecasting.html",
        active_page="forecasting",
        forecast=forecast,
        smtp=get_smtp_status(),
    )


@app.route("/api/forecasting")
def api_forecasting():
    horizon = request.args.get("horizon", 6, type=int)
    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    forecast = get_forecasting_data(cursor, horizon_months=horizon)
    cursor.close()
    connection.close()
    forecast["event_forecasts"] = [_serialize_row(r) for r in forecast["event_forecasts"]]
    return jsonify({"success": True, "data": forecast}), 200


# Test database
@app.route("/test-db")
def test_db():
    try:
        connection = get_db_connection()
        connection.close()
        return "MySQL Connected Successfully!"
    except Exception as e:
        return f"Database Error: {e}"


# Run application
if __name__ == "__main__":
    app.run(debug=True)
