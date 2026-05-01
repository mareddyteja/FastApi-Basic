A **FastAPI** application featuring user management with JWT authentication, CSV/Excel file upload and a SQLite database

---

## Features

| Area | Details |
|---|---|
| **Auth** | JWT Bearer tokens (HS256) for regular users and admin accounts |
| **Users** | Register with password · list (JWT-protected) · get · update · delete |
| **File Upload** | CSV & Excel → validated row-by-row → persisted to SQLite |
| **Validation** | Pydantic v2 validators on all inputs; per-row error reporting on uploads |
| **Database** | SQLite via SQLAlchemy (zero-config, file-based) |
| **Docs** | Auto-generated Swagger UI (`/docs`) and ReDoc (`/redoc`) |

---

## Project Structure

```
FastApi/
├── app/
│   ├── auth.py          # JWT utilities, password hashing, security dependencies
│   ├── config.py        # App settings (pydantic-settings / .env)
│   ├── database.py      # SQLAlchemy engine, session factory, get_db dependency
│   ├── main.py          # FastAPI app factory, CORS, router registration
│   ├── models.py        # SQLAlchemy ORM models (User, UploadedRecord, AdminUser)
│   ├── schemas.py       # Pydantic request/response schemas & validators
│   └── routers/
│       ├── auth.py      # POST /api/v1/auth/login
│       ├── upload.py    # POST /api/v1/upload/  + records endpoints
│       └── users.py     # CRUD /api/v1/users/
├── run.py               # Uvicorn entry point
├── requirements.txt
└── .env                 # Environment overrides (git-ignored)
```

---

## Prerequisites

| Requirement | Version |
|---|---|
| Python | 3.9 + |
| pip | any recent |

> No Docker or external database required — SQLite is used out of the box.

---

## Setup

### 1 — Clone / open the project

```bash
cd /path/to/FastApi
```

### 2 — Create and activate a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate          # macOS / Linux
# .venv\Scripts\activate           # Windows
```

### 3 — Install dependencies

```bash
pip install -r requirements.txt
```

---

## Configuration

All settings have safe defaults and can be overridden in `.env`:

```env
# .env (optional overrides)
APP_NAME="FastAPI User & File Manager"
APP_VERSION="1.0.0"
DEBUG=true

# Database (SQLite file path)
DATABASE_URL="sqlite:///./app.db"

# Upload directory
UPLOAD_DIR="uploads"

# JWT
JWT_SECRET_KEY="change-me-in-production-use-a-long-random-string"
JWT_ALGORITHM="HS256"
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=60

# Default admin account (seeded automatically on first startup)
ADMIN_USERNAME="admin"
ADMIN_EMAIL="admin@example.com"
ADMIN_PASSWORD="admin123"
```

> ⚠️ Always change `JWT_SECRET_KEY` and `ADMIN_PASSWORD` before deploying to production.

---

## Running the App

```bash
# Make sure the virtual environment is active
source .venv/bin/activate

python run.py
```

The server starts at **http://localhost:8000** with hot-reload enabled.

| URL | Purpose |
|---|---|
| http://localhost:8000/docs | **Swagger UI** (interactive API explorer) |
| http://localhost:8000/redoc | ReDoc documentation |
| http://localhost:8000/health | Health check |


---

