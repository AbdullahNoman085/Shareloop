# ShareLoop

ShareLoop is a Python and Flask application for buying, selling, lending and borrowing goods. Accounts, listings, photos and messages are saved in a SQLite database shared by everyone using the same hosted website.

## Publish one shared website

[Set up ShareLoop on Render](https://render.com/deploy?repo=https://github.com/AbdullahNoman085/Shareloop)

The deployment configuration uses one paid web service and a 1 GB persistent disk. Review the service and disk charges in your Render account before approving deployment. The configuration starts the production server with `python serve.py` and stores the database in `/var/data/shareloop`.

1. Open the setup link and connect this repository in Render.
2. Review the configuration and charges, then approve deployment when ready.
3. Wait until the service is live. Copy the HTTPS URL shown on its dashboard and share that exact link with your users.
4. Open the link in two separate browsers. Create two accounts, publish an item with one and check that the other sees it.
5. Create the administrator through the service shell using `python -m flask --app wsgi:app create-admin`.

The setup link opens a deployment form. The live website address is assigned after successful deployment. GitHub stores the source code. The web service runs Python and serves the shared website.

A single application instance uses the attached disk. Accounts and posts persist across service restarts and deployments. Database backups are still necessary. Existing accounts stored on a laptop or in a Codespace require a deliberate backup and transfer before the hosted site opens to users. See [the hosting guide](docs/HOSTING.md).

Automatic redeployment is disabled. After reviewing and merging code changes, use Render's manual deploy action to release the updated main branch. Registration works immediately. Password-recovery email is disabled until an SMTP service is configured.

## Run on Windows

Download the repository ZIP, extract it, and double-click `start_windows.bat`. Python 3.11 or later is required. Keep the terminal open while using the app.

## Test the application

After installing `requirements.txt`, run `python -m unittest discover -s tests -v`.

The project was developed with AI assistance. Group members should review, understand and test their contributions.
