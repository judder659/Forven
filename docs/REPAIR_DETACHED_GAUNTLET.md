# Recover detached Gauntlet history offline

Use this tool when an older profile has Gauntlet steps, events or artifacts whose `workflow_id` no longer points to a workflow. First compare the profile with an exact matching backup. If the available backup contains the full history, follow the [upgrade and recovery guide](UPGRADE.md) to verify it in isolation.

The utility preserves detached evidence in separate tables in a **new database copy**. It creates no workflows, attaches no evidence to a strategy and starts no jobs. A successful repair makes no strategy eligible for promotion or trading. The original database stays in place.

## Prepare a private snapshot

1. Stop all writers and make a complete protected backup following [UPGRADE.md](UPGRADE.md). Keep keys, workspace files, other databases, sidecars and external data together in that backup.
2. Create a separate, standalone SQLite backup of the main database in an empty private working directory outside the profile. A completed managed SQLite backup can supply this file. A copy of the main file taken while SQLite was writing can omit committed changes.
3. Close database viewers and other clients. Leave all original sidecars intact. If a nonempty WAL, shared memory or rollback journal accompanies the candidate file, obtain a fresh standalone backup. Never delete these files to make the check pass.
4. Use direct, absolute paths without symlinks, junctions or hard links. Keep every output local, access-controlled and outside automatic cleanup. Reserve space for another database copy and the original pages changed by SQLite.

## Inspect and repair

From the source checkout, substitute private paths for the example paths. The utility uses only the Python standard library. Run each command separately, reviewing its JSON output and exit status before continuing.

```sh
python scripts/repair_detached_gauntlet.py inspect /private/forven-recovery/snapshot.db
python scripts/repair_detached_gauntlet.py repair /private/forven-recovery/snapshot.db /private/forven-recovery/repaired
python scripts/repair_detached_gauntlet.py inspect /private/forven-recovery/repaired/forven.db
```

On Windows use absolute paths such as `D:\Private\ForvenRecovery\snapshot.db` and enclose paths containing spaces in quotes. The output parent must already exist. Each output directory must be new.

A successful command exits with code 0 and reports the three detached row counts and a digest of the affected rowids. A refusal exits with code 2. Investigate the reason before retrying. A clean input needs no repair. Other foreign key violations, unsupported schema changes, unexpected dependent writes, failed integrity checks, file aliases and an existing destination all stop publication. Use a local filesystem that supports atomic directory publication without replacement.

The repaired database must report zero detached records. Check the new directory for these three private files.

| File | Purpose |
| --- | --- |
| `forven.db` | Repaired full database. The existing tables retain the rows that still have their workflows. |
| `manifest.json` | Input and output SHA-256 digests, input size, changed row counts, rowid digest and undo file digest. |
| `undo.bin` | Original bytes of changed SQLite blocks. This can contain sensitive data from unrelated records sharing a page. Protect it as carefully as the database. |

The recovery tables are `recovery_gauntlet_steps`, `recovery_gauntlet_events` and `recovery_gauntlet_artifacts`. Each contains `source_rowid` followed by the original columns with the original SQLite storage types. The `metadata_json` field in `recovery_gauntlet_manifest` records the source table definitions, database versions and source digest. The transaction checks each archived value and its storage type before removing the exact detached rowids. It refuses unexpected writes, including changes to linked active records. It checks SQLite integrity and all foreign keys again after committing the private copy.

## Prove reversal before considering a restore

Keep the repaired folder pristine. Run the reversal against its original, unchanged contents.

```sh
python scripts/repair_detached_gauntlet.py reverse /private/forven-recovery/repaired/forven.db /private/forven-recovery/reversed
```

The command verifies the recovery files and reconstructs the original database byte for byte in another new directory. Confirm that the reversed `output_sha256` equals the repair's `source_sha256`. The reversed database intentionally contains the old foreign key defects. Keep it for recovery or comparison only. Reversal cannot merge later changes. SHA-256 detects a mismatch between copies. Keep the original backup and its digest separately to establish authenticity.

To evaluate the repaired database, use a **separate copy** in an isolated profile with its matching keys and files. Verify all ledger, trade, strategy, settings, history and position records against the protected backup and independently reconcile any outstanding exposure. Follow the [normal restore checks](UPGRADE.md) before any use in an installation. The tool never installs a database or contacts a venue.
