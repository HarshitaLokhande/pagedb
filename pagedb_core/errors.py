"""
Custom errors for the SQL layer.

Each error is a clear, specific exception so callers (and tests) can tell
syntax problems apart from missing tables, bad values, and so on.
"""


class PageDBError(Exception):
    """Base class for all pagedb SQL errors."""


class SQLSyntaxError(PageDBError):
    """The SQL text could not be tokenized or parsed."""


class UnknownTableError(PageDBError):
    """A statement named a table that does not exist."""


class DuplicateTableError(PageDBError):
    """CREATE TABLE was asked for a name that already exists."""


class DuplicateIndexError(PageDBError):
    """CREATE INDEX was asked for a name that already exists."""


class UnknownIndexError(PageDBError):
    """A statement named an index that does not exist."""


class ColumnCountError(PageDBError):
    """INSERT provided the wrong number of values for the table."""


class ValueTooLongError(PageDBError):
    """Serialized row value exceeded the B+ tree's max value size."""


class TransactionError(PageDBError):
    """BEGIN / COMMIT / ROLLBACK used incorrectly (nested or missing BEGIN)."""


class TransactionTooLargeError(PageDBError):
    """
    An explicit transaction dirtied more pages than MAX_TXN_DIRTY_PAGES.

    The open transaction is rolled back automatically before this is raised.
    """


class DatabaseLockedError(PageDBError):
    """Another process or connection already holds the single-writer lock."""


class NotNullError(PageDBError):
    """INSERT / UPDATE tried to put NULL into a NOT NULL column (or the PK)."""


class UniqueViolationError(PageDBError):
    """INSERT / UPDATE violated a UNIQUE constraint."""
