import mysql.connector


def get_db_connection():
    return mysql.connector.connect(
        host="localhost",
        user="root",
        password="root",
        database="eventsphere",
    )


def _column_exists(cursor, table_name: str, column_name: str) -> bool:
    cursor.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = 'eventsphere'
          AND TABLE_NAME = %s
          AND COLUMN_NAME = %s
        """,
        (table_name, column_name),
    )
    return cursor.fetchone()["cnt"] > 0


def _index_exists(cursor, table_name: str, index_name: str) -> bool:
    cursor.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = 'eventsphere'
          AND TABLE_NAME = %s
          AND INDEX_NAME = %s
        """,
        (table_name, index_name),
    )
    return cursor.fetchone()["cnt"] > 0


def ensure_schema():
    """Safely add missing Milestones 1-4 columns, FKs, and tables without deleting data."""
    conn = get_db_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        # Milestone 1 safe column & FK
        if not _column_exists(cursor, "events", "status"):
            cursor.execute(
                "ALTER TABLE events ADD COLUMN status VARCHAR(30) DEFAULT 'Planned'"
            )

        cursor.execute(
            """
            SELECT CONSTRAINT_NAME
            FROM information_schema.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = 'eventsphere'
              AND TABLE_NAME = 'events'
              AND COLUMN_NAME = 'venue_id'
              AND REFERENCED_TABLE_NAME = 'venues'
            """
        )
        if not cursor.fetchone():
            cursor.execute(
                """
                ALTER TABLE events
                ADD CONSTRAINT fk_events_venue
                FOREIGN KEY (venue_id) REFERENCES venues(venue_id)
                ON DELETE SET NULL ON UPDATE CASCADE
                """
            )

        # Milestone 2 safe extensions on attendees
        attendee_alterations = [
            ("category", "ALTER TABLE attendees ADD COLUMN category VARCHAR(30) NOT NULL DEFAULT 'General'"),
            ("ticket_type", "ALTER TABLE attendees ADD COLUMN ticket_type VARCHAR(30) NOT NULL DEFAULT 'Standard'"),
            ("ticket_id", "ALTER TABLE attendees ADD COLUMN ticket_id VARCHAR(30) DEFAULT NULL"),
            ("status", "ALTER TABLE attendees ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'Active'"),
            ("registered_at", "ALTER TABLE attendees ADD COLUMN registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
        ]
        for col, sql in attendee_alterations:
            if not _column_exists(cursor, "attendees", col):
                cursor.execute(sql)

        # Backfill unique ticket_id for any pre-existing attendee rows
        cursor.execute("SELECT attendee_id FROM attendees WHERE ticket_id IS NULL OR ticket_id = ''")
        for row in cursor.fetchall():
            tid = f"EVT{1000 + int(row['attendee_id'])}"
            cursor.execute(
                "UPDATE attendees SET ticket_id = %s WHERE attendee_id = %s",
                (tid, row["attendee_id"]),
            )

        if not _index_exists(cursor, "attendees", "uq_attendees_ticket_id"):
            cursor.execute(
                "ALTER TABLE attendees ADD UNIQUE KEY uq_attendees_ticket_id (ticket_id)"
            )
        if not _index_exists(cursor, "attendees", "idx_attendees_event_email"):
            cursor.execute(
                "ALTER TABLE attendees ADD INDEX idx_attendees_event_email (event_id, email)"
            )

        # Milestones 2-4 new tables (non-destructive)
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS attendance (
                attendance_id INT NOT NULL AUTO_INCREMENT,
                attendee_id INT NOT NULL,
                event_id INT NOT NULL,
                ticket_id VARCHAR(30) NOT NULL,
                check_in_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                status VARCHAR(20) NOT NULL DEFAULT 'Checked In',
                PRIMARY KEY (attendance_id),
                UNIQUE KEY uq_attendance_attendee (attendee_id),
                KEY idx_attendance_event (event_id),
                CONSTRAINT fk_attendance_attendee FOREIGN KEY (attendee_id) REFERENCES attendees(attendee_id) ON DELETE CASCADE,
                CONSTRAINT fk_attendance_event FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS vendors (
                vendor_id INT NOT NULL AUTO_INCREMENT,
                vendor_name VARCHAR(120) NOT NULL,
                service_category VARCHAR(60) NOT NULL,
                contact_person VARCHAR(100) NOT NULL,
                email VARCHAR(120) NOT NULL,
                phone VARCHAR(20) NOT NULL,
                address VARCHAR(200) DEFAULT '',
                contract_id VARCHAR(40) NOT NULL,
                contract_start DATE DEFAULT NULL,
                contract_end DATE DEFAULT NULL,
                payment_terms VARCHAR(150) DEFAULT '',
                contract_status VARCHAR(30) NOT NULL DEFAULT 'Active',
                status VARCHAR(30) NOT NULL DEFAULT 'Active',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (vendor_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS event_vendors (
                id INT NOT NULL AUTO_INCREMENT,
                event_id INT NOT NULL,
                vendor_id INT NOT NULL,
                service_notes VARCHAR(200) DEFAULT '',
                agreed_cost DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
                assignment_status VARCHAR(30) NOT NULL DEFAULT 'Assigned',
                assigned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                UNIQUE KEY uq_event_vendor (event_id, vendor_id),
                CONSTRAINT fk_ev_event FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,
                CONSTRAINT fk_ev_vendor FOREIGN KEY (vendor_id) REFERENCES vendors(vendor_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                expense_id INT NOT NULL AUTO_INCREMENT,
                event_id INT NOT NULL,
                description VARCHAR(180) NOT NULL,
                category VARCHAR(50) NOT NULL,
                amount DECIMAL(10, 2) NOT NULL,
                expense_date DATE NOT NULL,
                requested_by VARCHAR(100) NOT NULL DEFAULT 'Organizer',
                status VARCHAR(20) NOT NULL DEFAULT 'Pending',
                decision_note VARCHAR(200) DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (expense_id),
                KEY idx_expenses_event (event_id),
                CONSTRAINT fk_expenses_event FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS budgets (
                budget_id INT NOT NULL AUTO_INCREMENT,
                event_id INT NOT NULL,
                allocated_budget DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
                alert_threshold_pct INT NOT NULL DEFAULT 80,
                auto_approve_limit DECIMAL(10, 2) NOT NULL DEFAULT 0.00,
                notes VARCHAR(200) DEFAULT '',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (budget_id),
                UNIQUE KEY uq_budgets_event (event_id),
                CONSTRAINT fk_budgets_event FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """
        )

        # Backfill budgets table for existing events without overwriting existing rows
        cursor.execute(
            """
            INSERT IGNORE INTO budgets (event_id, allocated_budget)
            SELECT id, COALESCE(budget, 0) FROM events
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS sponsorships (
                sponsor_id INT NOT NULL AUTO_INCREMENT,
                event_id INT NOT NULL,
                sponsor_name VARCHAR(120) NOT NULL,
                contact_email VARCHAR(120) DEFAULT '',
                contact_phone VARCHAR(20) DEFAULT '',
                category VARCHAR(40) NOT NULL DEFAULT 'Gold',
                amount DECIMAL(10, 2) NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'Received',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (sponsor_id),
                KEY idx_sponsorships_event (event_id),
                CONSTRAINT fk_sponsorships_event FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """
        )

        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS notifications (
                notification_id INT NOT NULL AUTO_INCREMENT,
                event_id INT DEFAULT NULL,
                recipient VARCHAR(150) NOT NULL,
                notification_type VARCHAR(40) NOT NULL,
                subject VARCHAR(180) NOT NULL,
                message TEXT NOT NULL,
                delivery_status VARCHAR(40) NOT NULL DEFAULT 'Logged',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (notification_id),
                KEY idx_notifications_event (event_id),
                CONSTRAINT fk_notifications_event FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE SET NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """
        )

        conn.commit()
    finally:
        cursor.close()
        conn.close()
