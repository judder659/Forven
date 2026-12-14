# Upgrading Bot Factory memory

Stop the old application and its workers before copying the profile. Back up the entire profile, including `chroma/bots`, any external data and custom strategy files. Keep that backup private and separate from the upgraded copy. Use a fresh Python environment and run `python -m forven.preflight` before starting. Installing over an old environment can leave orjson importable.

Bot Factory now searches for words in the observation text using SQLite FTS5. A query can return fewer results or a different order than vector search. This can change which observations a model receives. Review the memory tab for each bot and compare behaviour in simulation before enabling execution. The existing Windows runner default and both FORVEN_DISABLE_CHROMA flags still disable recall and new observations when set.

On the first read for a bot, Forven copies the materialized documents, IDs, timestamps and scalar metadata from the stopped Chroma 1.x SQLite snapshot into `bot-memory.sqlite3`. It checks the full bot ID and pending writes. It does not load models, rebuild vectors or change the old records. The import runs once per bot. Have the complete snapshot in place before the first read. Changes made later in an old profile will not synchronize.

If the memory endpoint reports unavailable, keep the bot stopped. Check disk permissions and free space, SQLite FTS5 support, and that the legacy snapshot belongs to this profile and was copied after a clean shutdown. Incomplete imports roll back and retry on the next read. The runner can still save new observations during an import failure, so preserve the new database. An affected runner can continue without recalled context. Inspect the logs before resuming.

Include `bot-memory.sqlite3` and its sidecars in every full profile backup. A backup of just `forven.db` omits bot notes. Deleting a bot removes active notes and records a marker against reimport. The original archive and private backups still contain the old notes. Manage their retention separately. For rollback, stop workers and restore the complete pre-upgrade copy into a separate location. Preserve the post-upgrade copy for forward recovery.
