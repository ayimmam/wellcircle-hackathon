# Supabase and Cloudinary backup implementation plan

Status: proposed, except for a simpler weekly backup, live since 2026-12-31. That one is a cron job in the private `wellcircle-backups` repository: an encrypted, restore-tested copy of the database and its uploaded files, with the newest 12 kept. Its README covers setup and restoring. It costs nothing and replaces neither the daily exports nor the MongoDB mirror proposed below, so up to a week of data can still be lost.
Prepared: 2026-11-08. Based on repository inspection and current vendor documentation. Account plans, production volumes, existing backup settings, and MongoDB credit terms remain unverified.

## Recommended design

Keep Supabase PostgreSQL as the production database and Cloudinary as the media service. Add automatic **one-way** replication to MongoDB Atlas for recovery of business records, plus independent, versioned object storage for database exports and original media files. Retain historical backups alongside the latest synced state: a mirror alone also copies accidental corruption and deletion.

Use the $500 MongoDB credit if it covers an appropriately sized Atlas cluster. The essential protection is a restorable PostgreSQL export and an independent copy of uploaded files; ship those first. MongoDB adds a queryable recovery copy, but the current SQLAlchemy backend cannot switch to MongoDB through a connection-string change. Automatic application failover and two-way writes are outside this plan.

```mermaid
flowchart LR
    A[Browser and Telegram apps] --> B[FastAPI backend]
    B --> P[Supabase PostgreSQL]
    B --> C[Cloudinary]
    P --> O[Transactional change queue]
    O --> W[Independent backup worker]
    W --> M[MongoDB recovery mirror]
    P --> D[Consistent PostgreSQL exports]
    D --> S[Private versioned object storage]
    C --> W
    W --> S
    W --> H[External freshness monitor]
```

## Repository findings and coverage

- `backend/app/database.py` uses SQLAlchemy with PostgreSQL, including transaction-pooler handling on Vercel. Database triggers can capture API writes, bot writes through the API, and direct SQL maintenance changes.
- Identity lives in `users` and `auth_identities`; browser Google sign-in is verified through Firebase in `backend/app/services/firebase_auth.py`. Preserve those identity links and password hashes securely. Firebase/Google configuration and Telegram credentials require a separate secrets/configuration recovery inventory; copying database rows does not back up those services.
- `backend/app/services/cloudinary_service.py` centralizes uploads/deletes and currently returns only `url` and `public_id`. Its supported folders are certificates, receipts, providers, stories, posts, avatars, and circle banners; PDFs use the `raw` resource type.
- Assets are deleted during avatar replacement and story maintenance. Existing code intentionally purges story bytes after their lifetime; backup retention must explicitly respect that behavior.
- Some records store only a media URL, so Cloudinary inventory must be reconciled with database references. External Telegram/Google photo URLs are not owned Cloudinary assets and require an explicit coverage decision.
- Vercel does not provide a reliable always-running process. Run backup workers independently of API lifespans, and never start another Telegram polling instance for backups.

Back up all application-owned tables and schema, including users/identities, providers, bookings/status history/inventory, points ledger/redemptions/awards, communities/circles/membership, subscriptions/revenue/verification records, posts/comments/reactions, evidence, preferences, notifications, and wearable records. Inventory the actual production catalog rather than relying only on ORM models. A newly introduced table must fail the coverage check until classified.

Encrypted full recovery exports preserve the complete required database scope. The MongoDB mirror excludes active OTP challenges and other short-lived authentication material; token fields require field-level protection or a documented reauthorization path. Any omitted cache must have a tested rebuild procedure. Check for Supabase Auth, Storage, functions, and custom schemas in production even though the inspected primary paths use backend authentication and Cloudinary.

Supabase database backups exclude actual Storage API files. If any buckets are in use, add a separate object-copy task. Paid Supabase plans provide daily database backups; free projects need regular off-site exports. See [Supabase database backups](https://supabase.com/docs/guides/platform/backups).

## Recovery targets

These are initial acceptance targets, to be measured in a restore drill rather than treated as guarantees.

| Protection | Target after implementation |
| --- | --- |
| MongoDB business-record mirror | Changes copied within 5 minutes under normal conditions |
| New Cloudinary originals | Independently copied within 5 minutes; alert on gaps |
| Complete native PostgreSQL recovery | Daily consistent export; up to 24 hours of data loss without PITR |
| PostgreSQL point-in-time recovery | Optional Supabase PITR, subject to plan and measured restore behavior |
| Service recovery | Initial target of 4 hours; measure database, media, authentication, and deployment recovery |
| Detection | Alert when oldest pending work or external heartbeat is over 10 minutes old |

The mirror's 5-minute target does not establish transactionally consistent, whole-database recovery at that granularity. Native exports/PITR supply the consistent database recovery baseline. Verify media completeness separately for each selected recovery point.

## Implementation sequence

### 1. Inventory and account preflight — about half a day

- Measure database size, tables, row-change rate, Cloudinary asset counts/bytes/types, daily uploads, and expected retention growth.
- Confirm Supabase and Cloudinary plan capabilities, database dump connectivity through direct/session connections, and actual existing backup settings.
- Confirm MongoDB credit expiry, eligible products, region restrictions, and charges after exhaustion. Do not assume the credit covers storage outside Atlas.
- Select a private object-storage destination supporting versioning, retention controls, and encryption. Prefer a separate account/security boundary from the production providers.
- Record credential references in the secret manager. Use a separate backup identity with complete required read coverage, including RLS-protected rows, and only the write permissions needed for queue claims/acknowledgements. Never put credentials or data dumps in Git or build artifacts.

Deliverable: coverage inventory, retention matrix, measured cost estimate, and successful read-only connection checks.

### 2. Establish native backups and original-file copies — 1–2 days

- Build a containerized Python backup job with a PostgreSQL client compatible with the source server. Use a verified Supabase-compatible export/restore procedure covering schema, data, required roles/grants, functions, triggers, policies, extensions, sequences, and managed-schema handling. Preserve consistent data snapshots; fail on incomplete exports.
- Produce daily encrypted exports in object storage with schema version, Git revision, timestamp, object keys, sizes, SHA-256 checksums, and completion status. Only publish the completed manifest after verification. Run a native restore before declaring the export usable.
- Enumerate Cloudinary originals with pagination and rate-limit backoff, including `image`, `raw`, and any discovered `video` resources and non-public delivery types. Copy original bytes, not thumbnails or delivery URLs alone.
- Save immutable asset/version identifiers, `public_id`, resource/delivery type, version, format, metadata, bytes, and checksum alongside each copy. Preserve overwrite versions and metadata needed to re-upload.
- Reconcile referenced media against the inventory and report missing/inaccessible files. Record partial failures explicitly; a database backup can succeed while media coverage remains incomplete.

Cloudinary's automatic backup can provide another protection layer: it must be enabled, and existing assets need a backfill. External backup storage is a paid-plan feature. Where available, configure native external backup as well as a tested export/restore path; otherwise use the authenticated worker. See [Cloudinary backup documentation](https://cloudinary.com/documentation/backups_and_version_management).

### 3. Add reliable Supabase → MongoDB sync — 2–3 days

- Install migrations for a private backup schema containing a durable outbox and per-record revision registry. Attach transactional INSERT/UPDATE/DELETE triggers to classified application tables, including composite keys and cascading deletes. Restrict queue access and apply migrations before deploying dependent code.
- A change event contains a unique event ID, table/key, operation, typed row payload, row revision, schema version, and transaction context. Increment revisions under a per-key database lock in the source transaction; retain the revision registry across delete/recreate cycles.
- Use one dispatcher initially. Poll committed, unacknowledged events with recoverable leases; acknowledge each event only after durable destination success. Retry with exponential backoff and jitter; retain failed events and alert on poison records. Queue insertion failure rolls back the source write, so monitor queue growth, disk space, and added write latency.
- Never checkpoint by only the largest numeric event ID: PostgreSQL transactions can commit in a different order. A crashed worker must be able to replay every unacknowledged event.
- Store one MongoDB document per source row with a deterministic table/key ID, reversible PostgreSQL type encoding, source revision, and schema version. Preserve UUIDs, exact decimals, timezone-aware timestamps, JSON, binary values, nulls, and composite keys. Use atomic revision comparisons and deduplicated event IDs so retries and delayed events cannot overwrite newer state.
- Apply deletes as tombstones to the latest-state mirror. Store bounded revision history separately and archive recovery events to versioned object storage. Restrict the mirror writer from deleting retained recovery history where the platform allows it.
- Bootstrap safely: enable capture first, take a repeatable-read snapshot including source row revisions, load it, and replay queued events with revision checks. Include deletions occurring during the snapshot. Validate counts and canonical hashes before enabling normal operation.
- Reconcile all covered keys/row hashes daily. Ignore queue/backup schemas to avoid replication loops. Detect TRUNCATE, schema changes, new tables, and trigger-disabling maintenance explicitly; use fresh baseline exports where needed.

Supabase supports asynchronous database webhooks, but this design uses the durable source queue for replay; webhooks may later wake the worker. See [Supabase database webhooks](https://supabase.com/docs/guides/database/webhooks).

### 4. Automate ongoing media sync — 1–2 days

- Add a durable media inventory/job table. Extend internal Cloudinary service metadata while preserving the existing public upload response unless a contract change is needed.
- Verify Cloudinary notification signatures and timestamp freshness against the raw body, persist a deduplicated job, then acknowledge. Treat webhooks as hints and keep periodic inventory reconciliation to repair missed notifications. See [Cloudinary notifications](https://cloudinary.com/documentation/notifications).
- Download with authenticated access as needed; verify downloaded bytes and checksum before marking an asset backed up. Use SDK-generated source URLs or allowlisted hosts rather than arbitrary database URLs.
- Cover API uploads, direct console uploads, seed scripts, and replacements. For app-managed replacement/deletion, ensure any version required by retention policy has a verified independent copy before destruction; queue deletion if necessary. Story expiry follows its separate privacy rule.
- Keep immutable object keys and an asset manifest linking backup versions to source records. A database snapshot is fully recoverable with media only when every required asset version is present.

### 5. Recovery tooling, monitoring, and rollout — 1–2 days

- Add restore tools that default to an isolated target and dry-run; verify checksums and encryption keys before restore. Restore schema, data, constraints, sequences, policies, and required roles using the tested procedure; validate failures rather than ignoring them.
- Re-upload originals preserving public IDs where possible. If restoring into another Cloudinary account changes delivery URLs, generate and validate a mapping for every affected database field. Do not expose backup buckets publicly to serve media.
- Test selected-record recovery from MongoDB with typed decoding and foreign-key checks. Rebuild the primary service on PostgreSQL; a MongoDB mirror is not a hot standby for this backend.
- Configure an external dead-man monitor for last successful export, oldest pending event, backlog size, reconciliation errors, asset-copy gaps, and restore-test age. Monitoring must notice when the worker itself stops.
- Deploy in order: object storage/secrets → baseline backups and restore test → database queue migration → worker/backfill → media hooks → alerts → production restore drill. A rollback stops dispatching while preserving queued work and retained copies.

Estimated total: roughly 6–10 engineering days, with overlap between tasks; account access and large initial copies can extend elapsed time.

## MongoDB credit and ongoing cost

Start with Atlas Flex only if the measured mirror, indexes, and bounded history fit comfortably within its 5 GB limit; alert before 70% usage. Current published Flex pricing is $8–$30 per 30 days. At $30 per period, $500 covers about 16.7 periods of cluster usage before credit expiry or other charges. Confirm credit eligibility before provisioning. See [Flex costs](https://www.mongodb.com/docs/atlas/billing/atlas-flex-costs/) and [Flex limits](https://www.mongodb.com/docs/atlas/reference/flex-limitations/).

Flex includes daily snapshots, starting after the first 24 hours. Use a dedicated tier if measured capacity or required recovery features demand it; price that configuration separately. See [Atlas Flex backups](https://www.mongodb.com/docs/atlas/backup/cloud-backup/flex-cluster-backup/).

Budget separately for worker compute, object storage, retained versions, requests, source egress, restore downloads, and optional Supabase PITR/Cloudinary upgrades. Estimate from measured compressed dump sizes, retained snapshots, original-media bytes, and daily change volume. Set billing alerts and a credit-exhaustion reminder; budget alerts are not spending caps. Keep native export/media protection working if MongoDB is later removed.

## Retention and privacy defaults

- Proposed database-export retention: 7 daily plus 4 weekly copies; extend only after volume/cost review. Keep bounded change history for the same recovery window.
- Preserve replaced durable media through the recovery window. Finalize separate policies for receipts, certificates, financial records, and wearable data before enabling lifecycle rules.
- Stories retain their current short-lived product behavior. Default to excluding expired story bytes from long-term retention; retained database exports may therefore contain intentionally unrestorable expired-story references. Record that exception in each manifest.
- Maintain a deletion/erasure register outside historical snapshots. Reapply it after any restore so deleted accounts, expired stories, and revoked integrations are not resurrected. Enforce expiry across object versions and mirrors as well as current objects; reconcile erasure requirements with any immutable retention lock before enabling it.
- Encrypt in transit and at rest, restrict restore access, audit restores, and keep encryption keys recoverable outside the production account. Password hashes, receipts, identity links, and fitness data are sensitive recovery material.

## Proposed repository changes and validation

| Location | Planned work |
| --- | --- |
| `backend/alembic/versions/<next>_backup_capture.py` | Private queue, revisions, triggers, media inventory |
| `backend/backup/` | Worker CLI, exports, sync, media copies, reconciliation, restore tools, container |
| `backend/app/services/cloudinary_service.py` | Internal asset metadata and durable job integration |
| `backend/app/api/` | Signed Cloudinary webhook receiver, if enabled |
| `backend/app/tests/` and PostgreSQL integration harness | Sync, failure, upload/delete, restore validation |
| `backend/render.yaml` or dedicated deployment manifest | Independent worker/cron; no Telegram poller |
| `docs/API_CONTRACT.md` | Any new webhook or changed upload interface |
| `docs/BACKUP_RUNBOOK.md` | Credentials inventory, restore/cutover instructions, drill evidence |

Required tests include source rollback, direct SQL updates, concurrent transactions committing out of ID order, delete/recreate, composite keys, cascades, stale delivery, duplicate events, worker crashes before acknowledgement, destination outage/recovery, schema drift, paginated media inventory, overwrite races, private/raw assets, expired signatures, and backup-copy failures during deletion. Use real PostgreSQL for trigger/concurrency tests; SQLite cannot prove those guarantees.

Before release, restore a complete export and referenced durable media into isolation; validate row counts/hashes, foreign keys, sequence values, identity linking, points/revenue totals, bookings, password login, and sample certificates/receipts. Disable outbound messages, payments, decay jobs, and Telegram polling during the drill. Measure data loss and time to recovery, including an attempted recovery after deleting a test record and its original asset.

Run backend tests and the repository CI gate for implementation. If shared app behavior changes, run all five required frontend/web gates and include cPanel deployment for `app.wellcircle.et`. Keep all shared feature work in `frontend/src`. This planning-only change requires no application deployment.

Completion means a verified baseline, healthy sync through a simulated outage, measured recovery targets, independently monitored freshness, an approved retention inventory, and a successful documented restore—not merely a running sync process.
