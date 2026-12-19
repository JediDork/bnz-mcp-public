# BNZ MCP

A self-hosted Model Context Protocol (MCP) server for reviewing Bank of New Zealand (BNZ) account activity and household finances using compatible AI assistants and other MCP clients.

BNZ MCP signs in to BNZ Internet Banking with your normal credentials and BNZ app approval, discovers your accounts automatically, collects balances, transaction history and upcoming automatic payments read-only, keeps them in a local SQLite database that builds up history across refreshes, and exposes read-only tools for budgeting and financial analysis. It is an independent project, not an official BNZ integration or a bank-supported API.

Automated tests exercise a synthetic banking fixture and the MCP service. Compatibility with BNZ may change without notice. Check BNZ's terms and permissions before using this software.

## A note to the BNZ Security Team

This project began as a private initiative to make authorised banking data more useful for personal financial analysis. Its purpose is to allow an AI assistant to analyse spending and cash flow alongside other data sources made available through MCP.

The service is designed for read-only data collection and uses BNZ's existing authentication mechanisms, including standard BNZ app approval. It deliberately retains Chromium's headless browser identity and attempts to identify itself explicitly as an automated, self-hosted service through its User-Agent. It is not designed to bypass authentication, MFA or BNZ's security controls.

The decision to release the source code publicly serves three purposes:

1. **Transparency:** Clearly demonstrate what the service does, how it operates and its intended use.
2. **Auditability:** Allow BNZ's Security Team and the wider technical community to independently inspect the implementation and its security safeguards.
3. **Reusability:** Allow others to evaluate and build upon the project rather than independently developing equivalent solutions.

This is an independent, unofficial project and does not imply endorsement or approval by BNZ. Constructive feedback from BNZ is welcome, particularly regarding security, acceptable use and opportunities to improve the integration. Please see the [security policy](SECURITY.md) for guidance on reporting security concerns.

## Features

- Discover every viewable NZD account automatically: no account names, URLs or selectors to configure.
- Collect balances, transaction history and upcoming automatic payments in one headless browser session.
- Report live progress, per-run diagnostics and safe error codes.
- Analyse monthly income, spending, recurring commitments and cash flow.
- Model changes in household income and expenses.
- Keep collected history in a local SQLite database across restarts and failed refreshes; later refreshes fetch only new dates.
- Authenticate MCP requests using a private bearer token.

The server does not expose payment creation, transfers, or other bank-write tools.

## How it works

An authenticated MCP client requests a refresh. A headless Chromium worker opens BNZ's login page, signs in with the configured credentials and waits for the account holder to approve the BNZ app challenge. Once signed in, the browser is locked to read-only GET requests and can reach only BNZ. The worker reads the account list, upcoming payments and paged transaction history from the same JSON endpoints BNZ's own web client uses, signs out, and saves to the local database only after every discovered account succeeds. Later refreshes fetch only the dates since the last one. Analysis requests read the database without signing in again.

No configuration file, desktop browser or manual CSV export is required. MFA remains enabled. Browser state is temporary; collected history persists in a local SQLite database in the data volume (see [Configuration](docs/configuration.md#local-database)).

## Quick start

### Requirements

- A Linux container runtime supporting the image architecture, writable persistent volumes, temporary filesystems and Chromium. The published image targets linux/amd64; other architectures require a compatible local build and testing.
- Docker Compose or an equivalent container/stack manager.
- A BNZ-enforced view-only authority for the intended accounts, with supported BNZ app approval. The software cannot verify or downgrade banking permissions.
- An MCP client supporting Streamable HTTP and custom bearer authentication.

### 1. Prepare the environment

Obtain `compose.yaml` and `.env.example` from this repository. From their directory, on a POSIX shell:

```sh
cp .env.example .env
chmod 600 .env
```

Edit `.env` locally. Generate a private token using `openssl rand -hex 32`.

| Variable | Purpose |
| --- | --- |
| BNZ_ACCESS_NUMBER | BNZ access number |
| BNZ_PASSWORD | BNZ password |
| MCP_TOKEN | Private bearer token, at least 32 ASCII characters without whitespace |
| MCP_ALLOWED_HOSTS | Comma-separated permitted HTTP Host values, including ports where applicable |
| BNZ_BIND_IP | Host interface; default 127.0.0.1 |
| BNZ_PORT | Host port; default 8022 |
| BNZ_EXCLUDE_ACCOUNTS | Optional: aliases or names to skip |

Use single quotes for literal dollar signs in Docker Compose .env values. Do not commit real credentials. Container administrators can inspect environment variables; file-based secrets are preferable where supported.

### 2. Accounts are discovered automatically

There is nothing to configure per account. Each refresh collects every NZD account BNZ lets you view and gives it a stable alias. An optional `refresh-config.json` can rename aliases, override kinds, exclude accounts or categorise payees; earlier configuration files remain compatible. See [Collection, discovery and diagnostics](docs/configuration.md).

### 3. Start the container

```sh
docker compose pull
docker compose up -d
curl http://127.0.0.1:8022/healthz
```

The health endpoint should return `ok`. It checks the service, not BNZ connectivity.

If the registry package is private, authenticate to GHCR with appropriate read access first. Alternatively, build from the repository checkout:

```sh
docker build -t ghcr.io/jedidork/bnz-mcp-public:latest .
docker compose up -d --pull never
```

For graphical stack managers such as Portainer, import the Compose file and enter the environment values. No host configuration directory is needed.

For other OCI-compatible runtimes or orchestrators, reproduce the following container settings:

| Setting | Value |
| --- | --- |
| Image | ghcr.io/jedidork/bnz-mcp-public:latest |
| Internal port | 8000/TCP |
| Persistent storage | /data, writable by UID/GID 10001 |
| Configuration mount | Optional: /config, read-only, only for overrides |
| Temporary filesystem | /tmp, writable, mode 1777; example size 384 MiB |
| Shared memory | 256 MiB |
| Security | Non-root, read-only root filesystem, drop all capabilities, no new privileges |
| Health check | GET /healthz |

Supply the credential and allowed-host environment variables using the runtime's configuration or secret manager. No privileged mode, host networking or container-engine socket is required. Other runtimes have not been individually validated.

### 4. Connect an MCP client

For a client on the same host, use `http://127.0.0.1:8022/mcp`. For remote access, use a trusted HTTPS reverse proxy, VPN or equivalent secure access layer. Configure the actual client-facing hostname in MCP_ALLOWED_HOSTS. Preserve the Host and Authorization headers and disable response buffering for streaming traffic. Restrict upstream access to the proxy; never expose the unencrypted service directly to the internet.

Configure the client with:

- Transport: Streamable HTTP
- Endpoint: `https://bnz-mcp.example.com/mcp` (replace with your own endpoint)
- Header: `Authorization: Bearer <MCP_TOKEN>`

For clients without custom bearer headers, an optional exact-path URL-secret reverse proxy example is available. The proxy injects a separate internal bearer credential. OAuth 2.0 can later replace external URL-secret authentication using a compatible gateway; native OAuth is not implemented. See [Authentication and reverse proxies](docs/authentication.md).

## Available tools

| Tool | Purpose |
| --- | --- |
| refresh_household | Start a refresh for 1–730 days |
| refresh_status | Check collection progress, failure step/code and the last successful snapshot |
| refresh_diagnostics | Recent run history and counts; redact before sharing |
| list_accounts | Discovered accounts: alias, kind, name, coverage, balances |
| transactions | Inspect paginated transaction records |
| spending_habits | Identified merchant spending, categories, refunds, purchase frequency and monthly trends |
| cash_budget | Analyse cash flow and model income/expense changes |
| review_automatic_payments | Review upcoming payments and recurring outflows |

Start with a refresh, approve only the sign-in you initiated, and poll status until complete. Validate the first snapshot against internet banking before relying on the results. See [Budgeting and interpreting results](docs/budgeting.md) for limitations and example workflows.

## Security and privacy

### Why banking credentials are configured at runtime, never in chat

`BNZ_ACCESS_NUMBER` and `BNZ_PASSWORD` are supplied directly to the self-hosted worker through runtime environment variables or mounted secret files. Never paste them into an AI conversation, MCP tool argument, endpoint URL, issue, or support request. Chat and tool arguments may be retained by clients, providers, proxies or diagnostic systems; they are not a secret-entry channel. The MCP interface requests a refresh without receiving banking credentials. The worker performs normal BNZ authentication locally, and the account holder approves the challenge in the BNZ app. The separate MCP token authenticates access to the service, not to BNZ.

Runtime environment variables keep secrets out of source code and image layers, but are not a vault: trusted container administrators and processes may inspect them. Prefer mounted secrets where available, restrict host access, and never log credentials or include them in diagnostics. Do not bake secrets into Dockerfiles or build arguments. Financial tool responses still leave the container when requested by a client; self-hosting does not make those responses private from that client or its provider.


Use only accounts you are authorised to access. Keep MFA enabled. The worker has no general-purpose browser or shell MCP tool, but software-level restrictions are not a substitute for bank-enforced view-only permissions.

The persistent volume contains sensitive financial information in plaintext. Restrict access, encrypt host storage and backups where possible, and protect the MCP token as a credential granting access to financial records. Tool responses may disclose transaction details to your MCP client or its AI provider; review their data-handling policies.

For file-based credentials, customise the deployment to omit the three credential environment variables and mount private files at /run/secrets/bnz_access_number, /run/secrets/bnz_password and /run/secrets/mcp_token, or set the corresponding _FILE environment variables. Direct environment values take precedence.

Chromium's additional sandbox is optional via CHROMIUM_SANDBOX=1 when supported by the runtime. The default relies on container isolation. Use a dedicated trusted host and keep the image updated.

## Development and releases

GitHub Actions builds and tests the linux/amd64 image on pull requests and main. Publication is limited to version tags (`v*`), after successful tests. Each release gets its version, latest and commit-specific image tags. See [Contributing](CONTRIBUTING.md). The test suite does not contact real banking accounts.

To run tests locally:

```sh
docker build -t bnz-mcp:test .
docker run --rm --read-only --tmpfs /tmp:rw,mode=1777 --shm-size=256m --cap-drop=ALL bnz-mcp:test python -m unittest -v
```

When reporting issues, include the image version, runtime and failed collection stage. Redact account aliases, dates, counts and run identifiers from diagnostics; share only minimal synthetic reproductions. Never attach credentials, account numbers, transaction exports, browser traces or unredacted screenshots.

## Limitations

BNZ can change its login page or web-client JSON at any time; the collector fails with a specific error code rather than guessing. If BNZ's edge protection refuses headless browsers, refreshes fail with `bank_blocked_browser`; the collector deliberately does not disguise automation. Only BNZ app approval is supported (no NetGuard codes or other challenges). Upcoming payments come from BNZ's scheduled-payments list; direct debits and card charges usually appear only in transaction history. A failed refresh changes nothing in the local database; check each account's coverage and capture date before analysis. Recurring-payment estimates are not guarantees of future obligations. This project is a budgeting aid, not financial advice.

### Spending analysis

Use `spending_habits` with all relevant cash and card accounts and a common covered date range. This report is distinct from cash flow: it excludes card repayments, loans, identified internal transfers and ambiguous cash movements. Review unresolved transaction IDs separately. Merchant rules run locally, respect configured category overrides, and are approximate (especially mixed retailers). Refunds offset merchant totals but are not matched to individual purchases. This is not a reconciled household expenditure total. Existing `cash_budget` retains its cash-flow semantics.
