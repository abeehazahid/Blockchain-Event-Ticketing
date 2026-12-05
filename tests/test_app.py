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
            }.issubset(names))
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            columns = {row[1]: row for row in db.execute("PRAGMA table_info(tickets)")}
            self.assertEqual(columns["attendee_name"][3], 0)
            self.assertEqual(columns["attendee_email"][3], 0)
            self.assertIn("claim_code_hash", columns)
            self.assertIn("qr_token_hash", columns)

    def test_database_accepts_full_uint256_ids_as_decimal_text(self):
        largest_uint256 = str(2**256 - 1)
        with self.app.app_context():
            db = get_db()
            db.execute(
                "INSERT INTO events (event_id, title, event_date, location) VALUES (?, ?, ?, ?)",
                (largest_uint256, "Large ID event", "2026-12-20", "Main Hall"),
            )
            db.commit()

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

    def test_event_list_and_details(self):
        self.add_event()
        self.assertEqual(self.client.get("/events").json[0]["title"], "Campus Concert")
        self.assertEqual(self.client.get("/events/101").json["location"], "Main Hall")
        self.assertEqual(self.client.get("/events/999").status_code, 404)
        self.assertEqual(self.client.get("/events/not-a-number").status_code, 400)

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
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            connection.close()

            # Running the init command again does not duplicate or overwrite data.
            result = app.test_cli_runner().invoke(args=["init-db"])
            self.assertEqual(result.exit_code, 0, result.output)
            connection = sqlite3.connect(database_path)
            self.assertEqual(connection.execute("SELECT count(*) FROM tickets").fetchone()[0], 1)
            connection.close()


if __name__ == "__main__":
    unittest.main()
