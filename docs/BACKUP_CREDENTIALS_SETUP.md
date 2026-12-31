# Backup credentials and account access

This guide supports [the backup implementation plan](./BACKUP_AND_RECOVERY_PLAN.md). It lists what to prepare for a Supabase database export, MongoDB Atlas recovery mirror, Cloudinary asset copy, and private object storage. **No credentials belong in this document, a Git commit, an issue, or chat.** Put them in the backup worker's secret manager when the worker deployment is ready. Store the recovery copy of encryption keys separately from production.

The repository currently has `DATABASE_URL`, `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, and `CLOUDINARY_API_SECRET` for the production backend. Reuse their account/project details where appropriate, but create dedicated backup access where the provider supports it. Do not put backup credentials in `frontend/`, `wellcircle-web/`, Vite variables, or Telegram bot settings.

## What to prepare

| Service | Needed for | Information or secret to store in the backup worker |
| --- | --- | --- |
| Supabase PostgreSQL | Full export and change queue reader | Project reference; backup database connection string; separate migration/admin access for setup |
| MongoDB Atlas | Recovery mirror | Cluster connection string for a dedicated database user; database name; allowed worker IP/network path |
| Cloudinary | Asset inventory and original downloads | Cloud name, API key, API secret for the correct product environment |
| Private object storage | Encrypted database and media copies | Bucket/container name, region/endpoint, and worker identity or scoped access keys |
| Encryption/key manager | Encrypt backups and restore them | Key identifier and permission to encrypt/decrypt; documented recovery owner |

Proposed environment variable names for the future worker are `BACKUP_POSTGRES_URL`, `BACKUP_MONGODB_URI`, `BACKUP_MONGODB_DATABASE`, `BACKUP_CLOUDINARY_CLOUD_NAME`, `BACKUP_CLOUDINARY_API_KEY`, `BACKUP_CLOUDINARY_API_SECRET`, `BACKUP_BUCKET`, `BACKUP_BUCKET_REGION`, and `BACKUP_ENCRYPTION_KEY_ID`. If the bucket is not AWS S3, also use `BACKUP_S3_ENDPOINT`. The implementation will settle the exact names; creating the accounts does not require putting any of these values in the repository.

### 1. Supabase database

1. Open the correct project in the [Supabase Dashboard](https://supabase.com/dashboard). Record the **project reference** and check the current plan and Database > Backups page. These are identifiers/settings, not credentials.
2. Select **Connect** at the top of the project and copy the **Direct** database connection string. A long-running backup worker should use direct access when its network supports IPv6. If the worker has only IPv4, choose **Session pooler**, port 5432. Copy the dashboard-provided host and username exactly. Do **not** use the transaction pooler on port 6543 for dumps or migrations. [Supabase connection guide](https://supabase.com/docs/guides/database/connecting-to-postgres)
3. Supply the database password in the worker secret manager. If you do not know it, reset it through the project's database settings and update every existing service that uses that password. Encode special characters if placing the password inside a URI. A connection string containing the password is a secret.
4. Prepare **two kinds of access**: (a) a setup identity that can install the backup schema/triggers, and (b) a steady-state worker identity that can read every required table and schema, claim/acknowledge queue work, and perform consistent exports. The exact grants depend on the production catalog and row-level security; validate full row counts before considering a limited role usable. Never assume the public `anon` key can back up the database.
5. Confirm the worker can reach the selected endpoint with TLS. Supabase documents server-certificate verification and the downloadable root certificate in Database settings. Keep the certificate path and connection method with the worker configuration. [Supabase TLS connection guidance](https://supabase.com/docs/guides/database/connecting-to-postgres)

The existing backend's `SUPABASE_URL`, `SUPABASE_ANON_KEY`, and `SUPABASE_JWT_SECRET` are **not** substitutes for a PostgreSQL export connection. Only add a Supabase service/API key if the implementation finds actual Supabase Storage objects or uses an API requiring one. [Supabase database backups](https://supabase.com/docs/guides/platform/backups)

### 2. MongoDB Atlas

1. Open [MongoDB Atlas](https://cloud.mongodb.com/), select the organization to which your $500 credit applies, and verify **Billing > Credits** for amount, expiry, and eligible services before creating a cluster.
2. Create/select a project and a cluster sized to the measured data. If using Flex, confirm the mirror plus indexes fit within its 5 GB storage limit. Atlas Flex currently has usage-based pricing; credit terms are account-specific. [Atlas Flex limits](https://www.mongodb.com/docs/atlas/reference/flex-limitations/) · [Atlas Flex costs](https://www.mongodb.com/docs/atlas/billing/atlas-flex-costs/)
3. Under **Security > Database Access**, add a **database user** for the backup worker. Grant `readWrite` only on the chosen backup database, such as `wellcircle_backup`. Do not use an Atlas dashboard login, cluster-wide admin role, or the production app's identity. Save the generated password in the worker secret manager. [Atlas database users](https://www.mongodb.com/docs/atlas/security-add-mongodb-users/)
4. Under **Security > Network Access**, allow the backup worker's stable outbound IP or approved private network path. Avoid a permanent allow-all rule. The application will not connect from users' browsers. [Atlas connection requirements](https://www.mongodb.com/docs/atlas/connect-to-database-deployment/)
5. On the cluster page, choose **Connect > Drivers**, copy the Atlas-provided `mongodb+srv://...` connection string, insert the dedicated username/password, and store the full URI as a secret. Keep the backup database name separately. Percent-encode reserved characters in the password. [Atlas driver connection](https://www.mongodb.com/docs/atlas/driver-connection/)

A separate read-only credential can be created later for recovery checks. Atlas snapshot configuration and billing alerts should be reviewed after cluster creation.

### 3. Cloudinary

1. Open the [Cloudinary Console](https://console.cloudinary.com/) and select the **product environment actually used by Well Circle**. Find its cloud name and its credentials under **Settings > API Keys**. Access to the API Keys page depends on your Cloudinary role. [Cloudinary credential guide](https://cloudinary.com/documentation/developer_onboarding_faq_find_credentials)
2. Prefer a dedicated backup API key if your account permits it. The worker needs authorized asset listing and original download; the current backend already has an API key/secret for uploads and deletes. Save the cloud name, key, and secret in the worker secret manager. Treat the API secret as sensitive. Check whether private/authenticated assets need additional access.
3. In **Settings > Backup**, inspect whether automatic backup is already enabled. If you enable it, also run **Back Up Existing Assets**; enabling future backups alone does not cover old uploads. Cloudinary-managed backup is available across plans, while use of your own external S3/GCS/Azure backup location requires a paid plan. [Cloudinary backup setup](https://cloudinary.com/documentation/backups_and_version_management)
4. If the implementation uses Cloudinary notifications, configure the notification URL only after the receiver exists. The receiver validates the `X-Cld-Signature` and `X-Cld-Timestamp` headers using the Cloudinary API secret. No extra webhook secret is needed. [Cloudinary notifications](https://cloudinary.com/documentation/notifications)

The independent media copy described in the plan needs the API credentials even if Cloudinary's own automatic backup is enabled.

### 4. Private object storage (default: AWS S3)

1. Choose the account and region. In the [S3 console](https://console.aws.amazon.com/s3/), create a dedicated private bucket for Well Circle backups. Keep **Block Public Access** on, enable default encryption, and enable **Bucket Versioning**. Record the bucket name and region. [Create bucket](https://docs.aws.amazon.com/AmazonS3/latest/userguide/create-bucket-overview.html) · [Enable versioning](https://docs.aws.amazon.com/AmazonS3/latest/userguide/manage-versioning-examples.html)
2. Create a dedicated worker identity with permissions scoped to this bucket and prefix: list bucket, write objects, read objects for verification, and use the encryption key if one is configured. Give delete/version-delete authority only to the separately controlled retention or recovery process if required. Configure lifecycle rules only after the retention and account-erasure policy is agreed.
3. If the worker runs on AWS, attach a role with temporary credentials. If it runs elsewhere and an AWS access key is necessary, create it for a scoped IAM user, save the access key ID and secret once in the worker secret manager, and set a rotation owner. Never create root-user access keys. [AWS access key guidance](https://docs.aws.amazon.com/IAM/latest/UserGuide/securing_access-keys.html) · [IAM user access keys](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_credentials_access-keys.html)
4. Check bucket read/write and version listing with a small harmless test object before sending production exports. Review storage, request, and egress billing alerts.

An S3-compatible provider can be substituted; then provide its endpoint, region, bucket, and scoped access credentials. The MongoDB credit does not pay for this object store unless the credit agreement explicitly says so.

### 5. Worker hosting and secret storage

Choose a long-running worker or scheduled container with outbound access to Supabase, Atlas, Cloudinary, and object storage. The deployed worker needs a place to set encrypted environment secrets, a stable network path for Atlas allowlisting, and a scheduler. Existing Vercel request functions are unsuitable for an always-running backup process. A worker on Render or another container host can be configured when implementation reaches deployment.

In that host's secret manager, enter the values above. Give the setup/migration credential to a one-time migration process rather than the routine worker. Record who can rotate each credential and who can access the encryption key during disaster recovery. Do not copy production secrets to local `.env` files unless an isolated local test specifically requires them.

## Safe handoff checklist

- [ ] Supabase project reference and chosen Direct/Session connection method identified.
- [ ] Dedicated backup database access and separate migration access provisioned and stored privately.
- [ ] MongoDB credit, cluster, scoped database user, connection URI, and worker network access prepared.
- [ ] Cloudinary product environment, cloud name, and backup API credentials stored privately; existing assets backfill checked.
- [ ] Private versioned bucket, region/endpoint, scoped worker identity, and encryption key prepared.
- [ ] Worker host and secret manager selected; secrets entered there, not shared in chat.
- [ ] A backup/restore test confirms credentials and permissions before live sync is enabled.

To begin coding, none of the private values above are required. To connect and validate production, provide **access through the selected secret manager or an approved deployment environment**, plus non-secret project/bucket identifiers and the worker host choice. Do not send passwords or API secrets in a message.
