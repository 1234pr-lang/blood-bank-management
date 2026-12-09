"""
Blood Bank web app: run `python app.py`, then open http://127.0.0.1:5000
Reuses the database logic in main.py (schema, FIFO stock, forecasting, hashing).
Install once:  pip install flask mysql-connector-python
"""
import base64
import math
import os
import secrets
import threading
import urllib.parse
import urllib.request
from datetime import date, timedelta
from decimal import Decimal
from functools import wraps

import mysql.connector
from flask import Flask, g, jsonify, request, send_from_directory, session

import base1 as bb

app = Flask(__name__, static_folder="static")
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)


# ---------- helpers ----------
def db():
    if "db" not in g:
        g.db = mysql.connector.connect(host=bb.DB_HOST, user=bb.DB_USER, password=bb.DB_PASSWORD,
                                       database=bb.DB_NAME, use_pure=True)
    return g.db


@app.teardown_appcontext
def close_db(_):
    conn = g.pop("db", None)
    if conn:
        conn.close()


def clean(value):
    if isinstance(value, Decimal):
        return int(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def rows(sql, params=()):
    return [[clean(c) for c in r] for r in bb.fetch_all(db(), sql, params)]


def sec(title, cols, data):
    return {"title": title, "cols": cols, "rows": data}


def body():
    return request.get_json(force=True, silent=True) or {}


def text(d, key):
    value = str(d.get(key, "")).strip()
    if not value:
        raise ValueError(f"{key.replace('_', ' ').capitalize()} is required.")
    return value


def group(d, key="blood_group"):
    value = text(d, key).upper()
    if value not in bb.BLOOD_GROUPS:
        raise ValueError("Choose a valid blood group.")
    return value


def number(d, key, lo, hi=10**9):
    try:
        value = int(d.get(key))
    except (TypeError, ValueError):
        raise ValueError(f"{key.replace('_', ' ').capitalize()} must be a number.")
    if not lo <= value <= hi:
        raise ValueError(f"{key.replace('_', ' ').capitalize()} must be between {lo} and {hi}.")
    return value


def phone(d):
    value = text(d, "phone")
    if not (value.isdigit() and 10 <= len(value) <= 15):
        raise ValueError("Phone number must be 10-15 digits.")
    return value


def admin_only(fn):
    @wraps(fn)
    def wrapper(*a, **k):
        if "admin" not in session:
            return jsonify(error="Admin login required."), 401
        return fn(*a, **k)
    return wrapper


@app.errorhandler(ValueError)
def bad_input(e):
    return jsonify(error=str(e)), 400


@app.errorhandler(mysql.connector.Error)
def db_error(e):
    return jsonify(error=f"Database error: {e}"), 500


# ---------- pages & auth ----------
@app.get("/")
def welcome():
    return send_from_directory("static", "welcome.html")


@app.get("/admin")
def index():
    return send_from_directory("static", "index.html")


@app.get("/donor")
@app.get("/signup")
def donor_page():
    return send_from_directory("static", "donor.html")


@app.get("/api/me")
def me():
    return jsonify(admin=session.get("admin"),
                   needs_setup=bb.fetch_one(db(), "SELECT COUNT(*) FROM admins")[0] == 0,
                   groups=bb.BLOOD_GROUPS, threshold=bb.LOW_STOCK_THRESHOLD)


@app.post("/api/setup")
def setup_admin():
    if bb.fetch_one(db(), "SELECT COUNT(*) FROM admins")[0]:
        return jsonify(error="An admin already exists."), 403
    return add_admin()


@app.post("/api/login")
def login():
    d = body()
    row = bb.fetch_one(db(), "SELECT password_hash FROM admins WHERE username = %s", (d.get("username", ""),))
    if not row or not bb.verify_password(d.get("password", ""), row[0]):
        return jsonify(error="Wrong username or password."), 401
    session["admin"] = d["username"]
    return jsonify(ok=True)


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


# ---------- public ----------
@app.post("/api/donors")
def add_donor():
    d = body()
    pw = str(d.get("password", ""))
    if len(pw) < 6:
        raise ValueError("Choose a password of at least 6 characters so you can log in later.")
    if bb.fetch_one(db(), "SELECT 1 FROM BloodBank WHERE phone = %s", (phone(d),)):
        raise ValueError("This phone number is already registered. Use Donor login instead.")
    bb.execute(db(), "INSERT INTO BloodBank(name, blood_group, phone, address, password_hash) VALUES (%s,%s,%s,%s,%s)",
               (text(d, "name"), group(d), phone(d), text(d, "address"), bb.hash_password(pw)))
    return jsonify(message="Account created. Choose the hospitals you can help in your donor profile.")


@app.post("/api/patients")
@admin_only
def add_patient():
    d = body()
    kind = d.get("kind")
    if kind not in ("Patient", "Hospital"):
        raise ValueError("Choose Patient or Hospital.")
    bg = group(d) if d.get("blood_group") else None
    new_id, _ = bb.execute(
        db(), "INSERT INTO patients(name, kind, blood_group, phone, address, registered_on) VALUES (%s,%s,%s,%s,%s,%s)",
        (text(d, "name"), kind, bg, phone(d), text(d, "address"), date.today()))
    return jsonify(message=f"Registered. Your ID is {new_id}. Keep it to request blood.")


@app.get("/api/donors/search")
@admin_only
def search_donors():
    bg = group(request.args, "bg")
    return jsonify(cols=["Name", "Group", "Phone", "Address", "Last donation"],
                   rows=rows("SELECT name, blood_group, phone, address, last_donation_date FROM BloodBank "
                             "WHERE blood_group = %s", (bg,)))


@app.post("/api/requests")
@admin_only
def add_request():
    d = body()
    pid = number(d, "patient_id", 1)
    if not bb.fetch_one(db(), "SELECT 1 FROM patients WHERE patient_id = %s", (pid,)):
        raise ValueError("That ID is not registered. Register first.")
    req_id, _ = bb.execute(db(), "INSERT INTO blood_requests(patient_id, blood_group, units, request_date) "
                                 "VALUES (%s,%s,%s,%s)", (pid, group(d), number(d, "units", 1, 20), date.today()))
    return jsonify(message=f"Request #{req_id} submitted. Status: Pending.")


# ---------- admin ----------
@app.get("/api/dashboard")
@admin_only
def dashboard():
    bb.mark_expired(db())
    stock = bb.get_inventory(db())
    one = lambda sql: bb.fetch_one(db(), sql)[0]
    return jsonify(
        stock=stock,
        pending=one("SELECT COUNT(*) FROM blood_requests WHERE status='Pending'"),
        donors=one("SELECT COUNT(*) FROM BloodBank"),
        expiring=int(one("SELECT COUNT(*) FROM donations WHERE status='Available' AND expiry_date BETWEEN "
                         f"CURDATE() AND DATE_ADD(CURDATE(), INTERVAL {bb.EXPIRY_WARNING_DAYS} DAY)")),
        low=[g_ for g_, u in stock.items() if u < bb.LOW_STOCK_THRESHOLD])


@app.post("/api/donations")
@admin_only
def add_donation():
    d = body()
    donor = bb.fetch_one(db(), "SELECT name, blood_group, last_donation_date FROM BloodBank WHERE id = %s",
                         (number(d, "donor_id", 1),))
    if not donor:
        raise ValueError("Donor not found.")
    name, bg, _ = donor
    wait = next_eligible(d["donor_id"])
    if wait:
        raise ValueError(f"{name} is not eligible until {wait}.")
    units, today = number(d, "units", 1, 2), date.today()
    expiry = today + timedelta(days=bb.SHELF_LIFE_DAYS)
    bb.execute(db(), "INSERT INTO donations(donor_id, blood_group, units, donation_date, expiry_date) "
                     "VALUES (%s,%s,%s,%s,%s)", (d["donor_id"], bg, units, today, expiry))
    bb.execute(db(), "UPDATE BloodBank SET last_donation_date = %s WHERE id = %s", (today, d["donor_id"]))
    return jsonify(message=f"Recorded {units} unit(s) of {bg} from {name}. Expires {expiry}.")


@app.get("/api/donations")
@admin_only
def list_donations():
    return jsonify(sections=[sec("Recent donations", ["Batch", "Donor", "Group", "Units", "Used", "Donated", "Expires", "Status"],
        rows("SELECT d.donation_id, b.name, d.blood_group, d.units, d.units_used, d.donation_date, d.expiry_date, d.status "
             "FROM donations d LEFT JOIN BloodBank b ON b.id = d.donor_id ORDER BY d.donation_id DESC LIMIT 50"))])


@app.get("/api/requests")
@admin_only
def list_requests():
    return jsonify(cols=["Request", "Requester", "Type", "Group", "Units", "Date", "Status"],
                   rows=rows("SELECT r.request_id, p.name, p.kind, r.blood_group, r.units, r.request_date, r.status "
                             "FROM blood_requests r JOIN patients p ON p.patient_id = r.patient_id "
                             "ORDER BY (r.status='Pending') DESC, r.request_id DESC"))


@app.post("/api/requests/<int:req_id>/<action>")
@admin_only
def process_request(req_id, action):
    req = bb.fetch_one(db(), "SELECT blood_group, units, status FROM blood_requests WHERE request_id = %s", (req_id,))
    if not req or req[2] != "Pending":
        raise ValueError("No pending request with that ID.")
    if action == "reject":
        bb.execute(db(), "UPDATE blood_requests SET status='Rejected', processed_date=%s WHERE request_id=%s",
                   (date.today(), req_id))
        return jsonify(message="Request rejected.")
    if action != "fulfill":
        raise ValueError("Unknown action.")
    bb.mark_expired(db())
    if not bb.fulfill_request(db(), req_id, req[0], req[1]):
        raise ValueError(f"Not enough {req[0]} in stock. The request stays pending.")
    return jsonify(message="Request fulfilled and stock updated.")


@app.get("/api/expiry")
@admin_only
def expiry():
    bb.mark_expired(db())
    return jsonify(sections=[
        sec(f"Expiring within {bb.EXPIRY_WARNING_DAYS} days", ["Batch", "Group", "Units left", "Expires", "Days left"],
            rows("SELECT donation_id, blood_group, units-units_used, expiry_date, DATEDIFF(expiry_date, CURDATE()) "
                 "FROM donations WHERE status='Available' AND expiry_date BETWEEN CURDATE() AND "
                 f"DATE_ADD(CURDATE(), INTERVAL {bb.EXPIRY_WARNING_DAYS} DAY) ORDER BY expiry_date")),
        sec("Expired (wasted units)", ["Batch", "Group", "Units wasted", "Expired on"],
            rows("SELECT donation_id, blood_group, units-units_used, expiry_date FROM donations "
                 "WHERE status='Expired' ORDER BY expiry_date DESC LIMIT 20"))])


@app.get("/api/analysis")
@admin_only
def analysis():
    bb.mark_expired(db())
    months = bb.last_months(6)
    start = date(int(months[0][:4]), int(months[0][5:]), 1)
    don = dict(rows("SELECT DATE_FORMAT(donation_date,'%Y-%m'), SUM(units) FROM donations WHERE donation_date >= %s GROUP BY 1", (start,)))
    req = dict(rows("SELECT DATE_FORMAT(request_date,'%Y-%m'), SUM(units) FROM blood_requests WHERE request_date >= %s GROUP BY 1", (start,)))
    return jsonify(sections=[
        sec("Donors by blood group", ["Group", "Donors"],
            rows("SELECT blood_group, COUNT(*) FROM BloodBank GROUP BY blood_group ORDER BY 2 DESC")),
        sec("Units collected, used and wasted", ["Group", "Collected", "Used", "Expired"],
            rows("SELECT blood_group, SUM(units), SUM(units_used), SUM(CASE WHEN status='Expired' THEN units-units_used ELSE 0 END) "
                 "FROM donations GROUP BY blood_group ORDER BY blood_group")),
        sec("Requests by status", ["Status", "Requests", "Units"],
            rows("SELECT status, COUNT(*), SUM(units) FROM blood_requests GROUP BY status")),
        sec("Most requested groups", ["Group", "Requests", "Units"],
            rows("SELECT blood_group, COUNT(*), SUM(units) FROM blood_requests GROUP BY blood_group ORDER BY SUM(units) DESC")),
        sec("Last 6 months", ["Month", "Units donated", "Units requested"],
            [[m, don.get(m, 0), req.get(m, 0)] for m in months])])


@app.get("/api/prediction")
@admin_only
def prediction():
    months = bb.last_months(6)
    start = date(int(months[0][:4]), int(months[0][5:]), 1)
    hist = {g_: {m: 0 for m in months} for g_ in bb.BLOOD_GROUPS}
    for g_, m, u in rows("SELECT blood_group, DATE_FORMAT(request_date,'%Y-%m'), SUM(units) FROM blood_requests "
                         "WHERE request_date >= %s GROUP BY 1, 2", (start,)):
        hist[g_][m] = u
    stock, out, total = bb.get_inventory(db()), [], 0
    for g_ in bb.BLOOD_GROUPS:
        series = [hist[g_][m] for m in months]
        total += sum(series)
        pred = bb.forecast_next(series)
        gap = stock[g_] - pred
        out.append([g_, " ".join(map(str, series)), pred, stock[g_], f"Collect {-gap} more" if gap < 0 else "Sufficient"])
    note = "Little request history so far, so treat these as rough estimates." if total < 10 else ""
    return jsonify(note=note, sections=[sec(f"Predicted demand for next month (requests {months[0]} to {months[-1]})",
                                            ["Group", "Monthly units", "Predicted", "In stock", "Advice"], out)])


@app.get("/api/people")
@admin_only
def people():
    return jsonify(sections=[
        sec("Donors", ["ID", "Name", "Group", "Phone", "Address", "Last donation"],
            rows("SELECT id, name, blood_group, phone, address, last_donation_date FROM BloodBank")),
        sec("Patients and hospitals", ["ID", "Name", "Type", "Group", "Phone", "Address", "Registered"],
            rows("SELECT patient_id, name, kind, blood_group, phone, address, registered_on FROM patients"))])


@app.get("/api/admins")
@admin_only
def list_admins():
    return jsonify(cols=["Username", "Created"], rows=rows("SELECT username, created_at FROM admins"))


@app.post("/api/admins")
def add_admin():
    if "admin" not in session and bb.fetch_one(db(), "SELECT COUNT(*) FROM admins")[0]:
        return jsonify(error="Admin login required."), 401
    d = body()
    username, password = text(d, "username"), str(d.get("password", ""))
    if len(password) < 6:
        raise ValueError("Password must be at least 6 characters.")
    if bb.fetch_one(db(), "SELECT 1 FROM admins WHERE username = %s", (username,)):
        raise ValueError("That username is taken.")
    bb.execute(db(), "INSERT INTO admins(username, password_hash) VALUES (%s,%s)", (username, bb.hash_password(password)))
    session["admin"] = session.get("admin") or username
    return jsonify(message=f"Admin '{username}' created.")


@app.delete("/api/admins/<username>")
@admin_only
def delete_admin(username):
    if username == session["admin"]:
        raise ValueError("You cannot delete your own account.")
    bb.execute(db(), "DELETE FROM admins WHERE username = %s", (username,))
    return jsonify(message="Admin deleted.")


# ---------- hospitals, donor portal, emergency alerts ----------
def extra_schema(conn):
    cur = conn.cursor()
    for col, ddl in [("password_hash", "VARCHAR(255) NULL"), ("lat", "DOUBLE NULL"), ("lng", "DOUBLE NULL"),
                     ("radius_km", "INT NOT NULL DEFAULT 10"), ("available", "TINYINT NOT NULL DEFAULT 1")]:
        if not bb.column_exists(conn, "BloodBank", col):
            cur.execute(f"ALTER TABLE BloodBank ADD COLUMN {col} {ddl}")
    cur.execute("""CREATE TABLE IF NOT EXISTS hospitals (
        hospital_id INT AUTO_INCREMENT PRIMARY KEY, name VARCHAR(120) NOT NULL, address VARCHAR(255),
        lat DOUBLE NOT NULL, lng DOUBLE NOT NULL)""")
    cur.execute("""CREATE TABLE IF NOT EXISTS alerts (
        alert_id INT AUTO_INCREMENT PRIMARY KEY, hospital_id INT NOT NULL, blood_group VARCHAR(3) NOT NULL,
        units INT NOT NULL, note VARCHAR(255), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        status ENUM('Open','Closed') NOT NULL DEFAULT 'Open',
        FOREIGN KEY (hospital_id) REFERENCES hospitals(hospital_id))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS alert_responses (
        response_id INT AUTO_INCREMENT PRIMARY KEY, alert_id INT NOT NULL, donor_id INT NOT NULL,
        status ENUM('Accepted','Arrived') NOT NULL DEFAULT 'Accepted', lat DOUBLE NULL, lng DOUBLE NULL,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY one_per_donor (alert_id, donor_id),
        FOREIGN KEY (alert_id) REFERENCES alerts(alert_id))""")
    cur.execute("""CREATE TABLE IF NOT EXISTS donor_hospitals (
        donor_id INT NOT NULL, hospital_id INT NOT NULL, PRIMARY KEY (donor_id, hospital_id),
        FOREIGN KEY (hospital_id) REFERENCES hospitals(hospital_id) ON DELETE CASCADE)""")
    conn.commit()
    cur.close()


def km(lat1, lng1, lat2, lng2):
    """Straight-line distance in km (haversine)."""
    if None in (lat1, lng1, lat2, lng2):
        return None
    p = math.pi / 180
    h = math.sin((lat2 - lat1) * p / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lng2 - lng1) * p / 2) ** 2
    return round(12742 * math.asin(math.sqrt(h)), 1)


def coord(d, key, lo, hi):
    try:
        v = float(d.get(key))
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number.")
    if not lo <= v <= hi:
        raise ValueError(f"{key} must be between {lo} and {hi}.")
    return v


def send_sms(number, message):
    """Sends via Twilio if TWILIO_SID / TWILIO_TOKEN / TWILIO_FROM are set; otherwise prints to the terminal."""
    sid, token, sender = os.getenv("TWILIO_SID"), os.getenv("TWILIO_TOKEN"), os.getenv("TWILIO_FROM")
    to = os.getenv("SMS_COUNTRY_CODE", "+91") + number
    if not (sid and token and sender):
        print(f"[SMS not sent - Twilio not configured] to {to}: {message}")
        return
    try:
        req = urllib.request.Request(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
            data=urllib.parse.urlencode({"To": to, "From": sender, "Body": message}).encode(),
            headers={"Authorization": "Basic " + base64.b64encode(f"{sid}:{token}".encode()).decode()})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print(f"[SMS failed] to {to}: {e}")


def next_eligible(donor_id):
    """Date the donor may give blood again, or None if eligible now. Uses the later of the
    donor's last_donation_date and the newest row in the donations table."""
    a = bb.fetch_one(db(), "SELECT last_donation_date FROM BloodBank WHERE id = %s", (donor_id,))
    b = bb.fetch_one(db(), "SELECT MAX(donation_date) FROM donations WHERE donor_id = %s", (donor_id,))
    dates = [x for x in (a[0] if a else None, b[0]) if x]
    if dates and (date.today() - max(dates)).days < bb.DONATION_GAP_DAYS:
        return max(dates) + timedelta(days=bb.DONATION_GAP_DAYS)
    return None


def donor_only(fn):
    @wraps(fn)
    def wrapper(*a, **k):
        if "donor" not in session:
            return jsonify(error="Please log in."), 401
        return fn(*a, **k)
    return wrapper


# --- admin: hospitals
@app.get("/api/hospitals")
@admin_only
def list_hospitals():
    return jsonify(cols=["ID", "Hospital", "Address", "Latitude", "Longitude"],
                   rows=rows("SELECT hospital_id, name, address, lat, lng FROM hospitals ORDER BY name"))


@app.post("/api/hospitals")
@admin_only
def add_hospital():
    d = body()
    bb.execute(db(), "INSERT INTO hospitals(name, address, lat, lng) VALUES (%s,%s,%s,%s)",
               (text(d, "name"), text(d, "address"), coord(d, "lat", -90, 90), coord(d, "lng", -180, 180)))
    return jsonify(message="Hospital added.")


# --- admin: emergency alerts
@app.post("/api/alerts")
@admin_only
def create_alert():
    d = body()
    hospital = bb.fetch_one(db(), "SELECT name FROM hospitals WHERE hospital_id = %s", (number(d, "hospital_id", 1),))
    if not hospital:
        raise ValueError("Choose a hospital.")
    bg, units = group(d), number(d, "units", 1, 50)
    bb.execute(db(), "INSERT INTO alerts(hospital_id, blood_group, units, note) VALUES (%s,%s,%s,%s)",
               (d["hospital_id"], bg, units, str(d.get("note", ""))[:250]))
    numbers = [r[0] for r in bb.fetch_all(
        db(), "SELECT b.phone FROM BloodBank b JOIN donor_hospitals dh ON dh.donor_id = b.id "
              "WHERE b.blood_group = %s AND b.available = 1 AND dh.hospital_id = %s "
              "AND (b.last_donation_date IS NULL OR DATEDIFF(CURDATE(), b.last_donation_date) >= %s)",
        (bg, int(d["hospital_id"]), bb.DONATION_GAP_DAYS))]
    link = os.getenv("PUBLIC_URL", request.host_url.rstrip("/")) + "/donor"
    msg = f"EMERGENCY: {units} unit(s) of {bg} blood needed at {hospital[0]}. Log in to accept and help: {link}"
    threading.Thread(target=lambda: [send_sms(n, msg) for n in numbers], daemon=True).start()
    if not numbers:
        return jsonify(message=f"Alert created, but no available, eligible {bg} donor has chosen this hospital.")
    return jsonify(message=f"Alert created and sent to {len(numbers)} available, eligible {bg} donor(s) who chose this hospital.")


@app.get("/api/alerts")
@admin_only
def list_alerts():
    return jsonify(cols=["Alert", "Hospital", "Group", "Units", "Sent", "Status", "Accepted", "Arrived"],
                   rows=rows("""SELECT a.alert_id, h.name, a.blood_group, a.units, a.created_at, a.status,
                                (SELECT COUNT(*) FROM alert_responses r WHERE r.alert_id = a.alert_id),
                                (SELECT COUNT(*) FROM alert_responses r WHERE r.alert_id = a.alert_id AND r.status = 'Arrived')
                                FROM alerts a JOIN hospitals h ON h.hospital_id = a.hospital_id
                                ORDER BY a.alert_id DESC LIMIT 30"""))


@app.get("/api/alerts/<int:alert_id>")
@admin_only
def track_alert(alert_id):
    a = bb.fetch_one(db(), """SELECT h.name, h.lat, h.lng, a.blood_group, a.units, a.status FROM alerts a
                              JOIN hospitals h ON h.hospital_id = a.hospital_id WHERE a.alert_id = %s""", (alert_id,))
    if not a:
        raise ValueError("Alert not found.")
    people_rows = []
    for name, ph, status, lat, lng, upd in bb.fetch_all(db(), """SELECT b.name, b.phone, r.status, r.lat, r.lng, r.updated_at
            FROM alert_responses r JOIN BloodBank b ON b.id = r.donor_id WHERE r.alert_id = %s
            ORDER BY r.updated_at DESC""", (alert_id,)):
        people_rows.append([name, ph, status, km(lat, lng, a[1], a[2]), str(upd),
                            f"https://www.google.com/maps?q={lat},{lng}" if lat is not None else None])
    return jsonify(title=f"{a[3]} needed at {a[0]}: {a[4]} unit(s) ({a[5]})",
                   cols=["Donor", "Phone", "Status", "Km from hospital", "Last update", "Location"], rows=people_rows)


@app.post("/api/alerts/<int:alert_id>/close")
@admin_only
def close_alert(alert_id):
    bb.execute(db(), "UPDATE alerts SET status = 'Closed' WHERE alert_id = %s", (alert_id,))
    return jsonify(message="Alert closed.")


# --- donor portal
@app.post("/api/donor/login")
def donor_login():
    d = body()
    row = bb.fetch_one(db(), "SELECT id, password_hash FROM BloodBank WHERE phone = %s", (text(d, "phone"),))
    pw = str(d.get("password", ""))
    if not row:
        return jsonify(error="No donor registered with this phone number."), 401
    if row[1] is None:  # donor imported without a password: first login sets it
        if len(pw) < 6:
            raise ValueError("First login: choose a password of at least 6 characters.")
        bb.execute(db(), "UPDATE BloodBank SET password_hash = %s WHERE id = %s", (bb.hash_password(pw), row[0]))
    elif not bb.verify_password(pw, row[1]):
        return jsonify(error="Wrong password."), 401
    session["donor"] = row[0]
    return jsonify(ok=True)


@app.post("/api/donor/logout")
def donor_logout():
    session.pop("donor", None)
    return jsonify(ok=True)


@app.get("/api/donor/me")
@donor_only
def donor_me():
    did = session["donor"]
    name, bg, lat, lng, avail = bb.fetch_one(
        db(), "SELECT name, blood_group, lat, lng, available FROM BloodBank WHERE id = %s", (did,))
    chosen = {r[0] for r in bb.fetch_all(db(), "SELECT hospital_id FROM donor_hospitals WHERE donor_id = %s", (did,))}
    hospitals = [dict(id=hid, name=hn, address=addr, km=km(lat, lng, hlat, hlng), chosen=hid in chosen)
                 for hid, hn, addr, hlat, hlng in bb.fetch_all(
                     db(), "SELECT hospital_id, name, address, lat, lng FROM hospitals ORDER BY name")]
    hospitals.sort(key=lambda h: (h["km"] is None, h["km"] or 0))
    alerts = []
    for aid, hname, addr, hlat, hlng, units, note, status in bb.fetch_all(db(), """
            SELECT a.alert_id, h.name, h.address, h.lat, h.lng, a.units, a.note, r.status
            FROM alerts a JOIN hospitals h ON h.hospital_id = a.hospital_id
            JOIN donor_hospitals dh ON dh.hospital_id = a.hospital_id AND dh.donor_id = %s
            LEFT JOIN alert_responses r ON r.alert_id = a.alert_id AND r.donor_id = %s
            WHERE a.status = 'Open' AND a.blood_group = %s ORDER BY a.alert_id DESC""", (did, did, bg)):
        alerts.append(dict(id=aid, hospital=hname, address=addr, lat=hlat, lng=hlng, units=units, note=note,
                           status=status, km=km(lat, lng, hlat, hlng)))
    wait = next_eligible(did)
    return jsonify(name=name, group=bg, lat=lat, lng=lng, available=bool(avail), hospitals=hospitals, alerts=alerts,
                   next_eligible=str(wait) if wait else None)


@app.post("/api/donor/profile")
@donor_only
def donor_profile():
    d = body()
    lat = coord(d, "lat", -90, 90) if str(d.get("lat", "")).strip() else None
    lng = coord(d, "lng", -180, 180) if str(d.get("lng", "")).strip() else None
    if (lat is None) != (lng is None):
        raise ValueError("Enter both latitude and longitude, or leave both empty.")
    did = session["donor"]
    bb.execute(db(), "UPDATE BloodBank SET lat = %s, lng = %s, available = %s WHERE id = %s",
               (lat, lng, 1 if d.get("available") else 0, did))
    cur = db().cursor()
    cur.execute("DELETE FROM donor_hospitals WHERE donor_id = %s", (did,))
    for hid in d.get("hospital_ids", []):
        if str(hid).isdigit():
            cur.execute("INSERT IGNORE INTO donor_hospitals(donor_id, hospital_id) "
                        "SELECT %s, hospital_id FROM hospitals WHERE hospital_id = %s", (did, int(hid)))
    db().commit()
    cur.close()
    return jsonify(message="Saved. You will get alerts for the hospitals you ticked.")


@app.post("/api/donor/accept/<int:alert_id>")
@donor_only
def donor_accept(alert_id):
    did = session["donor"]
    lat, lng, bg = bb.fetch_one(db(), "SELECT lat, lng, blood_group FROM BloodBank WHERE id = %s", (did,))
    if not bb.fetch_one(db(), "SELECT 1 FROM alerts a JOIN donor_hospitals dh ON dh.hospital_id = a.hospital_id AND dh.donor_id = %s "
                              "WHERE a.alert_id = %s AND a.status = 'Open' AND a.blood_group = %s", (did, alert_id, bg)):
        raise ValueError("This alert is closed or not for your blood group.")
    wait = next_eligible(did)
    if wait:
        raise ValueError(f"You donated recently. You can help again from {wait}.")
    if bb.fetch_one(db(), "SELECT 1 FROM alert_responses r JOIN alerts a ON a.alert_id = r.alert_id "
                          "WHERE r.donor_id = %s AND r.status = 'Accepted' AND a.status = 'Open' AND r.alert_id <> %s",
                    (did, alert_id)):
        raise ValueError("You already accepted another emergency. Mark it as arrived first.")
    bb.execute(db(), "INSERT INTO alert_responses(alert_id, donor_id, lat, lng) VALUES (%s,%s,%s,%s) "
                     "ON DUPLICATE KEY UPDATE alert_id = alert_id", (alert_id, did, lat, lng))
    return jsonify(message="Thank you! The hospital can now see you are on the way.")


@app.post("/api/donor/location")
@donor_only
def donor_location():
    d = body()
    bb.execute(db(), "UPDATE alert_responses SET lat = %s, lng = %s WHERE alert_id = %s AND donor_id = %s AND status = 'Accepted'",
               (coord(d, "lat", -90, 90), coord(d, "lng", -180, 180), number(d, "alert_id", 1), session["donor"]))
    return jsonify(ok=True)


@app.post("/api/donor/arrived/<int:alert_id>")
@donor_only
def donor_arrived(alert_id):
    bb.execute(db(), "UPDATE alert_responses SET status = 'Arrived' WHERE alert_id = %s AND donor_id = %s",
               (alert_id, session["donor"]))
    return jsonify(message="Marked as arrived. Thank you for donating!")


if __name__ == "__main__":
    server = mysql.connector.connect(host=bb.DB_HOST, user=bb.DB_USER, password=bb.DB_PASSWORD, use_pure=True)
    cur = server.cursor()
    cur.execute(f"CREATE DATABASE IF NOT EXISTS {bb.DB_NAME}")
    cur.close()
    server.database = bb.DB_NAME
    bb.init_schema(server)
    extra_schema(server)
    server.close()
    app.run(debug=False)
