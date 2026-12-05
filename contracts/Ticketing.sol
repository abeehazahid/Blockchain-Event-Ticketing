// SPDX-License-Identifier: MIT
pragma solidity ^0.8.28;

/// @title Ticketing
/// @notice Sells local event tickets and enforces one-time staff check-in.
/// Attendee names and email addresses are never stored in this contract.
contract Ticketing {
    address public organizer;

    // These mappings keep the existing simple event-existence lookup while
    // storing sale rules on-chain as the source of truth.
    mapping(uint256 => bool) public eventExists;
    mapping(uint256 => uint256) public ticketPriceWei;
    mapping(uint256 => uint256) public maxCapacity;
    mapping(uint256 => uint256) public ticketsSold;

    struct Ticket {
        uint256 eventId;
        address purchaser;
        bool used;
    }

    mapping(uint256 => Ticket) private tickets;
    mapping(uint256 => bool) public ticketExists;
    mapping(address => bool) public authorizedStaff;

    // Ticket IDs are shared by paid and complimentary tickets and always
    // increase. This prevents collisions between the two issuance paths.
    uint256 public nextTicketId = 1;

    event EventCreated(
        uint256 indexed eventId,
        address indexed organizer,
        uint256 ticketPriceWei,
        uint256 maxCapacity
    );
    event TicketIssued(
        uint256 indexed ticketId,
        uint256 indexed eventId,
        address indexed purchaser
    );
    event TicketsPurchased(
        uint256 indexed eventId,
        address indexed purchaser,
        uint256 quantity,
        uint256 totalPaidWei,
        uint256 firstTicketId,
        uint256 lastTicketId
    );
    event StaffAuthorizationChanged(address indexed staff, bool authorized);
    event TicketCheckedIn(
        uint256 indexed ticketId,
        uint256 indexed eventId,
        address indexed staff
    );
    event FundsWithdrawn(address indexed organizer, uint256 amountWei);

    constructor() {
        // The wallet that deploys this contract becomes its organizer.
        organizer = msg.sender;
    }

    modifier onlyOrganizer() {
        require(msg.sender == organizer, "Only organizer");
        _;
    }

    /// @notice Create an event with a price in wei and a ticket capacity.
    /// A price of zero is allowed for a free event; capacity must be positive.
    function createEvent(
        uint256 eventId,
        uint256 priceWei,
        uint256 capacity
    ) external onlyOrganizer {
        require(!eventExists[eventId], "Event already exists");
        require(capacity > 0, "Capacity must be positive");

        eventExists[eventId] = true;
        ticketPriceWei[eventId] = priceWei;
        maxCapacity[eventId] = capacity;
        emit EventCreated(eventId, msg.sender, priceWei, capacity);
    }

    /// @notice Buy one or more tickets by paying their exact total in native ETH.
    function purchaseTickets(
        uint256 eventId,
        uint256 quantity
    ) external payable returns (uint256 firstTicketId, uint256 lastTicketId) {
        require(eventExists[eventId], "Event does not exist");
        require(quantity > 0, "Quantity must be positive");
        require(quantity <= maxCapacity[eventId] - ticketsSold[eventId], "Capacity exceeded");

        uint256 totalPrice = ticketPriceWei[eventId] * quantity;
        require(msg.value == totalPrice, "Incorrect payment");

        firstTicketId = nextTicketId;
        for (uint256 i = 0; i < quantity; i++) {
            _issueTicket(eventId, msg.sender);
        }
        lastTicketId = nextTicketId - 1;

        emit TicketsPurchased(
            eventId,
            msg.sender,
            quantity,
            msg.value,
            firstTicketId,
            lastTicketId
        );
    }

    /// @notice Give one free ticket to a guest, while still using capacity.
    function issueComplimentaryTicket(
        uint256 eventId,
        address purchaser
    ) external onlyOrganizer returns (uint256 ticketId) {
        require(eventExists[eventId], "Event does not exist");
        require(purchaser != address(0), "Invalid purchaser");
        require(ticketsSold[eventId] < maxCapacity[eventId], "Capacity exceeded");

        ticketId = _issueTicket(eventId, purchaser);
    }

    /// @notice Compatibility path for the earlier organizer issueTicket API.
    /// @dev It now issues a complimentary ticket only when the supplied ID is
    /// exactly the next ID. Capacity and uniqueness are enforced as usual.
    function issueTicket(
        uint256 eventId,
        uint256 ticketId,
        address purchaser
    ) external onlyOrganizer {
        require(eventExists[eventId], "Event does not exist");
        require(purchaser != address(0), "Invalid purchaser");
        require(ticketId == nextTicketId, "Ticket ID must be next sequential ID");
        require(ticketsSold[eventId] < maxCapacity[eventId], "Capacity exceeded");

        _issueTicket(eventId, purchaser);
    }

    /// @notice Allow a wallet to check tickets in at the event.
    function authorizeStaff(address staff) external onlyOrganizer {
        require(staff != address(0), "Invalid staff address");

        authorizedStaff[staff] = true;
        emit StaffAuthorizationChanged(staff, true);
    }

    /// @notice Remove a wallet's permission to check tickets in.
    function removeStaff(address staff) external onlyOrganizer {
        require(staff != address(0), "Invalid staff address");

        authorizedStaff[staff] = false;
        emit StaffAuthorizationChanged(staff, false);
    }

    /// @notice Mark an unused ticket as used. Only authorized staff can do this.
    function checkIn(uint256 ticketId) external {
        require(authorizedStaff[msg.sender], "Staff not authorized");
        require(ticketExists[ticketId], "Ticket does not exist");
        require(!tickets[ticketId].used, "Ticket already used");

        tickets[ticketId].used = true;
        emit TicketCheckedIn(ticketId, tickets[ticketId].eventId, msg.sender);
    }

    /// @notice Read event sale data for event pages and the purchase form.
    function getEventPurchaseInfo(
        uint256 eventId
    ) external view returns (bool exists, uint256 priceWei, uint256 capacity, uint256 sold) {
        return (
            eventExists[eventId],
            ticketPriceWei[eventId],
            maxCapacity[eventId],
            ticketsSold[eventId]
        );
    }

    /// @notice Read a ticket's on-chain fields without exposing personal details.
    function getTicket(
        uint256 ticketId
    ) external view returns (uint256 eventId, address purchaser, bool used) {
        require(ticketExists[ticketId], "Ticket does not exist");
        Ticket storage ticket = tickets[ticketId];
        return (ticket.eventId, ticket.purchaser, ticket.used);
    }

    /// @notice Send all collected ETH to the organizer's wallet.
    function withdraw() external onlyOrganizer {
        uint256 amount = address(this).balance;
        require(amount > 0, "No funds to withdraw");

        (bool success, ) = payable(organizer).call{value: amount}("");
        require(success, "Withdrawal failed");
        emit FundsWithdrawn(organizer, amount);
    }

    /// @dev Shared ticket creation makes paid and complimentary tickets use
    /// one sequential ID counter and one capacity counter.
    function _issueTicket(
        uint256 eventId,
        address purchaser
    ) private returns (uint256 ticketId) {
        require(nextTicketId < type(uint256).max, "Ticket ID range exhausted");

        ticketId = nextTicketId;
        nextTicketId += 1;
        ticketExists[ticketId] = true;
        tickets[ticketId] = Ticket({eventId: eventId, purchaser: purchaser, used: false});
        ticketsSold[eventId] += 1;

        emit TicketIssued(ticketId, eventId, purchaser);
    }
}
