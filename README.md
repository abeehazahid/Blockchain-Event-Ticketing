# Blockchain-Based Event Ticketing and Anti-Fraud System

A university project that combines an Ethereum smart contract with a Flask web application to issue verifiable event tickets, let attendees claim tickets without a wallet, and prevent a ticket from being checked in more than once.

> **Development status:** This project is designed and tested for a local Hardhat network. It is not a production ticketing service. Local blockchain state is temporary and is lost when the Hardhat node is restarted.

## Problem statement

Paper tickets and screenshots can be copied, resold more than once, or reused at entry. A QR image by itself does not prove that a ticket is real or unused. This project uses an on-chain ticket record and one-time check-in state as the source of truth, while keeping attendee information in an off-chain database.

## Objectives

- Issue unique tickets and record their purchaser wallet on-chain.
- Accept native ETH payments on the local development chain and enforce event capacity in the contract.
- Let a purchaser securely authorize an attendee to claim an individual ticket.
- Verify attendee email ownership with a local-development OTP workflow.
- Create an opaque QR credential and verify it against stored hashes and current contract state.
- Require an authorized staff wallet to sign a check-in transaction; reject duplicate check-ins on-chain.
- Give the contract organizer protected tools to manage event display details and review event, attendee, revenue, staff, and check-in information.

## Main features

- Role-separated landing page and Buyer, Staff, and Organizer interfaces.
- Organizer creates priced, capacity-limited events using MetaMask; the event's public display fields are stored in SQLite.
- Buyer purchases one or multiple tickets in a single MetaMask transaction. Flask verifies the mined transaction and its contract events before recording the purchase and ticket IDs.
- Purchaser signs a wallet message before claim authorization codes are issued. Each code is unique to a ticket and stored only as a hash.
- Attendee claim and OTP flow does not require MetaMask. In local development, the OTP is printed to the Flask terminal instead of being emailed.
- A claimed ticket receives a QR containing a random token, not the sequential ticket ID or attendee details. Only the token hash is stored in SQLite.
- Staff signs a one-time login challenge with MetaMask. Flask verifies that the wallet is currently authorized by the contract. Staff scans a QR or enters its token, checks attendee identity, and signs the contract check-in transaction in MetaMask.
- Organizer wallet authentication uses a separate signed challenge and short-lived server-side bearer session. Protected organizer reports read sales/check-in/authorization state from the configured contract where required.
- Organizer views event summaries, attendee reports, verified gross revenue, the current authorized staff roster, and on-chain check-in history.

## Architecture

```text
Browser (vanilla HTML/CSS/JavaScript)
  ├─ MetaMask + ethers.js: wallet signatures and user-signed transactions
  ├─ QR scanner (@zxing/browser): reads the opaque attendee token
  └─ Flask JSON/API routes
       ├─ SQLite: event display details, verified purchase records,
       │          attendee claim data, OTP challenges, and hashed sessions/tokens
       └─ Web3.py read-only RPC access: validates configured chain/contract,
          reads ticket/event state, verifies purchase receipts, and reads logs

Hardhat local Ethereum network (chain ID 31337)
  └─ Ticketing.sol: event price/capacity, ticket ownership, staff authorization,
                    ETH purchases/withdrawal, and one-time check-in
```

Flask does not hold wallet private keys and does not sign blockchain transactions. The connected organizer, buyer, purchaser, or staff member signs applicable transactions/messages in MetaMask. SQLite is not a substitute for contract verification: purchase and entry checks validate relevant records against the configured contract.

## Technology stack

| Area | Technology | Purpose |
|---|---|---|
| Smart contract | Solidity 0.8.28 | Ticket issuance, payments, capacity, staff authorization, and check-in rules |
| Local chain and tooling | Hardhat 2, JavaScript, ethers.js | Local Ethereum JSON-RPC node, contract compilation, deployment, and Solidity tests |
| Backend | Python, Flask, Web3.py | HTTP/API routes, signatures, transaction verification, and contract reads |
| Database | SQLite | Event display details, verified purchase records, attendee claims, OTP challenges, and session/token hashes |
| Browser | HTML, CSS, vanilla JavaScript | Buyer, attendee, staff, and organizer interfaces |
| Wallet | MetaMask | Wallet signatures and user-authorized blockchain transactions |
| QR | `@zxing/browser`, Python `qrcode` | Browser camera scanning and QR image generation |

## Smart contract functionality

`contracts/Ticketing.sol` uses the deploying wallet as the single organizer. The contract:

- Creates events with a native ETH price in wei and a maximum capacity.
- Sells multiple tickets per `purchaseTickets` transaction and generates sequential unique ticket IDs.
- Stores each ticket's event, purchaser wallet, and used/check-in state on-chain.
- Allows organizer-issued complimentary tickets while enforcing event capacity and unique IDs.
- Lets only the organizer authorize/remove staff and withdraw collected ETH.
- Allows only currently authorized staff wallets to check in a valid unused ticket, once.
- Emits events used by Flask to verify purchases and reconstruct event, staff, and check-in history.

The contract does **not** store attendee names, emails, claim codes, OTPs, or QR tokens.

## Roles

### Buyer and purchaser

The buyer connects MetaMask, selects an event and quantity, and pays native ETH on chain 31337. After Flask verifies the transaction receipt and purchase events, the buyer can request per-ticket claim codes by signing a message with the purchaser wallet. The purchaser can share each code with its intended attendee.

### Attendee

The attendee supplies the ticket ID, claim code, name, and email, then verifies an OTP. No wallet is required. A successful claim stores the personal details in SQLite and returns a QR credential. The QR token is random and opaque; it is not a ticket ID or proof by itself.

### Staff

An organizer authorizes a staff wallet on chain. Staff connects that wallet and signs a short-lived challenge to obtain a short-lived session. For entry, staff scans or enters the QR token, checks the attendee's identity, then confirms a `checkIn(ticketId)` transaction signed by the staff wallet in MetaMask. The contract rejects unauthorized wallets and repeat check-ins.

### Organizer

The contract owner signs a one-time challenge to authenticate. Flask recovers the signer and compares it with the contract's current `organizer()` result. The browser keeps the short-lived bearer token in `sessionStorage`; SQLite stores only its SHA-256 hash. Organizer APIs require a valid session and recheck the current on-chain organizer identity.

## Data storage

SQLite schema version is currently **4**. `app/schema.sql` describes a fresh database; `app/migrations/001` through `004` upgrade older databases sequentially.

- **On chain:** organizer, event existence/price/capacity/tickets-sold counters, ticket IDs and purchaser addresses, staff authorization, used-ticket state, payments, and contract events.
- **SQLite:** event title/description/date/location, verified purchase transaction metadata, ticket-to-purchase links, attendee name/email and claim status, claim-code/QR-token hashes, OTP challenge hashes/state, and staff/organizer challenge and session hashes.
- **Sensitive values:** raw challenge/session tokens are returned to the relevant browser only when issued; raw QR token is returned to the attendee. The database stores hashes. OTP is printed to the development terminal in this local-only workflow.
- Ticket/event IDs and wei amounts are represented as decimal text where needed to avoid SQLite's signed 64-bit integer limit.

`DATABASE_PATH` selects the SQLite file. If unset, Flask uses `instance/event_ticketing.sqlite3`. The application loads `.env` from the project root; an already-set process environment variable takes precedence. A relative `DATABASE_PATH` is resolved from the project root. The `init-db` command operates on the database selected by the current app configuration and applies pending migrations; always verify `DATABASE_PATH` before running it.

The project has used a separate `instance/event_ticketing_current_contract_test.sqlite3` database for manual dashboard testing against the current local contract. The original `instance/event_ticketing.sqlite3` contains records from an earlier contract deployment. Both files are local data, are excluded from Git, and must not be merged blindly. The port 5000/database selection issue remains a separate follow-up; this README does not claim that issue is fixed.

## Security mechanisms and limitations

- Purchase verification checks configured chain ID and contract, transaction sender/target, successful mined receipt, purchase event values, issued ticket IDs, and contract ticket state before recording.
- Organizer and staff authentication use cryptographically random, short-lived, single-use signed challenges. Session tokens are random bearer credentials; only SHA-256 hashes are stored server-side.
- Organizer authorization is checked against the contract owner. Staff authorization is checked against the live contract mapping, including at check-in.
- Claim codes and QR tokens are random and stored as hashes. QR tokens contain no attendee information or sequential ticket IDs.
- OTP values are generated securely, hashed with the local `OTP_HASH_SECRET`, expire, have attempt limits, and are rate-limited/resend-throttled. Local OTP delivery is terminal output, not email verification.
- Public event/ticket routes are kept separate from protected organizer/staff routes. Staff-only identity information is returned only after staff session validation.
- The browser is not trusted as authorization: role selection and hidden UI sections are convenience only; Flask and the contract enforce access.

This is a local-development MVP. It has no production email service, production identity/session deployment design, hardened public hosting, audited contract, payment refunds, or tested public-chain deployment. Local Hardhat accounts and ETH are test-only. Anyone with access to the development terminal may see OTP output. HTTPS and secure-cookie controls, persistent production storage, monitoring, backups, abuse protection, and a security review are required before public deployment. The app should remain bound to localhost during local testing.

## Requirements

- Windows 10/11 and PowerShell.
- Node.js LTS and npm (the lockfile pins the JavaScript dependency tree).
- Python 3.10 or later and `pip`.
- MetaMask browser extension.
- A modern browser. Camera scanning requires permission and a secure context; `localhost` is accepted by modern browsers.

## Windows setup

Open PowerShell and go to the project root:

```powershell
Set-Location D:\Blockchain-Event-Ticketing
node --version
npm --version
python --version
```

Install the exact JavaScript dependencies from the lockfile and create/activate a Python virtual environment:

```powershell
npm ci
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If PowerShell blocks virtual-environment activation, use `\.venv\Scripts\python.exe` directly for the Python commands.

Create a local configuration file without overwriting an existing one:

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Edit `.env` locally. Set `BLOCKCHAIN_RPC_URL` to `http://127.0.0.1:8545`, `BLOCKCHAIN_CHAIN_ID` to `31337`, and `TICKETING_CONTRACT_ADDRESS` to the address printed by your current local deployment. Generate a fresh local OTP secret and place it in `.env` as `OTP_HASH_SECRET`:

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

Do not paste secrets into source files, README, screenshots, or Git. Do not set a wallet private key for Flask; Flask does not need one.

## Start the local blockchain and deploy

**Terminal 1:** start a new local Hardhat node and leave it running:

```powershell
Set-Location D:\Blockchain-Event-Ticketing
npm run chain
```

The RPC endpoint is `http://127.0.0.1:8545`; the configured chain ID is `31337`. Add/switch MetaMask to the Hardhat Local network and use only the test accounts printed by Hardhat. Never use those keys on a public network.

**Terminal 2:** compile, test, then deploy to that running node:

```powershell
Set-Location D:\Blockchain-Event-Ticketing
npm run compile
npm test
npm run deploy
```

Copy the newly printed deployment address into `.env` as `TICKETING_CONTRACT_ADDRESS`. A restarted Hardhat node is a new empty chain, so it requires a new deployment and matching contract address. Do not assume the example address is valid for a different node session.

## Select and initialize a database

The last successful manual dashboard testing used port 5001 with `instance/event_ticketing_current_contract_test.sqlite3`. The default port 5000 configuration uses `instance/event_ticketing.sqlite3`, whose records belong to an older contract deployment; the port 5000 issue remains unresolved. For a fresh reproducible setup, select a **new file name** so neither existing database is touched:

```powershell
Set-Location D:\Blockchain-Event-Ticketing
$env:DATABASE_PATH = "instance\event_ticketing_submission.sqlite3"
python -c "import os; from pathlib import Path; p=Path(os.environ['DATABASE_PATH']); print((Path.cwd()/p).resolve() if not p.is_absolute() else p.resolve())"
```

Review the printed path and confirm that it is the new intended file before proceeding. Then initialize only that selected database:

```powershell
python -m flask --app app init-db
```

`init-db` creates a fresh schema or applies outstanding versioned migrations to the configured file. Never run it against a data-bearing database without a verified backup and a deliberate migration plan. To deliberately use the previously tested isolated database instead, set `DATABASE_PATH` to `instance\event_ticketing_current_contract_test.sqlite3`, verify the resolved path, and do not initialize it if you intend to preserve its current contents. To use the default database, clear the process override with `Remove-Item Env:DATABASE_PATH` and confirm the configured `.env` value first.

## Start Flask

In the same PowerShell session where `DATABASE_PATH` was selected and checked:

```powershell
python -m flask --app app run --host 127.0.0.1 --port 5001 --debug
```

Open `http://127.0.0.1:5001/`. Use the role-selection page to access Buyer, Staff, or Organizer. The buyer can browse public events and purchase with MetaMask. An attendee can claim without a wallet. Organizer and staff functions require their respective signed wallet authentication. Keep the Hardhat node running in its own terminal. To use port 5000, select and verify the intended database configuration separately; the known port 5000 database issue is not addressed here.

## Tests

Run from the project root:

```powershell
python -m unittest discover -s tests -v
npm test
node --check app/static/app.js
git diff --check
```

The Python tests create temporary SQLite databases and use mocked blockchain interactions for unit coverage. The Hardhat test suite uses an isolated in-memory Hardhat network; it does not deploy to or transact against the separately running localhost node. Browser camera permissions, MetaMask confirmation/rejection behavior, and real device layouts still require manual browser testing.

## Project layout

```text
contracts/Ticketing.sol                 Solidity ticketing contract
scripts/deploy.js                       Local contract deployment script
test/Ticketing.test.js                  Hardhat contract tests
hardhat.config.js                       Solidity, network, and Hardhat settings
package.json / package-lock.json        Pinned JavaScript dependencies and scripts
requirements.txt                        Python dependencies
app/__init__.py                         Flask setup, environment, and init-db command
app/routes.py                           Public, buyer, attendee, organizer, and staff APIs
app/blockchain.py                       Read-only contract access and transaction/log checks
app/schema.sql                          Current database schema (version 4)
app/migrations/001_*.sql ... 004_*.sql  Sequential SQLite migrations
app/templates/index.html                Role-separated frontend markup
app/static/app.js                       MetaMask, API, dashboard, claim, and scanner logic
app/static/style.css                    Responsive frontend styles
tests/test_app.py                       Flask/database/authentication/flow tests
tests/test_blockchain.py                Blockchain helper tests using fakes/mocks
.env.example                            Safe configuration template with placeholders
.gitignore                              Local secrets, databases, and generated files exclusions
README.md                               Setup and project documentation
```

## Known limitations and future improvements

- Restarting the local Hardhat node removes its events, tickets, authorizations, and balances; local SQLite records must correspond to the active contract deployment.
- A database from a previous contract deployment is historical data, not a source of truth for the current deployment. Keep it backed up and separate; do not reconcile deployments by matching sequential IDs alone.
- OTP is printed to the local server terminal; integrate a verified email provider before real attendee verification.
- Local development server settings are not production settings. Before public deployment, add HTTPS, production secret management, robust CSRF/origin protections for session-backed operations as applicable, rate limiting, operational logging without sensitive payloads, backups, monitoring, and security review.
- Add deployment/network configuration and contract verification only after the local MVP and its data lifecycle are stable.

## Suggested GitHub and ZIP contents

Include source code, tests, migrations, `README.md`, `.gitignore`, `.env.example`, `package.json`, `package-lock.json`, and `requirements.txt`. Exclude `.env`, SQLite databases and backups, private keys, local Hardhat state, `node_modules`, Python virtual environments, and generated Hardhat artifacts/cache. The `.gitignore` is intended to enforce these exclusions, but check `git status` before staging or creating a ZIP.
