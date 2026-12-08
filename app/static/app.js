const TICKETING_ABI = [
  "function createEvent(uint256 eventId, uint256 priceWei, uint256 capacity)",
  "function purchaseTickets(uint256 eventId, uint256 quantity) payable returns (uint256 firstTicketId, uint256 lastTicketId)",
  "function getEventPurchaseInfo(uint256 eventId) view returns (bool exists, uint256 priceWei, uint256 capacity, uint256 sold)",
  "function withdraw()",
  "function organizer() view returns (address)",
  "function authorizedStaff(address staff) view returns (bool)",
  "function authorizeStaff(address staff)",
  "function removeStaff(address staff)",
  "function checkIn(uint256 ticketId)",
  "function getTicket(uint256 ticketId) view returns (uint256 eventId, address purchaser, bool used)",
];

let appConfig = null;
let selectedEvent = null;
let staffSessionToken = null;
let staffWalletAddress = null;
let organizerSessionToken = sessionStorage.getItem("organizerSessionToken");
let organizerWalletAddress = null;
let organizerEvents = [];
let organizerCheckIns = [];
let checkedTicket = null;
let scannerControls = null;
let isProcessingScan = false;

const byId = (id) => document.getElementById(id);

function setMessage(message, kind = "info") {
  ["message", "message-tools", "dashboard-alert"].forEach((id) => {
    const element = byId(id);
    if (!element) return;
    element.textContent = message;
    element.dataset.kind = kind;
    if (id === "dashboard-alert") element.hidden = !message;
  });
}

function setBusy(button, busy, busyText) {
  if (!button.dataset.originalText) button.dataset.originalText = button.textContent;
  button.disabled = busy;
  button.textContent = busy ? busyText : button.dataset.originalText;
}

async function loadConfig() {
  const response = await fetch("/api/config");
  if (!response.ok) throw new Error("Could not load local network settings");
  appConfig = await response.json();
  if (!appConfig.contract_address) {
    throw new Error("Set TICKETING_CONTRACT_ADDRESS in .env after deploying the contract");
  }
}

async function ensureLocalNetwork() {
  if (!window.ethereum) throw new Error("MetaMask was not found in this browser");
  const chainIdHex = `0x${BigInt(appConfig.chain_id).toString(16)}`;
  let currentChain = await window.ethereum.request({ method: "eth_chainId" });
  if (currentChain.toLowerCase() === chainIdHex.toLowerCase()) return;

  try {
    await window.ethereum.request({
      method: "wallet_switchEthereumChain",
      params: [{ chainId: chainIdHex }],
    });
  } catch (error) {
    if (error.code !== 4902) throw error;
    await window.ethereum.request({
      method: "wallet_addEthereumChain",
      params: [{
        chainId: chainIdHex,
        chainName: "Hardhat Local",
        nativeCurrency: { name: "Ether", symbol: "ETH", decimals: 18 },
        rpcUrls: [appConfig.rpc_url],
      }],
    });
    await window.ethereum.request({
      method: "wallet_switchEthereumChain",
      params: [{ chainId: chainIdHex }],
    });
  }
  currentChain = await window.ethereum.request({ method: "eth_chainId" });
  if (currentChain.toLowerCase() !== chainIdHex.toLowerCase()) {
    throw new Error("MetaMask is not connected to the local Hardhat network");
  }
}

async function connectWallet() {
  await ensureLocalNetwork();
  const provider = new ethers.BrowserProvider(window.ethereum);
  const code = await provider.getCode(appConfig.contract_address);
  if (!code || code === "0x") throw new Error("No Ticketing contract exists at the configured address");
  try {
    await new ethers.Contract(appConfig.contract_address, TICKETING_ABI, provider).organizer();
  } catch (_error) {
    throw new Error("The configured address is not the expected Ticketing contract");
  }
  const signer = await provider.getSigner();
  byId("wallet-status").textContent = `Connected wallet: ${await signer.getAddress()}`;
  return { provider, signer };
}

async function getContract(signer) {
  return new ethers.Contract(appConfig.contract_address, TICKETING_ABI, signer);
}

async function loadEvents() {
  const response = await fetch("/events");
  if (!response.ok) throw new Error("Could not load event display details");
  const events = await response.json();
  const select = byId("event-select");
  select.replaceChildren();
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = events.length ? "Choose an event" : "No events yet";
  select.append(placeholder);

  const list = byId("event-list");
  list.replaceChildren();
  if (!events.length) {
    const item = document.createElement("li");
    item.textContent = "No events have been added to SQLite yet.";
    list.append(item);
  }

  for (const event of events) {
    const option = document.createElement("option");
    option.value = event.event_id;
    option.textContent = `${event.title} · ${event.event_date}`;
    select.append(option);

    const item = document.createElement("li");
    item.textContent = `${event.title} — ${event.event_date}, ${event.location}`;
    list.append(item);
  }
}

async function refreshSaleInfo() {
  const eventId = byId("event-select").value;
  selectedEvent = null;
  const display = byId("sale-info");
  if (!eventId) {
    display.textContent = "Select an event to read its price and remaining capacity.";
    return;
  }
  display.textContent = "Reading price and capacity from the contract…";
  const response = await fetch(`/events/${eventId}/purchase-info`);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Could not read sale information");
  selectedEvent = data;
  display.textContent = `${ethers.formatEther(BigInt(data.ticket_price_wei))} ETH per ticket · ${data.tickets_available} of ${data.max_capacity} available`;
}

async function postJson(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
  });
  const data = await response.json();
  if (!response.ok && response.status !== 202) {
    throw new Error(data.error || data.message || `Request failed (${response.status})`);
  }
  return { response, data };
}

function clearOrganizerSession() {
  organizerSessionToken = null;
  organizerWalletAddress = null;
  sessionStorage.removeItem("organizerSessionToken");
  byId("organizer-status").textContent = "Organizer is not signed in.";
  byId("organizer-sign-in").disabled = false;
  byId("organizer-sign-out").disabled = true;
  byId("organizer-gate").hidden = false;
  byId("organizer-dashboard").hidden = true;
}

async function checkOrganizerSession() {
  if (!organizerSessionToken) return null;
  const response = await fetch("/api/organizer/session", {
    headers: { Authorization: `Bearer ${organizerSessionToken}` },
    cache: "no-store",
  });
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401 || response.status === 403) clearOrganizerSession();
    throw new Error(data.error || `Organizer session check failed (${response.status})`);
  }
  organizerWalletAddress = data.wallet_address;
  byId("organizer-status").textContent = `Signed in as organizer: ${organizerWalletAddress}`;
  byId("sidebar-organizer-wallet").textContent = shortWallet(organizerWalletAddress);
  byId("dashboard-organizer-wallet").textContent = shortWallet(organizerWalletAddress);
  byId("organizer-sign-in").disabled = true;
  byId("organizer-sign-out").disabled = false;
  byId("organizer-gate").hidden = true;
  byId("organizer-dashboard").hidden = false;
  return data;
}

async function restoreOrganizerSession() {
  if (!organizerSessionToken) return;
  try {
    await checkOrganizerSession();
    await loadOrganizerDashboard();
  } catch (error) {
    byId("organizer-status").textContent = error.message;
  }
}

async function signInOrganizer() {
  const button = byId("organizer-sign-in");
  setBusy(button, true, "Verifying organizer wallet…");
  try {
    await loadConfig();
    const { signer } = await connectWallet();
    const { data: challenge } = await postJson("/api/organizer/challenge", {});
    const signature = await signer.signMessage(challenge.message);
    const { data: session } = await postJson("/api/organizer/verify-wallet", {
      challenge: challenge.challenge,
      signature,
    });
    organizerSessionToken = session.session_token;
    sessionStorage.setItem("organizerSessionToken", organizerSessionToken);
    await checkOrganizerSession();
    await loadOrganizerDashboard();
  } catch (error) {
    if (error.code === 4001) {
      byId("organizer-status").textContent = "MetaMask signature was rejected.";
    } else {
      byId("organizer-status").textContent = error.message;
    }
    if (!organizerWalletAddress) {
      organizerSessionToken = null;
      sessionStorage.removeItem("organizerSessionToken");
      byId("organizer-sign-out").disabled = true;
    }
  } finally {
    setBusy(button, false);
    if (organizerSessionToken && organizerWalletAddress) button.disabled = true;
  }
}

async function signOutOrganizer(message = "Organizer is not signed in.") {
  const token = organizerSessionToken;
  clearOrganizerSession();
  if (token) {
    try {
      await fetch("/api/organizer/logout", {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
        cache: "no-store",
      });
    } catch (_error) {
      // Clear the local credential even if the server cannot be reached.
    }
  }
  byId("organizer-status").textContent = message;
  byId("sidebar-organizer-wallet").textContent = "Not signed in";
  byId("dashboard-organizer-wallet").textContent = "—";
}

function shortWallet(address) {
  return typeof address === "string" && address.length > 12
    ? `${address.slice(0, 6)}…${address.slice(-4)}`
    : (address || "—");
}

function showDashboardView(name) {
  document.querySelectorAll("[data-dashboard-panel]").forEach((panel) => {
    panel.hidden = panel.dataset.dashboardPanel !== name;
  });
  document.querySelectorAll("[data-dashboard-view]").forEach((button) => {
    const active = button.dataset.dashboardView === name;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  const activeButton = document.querySelector(`[data-dashboard-view="${name}"]`);
  byId("current-view-title").textContent = activeButton?.textContent.trim().slice(1).trim() || "Overview";
  byId("organizer-dashboard").classList.remove("sidebar-open");
  byId("sidebar-toggle").setAttribute("aria-expanded", "false");
  window.scrollTo(0, 0);
  if (name === "attendees" && byId("attendee-event-select").value) loadAttendeeReport().catch(showDashboardError);
  if (name === "revenue") loadOrganizerRevenue().catch(showDashboardError);
  if (name === "staff") loadStaffRoster().catch(showDashboardError);
  if (name === "checkins") loadOrganizerCheckIns().catch(showDashboardError);
}

function showDashboardError(error) {
  const message = error?.message || "Could not load dashboard information.";
  setMessage(message, "error");
}

function setState(id, message, kind = "info") {
  const element = byId(id);
  element.textContent = message;
  element.dataset.kind = kind;
  element.classList.toggle("error", kind === "error");
}

async function organizerApiRequest(path, options = {}) {
  if (!organizerSessionToken) throw new Error("Sign in with the organizer wallet to continue.");
  const headers = new Headers(options.headers || {});
  headers.set("Authorization", `Bearer ${organizerSessionToken}`);
  if (options.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const response = await fetch(path, { ...options, headers, cache: "no-store" });
  let data;
  try { data = await response.json(); } catch (_error) { data = {}; }
  if (response.status === 401 || response.status === 403) {
    clearOrganizerSession();
    byId("organizer-status").textContent = data.error || "Your organizer session expired or was revoked. Sign in again.";
    throw new Error(data.error || "Organizer session expired. Sign in again.");
  }
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function makeCell(row, value, className = "") {
  const cell = document.createElement("td");
  cell.textContent = value == null || value === "" ? "—" : String(value);
  if (className) cell.className = className;
  row.append(cell);
  return cell;
}

function makeRow(body, values) {
  const row = document.createElement("tr");
  values.forEach((value) => makeCell(row, value));
  body.append(row);
  return row;
}

function formatWeiAsEth(wei) {
  try { return `${ethers.formatEther(BigInt(wei))} ETH`; }
  catch (_error) { return "Unavailable"; }
}

function formatCount(value) {
  try { return BigInt(value).toLocaleString(); }
  catch (_error) { return String(value ?? "—"); }
}

function fillEventSelectors() {
  ["attendee-event-select", "checkin-event-filter"].forEach((id) => {
    const select = byId(id);
    const selected = select.value;
    const first = select.options[0];
    select.replaceChildren(first);
    organizerEvents.forEach((event) => {
      const option = document.createElement("option");
      option.value = String(event.event_id);
      option.textContent = `${event.title} · ${event.event_date}`;
      select.append(option);
    });
    if ([...select.options].some((option) => option.value === selected)) select.value = selected;
  });
}

function renderOverviewEvents() {
  const list = byId("overview-events-list");
  list.replaceChildren();
  if (!organizerEvents.length) {
    setState("overview-events-state", "No events have been created yet.");
    return;
  }
  setState("overview-events-state", "Showing your latest events.");
  organizerEvents.slice(0, 4).forEach((event) => {
    const item = document.createElement("article");
    item.className = "compact-event";
    const copy = document.createElement("div");
    const title = document.createElement("strong");
    title.textContent = event.title;
    const details = document.createElement("span");
    details.textContent = `${event.event_date} · ${event.location}`;
    copy.append(title, details);
    const issued = document.createElement("span");
    issued.className = "compact-event-count";
    issued.textContent = `${event.tickets_sold} issued`;
    item.append(copy, issued);
    list.append(item);
  });
}

function renderOrganizerEvents() {
  const list = byId("organizer-event-list");
  list.replaceChildren();
  if (!organizerEvents.length) {
    setState("organizer-events-state", "No events found. Use Create Event to add the first one.");
    return;
  }
  setState("organizer-events-state", `${organizerEvents.length} event${organizerEvents.length === 1 ? "" : "s"} loaded from the contract and SQLite.`);
  organizerEvents.forEach((event) => {
    const card = document.createElement("article");
    card.className = "event-card";
    const heading = document.createElement("div");
    heading.className = "event-card-heading";
    const titleWrap = document.createElement("div");
    const title = document.createElement("h2");
    title.textContent = event.title;
    const subtitle = document.createElement("p");
    subtitle.textContent = `${event.event_date} · ${event.location}`;
    titleWrap.append(title, subtitle);
    const id = document.createElement("span");
    id.className = "event-id-pill";
    id.textContent = `Event ${event.event_id}`;
    heading.append(titleWrap, id);
    const description = document.createElement("p");
    description.className = "event-description";
    description.textContent = event.description || "No description provided.";
    const stats = document.createElement("div");
    stats.className = "event-stats";
    [
      ["Price", formatWeiAsEth(event.ticket_price_wei)],
      ["Capacity", event.maximum_capacity],
      ["Tickets issued", `${event.tickets_sold} / ${event.maximum_capacity}`],
      ["Remaining", event.remaining_capacity],
    ].forEach(([label, value]) => {
      const metric = document.createElement("div");
      const key = document.createElement("span");
      key.textContent = label;
      const val = document.createElement("strong");
      val.textContent = String(value);
      metric.append(key, val);
      stats.append(metric);
    });
    const note = document.createElement("p");
    note.className = "subtle-note";
    note.textContent = "Tickets issued may include complimentary tickets; this is not the paid ticket count.";
    const actions = document.createElement("div");
    actions.className = "form-actions";
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "button-secondary";
    edit.textContent = "Edit details";
    edit.addEventListener("click", () => openEventEdit(event));
    actions.append(edit);
    card.append(heading, description, stats, note, actions);
    list.append(card);
  });
}

async function loadOrganizerEvents() {
  setState("organizer-events-state", "Loading events…");
  setState("overview-events-state", "Loading event summary…");
  byId("metric-event-count").textContent = "—";
  byId("organizer-event-list").replaceChildren();
  byId("overview-events-list").replaceChildren();
  let data;
  try { data = await organizerApiRequest("/api/organizer/events"); }
  catch (error) {
    organizerEvents = [];
    fillEventSelectors();
    setState("organizer-events-state", error.message, "error");
    setState("overview-events-state", error.message, "error");
    throw error;
  }
  if (!Array.isArray(data)) throw new Error("Organizer event response was not a list.");
  organizerEvents = data;
  byId("metric-event-count").textContent = String(data.length);
  fillEventSelectors();
  renderOrganizerEvents();
  renderOverviewEvents();
  return data;
}

function openEventEdit(event) {
  byId("edit-event-id").value = event.event_id;
  byId("edit-event-title").value = event.title || "";
  byId("edit-event-date").value = event.event_date || "";
  byId("edit-event-location").value = event.location || "";
  byId("edit-event-description").value = event.description || "";
  byId("event-edit-status").textContent = "Only display details are editable; price and capacity stay on-chain.";
  byId("event-edit-panel").hidden = false;
  byId("event-edit-panel").scrollIntoView({ behavior: "smooth", block: "start" });
}

async function saveEventEdit(event) {
  event.preventDefault();
  const button = byId("save-event-edit");
  setBusy(button, true, "Saving details…");
  byId("event-edit-status").textContent = "";
  try {
    const eventId = byId("edit-event-id").value;
    await organizerApiRequest(`/api/organizer/events/${encodeURIComponent(eventId)}`, {
      method: "PATCH",
      body: JSON.stringify({
        title: byId("edit-event-title").value.trim(),
        event_date: byId("edit-event-date").value,
        location: byId("edit-event-location").value.trim(),
        description: byId("edit-event-description").value.trim(),
      }),
    });
    await loadOrganizerEvents();
    byId("event-edit-panel").hidden = true;
    setMessage("Event display details updated.", "success");
  } catch (error) {
    byId("event-edit-status").textContent = error.message;
    byId("event-edit-status").dataset.kind = "error";
  } finally { setBusy(button, false); }
}

async function loadOrganizerRevenue() {
  setState("revenue-state", "Loading verified purchase records…");
  byId("revenue-total-eth").textContent = "—";
  byId("revenue-total-wei").textContent = "Loading verified sales…";
  byId("revenue-paid-tickets").textContent = "—";
  byId("revenue-purchase-count").textContent = "—";
  byId("metric-paid-tickets").textContent = "—";
  byId("metric-gross-revenue").textContent = "—";
  byId("metric-gross-wei").textContent = "Verified purchase total";
  byId("revenue-body").replaceChildren();
  let report;
  try { report = await organizerApiRequest("/api/organizer/revenue"); }
  catch (error) { setState("revenue-state", error.message, "error"); throw error; }
  byId("revenue-total-eth").textContent = formatWeiAsEth(report.total_gross_revenue_wei);
  byId("revenue-total-wei").textContent = `${report.total_gross_revenue_wei} wei · gross verified payments`;
  byId("revenue-paid-tickets").textContent = formatCount(report.total_paid_tickets);
  byId("revenue-purchase-count").textContent = formatCount(report.total_verified_purchases);
  byId("metric-paid-tickets").textContent = formatCount(report.total_paid_tickets);
  byId("metric-gross-revenue").textContent = formatWeiAsEth(report.total_gross_revenue_wei);
  byId("metric-gross-wei").textContent = `${report.total_gross_revenue_wei} wei · gross sales`;
  const body = byId("revenue-body");
  body.replaceChildren();
  byId("event-revenue-detail").hidden = true;
  (report.events || []).forEach((item) => {
    const row = document.createElement("tr");
    const nameCell = document.createElement("td");
    const detailButton = document.createElement("button");
    detailButton.type = "button";
    detailButton.className = "table-link";
    detailButton.textContent = `${item.event_title} (#${item.event_id})`;
    detailButton.addEventListener("click", async () => {
      const detail = byId("event-revenue-detail");
      detail.hidden = false;
      detail.textContent = "Loading event revenue…";
      try {
        const eventReport = await organizerApiRequest(`/api/organizer/events/${encodeURIComponent(item.event_id)}/revenue`);
        detail.textContent = `${eventReport.event_title}: ${eventReport.gross_revenue_wei} wei gross from ${eventReport.paid_ticket_quantity} paid tickets and ${eventReport.verified_purchase_count} verified purchases.`;
      } catch (error) { detail.textContent = error.message; }
    });
    nameCell.append(detailButton);
    row.append(nameCell);
    [item.gross_revenue_wei, formatCount(item.paid_ticket_quantity), formatCount(item.verified_purchase_count)]
      .forEach((value) => makeCell(row, value));
    body.append(row);
  });
  const excludedHistoricalCount = Number(report.excluded_historical_purchase_count || 0);
  const historicalNote = excludedHistoricalCount > 0
    ? ` Excluded ${formatCount(excludedHistoricalCount)} historical purchase record(s) for events absent from the current contract.`
    : "";
  setState(
    "revenue-state",
    `${report.events?.length ? "Revenue reflects verified purchases only." : "No verified purchases yet."}${historicalNote}`
  );
  return report;
}

async function loadAttendeeReport() {
  const eventId = byId("attendee-event-select").value;
  const body = byId("attendee-report-body");
  body.replaceChildren();
  byId("attendee-report-summary").hidden = true;
  if (!eventId) { setState("attendee-report-state", "Choose an event to load its report."); return; }
  setState("attendee-report-state", "Verifying ticket records on the blockchain…");
  let report;
  try { report = await organizerApiRequest(`/api/organizer/events/${encodeURIComponent(eventId)}/attendees`); }
  catch (error) { setState("attendee-report-state", error.message, "error"); throw error; }
  const summary = report.summary || {};
  byId("attendee-report-summary").textContent = `Tickets issued: ${summary.total_tickets_sold ?? "—"} · Claimed: ${summary.claimed_tickets ?? "—"} · Checked in: ${summary.checked_in_tickets ?? "—"} · Not checked in: ${summary.not_checked_in_tickets ?? "—"}`;
  byId("attendee-report-summary").hidden = false;
  (report.tickets || []).forEach((ticket) => makeRow(body, [
    ticket.ticket_id,
    ticket.claim_status === "claimed" ? (ticket.attendee_name || "Claimed") : "Not claimed",
    ticket.purchaser_wallet_address,
    ticket.claim_status,
    ticket.check_in_status,
  ]));
  setState("attendee-report-state", report.tickets?.length ? `${report.event_title}: ${report.tickets.length} ticket records. Email addresses are hidden in this view.` : "No ticket records are available for this event.");
}

async function loadStaffRoster() {
  setState("staff-roster-state", "Checking current on-chain staff authorization…");
  byId("staff-roster-list").replaceChildren();
  let result;
  try { result = await organizerApiRequest("/api/organizer/staff"); }
  catch (error) { setState("staff-roster-state", error.message, "error"); throw error; }
  const list = byId("staff-roster-list");
  list.replaceChildren();
  (result.staff_wallets || []).forEach((wallet) => {
    const item = document.createElement("li");
    const code = document.createElement("code");
    code.textContent = wallet;
    const badge = document.createElement("span");
    badge.textContent = "Authorized";
    badge.className = "status-badge success";
    item.append(code, badge);
    list.append(item);
  });
  setState("staff-roster-state", result.staff_wallets?.length ? `${result.staff_wallets.length} currently authorized wallet${result.staff_wallets.length === 1 ? "" : "s"}.` : "No staff wallets are currently authorized.");
}

function renderCheckIns(records) {
  const body = byId("checkin-history-body");
  body.replaceChildren();
  records.forEach((record) => makeRow(body, [
    record.ticket_id,
    record.event_id,
    record.staff_wallet_address,
    record.transaction_hash,
    record.block_timestamp,
  ]));
  setState("checkin-history-state", records.length ? `${records.length} blockchain-confirmed check-in${records.length === 1 ? "" : "s"}.` : "No successful check-ins found.");
}

async function loadOrganizerCheckIns(eventId = "") {
  setState("checkin-history-state", "Loading on-chain check-in events…");
  byId("checkin-history-body").replaceChildren();
  const path = eventId
    ? `/api/organizer/events/${encodeURIComponent(eventId)}/check-ins`
    : "/api/organizer/check-ins";
  let result;
  try { result = await organizerApiRequest(path); }
  catch (error) {
    organizerCheckIns = [];
    setState("checkin-history-state", error.message, "error");
    if (!eventId) {
      byId("metric-checkins").textContent = "—";
      byId("overview-checkins-list").replaceChildren();
      setState("overview-checkins-state", error.message, "error");
    }
    throw error;
  }
  organizerCheckIns = Array.isArray(result.check_ins) ? result.check_ins : [];
  renderCheckIns(organizerCheckIns);
  if (!eventId) {
    byId("metric-checkins").textContent = organizerCheckIns.length.toLocaleString();
    const recent = byId("overview-checkins-list");
    recent.replaceChildren();
    organizerCheckIns.slice(-5).reverse().forEach((record) => {
      const item = document.createElement("div");
      item.className = "activity-item";
      const title = document.createElement("strong");
      title.textContent = `Ticket ${record.ticket_id} checked in`;
      const detail = document.createElement("span");
      detail.textContent = `Event ${record.event_id} · ${record.block_timestamp}`;
      item.append(title, detail);
      recent.append(item);
    });
    setState("overview-checkins-state", organizerCheckIns.length ? `${organizerCheckIns.length} successful check-ins recorded on-chain.` : "No check-ins recorded yet.");
  } else {
    renderCheckIns(organizerCheckIns);
  }
}

async function loadOrganizerDashboard() {
  const jobs = [
    ["events", loadOrganizerEvents],
    ["revenue", loadOrganizerRevenue],
    ["check-ins", () => loadOrganizerCheckIns()],
  ];
  const results = await Promise.allSettled(jobs.map(([, load]) => load()));
  results.forEach((result, index) => {
    if (result.status === "rejected") {
      const [name] = jobs[index];
      const message = `${name[0].toUpperCase()}${name.slice(1)} could not be loaded: ${result.reason?.message || "request failed"}`;
      setMessage(message, "error");
      if (name === "events") {
        setState("organizer-events-state", message, "error");
        setState("overview-events-state", message, "error");
      } else if (name === "revenue") setState("revenue-state", message, "error");
      else setState("overview-checkins-state", message, "error");
    }
  });
}

function getEventFormDetails() {
  return {
    event_id: byId("event-id").value.trim(),
    title: byId("event-title").value.trim(),
    description: byId("event-description").value.trim(),
    event_date: byId("event-date").value,
    location: byId("event-location").value.trim(),
  };
}

async function signAndSaveEventDetails(transactionHash) {
  const { signer } = await connectWallet();
  const details = getEventFormDetails();
  const message = [
    "Ticketing event metadata",
    transactionHash.toLowerCase(),
    BigInt(details.event_id).toString(),
    details.title,
    details.description,
    details.event_date,
    details.location,
  ].join("\n");
  const metadataSignature = await signer.signMessage(message);
  const result = await postJson("/api/events/verify-creation", {
    transaction_hash: transactionHash,
    title: details.title,
    description: details.description,
    event_date: details.event_date,
    location: details.location,
    metadata_signature: metadataSignature,
  });
  return result.data;
}

async function createEvent(event) {
  event.preventDefault();
  const button = event.submitter;
  setBusy(button, true, "Waiting for MetaMask…");
  try {
    await loadConfig();
    const { signer } = await connectWallet();
    const details = getEventFormDetails();
    const eventId = BigInt(details.event_id);
    const priceWei = ethers.parseEther(byId("event-price").value.trim());
    const capacity = BigInt(byId("event-capacity").value);
    const contract = await getContract(signer);
    const transaction = await contract.createEvent(eventId, priceWei, capacity);
    byId("event-transaction-hash").value = transaction.hash;
    setMessage("Event transaction sent. Waiting for it to be mined…");
    await transaction.wait();
    await signAndSaveEventDetails(transaction.hash);
    setMessage("Event created and its display details were saved.", "success");
    await loadEvents();
    await refreshSaleInfo();
    if (organizerSessionToken) await loadOrganizerEvents().catch(showDashboardError);
  } catch (error) {
    const hash = byId("event-transaction-hash").value;
    setMessage(`${error.message}${hash ? ` · Event transaction: ${hash}. Use the retry button if it was mined.` : ""}`, "error");
  } finally {
    setBusy(button, false);
  }
}

async function retrySaveEventDetails() {
  const button = byId("save-event-details");
  setBusy(button, true, "Verifying event…");
  try {
    const hash = byId("event-transaction-hash").value.trim();
    await signAndSaveEventDetails(hash);
    setMessage("Event details verified and saved.", "success");
    await loadEvents();
    await refreshSaleInfo();
    if (organizerSessionToken) await loadOrganizerEvents().catch(showDashboardError);
  } catch (error) {
    setMessage(error.message, "error");
  } finally {
    setBusy(button, false);
  }
}

async function withdrawFunds() {
  const button = byId("withdraw-funds");
  setBusy(button, true, "Waiting for MetaMask");
  try {
    await loadConfig();
    const { signer } = await connectWallet();
    const contract = await getContract(signer);
    const transaction = await contract.withdraw();
    setMessage(`Withdrawal submitted: ${transaction.hash}`);
    await transaction.wait();
    setMessage("Collected ETH was sent to the organizer wallet.", "success");
  } catch (error) {
    setMessage(error.message, "error");
  } finally {
    setBusy(button, false);
  }
}

async function changeStaffAuthorization(authorized) {
  const address = byId("staff-address").value.trim();
  if (!ethers.isAddress(address)) throw new Error("Enter a valid staff wallet address");
  await loadConfig();
  const { signer } = await connectWallet();
  const contract = await getContract(signer);
  const organizer = await contract.organizer();
  if ((await signer.getAddress()).toLowerCase() !== organizer.toLowerCase()) {
    throw new Error("Only the organizer wallet can change staff authorization");
  }
  const transaction = authorized
    ? await contract.authorizeStaff(address)
    : await contract.removeStaff(address);
  setMessage("Staff authorization transaction is waiting for confirmation…");
  await transaction.wait();
  setMessage(authorized ? "Staff wallet authorized on-chain." : "Staff wallet authorization removed on-chain.", "success");
  await loadStaffRoster().catch(showDashboardError);
}

async function authorizeStaffForm(event) {
  event.preventDefault();
  const button = byId("authorize-staff");
  setBusy(button, true, "Waiting for organizer wallet…");
  try {
    await changeStaffAuthorization(true);
  } catch (error) {
    setMessage(error.code === 4001 ? "MetaMask authorization transaction was rejected." : error.message, "error");
  } finally {
    setBusy(button, false);
  }
}

async function removeStaffAuthorization() {
  const button = byId("remove-staff");
  setBusy(button, true, "Waiting for organizer wallet…");
  try {
    await changeStaffAuthorization(false);
  } catch (error) {
    setMessage(error.code === 4001 ? "MetaMask removal transaction was rejected." : error.message, "error");
  } finally {
    setBusy(button, false);
  }
}

async function signInStaff() {
  const button = byId("staff-sign-in");
  setBusy(button, true, "Checking staff wallet…");
  try {
    await loadConfig();
    const { signer } = await connectWallet();
    const address = await signer.getAddress();
    const contract = await getContract(signer);
    if (!(await contract.authorizedStaff(address))) {
      throw new Error("This wallet is not authorized for staff check-in");
    }
    const { data: challenge } = await postJson("/api/staff/challenge", {});
    const signature = await signer.signMessage(challenge.message);
    const { data: session } = await postJson("/api/staff/verify-wallet", {
      challenge: challenge.challenge,
      signature,
    });
    staffSessionToken = session.session_token;
    staffWalletAddress = session.wallet_address;
    byId("staff-status").textContent = `Signed in: ${staffWalletAddress} (session expires in ${session.expires_in_seconds} seconds).`;
    byId("staff-sign-in").disabled = true;
    byId("staff-sign-out").disabled = false;
    byId("start-camera-scan").disabled = false;
    byId("manual-qr-submit").disabled = false;
  } catch (error) {
    byId("staff-status").textContent = error.code === 4001 ? "MetaMask signature was rejected." : error.message;
  } finally {
    setBusy(button, false);
  }
}

async function signOutStaff() {
  stopCameraScan();
  if (staffSessionToken) {
    try {
      await fetch("/api/staff/logout", {
        method: "POST",
        headers: { Authorization: `Bearer ${staffSessionToken}` },
      });
    } catch (_error) {
      // Clearing the in-memory token still signs this browser out locally.
    }
  }
  staffSessionToken = null;
  staffWalletAddress = null;
  checkedTicket = null;
  byId("staff-ticket-details").replaceChildren();
  byId("confirm-check-in").hidden = true;
  byId("staff-status").textContent = "Staff is not signed in.";
  byId("staff-sign-in").disabled = false;
  byId("staff-sign-out").disabled = true;
  byId("start-camera-scan").disabled = true;
  byId("manual-qr-submit").disabled = true;
}

async function postStaffScan(token) {
  if (!staffSessionToken) throw new Error("Sign in with an authorized staff wallet first");
  if (isProcessingScan) return;
  isProcessingScan = true;
  checkedTicket = null;
  byId("confirm-check-in").hidden = true;
  byId("staff-ticket-details").replaceChildren();
  byId("staff-status").textContent = "Verifying QR token, ticket, and current on-chain status…";
  try {
    const response = await fetch("/api/staff/scan", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${staffSessionToken}`,
      },
      body: JSON.stringify({ qr_token: token }),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `Scan verification failed (${response.status})`);
    checkedTicket = data;
    const details = byId("staff-ticket-details");
    [
      `Attendee: ${data.attendee_name}`,
      `Event: ${data.event_title} (${data.event_date})`,
      `Location: ${data.event_location}`,
      `Ticket: ${data.ticket_id}`,
      "Blockchain status: valid and not yet checked in",
    ].forEach((text) => {
      const paragraph = document.createElement("p");
      paragraph.textContent = text;
      details.append(paragraph);
    });
    byId("confirm-check-in").hidden = false;
    byId("staff-status").textContent = "Check the attendee's identity, then confirm check-in.";
  } catch (error) {
    byId("staff-status").textContent = error.message;
  } finally {
    isProcessingScan = false;
  }
}

async function startCameraScan() {
  if (!staffSessionToken) {
    byId("staff-status").textContent = "Sign in before using the scanner.";
    return;
  }
  if (!window.ZXingBrowser || !window.ZXingBrowser.BrowserQRCodeReader) {
    byId("staff-status").textContent = "Camera scanner is unavailable. Paste the QR token in the manual field instead.";
    return;
  }
  const video = byId("staff-camera");
  const reader = new window.ZXingBrowser.BrowserQRCodeReader();
  byId("staff-status").textContent = "Allow camera access and point it at the attendee's QR code.";
  try {
    scannerControls = await reader.decodeFromVideoDevice(undefined, video, (result, error, controls) => {
      if (result) {
        controls.stop();
        scannerControls = null;
        video.hidden = true;
        postStaffScan(result.getText());
      } else if (error && !["NotFoundException", "ChecksumException", "FormatException"].includes(error.name)) {
        byId("staff-status").textContent = `Camera scan stopped: ${error.message}. Use manual token entry if needed.`;
      }
    });
    video.hidden = false;
    byId("stop-camera-scan").disabled = false;
  } catch (error) {
    video.hidden = true;
    byId("staff-status").textContent = `Camera unavailable or permission denied: ${error.message}. Use manual token entry.`;
  }
}

function stopCameraScan() {
  if (scannerControls) scannerControls.stop();
  scannerControls = null;
  const video = byId("staff-camera");
  if (video) video.hidden = true;
  if (byId("stop-camera-scan")) byId("stop-camera-scan").disabled = true;
}

async function checkInOnChain() {
  const button = byId("confirm-check-in");
  if (!checkedTicket || !staffSessionToken) return;
  if (!window.confirm(`Confirm check-in for ${checkedTicket.attendee_name}, ticket ${checkedTicket.ticket_id}, at ${checkedTicket.event_title}? The blockchain status will become used.`)) return;
  setBusy(button, true, "Waiting for MetaMask…");
  try {
    await loadConfig();
    const { signer } = await connectWallet();
    const wallet = await signer.getAddress();
    if (!staffWalletAddress || wallet.toLowerCase() !== staffWalletAddress.toLowerCase()) {
      throw new Error("The connected MetaMask account changed. Sign in again with the authorized staff wallet.");
    }
    const contract = await getContract(signer);
    if (!(await contract.authorizedStaff(wallet))) {
      throw new Error("This wallet is no longer authorized for staff check-in");
    }
    const currentTicket = await contract.getTicket(BigInt(checkedTicket.ticket_id));
    if (currentTicket.used) throw new Error("This ticket has already been checked in on-chain");

    const transaction = await contract.checkIn(BigInt(checkedTicket.ticket_id));
    byId("staff-status").textContent = `Check-in transaction ${transaction.hash} submitted. Waiting for the chain…`;
    const receipt = await transaction.wait();
    if (!receipt || Number(receipt.status) !== 1) throw new Error("The blockchain transaction failed");
    const refreshed = await contract.getTicket(BigInt(checkedTicket.ticket_id));
    if (!refreshed.used) throw new Error("Transaction confirmed, but the chain still reports this ticket as unused");
    // The existing public lookup performs a read-only chain check and updates SQLite's status cache.
    try {
      await fetch(`/tickets/${checkedTicket.ticket_id}`);
    } catch (_error) {
      // The chain is authoritative; a status-cache refresh can be retried later.
    }
    byId("staff-status").textContent = `Check-in confirmed on-chain for ticket ${checkedTicket.ticket_id}.`;
    checkedTicket = null;
    byId("confirm-check-in").hidden = true;
    byId("staff-ticket-details").replaceChildren();
    if (organizerSessionToken) await loadOrganizerCheckIns().catch(showDashboardError);
  } catch (error) {
    byId("staff-status").textContent = error.code === 4001
      ? "MetaMask transaction was rejected. The ticket was not checked in."
      : (error.shortMessage || error.message || "Check-in failed. The ticket was not marked successful.");
  } finally {
    setBusy(button, false);
  }
}

async function verifyPurchaseHash() {
  const button = byId("verify-purchase");
  setBusy(button, true, "Verifying transaction…");
  try {
    const hash = byId("purchase-transaction-hash").value.trim();
    const { response, data } = await postJson("/api/purchases/verify", {
      transaction_hash: hash,
    });
    if (response.status === 202) {
      setMessage("Transaction is still pending. Retry in a moment.");
      return;
    }
    const repeated = data.already_processed ? " (already recorded)" : "";
    byId("purchase-result").textContent = `Verified${repeated}: ticket IDs ${data.ticket_ids.join(", ")}`;
    const claimMessage = [
      "Ticketing claim authorization codes",
      String(appConfig.chain_id),
      appConfig.contract_address.toLowerCase(),
      hash.toLowerCase(),
    ].join("\n");
    const { signer } = await connectWallet();
    setMessage("Sign the request in MetaMask to create or rotate private claim codes.");
    const signature = await signer.signMessage(claimMessage);
    const issued = await postJson("/api/purchases/claim-codes", {
      transaction_hash: hash,
      signature,
    });
    renderClaimCodes(issued.data.claim_codes);
    setMessage("Purchase verified. Save and securely share each ticket's claim code.", "success");
    await refreshSaleInfo();
  } catch (error) {
    setMessage(error.message, "error");
  } finally {
    setBusy(button, false);
  }
}

function renderClaimCodes(codes) {
  const container = byId("claim-code-list");
  container.replaceChildren();
  const title = document.createElement("p");
  title.textContent = "Private claim codes (shown only once; requesting new codes invalidates these):";
  container.append(title);
  for (const item of codes) {
    const line = document.createElement("div");
    line.className = "claim-code-line";
    const label = document.createElement("strong");
    label.textContent = `Ticket ${item.ticket_id}: `;
    const code = document.createElement("code");
    code.textContent = item.claim_code;
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "secondary";
    copy.textContent = "Copy code";
    copy.addEventListener("click", async () => {
      await navigator.clipboard.writeText(item.claim_code);
      setMessage(`Claim code for ticket ${item.ticket_id} copied. Share it privately.`, "success");
    });
    line.append(label, code, copy);
    container.append(line);
  }
}

let pendingClaimDetails = null;

async function requestClaimOtp(event) {
  event.preventDefault();
  const button = byId("request-otp");
  setBusy(button, true, "Checking ticket…");
  try {
    pendingClaimDetails = {
      ticket_id: byId("claim-ticket-id").value.trim(),
      claim_code: byId("claim-code").value.trim(),
      attendee_name: byId("attendee-name").value.trim(),
      attendee_email: byId("attendee-email").value.trim(),
    };
    const { data } = await postJson("/api/claims/request-otp", pendingClaimDetails);
    byId("claim-otp-form").hidden = false;
    byId("claim-message").textContent = data.message;
    byId("claimed-qr").replaceChildren();
  } catch (error) {
    byId("claim-message").textContent = error.message;
  } finally {
    setBusy(button, false);
  }
}

async function verifyClaimOtp(event) {
  event.preventDefault();
  const button = byId("verify-otp");
  setBusy(button, true, "Verifying…");
  try {
    if (!pendingClaimDetails) throw new Error("Request a verification code first");
    const { data } = await postJson("/api/claims/verify-otp", {
      ...pendingClaimDetails,
      otp: byId("claim-otp").value.trim(),
    });
    const image = document.createElement("img");
    image.alt = "Your private ticket QR code. Keep it safe and show it to event staff.";
    image.src = data.qr_code;
    image.width = 260;
    image.height = 260;
    const download = document.createElement("a");
    download.href = data.qr_code;
    download.download = `ticket-${data.ticket_id}-qr.svg`;
    download.textContent = "Download QR code";
    const tokenDetails = document.createElement("details");
    const tokenSummary = document.createElement("summary");
    tokenSummary.textContent = "Show private token for manual check-in fallback";
    const tokenValue = document.createElement("code");
    tokenValue.className = "private-qr-token";
    tokenValue.textContent = data.qr_token;
    tokenDetails.append(tokenSummary, tokenValue);
    const holder = byId("claimed-qr");
    holder.replaceChildren(image, download, tokenDetails);
    byId("claim-message").textContent = data.message;
    byId("claim-otp-form").hidden = true;
    byId("claim-code").value = "";
    byId("attendee-name").value = "";
    byId("attendee-email").value = "";
    byId("claim-otp").value = "";
    pendingClaimDetails = null;
  } catch (error) {
    byId("claim-message").textContent = error.message;
  } finally {
    setBusy(button, false);
  }
}

async function buyTickets() {
  const button = byId("buy-tickets");
  setBusy(button, true, "Waiting for MetaMask…");
  try {
    await loadConfig();
    await ensureLocalNetwork();
    if (!selectedEvent || selectedEvent.event_id !== byId("event-select").value) {
      await refreshSaleInfo();
    }
    if (!selectedEvent) throw new Error("Choose an event first");

    const quantityValue = byId("quantity").value;
    if (!/^[1-9][0-9]*$/.test(quantityValue)) throw new Error("Quantity must be a positive whole number");
    const quantity = BigInt(quantityValue);
    if (quantity > BigInt(selectedEvent.tickets_available)) {
      throw new Error("There are not enough tickets left for that quantity");
    }

    const { signer } = await connectWallet();
    const contract = await getContract(signer);
    const totalWei = BigInt(selectedEvent.ticket_price_wei) * quantity;
    const transaction = await contract.purchaseTickets(
      BigInt(selectedEvent.event_id),
      quantity,
      { value: totalWei }
    );
    byId("purchase-transaction-hash").value = transaction.hash;
    setMessage("Purchase submitted. Waiting for the local chain to mine it…");
    await transaction.wait();
    await verifyPurchaseHash();
  } catch (error) {
    const hash = byId("purchase-transaction-hash").value;
    setMessage(`${error.message}${hash ? ` · Transaction hash: ${hash}. Retry verification if the purchase was mined.` : ""}`, "error");
  } finally {
    setBusy(button, false);
  }
}

byId("connect-wallet").addEventListener("click", async () => {
  try {
    await loadConfig();
    await connectWallet();
    setMessage("MetaMask is connected to the local Hardhat network.", "success");
  } catch (error) {
    setMessage(error.message, "error");
  }
});

byId("organizer-sign-in").addEventListener("click", signInOrganizer);
byId("organizer-sign-out").addEventListener("click", () => signOutOrganizer());

async function openRole(role) {
  const pages = { buyer: "buyer-page", staff: "staff-page", organizer: "organizer-page" };
  if (!pages[role]) return;
  byId("role-landing").hidden = true;
  Object.entries(pages).forEach(([key, id]) => { byId(id).hidden = key !== role; });
  window.scrollTo(0, 0);
  if (role === "organizer" && organizerSessionToken) {
    byId("organizer-status").textContent = "Checking organizer session…";
    try {
      await checkOrganizerSession();
      await loadOrganizerDashboard();
    } catch (error) {
      byId("organizer-status").textContent = error.message;
    }
  }
  if (role === "buyer") loadEvents().catch((error) => setMessage(error.message, "error"));
}

function returnToRoleLanding(event) {
  if (event) event.preventDefault();
  ["buyer-page", "staff-page", "organizer-page"].forEach((id) => { byId(id).hidden = true; });
  byId("role-landing").hidden = false;
  window.scrollTo(0, 0);
}

document.querySelectorAll("[data-open-role]").forEach((button) => {
  button.addEventListener("click", () => openRole(button.dataset.openRole));
});
document.querySelectorAll("[data-back-roles]").forEach((button) => {
  button.addEventListener("click", returnToRoleLanding);
});
byId("staff-connect-wallet").addEventListener("click", async () => {
  const button = byId("staff-connect-wallet");
  setBusy(button, true, "Connecting MetaMask…");
  try {
    await loadConfig();
    const { signer } = await connectWallet();
    byId("staff-status").textContent = `Connected wallet ${await signer.getAddress()}. Sign in to verify staff authorization.`;
  } catch (error) {
    byId("staff-status").textContent = error.message;
  } finally { setBusy(button, false); }
});

document.querySelectorAll("[data-dashboard-view]").forEach((button) => {
  button.addEventListener("click", () => showDashboardView(button.dataset.dashboardView));
});
document.querySelectorAll("[data-go-view]").forEach((button) => {
  button.addEventListener("click", (event) => {
    event.preventDefault();
    showDashboardView(button.dataset.goView);
  });
});
byId("sidebar-toggle").addEventListener("click", () => {
  const layout = byId("organizer-dashboard");
  const open = layout.classList.toggle("sidebar-open");
  byId("sidebar-toggle").setAttribute("aria-expanded", String(open));
});
byId("event-edit-form").addEventListener("submit", saveEventEdit);
byId("cancel-event-edit").addEventListener("click", () => { byId("event-edit-panel").hidden = true; });
byId("attendee-event-select").addEventListener("change", () => loadAttendeeReport().catch((error) => setState("attendee-report-state", error.message, "error")));
byId("checkin-event-filter").addEventListener("change", () => loadOrganizerCheckIns(byId("checkin-event-filter").value).catch((error) => setState("checkin-history-state", error.message, "error")));
document.querySelectorAll("[data-load-revenue]").forEach((button) => button.addEventListener("click", () => loadOrganizerRevenue().catch(showDashboardError)));
document.querySelectorAll("[data-load-staff]").forEach((button) => button.addEventListener("click", () => loadStaffRoster().catch(showDashboardError)));
document.querySelectorAll("[data-load-checkins]").forEach((button) => button.addEventListener("click", () => loadOrganizerCheckIns(byId("checkin-event-filter").value).catch(showDashboardError)));
document.querySelectorAll("[data-refresh-dashboard]").forEach((button) => button.addEventListener("click", () => loadOrganizerDashboard()));
document.querySelectorAll("[data-refresh-events]").forEach((button) => button.addEventListener("click", () => loadOrganizerEvents().catch(showDashboardError)));
document.querySelectorAll("[data-refresh-attendees]").forEach((button) => button.addEventListener("click", () => loadAttendeeReport().catch(showDashboardError)));
byId("event-form").addEventListener("submit", createEvent);
byId("save-event-details").addEventListener("click", retrySaveEventDetails);
byId("withdraw-funds").addEventListener("click", withdrawFunds);
byId("event-select").addEventListener("change", () => refreshSaleInfo().catch((error) => setMessage(error.message, "error")));
byId("buy-tickets").addEventListener("click", buyTickets);
byId("verify-purchase").addEventListener("click", verifyPurchaseHash);
byId("staff-authorization-form").addEventListener("submit", authorizeStaffForm);
byId("remove-staff").addEventListener("click", removeStaffAuthorization);
byId("staff-sign-in").addEventListener("click", signInStaff);
byId("staff-sign-out").addEventListener("click", signOutStaff);
byId("start-camera-scan").addEventListener("click", startCameraScan);
byId("stop-camera-scan").addEventListener("click", stopCameraScan);
byId("manual-qr-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const token = byId("manual-qr-token").value.trim();
  byId("manual-qr-token").value = "";
  postStaffScan(token);
});
byId("confirm-check-in").addEventListener("click", checkInOnChain);
byId("claim-start-form").addEventListener("submit", requestClaimOtp);
byId("claim-otp-form").addEventListener("submit", verifyClaimOtp);
byId("refresh-events").addEventListener("click", () => loadEvents().catch((error) => setMessage(error.message, "error")));

if (window.ethereum && typeof window.ethereum.on === "function") {
  window.ethereum.on("accountsChanged", (accounts) => {
    if (!organizerSessionToken) return;
    const activeAccount = Array.isArray(accounts) && accounts.length ? accounts[0] : null;
    if (!activeAccount || !organizerWalletAddress || activeAccount.toLowerCase() !== organizerWalletAddress.toLowerCase()) {
      signOutOrganizer("MetaMask account changed. Organizer session was cleared; sign in again.");
    }
  });
}

Promise.allSettled([loadConfig(), loadEvents()]).then((results) => {
  const configResult = results[0];
  const eventResult = results[1];
  if (configResult.status === "rejected") setMessage(configResult.reason.message, "error");
  else if (eventResult.status === "rejected") setMessage(eventResult.reason.message, "error");
});
