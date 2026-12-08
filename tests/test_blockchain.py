"""Focused tests for the read-only blockchain transaction verifier."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from web3.exceptions import TransactionNotFound

from app.blockchain import (
    BlockchainUnavailable,
    FailedTransactionError,
    TransactionPendingError,
    WrongChainError,
    WrongContractError,
    is_staff_authorized,
    read_authorized_staff_from_chain,
    read_check_in_history_from_chain,
    read_event_ids_from_chain,
    read_organizer_from_chain,
    verify_purchase_transaction,
)

CONTRACT = "0x5fbdb2315678afecb367f032d93f642f64180aa3"
OTHER_CONTRACT = "0x0000000000000000000000000000000000000002"
PURCHASER = "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266"
TX_HASH = "0x" + "ab" * 32
ORGANIZER = "0x70997970C51812dc3A010C7d01b50e0d17dc79C8"


class FakeCall:
    def __init__(self, value):
        self.value = value

    def call(self):
        return self.value


class FakeEventLogQuery:
    def __init__(self, logs):
        self.logs = logs

    def get_logs(self, from_block, argument_filters=None):
        self.from_block = from_block
        self.argument_filters = argument_filters
        return self.logs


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
        def organizer(self):
            return FakeCall(ORGANIZER)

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

    def test_organizer_address_is_read_from_the_contract(self):
        with patch(
            "app.blockchain._connect", return_value=(None, CONTRACT, FakeContract())
        ) as connect:
            result = read_organizer_from_chain(
                "http://localhost:8545", CONTRACT, expected_chain_id=31337
            )
        connect.assert_called_once_with(
            "http://localhost:8545", CONTRACT, expected_chain_id=31337
        )
        self.assertEqual(result, ORGANIZER)

    def test_organizer_getter_failure_becomes_blockchain_unavailable(self):
        contract = SimpleNamespace(
            functions=SimpleNamespace(
                organizer=lambda: FakeCallError("getter unavailable")
            )
        )
        with patch("app.blockchain._connect", return_value=(None, CONTRACT, contract)):
            with self.assertRaises(BlockchainUnavailable):
                read_organizer_from_chain("http://localhost:8545", CONTRACT, 31337)

    def test_event_ids_are_enumerated_from_contract_creation_logs(self):
        query = FakeEventLogQuery(
            [
                {"args": {"eventId": 42}},
                {"args": {"eventId": 7}},
                {"args": {"eventId": 42}},
            ]
        )
        contract = SimpleNamespace(
            events=SimpleNamespace(EventCreated=lambda: query)
        )
        with patch("app.blockchain._connect", return_value=(None, CONTRACT, contract)):
            event_ids = read_event_ids_from_chain("http://localhost:8545", CONTRACT, 31337)
        self.assertEqual(event_ids, ["7", "42"])
        self.assertEqual(query.from_block, 0)

    def test_event_log_failure_is_reported_as_blockchain_unavailable(self):
        query = SimpleNamespace(
            get_logs=lambda from_block: (_ for _ in ()).throw(RuntimeError("RPC error"))
        )
        contract = SimpleNamespace(events=SimpleNamespace(EventCreated=lambda: query))
        with patch("app.blockchain._connect", return_value=(None, CONTRACT, contract)):
            with self.assertRaises(BlockchainUnavailable):
                read_event_ids_from_chain("http://localhost:8545", CONTRACT, 31337)

    def test_staff_roster_deduplicates_logs_and_rechecks_current_mapping(self):
        query = FakeEventLogQuery(
            [
                {"args": {"staff": ORGANIZER, "authorized": True}},
                {"args": {"staff": ORGANIZER, "authorized": True}},
                {"args": {"staff": PURCHASER, "authorized": True}},
                {"args": {"staff": PURCHASER, "authorized": False}},
                {"args": {"staff": OTHER_CONTRACT, "authorized": True}},
            ]
        )
        calls = []

        def current_authorization(wallet):
            calls.append(wallet.lower())
            return FakeCall(wallet.lower() == ORGANIZER.lower())

        contract = SimpleNamespace(
            events=SimpleNamespace(StaffAuthorizationChanged=lambda: query),
            functions=SimpleNamespace(authorizedStaff=current_authorization),
        )
        with patch("app.blockchain._connect", return_value=(None, CONTRACT, contract)):
            result = read_authorized_staff_from_chain(
                "http://localhost:8545", CONTRACT, 31337
            )

        self.assertEqual(result, [ORGANIZER])
        self.assertEqual(query.from_block, 0)
        self.assertEqual(len(calls), 3)
        self.assertIn(PURCHASER.lower(), calls)
        self.assertIn(OTHER_CONTRACT.lower(), calls)

    def test_staff_roster_rpc_or_mapping_failure_is_fail_closed(self):
        failed_query = SimpleNamespace(
            get_logs=lambda from_block: (_ for _ in ()).throw(RuntimeError("offline"))
        )
        contract = SimpleNamespace(
            events=SimpleNamespace(StaffAuthorizationChanged=lambda: failed_query),
            functions=SimpleNamespace(authorizedStaff=lambda _wallet: FakeCall(True)),
        )
        with patch("app.blockchain._connect", return_value=(None, CONTRACT, contract)):
            with self.assertRaises(BlockchainUnavailable):
                read_authorized_staff_from_chain("http://localhost:8545", CONTRACT, 31337)

    def test_check_in_history_deduplicates_logs_filters_event_and_converts_utc_time(self):
        duplicate_log = {
            "address": CONTRACT,
            "args": {"ticketId": 11, "eventId": 7, "staff": ORGANIZER},
            "transactionHash": bytes.fromhex("ab" * 32),
            "blockNumber": 20,
            "logIndex": 3,
        }
        other_event_log = {
            "address": CONTRACT,
            "args": {"ticketId": 12, "eventId": 8, "staff": PURCHASER},
            "transactionHash": bytes.fromhex("cd" * 32),
            "blockNumber": 21,
            "logIndex": 0,
        }
        query = FakeEventLogQuery([duplicate_log, dict(duplicate_log), other_event_log])
        contract = SimpleNamespace(
            events=SimpleNamespace(TicketCheckedIn=lambda: query)
        )
        web3 = SimpleNamespace(
            eth=SimpleNamespace(
                get_block=lambda number: {"timestamp": 1_700_000_000 + (number - 20)}
            )
        )
        with patch("app.blockchain._connect", return_value=(web3, CONTRACT, contract)):
            records = read_check_in_history_from_chain(
                "http://localhost:8545", CONTRACT, 31337, event_id=7
            )

        self.assertEqual(query.from_block, 0)
        self.assertEqual(query.argument_filters, {"eventId": 7})
        self.assertEqual(len(records), 1)
        self.assertEqual(
            records[0],
            {
                "event_id": "7",
                "ticket_id": "11",
                "staff_wallet_address": ORGANIZER,
                "transaction_hash": "0x" + "ab" * 32,
                "block_number": 20,
                "block_timestamp": "2023-11-14T22:13:20Z",
            },
        )

    def test_check_in_history_rejects_wrong_contract_and_rpc_failures(self):
        wrong_contract_query = FakeEventLogQuery([
            {
                "address": OTHER_CONTRACT,
                "args": {"ticketId": 11, "eventId": 7, "staff": ORGANIZER},
                "transactionHash": bytes.fromhex("ab" * 32),
                "blockNumber": 20,
                "logIndex": 3,
            }
        ])
        contract = SimpleNamespace(
            events=SimpleNamespace(TicketCheckedIn=lambda: wrong_contract_query)
        )
        web3 = SimpleNamespace(eth=SimpleNamespace(get_block=lambda _number: {"timestamp": 1}))
        with patch("app.blockchain._connect", return_value=(web3, CONTRACT, contract)):
            with self.assertRaises(BlockchainUnavailable):
                read_check_in_history_from_chain("http://localhost:8545", CONTRACT, 31337)

        failed_query = SimpleNamespace(
            get_logs=lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("RPC offline"))
        )
        contract = SimpleNamespace(
            events=SimpleNamespace(TicketCheckedIn=lambda: failed_query)
        )
        with patch("app.blockchain._connect", return_value=(web3, CONTRACT, contract)):
            with self.assertRaises(BlockchainUnavailable):
                read_check_in_history_from_chain("http://localhost:8545", CONTRACT, 31337)

        query = FakeEventLogQuery([
            {
                "address": CONTRACT,
                "args": {"ticketId": 11, "eventId": 7, "staff": ORGANIZER},
                "transactionHash": bytes.fromhex("ab" * 32),
                "blockNumber": 20,
                "logIndex": 3,
            }
        ])
        contract = SimpleNamespace(events=SimpleNamespace(TicketCheckedIn=lambda: query))
        failed_timestamp = SimpleNamespace(
            eth=SimpleNamespace(get_block=lambda _number: (_ for _ in ()).throw(RuntimeError("offline")))
        )
        with patch("app.blockchain._connect", return_value=(failed_timestamp, CONTRACT, contract)):
            with self.assertRaises(BlockchainUnavailable):
                read_check_in_history_from_chain("http://localhost:8545", CONTRACT, 31337)

        query = FakeEventLogQuery([{"args": {"staff": ORGANIZER, "authorized": True}}])
        failed_mapping = SimpleNamespace(
            events=SimpleNamespace(StaffAuthorizationChanged=lambda: query),
            functions=SimpleNamespace(
                authorizedStaff=lambda _wallet: FakeCallError("mapping unavailable")
            ),
        )
        with patch("app.blockchain._connect", return_value=(None, CONTRACT, failed_mapping)):
            with self.assertRaises(BlockchainUnavailable):
                read_authorized_staff_from_chain("http://localhost:8545", CONTRACT, 31337)


class FakeCallError:
    def __init__(self, message):
        self.message = message

    def call(self):
        raise RuntimeError(self.message)


if __name__ == "__main__":
    unittest.main()
