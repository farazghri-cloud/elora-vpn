from src import config, scheduler
from src.logger import logger
from src.system.maintenance import cleanup_database_logs


def run_log_cleanup_job():
    logger.info("Start scheduled database log cleanup job")
    try:
        cleanup_database_logs(
            traffic_days=config.TRAFFIC_LOG_RETENTION_DAYS,
            monitoring_days=config.MONITORING_LOG_RETENTION_DAYS,
            notification_days=config.NOTIFICATION_LOG_RETENTION_DAYS,
            vacuum=True,
        )
    except Exception as error:
        logger.error(f"Scheduled database log cleanup failed: {error}")


if config.ENABLE_LOG_CLEANUP_JOB:
    scheduler.add_job(
        func=run_log_cleanup_job,
        max_instances=1,
        trigger="interval",
        seconds=config.LOG_CLEANUP_INTERVAL,
    )
else:
    logger.warn("Database log cleanup JOB is disabled!")
