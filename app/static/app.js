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
let checkedTicket = null;
let scannerControls = null;
let isProcessingScan = false;

const byId = (id) => document.getElementById(id);

function setMessage(message, kind = "info") {
  const element = byId("message");
  element.textContent = message;
  element.dataset.kind = kind;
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
  });
  const data = await response.json();
  if (!response.ok && response.status !== 202) {
    throw new Error(data.error || data.message || `Request failed (${response.status})`);
  }
  return { response, data };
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

Promise.all([loadConfig(), loadEvents()])
  .then(() => setMessage("Local ticketing app is ready."))
  .catch((error) => setMessage(error.message, "error"));
