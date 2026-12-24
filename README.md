# ZoikoStream

Monorepo for **ZoikoStream**, an enterprise live streaming platform for secure webinars, virtual events, corporate town halls, conferences and live broadcasts. Contains the web application and the API.

Organizations schedule events, manage who can attend, broadcast from a browser-based studio and review the results. Viewers register, watch and take part from any modern browser.

## Project Structure

```
ZoikoStream/
├── client/              # Web application (React + Vite)
├── server/              # API (FastAPI + SQLAlchemy + PostgreSQL)
│   └── app/
│       ├── routers/         # HTTP and WebSocket endpoints
│       ├── services/        # Business logic (broadcast, billing, email, storage)
│       ├── crud/            # Database queries
│       ├── models/          # Database tables
│       ├── guide/           # Public website assistant
│       └── operator_guide/  # Assistant for signed-in console users
├── docs/                # Architecture notes and runbooks
├── Dockerfile           # One image: the API also serves the built web app
├── .env.example         # Every setting, with explanations
└── SETUP_GUIDE.md       # Stripe, LiveKit, Redis, custom domains and deployment
```

## What It Does

| Area | Features |
|---|---|
| **Live studio** | Camera and microphone, screen sharing, backstage for speakers, go-live countdown, pause and resume, recording, emergency stop |
| **Audience** | Registration and access links, live chat, Q&A, polls, reactions, announcements, replay |
| **Organization console** | Events and readiness checks, audience, analytics, team roles, branding, custom domains, API keys and webhooks |
| **Commercial** | Quotes, orders, invoices, capacity, subscriptions and Stripe payments |
| **Platform admin** | Organizations, users, live operations, billing, audit log, support, trust and safety |
| **Guide** | An assistant for website visitors and a separate one for console users |

### User roles

| Role | Can do |
|---|---|
| `super_admin` | Run the whole platform |
| `org_admin` | Manage one organization, its events and its team |
| `billing_admin` | Handle an organization's commercial decisions |
| `host` | Run assigned events from the studio and moderate them |
| `speaker` | Join assigned events through backstage |
| `viewer` | Watch and take part |

## Technology

| Layer | Used |
|---|---|
| **Web app** | React 19, Vite 8, Tailwind CSS 4, React Router 7, Recharts |
| **API** | Python 3.12, FastAPI, SQLAlchemy, WebSockets |
| **Database** | PostgreSQL |
| **Live video** | LiveKit |
| **Realtime across processes** | Redis |
| **Recordings** | Google Cloud Storage |
| **Email and payments** | Resend, Stripe |

## Local Development

You need Python 3.12, Node.js 22 and PostgreSQL. Commands are for Windows PowerShell; the macOS and Linux differences are noted below.

### 1. Get the code and settings

```powershell
git clone https://github.com/zoikotime/ZoikoStream.git
cd ZoikoStream
Copy-Item .env.example .env
```

If you don't have PostgreSQL, start one with Docker:

```powershell
docker run -d --name zoikostream-db -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=zoiko_stream -p 5432:5432 pgvector/pgvector:pg16
```

Then set these in `.env`:

```env
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/zoiko_stream
SECRET_KEY=<a long random value>
SUPER_ADMIN_EMAIL=<your email>
```

### 2. Start the API

```powershell
cd server
python -m venv venv
.\venv\Scripts\python -m pip install -r ..\requirements.txt
.\venv\Scripts\python seed.py     # creates the tables, plans and super admin
.\run-dev.ps1                     # http://localhost:8001
```

`seed.py` prints the super admin password once, so save it.

On macOS or Linux, use `venv/bin/python` and start the API with:

```bash
venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8001 --reload
```

### 3. Start the web app

In a second terminal, from the project root:

```powershell
cd client
npm ci
npm run dev                       # http://localhost:5173
```

### Local addresses

| Address | What it is |
|---|---|
| http://localhost:5173 | Web app |
| http://localhost:8001/docs | API reference (Swagger) |
| http://localhost:8001/redoc | API reference (ReDoc) |
| http://localhost:8001/health | Health check |

## Configuration

All settings live in one `.env` file in the project root. [.env.example](.env.example) explains each one. Never commit `.env`.

Only `DATABASE_URL` and `SECRET_KEY` are needed to start. The rest switch on features:

| Settings | Needed for |
|---|---|
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | Live video |
| `REDIS_URL` | Running more than one API process |
| `GCS_BUCKET`, `GCS_CREDENTIALS_PATH` | Storing recordings |
| `RESEND_API_KEY`, `MAIL_FROM` | Sending email |
| `STRIPE_SECRET_KEY`, `STRIPE_PUBLISHABLE_KEY`, `STRIPE_WEBHOOK_SECRET` | Payments (use test keys locally) |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` | Google sign-in |
| `GUIDE_ENABLED`, `GUIDE_DATABASE_URL` | The public website assistant |

Anything starting with `VITE_` is visible in the browser, so never put a secret there.

## API

Endpoints are under `/api` and grouped by area:

| Path | Purpose |
|---|---|
| `/api/auth` | Sign-up, sign-in, sessions and password recovery |
| `/api/events` | Events, registration and access |
| `/api/live` | Live event connection (WebSocket) and media |
| `/api/organization` | Organization console |
| `/api/commercial` | Quotes, orders, invoices, subscriptions and payment webhooks |
| `/api/admin` | Platform administration |
| `/api/privacy`, `/api/trust`, `/api/status` | Privacy requests, trust center and service status |
| `/api/operator-guide` | Assistant for console users |

## Run with Docker

The [Dockerfile](Dockerfile) builds the web app and the API into one image, so everything runs from one address.

```powershell
docker build -t zoikostream .
docker run --env-file .env -p 8080:8080 zoikostream
```

Open http://localhost:8080. If PostgreSQL runs on your own machine, use `host.docker.internal` instead of `localhost` in `DATABASE_URL`.

## Tests

**Web app**, from `client/`:

```powershell
npm run lint
npm test
npm run build
```

**API**, from `server/`. The tests write real rows, so they refuse to run without a separate test database. Create it once:

```powershell
docker exec zoikostream-db createdb -U postgres zoiko_stream_test
$env:DATABASE_URL = "postgresql://postgres:postgres@localhost:5432/zoiko_stream_test"
.\venv\Scripts\python create_tables.py
Remove-Item Env:DATABASE_URL      # back to the database in .env
```

Then run the test files you need:

```powershell
.\venv\Scripts\python -m pip install pytest
$env:TEST_DATABASE_URL = "postgresql://postgres:postgres@localhost:5432/zoiko_stream_test"
.\venv\Scripts\python -m pytest test_events.py test_golive_lifecycle.py
```

The two Guide assistants have their own suites in `server/guide_tests` and `server/operator_guide_tests`. Each needs its own test database (`GUIDE_TEST_DATABASE_URL` and `OPGUIDE_TEST_DATABASE_URL`).

## Deployment

| When | What runs |
|---|---|
| Push to any branch except `main` | Web app build check |
| Pull request | Web app build check; changes to the assistants also run their tests |
| Merge to `main` | **Deploys to production:** updates the database tables, then the server |

Merging to `main` doesn't run the test suites, so run them first.

## Documentation

| Document | Covers |
|---|---|
| [SETUP_GUIDE.md](SETUP_GUIDE.md) | Stripe, LiveKit, Redis, custom domains, scheduled jobs |
| [docs/google-sign-in.md](docs/google-sign-in.md) | Google sign-in |
| [docs/billing-maintenance-runbook.md](docs/billing-maintenance-runbook.md) | Scheduled billing jobs |
| [docs/production-migration-package.md](docs/production-migration-package.md) | Billing rollout to production |
| [docs/architecture-audit.md](docs/architecture-audit.md) | Architecture review from July 2026 |

## License

Copyright © ZoikoStream. All rights reserved.
