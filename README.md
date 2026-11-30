# Nerditia HRMS — Backend API

FastAPI backend service powering the **Nerditia HRMS** attendance, operations, payroll, leave management, and push notification systems.

## Tech Stack
- **Framework:** FastAPI 0.165
- **ORM / DB:** SQLAlchemy 2.0 (Async) + SQLite (`nerditia_attendance.db`)
- **Authentication:** JWT (HMAC-SHA256) + Argon2 / PBKDF2 Password Hashing
- **Push Notifications:** Expo Push API integration for mobile background notifications
- **Geofencing:** Dynamic Haversine distance validation against configured office coordinates

## Features
- **Office & Attendance Settings:** Configurable shift hours, grace period, productive time, break unlock time, and GPS punch radius.
- **Departments & Designations:** Full hierarchical structure with dynamic filtering.
- **Strict Role-Based Access Control (RBAC):** Admin, HR, and Employee roles.
- **Attendance & Break Engine:** Real-time clock-in/out, Lunch (30m), Power Breaks (15m), and Overtime calculation.
- **Leave Management:** Balance tracking, employee requests, and HR approval workflow.
- **Tasks & EOD Reports:** Task delegation, status tracking, and daily activity submission.
- **Petty Cash:** Expense claims with receipts and approval tracking.

## Getting Started

1. **Activate Python Environment & Install Dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

2. **Run Server:**
   ```bash
   uvicorn app.main:app --host 127.0.0.1 --port 8080 --reload
   ```

3. **API Documentation:**
   - Swagger UI: `http://127.0.0.1:8080/docs`
   - ReDoc: `http://127.0.0.1:8080/redoc`
