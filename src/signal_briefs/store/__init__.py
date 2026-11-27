"""SQLite store package (sole importer of sqlite3)."""

from .database import Store, StoreError, QuotaExceededError, PermissionDeniedError

__all__ = ["Store", "StoreError", "QuotaExceededError", "PermissionDeniedError"]
