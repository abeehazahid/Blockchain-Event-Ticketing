const assert = require("node:assert/strict");
const { ethers } = require("hardhat");

async function expectRevert(action, reason) {
  try {
    await action;
    assert.fail(`Expected transaction to revert with: ${reason}`);
  } catch (error) {
    assert.match(error.message, new RegExp(reason));
  }
}

function parsedEvents(contract, receipt, eventName) {
  const found = [];
  for (const log of receipt.logs) {
    try {
      const parsed = contract.interface.parseLog(log);
      if (parsed && parsed.name === eventName) found.push(parsed);
    } catch (_error) {
      // Ignore logs emitted by other contracts, if any.
    }
  }
  return found;
}

function findEvent(contract, receipt, eventName) {
  const found = parsedEvents(contract, receipt, eventName);
  assert.ok(found.length > 0, `Expected ${eventName} event in transaction receipt`);
  return found[0];
}

describe("Ticketing", function () {
  let ticketing;
  let organizer;
  let purchaser;
  let staff;
  let other;

  const eventId = 101n;
  const ticketPriceWei = ethers.parseEther("0.5");
  const capacity = 10n;

  async function createExampleEvent(
    id = eventId,
    price = ticketPriceWei,
    eventCapacity = capacity
  ) {
    await ticketing.createEvent(id, price, eventCapacity);
  }

  async function issueExampleComplimentaryTicket() {
    await createExampleEvent();
    await ticketing.issueComplimentaryTicket(eventId, purchaser.address);
  }

  beforeEach(async function () {
    [organizer, purchaser, staff, other] = await ethers.getSigners();
    const Ticketing = await ethers.getContractFactory("Ticketing", organizer);
    ticketing = await Ticketing.deploy();
    await ticketing.waitForDeployment();
  });

  it("makes the deploying wallet the organizer", async function () {
    assert.equal(await ticketing.organizer(), organizer.address);
  });

  it("lets the organizer create a priced, capacity-limited event", async function () {
    const receipt = await (
      await ticketing.createEvent(eventId, ticketPriceWei, capacity)
    ).wait();
    const event = findEvent(ticketing, receipt, "EventCreated");
    const info = await ticketing.getEventPurchaseInfo(eventId);

    assert.equal(await ticketing.eventExists(eventId), true);
    assert.equal(info.exists, true);
    assert.equal(info.priceWei, ticketPriceWei);
    assert.equal(info.capacity, capacity);
    assert.equal(info.sold, 0n);
    assert.equal(event.args.eventId, eventId);
    assert.equal(event.args.organizer, organizer.address);
    assert.equal(event.args.ticketPriceWei, ticketPriceWei);
    assert.equal(event.args.maxCapacity, capacity);
  });

  it("rejects event creation by anyone other than the organizer", async function () {
    await expectRevert(
      ticketing.connect(other).createEvent(eventId, ticketPriceWei, capacity),
      "Only organizer"
    );
  });

  it("rejects duplicate event IDs and zero capacity", async function () {
    await createExampleEvent();
    await expectRevert(
      ticketing.createEvent(eventId, ticketPriceWei, capacity),
      "Event already exists"
    );
    await expectRevert(
      ticketing.createEvent(202n, ticketPriceWei, 0n),
      "Capacity must be positive"
    );
  });

  it("lets a buyer purchase multiple tickets in one exact-payment transaction", async function () {
    await createExampleEvent();
    const quantity = 3n;
    const totalPaidWei = ticketPriceWei * quantity;
    const receipt = await (
      await ticketing.connect(purchaser).purchaseTickets(eventId, quantity, {
        value: totalPaidWei,
      })
    ).wait();
    const issued = parsedEvents(ticketing, receipt, "TicketIssued");
    const purchase = findEvent(ticketing, receipt, "TicketsPurchased");

    assert.equal(issued.length, Number(quantity));
    assert.deepEqual(
      issued.map((event) => event.args.ticketId),
      [1n, 2n, 3n]
    );
    assert.equal(purchase.args.eventId, eventId);
    assert.equal(purchase.args.purchaser, purchaser.address);
    assert.equal(purchase.args.quantity, quantity);
    assert.equal(purchase.args.totalPaidWei, totalPaidWei);
    assert.equal(purchase.args.firstTicketId, 1n);
    assert.equal(purchase.args.lastTicketId, 3n);
    assert.equal(await ticketing.ticketsSold(eventId), quantity);
    assert.equal(await ticketing.nextTicketId(), 4n);
    assert.equal(await ethers.provider.getBalance(await ticketing.getAddress()), totalPaidWei);

    for (const id of [1n, 2n, 3n]) {
      const ticket = await ticketing.getTicket(id);
      assert.equal(ticket.eventId, eventId);
      assert.equal(ticket.purchaser, purchaser.address);
      assert.equal(ticket.used, false);
    }
  });

  it("rejects purchases for an unknown event or zero quantity", async function () {
    await expectRevert(
      ticketing.connect(purchaser).purchaseTickets(eventId, 1n, {
        value: ticketPriceWei,
      }),
      "Event does not exist"
    );
    await createExampleEvent();
    await expectRevert(
      ticketing.connect(purchaser).purchaseTickets(eventId, 0n, { value: 0n }),
      "Quantity must be positive"
    );
  });

  it("rejects insufficient and excess payment", async function () {
    await createExampleEvent();
    await expectRevert(
      ticketing.connect(purchaser).purchaseTickets(eventId, 2n, {
        value: ticketPriceWei * 2n - 1n,
      }),
      "Incorrect payment"
    );
    await expectRevert(
      ticketing.connect(purchaser).purchaseTickets(eventId, 1n, {
        value: ticketPriceWei + 1n,
      }),
      "Incorrect payment"
    );
    assert.equal(await ticketing.ticketsSold(eventId), 0n);
  });

  it("enforces capacity across purchases and complimentary tickets", async function () {
    await createExampleEvent(eventId, ticketPriceWei, 3n);
    await ticketing.issueComplimentaryTicket(eventId, purchaser.address);
    await ticketing.connect(purchaser).purchaseTickets(eventId, 2n, {
      value: ticketPriceWei * 2n,
    });

    await expectRevert(
      ticketing.connect(other).purchaseTickets(eventId, 1n, {
        value: ticketPriceWei,
      }),
      "Capacity exceeded"
    );
    await expectRevert(
      ticketing.issueComplimentaryTicket(eventId, other.address),
      "Capacity exceeded"
    );
    assert.equal(await ticketing.ticketsSold(eventId), 3n);
    assert.equal(await ticketing.nextTicketId(), 4n);
  });

  it("rejects an organizer complimentary ticket for a missing event or zero address", async function () {
    await expectRevert(
      ticketing.issueComplimentaryTicket(eventId, purchaser.address),
      "Event does not exist"
    );
    await createExampleEvent();
    await expectRevert(
      ticketing.issueComplimentaryTicket(eventId, ethers.ZeroAddress),
      "Invalid purchaser"
    );
  });

  it("preserves the old issueTicket call only for the next complimentary ID", async function () {
    await createExampleEvent();
    await ticketing.issueTicket(eventId, 1n, purchaser.address);
    assert.equal(await ticketing.ticketExists(1n), true);
    assert.equal(await ticketing.ticketsSold(eventId), 1n);

    await expectRevert(
      ticketing.issueTicket(eventId, 1n, other.address),
      "Ticket ID must be next sequential ID"
    );
  });

  it("rejects complimentary ticket issuance by anyone other than the organizer", async function () {
    await createExampleEvent();
    await expectRevert(
      ticketing.connect(other).issueComplimentaryTicket(eventId, purchaser.address),
      "Only organizer"
    );
  });

  it("lets the organizer authorize and remove staff, with events", async function () {
    const authorizeReceipt = await (
      await ticketing.authorizeStaff(staff.address)
    ).wait();
    const authorizedEvent = findEvent(
      ticketing,
      authorizeReceipt,
      "StaffAuthorizationChanged"
    );
    assert.equal(await ticketing.authorizedStaff(staff.address), true);
    assert.equal(authorizedEvent.args.staff, staff.address);
    assert.equal(authorizedEvent.args.authorized, true);

    const removeReceipt = await (
      await ticketing.removeStaff(staff.address)
    ).wait();
    const removedEvent = findEvent(
      ticketing,
      removeReceipt,
      "StaffAuthorizationChanged"
    );
    assert.equal(await ticketing.authorizedStaff(staff.address), false);
    assert.equal(removedEvent.args.staff, staff.address);
    assert.equal(removedEvent.args.authorized, false);
  });

  it("rejects staff authorization changes from a non-organizer and zero addresses", async function () {
    await expectRevert(
      ticketing.connect(other).authorizeStaff(staff.address),
      "Only organizer"
    );
    await expectRevert(
      ticketing.connect(other).removeStaff(staff.address),
      "Only organizer"
    );
    await expectRevert(
      ticketing.authorizeStaff(ethers.ZeroAddress),
      "Invalid staff address"
    );
    await expectRevert(
      ticketing.removeStaff(ethers.ZeroAddress),
      "Invalid staff address"
    );
  });

  it("allows authorized staff to check in a ticket only once", async function () {
    await createExampleEvent();
    await ticketing.issueComplimentaryTicket(eventId, purchaser.address);
    await ticketing.authorizeStaff(staff.address);

    const receipt = await (await ticketing.connect(staff).checkIn(1n)).wait();
    const event = findEvent(ticketing, receipt, "TicketCheckedIn");
    assert.equal((await ticketing.getTicket(1n)).used, true);
    assert.equal(event.args.ticketId, 1n);
    assert.equal(event.args.eventId, eventId);
    assert.equal(event.args.staff, staff.address);

    await expectRevert(
      ticketing.connect(staff).checkIn(1n),
      "Ticket already used"
    );
  });

  it("rejects invalid ticket IDs and unauthorized or removed staff", async function () {
    await createExampleEvent();
    await ticketing.issueComplimentaryTicket(eventId, purchaser.address);

    await expectRevert(
      ticketing.connect(other).checkIn(1n),
      "Staff not authorized"
    );
    await ticketing.authorizeStaff(staff.address);
    await expectRevert(
      ticketing.connect(staff).checkIn(999n),
      "Ticket does not exist"
    );
    await ticketing.removeStaff(staff.address);
    await expectRevert(
      ticketing.connect(staff).checkIn(1n),
      "Staff not authorized"
    );
  });

  it("lets only the organizer withdraw collected ETH", async function () {
    await createExampleEvent();
    await ticketing.connect(purchaser).purchaseTickets(eventId, 2n, {
      value: ticketPriceWei * 2n,
    });
    await expectRevert(ticketing.connect(other).withdraw(), "Only organizer");

    const receipt = await (await ticketing.withdraw()).wait();
    const event = findEvent(ticketing, receipt, "FundsWithdrawn");
    assert.equal(event.args.organizer, organizer.address);
    assert.equal(event.args.amountWei, ticketPriceWei * 2n);
    assert.equal(await ethers.provider.getBalance(await ticketing.getAddress()), 0n);
  });

  it("rejects withdrawal when there are no funds", async function () {
    await expectRevert(ticketing.withdraw(), "No funds to withdraw");
  });
});
