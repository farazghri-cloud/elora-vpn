from datetime import datetime, timedelta
from typing import Dict, List, Tuple

from sqlalchemy import text

from src.database import GetDB, engine
from src.logger import logger

# Log/history tables that grow unboundedly and are NOT required to preserve
# users, active accounts (account.used_traffic is stored directly on account),
# hosts, inbounds, orders, payments, or settings.
LOG_TABLES: Tuple[str, ...] = (
    "account_used_traffic",
    "monitoring_result",
    "notification",
)


def _format_mb(size_bytes: int) -> float:
    return round(size_bytes / (1024 * 1024), 2)


def get_database_stats() -> Dict:
    """Return total database size and per-table size/row statistics."""
    is_postgres = engine.dialect.name == "postgresql"
    tables: List[Dict] = []
    total_size_bytes = 0
    log_tables_size_bytes = 0

    with engine.connect() as conn:
        if is_postgres:
            total_size_bytes = int(
                conn.execute(text("SELECT pg_database_size(current_database())")).scalar()
                or 0
            )
            rows = conn.execute(
                text(
                    """
                    SELECT
                        c.relname AS table_name,
                        pg_total_relation_size(c.oid) AS total_bytes,
                        GREATEST(c.reltuples::bigint, 0) AS estimated_rows
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE c.relkind = 'r'
                      AND n.nspname = 'public'
                    ORDER BY total_bytes DESC
                    """
                )
            ).fetchall()

            for row in rows:
                name = row[0]
                size_bytes = int(row[1] or 0)
                est_rows = int(row[2] or 0)
                is_log = name in LOG_TABLES
                if is_log:
                    log_tables_size_bytes += size_bytes
                tables.append(
                    {
                        "name": name,
                        "size_bytes": size_bytes,
                        "size_mb": _format_mb(size_bytes),
                        "estimated_rows": est_rows,
                        "is_log_table": is_log,
                    }
                )
        else:
            from sqlalchemy import inspect

            inspector = inspect(engine)
            for name in inspector.get_table_names():
                try:
                    est_rows = int(
                        conn.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar() or 0
                    )
                except Exception:
                    est_rows = 0
                tables.append(
                    {
                        "name": name,
                        "size_bytes": 0,
                        "size_mb": 0.0,
                        "estimated_rows": est_rows,
                        "is_log_table": name in LOG_TABLES,
                    }
                )

    core_size_bytes = max(total_size_bytes - log_tables_size_bytes, 0)
    return {
        "dialect": engine.dialect.name,
        "total_size_bytes": total_size_bytes,
        "total_size_mb": _format_mb(total_size_bytes),
        "log_tables_size_bytes": log_tables_size_bytes,
        "log_tables_size_mb": _format_mb(log_tables_size_bytes),
        "core_size_bytes": core_size_bytes,
        "core_size_mb": _format_mb(core_size_bytes),
        "log_tables": list(LOG_TABLES),
        "tables": tables,
    }


def cleanup_database_logs(
    traffic_days: int = 7,
    monitoring_days: int = 7,
    notification_days: int = 30,
    vacuum: bool = True,
) -> Dict:
    """
    Prune old rows from high-growth log tables without affecting account quotas.

    Note: Each account's cumulative traffic is stored directly in account.used_traffic;
    account_used_traffic only stores historical intervals for charts/reports.
    """
    now = datetime.utcnow()
    deleted = {
        "account_used_traffic": 0,
        "monitoring_result": 0,
        "notification": 0,
    }

    from src.accounts.models import AccountUsedTraffic
    from src.monitoring.models import MonitoringResult
    from src.notification.models import Notification
    from src.notification.schemas import NotificationStatus

    is_postgres = engine.dialect.name == "postgresql"

    def _estimate_rows(db_session, table_name: str) -> int:
        if is_postgres:
            val = db_session.execute(
                text(
                    "SELECT GREATEST(reltuples::bigint, 0) FROM pg_class WHERE relname = :t"
                ),
                {"t": table_name},
            ).scalar()
            return int(val or 0)
        val = db_session.execute(text(f'SELECT COUNT(*) FROM "{table_name}"')).scalar()
        return int(val or 0)

    with GetDB() as db:
        if traffic_days == 0 and is_postgres:
            deleted["account_used_traffic"] = _estimate_rows(db, "account_used_traffic")
            db.execute(text('TRUNCATE TABLE "account_used_traffic"'))
        elif traffic_days >= 0:
            query = db.query(AccountUsedTraffic)
            if traffic_days > 0:
                cutoff = now - timedelta(days=traffic_days)
                query = query.filter(AccountUsedTraffic.created_at < cutoff)
            deleted["account_used_traffic"] = (
                query.delete(synchronize_session=False) or 0
            )

        if monitoring_days == 0 and is_postgres:
            deleted["monitoring_result"] = _estimate_rows(db, "monitoring_result")
            db.execute(text('TRUNCATE TABLE "monitoring_result"'))
        elif monitoring_days >= 0:
            query = db.query(MonitoringResult)
            if monitoring_days > 0:
                cutoff = now - timedelta(days=monitoring_days)
                query = query.filter(MonitoringResult.created_at < cutoff)
            deleted["monitoring_result"] = (
                query.delete(synchronize_session=False) or 0
            )

        if notification_days >= 0:
            query = db.query(Notification).filter(
                Notification.status.in_(
                    [
                        NotificationStatus.sent,
                        NotificationStatus.failed,
                        NotificationStatus.canceled,
                    ]
                )
            )
            if notification_days > 0:
                cutoff = now - timedelta(days=notification_days)
                query = query.filter(Notification.created_at < cutoff)
            deleted["notification"] = query.delete(synchronize_session=False) or 0

        db.commit()

    total_deleted = sum(deleted.values())
    logger.info(
        f"Log cleanup finished: deleted {total_deleted} rows "
        f"(account_used_traffic={deleted['account_used_traffic']}, "
        f"monitoring_result={deleted['monitoring_result']}, "
        f"notification={deleted['notification']})"
    )

    if vacuum and total_deleted > 0 and engine.dialect.name == "postgresql":
        try:
            with engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as conn:
                for table in LOG_TABLES:
                    conn.execute(text(f'VACUUM ANALYZE "{table}"'))
            logger.info("VACUUM ANALYZE completed on log tables")
        except Exception as e:
            logger.warning(f"VACUUM ANALYZE skipped: {e}")

    return {
        "deleted": deleted,
        "total_deleted": total_deleted,
    }
