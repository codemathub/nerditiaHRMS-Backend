"""
Migrate all data from the legacy MariaDB SQL dump (nerditia_attendance.sql)
into the target SQLAlchemy database (PostgreSQL or SQLite).

Usage:
    cd backend
    .venv/Scripts/python.exe scripts/migrate_sql_to_db.py
"""
import asyncio
import re
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

# Add backend/ to sys.path
BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import text
from app.database import Base, AsyncSessionLocal, engine
from app.models import (
    User,
    Attendance,
    Task,
    LeaveRequest,
    Holiday,
    EODReport,
    Notification,
    PettyCash,
    PettyCashDeposit,
    PettyCashOwnerExpense,
    GraphicUpload,
)

SQL_DUMP_PATH = BACKEND_DIR.parent / "nerditia_attendance.sql"

TABLE_MODEL_MAP = {
    "users": User,
    "attendance": Attendance,
    "tasks": Task,
    "leave_requests": LeaveRequest,
    "holidays": Holiday,
    "eod_reports": EODReport,
    "notifications": Notification,
    "petty_cash": PettyCash,
    "petty_cash_deposits": PettyCashDeposit,
    "petty_cash_owner_expenses": PettyCashOwnerExpense,
    "graphic_uploads": GraphicUpload,
}

# Order matters for foreign keys: users first
IMPORT_ORDER = [
    "users",
    "holidays",
    "attendance",
    "tasks",
    "leave_requests",
    "eod_reports",
    "notifications",
    "petty_cash",
    "petty_cash_deposits",
    "petty_cash_owner_expenses",
    "graphic_uploads",
]


def parse_sql_values(values_str: str) -> list[list]:
    """Parse MySQL/MariaDB VALUES (...),(...) tuple list into Python lists."""
    rows = []
    i = 0
    n = len(values_str)

    while i < n:
        # Find opening '(' of a row tuple
        while i < n and values_str[i] != "(":
            i += 1
        if i >= n:
            break
        i += 1  # skip '('

        row = []
        while i < n:
            # Skip whitespace
            while i < n and values_str[i] in " \t\r\n":
                i += 1
            if i >= n:
                break

            if values_str[i] == "'":
                # String literal
                i += 1
                chars = []
                while i < n:
                    ch = values_str[i]
                    if ch == "\\":
                        i += 1
                        if i < n:
                            esc = values_str[i]
                            if esc == "n":
                                chars.append("\n")
                            elif esc == "r":
                                chars.append("\r")
                            elif esc == "t":
                                chars.append("\t")
                            elif esc == "0":
                                chars.append("\0")
                            else:
                                chars.append(esc)
                    elif ch == "'":
                        # Check for doubled ''
                        if i + 1 < n and values_str[i + 1] == "'":
                            chars.append("'")
                            i += 1
                        else:
                            i += 1
                            break
                    else:
                        chars.append(ch)
                    i += 1
                row.append("".join(chars))
            else:
                # Unquoted token (number or NULL)
                start = i
                while i < n and values_str[i] not in (",", ")"):
                    i += 1
                token = values_str[start:i].strip()
                if token.upper() == "NULL":
                    row.append(None)
                elif "." in token:
                    try:
                        row.append(float(token))
                    except ValueError:
                        row.append(token)
                else:
                    try:
                        row.append(int(token))
                    except ValueError:
                        row.append(token)

            # Skip whitespace
            while i < n and values_str[i] in " \t\r\n":
                i += 1
            if i < n and values_str[i] == ",":
                i += 1
                continue
            elif i < n and values_str[i] == ")":
                i += 1
                break

        rows.append(row)

    return rows


def coerce_value(col_type, val):
    if val is None:
        return None
    type_name = type(col_type).__name__
    if type_name == "Date":
        if isinstance(val, date) and not isinstance(val, datetime):
            return val
        s = str(val).strip()
        if not s or s == "0000-00-00":
            return None
        return datetime.strptime(s[:10], "%Y-%m-%d").date()
    if type_name == "DateTime":
        if isinstance(val, datetime):
            return val
        s = str(val).strip()
        if not s or s.startswith("0000-00-00"):
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d"):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
        return None
    if type_name == "Numeric":
        s = str(val).strip()
        if s == "":
            return Decimal("0.00")
        return Decimal(s)
    if type_name == "Float":
        return float(val) if val != "" else 0.0
    if type_name in ("Integer", "SmallInteger"):
        return int(val) if val != "" else 0
    if type_name in ("String", "Text"):
        return str(val)
    return val


def extract_inserts(sql_text: str) -> dict[str, tuple[list[str], list[list]]]:
    """Extract all INSERT INTO statements grouped by table name (line-based O(N) scan)."""
    results: dict[str, tuple[list[str], list[list]]] = {}
    create_cols: dict[str, list[str]] = {}
    for cm in re.finditer(r"CREATE TABLE `(\w+)`\s*\((.*?)\)\s*ENGINE=", sql_text, re.S):
        tname = cm.group(1)
        cols = []
        for line in cm.group(2).splitlines():
            line = line.strip()
            if line.startswith("`"):
                cols.append(line.split("`")[1])
        create_cols[tname] = cols

    header_re = re.compile(r"^INSERT INTO `(\w+)`(?:\s*\(([^)]+)\))?\s+VALUES\s+(.*)$")
    lines = sql_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("INSERT INTO `"):
            buf = line
            while not buf.rstrip().endswith(";") and i + 1 < len(lines):
                i += 1
                buf += "\n" + lines[i]
            m = header_re.match(buf.rstrip().rstrip(";"))
            if m:
                tname = m.group(1)
                if tname in TABLE_MODEL_MAP:
                    col_str = m.group(2)
                    cols = [c.strip().strip("`") for c in col_str.split(",")] if col_str else create_cols.get(tname, [])
                    parsed_rows = parse_sql_values(m.group(3))
                    if tname in results:
                        results[tname][1].extend(parsed_rows)
                    else:
                        results[tname] = (cols, parsed_rows)
        i += 1
    return results


async def main():
    if not SQL_DUMP_PATH.exists():
        print(f"ERROR: SQL dump not found at {SQL_DUMP_PATH}")
        sys.exit(1)

    print(f"Reading {SQL_DUMP_PATH}...")
    try:
        sql_text = SQL_DUMP_PATH.read_text(encoding="utf-16", errors="ignore")
    except Exception:
        sql_text = SQL_DUMP_PATH.read_text(encoding="utf-8", errors="ignore")

    inserts = extract_inserts(sql_text)
    print(f"Found data for {len(inserts)} tables.")

    # Create tables fresh
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as session:
        known_employee_ids = set()

        for tname in IMPORT_ORDER:
            model = TABLE_MODEL_MAP[tname]
            if tname not in inserts:
                print(f"  [{tname}] 0 rows (no INSERTs in dump)")
                continue

            cols, rows = inserts[tname]
            mapper_cols = {c.name: c.type for c in model.__table__.columns}
            inserted = 0
            skipped = 0

            for r in rows:
                if len(r) != len(cols):
                    skipped += 1
                    continue
                kwargs = {}
                for col_name, raw_val in zip(cols, r):
                    if col_name not in mapper_cols:
                        continue
                    kwargs[col_name] = coerce_value(mapper_cols[col_name], raw_val)

                # Guard FK references for orphaned records in legacy dump
                if tname == "users":
                    known_employee_ids.add(kwargs.get("employee_id"))
                elif tname in ("attendance", "leave_requests", "eod_reports"):
                    emp_id = kwargs.get("employee_id")
                    if emp_id and emp_id not in known_employee_ids:
                        skipped += 1
                        continue
                    if tname == "leave_requests" and not kwargs.get("to_date"):
                        kwargs["to_date"] = kwargs.get("from_date")
                elif tname == "tasks":
                    emp_id = kwargs.get("assigned_to")
                    if emp_id and emp_id not in known_employee_ids:
                        kwargs["assigned_to"] = None

                session.add(model(**kwargs))
                inserted += 1

            await session.commit()
            print(f"  [{tname}] inserted={inserted}, skipped={skipped}")

        # Reset PostgreSQL sequences if using PostgreSQL
        if "postgresql" in str(engine.url):
            for tname, model in TABLE_MODEL_MAP.items():
                pk_col = list(model.__table__.primary_key.columns)[0].name
                await session.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence('{tname}', '{pk_col}'), "
                        f"COALESCE((SELECT MAX({pk_col}) FROM {tname}), 1), true);"
                    )
                )
            await session.commit()
            print("PostgreSQL sequences reset.")

    print("Migration complete!")


if __name__ == "__main__":
    asyncio.run(main())
