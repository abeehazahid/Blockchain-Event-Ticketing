"""Flask application setup for the event-ticketing backend."""

import os
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask

from .database import close_db, init_db

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def create_app(test_config=None):
    """Create the Flask app and load settings from environment variables."""
    load_dotenv(PROJECT_ROOT / ".env")

    database_path = Path(
        os.getenv("DATABASE_PATH", str(PROJECT_ROOT / "instance" / "event_ticketing.sqlite3"))
    )
    if not database_path.is_absolute():
        database_path = PROJECT_ROOT / database_path

    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE=str(database_path),
        BLOCKCHAIN_RPC_URL=os.getenv(
            "BLOCKCHAIN_RPC_URL", "http://127.0.0.1:8545"
        ),
        TICKETING_CONTRACT_ADDRESS=os.getenv("TICKETING_CONTRACT_ADDRESS", ""),
        BLOCKCHAIN_CHAIN_ID=int(os.getenv("BLOCKCHAIN_CHAIN_ID", "31337")),
        OTP_HASH_SECRET=os.getenv("OTP_HASH_SECRET", ""),
        OTP_TTL_SECONDS=300,
        OTP_MAX_ATTEMPTS=5,
        OTP_RESEND_COOLDOWN_SECONDS=60,
        OTP_REQUEST_WINDOW_SECONDS=3600,
        OTP_MAX_REQUESTS_PER_WINDOW=3,
    )

    if test_config is not None:
        app.config.update(test_config)

    from .routes import api

    app.register_blueprint(api)
    app.teardown_appcontext(close_db)

    @app.cli.command("init-db")
    def init_db_command():
        """Create the SQLite tables if they do not already exist."""
        init_db()
        print("Initialized the SQLite database.")

    return app
