"""Run the production WSGI server. The hosting platform supplies HTTPS ingress."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import os

from waitress import serve

from app import create_app


def main():
    """Start the Waitress server using the configured port and upload settings."""
    app = create_app()
    body_options = {}
    if app.config["MAX_CONTENT_LENGTH"] is not None:
        body_options["max_request_body_size"] = app.config["MAX_CONTENT_LENGTH"]
    serve(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "10000")),
        threads=4,
        connection_limit=100,
        channel_timeout=30,
        max_request_header_size=16 * 1024,
        # ProxyFix in security.py handles the one explicitly trusted ingress.
        # Without that opt-in, Waitress removes incoming forwarding headers.
        clear_untrusted_proxy_headers=not app.config["TRUST_PROXY"],
        **body_options,
    )


if __name__ == "__main__":
    main()
