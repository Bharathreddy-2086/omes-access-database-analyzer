"""Clear guidance for database-specific production migrations."""

PG_NOTICE = "Use Alembic/Flyway to apply PostgreSQL versions; catalog/schema.sql is the canonical SQLite schema."


def postgres_notice() -> str:
    return PG_NOTICE
