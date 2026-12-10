# Host ShareLoop at one public URL

The app remains Python/Flask. Its production entry point is **python serve.py** using Waitress. The local development launcher is intended for your own computer.

## What is needed

- A GitHub repository containing the contents of the ShareLoop folder at its root.
- A Python hosting account, such as Render.
- A durable disk for the SQLite database and photos.
- Optional: an SMTP provider with a verified sender address and TLS delivery for password recovery only.
- A unique random secret key, retained across restarts and deploys.
- HTTPS at the hosting ingress.

The included Render configuration uses a paid web service and disk. Review the displayed plan and storage charges before creating resources. An ephemeral filesystem can lose your database on restart or deployment.

## Render setup

1. Upload the project source to a private GitHub repository. Exclude the database, instance folder, environment files, startup log and backups. The supplied .gitignore covers these.
2. Open Render and choose **New → Blueprint**. Connect the repository containing render.yaml.
3. Review the service and persistent-disk plan. The blueprint starts with SHARELOOP_MAIL_BACKEND=disabled, so registration needs no email setup. To enable password recovery, set SHARELOOP_MAIL_BACKEND=smtp and add SMTP_HOST, SMTP_FROM, SMTP_USERNAME and SMTP_PASSWORD as hosting secrets.
4. Deploy. The blueprint installs requirements.txt and starts **python serve.py**.
5. Open the exact HTTPS address returned by Render. SHARELOOP_PUBLIC_URL defaults to Render's RENDER_EXTERNAL_URL. When using a custom domain, set SHARELOOP_PUBLIC_URL to its HTTPS origin.
6. In the service's Shell, run **python -m flask --app wsgi:app create-admin** and complete the hidden-password prompts. Sign in with this admin username and password. Re-enter the password when opening the admin panel.
7. Register a normal member at the shared address. Confirm that registration opens the account immediately without sending email. Then test both sides of a sale and loan using separate accounts.

Production rejects startup if its key or HTTPS origin is missing. Recovery email can be disabled; if SMTP is enabled, its host, sender and TLS settings must be configured. Test an actual password-reset email before relying on recovery. The app sends no registration codes.

The health check is **/health**. The app binds the hosting PORT on 0.0.0.0. The data directory is **/var/data/shareloop**, and must stay attached to the service. Start with one application instance; a local SQLite disk is not a database shared across multiple machines.

## Configuration

| Variable | Purpose |
|---|---|
| SHARELOOP_ENV=production | Enforce production requirements |
| SHARELOOP_SECRET_KEY | Random signing key of at least 32 characters, kept stable |
| SHARELOOP_PUBLIC_URL | HTTPS origin, with no path, credentials, query or fragment |
| SHARELOOP_DATA_DIR | Directory on persistent storage |
| SHARELOOP_TRUST_PROXY=1 | Trust one controlled HTTPS ingress |
| SHARELOOP_MAIL_BACKEND | disabled for no recovery email; smtp for reset-link delivery |
| SMTP_HOST / SMTP_PORT | Optional recovery-email server and port |
| SMTP_TLS | starttls, usually port 587, or ssl, usually port 465 |
| SMTP_FROM | Verified sender address |
| SMTP_USERNAME / SMTP_PASSWORD | Provider credentials |
| PORT | HTTP port supplied by the hosting service |

Generate a key locally with **python -c "import secrets; print(secrets.token_hex(32))"** and put the output directly in the hosting secrets. Do not commit it. Render's blueprint generates it for you.

The .env.example file is a reference. The app reads process environment variables, not that file. The production app never contains a built-in credential or mail password.

Proxy trust must match the actual deployment. With SHARELOOP_TRUST_PROXY=1, only the immediate ingress may connect to the app's HTTP backend, and that ingress must supply the correct final forwarded IP and HTTPS scheme. Keep the backend behind the hosting service. Leave this option off when exposing a backend directly. Forwarded Host is not trusted.

## Existing data

Stop the old app and create a backup first. Transfer marketplace.db securely into the hosting data directory before users start using the hosted service. Do not replace a live hosted database with an old local copy. Keep the original as a rollback backup. Upgrades run on startup.

A consistent hosted backup can be made in the service Shell with:

~~~bash
python -m flask --app wsgi:app backup-db --destination /var/data/shareloop/shareloop.backup.db
~~~

Use a new filename for each backup. Copy backups off the server securely and test restoration separately. Backups contain private messages, email addresses and password hashes.

## Photo upload handling

The app accepts zero to ten optional JPEG, PNG or WebP pictures, without a minimum size or application per-photo byte ceiling. It streams uploaded files from temporary storage and stores resized copies. Waitress and the hosting ingress still apply their normal technical request limits. If a very large request is rejected before it reaches Flask, inspect the host's upload settings. Do not lower MAX_FORM_MEMORY_SIZE below the multipart parser's 64 KB read chunk; the app uses 512 KB to allow ordinary photo uploads.

## Operational limits

This is a small-group application. Before broader public use, review abuse reports, storage use, mail delivery, backups and dependency updates. Add edge-level bot/DDoS controls and MFA, especially for operators, according to the deployment's risk. The app has no escrow, payment processor, legal-identity checks or loan insurance.

## Reference documentation

- Flask production deployment: https://flask.palletsprojects.com/en/stable/deploying/
- Waitress server: https://docs.pylonsproject.org/projects/waitress/en/stable/
- Render Flask hosting: https://render.com/docs/deploy-flask
- Render persistent disks: https://render.com/docs/disks
- Render default variables: https://render.com/docs/environment-variables

## Email is optional

Account registration and login no longer send verification codes. You can run the production website without any SMTP credentials using **SHARELOOP_MAIL_BACKEND=disabled**. The password-recovery page then explains that recovery email is unavailable. Admin creation and login also work without email; password reauthentication is still required for admin actions.

For inbox password recovery, choose **SHARELOOP_MAIL_BACKEND=smtp** and configure the provider fields above. Local development defaults to file-based recovery email; it can also use SMTP with the same environment setting. SMTP errors never block account creation. Only password-reset emails are supported.
