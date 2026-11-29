# Dashboard

The dashboard runs at the `DashboardUrl` output,
`https://<api-id>.execute-api.<region>.amazonaws.com/prod/`, behind Cognito
sign-in. A link such as `/prod/?open=<account_id>&tab=am` opens that account
on the Accounts page (when you are already signed in; a signed-out browser
lands on the dashboard root after sign-in).

Colour is used only where something needs a look. Grey means fine.

## Pages

Every page loads one page of rows from the server (50 accounts or 100 quotas,
records or events) and loads more as you scroll. Filters run on the server,
so they cover every account, not only the rows on screen. Counts on cards,
segments and headers come from the collected summaries, never from the rows
loaded so far. Long lists draw only the rows you can see, so a page with
thousands of rows stays responsive.

| Page | Answers | What you do there |
|---|---|---|
| **Overview** | What needs my attention? | Cards for accounts, quotas at Warning or Critical, healthy accounts, Happy path (AWS raised the limit) and Unhappy path (needs a manual increase). "Things to check" links to the right page. |
| **Accounts** | Is each customer covered? | One row per account with its customer, support plan and status. Segments filter by worst level. Expand an account for its regions (AM mode, Enforce, highest usage, scan), AM coverage and scan coverage. The ⋯ menu has the customer report, the account's quotas, Collect now, rename and rename customer. |
| **Quota utilization** | What is close to the limit? | Highest utilization first. Filter by level, account, region, service or text. Click a quota for its trend, recommendation and a link to it in Service Quotas. |
| **Scan coverage** | Did the last scan cover everything? | Grouped by account, accounts with problems first, with a summary header (regions complete, incomplete and failed, never scanned, region gaps, role updates). Expand an account for its regions; **Load more** fetches the next accounts. |
| **Health events** | What did AWS tell us? | Click an event for its status, dates, affected quotas (with Service Quotas links) and the full AWS message. |
| **Quota records** | What do I do now? | Click a record for usage then and now, numbered next steps, and why each notification was or wasn't sent. **Mark resolved** closes an Action required record; **Reopen** undoes it. |
| **Notifications** | Who gets alerts? | Subscribe or remove email endpoints on the SNS topics. |

The account and region filters at the top apply to every page.

## Finding an account

The account filter is a search box. Type part of an account ID, the account
name or the customer name; several words must all match, in any order, and
case does not matter. The server searches every account and returns up to
200 matches, accounts that need attention first. The list shows "Showing N
of M" when there are more matches than it lists; type more to narrow it.

- Press `/` anywhere on the page to jump to the search box.
- Use Up and Down to move through the list, Enter to pick an account and
  Esc to close the list.
- The last five accounts you picked are listed when the box is empty.

## Bulk actions

**Bulk actions** on the Accounts page applies one action to many accounts:
enable or disable Automatic Management, set the AM mode, turn Enforce on or
off, pause or resume, or Collect now. Choose the accounts (the current
segment and search, or the rows you selected) and, for region actions, the
regions.

1. QuotaWarden first runs a dry run and shows what the request covers, for
   example "120 accounts × 4 regions = 480 requests". Nothing is changed yet.
2. Confirm to queue the request.
3. A progress bar shows how many targets are pending, running, done, failed
   or skipped. Failed targets are listed with the reason.

The dashboard never changes a customer account itself. It queues each target
as a request, and the scheduler runs the requests and records the result. One
bulk request can cover up to 5,000 targets (accounts × regions); split larger
changes. While the deployment is paused (kill switch) the AM actions are
refused.

## Collect Now

- **Collect now for this account** (account ⋯ menu) queues a collection of
  every region of that account. The dashboard follows the request and shows
  the scheduler's result: done, failed (with the reason) or skipped (for
  example while the account is paused). A paused account must be resumed
  first.
- **Collect Now** in the header queues a collection of every account. It is
  refused while a collection is queued or running, and for a cooldown period
  after the last one. The header shows queued, running, completed or failed,
  checking every 15 seconds for up to 10 minutes. A collection can take
  longer at scale; the Overview freshness line shows when the last cycle
  finished.

Per-region AM actions (Enable AM, Disable AM, Enforce) are queued the same way
and show the scheduler's result when it arrives.

## Mark resolved

Use it after the quota was handled (limit raised, or usage dropped and no
request is needed). The record keeps who resolved it, when and your note. It
stays resolved until AWS sends a new update for that event; then it reopens
by itself. It changes only QuotaWarden's records, never the customer account.

## Export

**Export** downloads a CSV file with the filters currently set on the page:

| Choice | `type` | Rows |
|---|---|---|
| Quotas (CSV) | `quotas` | Quota rows with usage, highest utilization first (level, account, region, service and text filters apply). |
| Records (CSV) | `records` | Quota records (`path_status` and `account_id` filters apply). `events` is accepted as another name for `records`. |
| Accounts (CSV) | `accounts` | One row per account with AM status, mode, compliance and assessment counts (text, status, level and `account_id` filters apply). This is the default. |

The file is streamed. Its last line says whether it is complete:

| Last line | Meaning |
|---|---|
| `#rows,<N>` | Complete: N data rows above it (the header not counted). Written only after the last row. |
| `#truncated,<N>,<reason>` | Incomplete: the server stopped after N rows. `reason` is `time_limit` (the export budget, 840 s on the web function, ran out), `read_failed` (a database read failed) or `error`. The server logs `QW_EXPORT_TRUNCATED`. |
| anything else | Incomplete: the connection was cut in transit. |

The dashboard checks the last line and warns you when the file is
incomplete; narrow the filters and export again. Scripts that read
`/api/v1/quotawarden/export` or the internal `export` route should check it
the same way and drop it before loading the rows. The full quotas export for
1,000 accounts (about 500,000 rows, 70 MB) takes about 5 minutes; see
[architecture.md](architecture.md#web-tier-limits).

At most 10 exports run at once in a deployment and 1 per user
(`WebMaxConcurrentExports`, `WebMaxExportsPerUser`). Another export gets
429 with `Retry-After: 30` and a JSON error (`reason` `export_user` or
`export_busy`) before anything is read; the dashboard shows the message.
Scripts should wait `Retry-After` seconds and try again. Callers with the
API key share one per-user count.

Cells that start with `=`, `+`, `-` or `@` are escaped so spreadsheets do not
run them as formulas.

## Roles

Sign-in uses the Cognito user pool created by the deployment. Two groups
control what a user can do:

| Group | Can |
|---|---|
| `QuotaWardenAdmins` | Everything: AM actions, Enforce, bulk actions, Collect Now, mark resolved and reopen, rename accounts and customers, subscribe and unsubscribe notifications. |
| `QuotaWardenViewers` | Read every page and download exports. |

Users in no group are read-only, like viewers. A viewer sees the action
buttons turned off ("Admins only") and a read-only notice. The server enforces
the same rule: every change request from a non-admin gets 403
`Admin role required`.

Add a user to a group with:

```bash
aws cognito-idp admin-add-user-to-group \
  --user-pool-id <user-pool-id> \
  --username <username> \
  --group-name QuotaWardenAdmins
```

Group membership is read at sign-in and refreshed every hour, so adding or
removing a user takes effect within an hour (or at the next sign-in).

Lost authenticator: an admin deletes and re-creates the user (`aws cognito-idp admin-delete-user`, then `admin-create-user` and `admin-add-user-to-group`); the user registers a new authenticator at the next sign-in.

## Security notes

- **CSRF.** Every change request (POST, PUT, PATCH, DELETE) must send the
  header `X-QW-CSRF` with the value of the `qw_csrf` cookie. The token is
  tied to the session; a missing or wrong token gets 403
  `CSRF token missing or invalid`. The dashboard sends it for you.
- **CORS.** Off by default; the dashboard and the API share one origin. Set
  the `CORS_ORIGINS` environment variable to a comma-separated list of
  explicit origins only if another site must call the API. `*` is ignored.
- **Account scope.** Every endpoint only returns accounts registered with
  this deployment (active or paused). Any other `account_id` gets 404.

## API reference

All routes below are under `/api/v1/quotawarden-internal/`, need a signed-in
session (401 otherwise) and return JSON unless noted. Routes marked *Admin*
also need `QuotaWardenAdmins` and the CSRF header.

**Paging.** List routes take `limit` (1 to 200; anything else is 400) and
return `{"items": [...], "next": <cursor or null>, "total": <count or null>,
"partial": <bool>}`. Pass `next` back unchanged with the same filters to get
the following page; a changed filter or an altered cursor is 400. `total` is
set when it comes from the collected summaries, and `null` when counting would
need a full read (for example with a text search). Each request reads a fixed
number of database pages; when that budget runs out before the page is full,
it returns the rows found with `partial: true` and a `next` cursor.

**Errors.** Bad input is 400 and an unknown account is 404, both as
`{"error": {"code": ..., "message": ...}}`. If the database cannot be read
the answer is 503 with `Retry-After: 5`, never an empty list, and the server
logs `QW_READ_FAILED route=<path> source=<table> reason=<error type>`.

| Method and path | Parameters | Returns |
|---|---|---|
| `GET me` | | `{user, groups, is_admin}` |
| `GET accounts` | `q` (≤ 200 characters, words ANDed over ID, name and customer), `status` (`active`, `paused`), `level` (`critical`, `warning`, `watch`, `ok`, `no_data`), `sort` (`attention` default, `id`, `name`), `limit` (default 50), `next` | Accounts page with counts, worst level, problems, last check and AM fields. |
| `GET quotas` | `level` (comma list of `critical`, `warning`, `watch`, `ok`; default all), `account_id`, `region`, `service`, `q`, `limit` (default 100), `next` | Quota rows with usage, highest utilization first. |
| `GET summary` | | Portfolio counts, top 10 quotas, up to 20 accounts needing attention (`needs_attention_total`), regions, freshness, `collect_status`, deployment mode, thresholds. |
| `GET records` | `path_status`, `account_id`, `limit` (default 100), `next` | Quota records, newest first, with `display_label` and `display_color`. |
| `GET events` | `account_id`, `region`, `since` (ISO 8601), `limit` (default 100), `next` | Events, newest first: `timestamp, account_id, event_type, description, region, status, source, details, customer_name`. |
| `GET coverage` | `status` (`all` default, `incomplete`, `failed`), `account_id`, `limit` (default 50), `next` | `{summary, accounts: [{account_id, name, problems, regions, not_scanned, region_gap, role_updates}], next, total}`, accounts with problems first. |
| `GET accounts/<id>/regions` | | Per-region AM, Enforce, usage and scan state for one account. |
| `GET accounts/<id>` | | Quota records of one account (older response shape). |
| `GET accounts/<id>/report` | | Self-contained HTML report for the customer. |
| `GET assessment/<id>` | `page`, `limit`, `scenario` | AM assessment rows of one account. |
| `GET assessment/<id>/export` | `scenario` | The assessment as CSV. |
| `GET quotas-overview` | Same filters as `quotas`, `limit` (default 100), `next` | Quota rows in the older response shape; prefer `quotas`. |
| `GET recent-events` | `limit` (default 20, max 100), `account_id`, `region` | Events in the older response shape; prefer `events`. |
| `GET export` | `type` (`quotas`, `records`, `accounts` default; `events` = `records`) plus that list's filters | Streamed CSV (see Export). |
| `GET bulk/<request_id>` | | `{batch_id, total, counts: {pending, running, done, failed, skipped}, complete, failed: [{target, result}]}` (up to 20 failures). |
| `GET notifications/subscriptions` | | Subscriptions on the two QuotaWarden topics. |
| `POST bulk` *Admin* | JSON `action` (`enable`, `disable`, `set_mode`, `enforce`, `pause`, `resume`, `collect_now`), `mode` (`notify_only`/`notify_and_adjust` for `enable`; `observe`/`notify_only`/`notify_and_adjust` for `set_mode`, required; `on`/`off` for `enforce`, required), `filter` (`account_ids` up to 5,000, `status`, `level`, `am_mode`; all ANDed), `regions` (region actions only; default every configured region), `dry_run` | Dry run: 200 `{accounts, regions, targets, sample_account_ids}`. Otherwise 202 `{batch_id, request_id, status, accounts, regions, targets}`. Over 5,000 targets is 400. |
| `POST accounts/<id>/collect-now` *Admin* | | 202 `{request_id, status, account_id}`; 409 if the account is paused. |
| `POST collect` *Admin* | | 202 collection of every account queued; 409 one is already queued or running; 429 cooldown. |
| `POST accounts/<id>/regions/<region>/enable-am` *Admin* | JSON `mode` (optional: `notify_only`, `notify_and_adjust`) | 202 with `request_id`; poll `bulk/<request_id>`. |
| `POST accounts/<id>/regions/<region>/disable-am` *Admin* | | 202 with `request_id`. |
| `POST accounts/<id>/regions/<region>/enforce` *Admin* | JSON `enforce` (true or false) | 202 with `request_id`. |
| `POST accounts/<id>/records/resolve` *Admin* | JSON `quota_key`, `note` | Marks an Action required record resolved (409 for any other status). |
| `POST accounts/<id>/records/reopen` *Admin* | JSON `quota_key` | Reopens a resolved record. |
| `POST accounts/<id>/rename` *Admin* | JSON `custom_name` (≤ 100 characters) | Sets the account's display name. |
| `POST tenants/<tenant_id>/rename` *Admin* | JSON `custom_name` | Sets the customer's display name. |
| `POST notifications/subscribe` *Admin* | JSON `topic` (`health`, `alerts`), `protocol` (default `email`), `endpoint` | Adds a subscription to a QuotaWarden topic. |
| `POST notifications/unsubscribe` *Admin* | JSON `subscription_arn` | Removes a subscription from a QuotaWarden topic. |

`GET /api/v1/health` (no session) reports that the web tier is up and reads
nothing from the database.

## Performance

`dashboard/tests/perf/test_scale_benchmark.py` seeds 1,000 accounts × 4
regions × 10 quota rows (plus records and events) in a local DynamoDB mock and
calls every list endpoint. It fails if any call scans a table, reads more
items than its page budget allows, or takes longer than 3 seconds. Run it with:

```bash
cd dashboard
python3 -m pytest tests/perf -q -s
```

`QW_BENCH_ACCOUNTS` changes the number of accounts and `QW_BENCH_BUDGET_S`
the time budget per call. With `CI=true` the time budgets are reported but
not asserted; the no-Scan and items-read checks always run.

Settings that affect reads (environment variables of the web function):

| Variable | Default | Meaning |
|---|---|---|
| `QUOTAWARDEN_READ_CACHE_SECONDS` | 60 | How long each web function instance keeps the account list and scope before reading them again. A rename, resolve or reopen clears the caches of every instance on its next request. |
| `QW_PAGE_BUDGET` | 3 | Database pages read per source for one list request. |
| `QW_REQUEST_DEADLINE_SECONDS` | 25 | Time limit for one JSON request (at most 50). |
| `QW_EXPORT_DEADLINE_SECONDS` | 50 (the web function sets 840) | Time limit for one CSV export (at most 870). Keep it below the 900 s function and integration timeouts. |

## Known limits

- **Portfolio events come from quota records.** Without an account filter,
  Health events lists quota records (which include the quota events AWS Health
  sends). With an account picked, it also lists that account's AWS Health
  events.
- **Per-account quota order.** With an account picked, quotas are listed by
  region and then by service and quota, not by utilization across regions.
  Without an account, the list is highest utilization first.
- **Search totals.** With a text search, region or service filter, quota
  totals are not counted (`total` is `null`), because counting would read
  every row.
- **Bulk size.** One bulk request covers up to 5,000 targets (accounts ×
  regions).
- **Account list freshness.** A newly registered account or a new
  collection can take up to `QUOTAWARDEN_READ_CACHE_SECONDS` (60 s) to show on
  every web function instance. Changes made in the dashboard (rename,
  resolve, reopen) show at once: they bump a counter that every instance
  checks once per request.
