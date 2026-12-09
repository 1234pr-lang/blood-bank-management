"""
Blood Bank Management System
----------------------------
Modules:
  * Admin Management          * Blood Request Management
  * Donor Registration        * Expiry Monitoring
  * Patient/Hospital Reg.     * Low Stock Detection
  * Blood Donation Management * Data Analysis
  * Blood Inventory           * Demand Prediction

Set DB_PASSWORD (and optionally DB_HOST / DB_USER) as environment variables
instead of hard-coding credentials.
"""

import os
import hashlib
import secrets
import getpass
from datetime import date, timedelta

import mysql.connector

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_USER = os.getenv("DB_USER", "root")
DB_PASSWORD = os.getenv("DB_PASSWORD", "NewPassword@123")
DB_NAME = "BloodBank"

BLOOD_GROUPS = ["A+", "A-", "B+", "B-", "O+", "O-", "AB+", "AB-"]
SHELF_LIFE_DAYS = 42        # whole-blood / red cell shelf life
LOW_STOCK_THRESHOLD = 5     # units per blood group
EXPIRY_WARNING_DAYS = 7     # warn when a batch expires within this many days
DONATION_GAP_DAYS = 90      # minimum gap between two donations by one donor


# ----------------------------------------------------------------------------
# Generic helpers
# ----------------------------------------------------------------------------
def ask(prompt):
    return input(f"{prompt} : ").strip()


def ask_required(prompt):
    while True:
        value = ask(prompt)
        if value:
            return value
        print("This field cannot be empty.")


def ask_int(prompt, minimum=None, maximum=None):
    while True:
        try:
            value = int(ask(prompt))
        except ValueError:
            print("Please enter a valid number.")
            continue
        if minimum is not None and value < minimum:
            print(f"Value must be at least {minimum}.")
            continue
        if maximum is not None and value > maximum:
            print(f"Value must be at most {maximum}.")
            continue
        return value


def ask_blood_group(prompt="Enter Blood Group"):
    print("Blood Groups:", ", ".join(BLOOD_GROUPS))
    while True:
        value = ask(prompt).upper()
        if value in BLOOD_GROUPS:
            return value
        print("Invalid blood group.")


def ask_phone():
    while True:
        phone = ask("Enter Phone Number")
        if phone.isdigit() and 10 <= len(phone) <= 15:
            return phone
        print("Phone number must be 10-15 digits.")


def print_table(headers, rows):
    if not rows:
        print("  (no records)")
        return
    rows = [["" if c is None else str(c) for c in r] for r in rows]
    widths = [max(len(str(h)), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    line = "+-" + "-+-".join("-" * w for w in widths) + "-+"
    print(line)
    print("| " + " | ".join(str(h).ljust(w) for h, w in zip(headers, widths)) + " |")
    print(line)
    for r in rows:
        print("| " + " | ".join(c.ljust(w) for c, w in zip(r, widths)) + " |")
    print(line)


def fetch_all(connection, sql, params=()):
    cursor = connection.cursor()
    cursor.execute(sql, params)
    rows = cursor.fetchall()
    cursor.close()
    return rows


def fetch_one(connection, sql, params=()):
    cursor = connection.cursor()
    cursor.execute(sql, params)
    row = cursor.fetchone()
    cursor.close()
    return row


def execute(connection, sql, params=()):
    cursor = connection.cursor()
    cursor.execute(sql, params)
    connection.commit()
    last_id, count = cursor.lastrowid, cursor.rowcount
    cursor.close()
    return last_id, count


# ----------------------------------------------------------------------------
# Password hashing
# ----------------------------------------------------------------------------
def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100_000)
    return f"{salt}${digest.hex()}"


def verify_password(password, stored):
    salt, _ = stored.split("$", 1)
    return secrets.compare_digest(hash_password(password, salt), stored)


# ----------------------------------------------------------------------------
# Schema setup
# ----------------------------------------------------------------------------
def column_exists(connection, table, column):
    row = fetch_one(
        connection,
        """SELECT COUNT(*) FROM information_schema.columns
           WHERE table_schema = %s AND table_name = %s AND column_name = %s""",
        (DB_NAME, table, column),
    )
    return row[0] > 0


def init_schema(connection):
    cursor = connection.cursor()

    # Donors (your original table - kept as is, existing data is preserved)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS BloodBank (
            id INT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(100) NOT NULL,
            blood_group VARCHAR(3) NOT NULL,
            phone VARCHAR(15),
            address VARCHAR(255)
        )
    """)
    if not column_exists(connection, "BloodBank", "last_donation_date"):
        cursor.execute("ALTER TABLE BloodBank ADD COLUMN last_donation_date DATE NULL")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS admins (
            admin_id INT AUTO_INCREMENT PRIMARY KEY,
            username VARCHAR(50) NOT NULL UNIQUE,
            password_hash VARCHAR(255) NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS patients (
            patient_id INT AUTO_INCREMENT PRIMARY KEY,
            name VARCHAR(100) NOT NULL,
            kind ENUM('Patient','Hospital') NOT NULL,
            blood_group VARCHAR(3),
            phone VARCHAR(15),
            address VARCHAR(255),
            registered_on DATE NOT NULL
        )
    """)

    # One row per collected batch. units_used tracks partial consumption.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS donations (
            donation_id INT AUTO_INCREMENT PRIMARY KEY,
            donor_id INT NOT NULL,
            blood_group VARCHAR(3) NOT NULL,
            units INT NOT NULL,
            units_used INT NOT NULL DEFAULT 0,
            donation_date DATE NOT NULL,
            expiry_date DATE NOT NULL,
            status ENUM('Available','Used','Expired') NOT NULL DEFAULT 'Available'
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS blood_requests (
            request_id INT AUTO_INCREMENT PRIMARY KEY,
            patient_id INT NOT NULL,
            blood_group VARCHAR(3) NOT NULL,
            units INT NOT NULL,
            request_date DATE NOT NULL,
            status ENUM('Pending','Fulfilled','Rejected') NOT NULL DEFAULT 'Pending',
            processed_date DATE NULL,
            FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
        )
    """)
    connection.commit()
    cursor.close()


# ----------------------------------------------------------------------------
# Admin management
# ----------------------------------------------------------------------------
def create_admin(connection):
    username = ask_required("Enter new admin username")
    if fetch_one(connection, "SELECT 1 FROM admins WHERE username = %s", (username,)):
        print("Username already exists.")
        return
    while True:
        password = getpass.getpass("Enter password (min 6 chars) : ")
        if len(password) < 6:
            print("Password too short.")
            continue
        if password != getpass.getpass("Confirm password : "):
            print("Passwords do not match.")
            continue
        break
    execute(connection, "INSERT INTO admins(username, password_hash) VALUES (%s, %s)",
            (username, hash_password(password)))
    print(f"Admin '{username}' created.")


def admin_login(connection):
    if fetch_one(connection, "SELECT COUNT(*) FROM admins")[0] == 0:
        print("No admin exists yet. Create the first admin account.")
        create_admin(connection)

    for _ in range(3):
        username = ask("Admin username")
        password = getpass.getpass("Password : ")
        row = fetch_one(connection, "SELECT password_hash FROM admins WHERE username = %s",
                        (username,))
        if row and verify_password(password, row[0]):
            print(f"Welcome, {username}!")
            return username
        print("Invalid username or password.")
    print("Too many failed attempts.")
    return None


def change_password(connection, username):
    row = fetch_one(connection, "SELECT password_hash FROM admins WHERE username = %s", (username,))
    if not verify_password(getpass.getpass("Current password : "), row[0]):
        print("Current password is wrong.")
        return
    new = getpass.getpass("New password (min 6 chars) : ")
    if len(new) < 6 or new != getpass.getpass("Confirm new password : "):
        print("Password too short or does not match.")
        return
    execute(connection, "UPDATE admins SET password_hash = %s WHERE username = %s",
            (hash_password(new), username))
    print("Password changed.")


def delete_admin(connection, current_user):
    username = ask_required("Username to delete")
    if username == current_user:
        print("You cannot delete your own account.")
        return
    _, count = execute(connection, "DELETE FROM admins WHERE username = %s", (username,))
    print("Admin deleted." if count else "Admin not found.")


def admin_management_menu(connection, username):
    while True:
        print("\n--- ADMIN MANAGEMENT ---")
        print("1. Add Admin\n2. List Admins\n3. Change My Password\n4. Delete Admin\n5. Back")
        choice = ask_int("Enter Your Choice", 1, 5)
        if choice == 1:
            create_admin(connection)
        elif choice == 2:
            print_table(["ID", "Username", "Created"],
                        fetch_all(connection, "SELECT admin_id, username, created_at FROM admins"))
        elif choice == 3:
            change_password(connection, username)
        elif choice == 4:
            delete_admin(connection, username)
        else:
            return


# ----------------------------------------------------------------------------
# Donor registration (your original functions, extended)
# ----------------------------------------------------------------------------
def register(connection):
    name = ask_required("Enter Name")
    blood_group = ask_blood_group("Enter Your Blood Group")
    phone = ask_phone()
    address = ask_required("Enter Your Address")

    _, count = execute(
        connection,
        "INSERT INTO BloodBank(name, blood_group, phone, address) VALUES (%s, %s, %s, %s)",
        (name, blood_group, phone, address),
    )
    print(f"Inserted Successfully {count} row(s) affected." if count else "Insertion failed")


def search(connection):
    blood_group = ask_blood_group("Enter your Choice")
    rows = fetch_all(
        connection,
        "SELECT id, name, blood_group, phone, address, last_donation_date "
        "FROM BloodBank WHERE blood_group = %s",
        (blood_group,),
    )
    if rows:
        print_table(["ID", "Name", "Group", "Phone", "Address", "Last Donation"], rows)
    else:
        print("No donor found with blood group", blood_group)


def show(connection):
    rows = fetch_all(
        connection,
        "SELECT id, name, blood_group, phone, address, last_donation_date FROM BloodBank",
    )
    print_table(["ID", "Name", "Group", "Phone", "Address", "Last Donation"], rows)


# ----------------------------------------------------------------------------
# Patient / Hospital registration
# ----------------------------------------------------------------------------
def register_patient(connection):
    print("Register as: 1. Patient  2. Hospital")
    kind = "Patient" if ask_int("Enter Your Choice", 1, 2) == 1 else "Hospital"
    name = ask_required(f"Enter {kind} Name")
    blood_group = ask_blood_group("Enter Blood Group Needed") if kind == "Patient" else None
    phone = ask_phone()
    address = ask_required("Enter Address")

    new_id, _ = execute(
        connection,
        """INSERT INTO patients(name, kind, blood_group, phone, address, registered_on)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (name, kind, blood_group, phone, address, date.today()),
    )
    print(f"{kind} registered successfully. Your ID is {new_id} (keep it for blood requests).")


def show_patients(connection):
    print_table(
        ["ID", "Name", "Type", "Group", "Phone", "Address", "Registered"],
        fetch_all(connection,
                  "SELECT patient_id, name, kind, blood_group, phone, address, registered_on "
                  "FROM patients"),
    )


# ----------------------------------------------------------------------------
# Expiry monitoring
# ----------------------------------------------------------------------------
def mark_expired(connection):
    """Flag every batch past its expiry date. Runs automatically before stock reports."""
    _, count = execute(
        connection,
        "UPDATE donations SET status = 'Expired' WHERE status = 'Available' AND expiry_date < CURDATE()",
    )
    return count


def expiry_monitoring(connection):
    newly = mark_expired(connection)
    if newly:
        print(f"{newly} batch(es) were just marked as Expired.")

    print(f"\n--- Batches expiring within {EXPIRY_WARNING_DAYS} days ---")
    soon = fetch_all(
        connection,
        """SELECT donation_id, blood_group, units - units_used, expiry_date,
                  DATEDIFF(expiry_date, CURDATE())
           FROM donations
           WHERE status = 'Available' AND expiry_date BETWEEN CURDATE() AND DATE_ADD(CURDATE(), INTERVAL %s DAY)
           ORDER BY expiry_date""",
        (EXPIRY_WARNING_DAYS,),
    )
    print_table(["Batch", "Group", "Units Left", "Expires On", "Days Left"], soon)

    print("\n--- Expired batches (wasted units) ---")
    expired = fetch_all(
        connection,
        """SELECT donation_id, blood_group, units - units_used, expiry_date
           FROM donations WHERE status = 'Expired' ORDER BY expiry_date DESC LIMIT 20""",
    )
    print_table(["Batch", "Group", "Units Wasted", "Expired On"], expired)


# ----------------------------------------------------------------------------
# Blood inventory and low stock
# ----------------------------------------------------------------------------
def get_inventory(connection):
    mark_expired(connection)
    rows = fetch_all(
        connection,
        """SELECT blood_group, SUM(units - units_used) FROM donations
           WHERE status = 'Available' AND expiry_date >= CURDATE() GROUP BY blood_group""",
    )
    stock = {bg: 0 for bg in BLOOD_GROUPS}
    for bg, units in rows:
        stock[bg] = int(units)
    return stock


def show_inventory(connection):
    stock = get_inventory(connection)
    rows = [(bg, stock[bg], "LOW" if stock[bg] < LOW_STOCK_THRESHOLD else "OK")
            for bg in BLOOD_GROUPS]
    print("\n--- BLOOD INVENTORY (usable units) ---")
    print_table(["Blood Group", "Units", "Status"], rows)
    print("Total units:", sum(stock.values()))


def low_stock_detection(connection):
    stock = get_inventory(connection)
    low = [(bg, u, LOW_STOCK_THRESHOLD - u) for bg, u in stock.items() if u < LOW_STOCK_THRESHOLD]
    print(f"\n--- LOW STOCK ALERT (threshold: {LOW_STOCK_THRESHOLD} units) ---")
    if not low:
        print("All blood groups are sufficiently stocked.")
        return
    print_table(["Blood Group", "Units In Stock", "Units Needed"], low)
    for bg, u, _ in low:
        label = "CRITICAL - OUT OF STOCK" if u == 0 else "Low"
        donors = fetch_one(connection, "SELECT COUNT(*) FROM BloodBank WHERE blood_group = %s", (bg,))[0]
        print(f"  {bg}: {label}. {donors} registered donor(s) can be contacted.")


# ----------------------------------------------------------------------------
# Blood donation management
# ----------------------------------------------------------------------------
def record_donation(connection):
    donor_id = ask_int("Enter Donor ID", 1)
    donor = fetch_one(
        connection,
        "SELECT id, name, blood_group, last_donation_date FROM BloodBank WHERE id = %s",
        (donor_id,),
    )
    if not donor:
        print("Donor not found.")
        return
    _, name, blood_group, last = donor

    if last and (date.today() - last).days < DONATION_GAP_DAYS:
        next_ok = last + timedelta(days=DONATION_GAP_DAYS)
        print(f"{name} donated on {last}. Not eligible until {next_ok}.")
        return

    units = ask_int("Units collected (1-2)", 1, 2)
    today = date.today()
    expiry = today + timedelta(days=SHELF_LIFE_DAYS)

    execute(
        connection,
        """INSERT INTO donations(donor_id, blood_group, units, donation_date, expiry_date)
           VALUES (%s, %s, %s, %s, %s)""",
        (donor_id, blood_group, units, today, expiry),
    )
    execute(connection, "UPDATE BloodBank SET last_donation_date = %s WHERE id = %s", (today, donor_id))
    print(f"Recorded {units} unit(s) of {blood_group} from {name}. Expires on {expiry}.")


def donation_history(connection):
    rows = fetch_all(
        connection,
        """SELECT d.donation_id, b.name, d.blood_group, d.units, d.units_used,
                  d.donation_date, d.expiry_date, d.status
           FROM donations d LEFT JOIN BloodBank b ON b.id = d.donor_id
           ORDER BY d.donation_date DESC, d.donation_id DESC LIMIT 50""",
    )
    print_table(["Batch", "Donor", "Group", "Units", "Used", "Donated", "Expires", "Status"], rows)


def eligible_donors(connection):
    blood_group = ask_blood_group()
    rows = fetch_all(
        connection,
        """SELECT id, name, phone, last_donation_date FROM BloodBank
           WHERE blood_group = %s
             AND (last_donation_date IS NULL OR DATEDIFF(CURDATE(), last_donation_date) >= %s)""",
        (blood_group, DONATION_GAP_DAYS),
    )
    print(f"\nDonors currently eligible to donate {blood_group}:")
    print_table(["ID", "Name", "Phone", "Last Donation"], rows)


def donation_menu(connection):
    while True:
        print("\n--- BLOOD DONATION MANAGEMENT ---")
        print("1. Record a Donation\n2. Donation History\n3. Find Eligible Donors\n4. Back")
        choice = ask_int("Enter Your Choice", 1, 4)
        if choice == 1:
            record_donation(connection)
        elif choice == 2:
            donation_history(connection)
        elif choice == 3:
            eligible_donors(connection)
        else:
            return


# ----------------------------------------------------------------------------
# Blood request management
# ----------------------------------------------------------------------------
def submit_request(connection):
    patient_id = ask_int("Enter your Patient/Hospital ID", 1)
    patient = fetch_one(connection, "SELECT name, blood_group FROM patients WHERE patient_id = %s",
                        (patient_id,))
    if not patient:
        print("ID not found. Please register first.")
        return
    print(f"Request for: {patient[0]}")
    blood_group = ask_blood_group("Blood Group Required")
    units = ask_int("Units required (1-20)", 1, 20)

    req_id, _ = execute(
        connection,
        """INSERT INTO blood_requests(patient_id, blood_group, units, request_date)
           VALUES (%s, %s, %s, %s)""",
        (patient_id, blood_group, units, date.today()),
    )
    print(f"Request submitted. Request ID: {req_id} (status: Pending).")


def list_requests(connection, status=None):
    sql = """SELECT r.request_id, p.name, p.kind, r.blood_group, r.units,
                    r.request_date, r.status, r.processed_date
             FROM blood_requests r JOIN patients p ON p.patient_id = r.patient_id"""
    params = ()
    if status:
        sql += " WHERE r.status = %s"
        params = (status,)
    sql += " ORDER BY r.request_date DESC, r.request_id DESC"
    print_table(["Req", "Requester", "Type", "Group", "Units", "Date", "Status", "Processed"],
                fetch_all(connection, sql, params))


def fulfill_request(connection, req_id, blood_group, units):
    """Deduct stock FIFO (earliest expiry first). Returns True on success."""
    cursor = connection.cursor()
    try:
        cursor.execute(
            """SELECT donation_id, units, units_used FROM donations
               WHERE blood_group = %s AND status = 'Available' AND expiry_date >= CURDATE()
               ORDER BY expiry_date, donation_id FOR UPDATE""",
            (blood_group,),
        )
        batches = cursor.fetchall()
        if sum(b[1] - b[2] for b in batches) < units:
            connection.rollback()
            return False

        remaining = units
        for donation_id, total, used in batches:
            if remaining == 0:
                break
            take = min(total - used, remaining)
            new_used = used + take
            new_status = "Used" if new_used >= total else "Available"
            cursor.execute(
                "UPDATE donations SET units_used = %s, status = %s WHERE donation_id = %s",
                (new_used, new_status, donation_id),
            )
            remaining -= take

        cursor.execute(
            "UPDATE blood_requests SET status = 'Fulfilled', processed_date = %s WHERE request_id = %s",
            (date.today(), req_id),
        )
        connection.commit()
        return True
    except mysql.connector.Error:
        connection.rollback()
        raise
    finally:
        cursor.close()


def process_request(connection):
    mark_expired(connection)
    print("\nPending requests:")
    list_requests(connection, "Pending")
    req_id = ask_int("Enter Request ID to process (0 to cancel)", 0)
    if req_id == 0:
        return

    req = fetch_one(
        connection,
        "SELECT blood_group, units, status FROM blood_requests WHERE request_id = %s", (req_id,))
    if not req or req[2] != "Pending":
        print("No pending request with that ID.")
        return
    blood_group, units, _ = req

    stock = get_inventory(connection)[blood_group]
    print(f"Request: {units} unit(s) of {blood_group}. Available stock: {stock} unit(s).")
    print("1. Fulfill  2. Reject  3. Back")
    choice = ask_int("Enter Your Choice", 1, 3)

    if choice == 1:
        if fulfill_request(connection, req_id, blood_group, units):
            print("Request fulfilled and stock updated.")
        else:
            print("Insufficient stock. Request remains Pending.")
    elif choice == 2:
        execute(connection,
                "UPDATE blood_requests SET status = 'Rejected', processed_date = %s WHERE request_id = %s",
                (date.today(), req_id))
        print("Request rejected.")


def request_menu(connection):
    while True:
        print("\n--- BLOOD REQUEST MANAGEMENT ---")
        print("1. View All Requests\n2. View Pending Requests\n3. Process a Request\n4. Back")
        choice = ask_int("Enter Your Choice", 1, 4)
        if choice == 1:
            list_requests(connection)
        elif choice == 2:
            list_requests(connection, "Pending")
        elif choice == 3:
            process_request(connection)
        else:
            return


# ----------------------------------------------------------------------------
# Data analysis
# ----------------------------------------------------------------------------
def last_months(n):
    """Return the last n month keys ('YYYY-MM'), oldest first."""
    y, m = date.today().year, date.today().month
    keys = []
    for _ in range(n):
        keys.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            m, y = 12, y - 1
    return keys[::-1]


def data_analysis(connection):
    mark_expired(connection)

    print("\n=== 1. Donors by blood group ===")
    print_table(["Group", "Donors"],
                fetch_all(connection,
                          "SELECT blood_group, COUNT(*) FROM BloodBank GROUP BY blood_group ORDER BY 2 DESC"))

    print("\n=== 2. Unit flow per blood group (collected / used / expired) ===")
    print_table(
        ["Group", "Collected", "Used", "Expired (wasted)"],
        fetch_all(connection,
                  """SELECT blood_group, SUM(units), SUM(units_used),
                            SUM(CASE WHEN status='Expired' THEN units - units_used ELSE 0 END)
                     FROM donations GROUP BY blood_group ORDER BY blood_group"""),
    )

    total_collected = fetch_one(connection, "SELECT COALESCE(SUM(units),0) FROM donations")[0]
    wasted = fetch_one(connection,
                       "SELECT COALESCE(SUM(units - units_used),0) FROM donations WHERE status='Expired'")[0]
    if total_collected:
        print(f"Wastage rate: {wasted / total_collected * 100:.1f}% of all collected units expired.")

    print("\n=== 3. Request summary ===")
    print_table(["Status", "Requests", "Units"],
                fetch_all(connection,
                          "SELECT status, COUNT(*), SUM(units) FROM blood_requests GROUP BY status"))
    done, total = fetch_one(
        connection,
        "SELECT SUM(status='Fulfilled'), COUNT(*) FROM blood_requests WHERE status <> 'Pending'")
    if total:
        print(f"Fulfilment rate (processed requests): {int(done) / total * 100:.1f}%")

    print("\n=== 4. Most requested blood groups ===")
    print_table(["Group", "Requests", "Units Requested"],
                fetch_all(connection,
                          """SELECT blood_group, COUNT(*), SUM(units) FROM blood_requests
                             GROUP BY blood_group ORDER BY SUM(units) DESC"""))

    print("\n=== 5. Monthly trend (last 6 months) ===")
    months = last_months(6)
    start = date(int(months[0][:4]), int(months[0][5:]), 1)
    don = dict(fetch_all(connection,
                         """SELECT DATE_FORMAT(donation_date,'%Y-%m'), SUM(units) FROM donations
                            WHERE donation_date >= %s GROUP BY 1""", (start,)))
    req = dict(fetch_all(connection,
                         """SELECT DATE_FORMAT(request_date,'%Y-%m'), SUM(units) FROM blood_requests
                            WHERE request_date >= %s GROUP BY 1""", (start,)))
    print_table(["Month", "Units Donated", "Units Requested"],
                [(m, int(don.get(m, 0)), int(req.get(m, 0))) for m in months])


# ----------------------------------------------------------------------------
# Demand prediction
# ----------------------------------------------------------------------------
def forecast_next(series):
    """
    Weighted moving average of the last 3 months (recent months count more)
    plus half of the recent month-on-month trend. Returns a non-negative int.
    """
    recent = series[-3:]
    weights = list(range(1, len(recent) + 1))
    wma = sum(v * w for v, w in zip(recent, weights)) / sum(weights)
    trend = (recent[-1] - recent[0]) / max(len(recent) - 1, 1)
    return max(0, round(wma + 0.5 * trend))


def demand_prediction(connection):
    months = last_months(6)
    start = date(int(months[0][:4]), int(months[0][5:]), 1)
    rows = fetch_all(
        connection,
        """SELECT blood_group, DATE_FORMAT(request_date,'%Y-%m'), SUM(units)
           FROM blood_requests WHERE request_date >= %s GROUP BY 1, 2""",
        (start,),
    )
    history = {bg: {m: 0 for m in months} for bg in BLOOD_GROUPS}
    for bg, month, units in rows:
        history[bg][month] = int(units)

    stock = get_inventory(connection)
    next_month = date.today().replace(day=28) + timedelta(days=5)

    print(f"\n--- DEMAND PREDICTION for {next_month.strftime('%B %Y')} ---")
    table = []
    for bg in BLOOD_GROUPS:
        series = [history[bg][m] for m in months]
        predicted = forecast_next(series)
        gap = stock[bg] - predicted
        advice = f"Collect {-gap} more unit(s)" if gap < 0 else "Stock sufficient"
        table.append((bg, " ".join(f"{v:>2}" for v in series), predicted, stock[bg], advice))
    print_table(["Group", f"Requests ({months[0]} .. {months[-1]})", "Predicted",
                 "In Stock", "Recommendation"], table)

    if sum(sum(h.values()) for h in history.values()) < 10:
        print("Note: very little request history so far - predictions are low confidence "
              "and will improve as more requests are recorded.")


# ----------------------------------------------------------------------------
# Menus
# ----------------------------------------------------------------------------
def admin_menu(connection, username):
    mark_expired(connection)
    while True:
        print(f"\n===== ADMIN PANEL ({username}) =====")
        print("1.  Blood Donation Management")
        print("2.  Blood Inventory")
        print("3.  Blood Request Management")
        print("4.  Expiry Monitoring")
        print("5.  Low Stock Detection")
        print("6.  Data Analysis")
        print("7.  Demand Prediction")
        print("8.  Show Donors (Members)")
        print("9.  Show Patients/Hospitals")
        print("10. Admin Management")
        print("11. Logout")

        choice = ask_int("Enter Your Choice", 1, 11)
        if choice == 1:
            donation_menu(connection)
        elif choice == 2:
            show_inventory(connection)
        elif choice == 3:
            request_menu(connection)
        elif choice == 4:
            expiry_monitoring(connection)
        elif choice == 5:
            low_stock_detection(connection)
        elif choice == 6:
            data_analysis(connection)
        elif choice == 7:
            demand_prediction(connection)
        elif choice == 8:
            show(connection)
        elif choice == 9:
            show_patients(connection)
        elif choice == 10:
            admin_management_menu(connection, username)
        else:
            print("Logged out.")
            return


def main():
    try:
        # Connect without a database first so it can be created if missing
        connection = mysql.connector.connect(
            host=DB_HOST, user=DB_USER, password=DB_PASSWORD, use_pure=True
        )
        cursor = connection.cursor()
        cursor.execute(f"CREATE DATABASE IF NOT EXISTS {DB_NAME}")
        cursor.close()
        connection.database = DB_NAME
        init_schema(connection)

        while True:
            print("\nWELCOME TO BLOOD BANK")
            print("1. Register as Donor")
            print("2. Register as Patient / Hospital")
            print("3. Search For a Blood Group Donor")
            print("4. Request Blood")
            print("5. Admin Login")
            print("6. Exit")

            choice = ask_int("Enter Your Choice", 1, 6)

            if choice == 1:
                register(connection)
            elif choice == 2:
                register_patient(connection)
            elif choice == 3:
                search(connection)
            elif choice == 4:
                submit_request(connection)
            elif choice == 5:
                user = admin_login(connection)
                if user:
                    admin_menu(connection, user)
            else:
                print("Thank You!")
                break

        connection.close()

    except mysql.connector.Error as e:
        print("Database Error:", e)
    except (KeyboardInterrupt, EOFError):
        print("\nExiting.")


if __name__ == "__main__":
    main()