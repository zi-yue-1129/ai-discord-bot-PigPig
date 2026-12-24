# Backups and log cleanup

## Nightly backup

After `backup.hour` (owner default time zone, Asia/Taipei unless configured) the bot copies every SQLite database under `data/` and takes a
snapshot of the Qdrant memory collection into `data/backups/nightly/<date_time>/`. The newest `keep`
backups are kept. Settings are in the `backup` section of `base.yaml`.

A large collection makes large snapshots, so check that the disk can hold `keep` of them.

### Restoring

1. Stop the bot.
2. Copy the database files from the backup over the ones under `data/`, and delete the matching
   `-wal` and `-shm` files.
3. Upload the snapshot to Qdrant (this replaces the collection):

   ```bash
   curl -X POST "http://localhost:6333/collections/<collection>/snapshots/upload?priority=snapshot" \
     -F "snapshot=@<file>.snapshot"
   ```

4. Start the bot.

## Log cleanup

Once a day, log files older than two days are gzipped (`logging.rotation.compress`). Files past
`per_level_retention` (or `rotation.retention_days`) are deleted only when
`logging.rotation.delete_expired` is `true`.

Libraries the bot uses log at `logging.third_party_default_level` (`WARNING`).
