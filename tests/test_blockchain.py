"""Focused tests for the read-only blockchain transaction verifier."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from web3.exceptions import TransactionNotFound

from app.blockchain import (
    FailedTransactionError,
    TransactionPendingError,
    WrongChainError,
    WrongContractError,
    is_staff_authorized,
    verify_purchase_transaction,
)

CONTRACT = "0x5fbdb2315678afecb367f032d93f642f64180aa3"
OTHER_CONTRACT = "0x0000000000000000000000000000000000000002"
PURCHASER = "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266"
TX_HASH = "0x" + "ab" * 32


class FakeCall:
    def __init__(self, value):
        self.value = value

    def call(self):
        return self.value


class FakeEventParser:
    def __init__(self, event_name):
        self.event_name = event_name

    def process_log(self, log):
        if log["event_name"] != self.event_name:
            raise ValueError("This log is a different event")
        return {"args": log["args"], "logIndex": log["logIndex"]}


class FakeContract:
    class Events:
        def TicketsPurchased(self):
            return FakeEventParser("TicketsPurchased")

        def TicketIssued(self):
            return FakeEventParser("TicketIssued")

    class Functions:
        def getEventPurchaseInfo(self, _event_id):
            return FakeCall((True, 50, 10, 2))

        def getTicket(self, _ticket_id):
            return FakeCall((7, PURCHASER, False))

    events = Events()
    functions = Functions()

    def decode_function_input(self, _transaction_input):
        return SimpleNamespace(fn_name="purchaseTickets"), {"eventId": 7, "quantity": 2}


class FakeEth:
    chain_id = 31337

    def __init__(self, receipt_status=1, receipt_error=None, transaction_to=CONTRACT):
        self.receipt_status = receipt_status
        self.receipt_error = receipt_error
        self.transaction_to = transaction_to

    def get_transaction(self, _transaction_hash):
        return {
            "to": self.transaction_to,
            "from": PURCHASER,
            "input": "0x1234",
            "value": 100,
        }

    def get_transaction_receipt(self, _transaction_hash):
        if self.receipt_error is not None:
            raise self.receipt_error
        return {
            "status": self.receipt_status,
            "blockNumber": 20,
            "logs": [
                {
                    "address": CONTRACT,
                    "event_name": "TicketIssued",
                    "args": {"ticketId": 11, "eventId": 7, "purchaser": PURCHASER},
                    "logIndex": 3,
                },
                {
                    "address": CONTRACT,
                    "event_name": "TicketsPurchased",
                    "args": {
                        "eventId": 7,
                        "purchaser": PURCHASER,
                        "quantity": 2,
                        "totalPaidWei": 100,
                        "firstTicketId": 11,
                        "lastTicketId": 12,
                    },
                    "logIndex": 4,
                },
                {
                    "address": CONTRACT,
                    "event_name": "TicketIssued",
                    "args": {"ticketId": 12, "eventId": 7, "purchaser": PURCHASER},
                    "logIndex": 5,
                },
            ],
        }


class BlockchainVerificationTests(unittest.TestCase):
    def fake_contract_connection(self, **eth_options):
        web3 = SimpleNamespace(eth=FakeEth(**eth_options))
        return web3, CONTRACT, FakeContract()

    def test_verifier_decodes_events_and_returns_ticket_ids(self):
        with patch(
            "app.blockchain._connect", return_value=self.fake_contract_connection()
        ):
            result = verify_purchase_transaction(TX_HASH, "http://localhost:8545", CONTRACT, 31337)

        self.assertEqual(result["event_id"], "7")
        self.assertEqual(result["quantity"], 2)
        self.assertEqual([ticket["ticket_id"] for ticket in result["tickets"]], ["11", "12"])
        self.assertEqual(result["total_paid_wei"], "100")

    def test_verifier_rejects_a_different_contract_target(self):
        connection = self.fake_contract_connection(transaction_to=OTHER_CONTRACT)
        with patch("app.blockchain._connect", return_value=connection):
            with self.assertRaises(WrongContractError):
                verify_purchase_transaction(TX_HASH, "http://localhost:8545", CONTRACT, 31337)

    def test_verifier_propagates_wrong_chain_before_transaction_lookup(self):
        with patch("app.blockchain._connect", side_effect=WrongChainError("wrong chain")):
            with self.assertRaises(WrongChainError):
                verify_purchase_transaction(TX_HASH, "http://localhost:8545", CONTRACT, 31337)

    def test_verifier_rejects_failed_and_pending_receipts(self):
        failed = self.fake_contract_connection(receipt_status=0)
        with patch("app.blockchain._connect", return_value=failed):
            with self.assertRaises(FailedTransactionError):
                verify_purchase_transaction(TX_HASH, "http://localhost:8545", CONTRACT, 31337)

        pending = self.fake_contract_connection(receipt_error=TransactionNotFound("pending"))
        with patch("app.blockchain._connect", return_value=pending):
            with self.assertRaises(TransactionPendingError):
                verify_purchase_transaction(TX_HASH, "http://localhost:8545", CONTRACT, 31337)

    def test_staff_authorization_is_read_from_the_contract(self):
        calls = []
        contract = SimpleNamespace(
            functions=SimpleNamespace(
                authorizedStaff=lambda address: calls.append(address) or FakeCall(True)
            )
        )
        with patch("app.blockchain._connect", return_value=(None, CONTRACT, contract)):
            self.assertTrue(is_staff_authorized(PURCHASER, "http://localhost:8545", CONTRACT, 31337))
        self.assertEqual(calls, [PURCHASER])


if __name__ == "__main__":
    unittest.main()
