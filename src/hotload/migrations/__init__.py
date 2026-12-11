"""Alembic migrations, run programmatically at startup (`Database.migrate`) or via `alembic` if preferred."""

from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

HERE = Path(__file__).resolve().parent


def make_config(db_url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(HERE))
    cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
    return cfg


@contextmanager
def _sqlite_lock(db_url: str):
    """The API and every worker migrate at startup, and `docker compose up` starts them together. On PostgreSQL an
    advisory lock serialises them (env.py). SQLite has none, and its processes share one file on one host, so an
    exclusive lock on a file beside the database does the same job: the first process migrates, the rest wait and then
    find the schema current. The OS releases the lock if the process dies."""
    url = make_url(db_url)
    database = url.database or ""
    if not url.get_backend_name().startswith("sqlite") or database in ("", ":memory:") or database.startswith("file:"):
        yield
        return
    try:
        import fcntl
    except ImportError:  # not POSIX (native Windows): run unlocked, as before
        yield
        return
    lock_path = Path(database).with_name(Path(database).name + ".migrate.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def upgrade(db_url: str, revision: str = "head") -> None:
    """Blocking. Run in a thread: Alembic's async env starts its own event loop."""
    with _sqlite_lock(db_url):
        command.upgrade(make_config(db_url), revision)
