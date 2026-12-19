# BNZ collection, discovery and diagnostics

No configuration file is required. Supply the three credential variables (`BNZ_ACCESS_NUMBER`, `BNZ_PASSWORD`, `MCP_TOKEN`) and `MCP_ALLOWED_HOSTS`, start the container, and call `refresh_household`.

## How a refresh works

1. `refresh_household(days=365)` starts one background worker. Concurrent callers share a running job.
2. Headless Chromium opens BNZ's personal Internet Banking login page (`https://secure.bnz.co.nz/auth/personal-login`). It types your access number and password once and presses **Log in**.
3. Status becomes `waiting_for_bnz_login`. **Approve the sign-in in the BNZ app** within three minutes (`BNZ_APPROVAL_SECONDS`, default 180). Approve only a sign-in you started. The worker never answers, skips or automates the challenge. A declined or expired approval stops the refresh.
4. BNZ's MFA page checks the app request's state; as soon as it becomes `authenticated`, status shows `approved in the BNZ app; finishing sign-in`. A declined or expired request fails the refresh immediately (`approval_declined`). BNZ then redirects through its foyer page and `/ib/app` to its web client (`https://www.bnz.co.nz/client`). The browser can reach only `*.bnz.co.nz`, enforced by Chromium's own host rules (other hosts do not resolve, for any kind of connection including websockets) and by request filtering, plus read-only requests to LaunchDarkly, the feature-flag service BNZ's foyer page loads before continuing. Once signed in, the browser is **locked to GET requests**: any POST, PUT or DELETE, from the collector or from BNZ's own page scripts, is blocked before it leaves the container.
5. The collector reads data outside the browser: it copies the signed-in cookies from the browser and uses Python's own HTTP client, with a hard 10-second socket limit per request, verified TLS, and no redirects followed. Neither BNZ's page scripts nor a stuck browser connection can hold up a read. Only the endpoints listed above are allowed. Once signed in, BNZ's own tabs are closed.
5. The worker reads the same JSON the BNZ web client uses:
   | Endpoint | Used for |
   | --- | --- |
   | `GET /ib/api/accounts` | Account discovery: names, product, type, current and available balances |
   | `GET /ib/api/upcoming/payments` | Upcoming automatic payments for every account: date, payee, amount, frequency |
   | `GET /ib/api/transactions?account=…&from=…&to=…&offset=…&limit=100` | Posted transactions per account, paged |
   | `GET /ib/api/secondfactor/status` | Confirms the session completed two-step authentication |
6. It signs out (`/ib/app/logout`), then saves everything to the local database in one transaction. Browser cookies and storage are discarded at the end of every run.

A refresh is saved only when every discovered account succeeds. A failed or interrupted refresh changes nothing.

## Local database

Collected data is kept in a SQLite file, `/data/household.sqlite3`, which persists in the `/data` volume across container restarts and image updates and is not uploaded by the collector (MCP responses may disclose records to your client). History builds up across refreshes rather than being replaced:

- **Transactions** are stored once each, keyed by their content (BNZ's transaction time, amount, type, other party and references), because BNZ's own transaction IDs change between sign-ins for some transactions. For the dates a refresh fetched, BNZ's data is authoritative: rows BNZ no longer lists for those dates (such as reversals) are removed. "Dates" means BNZ's transaction date, which for card purchases can be days before the posting date shown in results. Older history is kept, so it can extend beyond BNZ's own window.
- **Later refreshes fetch only new dates.** An account whose stored history already covers the requested window is fetched from 7 days before its stored data ends, to catch late postings. Accounts that are new, or a longer window than is stored, are fetched in full.
- **Accounts** keep their latest names, kind, last 4 digits and balances; **balances** and **upcoming payments** are also kept per refresh, so changes over time can be seen.
- **Each save** records the window fetched and how many transactions were added or removed per account; `refresh_diagnostics` shows the recent saves (counts only).

The MCP tools read the database, querying only the dates requested. `list_accounts` reports each account's stored coverage (`start`, `end`) and `transaction_count`. After an upgrade that changes how transactions are keyed, the next refresh re-fetches the full window once and replaces the stored rows. On first start after upgrading from a version without the database, an existing `household.batch.json` snapshot is imported once; that file is then no longer updated and can be deleted. Treat the database file like the rest of `/data`: it contains your banking history.

## How the worker identifies itself

The browser keeps Chromium's own identity and appends `BNZ-MCP-Server/1.0 (automated; self-hosted)` to its User-Agent, so every request openly names this project as an automated client. It does not imitate an ordinary person's browser. Replacing Chromium's identity entirely was tried: BNZ's login rejected it ("We're having trouble logging you in"), so the BNZ app may still label the sign-in request with Chromium's headless name. A request should only ever appear right after you start a refresh; decline any you did not start.

## Automatic account discovery

Every NZD account BNZ lists, where BNZ allows transaction viewing, is collected. Accounts get a short alias derived from the nickname (or product name), for example `household-bills`. Aliases are stored in `/data/accounts.registry.json` and stay the same if you later rename an account at BNZ. Duplicate names get `-2`, `-3` suffixes.

| BNZ account type | Kind | In `cash_budget` |
| --- | --- | --- |
| Transactional (`C`) | `checking`, or `savings` when the name contains save, saver, term, deposit, goal, notice or rapid | Yes |
| Instalment / home loan (`IL` and similar) | `loan` | No |
| Credit card (`V`, `M`, `A`) | `card` | No |
| KiwiSaver or unrecognised | `other` | No |

Non-NZD accounts, and accounts where BNZ disallows viewing transactions, are skipped and reported in `refresh_diagnostics` and `refresh_status.last_success.skipped_accounts`.

Deposit-account numbers (bank-branch-account-suffix) are kept so transfers between your own accounts are recognised as internal. **Card and loan numbers are never stored**; only the last four digits are kept for display.

Only posted transactions are stored; pending ones are counted in diagnostics and appear once posted. Transaction types map to the budgeting engine as before: `AP` → `STANDING ORDER`, `DD` → `DIRECT DEBIT`, `FT` → `TRANSFER`, `TL` → `LOAN`; other BNZ codes (`POS`, `DC`, `BP`, `ATM`, `INT`…) are kept as-is.

## Optional overrides

You can override discovery without a file:

- `BNZ_EXCLUDE_ACCOUNTS` — comma-separated aliases or visible names to skip, e.g. `credit-card,KiwiSaver`.

For more, mount a directory containing `refresh-config.json` at `/config` (uncomment the volume in `compose.yaml` and set `BNZ_CONFIG_DIR`). Every key is optional:

```json
{
  "aliases": {"Visible BNZ nickname": "everyday"},
  "kinds": {"everyday": "checking"},
  "exclude": ["kiwisaver"],
  "payee_categories": {"example payee name": "Groceries"}
}
```

An existing configuration in the previous format still works: its `accounts` map (`{"alias": {"name": "...", "kind": "..."}}`) becomes alias and kind overrides, so existing aliases are kept. Its `overview_url`, `login`, `ui` and `bank_view_only_confirmed` keys are no longer used and are ignored.

`BNZ_LOGIN_URL` and `BNZ_CLIENT_URL` can point at different BNZ HTTPS addresses if BNZ moves its login page; both must be on `bnz.co.nz`.

## Progress and diagnostics

`refresh_status` returns:

| Field | Meaning |
| --- | --- |
| `state` | `never_run`, `starting`, `waiting_for_bnz_login`, `collecting`, `complete`, `failed`, `interrupted` |
| `step` | Current step, e.g. `approve the sign-in in the BNZ app`, `collect transactions` |
| `progress` | `accounts_total`, `accounts_done`, current `account`, `transactions` collected so far, and BNZ's `reported_total` for that account |
| `approval_seconds_remaining` | While waiting for app approval |
| `error` | On failure: `code`, `step` and a safe `message` |
| `seconds_since_update`, `elapsed_seconds` | Liveness and duration |
| `last_success` | When the last refresh completed, its window, accounts, transactions fetched, added, removed and stored in total, accounts fetched incrementally, and upcoming-payment count |

`refresh_diagnostics` returns the last 20 runs (steps, durations, per-account transaction/page/pending counts, blocked write attempts, two-step status, error codes) plus a summary of any optional configuration. Diagnostics are intended to omit balances, payees, account numbers and credentials, but can include account aliases, timestamps, counts, run identifiers and bank error text; treat them and container logs as sensitive.

### Error codes

| Code | Meaning and action |
| --- | --- |
| `approval_declined` | The BNZ app request was declined or expired. Start another refresh if you meant to sign in. |
| `worker_stalled` | The worker made no progress for 90 seconds; `error.operation` names the call in progress and `error.browser_activity` shows whether the browser was still active. The container log gets each thread's code location (no data). Retry, and report these if it repeats. |
| `approval_timeout` | The BNZ app approval wasn't completed in time, or the client didn't load. Retry and approve promptly. |
| `login_declined` | BNZ showed a sign-in error (text included). Check the credentials in the stack environment. |
| `login_form_changed` | BNZ's login form changed; the collector needs an update. |
| `bank_blocked_browser` | BNZ refused the headless browser (HTTP 403/429). The collector does not disguise automation; retry later. |
| `session_ended` | BNZ ended the session mid-collection (timeout, sign-in elsewhere). Retry. |
| `bank_unavailable` | BNZ returned a server error. Retry later. |
| `unexpected_*_response` | BNZ changed a data format; the collector needs an update. |
| `unexpected_currency` | A transaction labelled with another currency did not match the account's NZD running balance. BNZ labels overseas card purchases with the original currency but charges the NZD amount; those rows are kept, marked `original_currency`. |
| `pagination_limit` | More than 40,000 transactions in one account's window; shorten `days`. |
| `unexpected_error` | Anything else; `type` names the exception class. See the container log for the step. |

## First run checklist

Compare the first snapshot with Internet Banking: account list, balances, a month of transaction totals, and the upcoming automatic payments for each account. Report only a redacted error code and failed stage or synthetic reproduction. Never attach raw diagnostics, exports, HAR files, screenshots or account numbers.
