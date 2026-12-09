"""Set up the project, open its local URL and record any startup error."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import logging
import os
import subprocess
import sys
import threading
import time
import venv
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

PROJECT = Path(__file__).resolve().parent
LOG_PATH = PROJECT / "startup.log"
MINIMUM_PYTHON = (3, 11)


def environment_python():
    """Create or reuse the Python environment inside this project."""
    environment = PROJECT / ".venv"
    executable = environment / (
        "Scripts/python.exe" if os.name == "nt" else "bin/python"
    )
    check = "import sys; raise SystemExit(sys.version_info < (3, 11))"
    if executable.exists():
        try:
            result = subprocess.run(
                [str(executable), "-c", check], capture_output=True, check=False
            )
        except OSError:
            logging.warning("The existing environment could not start")
        else:
            if result.returncode == 0:
                return executable

    # Preserve an incomplete or moved environment before creating a working one.
    if environment.exists():
        backup = environment.with_name(
            ".venv-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        )
        environment.rename(backup)
        logging.info("Previous Python environment saved as %s", backup.name)

    print("Creating the project Python environment...", flush=True)
    venv.EnvBuilder(with_pip=True).create(environment)
    return executable


def install_dependencies(executable):
    """Install missing dependencies with the same Python used to run the app."""
    requirements = PROJECT / "requirements.txt"
    check = (
        "from importlib.metadata import version; "
        "from pathlib import Path; "
        "pins = [line.strip().split('==') for line in "
        "Path('requirements.txt').read_text().splitlines() "
        "if line.strip() and not line.lstrip().startswith('#')]; "
        "assert all(version(name) == expected for name, expected in pins); "
        "import flask, flask_wtf; from PIL import Image"
    )
    installed = subprocess.run(
        [str(executable), "-c", check],
        cwd=PROJECT,
        capture_output=True,
        check=False,
    )
    if installed.returncode == 0:
        return

    print(
        "Installing project dependencies. The first run needs internet access.",
        flush=True,
    )
    command = [
        str(executable),
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--retries",
        "1",
        "--timeout",
        "20",
        "-r",
        str(requirements),
    ]
    process = subprocess.Popen(
        command,
        cwd=PROJECT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        for line in process.stdout:
            print(line.rstrip(), flush=True)
            logging.info("%s", line.rstrip())
    finally:
        process.stdout.close()
    if process.wait() != 0:
        raise RuntimeError(
            "Dependency installation failed. See startup.log for the pip error."
        )


def open_when_ready(url, instance_id, stopped):
    """Open the browser once this server responds, even when a proxy is configured."""
    opener = build_opener(ProxyHandler({}))
    for _ in range(30):
        if stopped.is_set():
            return
        try:
            with opener.open(url, timeout=1) as response:
                if response.headers.get("X-ShareLoop-Startup") == instance_id:
                    if not webbrowser.open(url):
                        print("Open this address in your browser: " + url, flush=True)
                    return
        except OSError:
            pass
        time.sleep(0.25)


def serve(open_browser=True):
    """Bind a free local port before opening the browser."""
    from secrets import token_hex
    from werkzeug.serving import make_server
    from app import create_app

    app = create_app()
    instance_id = token_hex(16)

    @app.after_request
    def identify_startup(response):
        """Request the local startup marker so the launcher can recognise its server."""
        response.headers["X-ShareLoop-Startup"] = instance_id
        return response

    # Let the OS choose a free port so an older Flask server cannot block startup.
    server = make_server("127.0.0.1", 0, app)
    stopped = threading.Event()
    url = f"http://127.0.0.1:{server.server_port}/"
    print("\nShareLoop is running at " + url, flush=True)
    print("Keep this window open. Press Ctrl+C to stop.\n", flush=True)
    logging.info("Server started at %s", url)

    if open_browser:
        threading.Thread(
            target=open_when_ready, args=(url, instance_id, stopped), daemon=True
        ).start()
    try:
        server.serve_forever()
    finally:
        stopped.set()
        server.server_close()


def main():
    """Run setup with standard-library modules, then start using the project Python."""
    logging.basicConfig(
        filename=LOG_PATH,
        encoding="utf-8",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        if sys.version_info < MINIMUM_PYTHON:
            raise RuntimeError(
                "Install Python 3.11 or later, then run start_windows.bat again."
            )
        logging.info("Starting with Python %s", sys.executable)
        if "--serve" in sys.argv:
            serve(open_browser="--no-browser" not in sys.argv)
            return 0

        executable = environment_python()
        install_dependencies(executable)
        command = [str(executable), str(Path(__file__).resolve()), "--serve"]
        if "--no-browser" in sys.argv:
            command.append("--no-browser")
        return subprocess.call(command, cwd=PROJECT)
    except KeyboardInterrupt:
        return 0
    except Exception as error:
        logging.exception("Startup failed")
        print("\nStartup failed: " + str(error), file=sys.stderr, flush=True)
        print(
            "Send the startup.log file from this folder so the error can be checked.",
            flush=True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
