from src.logger import logger
from src.system.telegram_backup import sync_telegram_backup_schedule

try:
    sync_telegram_backup_schedule()
except Exception as error:
    logger.warning(f"Could not initialize Telegram auto-backup schedule at startup: {error}")
