"""Operator-selected storage for verified, inactive copies. No live database access on the share."""

# The launcher and sibling API workers must allow the backup to finish
# before asking whether a schema migration has stalled.
MAX_UPGRADE_BACKUP_SECONDS = 1_800
