# Blockchain-Based Event Ticketing and Anti-Fraud System

## Phase 1: Local Hardhat environment

This phase sets up a local blockchain on your computer. The local chain is free to use and uses test accounts with pretend ETH. Nothing is deployed to a public network.

This project uses Hardhat 2 with JavaScript configuration. Install Node.js 22 LTS and npm before continuing. You can check that they are available by opening PowerShell and running:

```powershell
node --version
npm --version
```

Both commands should print a version number. If PowerShell says a command is not recognized, install Node.js from [nodejs.org](https://nodejs.org/) and reopen PowerShell.

## Install project dependencies

Open PowerShell in this project folder and run:

```powershell
cd D:\Blockchain-Event-Ticketing
npm install
```

This installs the JavaScript development dependencies in `package.json`, including Hardhat and its ethers integration. npm also updates `package-lock.json` to record exact dependency versions.

## Start the local blockchain

In the same folder, run:

```powershell
npm run chain
```

Leave this PowerShell window open while using the local blockchain. Hardhat will print several test accounts and private keys, then listen for JSON-RPC requests at:

```text
http://127.0.0.1:8545
```

These accounts and keys are only for this local test network. Never use them on a public network or with real funds.

## Verify that it is running

The startup output should show Hardhat's test accounts and the RPC address `http://127.0.0.1:8545`. To make a direct RPC check, open a second PowerShell window and run:

```powershell
$body = '{"jsonrpc":"2.0","method":"eth_chainId","params":[],"id":1}'
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8545 -ContentType 'application/json' -Body $body
```

The response should include `result : 0x7a69`, which is chain ID 31337 in hexadecimal. If the request cannot connect, check that the first PowerShell window is still running `npm run chain`.

To stop the local blockchain, focus its PowerShell window and press `Ctrl+C`. Its in-memory chain state resets the next time it starts.

## Phase 2: Smart contract

The `Ticketing` contract keeps event IDs, ticket IDs, purchaser wallet addresses, authorized staff, and used-ticket status on-chain. Attendee names and email addresses are not part of the contract.

After installing dependencies, compile the contract and run its automated tests:

```powershell
npm install
npm run compile
npm test
```

To deploy the contract to the local node, first start `npm run chain` in one PowerShell window. In a second window, run:

```powershell
npm run deploy
```

The deploying account becomes the organizer. Local deployment is free and uses test ETH. The frontend, QR codes, and OTP flow are still out of scope.

## Phase 3: Flask and SQLite backend

Install the Python dependencies from the project root:

```powershell
python -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Check that `TICKETING_CONTRACT_ADDRESS` in `.env` matches the address printed by `npm run deploy`. After restarting the local chain and redeploying, update this value to the newly printed address. `BLOCKCHAIN_RPC_URL` should remain `http://127.0.0.1:8545` and `BLOCKCHAIN_CHAIN_ID` should be `31337`.

Create the SQLite tables:

```powershell
python -m flask --app app init-db
```

Start the Flask development server:

```powershell
python -m flask --app app run --debug
```

The API is available at `http://127.0.0.1:5000/events`, `http://127.0.0.1:5000/events/<event_id>`, and `http://127.0.0.1:5000/tickets/<ticket_id>`. The ticket endpoint compares SQLite purchaser/event fields with `getTicket()` on-chain and uses on-chain usage status for its check-in display. It does not return attendee names or emails. Keep this development server local until authentication and access control are added.

Run the backend tests with Python's built-in test runner:

```powershell
python -m unittest discover -s tests
```

The database stores uint256 event and ticket IDs as decimal text, since SQLite integers cannot represent the full Solidity uint256 range. The purchaser wallet is stored separately from the attendee's off-chain name and email. The blockchain service uses only read calls and does not load a wallet or sign transactions.

## Phase 4A: Local MetaMask ticket purchases

This phase requires the updated contract to be deployed to the running Hardhat node. Keep the local node running on `http://127.0.0.1:8545`. The contract ABI changed, so a Phase 2 deployment does not support purchases; deploy the updated contract:

```powershell
cd D:\Blockchain-Event-Ticketing
npm run compile
npm test
npm run deploy
```

Copy the new address printed by `npm run deploy` into `TICKETING_CONTRACT_ADDRESS` in `.env`. The address is public configuration. Do not add a private key to `.env` or Flask. If `.env` does not exist yet, copy `.env.example` first; do not overwrite an existing `.env`.

Install the Python dependencies and apply the database migration. The migration upgrades the existing Phase 3 database in place, preserves current event/ticket values, and allows new tickets to wait without attendee details:

```powershell
python -m pip install -r requirements.txt
python -m flask --app app init-db
python -m unittest discover -s tests -v
```

Start Flask in a second PowerShell window:

```powershell
python -m flask --app app run --debug
```

Open `http://127.0.0.1:5000`. Use a Hardhat-funded test wallet in MetaMask. The organizer must connect the same local test account that deployed the contract; use a different Hardhat test account as the buyer. The page asks MetaMask to add or switch to Hardhat Local (chain ID 31337) if needed. Use these test accounts only on the local chain; their keys must never go into Flask or source files.

The organizer form creates the event on-chain with a price in ETH (converted to wei by the browser) and a maximum capacity, then saves its display details in SQLite after Flask verifies the organizer transaction. MetaMask also signs the off-chain event metadata so another wallet cannot claim the event's display information.

The buyer chooses an event and quantity. MetaMask submits one `purchaseTickets` transaction with the exact native ETH total. After it is mined, Flask checks the chain ID, contract address, sender, receipt, purchase event, ticket issuance events, price, quantity, sequential ticket IDs, and each ticket's on-chain state. Flask then atomically records the verified transaction and ticket IDs. Repeating verification for the same transaction returns the existing IDs without inserting duplicate rows. Attendee names/emails are intentionally left empty for the later claim phase.

The organizer can use the withdrawal button; MetaMask signs the organizer-only `withdraw()` call. Flask never signs transactions or handles keys.

The public ticket lookup route does not return attendee names or emails. Claim/OTP, QR codes, staff check-in pages, authentication, and public deployment remain outside this phase. Keep the app local on `127.0.0.1`.

## Phase 5: Claim, local OTP, and ticket QR

Install the QR generator added for this phase and apply the version 2 migration. The migration preserves existing events, purchases, and ticket rows:

```powershell
cd D:\Blockchain-Event-Ticketing
python -m pip install -r requirements.txt
python -c "import secrets; print(secrets.token_hex(32))"
```

Copy the generated value into `.env` as `OTP_HASH_SECRET=...`. Keep it private and do not commit `.env`. Then run:

```powershell
python -m flask --app app init-db
python -m unittest discover -s tests -v
python -m flask --app app run --debug
```

After a purchase is verified, the purchaser signs a MetaMask message before Flask creates claim codes. The browser displays each code once; sharing it securely with the intended attendee is the purchaser's responsibility. Requesting codes again requires another purchaser signature and rotates the active codes.

The attendee enters the ticket ID, claim code, name, and email on the app page. For this local-only version, Flask prints the short-lived OTP to its terminal without printing attendee details. The attendee enters the OTP in the page; successful verification stores the name and email in SQLite and returns a QR image. The QR contains only a random token; SQLite stores only the token hash. The attendee can reveal the token on their claim page for the staff manual-entry fallback. Names, emails, claim codes, OTPs, and QR tokens are not stored on-chain.

OTP codes expire after five minutes, permit five attempts, and can be requested at most three times per hour with a 60-second resend cooldown. A resend replaces the previous OTP. The OTP hash is keyed with `OTP_HASH_SECRET`; restarting Flask with a different secret invalidates pending challenges. This local terminal OTP is not actual email verification.

## Phase 6: Staff QR scan and check-in

The version 3 migration adds short-lived, single-use wallet challenges and staff sessions. Apply it without deleting or recreating the database:

```powershell
cd D:\Blockchain-Event-Ticketing
python -m flask --app app init-db
```

To authorize a staff wallet, connect the organizer account in MetaMask, enter the staff wallet address in the organizer section, and choose **Authorize staff wallet**. MetaMask sends the organizer-only `authorizeStaff` transaction. The staff member then connects that wallet in the staff section and signs a one-time message. Flask recovers the signer from the signature, checks `authorizedStaff` on the configured contract, and issues a ten-minute session token. The browser keeps that token in memory; SQLite stores only its hash. Staff authorization is checked again on every scan.

After staff sign-in, start the camera or paste a QR token into the manual field. Flask hashes the token, finds the ticket, and checks the attendee claim, event, purchaser, and unused status against SQLite and the contract. It returns the attendee name and minimum event/ticket details only to the authenticated staff session. Staff should compare the attendee's identity in person, then press **Confirm on-chain check-in** and approve the `checkIn(ticketId)` transaction in MetaMask. The contract remains the final authority and rejects unauthorized staff or a second check-in. The interface reports success only after the transaction confirms and a fresh contract read reports the ticket as used.

The camera scanner is the pinned `@zxing/browser` package, served from the local project rather than a CDN. Camera access requires the browser's permission; `localhost` is treated as a secure local origin by modern browsers. If the camera is unavailable or permission is denied, staff can paste the QR token manually. No attendee application is required.

The test suite uses temporary databases and simulated signatures. It does not send a check-in transaction for the real ticket 1. The staff scanner requires manual browser testing with a separate test ticket before a live check-in; camera permission, device behavior, and MetaMask prompts cannot be fully exercised in the automated tests.
