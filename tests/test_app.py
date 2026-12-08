"""Tests for SQLite setup, transaction verification routes, and safe output."""

import base64
import hashlib
import hmac
import io
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from eth_account import Account
from eth_account.messages import encode_defunct

from app import create_app
from app.blockchain import (
    BlockchainUnavailable,
    FailedTransactionError,
    InvalidPurchaseTransaction,
    TransactionNotFoundError,
    TransactionPendingError,
    WrongChainError,
    WrongContractError,
)
from app.database import get_db
from app.routes import event_metadata_message


PURCHASER = "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266"
CONTRACT = "0x5fbdb2315678afecb367f032d93f642f64180aa3"
PURCHASE_HASH = "0x" + "ab" * 32


def verified_purchase(ticket_ids=("301", "302"), transaction_hash=PURCHASE_HASH):
    return {
        "transaction_hash": transaction_hash,
        "chain_id": 31337,
        "contract_address": CONTRACT,
        "event_id": "101",
        "purchaser_wallet_address": PURCHASER,
        "quantity": len(ticket_ids),
        "total_paid_wei": str(50_000_000_000_000_000 * len(ticket_ids)),
        "block_number": 12,
        "tickets": [
            {"ticket_id": ticket_id, "log_index": 4 + index * 2}
            for index, ticket_id in enumerate(ticket_ids)
        ],
    }


class FlaskBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        database_path = Path(self.temp_dir.name) / "test.sqlite3"
        self.app = create_app(
            {
                "TESTING": True,
                "DATABASE": str(database_path),
                "BLOCKCHAIN_RPC_URL": "http://127.0.0.1:8545",
                "BLOCKCHAIN_CHAIN_ID": 31337,
                "TICKETING_CONTRACT_ADDRESS": CONTRACT,
                "OTP_HASH_SECRET": "unit-test-secret-that-is-not-used-outside-tests",
            }
        )
        self.client = self.app.test_client()
        result = self.app.test_cli_runner().invoke(args=["init-db"])
        self.assertEqual(result.exit_code, 0, result.output)

    def tearDown(self):
        self.temp_dir.cleanup()

    def add_event(self):
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO events (event_id, title, description, event_date, location) "
                "VALUES (?, ?, ?, ?, ?)",
                ("101", "Campus Concert", "Music on campus", "2026-12-20", "Main Hall"),
            )
            db.commit()

    def add_event_and_ticket(self):
        self.add_event()
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO tickets (ticket_id, event_id, purchaser_wallet_address, "
                "attendee_name, attendee_email, ticket_source) VALUES (?, ?, ?, ?, ?, 'legacy')",
                ("1001", "101", PURCHASER, "Alex Student", "alex@example.edu"),
            )
            db.commit()

    def test_init_command_creates_tables_and_enables_foreign_keys(self):
        with self.app.app_context():
            db = get_db()
            names = {
                row[0]
                for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            self.assertTrue({
                "events", "tickets", "purchase_transactions", "otp_challenges",
                "staff_auth_challenges", "staff_sessions",
                "organizer_auth_challenges", "organizer_sessions",
            }.issubset(names))
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
            columns = {row[1]: row for row in db.execute("PRAGMA table_info(tickets)")}
            self.assertEqual(columns["attendee_name"][3], 0)
            self.assertEqual(columns["attendee_email"][3], 0)
            self.assertIn("claim_code_hash", columns)
            self.assertIn("qr_token_hash", columns)

    @patch("app.routes.read_event_purchase_info")
    def test_database_accepts_full_uint256_ids_as_decimal_text(self, read_sale):
        largest_uint256 = str(2**256 - 1)
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO events (event_id, title, event_date, location) VALUES (?, ?, ?, ?)",
                (largest_uint256, "Large ID event", "2026-12-20", "Main Hall"),
            )
            db.commit()

        read_sale.return_value = {"tickets_sold": "0"}
        response = self.client.get(f"/events/{largest_uint256}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["event_id"], largest_uint256)

    def test_database_constraints_enforce_unique_ids_and_event_foreign_key(self):
        self.add_event_and_ticket()
        with self.app.app_context():
            db = get_db()
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(
                    "INSERT INTO events (event_id, title, event_date, location) VALUES (?, ?, ?, ?)",
                    ("101", "Duplicate", "2026-12-21", "Other Hall"),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(
                    "INSERT INTO tickets (ticket_id, event_id, purchaser_wallet_address) "
                    "VALUES (?, ?, ?)",
                    ("1002", "missing", PURCHASER),
                )

    @patch("app.routes.read_event_purchase_info")
    @patch("app.routes.read_event_ids_from_chain", return_value=["101"])
    def test_event_list_and_details(self, _read_ids, read_sale):
        self.add_event()
        read_sale.side_effect = lambda event_id, *_args: (
            {"tickets_sold": "0"} if event_id == 101 else None
        )
        self.assertEqual(self.client.get("/events").json[0]["title"], "Campus Concert")
        self.assertEqual(self.client.get("/events/101").json["location"], "Main Hall")
        self.assertEqual(self.client.get("/events/999").status_code, 404)
        self.assertEqual(self.client.get("/events/not-a-number").status_code, 400)

    @patch("app.routes.read_event_purchase_info", return_value={"tickets_sold": "0"})
    def test_active_event_without_sqlite_metadata_is_not_presented_as_valid(self, _read_sale):
        details = self.client.get("/events/101")
        purchase_info = self.client.get("/events/101/purchase-info")
        for response in (details, purchase_info):
            self.assertEqual(response.status_code, 409)
            self.assertEqual(
                response.json["error"], "On-chain event metadata is missing from SQLite"
            )

    @patch("app.routes.read_event_purchase_info")
    def test_event_purchase_info_comes_from_the_contract(self, read_info):
        self.add_event()
        read_info.return_value = {
            "ticket_price_wei": "50000000000000000",
            "max_capacity": "100",
            "tickets_sold": "12",
            "tickets_available": "88",
        }
        response = self.client.get("/events/101/purchase-info")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["ticket_price_wei"], "50000000000000000")
        self.assertEqual(response.json["tickets_available"], "88")
        read_info.assert_called_once_with(101, "http://127.0.0.1:8545", CONTRACT, 31337)

    @patch("app.routes.read_ticket_from_chain")
    def test_public_ticket_route_does_not_return_attendee_personal_data(self, read_ticket):
        self.add_event_and_ticket()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": True}
        response = self.client.get("/tickets/1001")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["check_in_status"], "checked_in")
        self.assertTrue(response.json["attendee_claimed"])
        self.assertNotIn("attendee_name", response.json)
        self.assertNotIn("attendee_email", response.json)

    @patch("app.routes.read_ticket_from_chain", return_value=None)
    def test_historical_ticket_record_is_preserved_but_not_validated_by_current_chain(self, _read_ticket):
        self.add_event_and_ticket()
        response = self.client.get("/tickets/1001")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json["error"], "Ticket not found on the blockchain")
        with self.app.app_context():
            ticket = get_db().execute(
                "SELECT ticket_id, attendee_name FROM tickets WHERE ticket_id = '1001'"
            ).fetchone()
            self.assertEqual(tuple(ticket), ("1001", "Alex Student"))

    def test_root_page_and_local_ethers_asset_are_available(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="staff-scanner-panel"', page.get_data(as_text=True))
        self.assertIn('id="manual-qr-token"', page.get_data(as_text=True))
        vendor_response = self.client.get("/vendor/ethers.umd.min.js")
        self.assertEqual(vendor_response.status_code, 200)
        self.assertIn("javascript", vendor_response.content_type)
        vendor_response.close()
        scanner_response = self.client.get("/vendor/zxing-browser.min.js")
        self.assertEqual(scanner_response.status_code, 200)
        self.assertIn("javascript", scanner_response.content_type)
        scanner_response.close()

    @patch("app.routes.verify_event_creation_transaction")
    def test_event_metadata_requires_organizer_signature_and_verified_tx(self, verify_event):
        account = Account.create()
        tx_hash = "0x" + "cd" * 32
        verify_event.return_value = {
            "transaction_hash": tx_hash,
            "chain_id": 31337,
            "contract_address": CONTRACT,
            "event_id": "202",
            "organizer_wallet_address": account.address,
            "ticket_price_wei": "100000000000000000",
            "max_capacity": "40",
            "block_number": 18,
        }
        message = event_metadata_message(
            tx_hash, "202", "Study Night", "Quiet study event", "2026-12-22", "Library"
        )
        signature = Account.sign_message(encode_defunct(text=message), account.key).signature.hex()
        response = self.client.post(
            "/api/events/verify-creation",
            json={
                "transaction_hash": tx_hash,
                "title": "Study Night",
                "description": "Quiet study event",
                "event_date": "2026-12-22",
                "location": "Library",
                "metadata_signature": signature,
            },
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["event"]["event_id"], "202")

    def test_metadata_signature_is_not_accepted_from_another_wallet(self):
        account = Account.create()
        other = Account.create()
        tx_hash = "0x" + "de" * 32
        message = event_metadata_message(
            tx_hash, "202", "Study Night", "", "2026-12-22", "Library"
        )
        signature = Account.sign_message(encode_defunct(text=message), other.key).signature.hex()
        with patch("app.routes.verify_event_creation_transaction") as verify_event:
            verify_event.return_value = {
                "event_id": "202",
                "organizer_wallet_address": account.address,
            }
            response = self.client.post(
                "/api/events/verify-creation",
                json={
                    "transaction_hash": tx_hash,
                    "title": "Study Night",
                    "description": "",
                    "event_date": "2026-12-22",
                    "location": "Library",
                    "metadata_signature": signature,
                },
            )
        self.assertEqual(response.status_code, 403)

    @patch("app.routes.verify_purchase_transaction")
    def test_successful_multi_ticket_purchase_is_recorded_without_attendee_details(
        self, verify_purchase
    ):
        self.add_event()
        verify_purchase.return_value = verified_purchase()
        response = self.client.post(
            "/api/purchases/verify", json={"transaction_hash": PURCHASE_HASH}
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["ticket_ids"], ["301", "302"])
        with self.app.app_context():
            db = get_db()
            purchase = db.execute("SELECT * FROM purchase_transactions").fetchone()
            tickets = db.execute("SELECT * FROM tickets ORDER BY ticket_id").fetchall()
            self.assertEqual(purchase["quantity"], 2)
            self.assertEqual(purchase["total_paid_wei"], "100000000000000000")
            self.assertEqual(len(tickets), 2)
            self.assertTrue(all(row["attendee_name"] is None for row in tickets))
            self.assertTrue(all(row["attendee_email"] is None for row in tickets))
            self.assertTrue(all(row["claim_status"] == "unclaimed" for row in tickets))
            self.assertTrue(all(row["purchase_transaction_hash"] == PURCHASE_HASH for row in tickets))

    @patch("app.routes.verify_purchase_transaction")
    def test_duplicate_purchase_verification_is_idempotent(self, verify_purchase):
        self.add_event()
        verify_purchase.return_value = verified_purchase()
        first = self.client.post("/api/purchases/verify", json={"transaction_hash": PURCHASE_HASH})
        second = self.client.post("/api/purchases/verify", json={"transaction_hash": PURCHASE_HASH})

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json["already_processed"])
        self.assertEqual(second.json["ticket_ids"], ["301", "302"])
        verify_purchase.assert_called_once()

    def test_failed_pending_wrong_chain_wrong_contract_and_unknown_transactions(self):
        self.add_event()
        scenarios = [
            (FailedTransactionError("failed"), 422),
            (TransactionPendingError("pending"), 202),
            (WrongChainError("wrong chain"), 409),
            (WrongContractError("wrong contract"), 409),
            (TransactionNotFoundError("not found"), 404),
            (InvalidPurchaseTransaction("not a purchase"), 422),
            (BlockchainUnavailable("offline"), 503),
        ]
        for error, expected_status in scenarios:
            with self.subTest(error=type(error).__name__):
                with patch("app.routes.verify_purchase_transaction", side_effect=error):
                    response = self.client.post(
                        "/api/purchases/verify", json={"transaction_hash": PURCHASE_HASH}
                    )
                self.assertEqual(response.status_code, expected_status)
        with self.app.app_context():
            db = get_db()
            self.assertEqual(db.execute("SELECT count(*) FROM purchase_transactions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], 0)

    def test_duplicate_ticket_id_rolls_back_the_entire_purchase(self):
        self.add_event_and_ticket()
        purchase = verified_purchase(ticket_ids=("1001", "1002"))
        with patch("app.routes.verify_purchase_transaction", return_value=purchase):
            response = self.client.post(
                "/api/purchases/verify", json={"transaction_hash": PURCHASE_HASH}
            )
        self.assertEqual(response.status_code, 409)
        with self.app.app_context():
            db = get_db()
            self.assertEqual(db.execute("SELECT count(*) FROM purchase_transactions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], 1)

    def test_purchase_with_invalid_hash_or_missing_event_is_rejected(self):
        self.assertEqual(
            self.client.post("/api/purchases/verify", json={"transaction_hash": "bad"}).status_code,
            400,
        )
        with patch("app.routes.verify_purchase_transaction", return_value=verified_purchase()):
            response = self.client.post(
                "/api/purchases/verify", json={"transaction_hash": PURCHASE_HASH}
            )
        self.assertEqual(response.status_code, 409)

    def add_claimable_ticket(self, ticket_id="501", claim_code="claim-code-for-ticket-501"):
        self.add_event()
        with self.app.app_context():
            db = get_db()
            code_hash = hashlib.sha256(claim_code.encode()).hexdigest()
            db.execute(
                "INSERT INTO tickets (ticket_id, event_id, purchaser_wallet_address, "
                "claim_code_hash, ticket_source) VALUES (?, '101', ?, ?, 'legacy')",
                (ticket_id, PURCHASER, code_hash),
            )
            db.commit()
        return ticket_id, claim_code

    def request_otp(self, ticket_id, claim_code, name="Attendee One", email="attendee@example.edu"):
        return self.client.post(
            "/api/claims/request-otp",
            json={
                "ticket_id": ticket_id,
                "claim_code": claim_code,
                "attendee_name": name,
                "attendee_email": email,
            },
        )

    def verify_otp(self, ticket_id, otp, name="Attendee One", email="attendee@example.edu"):
        return self.client.post(
            "/api/claims/verify-otp",
            json={"ticket_id": ticket_id, "otp": otp, "attendee_name": name, "attendee_email": email},
        )

    @patch("app.routes.read_ticket_from_chain")
    def test_claim_code_is_required_and_ticket_must_match_chain(self, read_ticket):
        ticket_id, code = self.add_claimable_ticket()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": False}
        with patch("app.routes.secrets.randbelow", return_value=123456), redirect_stdout(io.StringIO()) as output:
            bad = self.request_otp(ticket_id, "wrong-claim-code-000")
            self.assertEqual(bad.status_code, 202)
            self.assertEqual(output.getvalue(), "")
            read_ticket.return_value = {"event_id": 999, "purchaser": PURCHASER, "used": False}
            mismatch = self.request_otp(ticket_id, code)
        self.assertEqual(mismatch.json, bad.json)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT count(*) FROM otp_challenges").fetchone()[0], 0)

    @patch("app.routes.read_ticket_from_chain")
    def test_successful_claim_stores_personal_data_offchain_and_qr_hash_only(self, read_ticket):
        ticket_id, code = self.add_claimable_ticket()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": False}
        with patch("app.routes.secrets.randbelow", return_value=123456), redirect_stdout(io.StringIO()) as output:
            response = self.request_otp(ticket_id, code, "Private Attendee", "private@example.edu")
        self.assertEqual(response.status_code, 202)
        self.assertIn("123456", output.getvalue())
        self.assertNotIn("Private Attendee", output.getvalue())
        self.assertNotIn("private@example.edu", output.getvalue())
        with self.app.app_context():
            db = get_db()
            challenge = db.execute("SELECT * FROM otp_challenges WHERE ticket_id = ?", (ticket_id,)).fetchone()
            self.assertNotIn("123456", challenge["otp_hash"])
            self.assertNotIn("private@example.edu", str(dict(challenge)))
        with patch("app.routes.secrets.token_urlsafe", return_value="opaque-random-qr-token"):
            response = self.verify_otp(ticket_id, "123456", "Private Attendee", "private@example.edu")
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(response.json["qr_code"].startswith("data:image/svg+xml;base64,"))
        self.assertEqual(response.json["qr_token"], "opaque-random-qr-token")
        svg = base64.b64decode(response.json["qr_code"].split(",", 1)[1]).decode()
        self.assertIn("<svg", svg)
        self.assertNotIn("Private Attendee", svg)
        self.assertNotIn("private@example.edu", svg)
        with self.app.app_context():
            db = get_db()
            row = db.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            self.assertEqual(row["claim_status"], "claimed")
            self.assertEqual(row["attendee_name"], "Private Attendee")
            self.assertEqual(row["attendee_email"], "private@example.edu")
            self.assertEqual(len(row["qr_token_hash"]), 64)
            self.assertEqual(row["qr_token_hash"], hashlib.sha256(b"opaque-random-qr-token").hexdigest())
            self.assertEqual(db.execute("SELECT count(*) FROM otp_challenges").fetchone()[0], 0)
        repeated = self.verify_otp(ticket_id, "123456", "Private Attendee", "private@example.edu")
        self.assertNotEqual(repeated.status_code, 200)

    @patch("app.routes.read_ticket_from_chain")
    def test_invalid_otp_uses_attempt_limit(self, read_ticket):
        ticket_id, code = self.add_claimable_ticket()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": False}
        with patch("app.routes.secrets.randbelow", return_value=123456), redirect_stdout(io.StringIO()):
            self.request_otp(ticket_id, code)
        for _ in range(5):
            self.assertEqual(self.verify_otp(ticket_id, "000000").status_code, 400)
        self.assertEqual(self.verify_otp(ticket_id, "123456").status_code, 400)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT attempts_used FROM otp_challenges").fetchone()[0], 5)

    @patch("app.routes.read_ticket_from_chain")
    def test_expired_otp_and_resend_throttling_invalidate_old_code(self, read_ticket):
        ticket_id, code = self.add_claimable_ticket()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": False}
        values = iter((111111, 222222))
        with patch("app.routes.secrets.randbelow", side_effect=lambda _limit: next(values)), redirect_stdout(io.StringIO()):
            self.request_otp(ticket_id, code)
            with self.app.app_context():
                db = get_db()
                original_hash = db.execute("SELECT otp_hash FROM otp_challenges").fetchone()[0]
            self.request_otp(ticket_id, code)
            with self.app.app_context():
                self.assertEqual(get_db().execute("SELECT otp_hash FROM otp_challenges").fetchone()[0], original_hash)
                get_db().execute("UPDATE otp_challenges SET requested_at = requested_at - 61")
                get_db().commit()
            self.request_otp(ticket_id, code)
        self.assertEqual(self.verify_otp(ticket_id, "111111").status_code, 400)
        self.assertEqual(self.verify_otp(ticket_id, "222222").status_code, 200)

    @patch("app.routes.read_ticket_from_chain")
    def test_expired_otp_is_rejected(self, read_ticket):
        ticket_id, code = self.add_claimable_ticket()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": False}
        with patch("app.routes.secrets.randbelow", return_value=123456), redirect_stdout(io.StringIO()):
            self.request_otp(ticket_id, code)
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE otp_challenges SET expires_at = 0")
            db.commit()
        self.assertEqual(self.verify_otp(ticket_id, "123456").status_code, 400)

    @patch("app.routes.read_ticket_from_chain")
    def test_already_claimed_ticket_cannot_request_another_otp(self, read_ticket):
        ticket_id, code = self.add_claimable_ticket()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": False}
        with patch("app.routes.secrets.randbelow", return_value=123456), redirect_stdout(io.StringIO()):
            self.request_otp(ticket_id, code)
        self.assertEqual(self.verify_otp(ticket_id, "123456").status_code, 200)
        response = self.request_otp(ticket_id, code, "Another Person", "another@example.edu")
        self.assertEqual(response.status_code, 202)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT count(*) FROM otp_challenges").fetchone()[0], 0)

    @patch("app.routes.read_ticket_from_chain")
    def test_concurrent_otp_submissions_claim_ticket_only_once(self, read_ticket):
        ticket_id, code = self.add_claimable_ticket()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": False}
        with patch("app.routes.secrets.randbelow", return_value=123456), redirect_stdout(io.StringIO()):
            self.request_otp(ticket_id, code)
        barrier = threading.Barrier(2)

        def submit():
            client = self.app.test_client()
            barrier.wait()
            return client.post(
                "/api/claims/verify-otp",
                json={"ticket_id": ticket_id, "otp": "123456", "attendee_name": "Attendee One", "attendee_email": "attendee@example.edu"},
            ).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            statuses = sorted(executor.map(lambda _index: submit(), range(2)))
        self.assertEqual(statuses.count(200), 1)
        self.assertEqual(statuses.count(400), 1)

    @patch("app.routes.verify_purchase_transaction")
    def test_claim_codes_require_purchaser_signature_and_are_hash_only(self, verify_purchase):
        self.add_event()
        purchase = verified_purchase(ticket_ids=("301", "302"))
        verify_purchase.return_value = purchase
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO purchase_transactions (transaction_hash, chain_id, contract_address, event_id, "
                "purchaser_wallet_address, quantity, total_paid_wei, block_number) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (PURCHASE_HASH, 31337, CONTRACT, "101", PURCHASER, 2, "100000000000000000", 12),
            )
            for ticket in purchase["tickets"]:
                db.execute(
                    "INSERT INTO tickets (ticket_id,event_id,purchaser_wallet_address,purchase_transaction_hash,"
                    "purchase_log_index,ticket_source) VALUES (?,?,?,?,?,'purchase')",
                    (ticket["ticket_id"], "101", PURCHASER, PURCHASE_HASH, ticket["log_index"]),
                )
            db.commit()
        purchaser = Account.create()
        purchase["purchaser_wallet_address"] = purchaser.address
        with self.app.app_context():
            db = get_db()
            db.execute("UPDATE purchase_transactions SET purchaser_wallet_address = ?", (purchaser.address,))
            db.execute("UPDATE tickets SET purchaser_wallet_address = ?", (purchaser.address,))
            db.commit()
        from app.routes import claim_codes_message
        message = claim_codes_message(PURCHASE_HASH, 31337, CONTRACT)
        signature = Account.sign_message(encode_defunct(text=message), purchaser.key).signature.hex()
        with patch("app.routes.verify_purchase_transaction", return_value=purchase):
            response = self.client.post("/api/purchases/claim-codes", json={"transaction_hash": PURCHASE_HASH, "signature": signature})
        self.assertEqual(response.status_code, 200, response.json)
        codes = response.json["claim_codes"]
        self.assertEqual(len(codes), 2)
        self.assertNotEqual(codes[0]["claim_code"], codes[1]["claim_code"])
        with self.app.app_context():
            hashes = [row[0] for row in get_db().execute("SELECT claim_code_hash FROM tickets ORDER BY ticket_id")]
            self.assertEqual(hashes, [hashlib.sha256(item["claim_code"].encode()).hexdigest() for item in codes])
            self.assertTrue(all(item["claim_code"] not in " ".join(hashes) for item in codes))
        other = Account.create()
        bad_signature = Account.sign_message(encode_defunct(text=message), other.key).signature.hex()
        with patch("app.routes.verify_purchase_transaction", return_value=purchase):
            self.assertEqual(self.client.post("/api/purchases/claim-codes", json={"transaction_hash": PURCHASE_HASH, "signature": bad_signature}).status_code, 403)

    def test_public_ticket_lookup_never_returns_claim_code_or_qr_hash(self):
        self.add_claimable_ticket()
        with patch("app.routes.read_ticket_from_chain", return_value={"event_id": 101, "purchaser": PURCHASER, "used": False}):
            response = self.client.get("/tickets/501")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("claim_code_hash", response.json)
        self.assertNotIn("qr_token_hash", response.json)

    @patch("app.routes.read_ticket_from_chain")
    def test_qr_tokens_are_unique_and_only_hashes_are_stored(self, read_ticket):
        first_id, first_code = self.add_claimable_ticket("601", "first-claim-code-for-ticket-601")
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO tickets (ticket_id, event_id, purchaser_wallet_address, claim_code_hash, ticket_source) "
                "VALUES (?, '101', ?, ?, 'legacy')",
                ("602", PURCHASER, hashlib.sha256(b"second-claim-code-for-ticket-602").hexdigest()),
            )
            db.commit()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": False}
        generated_tokens = iter(("unique-qr-token-one", "unique-qr-token-two"))
        with patch("app.routes.secrets.randbelow", side_effect=(222222, 333333)), redirect_stdout(io.StringIO()):
            self.request_otp(first_id, first_code)
            with patch("app.routes.secrets.token_urlsafe", side_effect=lambda _size: next(generated_tokens)):
                first = self.verify_otp(first_id, "222222")
            self.request_otp("602", "second-claim-code-for-ticket-602")
            with patch("app.routes.secrets.token_urlsafe", side_effect=lambda _size: next(generated_tokens)):
                second = self.verify_otp("602", "333333")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        with self.app.app_context():
            hashes = [row[0] for row in get_db().execute(
                "SELECT qr_token_hash FROM tickets WHERE ticket_id IN ('601','602') ORDER BY ticket_id"
            )]
        self.assertEqual(hashes, [
            hashlib.sha256(b"unique-qr-token-one").hexdigest(),
            hashlib.sha256(b"unique-qr-token-two").hexdigest(),
        ])
        self.assertEqual(len(set(hashes)), 2)
        self.assertEqual(first.json["qr_token"], "unique-qr-token-one")
        self.assertEqual(second.json["qr_token"], "unique-qr-token-two")

    def add_claimed_qr_ticket(self, ticket_id="801", token="qr-token-for-staff-test-801"):
        self.add_event()
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO tickets (ticket_id, event_id, purchaser_wallet_address, attendee_name, "
                "attendee_email, claim_status, qr_token_hash, ticket_source) "
                "VALUES (?, '101', ?, 'Jordan Attendee', 'jordan@example.edu', 'claimed', ?, 'legacy')",
                (ticket_id, PURCHASER, hashlib.sha256(token.encode()).hexdigest()),
            )
            db.commit()
        return token

    def sign_in_staff(self, account=None, authorized=True):
        account = account or Account.create()
        challenge = self.client.post("/api/staff/challenge", json={}).json
        signature = Account.sign_message(
            encode_defunct(text=challenge["message"]), account.key
        ).signature.hex()
        with patch("app.routes.is_staff_authorized", return_value=authorized):
            response = self.client.post(
                "/api/staff/verify-wallet",
                json={"challenge": challenge["challenge"], "signature": signature},
            )
        return account, challenge, response

    @staticmethod
    def staff_headers(session_token):
        return {"Authorization": f"Bearer {session_token}"}

    def organizer_challenge_and_signature(self, account=None):
        account = account or Account.create()
        challenge = self.client.post("/api/organizer/challenge", json={}).json
        signature = Account.sign_message(
            encode_defunct(text=challenge["message"]), account.key
        ).signature.hex()
        return account, challenge, signature

    def sign_in_organizer(self, account=None, owner=None, extra_data=None):
        account, challenge, signature = self.organizer_challenge_and_signature(account)
        data = {"challenge": challenge["challenge"], "signature": signature}
        if extra_data:
            data.update(extra_data)
        with patch(
            "app.routes.read_organizer_from_chain",
            return_value=owner or account.address,
        ):
            response = self.client.post("/api/organizer/verify-wallet", json=data)
        return account, challenge, signature, response

    @staticmethod
    def organizer_headers(session_token):
        return {"Authorization": f"Bearer {session_token}"}

    def organizer_api_login(self):
        owner = Account.create()
        _account, _challenge, _signature, login = self.sign_in_organizer(
            account=owner, owner=owner.address
        )
        self.assertEqual(login.status_code, 200, login.json)
        return owner, login.json["session_token"]

    def test_organizer_event_list_rejects_missing_invalid_and_expired_sessions(self):
        self.assertEqual(self.client.get("/api/organizer/events").status_code, 401)
        invalid = self.client.get(
            "/api/organizer/events",
            headers=self.organizer_headers("not-an-organizer-session"),
        )
        self.assertEqual(invalid.status_code, 401)

        expired_token = "expired-event-list-token"
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO organizer_sessions (token_hash, wallet_address, expires_at, created_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    hashlib.sha256(expired_token.encode()).hexdigest(),
                    PURCHASER,
                    int(time.time()) - 1,
                    int(time.time()) - 601,
                ),
            )
            db.commit()
        expired = self.client.get(
            "/api/organizer/events", headers=self.organizer_headers(expired_token)
        )
        self.assertEqual(expired.status_code, 401)

    def test_organizer_event_list_returns_contract_events_and_public_metadata(self):
        self.add_event()
        owner, token = self.organizer_api_login()
        sale = {
            "ticket_price_wei": "25000000000000000",
            "max_capacity": "40",
            "tickets_sold": "12",
            "tickets_available": "28",
        }
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_ids_from_chain", return_value=["101"]),
            patch("app.routes.read_event_purchase_info", return_value=sale),
        ):
            response = self.client.get(
                "/api/organizer/events", headers=self.organizer_headers(token)
            )
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(
            response.json,
            [
                {
                    "event_id": "101",
                    "title": "Campus Concert",
                    "description": "Music on campus",
                    "event_date": "2026-12-20",
                    "location": "Main Hall",
                    "ticket_price_wei": "25000000000000000",
                    "maximum_capacity": "40",
                    "tickets_sold": "12",
                    "remaining_capacity": "28",
                }
            ],
        )
        self.assertNotIn("attendee_name", str(response.json))
        self.assertNotIn("attendee_email", str(response.json))
        self.assertNotIn("claim_code_hash", str(response.json))
        self.assertNotIn("qr_token_hash", str(response.json))

    def test_organizer_and_public_event_lists_preserve_but_hide_historical_events(self):
        self.add_event()
        self.add_second_event()
        owner, token = self.organizer_api_login()
        sale = {
            "ticket_price_wei": "1", "max_capacity": "5",
            "tickets_sold": "0", "tickets_available": "5",
        }
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_ids_from_chain", return_value=["202"]),
            patch("app.routes.read_event_purchase_info", return_value=sale),
        ):
            public = self.client.get("/events")
            organizer = self.client.get(
                "/api/organizer/events", headers=self.organizer_headers(token)
            )
        self.assertEqual([row["event_id"] for row in public.json], ["202"])
        self.assertEqual([row["event_id"] for row in organizer.json], ["202"])
        with self.app.app_context():
            self.assertEqual(
                get_db().execute("SELECT count(*) FROM events WHERE event_id = '101'").fetchone()[0],
                1,
            )

    def test_active_chain_event_without_sqlite_metadata_returns_clear_error(self):
        owner, token = self.organizer_api_login()
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_ids_from_chain", return_value=["101"]),
        ):
            response = self.client.get(
                "/api/organizer/events", headers=self.organizer_headers(token)
            )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["error"], "On-chain event metadata is missing from SQLite")

    def test_organizer_event_list_fails_safely_on_chain_or_metadata_mismatch(self):
        self.add_event()
        owner, token = self.organizer_api_login()
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_ids_from_chain", side_effect=BlockchainUnavailable("offline")),
        ):
            unavailable = self.client.get(
                "/api/organizer/events", headers=self.organizer_headers(token)
            )
        self.assertEqual(unavailable.status_code, 503)

        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_ids_from_chain", return_value=["999"]),
        ):
            mismatch = self.client.get(
                "/api/organizer/events", headers=self.organizer_headers(token)
            )
        self.assertEqual(mismatch.status_code, 409)

    def test_organizer_event_edit_requires_session(self):
        self.add_event()
        response = self.client.patch(
            "/api/organizer/events/101", json={"title": "Updated title"}
        )
        self.assertEqual(response.status_code, 401)

    def test_organizer_event_edit_updates_only_offchain_display_fields(self):
        self.add_event()
        owner, token = self.organizer_api_login()
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch(
                "app.routes.read_event_purchase_info",
                return_value={"ticket_price_wei": "1", "max_capacity": "5", "tickets_sold": "0", "tickets_available": "5"},
            ) as read_sale,
        ):
            response = self.client.patch(
                "/api/organizer/events/101",
                headers=self.organizer_headers(token),
                json={
                    "title": "Updated Concert",
                    "description": "New details",
                    "event_date": "2027-01-10",
                    "location": "Auditorium",
                },
            )
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(
            response.json["event"],
            {
                "event_id": "101",
                "title": "Updated Concert",
                "description": "New details",
                "event_date": "2027-01-10",
                "location": "Auditorium",
            },
        )
        read_sale.assert_called_once()
        with self.app.app_context():
            row = get_db().execute(
                "SELECT title, description, event_date, location FROM events WHERE event_id = '101'"
            ).fetchone()
            self.assertEqual(tuple(row), ("Updated Concert", "New details", "2027-01-10", "Auditorium"))

    def test_organizer_event_edit_rejects_missing_event_and_bad_payloads(self):
        self.add_event()
        owner, token = self.organizer_api_login()
        headers = self.organizer_headers(token)
        with patch("app.routes.read_organizer_from_chain", return_value=owner.address):
            missing = self.client.patch(
                "/api/organizer/events/999", headers=headers, json={"title": "New title"}
            )
            self.assertEqual(missing.status_code, 404)

            bad_payloads = [
                {},
                {"title": "   "},
                {"title": ""},
                {"event_date": "not-a-date"},
                {"location": "  "},
                {"title": "Valid", "unexpected": "field"},
                {"ticket_price_wei": "1"},
                {"maximum_capacity": 10},
                {"tickets_sold": 0},
            ]
            for payload in bad_payloads:
                with self.subTest(payload=payload):
                    response = self.client.patch(
                        "/api/organizer/events/101", headers=headers, json=payload
                    )
                    self.assertEqual(response.status_code, 400)

            malformed = self.client.patch(
                "/api/organizer/events/101",
                headers={**headers, "Content-Type": "application/json"},
                data="{not json",
            )
            self.assertEqual(malformed.status_code, 400)

            invalid_id = self.client.patch(
                "/api/organizer/events/not-an-id", headers=headers, json={"title": "Valid"}
            )
            self.assertEqual(invalid_id.status_code, 400)

    def test_organizer_event_edit_requires_matching_onchain_event(self):
        self.add_event()
        owner, token = self.organizer_api_login()
        headers = self.organizer_headers(token)
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_purchase_info", return_value=None),
        ):
            missing_on_chain = self.client.patch(
                "/api/organizer/events/101", headers=headers, json={"title": "Changed"}
            )
        self.assertEqual(missing_on_chain.status_code, 409)

        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch(
                "app.routes.read_event_purchase_info",
                side_effect=BlockchainUnavailable("offline"),
            ),
        ):
            unavailable = self.client.patch(
                "/api/organizer/events/101", headers=headers, json={"title": "Changed"}
            )
        self.assertEqual(unavailable.status_code, 503)

        with self.app.app_context():
            title = get_db().execute(
                "SELECT title FROM events WHERE event_id = '101'"
            ).fetchone()[0]
        self.assertEqual(title, "Campus Concert")

    def test_buyer_and_staff_credentials_cannot_access_organizer_event_apis(self):
        self.add_event()
        buyer_attempt = self.client.get(
            "/api/organizer/events?wallet_address=" + PURCHASER
        )
        self.assertEqual(buyer_attempt.status_code, 401)

        staff_wallet, _challenge, staff_login = self.sign_in_staff()
        self.assertEqual(staff_login.status_code, 200)
        staff_token = staff_login.json["session_token"]
        for method, path, kwargs in [
            (self.client.get, "/api/organizer/events", {}),
            (self.client.patch, "/api/organizer/events/101", {"json": {"title": "Nope"}}),
        ]:
            with self.subTest(path=path):
                response = method(
                    path, headers=self.organizer_headers(staff_token), **kwargs
                )
                self.assertEqual(response.status_code, 401)

    def add_report_ticket(
        self, ticket_id, event_id="101", *, claim_status="unclaimed",
        attendee_name=None, attendee_email=None, check_in_status="unknown",
        claim_code_hash=None, qr_token_hash=None,
    ):
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO tickets (ticket_id, event_id, purchaser_wallet_address, "
                "attendee_name, attendee_email, claim_status, check_in_status, "
                "claim_code_hash, qr_token_hash, ticket_source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'legacy')",
                (
                    str(ticket_id), str(event_id), PURCHASER, attendee_name,
                    attendee_email, claim_status, check_in_status,
                    claim_code_hash, qr_token_hash,
                ),
            )
            db.commit()

    def add_verified_purchase(self, event_id, transaction_number, quantity, total_paid_wei):
        transaction_hash = "0x" + f"{transaction_number:064x}"
        ticket_ids = tuple(str(transaction_number * 100 + index) for index in range(quantity))
        purchase = verified_purchase(ticket_ids=ticket_ids, transaction_hash=transaction_hash)
        purchase.update(
            event_id=str(event_id),
            quantity=quantity,
            total_paid_wei=str(total_paid_wei),
        )
        with patch("app.routes.verify_purchase_transaction", return_value=purchase):
            response = self.client.post(
                "/api/purchases/verify", json={"transaction_hash": transaction_hash}
            )
        self.assertEqual(response.status_code, 201, response.json)
        return transaction_hash, ticket_ids

    def add_second_event(self):
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO events (event_id, title, description, event_date, location) "
                "VALUES (?, ?, ?, ?, ?)",
                ("202", "Second event", "Details", "2026-12-21", "Other Hall"),
            )
            db.commit()

    def request_organizer_revenue(self, owner, token, path, chain_event_ids=None):
        if chain_event_ids is None:
            with self.app.app_context():
                chain_event_ids = [
                    row[0] for row in get_db().execute("SELECT event_id FROM events")
                ]
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_ids_from_chain", return_value=chain_event_ids),
        ):
            return self.client.get(path, headers=self.organizer_headers(token))

    def test_organizer_revenue_rejects_missing_invalid_expired_staff_and_buyer_access(self):
        self.add_event()
        paths = ["/api/organizer/revenue", "/api/organizer/events/101/revenue"]
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(
                self.client.get(
                    path, headers=self.organizer_headers("invalid-revenue-token")
                ).status_code,
                401,
            )

        expired_token = "expired-revenue-token"
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO organizer_sessions (token_hash, wallet_address, expires_at, created_at) "
                "VALUES (?, ?, ?, ?)",
                (hashlib.sha256(expired_token.encode()).hexdigest(), PURCHASER,
                 int(time.time()) - 1, int(time.time()) - 601),
            )
            db.commit()
        for path in paths:
            self.assertEqual(
                self.client.get(path, headers=self.organizer_headers(expired_token)).status_code,
                401,
            )

        for path in paths:
            self.assertEqual(
                self.client.get(path + "?wallet_address=" + PURCHASER).status_code, 401
            )
        _staff, _challenge, staff_login = self.sign_in_staff()
        self.assertEqual(staff_login.status_code, 200)
        staff_token = staff_login.json["session_token"]
        for path in paths:
            self.assertEqual(
                self.client.get(path, headers=self.organizer_headers(staff_token)).status_code,
                401,
            )

    def test_organizer_revenue_aggregates_verified_purchases_exactly_and_excludes_complimentary(self):
        self.add_event()
        self.add_second_event()
        large_wei = 2**255 + 123456789
        self.add_verified_purchase("101", 11, 2, large_wei)
        self.add_verified_purchase("101", 12, 1, 17)
        self.add_verified_purchase("202", 13, 1, large_wei)
        # Complimentary tickets have no purchase transaction and must not count.
        self.add_report_ticket("9991", "101")
        owner, token = self.organizer_api_login()

        response = self.request_organizer_revenue(owner, token, "/api/organizer/revenue")
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(
            response.json,
            {
                "total_gross_revenue_wei": str(2 * large_wei + 17),
                "total_paid_tickets": 4,
                "total_verified_purchases": 3,
                "excluded_historical_purchase_count": 0,
                "historical_purchase_exclusion_note": (
                    "Purchases for event IDs absent from the current contract are excluded."
                ),
                "events": [
                    {
                        "event_id": "101",
                        "event_title": "Campus Concert",
                        "gross_revenue_wei": str(large_wei + 17),
                        "paid_ticket_quantity": 3,
                        "verified_purchase_count": 2,
                    },
                    {
                        "event_id": "202",
                        "event_title": "Second event",
                        "gross_revenue_wei": str(large_wei),
                        "paid_ticket_quantity": 1,
                        "verified_purchase_count": 1,
                    },
                ],
            },
        )
        self.assertEqual(response.headers["Cache-Control"], "no-store")

        event_response = self.request_organizer_revenue(
            owner, token, "/api/organizer/events/101/revenue"
        )
        self.assertEqual(event_response.status_code, 200, event_response.json)
        self.assertEqual(
            event_response.json,
            {
                "event_id": "101",
                "event_title": "Campus Concert",
                "gross_revenue_wei": str(large_wei + 17),
                "paid_ticket_quantity": 3,
                "verified_purchase_count": 2,
            },
        )

        # Attendee data and authorization secrets never appear in financial reports.
        with self.app.app_context():
            db = get_db()
            db.execute(
                "UPDATE tickets SET attendee_name = 'Private Attendee', "
                "attendee_email = 'private@example.edu', claim_status = 'claimed', "
                "claim_code_hash = ?, qr_token_hash = ? WHERE ticket_id = ?",
                ("a" * 64, "b" * 64, "1100"),
            )
            db.commit()
        response_with_pii = self.request_organizer_revenue(
            owner, token, "/api/organizer/revenue"
        )
        serialized = response_with_pii.get_data(as_text=True)
        for private_value in (
            "Private Attendee", "private@example.edu", "claim_code_hash",
            "qr_token_hash", "a" * 64, "b" * 64, token, "otp",
        ):
            self.assertNotIn(private_value, serialized)

    def test_organizer_revenue_empty_history_and_event_validation(self):
        self.add_event()
        owner, token = self.organizer_api_login()
        overall = self.request_organizer_revenue(owner, token, "/api/organizer/revenue")
        self.assertEqual(overall.status_code, 200)
        self.assertEqual(overall.json["total_gross_revenue_wei"], "0")
        self.assertEqual(overall.json["total_paid_tickets"], 0)
        self.assertEqual(overall.json["total_verified_purchases"], 0)
        self.assertEqual(overall.json["events"][0]["gross_revenue_wei"], "0")

        malformed = self.request_organizer_revenue(
            owner, token, "/api/organizer/events/not-an-id/revenue"
        )
        nonexistent = self.request_organizer_revenue(
            owner, token, "/api/organizer/events/999/revenue"
        )
        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(nonexistent.status_code, 404)

    def test_organizer_revenue_rejects_inconsistent_amounts_and_quantities(self):
        self.add_event()
        transaction_hash, _ticket_ids = self.add_verified_purchase("101", 21, 1, 100)
        owner, token = self.organizer_api_login()
        with self.app.app_context():
            get_db().execute(
                "UPDATE purchase_transactions SET total_paid_wei = '00100' WHERE transaction_hash = ?",
                (transaction_hash,),
            )
            get_db().commit()
        bad_amount = self.request_organizer_revenue(owner, token, "/api/organizer/revenue")
        self.assertEqual(bad_amount.status_code, 409)

        with self.app.app_context():
            get_db().execute(
                "UPDATE purchase_transactions SET total_paid_wei = '100', quantity = 2 "
                "WHERE transaction_hash = ?",
                (transaction_hash,),
            )
            get_db().commit()
        bad_quantity = self.request_organizer_revenue(
            owner, token, "/api/organizer/events/101/revenue"
        )
        self.assertEqual(bad_quantity.status_code, 409)

    def test_revenue_excludes_historical_purchase_and_reports_exclusion(self):
        self.add_event()
        self.add_second_event()
        self.add_verified_purchase("101", 41, 1, 100)
        self.add_verified_purchase("202", 42, 2, 250)
        owner, token = self.organizer_api_login()
        response = self.request_organizer_revenue(
            owner, token, "/api/organizer/revenue", chain_event_ids=["202"]
        )
        self.assertEqual(
            response.status_code, 200, response.json
        )
        self.assertEqual(response.json["total_gross_revenue_wei"], "250")
        self.assertEqual(response.json["total_paid_tickets"], 2)
        self.assertEqual(response.json["total_verified_purchases"], 1)
        self.assertEqual(response.json["excluded_historical_purchase_count"], 1)
        self.assertIn("absent from the current contract", response.json["historical_purchase_exclusion_note"])
        self.assertEqual([row["event_id"] for row in response.json["events"]], ["202"])

        event_revenue = self.request_organizer_revenue(
            owner, token, "/api/organizer/events/202/revenue", chain_event_ids=["202"]
        )
        self.assertEqual(event_revenue.status_code, 200, event_revenue.json)
        self.assertEqual(event_revenue.json["gross_revenue_wei"], "250")
        self.assertEqual(event_revenue.json["paid_ticket_quantity"], 2)
        self.assertEqual(event_revenue.json["verified_purchase_count"], 1)
        self.assertEqual(
            self.request_organizer_revenue(
                owner, token, "/api/organizer/events/101/revenue", chain_event_ids=["202"]
            ).status_code,
            404,
        )

        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT count(*) FROM purchase_transactions").fetchone()[0], 2)

    def test_organizer_staff_roster_requires_organizer_session(self):
        self.assertEqual(self.client.get("/api/organizer/staff").status_code, 401)
        self.assertEqual(
            self.client.get(
                "/api/organizer/staff",
                headers=self.organizer_headers("invalid-staff-roster-token"),
            ).status_code,
            401,
        )

        expired_token = "expired-staff-roster-token"
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO organizer_sessions (token_hash, wallet_address, expires_at, created_at) "
                "VALUES (?, ?, ?, ?)",
                (hashlib.sha256(expired_token.encode()).hexdigest(), PURCHASER,
                 int(time.time()) - 1, int(time.time()) - 601),
            )
            db.commit()
        self.assertEqual(
            self.client.get(
                "/api/organizer/staff",
                headers=self.organizer_headers(expired_token),
            ).status_code,
            401,
        )

        _staff, _challenge, staff_login = self.sign_in_staff()
        self.assertEqual(staff_login.status_code, 200)
        self.assertEqual(
            self.client.get(
                "/api/organizer/staff",
                headers=self.organizer_headers(staff_login.json["session_token"]),
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.get(
                "/api/organizer/staff?wallet_address=" + PURCHASER
            ).status_code,
            401,
        )

    def test_organizer_staff_roster_returns_chain_verified_wallets_only(self):
        owner, token = self.organizer_api_login()
        staff_wallets = [Account.create().address, Account.create().address]
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_authorized_staff_from_chain", return_value=staff_wallets),
        ):
            response = self.client.get(
                "/api/organizer/staff", headers=self.organizer_headers(token)
            )
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json, {"staff_wallets": staff_wallets})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        serialized = response.get_data(as_text=True)
        self.assertNotIn(token, serialized)
        self.assertNotIn("session_token", serialized)
        self.assertNotIn("challenge", serialized)

    def test_organizer_staff_roster_fails_safely_when_rpc_is_unavailable(self):
        owner, token = self.organizer_api_login()
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch(
                "app.routes.read_authorized_staff_from_chain",
                side_effect=BlockchainUnavailable("offline"),
            ),
        ):
            response = self.client.get(
                "/api/organizer/staff", headers=self.organizer_headers(token)
            )
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(token, response.get_data(as_text=True))

    def test_organizer_checkin_history_requires_organizer_session(self):
        self.add_event()
        paths = [
            "/api/organizer/check-ins",
            "/api/organizer/events/101/check-ins",
        ]
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(
                self.client.get(
                    path, headers=self.organizer_headers("invalid-checkin-history-token")
                ).status_code,
                401,
            )

        expired_token = "expired-checkin-history-token"
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO organizer_sessions (token_hash, wallet_address, expires_at, created_at) "
                "VALUES (?, ?, ?, ?)",
                (hashlib.sha256(expired_token.encode()).hexdigest(), PURCHASER,
                 int(time.time()) - 1, int(time.time()) - 601),
            )
            db.commit()
        for path in paths:
            self.assertEqual(
                self.client.get(path, headers=self.organizer_headers(expired_token)).status_code,
                401,
            )

        _staff, _challenge, staff_login = self.sign_in_staff()
        self.assertEqual(staff_login.status_code, 200)
        for path in paths:
            self.assertEqual(
                self.client.get(
                    path,
                    headers=self.organizer_headers(staff_login.json["session_token"]),
                ).status_code,
                401,
            )

    def test_organizer_checkin_history_returns_minimal_chain_records(self):
        self.add_event()
        owner, token = self.organizer_api_login()
        record = {
            "event_id": "101",
            "ticket_id": "1001",
            "staff_wallet_address": Account.create().address,
            "transaction_hash": "0x" + "ab" * 32,
            "block_number": 99,
            "block_timestamp": "2026-12-06T12:00:00Z",
        }
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch(
                "app.routes.read_event_purchase_info",
                return_value={"tickets_available": "5"},
            ),
            patch("app.routes.read_check_in_history_from_chain", return_value=[record]) as history,
        ):
            all_events = self.client.get(
                "/api/organizer/check-ins", headers=self.organizer_headers(token)
            )
            one_event = self.client.get(
                "/api/organizer/events/101/check-ins",
                headers=self.organizer_headers(token),
            )

        self.assertEqual(all_events.status_code, 200, all_events.json)
        self.assertEqual(all_events.json, {"check_ins": [record]})
        history.assert_any_call(
            "http://127.0.0.1:8545", CONTRACT, 31337
        )
        self.assertEqual(one_event.status_code, 200, one_event.json)
        self.assertEqual(one_event.json, {"event_id": "101", "check_ins": [record]})
        history.assert_any_call(
            "http://127.0.0.1:8545", CONTRACT, 31337, event_id=101
        )
        self.assertEqual(one_event.headers["Cache-Control"], "no-store")
        for response in (all_events, one_event):
            serialized = response.get_data(as_text=True)
            for forbidden in (
                token, "session_token", "challenge", "qr_token", "qr_token_hash",
                "claim_code", "otp", "attendee_name", "attendee_email",
            ):
                self.assertNotIn(forbidden, serialized)

    def test_organizer_event_checkin_history_rejects_unknown_or_invalid_event(self):
        owner, token = self.organizer_api_login()
        with patch("app.routes.read_organizer_from_chain", return_value=owner.address):
            invalid = self.client.get(
                "/api/organizer/events/not-an-id/check-ins",
                headers=self.organizer_headers(token),
            )
            missing = self.client.get(
                "/api/organizer/events/999/check-ins",
                headers=self.organizer_headers(token),
            )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(missing.status_code, 404)

    def test_organizer_checkin_history_rpc_failure_returns_safe_error(self):
        self.add_event()
        owner, token = self.organizer_api_login()
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch(
                "app.routes.read_check_in_history_from_chain",
                side_effect=BlockchainUnavailable("RPC offline"),
            ),
        ):
            response = self.client.get(
                "/api/organizer/check-ins", headers=self.organizer_headers(token)
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json, {"error": "Blockchain verification is unavailable"})

    def test_organizer_attendee_report_rejects_missing_invalid_and_expired_sessions(self):
        self.add_event()
        self.assertEqual(
            self.client.get("/api/organizer/events/101/attendees").status_code,
            401,
        )
        invalid = self.client.get(
            "/api/organizer/events/101/attendees",
            headers=self.organizer_headers("invalid-report-token"),
        )
        self.assertEqual(invalid.status_code, 401)

        expired_token = "expired-report-token"
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO organizer_sessions (token_hash, wallet_address, expires_at, created_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    hashlib.sha256(expired_token.encode()).hexdigest(), PURCHASER,
                    int(time.time()) - 1, int(time.time()) - 601,
                ),
            )
            db.commit()
        expired = self.client.get(
            "/api/organizer/events/101/attendees",
            headers=self.organizer_headers(expired_token),
        )
        self.assertEqual(expired.status_code, 401)

    def test_organizer_attendee_report_returns_claimed_pii_and_chain_checkin_only(self):
        self.add_event()
        self.add_report_ticket(
            "1001", claim_status="claimed", attendee_name="Jordan Attendee",
            attendee_email="jordan@example.edu", check_in_status="checked_in",
            claim_code_hash="a" * 64, qr_token_hash="b" * 64,
        )
        self.add_report_ticket("1002", check_in_status="checked_in")
        # A second event proves that a report cannot leak another event's tickets.
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO events (event_id, title, event_date, location) VALUES (?, ?, ?, ?)",
                ("202", "Other event", "2026-12-21", "Other Hall"),
            )
            db.commit()
        self.add_report_ticket("2001", "202", claim_status="claimed",
                               attendee_name="Other Person", attendee_email="other@example.edu")

        owner, token = self.organizer_api_login()
        sale_calls = []
        ticket_calls = []

        def sale_for(event_id, *_args):
            sale_calls.append(event_id)
            return {
                "ticket_price_wei": "1", "max_capacity": "10",
                "tickets_sold": "2", "tickets_available": "8",
            }

        def ticket_from_chain(ticket_id, *_args):
            ticket_calls.append(str(ticket_id))
            return {
                "1001": {"event_id": 101, "purchaser": PURCHASER, "used": False},
                "1002": {"event_id": 101, "purchaser": PURCHASER, "used": True},
            }.get(str(ticket_id))

        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_purchase_info", side_effect=sale_for),
            patch("app.routes.read_ticket_from_chain", side_effect=ticket_from_chain),
        ):
            response = self.client.get(
                "/api/organizer/events/101/attendees",
                headers=self.organizer_headers(token),
            )

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(sale_calls, [101])
        self.assertEqual(ticket_calls, ["1001", "1002"])
        self.assertEqual(
            response.json["summary"],
            {
                "total_tickets_sold": 2,
                "claimed_tickets": 1,
                "checked_in_tickets": 1,
                "not_checked_in_tickets": 1,
            },
        )
        self.assertEqual(len(response.json["tickets"]), 2)
        claimed, unclaimed = response.json["tickets"]
        self.assertEqual(claimed["attendee_name"], "Jordan Attendee")
        self.assertEqual(claimed["attendee_email"], "jordan@example.edu")
        self.assertEqual(claimed["check_in_status"], "not_checked_in")
        self.assertIsNone(unclaimed["attendee_name"])
        self.assertIsNone(unclaimed["attendee_email"])
        self.assertEqual(unclaimed["check_in_status"], "checked_in")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        serialized = response.get_data(as_text=True)
        for forbidden in ("a" * 64, "b" * 64, "claim_code_hash", "qr_token_hash",
                          "otp", token):
            self.assertNotIn(forbidden, serialized)
        self.assertNotIn("Other Person", serialized)
        self.assertNotIn("other@example.edu", serialized)

    def test_organizer_attendee_report_rejects_buyer_and_staff_sessions(self):
        self.add_event()
        # A wallet address alone, and a valid staff token, are not organizer sessions.
        buyer = self.client.get(
            "/api/organizer/events/101/attendees?wallet_address=" + PURCHASER
        )
        self.assertEqual(buyer.status_code, 401)
        _staff, _challenge, staff_login = self.sign_in_staff()
        self.assertEqual(staff_login.status_code, 200)
        response = self.client.get(
            "/api/organizer/events/101/attendees",
            headers=self.organizer_headers(staff_login.json["session_token"]),
        )
        self.assertEqual(response.status_code, 401)

    def test_organizer_attendee_report_rejects_missing_event_and_invalid_id(self):
        owner, token = self.organizer_api_login()
        headers = self.organizer_headers(token)
        with patch("app.routes.read_organizer_from_chain", return_value=owner.address):
            invalid_id = self.client.get(
                "/api/organizer/events/not-an-id/attendees", headers=headers
            )
            missing = self.client.get(
                "/api/organizer/events/999/attendees", headers=headers
            )
        self.assertEqual(invalid_id.status_code, 400)
        self.assertEqual(missing.status_code, 404)

    def test_organizer_attendee_report_fails_closed_on_chain_mismatch_or_rpc_failure(self):
        self.add_event()
        self.add_report_ticket("1001")
        owner, token = self.organizer_api_login()
        headers = self.organizer_headers(token)
        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_purchase_info", return_value={"tickets_sold": "1"}),
            patch("app.routes.read_ticket_from_chain", side_effect=BlockchainUnavailable("offline")),
        ):
            unavailable = self.client.get(
                "/api/organizer/events/101/attendees", headers=headers
            )
        self.assertEqual(unavailable.status_code, 503)

        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_purchase_info", return_value={"tickets_sold": "1"}),
            patch("app.routes.read_ticket_from_chain", return_value={
                "event_id": 999, "purchaser": PURCHASER, "used": False,
            }),
        ):
            mismatch = self.client.get(
                "/api/organizer/events/101/attendees", headers=headers
            )
        self.assertEqual(mismatch.status_code, 409)

        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_purchase_info", side_effect=BlockchainUnavailable("offline")),
        ):
            sale_unavailable = self.client.get(
                "/api/organizer/events/101/attendees", headers=headers
            )
        self.assertEqual(sale_unavailable.status_code, 503)

        with (
            patch("app.routes.read_organizer_from_chain", return_value=owner.address),
            patch("app.routes.read_event_purchase_info", return_value={"tickets_sold": "2"}),
        ):
            count_mismatch = self.client.get(
                "/api/organizer/events/101/attendees", headers=headers
            )
        self.assertEqual(count_mismatch.status_code, 409)

    def test_organizer_challenge_is_short_lived_no_store_and_hash_only(self):
        response = self.client.post("/api/organizer/challenge", json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["expires_in_seconds"], 120)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        challenge = response.json["challenge"]
        challenge_hash = hashlib.sha256(challenge.encode()).hexdigest()
        with self.app.app_context():
            rows = get_db().execute(
                "SELECT challenge_hash FROM organizer_auth_challenges"
            ).fetchall()
        self.assertEqual([row["challenge_hash"] for row in rows], [challenge_hash])
        self.assertNotIn(challenge, str(rows))

    def test_contract_organizer_can_sign_in_and_only_session_hash_is_stored(self):
        owner = Account.create()
        _account, challenge, _signature, response = self.sign_in_organizer(
            account=owner, owner=owner.address
        )
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["wallet_address"].lower(), owner.address.lower())
        self.assertEqual(response.json["expires_in_seconds"], 600)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("organizer authentication", challenge["message"])
        self.assertIn("Chain ID: 31337", challenge["message"])
        self.assertIn(f"Contract: {CONTRACT.lower()}", challenge["message"])
        self.assertIn(challenge["challenge"], challenge["message"])

        raw_token = response.json["session_token"]
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        with self.app.app_context():
            db = get_db()
            session = db.execute("SELECT * FROM organizer_sessions").fetchone()
            self.assertEqual(session["token_hash"], token_hash)
            self.assertNotEqual(session["token_hash"], raw_token)
            self.assertEqual(session["wallet_address"].lower(), owner.address.lower())
            self.assertEqual(
                db.execute("SELECT count(*) FROM organizer_auth_challenges").fetchone()[0], 0
            )
            challenge_hash = hashlib.sha256(challenge["challenge"].encode()).hexdigest()
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM organizer_auth_challenges WHERE challenge_hash = ?",
                    (challenge_hash,),
                ).fetchone()
            )

        with patch("app.routes.read_organizer_from_chain", return_value=owner.address):
            session_status = self.client.get(
                "/api/organizer/session", headers=self.organizer_headers(raw_token)
            )
        self.assertEqual(session_status.status_code, 200)
        self.assertTrue(session_status.json["authenticated"])
        self.assertEqual(session_status.json["wallet_address"].lower(), owner.address.lower())

    def test_non_owner_and_browser_supplied_wallet_are_rejected(self):
        owner = Account.create()
        attacker = Account.create()
        _account, _challenge, _signature, response = self.sign_in_organizer(
            account=attacker,
            owner=owner.address,
            extra_data={"wallet_address": owner.address},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json["error"], "This wallet is not the contract organizer"
        )
        with self.app.app_context():
            self.assertEqual(
                get_db().execute("SELECT count(*) FROM organizer_sessions").fetchone()[0], 0
            )

    def test_expired_organizer_challenge_is_rejected(self):
        _account, challenge, signature = self.organizer_challenge_and_signature()
        with patch("app.routes.time.time", return_value=int(time.time()) + 121):
            response = self.client.post(
                "/api/organizer/verify-wallet",
                json={"challenge": challenge["challenge"], "signature": signature},
            )
        self.assertEqual(response.status_code, 401)

    def test_organizer_challenge_is_single_use(self):
        owner = Account.create()
        _account, challenge, signature = self.organizer_challenge_and_signature(owner)
        data = {"challenge": challenge["challenge"], "signature": signature}
        with patch("app.routes.read_organizer_from_chain", return_value=owner.address):
            first = self.client.post("/api/organizer/verify-wallet", json=data)
            replay = self.client.post("/api/organizer/verify-wallet", json=data)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 401)

    def test_invalid_organizer_signature_consumes_challenge(self):
        _account, challenge, _signature = self.organizer_challenge_and_signature()
        response = self.client.post(
            "/api/organizer/verify-wallet",
            json={"challenge": challenge["challenge"], "signature": "not-a-signature"},
        )
        self.assertEqual(response.status_code, 401)
        replay = self.client.post(
            "/api/organizer/verify-wallet",
            json={"challenge": challenge["challenge"], "signature": "not-a-signature"},
        )
        self.assertEqual(replay.status_code, 401)

    def test_missing_organizer_signature_consumes_challenge(self):
        challenge = self.client.post("/api/organizer/challenge", json={}).json
        response = self.client.post(
            "/api/organizer/verify-wallet", json={"challenge": challenge["challenge"]}
        )
        self.assertEqual(response.status_code, 400)
        replay = self.client.post(
            "/api/organizer/verify-wallet",
            json={"challenge": challenge["challenge"], "signature": "anything"},
        )
        self.assertEqual(replay.status_code, 401)

    def test_organizer_session_requires_valid_unexpired_bearer_token(self):
        self.assertEqual(self.client.get("/api/organizer/session").status_code, 401)
        self.assertEqual(
            self.client.get(
                "/api/organizer/session",
                headers=self.organizer_headers("unknown-organizer-token"),
            ).status_code,
            401,
        )

        expired_token = "expired-organizer-token"
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO organizer_sessions (token_hash, wallet_address, expires_at, created_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    hashlib.sha256(expired_token.encode()).hexdigest(),
                    PURCHASER,
                    int(time.time()) - 1,
                    int(time.time()) - 601,
                ),
            )
            db.commit()
        response = self.client.get(
            "/api/organizer/session", headers=self.organizer_headers(expired_token)
        )
        self.assertEqual(response.status_code, 401)
        with self.app.app_context():
            self.assertEqual(
                get_db().execute("SELECT count(*) FROM organizer_sessions").fetchone()[0], 0
            )

    def test_organizer_session_is_revoked_when_contract_owner_changes(self):
        owner = Account.create()
        _account, _challenge, _signature, login = self.sign_in_organizer(
            account=owner, owner=owner.address
        )
        self.assertEqual(login.status_code, 200)
        changed_owner = Account.create()
        with patch("app.routes.read_organizer_from_chain", return_value=changed_owner.address):
            response = self.client.get(
                "/api/organizer/session",
                headers=self.organizer_headers(login.json["session_token"]),
            )
        self.assertEqual(response.status_code, 403)
        with self.app.app_context():
            self.assertEqual(
                get_db().execute("SELECT count(*) FROM organizer_sessions").fetchone()[0], 0
            )

    def test_organizer_authentication_fails_closed_when_chain_is_unavailable(self):
        owner = Account.create()
        _account, challenge, signature = self.organizer_challenge_and_signature(owner)
        with patch(
            "app.routes.read_organizer_from_chain",
            side_effect=BlockchainUnavailable("offline"),
        ):
            response = self.client.post(
                "/api/organizer/verify-wallet",
                json={"challenge": challenge["challenge"], "signature": signature},
            )
        self.assertEqual(response.status_code, 503)
        with self.app.app_context():
            self.assertEqual(
                get_db().execute("SELECT count(*) FROM organizer_sessions").fetchone()[0], 0
            )

    def test_organizer_session_fails_closed_when_chain_is_unavailable(self):
        owner = Account.create()
        _account, _challenge, _signature, login = self.sign_in_organizer(
            account=owner, owner=owner.address
        )
        with patch(
            "app.routes.read_organizer_from_chain",
            side_effect=BlockchainUnavailable("offline"),
        ):
            response = self.client.get(
                "/api/organizer/session",
                headers=self.organizer_headers(login.json["session_token"]),
            )
        self.assertEqual(response.status_code, 503)

    def test_organizer_logout_revokes_bearer_session(self):
        owner = Account.create()
        _account, _challenge, _signature, login = self.sign_in_organizer(
            account=owner, owner=owner.address
        )
        token = login.json["session_token"]
        logout = self.client.post(
            "/api/organizer/logout", headers=self.organizer_headers(token)
        )
        self.assertEqual(logout.status_code, 200)
        status = self.client.get(
            "/api/organizer/session", headers=self.organizer_headers(token)
        )
        self.assertEqual(status.status_code, 401)

    def test_staff_challenge_requires_authorized_wallet_and_is_single_use(self):
        wallet, challenge, denied = self.sign_in_staff(authorized=False)
        self.assertEqual(denied.status_code, 403)
        replay = self.client.post(
            "/api/staff/verify-wallet",
            json={
                "challenge": challenge["challenge"],
                "signature": Account.sign_message(
                    encode_defunct(text=challenge["message"]), wallet.key
                ).signature.hex(),
            },
        )
        self.assertEqual(replay.status_code, 401)

        approved_wallet, _challenge, approved = self.sign_in_staff(authorized=True)
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.json["wallet_address"], approved_wallet.address)
        with self.app.app_context():
            token_hash = hashlib.sha256(approved.json["session_token"].encode()).hexdigest()
            stored = get_db().execute(
                "SELECT token_hash, wallet_address FROM staff_sessions"
            ).fetchone()
            self.assertEqual(stored["token_hash"], token_hash)
            self.assertEqual(stored["wallet_address"], approved_wallet.address)

    def test_expired_staff_challenge_is_rejected(self):
        account = Account.create()
        challenge = self.client.post("/api/staff/challenge", json={}).json
        signature = Account.sign_message(
            encode_defunct(text=challenge["message"]), account.key
        ).signature.hex()
        with patch("app.routes.time.time", return_value=time.time() + 121):
            response = self.client.post(
                "/api/staff/verify-wallet",
                json={"challenge": challenge["challenge"], "signature": signature},
            )
        self.assertEqual(response.status_code, 401)

    def test_wallet_address_in_plain_request_is_not_staff_authentication(self):
        token = "known-qr-token-for-unauthenticated-request"
        self.add_claimed_qr_ticket(token=token)
        response = self.client.post(
            "/api/staff/scan",
            json={"qr_token": token, "wallet_address": PURCHASER},
        )
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("attendee_name", response.json)

    @patch("app.routes.read_event_purchase_info")
    @patch("app.routes.read_ticket_from_chain")
    @patch("app.routes.is_staff_authorized", return_value=True)
    def test_valid_qr_returns_minimal_attendee_details_to_signed_in_staff(
        self, _authorized, read_ticket, read_event
    ):
        token = self.add_claimed_qr_ticket()
        _wallet, _challenge, login = self.sign_in_staff()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": False}
        read_event.return_value = {"tickets_available": "10"}
        response = self.client.post(
            "/api/staff/scan",
            headers=self.staff_headers(login.json["session_token"]),
            json={"qr_token": token},
        )
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["ticket_id"], "801")
        self.assertEqual(response.json["attendee_name"], "Jordan Attendee")
        self.assertEqual(response.json["event_title"], "Campus Concert")
        self.assertNotIn("attendee_email", response.json)
        self.assertNotIn("qr_token_hash", response.json)
        self.assertNotIn("claim_code_hash", response.json)
        self.assertNotIn(token, str(response.json))

    @patch("app.routes.is_staff_authorized", return_value=True)
    def test_invalid_qr_token_is_rejected(self, _authorized):
        token = self.add_claimed_qr_ticket()
        _wallet, _challenge, login = self.sign_in_staff()
        response = self.client.post(
            "/api/staff/scan",
            headers=self.staff_headers(login.json["session_token"]),
            json={"qr_token": "different-unknown-qr-token-value"},
        )
        self.assertEqual(response.status_code, 404)
        self.assertNotIn(token, str(response.json))

    @patch("app.routes.read_event_purchase_info", return_value=None)
    @patch("app.routes.read_ticket_from_chain", return_value=None)
    @patch("app.routes.is_staff_authorized", return_value=True)
    def test_stale_ticket_qr_is_rejected_even_when_sqlite_record_exists(
        self, _authorized, _read_ticket, _read_event
    ):
        token = self.add_claimed_qr_ticket()
        _wallet, _challenge, login = self.sign_in_staff()
        response = self.client.post(
            "/api/staff/scan",
            headers=self.staff_headers(login.json["session_token"]),
            json={"qr_token": token},
        )
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("valid", response.json)

    @patch("app.routes.is_staff_authorized", return_value=True)
    def test_unclaimed_ticket_with_qr_hash_is_rejected(self, _authorized):
        token = "qr-token-for-an-unclaimed-ticket-100"
        self.add_event()
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO tickets (ticket_id,event_id,purchaser_wallet_address,qr_token_hash) "
                "VALUES ('802','101',?,?)",
                (PURCHASER, hashlib.sha256(token.encode()).hexdigest()),
            )
            db.commit()
        _wallet, _challenge, login = self.sign_in_staff()
        response = self.client.post(
            "/api/staff/scan",
            headers=self.staff_headers(login.json["session_token"]),
            json={"qr_token": token},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("not been claimed", response.json["error"])

    @patch("app.routes.read_event_purchase_info")
    @patch("app.routes.read_ticket_from_chain")
    @patch("app.routes.is_staff_authorized", return_value=True)
    def test_already_used_ticket_is_rejected(self, _authorized, read_ticket, read_event):
        token = self.add_claimed_qr_ticket()
        _wallet, _challenge, login = self.sign_in_staff()
        read_ticket.return_value = {"event_id": 101, "purchaser": PURCHASER, "used": True}
        read_event.return_value = {"tickets_available": "10"}
        response = self.client.post(
            "/api/staff/scan",
            headers=self.staff_headers(login.json["session_token"]),
            json={"qr_token": token},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("already been checked in", response.json["error"])

    @patch("app.routes.read_event_purchase_info", return_value={"tickets_available": "10"})
    @patch("app.routes.read_ticket_from_chain")
    @patch("app.routes.is_staff_authorized", return_value=True)
    def test_ticket_database_blockchain_mismatch_is_rejected(self, _authorized, read_ticket, _read_event):
        token = self.add_claimed_qr_ticket()
        _wallet, _challenge, login = self.sign_in_staff()
        read_ticket.return_value = {"event_id": 999, "purchaser": PURCHASER, "used": False}
        response = self.client.post(
            "/api/staff/scan",
            headers=self.staff_headers(login.json["session_token"]),
            json={"qr_token": token},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("do not match", response.json["error"])

    @patch("app.routes.is_staff_authorized", return_value=False)
    def test_removed_staff_wallet_cannot_scan_and_session_is_revoked(self, _authorized):
        token = self.add_claimed_qr_ticket()
        _wallet, _challenge, login = self.sign_in_staff(authorized=True)
        response = self.client.post(
            "/api/staff/scan",
            headers=self.staff_headers(login.json["session_token"]),
            json={"qr_token": token},
        )
        self.assertEqual(response.status_code, 403)
        with self.app.app_context():
            self.assertEqual(get_db().execute("SELECT count(*) FROM staff_sessions").fetchone()[0], 0)

    @patch("app.routes.read_ticket_from_chain", side_effect=BlockchainUnavailable("offline"))
    @patch("app.routes.is_staff_authorized", return_value=True)
    def test_blockchain_unavailable_fails_closed_for_qr_scan(self, _authorized, _read_ticket):
        token = self.add_claimed_qr_ticket()
        _wallet, _challenge, login = self.sign_in_staff()
        response = self.client.post(
            "/api/staff/scan",
            headers=self.staff_headers(login.json["session_token"]),
            json={"qr_token": token},
        )
        self.assertEqual(response.status_code, 503)


class PhaseThreeMigrationTests(unittest.TestCase):
    def test_migration_preserves_existing_event_and_ticket_records(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "phase3.sqlite3"
            connection = sqlite3.connect(database_path)
            connection.executescript(
                """
                CREATE TABLE events (
                    event_id TEXT PRIMARY KEY NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    event_date TEXT NOT NULL,
                    location TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE tickets (
                    ticket_id TEXT PRIMARY KEY NOT NULL,
                    event_id TEXT NOT NULL,
                    purchaser_wallet_address TEXT NOT NULL,
                    attendee_name TEXT NOT NULL,
                    attendee_email TEXT NOT NULL,
                    claim_status TEXT NOT NULL DEFAULT 'unclaimed',
                    check_in_status TEXT NOT NULL DEFAULT 'unknown',
                    contract_checked_at TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (event_id) REFERENCES events(event_id) ON UPDATE CASCADE ON DELETE RESTRICT
                );
                CREATE INDEX idx_events_date ON events(event_date);
                CREATE INDEX idx_tickets_event ON tickets(event_id);
                INSERT INTO events (event_id, title, description, event_date, location)
                    VALUES ('77', 'Existing Event', 'Keep this description', '2026-12-30', 'Hall A');
                INSERT INTO tickets (ticket_id, event_id, purchaser_wallet_address,
                    attendee_name, attendee_email, claim_status, check_in_status)
                    VALUES ('88', '77', '0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266',
                    'Existing Attendee', 'keep@example.edu', 'unclaimed', 'unknown');
                """
            )
            connection.close()

            app = create_app({"TESTING": True, "DATABASE": str(database_path)})
            result = app.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(result.exit_code, 0, result.output)

            connection = sqlite3.connect(database_path)
            connection.row_factory = sqlite3.Row
            event = connection.execute("SELECT * FROM events WHERE event_id = '77'").fetchone()
            ticket = connection.execute("SELECT * FROM tickets WHERE ticket_id = '88'").fetchone()
            self.assertEqual(event["title"], "Existing Event")
            self.assertEqual(event["description"], "Keep this description")
            self.assertEqual(ticket["attendee_name"], "Existing Attendee")
            self.assertEqual(ticket["attendee_email"], "keep@example.edu")
            self.assertEqual(ticket["ticket_source"], "legacy")
            self.assertIsNone(ticket["purchase_transaction_hash"])
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            connection.close()

            # Running the init command again does not duplicate or overwrite data.
            result = app.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(result.exit_code, 0, result.output)
            connection = sqlite3.connect(database_path)
            self.assertEqual(connection.execute("SELECT count(*) FROM tickets").fetchone()[0], 1)
            connection.close()

    def test_v3_to_v4_migration_preserves_existing_application_and_staff_data(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "schema-v3.sqlite3"
            app = create_app({"TESTING": True, "DATABASE": str(database_path)})
            initialized = app.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(initialized.exit_code, 0, initialized.output)

            transaction_hash = "0x" + "ab" * 32
            challenge_hash = "cd" * 32
            staff_token_hash = "ef" * 32
            with app.app_context():
                db = get_db()
                db.execute(
                    "INSERT INTO events (event_id, title, event_date, location) "
                    "VALUES ('501', 'Kept event', '2026-12-20', 'Hall B')"
                )
                db.execute(
                    "INSERT INTO purchase_transactions (transaction_hash, chain_id, contract_address, "
                    "event_id, purchaser_wallet_address, quantity, total_paid_wei, block_number) "
                    "VALUES (?, 31337, ?, '501', ?, 1, '1000', 10)",
                    (transaction_hash, CONTRACT, PURCHASER),
                )
                db.execute(
                    "INSERT INTO tickets (ticket_id, event_id, purchaser_wallet_address, "
                    "purchase_transaction_hash, purchase_log_index, ticket_source) "
                    "VALUES ('701', '501', ?, ?, 2, 'purchase')",
                    (PURCHASER, transaction_hash),
                )
                db.execute(
                    "INSERT INTO otp_challenges (ticket_id, otp_hash, attendee_details_hash, "
                    "expires_at, requested_at, window_started_at) "
                    "VALUES ('701', ?, ?, 9999999999, 1, 1)",
                    ("11" * 32, "22" * 32),
                )
                db.execute(
                    "INSERT INTO staff_auth_challenges (challenge_hash, expires_at, created_at) "
                    "VALUES (?, 9999999999, 1)",
                    (challenge_hash,),
                )
                db.execute(
                    "INSERT INTO staff_sessions (token_hash, wallet_address, expires_at, created_at) "
                    "VALUES (?, ?, 9999999999, 1)",
                    (staff_token_hash, PURCHASER),
                )
                db.commit()

            connection = sqlite3.connect(database_path)
            connection.executescript(
                "DROP TABLE organizer_sessions;"
                "DROP TABLE organizer_auth_challenges;"
                "PRAGMA user_version = 3;"
            )
            connection.close()

            migrated = app.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(migrated.exit_code, 0, migrated.output)
            migrated_again = app.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(migrated_again.exit_code, 0, migrated_again.output)

            connection = sqlite3.connect(database_path)
            connection.row_factory = sqlite3.Row
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertEqual(connection.execute("SELECT title FROM events WHERE event_id='501'").fetchone()[0], "Kept event")
            self.assertEqual(connection.execute("SELECT count(*) FROM purchase_transactions").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM tickets WHERE ticket_id='701'").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM otp_challenges WHERE ticket_id='701'").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT token_hash FROM staff_sessions").fetchone()[0], staff_token_hash)
            self.assertEqual(connection.execute("SELECT challenge_hash FROM staff_auth_challenges").fetchone()[0], challenge_hash)
            self.assertEqual(connection.execute("SELECT count(*) FROM organizer_sessions").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT count(*) FROM organizer_auth_challenges").fetchone()[0], 0)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            connection.close()


if __name__ == "__main__":
    unittest.main()
