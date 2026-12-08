# Hobby plan encrypted full backup (draft, opt-in)

This worker is independent of the live recorder, EOD job, trading strategy, and retention job. It performs a logical dump of the database, not a physical cluster snapshot: PostgreSQL roles, cluster-wide settings, Railway variables and external files are not included. The worker writes only an encrypted temporary artifact, uploads it to private Drive with bounded chunks, and reads the remote bytes back to compare SHA-256 and size. It never deletes database rows or Drive files. A successful upload is not a test restore.

## Deployment gate (not activated by this PR)
- Generate an age X25519 key pair locally; retain the private identity offline, never upload it to Railway, Drive or GitHub. Test decryption and retain a second secure copy of the identity.
- Set BACKUP_AGE_RECIPIENT to the public age1... recipient only. Verify this matches the locally held identity.
- Set DATABASE_URL via a private Railway reference to the existing PostgreSQL. No public port.
- Use secret references for GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REFRESH_TOKEN from the existing EOD job. Confirm the OAuth scope can write/read the dedicated private backup folder; a manually created folder may need app authorization. Set GOOGLE_DRIVE_BACKUP_FOLDER_ID to that folder. Verify restricted sharing and Drive quota before running.
- Separate one-shot Railway cron service, Dockerfile path ops/weekly-backup/Dockerfile (repository root build context), no domain, no volume, one replica, restart NEVER. Proposed cron Saturday 04:30 UTC (10:00 IST); choose only after checking market/maintenance calendar. Keep WEEKLY_BACKUP_ENABLED unset until an isolated test and explicit deployment approval. No agent subscription or permanent worker required.
- Ensure sufficient ephemeral disk and time for full export and upload/readback; a single backup is currently about 2.22 GB compressed before age wrapping. Cost is actual CPU/RAM and egress, not zero.
- Tests: cd ops/weekly-backup && python3 -m unittest -v. Build and test the container against a disposable PostgreSQL 18 database and a test Drive folder. Run a one-off production backup only after these pass. Download, decrypt and test restore locally; compare counts. Keep original verified 8 Dec archive.
- Telegram notification and automatic retry/retention are NOT implemented here. Use Railway job logs for pass/fail until notification integration has separate tests. Never prune backups before a verified replacement and explicit retention policy; four full backups is a proposal subject to Drive space.
- Existing daily EOD upload remains unchanged. It covers only selected sources and does not prove every historical row is recoverable. Keep existing retention APPLY block intact until exact row coverage and replay/strategy dependency tests pass.

## Recovery
Download the .dump.age file, check SHA-256 against the verified log, decrypt locally with age -d -i /path/to/private-identity -o restored.dump file.dump.age, then use PostgreSQL 18 pg_restore against a disposable local server. Never point test restore at production. Never share the identity file or the unencrypted dump. Protect decrypted files with local filesystem permissions.

## Known limits
This initial worker fails closed on upload offset errors or expired OAuth sessions; it does not retry interrupted uploads across runs. A partial remote upload may need inspection. It does not guarantee a $5 total bill. No code in this directory is deployed by the existing EOD start command.
