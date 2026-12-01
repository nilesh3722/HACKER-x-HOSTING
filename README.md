# ZX JIHAD HOSTING — GitHub + Railway

Flask hosting control panel prepared for deployment on Railway. User uploads, server files, logs, backups and JSON state are stored under `DATA_DIR` (use a Railway Volume mounted at `/data`).

## 1. Push to GitHub

1. Create a new **private** GitHub repository.
2. Upload/push this project folder. Do not upload `.env`, `data/`, `servers/`, database files, bot tokens or backups.
3. Keep `.env.example` as the configuration reference.

## 2. Deploy on Railway

1. Create a Railway project and choose **Deploy from GitHub repo**.
2. Select this repository. Railway detects `railway.json` and installs `requirements.txt`.
3. In the service, open **Variables** and set:
   - `ADMIN_USERNAME` — default `hacker`
   - `NORMAL_PASSWORD` — a strong private login password
   - `SECRET_KEY` — a separate random secret (at least 32 random characters)
   - `DATA_DIR=/data`
   - `COOKIE_SECURE=true`
4. Add a Railway **Volume** to this service and set its mount path to `/data`.
5. Generate a public domain in **Settings → Networking**.
6. Redeploy. Open the domain and sign in using `ADMIN_USERNAME` and `NORMAL_PASSWORD`.

Generate secrets locally with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Run it twice: one value for `NORMAL_PASSWORD`, another for `SECRET_KEY`.

## 3. Local test

```bash
python -m venv .venv
# Linux/macOS
. .venv/bin/activate
# Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env and set strong values
python -m pip install python-dotenv
python -c "from dotenv import load_dotenv; load_dotenv()"
python app.py
```

For local `.env` loading, install `python-dotenv` and add `from dotenv import load_dotenv; load_dotenv()` at the top of `app.py`, or export the variables in your shell before starting.

## Important Railway limitations

- The panel itself is a web service. Railway's public domain exposes that web service, not arbitrary ports opened by child processes.
- Python/Node bots and background workers can run as child processes while this single service remains alive, but they are not guaranteed to survive redeploys and should not be treated as independent production services.
- A website/API uploaded into this panel will not automatically get its own public URL. Deploy each public web app as a separate Railway service and configure its port/domain there.
- Use one Railway replica/one Gunicorn worker for this panel because it manages local child processes and local JSON state. The attached Volume preserves files across deploys; it does not make multiple replicas safe.
- Dependencies uploaded with an individual bot are installed at runtime by the panel. Keep those dependency lists trusted; do not run untrusted uploads.

## Security

- Never commit `.env`, bot tokens, private keys, databases, logs or customer backups.
- Change any credential that has ever been included in a ZIP or Git commit. Removing a token from the latest files does not invalidate it.
- This panel can execute uploaded code and shell commands. Give access only to trusted administrators and keep the GitHub repository private.
