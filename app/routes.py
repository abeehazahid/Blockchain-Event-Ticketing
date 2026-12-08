"""JSON endpoints and the small browser page for local ticket sales."""

import base64
import hashlib
import hmac
import io
import json
import logging
import re
import secrets
import sqlite3
import time
from datetime import date
from functools import wraps
from pathlib import Path

from eth_account import Account
from eth_account.messages import encode_defunct
from flask import Blueprint, current_app, g, jsonify, render_template, request, send_from_directory
import qrcode
from qrcode.image.svg import SvgPathImage

from . import PROJECT_ROOT
from .blockchain import (
    BlockchainUnavailable,
    FailedTransactionError,
    InvalidPurchaseTransaction,
    is_staff_authorized,
    read_organizer_from_chain,
    read_authorized_staff_from_chain,
    read_check_in_history_from_chain,
    TransactionNotFoundError,
    TransactionPendingError,
    WrongChainError,
    WrongContractError,
    read_event_ids_from_chain,
    read_event_purchase_info,
    read_ticket_from_chain,
    verify_event_creation_transaction,
    verify_purchase_transaction,
)
from .database import get_db

api = Blueprint("api", __name__)
logger = logging.getLogger(__name__)
UINT256_MAX = 2**256 - 1
DECIMAL_ID = re.compile(r"^(0|[1-9][0-9]*)$")
TRANSACTION_HASH = re.compile(r"^0x[0-9a-fA-F]{64}$")
STAFF_CHALLENGE_TTL_SECONDS = 120
STAFF_SESSION_TTL_SECONDS = 600
ORGANIZER_CHALLENGE_TTL_SECONDS = 120
ORGANIZER_SESSION_TTL_SECONDS = 600


def parse_id(value):
    """Accept a canonical decimal ID that fits Solidity's uint256 type."""
    if not DECIMAL_ID.fullmatch(value):
        return None
    number = int(value)
    return number if number <= UINT256_MAX else None


def row_to_dict(row):
    return dict(row)


def transaction_error_response(error):
    """Turn transaction verification failures into clear HTTP responses."""
    if isinstance(error, TransactionPendingError):
        response = jsonify(status="pending", message="Transaction is not mined yet")
        response.status_code = 202
        response.headers["Retry-After"] = "2"
        return response
    if isinstance(error, TransactionNotFoundError):
        return jsonify(error="Transaction was not found on this chain"), 404
    if isinstance(error, (WrongChainError, WrongContractError)):
        return jsonify(error=str(error)), 409
    if isinstance(error, FailedTransactionError):
        return jsonify(error="Transaction failed on-chain"), 422
    if isinstance(error, InvalidPurchaseTransaction):
        return jsonify(error=str(error)), 422
    if isinstance(error, BlockchainUnavailable):
        logger.warning("Blockchain verification unavailable: %s", error)
        return jsonify(error="Blockchain verification is unavailable"), 503
    raise error


def event_metadata_message(transaction_hash, event_id, title, description, event_date, location):
    """Canonical message that the organizer signs for off-chain event details."""
    return "\n".join(
        [
            "Ticketing event metadata",
            transaction_hash.lower(),
            str(event_id),
            title,
            description,
            event_date,
            location,
        ]
    )


def claim_codes_message(transaction_hash, chain_id, contract_address):
    """Message a purchaser signs before receiving claim codes."""
    return "\n".join(
        [
            "Ticketing claim authorization codes",
            str(chain_id),
            contract_address.lower(),
            transaction_hash.lower(),
        ]
    )


def keyed_digest(secret, label, value):
    """Hash low-entropy or bearer values with a server-held secret."""
    return hmac.new(
        secret.encode("utf-8"), f"{label}:{value}".encode("utf-8"), hashlib.sha256
    ).hexdigest()


def ticket_matches_chain(ticket_id, row):
    """Only accept a ticket when its SQLite identity agrees with getTicket()."""
    try:
        chain_ticket = read_ticket_from_chain(
            ticket_id,
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError):
        return None
    return bool(
        chain_ticket
        and chain_ticket["event_id"] == int(row["event_id"])
        and chain_ticket["purchaser"].lower()
        == row["purchaser_wallet_address"].lower()
    )


def qr_svg_data_url(token):
    """Make an SVG QR image whose only content is the opaque token."""
    qr = qrcode.QRCode(box_size=6, border=4)
    qr.add_data(token)
    qr.make(fit=True)
    image = qr.make_image(image_factory=SvgPathImage)
    output = io.BytesIO()
    image.save(output)
    encoded = base64.b64encode(output.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def staff_sign_in_message(challenge):
    """Bind a one-time wallet signature to this app, chain, and contract."""
    return "\n".join(
        [
            "Blockchain Event Ticketing staff sign-in",
            f"Chain ID: {current_app.config['BLOCKCHAIN_CHAIN_ID']}",
            f"Contract: {current_app.config['TICKETING_CONTRACT_ADDRESS'].lower()}",
            f"One-time challenge: {challenge}",
        ]
    )


def organizer_sign_in_message(challenge):
    """Bind organizer authentication to this app, chain, contract, and nonce."""
    return "\n".join(
        [
            "Blockchain-Based Event Ticketing and Anti-Fraud System organizer authentication",
            "Purpose: Sign in as the smart contract organizer",
            f"Chain ID: {current_app.config['BLOCKCHAIN_CHAIN_ID']}",
            f"Contract: {current_app.config['TICKETING_CONTRACT_ADDRESS'].lower()}",
            f"One-time challenge nonce: {challenge}",
        ]
    )


def bearer_session_hash():
    """Return a digest of the bearer token without retaining or logging its raw value."""
    authorization = request.headers.get("Authorization", "")
    scheme, separator, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not separator or not token:
        return None
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def organizer_session_required(view):
    """Require a live organizer session and current on-chain organizer status."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        token_hash = bearer_session_hash()
        if token_hash is None:
            return jsonify(error="Organizer sign-in is required"), 401

        db = get_db()
        now = int(time.time())
        session = db.execute(
            "SELECT wallet_address, expires_at FROM organizer_sessions WHERE token_hash = ?",
            (token_hash,),
        ).fetchone()
        if session is None or now >= session["expires_at"]:
            db.execute("DELETE FROM organizer_sessions WHERE token_hash = ?", (token_hash,))
            db.commit()
            return jsonify(error="Organizer session is invalid or expired"), 401

        try:
            organizer_address = read_organizer_from_chain(
                current_app.config["BLOCKCHAIN_RPC_URL"],
                current_app.config["TICKETING_CONTRACT_ADDRESS"],
                current_app.config["BLOCKCHAIN_CHAIN_ID"],
            )
        except (BlockchainUnavailable, WrongChainError) as error:
            return transaction_error_response(error)

        if session["wallet_address"].lower() != organizer_address.lower():
            db.execute("DELETE FROM organizer_sessions WHERE token_hash = ?", (token_hash,))
            db.commit()
            return jsonify(error="Organizer session is no longer authorized"), 403

        g.organizer_wallet_address = organizer_address
        g.organizer_session_token_hash = token_hash
        return view(*args, **kwargs)

    return wrapped


def existing_purchase_response(db, transaction_hash):
    purchase = db.execute(
        "SELECT transaction_hash, event_id, quantity, total_paid_wei "
        "FROM purchase_transactions WHERE transaction_hash = ?",
        (transaction_hash,),
    ).fetchone()
    if purchase is None:
        return None
    ticket_rows = db.execute(
        "SELECT ticket_id FROM tickets WHERE purchase_transaction_hash = ? "
        "ORDER BY purchase_log_index",
        (transaction_hash,),
    ).fetchall()
    return jsonify(
        already_processed=True,
        transaction_hash=purchase["transaction_hash"],
        event_id=purchase["event_id"],
        quantity=purchase["quantity"],
        total_paid_wei=purchase["total_paid_wei"],
        ticket_ids=[row["ticket_id"] for row in ticket_rows],
    )


@api.get("/")
def home_page():
    return render_template("index.html")


@api.get("/vendor/ethers.umd.min.js")
def ethers_vendor():
    """Serve the ethers.js copy already installed with the Hardhat project."""
    ethers_dist = PROJECT_ROOT / "node_modules" / "ethers" / "dist"
    return send_from_directory(ethers_dist, "ethers.umd.min.js")


@api.get("/vendor/zxing-browser.min.js")
def zxing_vendor():
    """Serve the pinned local ZXing browser bundle without relying on a CDN."""
    scanner_bundle = (
        PROJECT_ROOT / "node_modules" / "@zxing" / "browser" / "umd"
    )
    return send_from_directory(scanner_bundle, "zxing-browser.min.js")


@api.get("/api/config")
def public_config():
    # These values are public network configuration, not secrets.
    return jsonify(
        contract_address=current_app.config["TICKETING_CONTRACT_ADDRESS"],
        chain_id=current_app.config["BLOCKCHAIN_CHAIN_ID"],
        rpc_url=current_app.config["BLOCKCHAIN_RPC_URL"],
    )


@api.get("/events")
def list_events():
    db = get_db()
    try:
        chain_event_ids = read_event_ids_from_chain(
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)

    rows = db.execute(
        "SELECT event_id, title, description, event_date, location, created_at "
        "FROM events ORDER BY event_date, event_id"
    ).fetchall()
    metadata_by_id = {row["event_id"]: row for row in rows}
    if not set(chain_event_ids).issubset(metadata_by_id):
        return jsonify(error="On-chain event metadata is missing from SQLite"), 409
    active_ids = set(chain_event_ids)
    return jsonify(
        [row_to_dict(row) for row in rows if row["event_id"] in active_ids]
    )


@api.get("/events/<event_id>")
def get_event(event_id):
    numeric_id = parse_id(event_id)
    if numeric_id is None:
        return jsonify(error="Event ID must be a decimal uint256"), 400

    row = get_db().execute(
        "SELECT event_id, title, description, event_date, location, created_at "
        "FROM events WHERE event_id = ?",
        (str(numeric_id),),
    ).fetchone()

    try:
        sale = read_event_purchase_info(
            numeric_id,
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)
    if sale is None:
        return jsonify(error="Event not found on the configured contract"), 404
    if row is None:
        return jsonify(error="On-chain event metadata is missing from SQLite"), 409
    return jsonify(row_to_dict(row))


@api.get("/events/<event_id>/purchase-info")
def event_purchase_info(event_id):
    numeric_id = parse_id(event_id)
    if numeric_id is None:
        return jsonify(error="Event ID must be a decimal uint256"), 400

    try:
        sale = read_event_purchase_info(
            numeric_id,
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)
    if sale is None:
        return jsonify(error="Event is not present on the configured contract"), 404
    event = get_db().execute(
        "SELECT event_id FROM events WHERE event_id = ?", (str(numeric_id),)
    ).fetchone()
    if event is None:
        return jsonify(error="On-chain event metadata is missing from SQLite"), 409
    return jsonify(event_id=str(numeric_id), **sale)


@api.post("/api/events/verify-creation")
def verify_event_creation():
    """Save display details only after an organizer-created event is verified."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Expected a JSON request body"), 400

    transaction_hash = data.get("transaction_hash", "")
    title = data.get("title", "")
    description = data.get("description", "")
    event_date = data.get("event_date", "")
    location = data.get("location", "")
    signature = data.get("metadata_signature", "")

    if not isinstance(transaction_hash, str) or not TRANSACTION_HASH.fullmatch(transaction_hash):
        return jsonify(error="A valid transaction hash is required"), 400
    if not all(isinstance(value, str) for value in (title, description, event_date, location, signature)):
        return jsonify(error="Event details must be text"), 400
    title, description, location = title.strip(), description.strip(), location.strip()
    if not title or not location or len(title) > 200 or len(location) > 200 or len(description) > 5000:
        return jsonify(error="Enter a title and location; keep event text within the stated limits"), 400
    try:
        parsed_date = date.fromisoformat(event_date)
    except ValueError:
        return jsonify(error="Event date must use YYYY-MM-DD format"), 400
    if parsed_date.isoformat() != event_date:
        return jsonify(error="Event date must use YYYY-MM-DD format"), 400

    try:
        verified = verify_event_creation_transaction(
            transaction_hash,
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (
        BlockchainUnavailable,
        WrongChainError,
        WrongContractError,
        TransactionNotFoundError,
        TransactionPendingError,
        FailedTransactionError,
        InvalidPurchaseTransaction,
    ) as error:
        return transaction_error_response(error)

    signed_message = event_metadata_message(
        transaction_hash,
        verified["event_id"],
        title,
        description,
        event_date,
        location,
    )
    try:
        signer = Account.recover_message(
            encode_defunct(text=signed_message), signature=signature
        )
    except Exception:
        return jsonify(error="Invalid event metadata signature"), 400
    if signer.lower() != verified["organizer_wallet_address"].lower():
        return jsonify(error="Only the organizer can submit event display details"), 403

    db = get_db()
    transaction_hash = transaction_hash.lower()
    existing = db.execute(
        "SELECT event_id, title, description, event_date, location "
        "FROM events WHERE creation_transaction_hash = ?",
        (transaction_hash,),
    ).fetchone()
    if existing is not None:
        return jsonify(already_processed=True, event=row_to_dict(existing))

    try:
        db.execute("BEGIN IMMEDIATE")
        existing_event = db.execute(
            "SELECT event_id FROM events WHERE event_id = ?", (verified["event_id"],)
        ).fetchone()
        if existing_event is not None:
            db.rollback()
            return jsonify(error="Event already exists in the database"), 409

        db.execute(
            "INSERT INTO events (event_id, title, description, event_date, location, "
            "creation_transaction_hash) VALUES (?, ?, ?, ?, ?, ?)",
            (
                verified["event_id"],
                title,
                description,
                event_date,
                location,
                transaction_hash,
            ),
        )
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify(error="Event metadata was already recorded"), 409

    return jsonify(
        already_processed=False,
        event={
            "event_id": verified["event_id"],
            "title": title,
            "description": description,
            "event_date": event_date,
            "location": location,
            "ticket_price_wei": verified["ticket_price_wei"],
            "max_capacity": verified["max_capacity"],
        },
    ), 201


@api.post("/api/purchases/verify")
def verify_purchase():
    """Verify a mined purchase before recording any ticket IDs in SQLite."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Expected a JSON request body"), 400
    transaction_hash = data.get("transaction_hash", "")
    if not isinstance(transaction_hash, str) or not TRANSACTION_HASH.fullmatch(transaction_hash):
        return jsonify(error="A valid transaction hash is required"), 400
    transaction_hash = transaction_hash.lower()

    db = get_db()
    already_recorded = existing_purchase_response(db, transaction_hash)
    if already_recorded is not None:
        return already_recorded

    try:
        purchase = verify_purchase_transaction(
            transaction_hash,
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (
        BlockchainUnavailable,
        WrongChainError,
        WrongContractError,
        TransactionNotFoundError,
        TransactionPendingError,
        FailedTransactionError,
        InvalidPurchaseTransaction,
    ) as error:
        return transaction_error_response(error)

    event = db.execute(
        "SELECT event_id FROM events WHERE event_id = ?", (purchase["event_id"],)
    ).fetchone()
    if event is None:
        return jsonify(error="Verified on-chain event has no SQLite display record"), 409

    try:
        # The write lock plus transaction-hash primary key makes concurrent or
        # repeated confirmations safe: either all ticket rows are inserted or none.
        db.execute("BEGIN IMMEDIATE")
        already_recorded = existing_purchase_response(db, transaction_hash)
        if already_recorded is not None:
            db.commit()
            return already_recorded

        db.execute(
            "INSERT INTO purchase_transactions (transaction_hash, chain_id, contract_address, "
            "event_id, purchaser_wallet_address, quantity, total_paid_wei, block_number) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                purchase["transaction_hash"],
                purchase["chain_id"],
                purchase["contract_address"],
                purchase["event_id"],
                purchase["purchaser_wallet_address"],
                purchase["quantity"],
                purchase["total_paid_wei"],
                purchase["block_number"],
            ),
        )
        for ticket in purchase["tickets"]:
            db.execute(
                "INSERT INTO tickets (ticket_id, event_id, purchaser_wallet_address, "
                "purchase_transaction_hash, purchase_log_index, ticket_source) "
                "VALUES (?, ?, ?, ?, ?, 'purchase')",
                (
                    ticket["ticket_id"],
                    purchase["event_id"],
                    purchase["purchaser_wallet_address"],
                    purchase["transaction_hash"],
                    ticket["log_index"],
                ),
            )
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify(error="Purchase conflicts with ticket data already in the database"), 409
    except Exception:
        db.rollback()
        raise

    return jsonify(
        already_processed=False,
        transaction_hash=purchase["transaction_hash"],
        event_id=purchase["event_id"],
        quantity=purchase["quantity"],
        total_paid_wei=purchase["total_paid_wei"],
        ticket_ids=[ticket["ticket_id"] for ticket in purchase["tickets"]],
    ), 201


@api.post("/api/purchases/claim-codes")
def issue_purchase_claim_codes():
    """Give the purchaser one-time claim codes after an explicit wallet signature."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Expected a JSON request body"), 400
    transaction_hash = data.get("transaction_hash", "")
    signature = data.get("signature", "")
    if (
        not isinstance(transaction_hash, str)
        or not TRANSACTION_HASH.fullmatch(transaction_hash)
        or not isinstance(signature, str)
    ):
        return jsonify(error="A transaction hash and purchaser signature are required"), 400
    transaction_hash = transaction_hash.lower()

    try:
        purchase = verify_purchase_transaction(
            transaction_hash,
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (
        BlockchainUnavailable,
        WrongChainError,
        WrongContractError,
        TransactionNotFoundError,
        TransactionPendingError,
        FailedTransactionError,
        InvalidPurchaseTransaction,
    ) as error:
        return transaction_error_response(error)

    message = claim_codes_message(
        transaction_hash,
        purchase["chain_id"],
        purchase["contract_address"],
    )
    try:
        signer = Account.recover_message(encode_defunct(text=message), signature=signature)
    except Exception:
        return jsonify(error="Purchaser signature is invalid"), 400
    if signer.lower() != purchase["purchaser_wallet_address"].lower():
        return jsonify(error="Only the purchasing wallet can receive claim codes"), 403

    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        saved_purchase = db.execute(
            "SELECT event_id, purchaser_wallet_address, quantity "
            "FROM purchase_transactions WHERE transaction_hash = ?",
            (transaction_hash,),
        ).fetchone()
        rows = db.execute(
            "SELECT ticket_id, event_id, purchaser_wallet_address, claim_status "
            "FROM tickets WHERE purchase_transaction_hash = ? ORDER BY purchase_log_index",
            (transaction_hash,),
        ).fetchall()
        expected_ids = [ticket["ticket_id"] for ticket in purchase["tickets"]]
        if (
            saved_purchase is None
            or saved_purchase["event_id"] != purchase["event_id"]
            or saved_purchase["purchaser_wallet_address"].lower()
            != purchase["purchaser_wallet_address"].lower()
            or int(saved_purchase["quantity"]) != purchase["quantity"]
            or [row["ticket_id"] for row in rows] != expected_ids
            or any(
                row["event_id"] != purchase["event_id"]
                or row["purchaser_wallet_address"].lower()
                != purchase["purchaser_wallet_address"].lower()
                for row in rows
            )
        ):
            db.rollback()
            return jsonify(error="Verify and record this purchase before issuing claim codes"), 409

        unclaimed = [row for row in rows if row["claim_status"] == "unclaimed"]
        if not unclaimed:
            db.rollback()
            return jsonify(error="No unclaimed tickets remain in this purchase"), 409

        claim_codes = []
        for row in unclaimed:
            code = secrets.token_urlsafe(32)
            code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
            db.execute(
                "UPDATE tickets SET claim_code_hash = ? "
                "WHERE ticket_id = ? AND claim_status = 'unclaimed'",
                (code_hash, row["ticket_id"]),
            )
            # Rotating a code invalidates any pending OTP issued for its old value.
            db.execute("DELETE FROM otp_challenges WHERE ticket_id = ?", (row["ticket_id"],))
            claim_codes.append({"ticket_id": row["ticket_id"], "claim_code": code})
        db.commit()
    except Exception:
        db.rollback()
        raise

    response = jsonify(
        message="Save and securely share each code with its intended attendee. Codes are shown only once.",
        claim_codes=claim_codes,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@api.post("/api/claims/request-otp")
def request_claim_otp():
    """Validate a claim code and issue a rate-limited local development OTP."""
    generic = {
        "message": "If the ticket details are eligible, a verification code will appear in the local Flask terminal."
    }
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(generic), 202
    ticket_id_value = data.get("ticket_id", "")
    claim_code = data.get("claim_code", "")
    attendee_name = data.get("attendee_name", "")
    attendee_email = data.get("attendee_email", "")
    ticket_id = parse_id(ticket_id_value) if isinstance(ticket_id_value, str) else None
    if (
        ticket_id is None
        or not isinstance(claim_code, str)
        or not 20 <= len(claim_code) <= 100
        or not isinstance(attendee_name, str)
        or not isinstance(attendee_email, str)
    ):
        return jsonify(generic), 202
    attendee_name = attendee_name.strip()
    attendee_email = attendee_email.strip().lower()
    if (
        not attendee_name
        or len(attendee_name) > 200
        or len(attendee_email) > 254
        or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", attendee_email)
    ):
        return jsonify(generic), 202

    secret = current_app.config.get("OTP_HASH_SECRET", "")
    if not secret:
        return jsonify(error="Set OTP_HASH_SECRET in .env before starting OTP verification"), 503

    db = get_db()
    now = int(time.time())
    code_hash = hashlib.sha256(claim_code.encode("utf-8")).hexdigest()
    details_json = json.dumps([attendee_name, attendee_email], separators=(",", ":"))
    details_hash = keyed_digest(secret, f"claim-details:{ticket_id}", details_json)
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT ticket_id, event_id, purchaser_wallet_address, claim_status, claim_code_hash "
            "FROM tickets WHERE ticket_id = ?",
            (str(ticket_id),),
        ).fetchone()
        if (
            row is None
            or row["claim_status"] != "unclaimed"
            or not row["claim_code_hash"]
            or not hmac.compare_digest(row["claim_code_hash"], code_hash)
        ):
            db.rollback()
            return jsonify(generic), 202

        on_chain = ticket_matches_chain(ticket_id, row)
        if on_chain is None:
            db.rollback()
            return jsonify(error="Blockchain verification is unavailable"), 503
        if not on_chain:
            db.rollback()
            return jsonify(generic), 202

        challenge = db.execute(
            "SELECT requested_at, window_started_at, requests_in_window "
            "FROM otp_challenges WHERE ticket_id = ?",
            (str(ticket_id),),
        ).fetchone()
        if challenge is None:
            window_started_at = now
            request_count = 1
        else:
            if now - challenge["requested_at"] < current_app.config["OTP_RESEND_COOLDOWN_SECONDS"]:
                db.rollback()
                return jsonify(generic), 202
            if now - challenge["window_started_at"] >= current_app.config["OTP_REQUEST_WINDOW_SECONDS"]:
                window_started_at = now
                request_count = 1
            else:
                if challenge["requests_in_window"] >= current_app.config["OTP_MAX_REQUESTS_PER_WINDOW"]:
                    db.rollback()
                    return jsonify(generic), 202
                window_started_at = challenge["window_started_at"]
                request_count = challenge["requests_in_window"] + 1

        otp = f"{secrets.randbelow(1_000_000):06d}"
        otp_hash = keyed_digest(secret, f"otp:{ticket_id}", otp)
        db.execute(
            "INSERT INTO otp_challenges (ticket_id, otp_hash, attendee_details_hash, expires_at, "
            "attempts_used, requested_at, window_started_at, requests_in_window) "
            "VALUES (?, ?, ?, ?, 0, ?, ?, ?) "
            "ON CONFLICT(ticket_id) DO UPDATE SET otp_hash = excluded.otp_hash, "
            "attendee_details_hash = excluded.attendee_details_hash, "
            "expires_at = excluded.expires_at, attempts_used = 0, "
            "requested_at = excluded.requested_at, window_started_at = excluded.window_started_at, "
            "requests_in_window = excluded.requests_in_window",
            (
                str(ticket_id),
                otp_hash,
                details_hash,
                now + current_app.config["OTP_TTL_SECONDS"],
                now,
                window_started_at,
                request_count,
            ),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    # Local-only substitute for email: do not include the attendee's name or email.
    print(f"LOCAL DEVELOPMENT OTP for ticket {ticket_id}: {otp}", flush=True)
    return jsonify(generic), 202


@api.post("/api/claims/verify-otp")
def verify_claim_otp():
    """Consume one valid OTP and atomically claim its ticket."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="Verification failed or expired; request a new code if eligible"), 400
    ticket_id_value = data.get("ticket_id", "")
    ticket_id = parse_id(ticket_id_value) if isinstance(ticket_id_value, str) else None
    otp = data.get("otp", "")
    attendee_name = data.get("attendee_name", "")
    attendee_email = data.get("attendee_email", "")
    if (
        ticket_id is None
        or not isinstance(otp, str)
        or not re.fullmatch(r"[0-9]{6}", otp)
        or not isinstance(attendee_name, str)
        or not isinstance(attendee_email, str)
    ):
        return jsonify(error="Verification failed or expired; request a new code if eligible"), 400
    attendee_name = attendee_name.strip()
    attendee_email = attendee_email.strip().lower()
    if (
        not attendee_name
        or len(attendee_name) > 200
        or len(attendee_email) > 254
        or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", attendee_email)
    ):
        return jsonify(error="Verification failed or expired; request a new code if eligible"), 400

    secret = current_app.config.get("OTP_HASH_SECRET", "")
    if not secret:
        return jsonify(error="OTP verification is not configured"), 503

    db = get_db()
    now = int(time.time())
    details_json = json.dumps([attendee_name, attendee_email], separators=(",", ":"))
    details_hash = keyed_digest(secret, f"claim-details:{ticket_id}", details_json)
    otp_hash = keyed_digest(secret, f"otp:{ticket_id}", otp)
    try:
        db.execute("BEGIN IMMEDIATE")
        challenge = db.execute(
            "SELECT otp_hash, attendee_details_hash, expires_at, attempts_used "
            "FROM otp_challenges WHERE ticket_id = ?",
            (str(ticket_id),),
        ).fetchone()
        row = db.execute(
            "SELECT ticket_id, event_id, purchaser_wallet_address, claim_status "
            "FROM tickets WHERE ticket_id = ?",
            (str(ticket_id),),
        ).fetchone()
        if row is None or row["claim_status"] != "unclaimed" or challenge is None:
            db.rollback()
            return jsonify(error="Verification failed or expired; request a new code if eligible"), 400
        if now >= challenge["expires_at"] or challenge["attempts_used"] >= current_app.config["OTP_MAX_ATTEMPTS"]:
            db.rollback()
            return jsonify(error="Verification failed or expired; request a new code if eligible"), 400

        valid_otp = hmac.compare_digest(challenge["otp_hash"], otp_hash)
        valid_details = hmac.compare_digest(challenge["attendee_details_hash"], details_hash)
        if not (valid_otp and valid_details):
            db.execute(
                "UPDATE otp_challenges SET attempts_used = attempts_used + 1 WHERE ticket_id = ?",
                (str(ticket_id),),
            )
            db.commit()
            return jsonify(error="Verification failed or expired; request a new code if eligible"), 400

        on_chain = ticket_matches_chain(ticket_id, row)
        if on_chain is None:
            db.rollback()
            return jsonify(error="Blockchain verification is unavailable"), 503
        if not on_chain:
            db.rollback()
            return jsonify(error="Verification failed or expired; request a new code if eligible"), 400

        qr_token = secrets.token_urlsafe(32)
        qr_hash = hashlib.sha256(qr_token.encode("utf-8")).hexdigest()
        qr_data_url = qr_svg_data_url(qr_token)
        updated = db.execute(
            "UPDATE tickets SET attendee_name = ?, attendee_email = ?, claim_status = 'claimed', "
            "qr_token_hash = ? WHERE ticket_id = ? AND claim_status = 'unclaimed'",
            (attendee_name, attendee_email, qr_hash, str(ticket_id)),
        )
        if updated.rowcount != 1:
            db.rollback()
            return jsonify(error="Verification failed or expired; request a new code if eligible"), 409
        db.execute("DELETE FROM otp_challenges WHERE ticket_id = ?", (str(ticket_id),))
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return jsonify(error="Could not complete this claim; request a new code if eligible"), 409
    except Exception:
        db.rollback()
        raise

    response = jsonify(
        message="Ticket claimed. Save this QR code and show it to event staff.",
        ticket_id=str(ticket_id),
        qr_token=qr_token,
        qr_code=qr_data_url,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@api.post("/api/organizer/challenge")
def create_organizer_challenge():
    """Create a short-lived organizer nonce; this does not authenticate a wallet."""
    challenge = secrets.token_urlsafe(32)
    challenge_hash = hashlib.sha256(challenge.encode("utf-8")).hexdigest()
    now = int(time.time())
    db = get_db()
    db.execute("DELETE FROM organizer_auth_challenges WHERE expires_at <= ?", (now,))
    db.execute("DELETE FROM organizer_sessions WHERE expires_at <= ?", (now,))
    db.execute(
        "INSERT INTO organizer_auth_challenges (challenge_hash, expires_at, created_at) "
        "VALUES (?, ?, ?)",
        (challenge_hash, now + ORGANIZER_CHALLENGE_TTL_SECONDS, now),
    )
    db.commit()

    response = jsonify(
        challenge=challenge,
        message=organizer_sign_in_message(challenge),
        expires_in_seconds=ORGANIZER_CHALLENGE_TTL_SECONDS,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@api.post("/api/organizer/verify-wallet")
def verify_organizer_wallet():
    """Consume a one-time signature and issue a session only to the contract owner."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="A one-time challenge and signature are required"), 400
    challenge = data.get("challenge", "")
    if not isinstance(challenge, str) or not 20 <= len(challenge) <= 100:
        return jsonify(error="A valid one-time challenge is required"), 400

    challenge_hash = hashlib.sha256(challenge.encode("utf-8")).hexdigest()
    db = get_db()
    try:
        # Consume the nonce in a short write transaction. The RPC read below is
        # deliberately outside this transaction so it cannot hold SQLite's lock.
        db.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        stored = db.execute(
            "SELECT expires_at FROM organizer_auth_challenges WHERE challenge_hash = ?",
            (challenge_hash,),
        ).fetchone()
        if stored is None or now >= stored["expires_at"]:
            db.execute(
                "DELETE FROM organizer_auth_challenges WHERE challenge_hash = ?",
                (challenge_hash,),
            )
            db.commit()
            return jsonify(error="Organizer sign-in challenge is invalid or expired"), 401

        db.execute(
            "DELETE FROM organizer_auth_challenges WHERE challenge_hash = ?",
            (challenge_hash,),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    signature = data.get("signature")
    if not isinstance(signature, str) or not signature:
        return jsonify(error="A signature is required"), 400

    message = organizer_sign_in_message(challenge)
    try:
        recovered_wallet = Account.recover_message(
            encode_defunct(text=message), signature=signature
        )
    except Exception:
        return jsonify(error="Organizer wallet signature is invalid"), 401

    try:
        organizer_address = read_organizer_from_chain(
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)

    if recovered_wallet.lower() != organizer_address.lower():
        return jsonify(error="This wallet is not the contract organizer"), 403

    session_token = secrets.token_urlsafe(32)
    session_token_hash = hashlib.sha256(session_token.encode("utf-8")).hexdigest()
    session_created_at = int(time.time())
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO organizer_sessions (token_hash, wallet_address, expires_at, created_at) "
            "VALUES (?, ?, ?, ?)",
            (
                session_token_hash,
                organizer_address,
                session_created_at + ORGANIZER_SESSION_TTL_SECONDS,
                session_created_at,
            ),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    response = jsonify(
        session_token=session_token,
        wallet_address=organizer_address,
        expires_in_seconds=ORGANIZER_SESSION_TTL_SECONDS,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@api.get("/api/organizer/session")
@organizer_session_required
def organizer_session_status():
    """Return the wallet authenticated by the server-side organizer session."""
    response = jsonify(authenticated=True, wallet_address=g.organizer_wallet_address)
    response.headers["Cache-Control"] = "no-store"
    return response


@api.post("/api/organizer/logout")
def organizer_logout():
    """Revoke the caller's organizer session without accepting a wallet address."""
    token_hash = bearer_session_hash()
    if token_hash is None:
        return jsonify(error="Organizer sign-in is required"), 401
    db = get_db()
    db.execute("DELETE FROM organizer_sessions WHERE token_hash = ?", (token_hash,))
    db.commit()
    response = jsonify(message="Organizer session ended")
    response.headers["Cache-Control"] = "no-store"
    return response


@api.get("/api/organizer/events")
@organizer_session_required
def organizer_list_events():
    """List contract-created events with SQLite display text and live sale data."""
    db = get_db()
    try:
        chain_event_ids = read_event_ids_from_chain(
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)

    rows = db.execute(
        "SELECT event_id, title, description, event_date, location "
        "FROM events ORDER BY event_date, event_id"
    ).fetchall()
    metadata_by_id = {row["event_id"]: row for row in rows}
    chain_ids = set(chain_event_ids)
    if not chain_ids.issubset(metadata_by_id):
        return jsonify(error="On-chain event metadata is missing from SQLite"), 409

    result = []
    for event_id in chain_event_ids:
        try:
            sale = read_event_purchase_info(
                event_id,
                current_app.config["BLOCKCHAIN_RPC_URL"],
                current_app.config["TICKETING_CONTRACT_ADDRESS"],
                current_app.config["BLOCKCHAIN_CHAIN_ID"],
            )
        except (BlockchainUnavailable, WrongChainError) as error:
            return transaction_error_response(error)
        if sale is None:
            return jsonify(error="A logged event is missing from the configured contract"), 409

        row = metadata_by_id[event_id]
        result.append(
            {
                "event_id": row["event_id"],
                "title": row["title"],
                "description": row["description"],
                "event_date": row["event_date"],
                "location": row["location"],
                "ticket_price_wei": sale["ticket_price_wei"],
                "maximum_capacity": sale["max_capacity"],
                "tickets_sold": sale["tickets_sold"],
                "remaining_capacity": sale["tickets_available"],
            }
        )
    return jsonify(result)


@api.get("/api/organizer/staff")
@organizer_session_required
def organizer_staff_roster():
    """Return staff wallets found in contract history and still authorized now."""
    try:
        staff_wallets = read_authorized_staff_from_chain(
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)

    response = jsonify(staff_wallets=staff_wallets)
    response.headers["Cache-Control"] = "no-store"
    return response


@api.get("/api/organizer/check-ins")
@organizer_session_required
def organizer_check_in_history():
    """Return complete, on-chain check-in history for all events."""
    try:
        check_ins = read_check_in_history_from_chain(
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)

    response = jsonify(check_ins=check_ins)
    response.headers["Cache-Control"] = "no-store"
    return response


@api.get("/api/organizer/events/<event_id>/check-ins")
@organizer_session_required
def organizer_event_check_in_history(event_id):
    """Return on-chain check-ins for one existing SQLite event."""
    numeric_id = parse_id(event_id)
    if numeric_id is None:
        return jsonify(error="Event ID must be a decimal uint256"), 400
    canonical_event_id = str(numeric_id)
    event = get_db().execute(
        "SELECT event_id FROM events WHERE event_id = ?", (canonical_event_id,)
    ).fetchone()
    if event is None:
        return jsonify(error="Event not found"), 404

    try:
        sale = read_event_purchase_info(
            numeric_id,
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
        if sale is None:
            return jsonify(error="Event is not present on the configured contract"), 404
        check_ins = read_check_in_history_from_chain(
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
            event_id=numeric_id,
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)

    response = jsonify(event_id=canonical_event_id, check_ins=check_ins)
    response.headers["Cache-Control"] = "no-store"
    return response


def organizer_revenue_data(event_id=None):
    """Aggregate only consistent purchase records, using Python's unbounded ints."""
    db = get_db()
    configured_chain_id = current_app.config["BLOCKCHAIN_CHAIN_ID"]
    configured_contract = current_app.config["TICKETING_CONTRACT_ADDRESS"].lower()
    try:
        chain_event_ids = read_event_ids_from_chain(
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            configured_chain_id,
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return None, transaction_error_response(error)

    events = db.execute("SELECT event_id, title FROM events ORDER BY event_id").fetchall()
    all_event_titles = {row["event_id"]: row["title"] for row in events}
    chain_ids = set(chain_event_ids)
    if not chain_ids.issubset(all_event_titles):
        return None, (jsonify(error="On-chain event metadata is missing from SQLite"), 409)
    event_titles = {
        event_id: all_event_titles[event_id]
        for event_id in chain_event_ids
    }
    if event_id is not None and event_id not in event_titles:
        return None, (jsonify(error="Event not found"), 404)

    totals = {
        key: {"gross_revenue_wei": 0, "paid_ticket_quantity": 0, "verified_purchase_count": 0}
        for key in event_titles
        if event_id is None or key == event_id
    }
    query = (
        "SELECT transaction_hash, chain_id, contract_address, event_id, "
        "purchaser_wallet_address, quantity, total_paid_wei "
        "FROM purchase_transactions"
    )
    parameters = ()
    if event_id is not None:
        query += " WHERE event_id = ?"
        parameters = (event_id,)
    query += " ORDER BY event_id, transaction_hash"
    purchases = db.execute(query, parameters).fetchall()
    excluded_historical_purchase_count = 0

    def inconsistent(reason, purchase_event_id):
        # Log only the type of inconsistency and event ID; never log wallet or attendee data.
        logger.error(
            "Organizer revenue report rejected inconsistent purchase data: event_id=%s reason=%s",
            purchase_event_id,
            reason,
        )
        return None, (
            jsonify(error="Purchase records are inconsistent; revenue report is unavailable"),
            409,
        )

    for purchase in purchases:
        purchase_event_id = purchase["event_id"]
        if (
            not isinstance(purchase_event_id, str)
            or not re.fullmatch(r"0|[1-9][0-9]*", purchase_event_id)
            or int(purchase_event_id) > UINT256_MAX
        ):
            return inconsistent("invalid event ID", purchase_event_id)
        if purchase_event_id not in chain_ids:
            # Historical records stay in SQLite but are not revenue for this deployment.
            excluded_historical_purchase_count += 1
            continue
        if purchase_event_id not in totals:
            return inconsistent("purchase does not belong to the requested event", purchase_event_id)
        if (
            not isinstance(purchase["transaction_hash"], str)
            or not TRANSACTION_HASH.fullmatch(purchase["transaction_hash"])
        ):
            return inconsistent("invalid transaction hash", purchase_event_id)
        if purchase["chain_id"] != configured_chain_id:
            return inconsistent("chain ID does not match configuration", purchase_event_id)
        if (
            not isinstance(purchase["contract_address"], str)
            or purchase["contract_address"].lower() != configured_contract
        ):
            return inconsistent("contract address does not match configuration", purchase_event_id)
        if (
            not isinstance(purchase["purchaser_wallet_address"], str)
            or not re.fullmatch(r"0x[0-9a-fA-F]{40}", purchase["purchaser_wallet_address"])
        ):
            return inconsistent("invalid purchaser wallet address", purchase_event_id)

        quantity = purchase["quantity"]
        if not isinstance(quantity, int) or quantity <= 0 or quantity > UINT256_MAX:
            return inconsistent("invalid purchase quantity", purchase_event_id)

        wei_text = purchase["total_paid_wei"]
        if (
            not isinstance(wei_text, str)
            or not re.fullmatch(r"0|[1-9][0-9]*", wei_text)
        ):
            return inconsistent("invalid wei amount", purchase_event_id)
        amount_wei = int(wei_text)
        if amount_wei > UINT256_MAX:
            return inconsistent("wei amount exceeds uint256", purchase_event_id)

        linked = db.execute(
            "SELECT COUNT(*) AS ticket_count, "
            "SUM(CASE WHEN event_id <> ? OR lower(purchaser_wallet_address) "
            "<> lower(?) THEN 1 ELSE 0 END) AS mismatch_count "
            "FROM tickets WHERE purchase_transaction_hash = ?",
            (
                purchase_event_id,
                purchase["purchaser_wallet_address"],
                purchase["transaction_hash"],
            ),
        ).fetchone()
        if linked["ticket_count"] != quantity or linked["mismatch_count"]:
            return inconsistent("purchase quantity and linked ticket rows disagree", purchase_event_id)

        totals[purchase_event_id]["gross_revenue_wei"] += amount_wei
        totals[purchase_event_id]["paid_ticket_quantity"] += quantity
        totals[purchase_event_id]["verified_purchase_count"] += 1

    total_gross_revenue_wei = sum(row["gross_revenue_wei"] for row in totals.values())
    total_paid_tickets = sum(row["paid_ticket_quantity"] for row in totals.values())
    total_verified_purchases = sum(row["verified_purchase_count"] for row in totals.values())
    breakdown = [
        {
            "event_id": key,
            "event_title": event_titles[key],
            **{name: str(value) if name == "gross_revenue_wei" else value
               for name, value in totals[key].items()},
        }
        for key in sorted(totals, key=int)
    ]
    return {
        "total_gross_revenue_wei": str(total_gross_revenue_wei),
        "total_paid_tickets": total_paid_tickets,
        "total_verified_purchases": total_verified_purchases,
        "excluded_historical_purchase_count": excluded_historical_purchase_count,
        "historical_purchase_exclusion_note": (
            "Purchases for event IDs absent from the current contract are excluded."
        ),
        "events": breakdown,
    }, None


@api.get("/api/organizer/revenue")
@organizer_session_required
def organizer_revenue_summary():
    report, error = organizer_revenue_data()
    if error is not None:
        return error
    response = jsonify(report)
    response.headers["Cache-Control"] = "no-store"
    return response


@api.get("/api/organizer/events/<event_id>/revenue")
@organizer_session_required
def organizer_event_revenue(event_id):
    numeric_id = parse_id(event_id)
    if numeric_id is None:
        return jsonify(error="Event ID must be a decimal uint256"), 400
    canonical_event_id = str(numeric_id)
    report, error = organizer_revenue_data(canonical_event_id)
    if error is not None:
        return error
    event = report["events"][0]
    response = jsonify(
        event_id=event["event_id"],
        event_title=event["event_title"],
        gross_revenue_wei=event["gross_revenue_wei"],
        paid_ticket_quantity=event["paid_ticket_quantity"],
        verified_purchase_count=event["verified_purchase_count"],
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@api.patch("/api/organizer/events/<event_id>")
@organizer_session_required
def update_organizer_event(event_id):
    """Update only an event's off-chain display fields after on-chain validation."""
    numeric_id = parse_id(event_id)
    if numeric_id is None:
        return jsonify(error="Event ID must be a decimal uint256"), 400

    data = request.get_json(silent=True)
    allowed_fields = {"title", "description", "event_date", "location"}
    if not isinstance(data, dict) or not data:
        return jsonify(error="A non-empty JSON object of event details is required"), 400
    unknown_fields = set(data) - allowed_fields
    if unknown_fields:
        return jsonify(error="Only title, description, event_date, and location may be edited"), 400

    updates = {}
    for field, value in data.items():
        if not isinstance(value, str):
            return jsonify(error=f"{field} must be text"), 400
        value = value.strip()
        if field == "title" and (not value or len(value) > 200):
            return jsonify(error="Title must contain 1 to 200 characters"), 400
        if field == "description" and len(value) > 5000:
            return jsonify(error="Description must be at most 5000 characters"), 400
        if field == "location" and (not value or len(value) > 200):
            return jsonify(error="Location must contain 1 to 200 characters"), 400
        if field == "event_date":
            try:
                parsed_date = date.fromisoformat(value)
            except ValueError:
                return jsonify(error="Event date must use YYYY-MM-DD format"), 400
            if parsed_date.isoformat() != value:
                return jsonify(error="Event date must use YYYY-MM-DD format"), 400
        updates[field] = value

    db = get_db()
    event_id = str(numeric_id)
    existing = db.execute(
        "SELECT event_id FROM events WHERE event_id = ?", (event_id,)
    ).fetchone()
    if existing is None:
        return jsonify(error="Event not found"), 404

    try:
        sale = read_event_purchase_info(
            numeric_id,
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)
    if sale is None:
        return jsonify(error="Event is not present on the configured contract"), 409

    assignments = ", ".join(f"{field} = ?" for field in updates)
    values = list(updates.values()) + [event_id]
    db.execute(f"UPDATE events SET {assignments} WHERE event_id = ?", values)
    db.commit()
    updated = db.execute(
        "SELECT event_id, title, description, event_date, location "
        "FROM events WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    return jsonify(message="Event details updated", event=row_to_dict(updated))


@api.get("/api/organizer/events/<event_id>/attendees")
@organizer_session_required
def organizer_event_attendees(event_id):
    """Return private attendee rows with check-in state read from the contract."""
    numeric_id = parse_id(event_id)
    if numeric_id is None:
        return jsonify(error="Event ID must be a decimal uint256"), 400

    event_id = str(numeric_id)
    db = get_db()
    event = db.execute(
        "SELECT event_id, title FROM events WHERE event_id = ?", (event_id,)
    ).fetchone()
    if event is None:
        return jsonify(error="Event not found"), 404

    try:
        sale = read_event_purchase_info(
            numeric_id,
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)
    if sale is None:
        return jsonify(error="Event is not present on the configured contract"), 404

    rows = db.execute(
        "SELECT ticket_id, event_id, purchaser_wallet_address, attendee_name, "
        "attendee_email, claim_status FROM tickets WHERE event_id = ? "
        "ORDER BY length(ticket_id), ticket_id",
        (event_id,),
    ).fetchall()
    total_tickets_sold = int(sale["tickets_sold"])
    if len(rows) != total_tickets_sold:
        return jsonify(error="SQLite ticket records do not match the contract total"), 409

    tickets = []
    checked_in_count = 0
    claimed_count = 0
    for row in rows:
        try:
            chain_ticket = read_ticket_from_chain(
                row["ticket_id"],
                current_app.config["BLOCKCHAIN_RPC_URL"],
                current_app.config["TICKETING_CONTRACT_ADDRESS"],
                current_app.config["BLOCKCHAIN_CHAIN_ID"],
            )
        except (BlockchainUnavailable, WrongChainError) as error:
            return transaction_error_response(error)

        if (
            chain_ticket is None
            or chain_ticket["event_id"] != numeric_id
            or chain_ticket["purchaser"].lower()
            != row["purchaser_wallet_address"].lower()
        ):
            return jsonify(error="SQLite and blockchain ticket records do not match"), 409

        used = bool(chain_ticket["used"])
        if used:
            checked_in_count += 1
        claimed = row["claim_status"] == "claimed"
        if claimed:
            if not row["attendee_name"] or not row["attendee_email"]:
                return jsonify(error="Claimed ticket attendee details are inconsistent"), 409
            claimed_count += 1

        tickets.append(
            {
                "ticket_id": row["ticket_id"],
                "event_id": row["event_id"],
                "attendee_name": row["attendee_name"] if claimed else None,
                "attendee_email": row["attendee_email"] if claimed else None,
                "claim_status": row["claim_status"],
                "purchaser_wallet_address": row["purchaser_wallet_address"],
                "check_in_status": "checked_in" if used else "not_checked_in",
            }
        )

    response = jsonify(
        event_id=event_id,
        event_title=event["title"],
        summary={
            "total_tickets_sold": total_tickets_sold,
            "claimed_tickets": claimed_count,
            "checked_in_tickets": checked_in_count,
            "not_checked_in_tickets": total_tickets_sold - checked_in_count,
        },
        tickets=tickets,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@api.post("/api/staff/challenge")
def create_staff_challenge():
    """Create a short-lived nonce; the request does not authenticate any address."""
    challenge = secrets.token_urlsafe(32)
    challenge_hash = hashlib.sha256(challenge.encode("utf-8")).hexdigest()
    now = int(time.time())
    db = get_db()
    db.execute("DELETE FROM staff_auth_challenges WHERE expires_at <= ?", (now,))
    db.execute("DELETE FROM staff_sessions WHERE expires_at <= ?", (now,))
    db.execute(
        "INSERT INTO staff_auth_challenges (challenge_hash, expires_at, created_at) "
        "VALUES (?, ?, ?)",
        (challenge_hash, now + STAFF_CHALLENGE_TTL_SECONDS, now),
    )
    db.commit()
    return jsonify(
        challenge=challenge,
        message=staff_sign_in_message(challenge),
        expires_in_seconds=STAFF_CHALLENGE_TTL_SECONDS,
    )


@api.post("/api/staff/verify-wallet")
def verify_staff_wallet():
    """Verify the signed nonce and current on-chain staff authorization."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(error="A one-time challenge and signature are required"), 400
    challenge = data.get("challenge", "")
    signature = data.get("signature", "")
    if (
        not isinstance(challenge, str)
        or not 20 <= len(challenge) <= 100
        or not isinstance(signature, str)
    ):
        return jsonify(error="A one-time challenge and signature are required"), 400

    challenge_hash = hashlib.sha256(challenge.encode("utf-8")).hexdigest()
    now = int(time.time())
    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        stored = db.execute(
            "SELECT expires_at FROM staff_auth_challenges WHERE challenge_hash = ?",
            (challenge_hash,),
        ).fetchone()
        if stored is None or now >= stored["expires_at"]:
            db.execute(
                "DELETE FROM staff_auth_challenges WHERE challenge_hash = ?", (challenge_hash,)
            )
            db.commit()
            return jsonify(error="Staff sign-in challenge is invalid or expired"), 401

        message = staff_sign_in_message(challenge)
        try:
            wallet_address = Account.recover_message(
                encode_defunct(text=message), signature=signature
            )
        except Exception:
            db.execute(
                "DELETE FROM staff_auth_challenges WHERE challenge_hash = ?", (challenge_hash,)
            )
            db.commit()
            return jsonify(error="Staff wallet signature is invalid"), 401

        try:
            authorized = is_staff_authorized(
                wallet_address,
                current_app.config["BLOCKCHAIN_RPC_URL"],
                current_app.config["TICKETING_CONTRACT_ADDRESS"],
                current_app.config["BLOCKCHAIN_CHAIN_ID"],
            )
        except (BlockchainUnavailable, WrongChainError) as error:
            db.rollback()
            return transaction_error_response(error)

        db.execute(
            "DELETE FROM staff_auth_challenges WHERE challenge_hash = ?", (challenge_hash,)
        )
        if not authorized:
            db.commit()
            return jsonify(error="This wallet is not authorized for staff check-in"), 403

        session_token = secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO staff_sessions (token_hash, wallet_address, expires_at, created_at) "
            "VALUES (?, ?, ?, ?)",
            (
                hashlib.sha256(session_token.encode("utf-8")).hexdigest(),
                wallet_address,
                now + STAFF_SESSION_TTL_SECONDS,
                now,
            ),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    response = jsonify(
        session_token=session_token,
        wallet_address=wallet_address,
        expires_in_seconds=STAFF_SESSION_TTL_SECONDS,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@api.post("/api/staff/logout")
def staff_logout():
    """Revoke the current browser's short-lived staff session."""
    token_hash = bearer_session_hash()
    if token_hash is None:
        return jsonify(error="Staff sign-in is required"), 401
    db = get_db()
    db.execute("DELETE FROM staff_sessions WHERE token_hash = ?", (token_hash,))
    db.commit()
    return jsonify(message="Staff session ended")


@api.post("/api/staff/scan")
def verify_staff_qr():
    """Resolve an opaque QR token and return attendee details only to signed-in staff."""
    token_hash = bearer_session_hash()
    if token_hash is None:
        return jsonify(error="Staff sign-in is required"), 401
    data = request.get_json(silent=True)
    token = data.get("qr_token", "") if isinstance(data, dict) else ""
    if not isinstance(token, str) or not 20 <= len(token) <= 200:
        return jsonify(error="QR token is invalid or unknown"), 404

    db = get_db()
    now = int(time.time())
    session = db.execute(
        "SELECT wallet_address, expires_at FROM staff_sessions WHERE token_hash = ?",
        (token_hash,),
    ).fetchone()
    if session is None or now >= session["expires_at"]:
        db.execute("DELETE FROM staff_sessions WHERE token_hash = ?", (token_hash,))
        db.commit()
        return jsonify(error="Staff session is invalid or expired"), 401

    try:
        authorized = is_staff_authorized(
            session["wallet_address"],
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)
    if not authorized:
        db.execute("DELETE FROM staff_sessions WHERE token_hash = ?", (token_hash,))
        db.commit()
        return jsonify(error="This wallet is no longer authorized for staff check-in"), 403

    row = db.execute(
        "SELECT tickets.ticket_id, tickets.event_id, tickets.purchaser_wallet_address, "
        "tickets.attendee_name, tickets.attendee_email, tickets.claim_status, "
        "events.title AS event_title, events.event_date, events.location "
        "FROM tickets JOIN events ON events.event_id = tickets.event_id "
        "WHERE tickets.qr_token_hash = ?",
        (hashlib.sha256(token.encode("utf-8")).hexdigest(),),
    ).fetchone()
    if row is None:
        return jsonify(error="QR token is invalid or unknown"), 404
    if row["claim_status"] != "claimed" or not row["attendee_name"] or not row["attendee_email"]:
        return jsonify(error="This ticket has not been claimed"), 409

    try:
        chain_ticket = read_ticket_from_chain(
            row["ticket_id"],
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
        sale = read_event_purchase_info(
            row["event_id"],
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)

    if chain_ticket is None or sale is None:
        return jsonify(error="Ticket or event was not found on the configured contract"), 404
    if (
        chain_ticket["event_id"] != int(row["event_id"])
        or chain_ticket["purchaser"].lower() != row["purchaser_wallet_address"].lower()
    ):
        return jsonify(error="SQLite and blockchain ticket records do not match"), 409
    if chain_ticket["used"]:
        return jsonify(error="This ticket has already been checked in"), 409

    # Do not return the email, QR hash, token, claim code, or OTP to the scanner.
    response = jsonify(
        valid=True,
        ticket_id=row["ticket_id"],
        event_id=row["event_id"],
        event_title=row["event_title"],
        event_date=row["event_date"],
        event_location=row["location"],
        attendee_name=row["attendee_name"],
        check_in_status="not_checked_in",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@api.get("/tickets/<ticket_id>")
def get_ticket(ticket_id):
    numeric_id = parse_id(ticket_id)
    if numeric_id is None:
        return jsonify(error="Ticket ID must be a decimal uint256"), 400

    db = get_db()
    row = db.execute(
        "SELECT tickets.ticket_id, tickets.event_id, tickets.purchaser_wallet_address, "
        "tickets.attendee_name, tickets.attendee_email, tickets.claim_status, "
        "tickets.check_in_status, tickets.created_at, events.title AS event_title "
        "FROM tickets JOIN events ON events.event_id = tickets.event_id "
        "WHERE tickets.ticket_id = ?",
        (str(numeric_id),),
    ).fetchone()
    if row is None:
        return jsonify(error="Ticket not found in the database"), 404

    try:
        chain_ticket = read_ticket_from_chain(
            numeric_id,
            current_app.config["BLOCKCHAIN_RPC_URL"],
            current_app.config["TICKETING_CONTRACT_ADDRESS"],
            current_app.config["BLOCKCHAIN_CHAIN_ID"],
        )
    except (BlockchainUnavailable, WrongChainError) as error:
        return transaction_error_response(error)
    if chain_ticket is None:
        return jsonify(error="Ticket not found on the blockchain"), 404

    if (
        chain_ticket["event_id"] != int(row["event_id"])
        or chain_ticket["purchaser"].lower()
        != row["purchaser_wallet_address"].lower()
    ):
        return jsonify(error="Database and blockchain ticket records do not match"), 409

    check_in_status = "checked_in" if chain_ticket["used"] else "not_checked_in"
    db.execute(
        "UPDATE tickets SET check_in_status = ?, contract_checked_at = CURRENT_TIMESTAMP "
        "WHERE ticket_id = ?",
        (check_in_status, str(numeric_id)),
    )
    db.commit()

    # Attendee names/emails are deliberately excluded from this public endpoint.
    return jsonify(
        ticket_id=row["ticket_id"],
        event_id=row["event_id"],
        event_title=row["event_title"],
        purchaser_wallet_address=row["purchaser_wallet_address"],
        claim_status=row["claim_status"],
        attendee_claimed=row["attendee_email"] is not None,
        check_in_status=check_in_status,
        contract_verified=True,
        created_at=row["created_at"],
    )
