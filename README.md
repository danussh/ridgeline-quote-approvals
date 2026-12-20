# Ridgeline Quote Approvals

## Repository

https://github.com/danussh/ridgeline-quote-approvals

## How to Run

Requires Python 3.9+.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env            # optional: every variable has a default (see app/config.py)
```

Start the mock stock API (terminal 1):

```bash
python3 data/mock_stock_api.py                      # 10% of requests fail with 503
MOCK_FAILURE_RATE=0 python3 data/mock_stock_api.py  # no failures
```

Process the sample drafts. This writes `outputs/routing_results.json` and stores quotes and audit entries in `quotes.db`:

```bash
.venv/bin/python -m app.pipeline
```

Start the review API (terminal 2), with Swagger at http://localhost:8000/docs:

```bash
.venv/bin/uvicorn app.main:app --reload
```

Run the tests (no stock API needed):

```bash
.venv/bin/python -m pytest -q
```

API calls identify the user with an `X-User-Id` header (an ID from `data/reporting_db/approvers.csv`):

```bash
curl -X POST localhost:8000/process -H "X-User-Id: S01"
curl localhost:8000/quotes?status=pending_specialist -H "X-User-Id: S01"
curl -X POST localhost:8000/quotes/DQ-24102/approve -H "X-User-Id: S01" -H "Content-Type: application/json" -d '{"comment":"checked"}'
curl -X POST localhost:8000/quotes/DQ-24102/approve -H "X-User-Id: U01"
curl localhost:8000/quotes/DQ-24102/audit -H "X-User-Id: S01"
curl "localhost:8000/audit?actor_id=U01" -H "X-User-Id: U05"   # everything U01 did
```

The service evaluates the policy as of a fixed instant, `NOW` (default `2026-10-12T09:30:00-05:00`, the time given in `approval_rules.md`). Override it with the `NOW` env var. The code never reads the wall clock for business time.

## Approach

Each draft goes through `app/pipeline.py`: **duplicates → pricing → stock → specialist flags → routing**.

- **Pricing** (`app/pricing.py`, rules 3–6). Uses the customer's contract price when today is within `valid_from`–`valid_to` (inclusive), otherwise the list price. An expired contract falls back to list price and flags the line. The proposed discount is applied on top of the line price, and each line is rounded to cents. Effective discount = 1 − net total ÷ list total.
- **Reporting data** (`app/reporting.py`). The nightly export is loaded read-only into immutable in-memory maps. Nothing writes to `data/`, and the service refuses to start if `DATABASE_PATH` or `OUTPUT_PATH` points inside it.
- **Stock** (`app/stock.py`). One batch request per quote (up to 50 parts), with retries (see Reliability). Flags parts that are not found, out of stock in every warehouse, or have a reading older than 24 hours.
- **Specialist flags** (`app/review.py`). Lines with extraction confidence below 0.85, and every quote when the reporting export is older than 36 hours.
- **Routing** (`app/routing.py`). Tiers are read from **`rules.yaml`** and checked top to bottom; the first match wins: VP over 25%, regional manager (customer's region) over 15% or net total ≥ $25,000, otherwise specialist only. If the approver is out of office today, the quote goes to their `backup_approver_id`, following the chain (U02 → U04 → U05) up to `max_backup_hops`. Loops and missing approvers are flagged. If nobody is available the quote waits for a person; it is never downgraded to specialist only.
- **Where the rules live.** Every threshold is in `rules.yaml`, validated at startup (unknown fields, operators or a missing default tier stop the service). `discount_basis: effective | proposed` picks which discount the tiers compare against; the default is `effective`, per rule 6.
- **Review workflow** (`app/workflow.py`, `app/store.py`, `app/main.py`). `pending_specialist` → (any specialist approves) → `pending_approver` → (only the routed approver approves) → `approved`. Either step can reject. A quote that needs no approver is approved by the specialist. Every quote, including specialist-only ones, is signed off by a person. Duplicates cannot be approved.
- **Audit.** An `audit_log` table records who, action, when, status before and after, and details (comment, role, routing) for processing, approvals, rejections, and denied attempts. Database triggers make it append-only: updates and deletes are refused. Read it per quote with `GET /quotes/{id}/audit`, or across all quotes with `GET /audit?actor_id=&draft_id=`.
- **Stubs:**
  - **Authentication:** an `X-User-Id` header is looked up in `approvers.csv`. Production would use SSO tokens.
  - **Editing a quote:** `PATCH /quotes/{id}` returns 501. The production version would record each changed field before and after in the audit log, re-run pricing, stock and routing, reset the quote to `pending_specialist`, and void earlier approvals.
  - **Data store:** SQLite. Production would use Postgres with the same schema.
  - **Stock API:** the mock in `data/`.
- **The one decision that matters most: route on the *effective* discount, not the proposed one.** A contract price is already below list, so a modest proposed discount on top of it can push the real discount past a threshold. DQ-24107 proposes 12% but is 15.38% off list, so it needs a regional manager. DQ-24103 proposes 22% but is 26.22% off list, so it needs the VP. Routing on the proposed figure would let those quotes skip the approval the policy requires. The basis is configurable in case Ridgeline decides otherwise.

## Reliability

- **Stock API retries.** Each request has a 2s timeout. Up to 3 retries with exponential backoff (0.5s, 1s, 2s), honouring the API's `retry_after_seconds` (capped at 5s). It retries on 503/502/504/429, timeouts, connection errors and invalid JSON; other 4xx responses fail immediately. When retries run out, the parts are marked unavailable and the quote gets `stock unavailable after retries`. The quote is still priced and routed; it is never blocked, and stock is never guessed. Parts the API neither returns nor lists as not found are treated as unavailable too.
- **Stale or unavailable data.**
  - Stock readings older than 24 hours flag the line.
  - A reporting export older than 36 hours flags every quote. The sample export is 31.5 hours old at `NOW`, so it is not flagged.
  - Unknown parts are flagged and left unpriced rather than guessed.
  - If an amount is unknown, the quote goes to the top tier.
- **Duplicates.** Same `rfq_id` and the same lines (part, quantity and unit, ignoring order and descriptions), received within 24 hours of an original. Repeated resubmissions all point back to the first draft. Duplicates get `status: duplicate`, `duplicate_of`, no stock calls and no approval request. DQ-24110 is a duplicate of DQ-24102.
- **Double approvals and lost quotes.**
  - Approvals use a version check, so two people approving at once cannot both win; the second gets 409.
  - Re-processing never overwrites a stored quote.
  - In production, drafts would arrive through a durable queue and be stored before processing, so a crash cannot lose a quote.
- **Roles.**
  - At `pending_specialist`, only users with role `quote_specialist` can act.
  - At `pending_approver`, only the routed `approver_id` (backup already applied) can act. For example, U02 is refused while out of office and U04 is accepted.
  - A missing header returns 401; an unknown user, or the wrong role or person, returns 403. Denied attempts are audited.
  - Production: SSO (OIDC/SAML) with roles and regions from the identity provider, and service-to-service authentication for the extraction team.
- **Tests** (`tests/`, 133 tests, about 2s):
  - Each tier, at the exact 15% / 25% / $25,000 edges, tested both directly and end to end through pricing.
  - The backup approver, a duplicate, and the 24-hour window.
  - The stock API down, and retries in detail: success on the last attempt, backoff timings, the `retry_after` cap, which status codes are retried, invalid JSON, one batch failing while others succeed, and the timeout setting. Three tests run against the real `data/mock_stock_api.py` (healthy, always 503, slower than the timeout).
  - Low confidence, stale stock, stale export, and an expired contract.
  - The expected routing for all 10 sample drafts and the output format.
  - The API role checks, every workflow transition, concurrent approvals, `POST /process` (offline, run twice, stock API down), and the audit trail: a received entry per draft, a full approval history with no gaps, denied attempts, filtering by actor, and append-only enforcement.

## Production

```mermaid
flowchart LR
    subgraph Ridgeline_network["Ridgeline network / private cloud VPC"]
        EXT["RFQ extraction service<br/>(other team)"] -->|"draft quotes<br/>(queue)"| Q[("Durable queue")]
        Q --> SVC["Quote approval service<br/>(container, 2+ replicas)"]
        SVC -->|"read-only SQL"| RDB[("Reporting DB replica<br/>nightly SAP export")]
        SVC -->|"HTTPS, retries"| STOCK["Stock API<br/>(hourly, Ridgeline IT)"]
        SVC <--> PG[("Postgres<br/>quotes + audit log")]
        CFG["Rules config<br/>(versioned, admin UI)"] --> SVC
        UI["Review UI / Teams + email<br/>notifications"] <-->|"SSO"| SVC
        SVC --> MON["Metrics, logs, alerts"]
    end
    SAP[("SAP on-prem<br/>system of record")] -. "nightly export<br/>(existing job)" .-> RDB
    SVC -. "no writes" .-x SAP
    UI --> CUST["Approved quote sent<br/>to customer by specialist"]
```

**Deployment and connecting without writing to SAP**
- Container image on Ridgeline's Kubernetes or a managed container service, inside their network or VPC. At least 2 replicas behind an internal load balancer, with secrets in a secret manager and none in code.
- Reads SAP data only through the existing nightly reporting export (a read-only database user) and the hourly stock API. There are no SAP credentials in the service.
- The extraction team publishes drafts to a durable queue. Quotes, workflow state and the audit log live in the service's own Postgres.
- An approved quote is sent by the specialist from the review UI or CRM. When Ridgeline is ready, the order is entered into SAP through its normal process, outside this service.

**What to monitor**
- **Time from draft to approval**, overall and per tier and approver (p50/p90). This is the 4–6 hour delay the project targets. Also time in each state (`pending_specialist`, `pending_approver`).
- Queue age, with alerts for quotes waiting more than X hours and for approvers with a growing backlog. Share of quotes routed to backups.
- Stock API errors, retry rate, latency and the share of quotes with `stock unavailable`. Age of the reporting export (alert at more than 26 hours, before the 36-hour flag starts).
- Flag rates (low confidence, stale data), duplicate rate, rejection rate, denied approval attempts (security signal), and processing errors.

**Changing approval rules without a code release**
- The rules are already data (`rules.yaml`). In production they move to a versioned rules table or config service with an admin UI for Sales Ops.
- Each change is validated with the same `validate_rules()` and previewed by replaying recent quotes ("what would change"). It needs a second person's approval, then is picked up without a deploy.
- Each quote stores the rules version it was routed under, so audits can explain any decision. Out-of-office dates and backups come from the reporting export (or HR or calendar data) and need no code change.

**With two more weeks**
- Build quote editing: per-field before/after audit, then reprice, re-check stock, reroute, and void earlier approvals.
- Detect duplicates against stored drafts across runs, not just within a batch. Use a durable queue and an outbox for intake.
- SSO and role mapping. Notifications to approvers (Teams or email) with one-click approve. Escalation when an approval waits past its target time.
- Postgres, rules versioning with an admin UI, and recording the rules version on each quote.
- Flag discontinued products (`status`, `replaced_by` in `products.csv`) and unit mismatches. Add a minimal review UI.
- Load tests at about 400 RFQs a week with room to spare. Dashboards for the metrics above.
