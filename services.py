import csv
import io
import os
import re
import smtplib
from datetime import date, datetime, time, timedelta
from email.message import EmailMessage
import qrcode
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_REGEX = re.compile(r"^\+?[\d\s\-]{7,18}$")

ATTENDEE_CATEGORIES = [
    "General",
    "VIP",
    "Guest",
    "Speaker",
    "Sponsor",
    "Volunteer",
]

TICKET_TYPES = ["Standard", "VIP", "Speaker Pass", "Sponsor Pass", "Volunteer Pass"]

VENDOR_CATEGORIES = [
    "Catering",
    "Decoration",
    "Photography",
    "Audio/Visual",
    "Security",
    "IT Support",
    "Printing",
    "Transportation",
    "Other",
]

EXPENSE_CATEGORIES = [
    "Venue",
    "Catering",
    "Staffing",
    "Marketing",
    "Logistics",
    "Equipment",
    "Transportation",
    "Others",
]


def parse_time(val):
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


def validate_email(email: str) -> bool:
    return bool(email and EMAIL_REGEX.match(email.strip()))


def validate_phone(phone: str) -> bool:
    if not phone:
        return False
    digits = re.sub(r"\D", "", phone)
    return bool(PHONE_REGEX.match(phone.strip()) and 7 <= len(digits) <= 15)


def generate_ticket_id(cursor) -> str:
    """Generate a guaranteed-unique sequential digital ticket ID like EVT1002."""
    cursor.execute("SELECT ticket_id FROM attendees WHERE ticket_id IS NOT NULL")
    max_num = 1000
    for row in cursor.fetchall():
        tid = (row["ticket_id"] or "").strip().upper()
        if tid.startswith("EVT") and tid[3:].isdigit():
            max_num = max(max_num, int(tid[3:]))
    return f"EVT{max_num + 1}"


def generate_contract_id(cursor) -> str:
    """Generate sequential contract ID like CNT-2026-001."""
    cursor.execute("SELECT contract_id FROM vendors")
    max_num = 0
    year = date.today().year
    for row in cursor.fetchall():
        cid = (row["contract_id"] or "").strip()
        parts = cid.split("-")
        if len(parts) == 3 and parts[2].isdigit():
            max_num = max(max_num, int(parts[2]))
    return f"CNT-{year}-{max_num + 1:03d}"


def build_qr_png_bytes(payload: str) -> bytes:
    """Render a PNG QR code image for the given ticket payload."""
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0f1f3d", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()


def register_attendee_record(
    cursor,
    event_id: int,
    attendee_name: str,
    email: str,
    phone: str,
    category: str = "General",
    ticket_type: str = "Standard",
) -> tuple[bool, str, dict | None]:
    """Validate and insert an attendee with duplicate check and unique ticket ID."""
    attendee_name = (attendee_name or "").strip()
    email = (email or "").strip().lower()
    phone = (phone or "").strip()
    category = (category or "General").strip()
    ticket_type = (ticket_type or "Standard").strip()

    if not attendee_name or not email or not phone or not event_id:
        return False, "All required registration fields (Name, Email, Phone, Event) must be filled.", None
    if not validate_email(email):
        return False, "Please enter a valid email address.", None
    if not validate_phone(phone):
        return False, "Please enter a valid phone number (7 to 15 digits).", None
    if category not in ATTENDEE_CATEGORIES:
        return False, f"Invalid attendee category. Choose from: {', '.join(ATTENDEE_CATEGORIES)}.", None

    cursor.execute("SELECT id, event_name FROM events WHERE id = %s", (event_id,))
    event_row = cursor.fetchone()
    if not event_row:
        return False, "Selected event does not exist.", None

    cursor.execute(
        """
        SELECT attendee_id, ticket_id
        FROM attendees
        WHERE event_id = %s AND LOWER(email) = %s AND status != 'Cancelled'
        LIMIT 1
        """,
        (event_id, email),
    )
    existing = cursor.fetchone()
    if existing:
        return (
            False,
            f"Duplicate registration prevented: {email} is already registered for {event_row['event_name']} (Ticket {existing['ticket_id']}).",
            None,
        )

    ticket_id = generate_ticket_id(cursor)
    cursor.execute(
        """
        INSERT INTO attendees (event_id, attendee_name, email, phone, category, ticket_type, ticket_id, status)
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'Active')
        """,
        (event_id, attendee_name, email, phone, category, ticket_type, ticket_id),
    )
    new_id = cursor.lastrowid
    cursor.execute(
        """
        SELECT a.*, e.event_name, e.event_date
        FROM attendees a
        LEFT JOIN events e ON a.event_id = e.id
        WHERE a.attendee_id = %s
        """,
        (new_id,),
    )
    created = cursor.fetchone()
    return True, f"Attendee registered successfully! Digital Ticket ID: {ticket_id}", created


def extract_ticket_id(raw_input: str) -> str:
    """Normalize raw ticket ID or QR payload like 'EVENTSPHERE|EVT1001' -> 'EVT1001'."""
    val = (raw_input or "").strip().upper()
    if "|" in val:
        for part in val.split("|"):
            if part.strip().startswith("EVT"):
                return part.strip()
    return val


def verify_and_checkin_ticket(
    cursor, raw_ticket_input: str, perform_checkin: bool = False
) -> tuple[bool, str, dict | None]:
    """
    Verify a ticket ID / QR payload and optionally record QR check-in.
    Rejects invalid tickets, cancelled registrations, and duplicate check-ins.
    """
    ticket_id = extract_ticket_id(raw_ticket_input)
    if not ticket_id:
        return False, "Please enter or scan a Ticket ID.", None

    cursor.execute(
        """
        SELECT a.*, e.event_name, e.event_date, e.start_time, e.end_time,
               v.venue_name, v.location AS venue_location,
               att.attendance_id, att.check_in_time
        FROM attendees a
        LEFT JOIN events e ON a.event_id = e.id
        LEFT JOIN venues v ON e.venue_id = v.venue_id
        LEFT JOIN attendance att ON a.attendee_id = att.attendee_id
        WHERE UPPER(a.ticket_id) = %s
        LIMIT 1
        """,
        (ticket_id,),
    )
    ticket = cursor.fetchone()
    if not ticket:
        return False, f"Invalid Ticket: Ticket ID '{ticket_id}' was not found.", None

    if (ticket.get("status") or "Active") == "Cancelled":
        return (
            False,
            f"Ticket Rejected: Registration for {ticket['attendee_name']} ({ticket['ticket_id']}) has been cancelled.",
            ticket,
        )

    if ticket.get("attendance_id"):
        checked_at = ticket["check_in_time"]
        if perform_checkin:
            return (
                False,
                f"Already Checked In: {ticket['attendee_name']} ({ticket['ticket_id']}) checked in at {checked_at}.",
                ticket,
            )
        return (
            True,
            f"Ticket Valid (Already Checked In at {checked_at}).",
            ticket,
        )

    if perform_checkin:
        cursor.execute(
            """
            INSERT INTO attendance (attendee_id, event_id, ticket_id, status)
            VALUES (%s, %s, %s, 'Checked In')
            """,
            (ticket["attendee_id"], ticket["event_id"], ticket["ticket_id"]),
        )
        cursor.execute(
            "SELECT check_in_time FROM attendance WHERE attendee_id = %s",
            (ticket["attendee_id"],),
        )
        att_row = cursor.fetchone()
        ticket["check_in_time"] = att_row["check_in_time"] if att_row else None
        return (
            True,
            f"Check-in Successful! {ticket['attendee_name']} ({ticket['ticket_id']}) marked as Present.",
            ticket,
        )

    return (
        True,
        f"Ticket Valid: {ticket['ticket_id']} is genuine and active for {ticket['event_name']}.",
        ticket,
    )


def get_attendance_stats(cursor, event_id: int | None = None) -> dict:
    """Compute live attendance statistics from attendees and attendance tables."""
    where_att = "WHERE a.event_id = %s" if event_id else ""
    params = (event_id,) if event_id else ()

    cursor.execute(
        f"""
        SELECT
            COUNT(*) AS total_registrations,
            SUM(CASE WHEN a.status != 'Cancelled' THEN 1 ELSE 0 END) AS active_registered,
            SUM(CASE WHEN a.status = 'Cancelled' THEN 1 ELSE 0 END) AS cancelled_count,
            SUM(CASE WHEN a.status != 'Cancelled' AND att.attendance_id IS NOT NULL THEN 1 ELSE 0 END) AS present_count
        FROM attendees a
        LEFT JOIN attendance att ON a.attendee_id = att.attendee_id
        {where_att}
        """,
        params,
    )
    row = cursor.fetchone() or {}
    total_reg = int(row.get("total_registrations") or 0)
    active = int(row.get("active_registered") or 0)
    cancelled = int(row.get("cancelled_count") or 0)
    present = int(row.get("present_count") or 0)
    absent = max(0, active - present)
    rate = round((present / active) * 100, 1) if active > 0 else 0.0

    return {
        "total_registrations": total_reg,
        "active_registered": active,
        "present_count": present,
        "absent_count": absent,
        "cancelled_count": cancelled,
        "attendance_rate": rate,
    }


def get_smtp_status() -> dict:
    """Inspect SMTP environment configuration without exposing any secret password."""
    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "587") or 587)
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "").strip()
    sender = os.environ.get("SMTP_FROM", user).strip()
    configured = bool(host and user and password)
    return {
        "configured": configured,
        "host": host or "Not set (set SMTP_HOST)",
        "port": port,
        "user": user or "Not set (set SMTP_USER)",
        "sender": sender or "noreply@eventsphere.local",
        "use_tls": os.environ.get("SMTP_USE_TLS", "true").lower() in ("1", "true", "yes"),
    }


def send_and_log_notification(
    cursor,
    recipient: str,
    notification_type: str,
    subject: str,
    message: str,
    event_id: int | None = None,
) -> str:
    """
    Send an email if SMTP environment variables are configured, otherwise log cleanly
    into the MySQL notifications table with 'Logged (SMTP Pending)' status.
    """
    smtp_cfg = get_smtp_status()
    delivery_status = "Logged (SMTP Pending)"

    if smtp_cfg["configured"] and validate_email(recipient):
        try:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = smtp_cfg["sender"]
            msg["To"] = recipient
            msg.set_content(message)

            with smtplib.SMTP(smtp_cfg["host"], smtp_cfg["port"], timeout=8) as server:
                if smtp_cfg["use_tls"]:
                    server.starttls()
                server.login(smtp_cfg["user"], os.environ.get("SMTP_PASSWORD", ""))
                server.send_message(msg)
            delivery_status = "Sent"
        except Exception:
            delivery_status = "Failed"

    cursor.execute(
        """
        INSERT INTO notifications (event_id, recipient, notification_type, subject, message, delivery_status)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (event_id, recipient, notification_type, subject, message, delivery_status),
    )
    return delivery_status


def upsert_event_budget(
    cursor,
    event_id: int,
    allocated_budget: float,
    alert_threshold_pct: int = 80,
    auto_approve_limit: float = 0.0,
    notes: str = "",
) -> None:
    """Assign/update an event's budget in both budgets and events tables atomically."""
    alert_threshold_pct = max(10, min(100, int(alert_threshold_pct or 80)))
    auto_approve_limit = max(0.0, float(auto_approve_limit or 0.0))

    cursor.execute("UPDATE events SET budget = %s WHERE id = %s", (allocated_budget, event_id))
    cursor.execute(
        """
        INSERT INTO budgets (event_id, allocated_budget, alert_threshold_pct, auto_approve_limit, notes)
        VALUES (%s, %s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            allocated_budget = VALUES(allocated_budget),
            alert_threshold_pct = VALUES(alert_threshold_pct),
            auto_approve_limit = VALUES(auto_approve_limit),
            notes = VALUES(notes)
        """,
        (event_id, allocated_budget, alert_threshold_pct, auto_approve_limit, notes),
    )


def check_budget_alerts(cursor, event_id: int) -> list[str]:
    """Evaluate budget threshold / overrun for an event and log automated notifications if breached."""
    cursor.execute(
        """
        SELECT e.id, e.event_name,
               COALESCE(b.allocated_budget, e.budget, 0) AS allocated_budget,
               COALESCE(b.alert_threshold_pct, 80) AS threshold_pct
        FROM events e
        LEFT JOIN budgets b ON e.id = b.event_id
        WHERE e.id = %s
        """,
        (event_id,),
    )
    ev = cursor.fetchone()
    if not ev:
        return []

    budget_amt = float(ev["allocated_budget"] or 0)
    threshold_pct = int(ev["threshold_pct"] or 80)

    cursor.execute(
        "SELECT COALESCE(SUM(amount), 0) AS spent FROM expenses WHERE event_id = %s AND status = 'Approved'",
        (event_id,),
    )
    spent = float(cursor.fetchone()["spent"] or 0)
    alerts = []

    if budget_amt > 0:
        util = (spent / budget_amt) * 100.0
        if spent > budget_amt:
            msg = f"Budget Overrun Alert: Approved expenses (₹{spent:,.0f}) exceed allocated budget (₹{budget_amt:,.0f}) for {ev['event_name']}."
            send_and_log_notification(
                cursor,
                recipient="organizer@eventsphere.local",
                notification_type="Budget Alert",
                subject=f"Budget Exceeded: {ev['event_name']}",
                message=msg,
                event_id=event_id,
            )
            alerts.append(msg)
        elif util >= threshold_pct:
            msg = f"Budget Threshold Alert: {ev['event_name']} has utilized {util:.1f}% (threshold {threshold_pct}%) of its ₹{budget_amt:,.0f} budget."
            send_and_log_notification(
                cursor,
                recipient="organizer@eventsphere.local",
                notification_type="Budget Alert",
                subject=f"Budget Threshold ({util:.0f}%): {ev['event_name']}",
                message=msg,
                event_id=event_id,
            )
            alerts.append(msg)
    return alerts


def process_expense_with_automation(
    cursor,
    event_id: int,
    description: str,
    category: str,
    amount: float,
    expense_date: str,
    requested_by: str,
    status: str = "Pending",
) -> tuple[int, str, str]:
    """
    Insert expense and apply automated budget rules:
    - Auto-approve if Pending and within event's auto_approve_limit & remaining budget.
    - Log automated Budget Alert notification if expense exceeds remaining budget or crosses threshold.
    Returns (expense_id, final_status, feedback_message).
    """
    cursor.execute(
        """
        SELECT e.event_name,
               COALESCE(b.allocated_budget, e.budget, 0) AS allocated_budget,
               COALESCE(b.auto_approve_limit, 0) AS auto_approve_limit
        FROM events e
        LEFT JOIN budgets b ON e.id = b.event_id
        WHERE e.id = %s
        """,
        (event_id,),
    )
    ev = cursor.fetchone()
    if not ev:
        raise ValueError("Selected event not found.")

    budget_amt = float(ev["allocated_budget"] or 0)
    auto_limit = float(ev["auto_approve_limit"] or 0)

    cursor.execute(
        "SELECT COALESCE(SUM(amount), 0) AS spent FROM expenses WHERE event_id = %s AND status = 'Approved'",
        (event_id,),
    )
    spent_so_far = float(cursor.fetchone()["spent"] or 0)
    remaining_before = budget_amt - spent_so_far

    decision_note = ""
    final_status = status if status in ("Pending", "Approved", "Rejected") else "Pending"
    auto_note = ""

    if final_status == "Pending" and auto_limit > 0 and amount <= auto_limit and (spent_so_far + amount) <= budget_amt:
        final_status = "Approved"
        decision_note = f"Auto-approved (within ₹{auto_limit:,.0f} limit)"
        auto_note = " Auto-approved within budget limit!"
    elif budget_amt > 0 and amount > remaining_before and final_status != "Rejected":
        auto_note = f" Warning: Exceeds remaining budget (₹{remaining_before:,.0f}) — budget alert logged."
        send_and_log_notification(
            cursor,
            recipient=requested_by or "organizer@eventsphere.local",
            notification_type="Budget Alert",
            subject=f"Over-Budget Expense Submitted: {description}",
            message=(
                f"Expense '{description}' (₹{amount:,.0f}) for {ev['event_name']} exceeds remaining budget "
                f"(₹{remaining_before:,.0f}). Review in Expense Approvals."
            ),
            event_id=event_id,
        )

    cursor.execute(
        """
        INSERT INTO expenses (event_id, description, category, amount, expense_date, requested_by, status, decision_note)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (event_id, description, category, amount, expense_date, requested_by, final_status, decision_note),
    )
    new_id = cursor.lastrowid

    if final_status == "Approved":
        if decision_note:
            send_and_log_notification(
                cursor,
                recipient=requested_by or "organizer@eventsphere.local",
                notification_type="Expense Approval",
                subject=f"Auto-Approved: {description} (₹{amount:,.0f})",
                message=f"Expense '{description}' for {ev['event_name']} was automatically approved ({decision_note}).",
                event_id=event_id,
            )
        check_budget_alerts(cursor, event_id)

    msg = f"Expense '{description}' (₹{amount:,.0f}) saved as {final_status}.{auto_note}"
    return new_id, final_status, msg


def get_financial_summary(cursor, event_id: int | None = None) -> dict:
    """Compute live budget, approved/pending expenses, remaining budget, and sponsorship revenue."""
    ev_where = "WHERE id = %s" if event_id else ""
    exp_where = "WHERE event_id = %s" if event_id else ""
    sp_where = "WHERE event_id = %s" if event_id else ""
    params = (event_id,) if event_id else ()

    cursor.execute(
        f"SELECT COALESCE(SUM(budget), 0) AS total_budget FROM events {ev_where}",
        params,
    )
    total_budget = float(cursor.fetchone()["total_budget"] or 0)

    alert_threshold_pct = 80
    auto_approve_limit = 0.0
    if event_id:
        cursor.execute(
            "SELECT alert_threshold_pct, auto_approve_limit FROM budgets WHERE event_id = %s",
            (event_id,),
        )
        b_row = cursor.fetchone()
        if b_row:
            alert_threshold_pct = int(b_row["alert_threshold_pct"] or 80)
            auto_approve_limit = float(b_row["auto_approve_limit"] or 0)

    cursor.execute(
        f"""
        SELECT
            COALESCE(SUM(CASE WHEN status = 'Approved' THEN amount ELSE 0 END), 0) AS approved_expenses,
            COALESCE(SUM(CASE WHEN status = 'Pending' THEN amount ELSE 0 END), 0) AS pending_expenses,
            COALESCE(SUM(CASE WHEN status != 'Rejected' THEN amount ELSE 0 END), 0) AS committed_expenses,
            SUM(CASE WHEN status = 'Pending' THEN 1 ELSE 0 END) AS pending_count,
            SUM(CASE WHEN status = 'Approved' THEN 1 ELSE 0 END) AS approved_count,
            COUNT(*) AS total_expense_count
        FROM expenses
        {exp_where}
        """,
        params,
    )
    exp_row = cursor.fetchone() or {}
    approved_expenses = float(exp_row.get("approved_expenses") or 0)
    pending_expenses = float(exp_row.get("pending_expenses") or 0)
    committed_expenses = float(exp_row.get("committed_expenses") or 0)
    remaining_budget = total_budget - approved_expenses
    utilization_pct = round((approved_expenses / total_budget) * 100, 1) if total_budget > 0 else 0.0

    cursor.execute(
        f"""
        SELECT
            COALESCE(SUM(CASE WHEN status = 'Received' THEN amount ELSE 0 END), 0) AS received_sponsorship,
            COALESCE(SUM(amount), 0) AS total_sponsorship,
            COUNT(*) AS sponsor_count
        FROM sponsorships
        {sp_where}
        """,
        params,
    )
    sp_row = cursor.fetchone() or {}
    received_sponsorship = float(sp_row.get("received_sponsorship") or 0)
    total_sponsorship = float(sp_row.get("total_sponsorship") or 0)

    cursor.execute(
        f"""
        SELECT category, COALESCE(SUM(amount), 0) AS total_amount
        FROM expenses
        {exp_where} {"AND" if exp_where else "WHERE"} status != 'Rejected'
        GROUP BY category
        ORDER BY total_amount DESC
        """,
        params,
    )
    by_category = [
        {"category": r["category"], "amount": float(r["total_amount"] or 0)}
        for r in cursor.fetchall()
    ]

    cursor.execute(
        """
        SELECT e.id, e.event_name, e.event_date,
               COALESCE(b.allocated_budget, e.budget, 0) AS allocated_budget,
               COALESCE(b.alert_threshold_pct, 80) AS alert_threshold_pct,
               COALESCE(b.auto_approve_limit, 0) AS auto_approve_limit,
               COALESCE(SUM(CASE WHEN ex.status = 'Approved' THEN ex.amount ELSE 0 END), 0) AS approved_expenses,
               COALESCE(SUM(CASE WHEN ex.status = 'Pending' THEN ex.amount ELSE 0 END), 0) AS pending_expenses
        FROM events e
        LEFT JOIN budgets b ON e.id = b.event_id
        LEFT JOIN expenses ex ON e.id = ex.event_id
        GROUP BY e.id, e.event_name, e.event_date, b.allocated_budget, e.budget, b.alert_threshold_pct, b.auto_approve_limit
        ORDER BY e.event_date ASC
        """
    )
    event_budgets = []
    for eb in cursor.fetchall():
        b_amt = float(eb["allocated_budget"] or 0)
        app_amt = float(eb["approved_expenses"] or 0)
        rem_amt = b_amt - app_amt
        util = round((app_amt / b_amt) * 100, 1) if b_amt > 0 else 0.0
        event_budgets.append(
            {
                **eb,
                "allocated_budget": b_amt,
                "approved_expenses": app_amt,
                "pending_expenses": float(eb["pending_expenses"] or 0),
                "remaining_budget": rem_amt,
                "utilization_pct": util,
            }
        )

    return {
        "total_budget": total_budget,
        "approved_expenses": approved_expenses,
        "pending_expenses": pending_expenses,
        "committed_expenses": committed_expenses,
        "remaining_budget": remaining_budget,
        "utilization_pct": utilization_pct,
        "alert_threshold_pct": alert_threshold_pct,
        "auto_approve_limit": auto_approve_limit,
        "over_budget": remaining_budget < 0,
        "near_threshold": utilization_pct >= alert_threshold_pct,
        "pending_count": int(exp_row.get("pending_count") or 0),
        "approved_count": int(exp_row.get("approved_count") or 0),
        "total_expense_count": int(exp_row.get("total_expense_count") or 0),
        "received_sponsorship": received_sponsorship,
        "total_sponsorship": total_sponsorship,
        "sponsor_count": int(sp_row.get("sponsor_count") or 0),
        "net_funds": total_budget + received_sponsorship - approved_expenses,
        "by_category": by_category,
        "event_budgets": event_budgets,
    }


def get_analytics_data(cursor, date_range: str = "all") -> dict:
    """Compute live analytics data from MySQL with optional range filter (all, 6m, 30d, upcoming)."""
    range_sql = "1=1"
    if date_range == "6m":
        range_sql = "event_date >= DATE_SUB(CURDATE(), INTERVAL 6 MONTH)"
    elif date_range == "30d":
        range_sql = "event_date >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)"
    elif date_range == "upcoming":
        range_sql = "event_date >= CURDATE()"

    cursor.execute(
        f"""
        SELECT
            COUNT(*) AS total_events,
            SUM(CASE WHEN event_date < CURDATE() OR status = 'Completed' THEN 1 ELSE 0 END) AS completed_events,
            SUM(CASE WHEN event_date >= CURDATE() AND COALESCE(status, 'Planned') != 'Completed' THEN 1 ELSE 0 END) AS upcoming_events
        FROM events
        WHERE {range_sql}
        """
    )
    ev_counts = cursor.fetchone() or {}

    att_stats = get_attendance_stats(cursor)
    fin = get_financial_summary(cursor)

    # Monthly event statistics (sorted chronologically)
    cursor.execute(
        f"""
        SELECT DATE_FORMAT(event_date, '%Y-%m') AS ym,
               DATE_FORMAT(event_date, '%b %Y') AS label,
               COUNT(*) AS created_count,
               SUM(CASE WHEN event_date < CURDATE() OR status = 'Completed' THEN 1 ELSE 0 END) AS completed_count
        FROM events
        WHERE event_date IS NOT NULL AND {range_sql}
        GROUP BY ym, label
        ORDER BY ym ASC
        """
    )
    monthly_events = [
        {
            "label": r["label"],
            "created": int(r["created_count"] or 0),
            "completed": int(r["completed_count"] or 0),
        }
        for r in cursor.fetchall()
    ]

    # Event category distribution
    cursor.execute(
        f"""
        SELECT COALESCE(event_type, 'Other') AS category, COUNT(*) AS cnt
        FROM events
        WHERE {range_sql}
        GROUP BY category
        ORDER BY cnt DESC
        """
    )
    category_dist = [
        {"category": r["category"], "count": int(r["cnt"] or 0)}
        for r in cursor.fetchall()
    ]

    # Attendee registration & check-ins per event
    ev_range_alias = range_sql.replace("event_date", "e.event_date")
    cursor.execute(
        f"""
        SELECT e.event_name,
               COUNT(DISTINCT CASE WHEN a.status != 'Cancelled' THEN a.attendee_id END) AS registered,
               COUNT(DISTINCT att.attendance_id) AS checked_in
        FROM events e
        LEFT JOIN attendees a ON e.id = a.event_id
        LEFT JOIN attendance att ON a.attendee_id = att.attendee_id
        WHERE {ev_range_alias}
        GROUP BY e.id, e.event_name
        ORDER BY e.event_date ASC
        """
    )
    registrations_by_event = [
        {
            "event_name": r["event_name"],
            "registered": int(r["registered"] or 0),
            "checked_in": int(r["checked_in"] or 0),
        }
        for r in cursor.fetchall()
    ]

    return {
        "date_range": date_range,
        "total_events": int(ev_counts.get("total_events") or 0),
        "completed_events": int(ev_counts.get("completed_events") or 0),
        "upcoming_events": int(ev_counts.get("upcoming_events") or 0),
        "total_attendees": att_stats["active_registered"],
        "checked_in_attendees": att_stats["present_count"],
        "attendance_rate": att_stats["attendance_rate"],
        "total_budget": fin["total_budget"],
        "approved_expenses": fin["approved_expenses"],
        "remaining_budget": fin["remaining_budget"],
        "utilization_pct": fin["utilization_pct"],
        "total_sponsorship": fin["total_sponsorship"],
        "monthly_events": monthly_events,
        "category_dist": category_dist,
        "registrations_by_event": registrations_by_event,
    }


def query_reports(
    cursor,
    event_id: int | None = None,
    venue_id: int | None = None,
    start_date: str = "",
    end_date: str = "",
) -> dict:
    """Build filtered Event Performance, Attendee, Budget, and Vendor reports."""
    ev_where = ["1=1"]
    ev_params = []
    if event_id:
        ev_where.append("e.id = %s")
        ev_params.append(event_id)
    if venue_id:
        ev_where.append("e.venue_id = %s")
        ev_params.append(venue_id)
    if start_date:
        ev_where.append("e.event_date >= %s")
        ev_params.append(start_date)
    if end_date:
        ev_where.append("e.event_date <= %s")
        ev_params.append(end_date)
    where_sql = " AND ".join(ev_where)

    cursor.execute(
        f"""
        SELECT e.id, e.event_name, e.event_type, e.event_date, e.status,
               COALESCE(e.expected_attendees, 0) AS expected_attendees,
               COALESCE(e.budget, 0) AS budget,
               COALESCE(v.venue_name, 'Unassigned') AS venue_name,
               COUNT(DISTINCT CASE WHEN a.status != 'Cancelled' THEN a.attendee_id END) AS registered_count,
               COUNT(DISTINCT att.attendance_id) AS checked_in_count
        FROM events e
        LEFT JOIN venues v ON e.venue_id = v.venue_id
        LEFT JOIN attendees a ON e.id = a.event_id
        LEFT JOIN attendance att ON a.attendee_id = att.attendee_id
        WHERE {where_sql}
        GROUP BY e.id, e.event_name, e.event_type, e.event_date, e.status, e.expected_attendees, e.budget, v.venue_name
        ORDER BY e.event_date ASC
        """,
        tuple(ev_params),
    )
    event_performance = []
    for r in cursor.fetchall():
        reg = int(r["registered_count"] or 0)
        chk = int(r["checked_in_count"] or 0)
        r["attendance_pct"] = round((chk / reg) * 100, 1) if reg > 0 else 0.0
        event_performance.append(r)

    cursor.execute(
        f"""
        SELECT a.ticket_id, a.attendee_name, a.email, a.phone, a.category, a.ticket_type,
               a.status, e.event_name, e.event_date,
               CASE WHEN att.attendance_id IS NOT NULL THEN 'Checked In' ELSE 'Pending' END AS checkin_status
        FROM attendees a
        JOIN events e ON a.event_id = e.id
        LEFT JOIN attendance att ON a.attendee_id = att.attendee_id
        WHERE {where_sql}
        ORDER BY a.attendee_id DESC
        """,
        tuple(ev_params),
    )
    attendee_report = cursor.fetchall()

    cursor.execute(
        f"""
        SELECT e.id, e.event_name, e.event_date,
               COALESCE(e.budget, 0) AS budget,
               COALESCE(SUM(CASE WHEN ex.status = 'Approved' THEN ex.amount ELSE 0 END), 0) AS approved_expenses,
               COALESCE(SUM(CASE WHEN ex.status = 'Pending' THEN ex.amount ELSE 0 END), 0) AS pending_expenses,
               (SELECT COALESCE(SUM(sp.amount), 0) FROM sponsorships sp WHERE sp.event_id = e.id) AS sponsorship_revenue
        FROM events e
        LEFT JOIN expenses ex ON e.id = ex.event_id
        WHERE {where_sql}
        GROUP BY e.id, e.event_name, e.event_date, e.budget
        ORDER BY e.event_date ASC
        """,
        tuple(ev_params),
    )
    budget_report = []
    for r in cursor.fetchall():
        b = float(r["budget"] or 0)
        spent = float(r["approved_expenses"] or 0)
        r["remaining_budget"] = b - spent
        r["utilization_pct"] = round((spent / b) * 100, 1) if b > 0 else 0.0
        budget_report.append(r)

    cursor.execute(
        """
        SELECT vn.vendor_id, vn.vendor_name, vn.service_category, vn.contact_person,
               vn.contract_id, vn.contract_status, vn.status,
               COUNT(ev.id) AS assigned_events,
               COALESCE(SUM(ev.agreed_cost), 0) AS total_agreed_cost
        FROM vendors vn
        LEFT JOIN event_vendors ev ON vn.vendor_id = ev.vendor_id
        GROUP BY vn.vendor_id, vn.vendor_name, vn.service_category, vn.contact_person, vn.contract_id, vn.contract_status, vn.status
        ORDER BY assigned_events DESC, vn.vendor_name ASC
        """
    )
    vendor_report = cursor.fetchall()

    return {
        "event_performance": event_performance,
        "attendee_report": attendee_report,
        "budget_report": budget_report,
        "vendor_report": vendor_report,
    }


def build_report_csv(title: str, headers: list[str], rows: list[list]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([title])
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()


def build_report_pdf(title: str, subtitle: str, headers: list[str], rows: list[list]) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=24,
        rightMargin=24,
        topMargin=24,
        bottomMargin=24,
    )
    styles = getSampleStyleSheet()
    elements = [
        Paragraph(f"<b>EventSphere – {title}</b>", styles["Title"]),
        Paragraph(subtitle, styles["Normal"]),
        Spacer(1, 12),
    ]

    table_data = [headers] + (rows if rows else [["No records matching selected filters"] + [""] * (len(headers) - 1)])
    tbl = Table(table_data, repeatRows=1)
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f1f3d")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    elements.append(tbl)
    doc.build(elements)
    buf.seek(0)
    return buf.getvalue()


def get_optimization_insights(cursor) -> dict:
    """Compute resource & venue utilization %, detect unused/low/overbooked items, and suggest recommendations."""
    cursor.execute(
        """
        SELECT r.*, COALESCE(SUM(a.allocated_quantity), 0) AS total_allocated
        FROM resources r
        LEFT JOIN allocations a ON r.resource_id = a.resource_id
        GROUP BY r.resource_id
        ORDER BY r.resource_id ASC
        """
    )
    resource_metrics = []
    unused_resources = []
    low_resources = []

    for r in cursor.fetchall():
        qty = int(r["quantity"] or 0)
        avail = int(r["available_quantity"] or 0)
        used = max(0, qty - avail)
        util_pct = round((used / qty) * 100, 1) if qty > 0 else 0.0
        item = {
            **r,
            "used": used,
            "utilization_pct": util_pct,
        }
        resource_metrics.append(item)
        if used == 0:
            unused_resources.append(item)
        if qty > 0 and avail <= max(1, int(qty * 0.2)):
            low_resources.append(item)

    cursor.execute(
        """
        SELECT v.*,
               COUNT(e.id) AS event_count,
               COALESCE(MAX(e.expected_attendees), 0) AS max_attendees,
               COALESCE(SUM(e.expected_attendees), 0) AS sum_attendees
        FROM venues v
        LEFT JOIN events e ON v.venue_id = e.venue_id
        GROUP BY v.venue_id
        ORDER BY v.venue_id ASC
        """
    )
    venue_metrics = []
    overbooked_alerts = []
    for v in cursor.fetchall():
        cap = int(v["capacity"] or 0)
        max_att = int(v["max_attendees"] or 0)
        peak_load_pct = round((max_att / cap) * 100, 1) if cap > 0 else 0.0
        vm = {**v, "peak_load_pct": peak_load_pct}
        venue_metrics.append(vm)
        if cap > 0 and max_att >= int(cap * 0.85):
            overbooked_alerts.append(
                {
                    "type": "Venue Near/Over Capacity",
                    "name": v["venue_name"],
                    "detail": f"Peak demand {max_att} / {cap} capacity ({peak_load_pct}%)",
                }
            )

    # Check overlapping venue double-bookings if any exist in legacy rows
    cursor.execute(
        """
        SELECT e1.event_name AS event1, e2.event_name AS event2, v.venue_name, e1.event_date
        FROM events e1
        JOIN events e2 ON e1.venue_id = e2.venue_id AND e1.id < e2.id AND e1.event_date = e2.event_date
        JOIN venues v ON e1.venue_id = v.venue_id
        WHERE e1.start_time IS NOT NULL AND e1.end_time IS NOT NULL
          AND e2.start_time IS NOT NULL AND e2.end_time IS NOT NULL
          AND e1.start_time < e2.end_time AND e1.end_time > e2.start_time
        """
    )
    for ov in cursor.fetchall():
        overbooked_alerts.append(
            {
                "type": "Venue Double Booking",
                "name": ov["venue_name"],
                "detail": f"{ov['event1']} overlaps {ov['event2']} on {ov['event_date']}",
            }
        )

    avg_res_util = (
        round(sum(x["utilization_pct"] for x in resource_metrics) / len(resource_metrics), 1)
        if resource_metrics
        else 0.0
    )
    avg_venue_load = (
        round(sum(x["peak_load_pct"] for x in venue_metrics) / len(venue_metrics), 1)
        if venue_metrics
        else 0.0
    )

    return {
        "resource_metrics": resource_metrics,
        "venue_metrics": venue_metrics,
        "unused_resources": unused_resources,
        "low_resources": low_resources,
        "overbooked_alerts": overbooked_alerts,
        "avg_resource_util": avg_res_util,
        "avg_venue_load": avg_venue_load,
    }


def get_recommendations_for_event(cursor, event_id: int) -> dict:
    """Recommend conflict-free venues with sufficient capacity and available non-conflicting resources."""
    cursor.execute("SELECT * FROM events WHERE id = %s", (event_id,))
    ev = cursor.fetchone()
    if not ev:
        return {"event": None, "recommended_venues": [], "recommended_resources": []}

    req_att = int(ev.get("expected_attendees") or 0)
    ev_date = ev.get("event_date")
    start_t = parse_time(ev.get("start_time")) if ev.get("start_time") else None
    end_t = parse_time(ev.get("end_time")) if ev.get("end_time") else None

    cursor.execute("SELECT * FROM venues WHERE availability = 1 AND capacity >= %s ORDER BY capacity ASC", (req_att,))
    candidate_venues = cursor.fetchall()
    rec_venues = []
    for v in candidate_venues:
        has_conflict = False
        if ev_date and start_t and end_t:
            cursor.execute(
                """
                SELECT id FROM events
                WHERE venue_id = %s AND event_date = %s AND id != %s
                  AND start_time IS NOT NULL AND end_time IS NOT NULL
                  AND start_time < %s AND end_time > %s
                LIMIT 1
                """,
                (v["venue_id"], ev_date, event_id, end_t.strftime("%H:%M:%S"), start_t.strftime("%H:%M:%S")),
            )
            has_conflict = cursor.fetchone() is not None
        if not has_conflict:
            rec_venues.append(v)

    cursor.execute("SELECT * FROM resources WHERE available_quantity > 0 ORDER BY available_quantity DESC")
    candidate_resources = cursor.fetchall()
    rec_resources = []
    for r in candidate_resources:
        conflict = False
        if ev_date and start_t and end_t:
            cursor.execute(
                """
                SELECT a.allocation_id FROM allocations a
                JOIN events e2 ON a.event_id = e2.id
                WHERE a.resource_id = %s AND a.event_id != %s AND e2.event_date = %s
                  AND e2.start_time IS NOT NULL AND e2.end_time IS NOT NULL
                  AND e2.start_time < %s AND e2.end_time > %s
                LIMIT 1
                """,
                (r["resource_id"], event_id, ev_date, end_t.strftime("%H:%M:%S"), start_t.strftime("%H:%M:%S")),
            )
            conflict = cursor.fetchone() is not None
        if not conflict:
            rec_resources.append(r)

    return {
        "event": ev,
        "recommended_venues": rec_venues,
        "recommended_resources": rec_resources,
    }


def get_forecasting_data(cursor, horizon_months: int = 6) -> dict:
    """Compute operational demand forecasts from historical MySQL events, attendees, resources, and budgets."""
    if horizon_months not in (3, 6, 12):
        horizon_months = 6

    cursor.execute(
        """
        SELECT COUNT(*) AS total_events,
               COALESCE(AVG(NULLIF(expected_attendees, 0)), 150) AS avg_expected_att,
               COALESCE(AVG(NULLIF(budget, 0)), 25000) AS avg_budget,
               SUM(CASE WHEN event_date >= CURDATE() THEN 1 ELSE 0 END) AS upcoming_count
        FROM events
        """
    )
    ev_stats = cursor.fetchone() or {}
    total_events = int(ev_stats.get("total_events") or 0)
    upcoming_count = int(ev_stats.get("upcoming_count") or 0)
    avg_att = float(ev_stats.get("avg_expected_att") or 150)
    avg_budget = float(ev_stats.get("avg_budget") or 25000)

    cursor.execute("SELECT COUNT(*) AS cnt FROM attendees WHERE status != 'Cancelled'")
    total_registered = int(cursor.fetchone()["cnt"] or 0)

    cursor.execute("SELECT COALESCE(SUM(allocated_quantity), 0) AS total_alloc FROM allocations")
    total_alloc = int(cursor.fetchone()["total_alloc"] or 0)
    avg_res_per_event = max(1.0, round(total_alloc / max(1, total_events), 1))

    cursor.execute(
        """
        SELECT COALESCE(r.resource_type, 'Equipment') AS resource_type,
               COALESCE(SUM(a.allocated_quantity), 0) AS allocated_sum,
               COALESCE(SUM(r.quantity), 0) AS total_qty
        FROM resources r
        LEFT JOIN allocations a ON r.resource_id = a.resource_id
        GROUP BY r.resource_type
        ORDER BY total_qty DESC
        """
    )
    resource_demand_by_type = [
        {
            "resource_type": row["resource_type"],
            "demand_units": int(row["allocated_sum"] or 0) or int(row["total_qty"] or 0),
        }
        for row in cursor.fetchall()
    ]

    scale = horizon_months / 6.0
    horizon_events = max(1, int(round(max(1, upcoming_count) * scale)))
    growth_factor = 1.0 + (0.03 * horizon_months)
    forecasted_attendees = int(round(avg_att * horizon_events * growth_factor))
    required_venues = max(1, horizon_events)
    required_equipment = int(round(avg_res_per_event * horizon_events))
    estimated_budget = round(avg_budget * horizon_events, 2)

    cursor.execute(
        """
        SELECT e.id, e.event_name, e.event_date, e.event_type,
               COALESCE(e.expected_attendees, 0) AS expected_attendees,
               COALESCE(e.budget, 0) AS budget,
               COUNT(DISTINCT CASE WHEN a.status != 'Cancelled' THEN a.attendee_id END) AS current_registered
        FROM events e
        LEFT JOIN attendees a ON e.id = a.event_id
        GROUP BY e.id, e.event_name, e.event_date, e.event_type, e.expected_attendees, e.budget
        ORDER BY e.event_date ASC
        """
    )
    event_forecasts = []
    for r in cursor.fetchall():
        base_att = int(r["expected_attendees"] or 0) or int(round(avg_att))
        cur_reg = int(r["current_registered"] or 0)
        projected = max(cur_reg, int(round(base_att * 1.1)))
        event_forecasts.append(
            {
                **r,
                "projected_attendees": projected,
                "recommended_equipment": max(1, int(round(avg_res_per_event))),
            }
        )

    return {
        "horizon_months": horizon_months,
        "total_events": total_events,
        "upcoming_count": upcoming_count,
        "total_registered": total_registered,
        "forecasted_attendees": forecasted_attendees,
        "required_venues": required_venues,
        "required_equipment": required_equipment,
        "estimated_budget": estimated_budget,
        "avg_expected_att": round(avg_att, 1),
        "avg_budget": round(avg_budget, 2),
        "resource_demand_by_type": resource_demand_by_type,
        "event_forecasts": event_forecasts,
    }
