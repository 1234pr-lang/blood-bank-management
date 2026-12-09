"""
Deletes ALL data from the Blood Bank database (tables are kept).
Run:  python reset_data.py
"""
import mysql.connector

import base1 as bb  # use "import main2 as bb" if your extended code is in base2.py

print(f"This will permanently delete all data in the '{bb.DB_NAME}' database.")
if input("Type YES to continue: ").strip() != "YES":
    print("Cancelled. Nothing was deleted.")
    raise SystemExit

keep_admins = input("Keep admin accounts so you can still log in? (y/n): ").strip().lower() == "y"

conn = mysql.connector.connect(host=bb.DB_HOST, user=bb.DB_USER, password=bb.DB_PASSWORD,
                               database=bb.DB_NAME, use_pure=True)
cur = conn.cursor()
tables = ["blood_requests", "donations", "patients", "BloodBank"]
if not keep_admins:
    tables.append("admins")

cur.execute("SET FOREIGN_KEY_CHECKS = 0")
for table in tables:
    cur.execute(f"TRUNCATE TABLE {table}")
    print(f"Cleared {table}")
cur.execute("SET FOREIGN_KEY_CHECKS = 1")
conn.commit()
cur.close()
conn.close()
print("Done. All data deleted.")
