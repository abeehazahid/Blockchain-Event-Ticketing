"""Read event data and verify contract transactions through JSON-RPC.

This module never signs or sends transactions. MetaMask is the only signer for
buyer purchases and organizer withdrawals.
"""

import re
from datetime import datetime, timezone

from web3 import Web3
from web3.exceptions import ContractLogicError, TransactionNotFound


TICKETING_ABI = [
    {
        "inputs": [{"internalType": "uint256", "name": "ticketId", "type": "uint256"}],
        "name": "getTicket",
        "outputs": [
            {"internalType": "uint256", "name": "eventId", "type": "uint256"},
            {"internalType": "address", "name": "purchaser", "type": "address"},
            {"internalType": "bool", "name": "used", "type": "bool"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"internalType": "uint256", "name": "eventId", "type": "uint256"}],
        "name": "getEventPurchaseInfo",
        "outputs": [
            {"internalType": "bool", "name": "exists", "type": "bool"},
            {"internalType": "uint256", "name": "priceWei", "type": "uint256"},
            {"internalType": "uint256", "name": "capacity", "type": "uint256"},
            {"internalType": "uint256", "name": "sold", "type": "uint256"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [],
        "name": "organizer",
        "outputs": [{"internalType": "address", "name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [{"internalType": "address", "name": "staff", "type": "address"}],
        "name": "authorizedStaff",
        "outputs": [{"internalType": "bool", "name": "", "type": "bool"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"internalType": "uint256", "name": "eventId", "type": "uint256"},
            {"internalType": "uint256", "name": "priceWei", "type": "uint256"},
            {"internalType": "uint256", "name": "capacity", "type": "uint256"},
        ],
        "name": "createEvent",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "inputs": [
            {"internalType": "uint256", "name": "eventId", "type": "uint256"},
            {"internalType": "uint256", "name": "quantity", "type": "uint256"},
        ],
        "name": "purchaseTickets",
        "outputs": [
            {"internalType": "uint256", "name": "firstTicketId", "type": "uint256"},
            {"internalType": "uint256", "name": "lastTicketId", "type": "uint256"},
        ],
        "stateMutability": "payable",
        "type": "function",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True, "internalType": "uint256", "name": "eventId", "type": "uint256"},
            {"indexed": True, "internalType": "address", "name": "organizer", "type": "address"},
            {"indexed": False, "internalType": "uint256", "name": "ticketPriceWei", "type": "uint256"},
            {"indexed": False, "internalType": "uint256", "name": "maxCapacity", "type": "uint256"},
        ],
        "name": "EventCreated",
        "type": "event",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True, "internalType": "uint256", "name": "ticketId", "type": "uint256"},
            {"indexed": True, "internalType": "uint256", "name": "eventId", "type": "uint256"},
            {"indexed": True, "internalType": "address", "name": "purchaser", "type": "address"},
        ],
        "name": "TicketIssued",
        "type": "event",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True, "internalType": "uint256", "name": "eventId", "type": "uint256"},
            {"indexed": True, "internalType": "address", "name": "purchaser", "type": "address"},
            {"indexed": False, "internalType": "uint256", "name": "quantity", "type": "uint256"},
            {"indexed": False, "internalType": "uint256", "name": "totalPaidWei", "type": "uint256"},
            {"indexed": False, "internalType": "uint256", "name": "firstTicketId", "type": "uint256"},
            {"indexed": False, "internalType": "uint256", "name": "lastTicketId", "type": "uint256"},
        ],
        "name": "TicketsPurchased",
        "type": "event",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True, "internalType": "address", "name": "staff", "type": "address"},
            {"indexed": False, "internalType": "bool", "name": "authorized", "type": "bool"},
        ],
        "name": "StaffAuthorizationChanged",
        "type": "event",
    },
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True, "internalType": "uint256", "name": "ticketId", "type": "uint256"},
            {"indexed": True, "internalType": "uint256", "name": "eventId", "type": "uint256"},
            {"indexed": True, "internalType": "address", "name": "staff", "type": "address"},
        ],
        "name": "TicketCheckedIn",
        "type": "event",
    },
]

TRANSACTION_HASH_PATTERN = re.compile(r"^0x[0-9a-fA-F]{64}$")


class BlockchainUnavailable(Exception):
    """Raised when the configured node or contract cannot be read."""


class WrongChainError(Exception):
    pass


class WrongContractError(Exception):
    pass


class TransactionNotFoundError(Exception):
    pass


class TransactionPendingError(Exception):
    pass


class FailedTransactionError(Exception):
    pass


class InvalidPurchaseTransaction(Exception):
    pass


def _connect(rpc_url, contract_address, expected_chain_id=None):
    if not rpc_url:
        raise BlockchainUnavailable("Blockchain RPC URL is not configured")
    if not contract_address or not Web3.is_address(contract_address):
        raise BlockchainUnavailable("Ticketing contract address is not configured")

    web3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 3}))
    try:
        if not web3.is_connected():
            raise BlockchainUnavailable("Could not connect to the blockchain node")
        if expected_chain_id is not None and int(web3.eth.chain_id) != int(expected_chain_id):
            raise WrongChainError(
                f"Expected chain {expected_chain_id}, connected to {web3.eth.chain_id}"
            )
        checksum_address = Web3.to_checksum_address(contract_address)
        if not web3.eth.get_code(checksum_address):
            raise BlockchainUnavailable("No contract is deployed at the configured address")
    except (BlockchainUnavailable, WrongChainError):
        raise
    except Exception as error:
        raise BlockchainUnavailable("Could not read from the blockchain node") from error

    return web3, checksum_address, web3.eth.contract(
        address=checksum_address, abi=TICKETING_ABI
    )


def read_ticket_from_chain(ticket_id, rpc_url, contract_address, expected_chain_id=None):
    """Read a ticket with getTicket(); return None if that ID is not on-chain."""
    _web3, _address, contract = _connect(
        rpc_url, contract_address, expected_chain_id=expected_chain_id
    )
    try:
        event_id, purchaser, used = contract.functions.getTicket(int(ticket_id)).call()
        return {"event_id": int(event_id), "purchaser": purchaser, "used": bool(used)}
    except ContractLogicError:
        return None
    except Exception as error:
        raise BlockchainUnavailable("Could not read ticket from the blockchain") from error


def read_event_purchase_info(
    event_id, rpc_url, contract_address, expected_chain_id=None
):
    """Return current price and capacity counters from the contract."""
    _web3, _address, contract = _connect(
        rpc_url, contract_address, expected_chain_id=expected_chain_id
    )
    try:
        exists, price_wei, capacity, sold = contract.functions.getEventPurchaseInfo(
            int(event_id)
        ).call()
    except Exception as error:
        raise BlockchainUnavailable("Could not read event sale data") from error

    if not exists:
        return None
    return {
        "ticket_price_wei": str(price_wei),
        "max_capacity": str(capacity),
        "tickets_sold": str(sold),
        "tickets_available": str(capacity - sold),
    }


def read_event_ids_from_chain(rpc_url, contract_address, expected_chain_id=None):
    """Enumerate event IDs from EventCreated logs on the configured contract."""
    _web3, _address, contract = _connect(
        rpc_url, contract_address, expected_chain_id=expected_chain_id
    )
    try:
        logs = contract.events.EventCreated().get_logs(from_block=0)
        event_ids = {str(int(log["args"]["eventId"])) for log in logs}
        return sorted(event_ids, key=int)
    except Exception as error:
        raise BlockchainUnavailable("Could not list events from the blockchain") from error


def is_staff_authorized(wallet_address, rpc_url, contract_address, expected_chain_id=None):
    """Read staff authorization from the configured contract; never trust a browser claim."""
    _web3, _address, contract = _connect(
        rpc_url, contract_address, expected_chain_id=expected_chain_id
    )
    try:
        return bool(contract.functions.authorizedStaff(wallet_address).call())
    except Exception as error:
        raise BlockchainUnavailable("Could not read staff authorization from the blockchain") from error


def read_authorized_staff_from_chain(rpc_url, contract_address, expected_chain_id=None):
    """Rebuild staff candidates from history, then return only currently authorized wallets."""
    _web3, _address, contract = _connect(
        rpc_url, contract_address, expected_chain_id=expected_chain_id
    )
    try:
        logs = contract.events.StaffAuthorizationChanged().get_logs(from_block=0)
        candidates = {}
        for log in logs:
            staff_address = log["args"]["staff"]
            if not Web3.is_address(staff_address):
                raise BlockchainUnavailable("Staff authorization history contains an invalid address")
            checksum_address = Web3.to_checksum_address(staff_address)
            candidates[checksum_address.lower()] = checksum_address

        authorized_wallets = []
        for wallet in candidates.values():
            if contract.functions.authorizedStaff(wallet).call():
                authorized_wallets.append(wallet)
        return sorted(authorized_wallets, key=str.lower)
    except BlockchainUnavailable:
        raise
    except Exception as error:
        raise BlockchainUnavailable("Could not read staff authorization history from the blockchain") from error


def read_check_in_history_from_chain(
    rpc_url, contract_address, expected_chain_id=None, event_id=None
):
    """Read complete check-in logs and their UTC block times from the configured contract."""
    web3, checksum_address, contract = _connect(
        rpc_url, contract_address, expected_chain_id=expected_chain_id
    )
    try:
        event_reader = contract.events.TicketCheckedIn()
        if event_id is None:
            logs = event_reader.get_logs(from_block=0)
        else:
            logs = event_reader.get_logs(
                from_block=0, argument_filters={"eventId": int(event_id)}
            )

        records_by_log = {}
        block_timestamps = {}
        for log in logs:
            log_address = log.get("address")
            if (
                not Web3.is_address(log_address)
                or Web3.to_checksum_address(log_address).lower() != checksum_address.lower()
            ):
                raise BlockchainUnavailable("Check-in log came from an unexpected contract")

            args = log["args"]
            actual_event_id = int(args["eventId"])
            if event_id is not None and actual_event_id != int(event_id):
                continue
            ticket_id = int(args["ticketId"])
            staff_address = args["staff"]
            if not Web3.is_address(staff_address):
                raise BlockchainUnavailable("Check-in log contains an invalid staff address")

            transaction_hash = Web3.to_hex(log["transactionHash"])
            block_number = int(log["blockNumber"])
            log_index = int(log["logIndex"])
            if block_number not in block_timestamps:
                block = web3.eth.get_block(block_number)
                timestamp = int(block["timestamp"])
                block_timestamps[block_number] = (
                    datetime.fromtimestamp(timestamp, tz=timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                )

            # Transaction hash plus log index uniquely identifies a chain log.
            identity = (transaction_hash.lower(), log_index)
            records_by_log[identity] = {
                "event_id": str(actual_event_id),
                "ticket_id": str(ticket_id),
                "staff_wallet_address": Web3.to_checksum_address(staff_address),
                "transaction_hash": transaction_hash,
                "block_number": block_number,
                "block_timestamp": block_timestamps[block_number],
                "_log_index": log_index,
            }

        records = list(records_by_log.values())
        records.sort(key=lambda record: (record["block_number"], record["_log_index"]))
        for record in records:
            del record["_log_index"]
        return records
    except BlockchainUnavailable:
        raise
    except WrongChainError:
        raise
    except Exception as error:
        raise BlockchainUnavailable("Could not read complete check-in history from the blockchain") from error


def read_organizer_from_chain(rpc_url, contract_address, expected_chain_id=None):
    """Return the owner address configured in the deployed ticketing contract."""
    _web3, _address, contract = _connect(
        rpc_url, contract_address, expected_chain_id=expected_chain_id
    )
    try:
        organizer = contract.functions.organizer().call()
        if not Web3.is_address(organizer):
            raise BlockchainUnavailable("Contract returned an invalid organizer address")
        return Web3.to_checksum_address(organizer)
    except BlockchainUnavailable:
        raise
    except Exception as error:
        raise BlockchainUnavailable("Could not read organizer from the blockchain") from error


def verify_purchase_transaction(
    transaction_hash, rpc_url, contract_address, expected_chain_id
):
    """Verify a mined purchase and return data derived from contract events."""
    if not isinstance(transaction_hash, str) or not TRANSACTION_HASH_PATTERN.fullmatch(
        transaction_hash
    ):
        raise InvalidPurchaseTransaction("Invalid transaction hash")

    web3, checksum_address, contract = _connect(
        rpc_url, contract_address, expected_chain_id=expected_chain_id
    )
    try:
        actual_chain_id = int(web3.eth.chain_id)

        try:
            transaction = web3.eth.get_transaction(transaction_hash)
        except TransactionNotFound as error:
            raise TransactionNotFoundError("Transaction was not found") from error

        try:
            receipt = web3.eth.get_transaction_receipt(transaction_hash)
        except TransactionNotFound as error:
            raise TransactionPendingError("Transaction has not been mined yet") from error

        if receipt["status"] != 1:
            raise FailedTransactionError("Transaction failed on-chain")
        if transaction.get("to") is None or transaction["to"].lower() != checksum_address.lower():
            raise WrongContractError("Transaction was sent to a different contract")

        try:
            function, arguments = contract.decode_function_input(transaction["input"])
        except Exception as error:
            raise InvalidPurchaseTransaction("Transaction is not a Ticketing purchase") from error
        if function.fn_name != "purchaseTickets":
            raise InvalidPurchaseTransaction("Transaction is not a Ticketing purchase")

        purchase_logs = []
        issued_logs = []
        for log in receipt["logs"]:
            if log["address"].lower() != checksum_address.lower():
                continue
            try:
                purchase_logs.append(contract.events.TicketsPurchased().process_log(log))
                continue
            except Exception:
                pass
            try:
                issued_logs.append(contract.events.TicketIssued().process_log(log))
            except Exception:
                continue

        if len(purchase_logs) != 1:
            raise InvalidPurchaseTransaction("Expected one purchase summary event")
        purchase = purchase_logs[0]["args"]
        event_id = int(purchase["eventId"])
        quantity = int(purchase["quantity"])
        purchaser = purchase["purchaser"]
        total_paid_wei = int(purchase["totalPaidWei"])

        if quantity <= 0 or quantity != int(arguments["quantity"]):
            raise InvalidPurchaseTransaction("Purchase quantity does not match transaction")
        if event_id != int(arguments["eventId"]):
            raise InvalidPurchaseTransaction("Event ID does not match transaction")
        if purchaser.lower() != transaction["from"].lower():
            raise InvalidPurchaseTransaction("Purchaser does not match transaction sender")
        if total_paid_wei != int(transaction["value"]):
            raise InvalidPurchaseTransaction("Paid amount does not match transaction value")

        try:
            exists, price_wei, capacity, sold = contract.functions.getEventPurchaseInfo(
                event_id
            ).call()
        except Exception as error:
            raise InvalidPurchaseTransaction("Could not verify event sale settings") from error
        if not exists or int(price_wei) * quantity != total_paid_wei:
            raise InvalidPurchaseTransaction("Payment does not match event ticket price")

        issued_logs.sort(key=lambda item: int(item["logIndex"]))
        if len(issued_logs) != quantity:
            raise InvalidPurchaseTransaction("Ticket event count does not match quantity")

        first_ticket_id = int(purchase["firstTicketId"])
        last_ticket_id = int(purchase["lastTicketId"])
        if last_ticket_id - first_ticket_id + 1 != quantity:
            raise InvalidPurchaseTransaction("Ticket ID range does not match quantity")

        tickets = []
        for offset, issued in enumerate(issued_logs):
            args = issued["args"]
            ticket_id = int(args["ticketId"])
            if ticket_id != first_ticket_id + offset:
                raise InvalidPurchaseTransaction("Ticket IDs are not sequential")
            if int(args["eventId"]) != event_id or args["purchaser"].lower() != purchaser.lower():
                raise InvalidPurchaseTransaction("Issued ticket data does not match purchase")

            on_chain_event, on_chain_purchaser, _used = contract.functions.getTicket(
                ticket_id
            ).call()
            if int(on_chain_event) != event_id or on_chain_purchaser.lower() != purchaser.lower():
                raise InvalidPurchaseTransaction("Ticket state does not match purchase logs")
            tickets.append(
                {"ticket_id": str(ticket_id), "log_index": int(issued["logIndex"])}
            )

        if sold > capacity:
            raise InvalidPurchaseTransaction("On-chain event capacity state is invalid")

        return {
            "transaction_hash": transaction_hash.lower(),
            "chain_id": actual_chain_id,
            "contract_address": checksum_address,
            "event_id": str(event_id),
            "purchaser_wallet_address": Web3.to_checksum_address(purchaser),
            "quantity": quantity,
            "total_paid_wei": str(total_paid_wei),
            "block_number": int(receipt["blockNumber"]),
            "tickets": tickets,
        }
    except (
        WrongChainError,
        WrongContractError,
        TransactionNotFoundError,
        TransactionPendingError,
        FailedTransactionError,
        InvalidPurchaseTransaction,
    ):
        raise
    except (ContractLogicError, TransactionNotFound) as error:
        raise InvalidPurchaseTransaction("Purchase transaction could not be verified") from error
    except Exception as error:
        raise BlockchainUnavailable("Could not verify the purchase on the blockchain") from error


def verify_event_creation_transaction(
    transaction_hash, rpc_url, contract_address, expected_chain_id
):
    """Confirm a successful organizer-created event and return chain settings."""
    if not isinstance(transaction_hash, str) or not TRANSACTION_HASH_PATTERN.fullmatch(
        transaction_hash
    ):
        raise InvalidPurchaseTransaction("Invalid transaction hash")

    web3, checksum_address, contract = _connect(
        rpc_url, contract_address, expected_chain_id=expected_chain_id
    )
    try:
        try:
            transaction = web3.eth.get_transaction(transaction_hash)
        except TransactionNotFound as error:
            raise TransactionNotFoundError("Transaction was not found") from error
        try:
            receipt = web3.eth.get_transaction_receipt(transaction_hash)
        except TransactionNotFound as error:
            raise TransactionPendingError("Transaction has not been mined yet") from error

        if receipt["status"] != 1:
            raise FailedTransactionError("Transaction failed on-chain")
        if transaction.get("to") is None or transaction["to"].lower() != checksum_address.lower():
            raise WrongContractError("Transaction was sent to a different contract")

        try:
            function, arguments = contract.decode_function_input(transaction["input"])
        except Exception as error:
            raise InvalidPurchaseTransaction("Transaction is not event creation") from error
        if function.fn_name != "createEvent":
            raise InvalidPurchaseTransaction("Transaction is not event creation")

        if transaction["from"].lower() != contract.functions.organizer().call().lower():
            raise InvalidPurchaseTransaction("Only the on-chain organizer can create events")

        created_events = []
        for log in receipt["logs"]:
            if log["address"].lower() != checksum_address.lower():
                continue
            try:
                created_events.append(contract.events.EventCreated().process_log(log))
            except Exception:
                continue

        if len(created_events) != 1:
            raise InvalidPurchaseTransaction("Expected one event creation record")
        created = created_events[0]["args"]
        event_id = int(created["eventId"])
        price_wei = int(created["ticketPriceWei"])
        capacity = int(created["maxCapacity"])
        if (
            event_id != int(arguments["eventId"])
            or price_wei != int(arguments["priceWei"])
            or capacity != int(arguments["capacity"])
            or created["organizer"].lower() != transaction["from"].lower()
        ):
            raise InvalidPurchaseTransaction("Event creation data does not match transaction")

        exists, on_chain_price, on_chain_capacity, sold = contract.functions.getEventPurchaseInfo(
            event_id
        ).call()
        if (
            not exists
            or int(on_chain_price) != price_wei
            or int(on_chain_capacity) != capacity
            or int(sold) != 0
        ):
            raise InvalidPurchaseTransaction("Event state does not match creation transaction")

        return {
            "transaction_hash": transaction_hash.lower(),
            "chain_id": int(web3.eth.chain_id),
            "contract_address": checksum_address,
            "event_id": str(event_id),
            "organizer_wallet_address": Web3.to_checksum_address(transaction["from"]),
            "ticket_price_wei": str(price_wei),
            "max_capacity": str(capacity),
            "block_number": int(receipt["blockNumber"]),
        }
    except (
        WrongChainError,
        WrongContractError,
        TransactionNotFoundError,
        TransactionPendingError,
        FailedTransactionError,
        InvalidPurchaseTransaction,
    ):
        raise
    except (ContractLogicError, TransactionNotFound) as error:
        raise InvalidPurchaseTransaction("Event creation transaction could not be verified") from error
    except Exception as error:
        raise BlockchainUnavailable("Could not verify event creation on the blockchain") from error
