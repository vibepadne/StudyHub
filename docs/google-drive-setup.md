# Google Drive setup

Documents are stored in each user's own Google Drive under a `StudyHub/`
folder (`My Documents/` for their library, `Shared/` for copies received
from other users). The StudyHub server keeps only Drive file references.

> Google moved the OAuth consent-screen settings into the **Google Auth
> Platform** (Branding, Audience, Data Access, Clients, Verification
> Center), and the Picker now requires the Cloud **project number** as its
> App ID and `https://docs.google.com/*` in the API-key website
> restrictions. The steps below match the current console.

## 1. Create the Google Cloud project

1. In [Google Cloud Console](https://console.cloud.google.com/), create (or
   pick) a project.
2. Go to **APIs & Services → Library** and enable:
   - **Google Drive API**
   - **Google Picker API**
3. Note the **project number** from **IAM & Admin → Settings**. This is the
   Picker **App ID** (`GOOGLE_PICKER_APP_ID` / the "Picker App ID" field on
   the setup page) — not the OAuth client ID. The OAuth client and App ID
   must come from the same Cloud project.

## 2. Configure the Google Auth Platform

Open **Google Auth Platform** (in Google Cloud Console; a fresh project
shows **Get started** first). The old "OAuth consent screen" page is now
split into:

- **Branding** — set:
  - App name: `StudyHub`, user support email, developer contact email.
  - **Authorized domains**: add your production domain (for example
    `example.com`) *before* adding redirect URIs or JavaScript origins.
  - For an External app in production that needs verification, also add
    homepage, privacy policy and terms of service URLs.
- **Audience** — set the user type and publishing status:
  - Choose **External** (available to any Google Account). Do **not** choose
    **Personal** (only the single Google Account that created the project
    can connect, and it cannot be switched to External later). **Internal**
    is only for accounts in your Google Workspace organization.
  - While developing, keep publishing status **Testing** and add your
    test Google accounts under **Test users** (up to 100). Important:
    while the app is in Testing, each user's authorization — including the
    Drive refresh token — **expires after 7 days**, so users must reconnect.
  - When ready for all users, click **Publish app** on the **Audience**
    page to move to **In production**. Google may still show an "unverified
    app" warning and apply a 100-new-user cap for sensitive/restricted
    scopes until verification is completed in the **Verification Center**;
    publishing alone lets users outside the test list connect.
- **Data Access** — click **ADD OR REMOVE SCOPES** and include:
  - `openid`
  - `email`
  - `profile`
  - `https://www.googleapis.com/auth/drive.file`

  Only scopes for enabled APIs are listed; use **Manually add scopes** if
  needed (enable the Drive API first). `drive.file` lets the app touch only
  files/folders it creates plus files picked with the Picker, and keeps the
  permission/verification burden much lower than full Drive access.

## 3. Create credentials

### OAuth client ID (Web application)

Go to **Google Auth Platform → Clients → Create client**, choose
**Web application**, and add:

- **Authorized redirect URIs** (exact scheme, host and port; no wildcards;
  changes can take 5 minutes to a few hours to take effect):
  - `http://localhost:8000/integrations/google/callback/`
  - `https://<your-production-domain>/integrations/google/callback/`
- **Authorized JavaScript origins** (safe to include; some Google web
  clients still check this origin):
  - `http://localhost:8000`
  - `https://<your-production-domain>`

The same Web application client is used for both **Connect Google Drive**
and **Sign in with Google**. JavaScript origins must be HTTPS except for
localhost, and cannot contain a path, query or wildcard.

**Copy the client secret immediately when creating the client.** Google now
shows the full secret only once at creation; afterwards only the last four
characters are visible. If it is lost, open the client and use **Add
Secret** to create a new secret, update StudyHub, then disable/delete the old
one. Never commit the secret to git. Unused OAuth clients can also be deleted
automatically after six months of inactivity.

### Picker API key and App ID

1. Go to **APIs & Services → Credentials → Create credentials → API key**.
   This is `GOOGLE_PICKER_API_KEY`.
2. Restrict the key:
   - **Application restrictions → Websites**: add your app origin(s)
     (`http://localhost:8000/*`, `https://<your-production-domain>/*`)
     **and** `https://docs.google.com/*`. The Picker renders in an iframe on
     `docs.google.com`; without that entry it fails with
     `API developer key is invalid`.
   - **API restrictions**: select **Google Picker API** (and **Google Drive
     API** if you restrict the key to the APIs your project uses).
3. Copy the **project number** from **IAM & Admin → Settings** as the
   Picker **App ID** (`GOOGLE_PICKER_APP_ID`). Google requires
   `PickerBuilder.setAppId(projectNumber)` for the `drive.file` scope;
   StudyHub passes this value automatically.

## 4. Give the credentials to StudyHub (pick one)

**Option A — admin setup page (recommended, works on Vercel):** sign in
with a staff/admin account and open `/integrations/google/setup/`, paste
the client ID, client secret, Picker API key and Picker App ID (project
number), and save. Values are stored in the database (secret encrypted). No
restart needed.

**Option B — environment variables:**

```ini
GOOGLE_DRIVE_CLIENT_ID=...
GOOGLE_DRIVE_CLIENT_SECRET=...
GOOGLE_PICKER_API_KEY=...
GOOGLE_PICKER_APP_ID=...
# Optional: encrypts stored OAuth refresh tokens (any secret works; it is
# stretched into a Fernet key). Generate one with:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
GOOGLE_TOKEN_ENCRYPTION_KEY=...
```

Restart the server/redeploy after changing env vars. DB values from
Option A take precedence over env vars. Either way, **every user then
connects their own Google account** from **Profile → Google Drive** (one
app OAuth client, one `CloudAccount` + `StudyHub/` folder tree per user);
the folders are created automatically on connect.

## 5. Run and connect

```powershell
python manage.py runserver
```

Open **exactly** `http://localhost:8000` (not `127.0.0.1`, unless you
registered both redirect URIs/origins), then either:

- click **Continue with Google** on login/register, or
- log in and go to **Profile → Google Drive → Connect**.

On Vercel, SQLite is read-only — connect a Postgres database
(`DATABASE_URL` / `POSTGRES_URL`) and run migrations before connecting
Drive. Existing local documents can be moved with **Profile → Google Drive
→ "Move my documents to Google Drive"**; each file is verified in Drive
before its server copy is deleted.

Troubleshooting:

- `redirect_uri_mismatch` — the callback URI does not exactly match the
  browser origin (scheme/host/port); fix it on the Clients page and wait a
  few minutes.
- `access_denied` — the account is not a test user while Testing, the app
  is not published, or a Workspace admin blocks third-party apps.
- Reconnect prompts after ~7 days — expected for test users in Testing
  mode; publish the app to stop token expiry.
- `API developer key is invalid` — check all of the following:
  - The API key's **Application restrictions → Websites** list contains both
    your app origin (`https://<your-production-domain>/*`) **and**
    `https://docs.google.com/*`. The Picker runs in a `docs.google.com`
    iframe and validates the key against the embedding page's `Referer`.
  - The **Google Picker API** is enabled in Google Cloud and selected under
    the key's **API restrictions** (or set API restrictions to "Don't restrict
    key" while testing).
  - `GOOGLE_PICKER_API_KEY` is the actual API key (starts with `AIza...`),
    not the OAuth client ID or secret; `GOOGLE_PICKER_APP_ID` is the Cloud
    **project number** (digits only), and the API key, App ID and OAuth client
    all belong to the same Cloud project.
  - Wait ~5 minutes after editing key restrictions; Google caches them.
  - The deployment's response header must be
    `Referrer-Policy: strict-origin-when-cross-origin` (StudyHub sets
    `SECURE_REFERRER_POLICY` this way; Django's default `same-origin` strips
    the referrer to `docs.google.com` and causes this error even with a
    correctly restricted key). Check with `curl -I` on the dashboard URL.
  - On browsers that block third-party cookies by default, allow cookies for
    `docs.google.com` / this site if the Picker stays blank or still rejects
    the key.
- `invalid_client` / deleted client — check the client ID/secret, or create
  a new client (unused clients are removed after six months).

## Behavior notes

- **Login with Google** (login/register pages) signs the user in — creating
  their StudyHub account on first use — and connects that Google account's
  Drive at the same time (refresh token stored, `StudyHub/` folders
  created). Password accounts can connect Drive later from their profile.
- **Uploads** small files go straight to Google Drive through the server's
  upload relay; larger files are sliced into chunks that StudyHub relays to a
  Google resumable upload session created by the server (never stored on the
  app server). The old 4 MB server limit no longer applies - the user's Drive
  quota is the limit.
- **Importing from Google Drive** copies the picked files into the topic's
  `My Documents/<subject>/<topic>/` folder. The Picker uses a short-lived
  `drive.file` token minted by StudyHub from the already-connected Drive
  account (no second browser Google sign-in prompt). Google Docs, Sheets,
  Slides and Drawings are exported to PDF during import so they can be
  previewed in StudyHub; other Google Workspace types (Forms, Sites) must be
  exported in Drive first.
- **Presentation previews** for uploaded `.ppt`, `.pptx` and `.odp` files
  are converted to PDF through the owner's Google Drive (Google Slides
  conversion and PDF export), so previews work on Linux/Vercel without
  Microsoft PowerPoint. The temporary Google Slides conversion is deleted
  right away; only the original file and its converted PDF remain in the
  owner's topic folder. Existing uploaded presentations convert lazily the
  first time their owner opens the viewer.
- **Sharing a cloud document** copies it into the receiver's
  `StudyHub/Shared/<sender>/<collection>/` folder. Password-protected
  shares copy nothing until the receiver enters the password; unprotected
  shares transfer immediately.
- **Save to My Documents** moves that copy to
  `My Documents/<subject>/<topic>/` in the receiver's Drive.
- **Existing documents** stored on the server before this feature can be
  moved over with **Profile → Google Drive → "Move my documents to Google
  Drive"**; each file is verified in Drive before its server copy is
  deleted.
