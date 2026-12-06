# Google Drive setup

Documents are stored in each user's own Google Drive under a `StudyHub/`
folder (`My Documents/` for their library, `Shared/` for copies received
from other users). The StudyHub server keeps only Drive file references.

## 1. Create the Google Cloud project

1. In [Google Cloud Console](https://console.cloud.google.com/), create (or
   pick) a project.
2. Enable these APIs: **Google Drive API** and **Google Picker API**.
3. Configure the **OAuth consent screen** (External):
   - App name: `StudyHub`, support email: yours.
   - Scopes used: `openid`, `email`,
     `https://www.googleapis.com/auth/drive.file` (the app only touches
     files/folders it creates, plus files picked with the Picker).
   - While developing, add your own/test Google accounts under
     **Test users**. When you're ready for **every** user to connect their
     own Google account, click **Publish app** on the consent screen —
     until published, only listed test users (max 100) can connect. (Google
     may require scope verification to remove its "unverified app" warning;
     publishing alone lets everyone connect.)

## 2. Credentials

Create both of these under **APIs & Services → Credentials**:

- **OAuth client ID (Web application)** — your `GOOGLE_DRIVE_CLIENT_ID` /
  `GOOGLE_DRIVE_CLIENT_SECRET`. Authorized redirect URIs (add both pairs —
  the `login-callback` pair powers **Login with Google**, which signs the
  user in *and* connects their Drive in the same step):
  - `http://localhost:8000/integrations/google/callback/`
  - `http://localhost:8000/integrations/google/login-callback/`
  - `https://<your-production-domain>/integrations/google/callback/`
  - `https://<your-production-domain>/integrations/google/login-callback/`
- **API key** — your `GOOGLE_PICKER_API_KEY`. Restrict it to the Picker API
  (and Drive API if desired) and to your HTTP referrers
  (`localhost:8000/*`, your production domain).

## 3. Give the credentials to StudyHub (pick one)

**Option A — admin setup page (recommended, works on Vercel):** sign in
with a staff/admin account and open `/integrations/google/setup/`, paste
the client ID, client secret and Picker API key, and save. Values are
stored in the database (secret encrypted). No restart needed.

**Option B — environment variables:**

```ini
GOOGLE_DRIVE_CLIENT_ID=...
GOOGLE_DRIVE_CLIENT_SECRET=...
GOOGLE_PICKER_API_KEY=...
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

## Behavior notes

- **Login with Google** (login/register pages) signs the user in — creating
  their StudyHub account on first use — and connects that Google account's
  Drive at the same time (refresh token stored, `StudyHub/` folders
  created). Password accounts can connect Drive later from their profile.
- **Uploads** go browser → Google Drive directly (resumable upload sessions
  created by the server), so the old 4 MB server limit no longer applies —
  the user's Drive quota is the limit.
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
