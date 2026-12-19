# AGENTS.md

Guidance for coding agents working in the StudyHub repository. This file is a
README for agents: use it for project context, commands, conventions, and
safety constraints that are easy to miss when browsing the code.

## Project overview

StudyHub is a Django 6 + Django REST Framework web application for students to
organize study subjects, topics, and documents.

Core capabilities:

- User accounts, profiles, avatars, login/registration, and optional Google
  sign-in.
- Dashboard with subjects, topics, and documents.
- Custom drag-and-drop ordering for subject cards, cross-topic document moves
  (within the same subject), and document order within a topic.
- Document viewer, combined subject/topic viewer, uploads, URL imports, and
  Google Drive import/picker integration.
- Per-user Google Drive storage for documents under
  `StudyHub/My Documents` and `StudyHub/Shared`; the server keeps references,
  not the document bytes.
- Sharing subjects, topics, and documents with other users, including password
  protection, collections, revoking, and saving shared copies.
- Global search, shared-document search, and AI question answering powered by
  Gemini when configured.
- Vercel deployment using Postgres (Neon or another `DATABASE_URL` provider)
  and `DatabaseStorage` for media/legacy blobs because Vercel's filesystem is
  read-only.

Primary stack:

- Python 3.12+, Django 6.0.1, Django REST Framework 3.17.1.
- SQLite locally; Postgres through `DATABASE_URL` / `POSTGRES_URL` in
  deployment.
- Vanilla JavaScript and CSS: no bundler and no Node build step.
- Google Drive API / OAuth / Picker and Google Gemini API via `requests`.
- Django templates in the top-level `templates/` directory.
- Static assets in `static/`, served from `/static/`.

## Repository map

- `manage.py`, `studyhub/` — Django entry point, settings, ASGI/WSGI, and root
  URL configuration (`studyhub/urls.py`).
- `accounts/` — `Profile`, account views, authentication pages, profile
  settings, avatar upload, health endpoint, and account/UI tests.
- `materials/` — the core domain app:
  - `models.py` — `Subject`, `Topic`, `Material`, `SharedAccess`,
    `GoogleDriveAppConfig`, `CloudAccount`, `DriveUploadSession`,
    `MaterialTextIndex`, `StoredBlob`.
  - `views.py` — page views, Google Drive/OAuth/upload/import flows, sharing,
    viewers, search, AI endpoints, and the DRF ViewSets.
  - `serializers.py` — API serializers for subjects, topics, and materials.
  - `google_drive.py`, `converter.py`, `material_files.py`, `transfers.py`,
    `url_import.py`, `ai.py`, `storage.py` — external integrations, conversion,
    import, transfer, and storage helpers.
  - `tests.py` — large regression suite covering sharing, ordering, uploads,
    Drive mocks, AI, search, dashboard behavior, and more.
- `templates/` — Django templates (`dashboard.html`, `viewer.html`, sharing,
  registration, profile, Google setup).
- `static/js/` — dashboard, viewer, sharing, theme, scroll-memory, command
  palette, profile, and cloud-transfer frontend scripts.
- `static/css/` — `style.css`, `ui-refresh.css`, `polish.css`,
  `responsive.css`.
- `docs/google-drive-setup.md` — detailed Google Cloud/OAuth/Picker setup and
  troubleshooting.
- `materials/migrations/` — database migrations; keep them consistent with
  model changes.

## Setup and development commands

Examples below use the Windows virtual environment path used in this
workspace. On macOS/Linux, replace `.venv\Scripts\python.exe` with
`.venv/bin/python`.

### First-time setup

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe manage.py migrate
```

### Run locally

```powershell
.venv\Scripts\python.exe manage.py runserver
```

Open `http://localhost:8000` exactly (not `127.0.0.1`) when working with Google
OAuth/Picker, because the redirect URIs/origins must match.

### Configuration

Settings are environment-driven through `.env` (loaded by `python-dotenv` in
`studyhub/settings.py`). Never commit `.env`.

Relevant variables:

- Django: `DJANGO_SECRET_KEY`, `DEBUG`, `CSRF_TRUSTED_ORIGIN`.
- Database: `DATABASE_URL`, `POSTGRES_URL`, `DATABASE_URL_UNPOOLED`,
  `POSTGRES_URL_NON_POOLING`.
- Google Drive/OAuth/Picker: `GOOGLE_DRIVE_CLIENT_ID`,
  `GOOGLE_DRIVE_CLIENT_SECRET`, `GOOGLE_PICKER_API_KEY`,
  `GOOGLE_PICKER_APP_ID`, `GOOGLE_TOKEN_ENCRYPTION_KEY`.
- Gemini AI: `GEMINI_API_KEY`, `GEMINI_MODEL`.
- `VERCEL` / `VERCEL_ENV` enable deployment-specific behavior.

Google Drive credentials can also be saved by a staff user at
`/integrations/google/setup/`. Database values take precedence over environment
variables. See `docs/google-drive-setup.md` before changing OAuth/Picker flow.

### Database and migrations

```powershell
.venv\Scripts\python.exe manage.py makemigrations
.venv\Scripts\python.exe manage.py migrate
.venv\Scripts\python.exe manage.py showmigrations materials
```

After changing models, create and apply a migration. Do not rewrite migrations
that have already been applied in shared/deployed environments. New subject,
topic, and material records should append to their parent's custom order rather
than silently reordering existing records.

## Testing and verification

Run the full project tests:

```powershell
.venv\Scripts\python.exe manage.py test accounts.tests materials.tests
```

Run focused suites while iterating:

```powershell
.venv\Scripts\python.exe manage.py test accounts.tests.NavbarUiTests
.venv\Scripts\python.exe manage.py test materials.tests.MaterialMoveTests materials.tests.SubjectReorderTests materials.tests.MaterialReorderTests materials.tests.DashboardNoReloadGlitchTests
```

Other useful checks:

```powershell
.venv\Scripts\python.exe manage.py check
node --check static/js/dashboard.js
git diff --check
```

Testing rules:

- Add or update tests for every behavior change. Backend behavior belongs in
  `materials/tests.py`; account/auth/template/UI regressions belong in
  `accounts/tests.py`.
- Mock Google Drive, Google OAuth, Gemini, and other external network calls in
  tests. Tests must not require real credentials or make external requests.
- Use Django `TestCase` and isolated temp media directories (follow the patterns
  already in `materials/tests.py`); do not touch the user's real `db.sqlite3` or
  production data.
- Run the relevant Django tests and `node --check` after changing frontend JS.
- `materials.tests` includes Google integration tests that import
  `cryptography`; if those fail with an import error, install the dependencies
  from `requirements.txt` into the active virtual environment.
- If you perform browser QA against the dev server, use clearly named temporary
  data and clean it up afterward (delete QA subjects/documents and restore any
  reordered real records). Do not commit QA artifacts.

## API and backend conventions

- DRF endpoints are registered under `/api/` in `studyhub/urls.py`:
  - `/api/subjects/`, `/api/topics/`, `/api/materials/`.
  - Common actions: `POST /api/subjects/reorder/`,
    `POST /api/materials/reorder/`.
  - Cross-topic document move: `PATCH /api/materials/<id>/` with JSON
    `{"topic": <destination_topic_id>}`.
- APIs require session authentication and CSRF protection. Keep ownership
  checks strict:
  - Users may only read/mutate their own subjects, topics, and materials unless
    an unlocked share explicitly grants read access.
  - Documents may only move between topics in the same subject.
  - Reorder payloads must contain each owned item exactly once; reject foreign
    IDs, duplicates, and malformed payloads with clean 4xx responses.
- Preserve custom ordering semantics:
  - `Subject.order`, `Topic.order`, and `Material.order` are persisted.
  - New records and moved documents append to the destination.
  - Reordering updates orders atomically in a transaction.
- Keep Google Drive changes synchronized and safe:
  - When moving/deleting cloud materials, update or clean up the relevant Drive
    files and roll back/avoid database changes if Drive fails.
  - Do not expose Drive tokens or secrets in responses, templates, logs, or
    error messages.
- Hosted document reads and downloads go through authenticated/protected views
  (`material_stream`, `protected_media`); do not add public shortcuts for them.
- Preserve URL import protections (scheme/SSRF/size/content-type checks) and
  upload size limits in settings.

## Frontend conventions

- There is no frontend build pipeline. Edit `static/js/*.js` and
  `static/css/*.css` directly; do not introduce a bundler or framework without
  an explicit request.
- Dashboard code uses progressive DOM updates and optimistic UI:
  - Persist changes through the API helper (`api()` in `dashboard.js`) with
    CSRF headers from `opts_headers()`.
  - Update the DOM/state optimistically, then roll back and show a toast on
    failure.
  - Avoid reloading the entire dashboard/topics list after a small mutation
    unless necessary; preserve scroll position and in-progress uploads.
- Drag-and-drop details matter:
  - Keep row `dataset` metadata (`materialId`, `topicId`, `subjectId`) current
    after moves so an item can be dragged repeatedly without a page reload.
  - Determine drag ordering relative to item indexes, not pointer midpoints, so
    dragging works in every direction (up/down/left/right) and gaps work.
  - Clear drop-target/indicator classes on drag end, drag leave, and drop.
- Escape untrusted text before inserting it into `innerHTML` (use `esc()` in
  `dashboard.js` or DOM text APIs). Avoid inline event handlers.
- Static cache busting is manual and tested:
  - When editing a CSS/JS asset, bump the `?v=N` query string in the template(s)
    that load it (`templates/base.html`, `templates/dashboard.html`, etc.).
  - Update matching version assertions in `accounts/tests.py` (and any other
    tests asserting the old version).
  - If the change is covered by existing JS/CSS regression assertions, add
    assertions for the new snippets/classes to `accounts/tests.py`.
- Styling should fit the existing design system in `ui-refresh.css` / related
  CSS files; prefer existing classes and variables over new frameworks.

## Code style and documentation

- Use 4-space indentation in Python and double quotes to match the surrounding
  code; keep functions focused and preserve existing naming/structure.
- Add concise comments where behavior is non-obvious (external API constraints,
  race/rollback handling, security checks), but do not narrate obvious code.
- Keep templates semantic and accessible: preserve labels, `aria-*` attributes,
  keyboard focus behavior, and existing form/CSRF markup.
- Update `docs/google-drive-setup.md` or other docs when setup, OAuth scopes,
  environment variables, or user-visible deployment behavior changes.
- Do not add dependencies unless needed; update both `requirements.txt` and
  `pyproject.toml` when adding a runtime dependency.

## Security and secret handling

- Never commit `.env`, `db.sqlite3`, `media/`, `staticfiles/`, generated
  `tmp*`/`pip-*` directories, or credentials/secrets.
- Secrets include Google OAuth client secret, Picker API key, Gemini API key,
  `GOOGLE_TOKEN_ENCRYPTION_KEY`, `DJANGO_SECRET_KEY`, database URLs, and user
  OAuth refresh/access tokens. Keep `GOOGLE_TOKEN_ENCRYPTION_KEY` set so stored
  tokens remain encrypted.
- Do not weaken authentication, CSRF, ownership filtering, share-password checks,
  or protected media/stream access for convenience.
- Preserve `SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"`; the
  Google Picker depends on the origin-only Referer header.
- On Vercel, never assume local filesystem writes work: use Postgres-backed
  storage and `DATABASE_URL`/`POSTGRES_URL`; SQLite is local-development only.

## Deployment notes

- `pyproject.toml` defines the Vercel build step: `collectstatic --noinput`
  followed by migrations, using the unpooled/direct database URL when present.
- Production requires a Postgres database URL; settings fail fast on Vercel
  without one.
- Configure the required environment variables in Vercel. Database-stored
  Google config saved through `/integrations/google/setup/` overrides env vars.
- Do not commit deployment artifacts or generated static/media directories.

## Before finishing a task

- Run `manage.py check`, the relevant Django tests, `node --check` on modified
  JS, and `git diff --check`.
- Confirm migrations are included for model changes and applied successfully
  where appropriate.
- Confirm static asset versions and related test assertions were updated when
  CSS/JS changed.
- Remove QA test data and temporary debug code; do not leave uncommitted
  scratch files behind.
