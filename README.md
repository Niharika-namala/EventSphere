# EventSphere – Smart Event Planning & Resource Management System (Milestones 1–4)

Complete integrated B.Tech final-year project combining **Milestone 1** (Planning & Resources), **Milestone 2** (Registration, QR Tickets, Attendance & Vendors), **Milestone 3** (REST APIs, Budget, Expenses, Sponsorships & Automation), and **Milestone 4** (Analytics, PDF/CSV Reports, Optimization & Forecasting).

## Project Structure
```
Eventsphere/
├── app.py                   # Flask web routes + REST APIs
├── db.py                    # MySQL connection & non-destructive ensure_schema()
├── services.py              # Validation, QR generation, SMTP notifications, financials, analytics, PDF/CSV
├── requirements.txt         # Python dependencies
├── database/
│   └── schema.sql           # Complete non-destructive MySQL DDL (11 tables)
├── static/
│   └── style.css            # Responsive unified stylesheet
├── templates/               # Jinja2 HTML templates (19 templates)
└── tests/
    ├── test_live_mysql.py   # Milestone 1 live MySQL suite
    ├── test_milestone2.py   # Milestone 2 live MySQL suite
    ├── test_milestone3.py   # Milestone 3 live MySQL suite
    └── test_milestone4.py   # Milestone 4 + 10k-record performance suite
```

## Setup & Run Instructions
1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Ensure MySQL Server (`eventsphere` database) is running. Run `database/schema.sql` on a fresh database or let `ensure_schema()` safely upgrade existing tables without losing records.
3. *(Optional)* Configure SMTP environment variables for live email delivery (if unset, notifications are logged cleanly in MySQL):
   - `SMTP_HOST`, `SMTP_PORT` (default `587`), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS` (`true`)
4. Start the Flask application:
   ```bash
   python app.py
   ```
5. Open `http://127.0.0.1:5000` and log in with **`organizer`** / **`admin123`**.

## REST API Endpoints (Milestone 3 & 4)
- `GET / POST /api/events` | `GET / PUT / DELETE /api/events/<event_id>`
- `GET / POST /api/attendees` | `GET / PUT / DELETE /api/attendees/<attendee_id>`
- `GET / POST /api/budgets`
- `GET / POST /api/expenses`
- `GET / POST /api/sponsorships`
- `POST /api/check-availability`
- `GET /api/analytics` | `GET /api/optimization` | `GET /api/forecasting`
