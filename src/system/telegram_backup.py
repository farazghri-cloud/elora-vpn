import os
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

import requests
from sqlalchemy import text

from src import config
from src.config_setting import service as config_setting_service
from src.database import GetDB
from src.logger import logger
from src.system.backup_service import generate_backup_file, remove_file_silently

TELEGRAM_BACKUP_JOB_ID = "telegram_auto_backup_job"

KEY_ENABLED = "AUTO_BACKUP_TELEGRAM_ENABLED"
KEY_BOT_TOKEN = "AUTO_BACKUP_TELEGRAM_BOT_TOKEN"
KEY_CHAT_ID = "AUTO_BACKUP_TELEGRAM_CHAT_ID"
KEY_INTERVAL_VALUE = "AUTO_BACKUP_INTERVAL_VALUE"
KEY_INTERVAL_UNIT = "AUTO_BACKUP_INTERVAL_UNIT"
KEY_INCLUDE_LOGS = "AUTO_BACKUP_INCLUDE_LOGS"
KEY_COMPRESS = "AUTO_BACKUP_COMPRESS"
KEY_LAST_RUN_AT = "AUTO_BACKUP_LAST_RUN_AT"
KEY_LAST_STATUS = "AUTO_BACKUP_LAST_STATUS"

TELEGRAM_MAX_FILE_BYTES = int(49.5 * 1024 * 1024)


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.2f} MB"


def _get_accounts_summary() -> Optional[str]:
    try:
        with GetDB() as db:
            total = db.execute(text('SELECT COUNT(*) FROM "account"')).scalar() or 0
            active = (
                db.execute(
                    text('SELECT COUNT(*) FROM "account" WHERE enable = TRUE')
                ).scalar()
                or 0
            )
            return f"{active} فعال / {total} کل"
    except Exception:
        return None


def _get_next_run_iso() -> Optional[str]:
    try:
        from src import scheduler

        job = scheduler.get_job(TELEGRAM_BACKUP_JOB_ID)
        if job and job.next_run_time:
            return job.next_run_time.isoformat()
    except Exception:
        pass
    return None


def get_telegram_backup_settings() -> Dict:
    """Load persisted Telegram auto-backup settings from config_settings."""
    with GetDB() as db:
        enabled = config_setting_service.get_setting(db, KEY_ENABLED, bool)
        bot_token = config_setting_service.get_setting(db, KEY_BOT_TOKEN, str)
        chat_id = config_setting_service.get_setting(db, KEY_CHAT_ID, str)
        interval_value = config_setting_service.get_setting(db, KEY_INTERVAL_VALUE, int)
        interval_unit = config_setting_service.get_setting(db, KEY_INTERVAL_UNIT, str)
        include_logs = config_setting_service.get_setting(db, KEY_INCLUDE_LOGS, bool)
        compress = config_setting_service.get_setting(db, KEY_COMPRESS, bool)
        last_run_at = config_setting_service.get_setting(db, KEY_LAST_RUN_AT, str)
        last_status = config_setting_service.get_setting(db, KEY_LAST_STATUS, str)

    unit = interval_unit if interval_unit in ("minutes", "hours") else "hours"
    value = interval_value if (interval_value and interval_value >= 1) else 6

    return {
        "enabled": bool(enabled) if enabled is not None else False,
        "bot_token": (bot_token or "").strip(),
        "chat_id": (chat_id or "").strip(),
        "interval_value": int(value),
        "interval_unit": unit,
        "include_logs": bool(include_logs) if include_logs is not None else False,
        "compress": bool(compress) if compress is not None else True,
        "last_run_at": last_run_at or "",
        "last_status": last_status or "",
        "next_run_at": _get_next_run_iso(),
    }


def _parse_utc_timestamp(val: str) -> Optional[datetime]:
    if not val:
        return None
    raw = val.strip()
    try:
        if raw.endswith(" UTC"):
            dt = datetime.strptime(raw[:-4], "%Y-%m-%d %H:%M:%S")
            return dt.replace(tzinfo=timezone.utc)
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _update_last_run(status: str):
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    try:
        with GetDB() as db:
            config_setting_service.set_setting(db, KEY_LAST_RUN_AT, now_iso)
            config_setting_service.set_setting(db, KEY_LAST_STATUS, status[:500])
    except Exception as e:
        logger.warning(f"Failed to persist telegram backup last status: {e}")


def save_telegram_backup_settings(
    enabled: bool,
    bot_token: str,
    chat_id: str,
    interval_value: int,
    interval_unit: str,
    include_logs: bool = False,
    compress: bool = True,
) -> Dict:
    """Validate, persist, and immediately apply Telegram auto-backup schedule."""
    clean_token = (bot_token or "").strip()
    clean_chat_id = (chat_id or "").strip()

    if interval_unit not in ("minutes", "hours"):
        raise ValueError("واحد زمان باید minutes (دقیقه) یا hours (ساعت) باشد.")
    if not isinstance(interval_value, int) or interval_value < 1:
        raise ValueError("مقدار بازه زمانی باید عددی بزرگ‌تر از صفر باشد.")
    if interval_unit == "minutes" and interval_value > 10080:
        raise ValueError("بازه دقیقه‌ای نمی‌تواند بیشتر از ۱۰۰۸۰ دقیقه (۷ روز) باشد.")
    if interval_unit == "hours" and interval_value > 720:
        raise ValueError("بازه ساعتی نمی‌تواند بیشتر از ۷۲۰ ساعت (۳۰ روز) باشد.")

    if enabled:
        if not clean_token or ":" not in clean_token:
            raise ValueError("برای فعال‌سازی، وارد کردن توکن معتبر ربات تلگرام الزامی است.")
        if not clean_chat_id:
            raise ValueError("برای فعال‌سازی، وارد کردن شناسه چت یا کانال (Chat ID) الزامی است.")

    with GetDB() as db:
        config_setting_service.set_setting(db, KEY_ENABLED, bool(enabled))
        config_setting_service.set_setting(db, KEY_BOT_TOKEN, clean_token)
        config_setting_service.set_setting(db, KEY_CHAT_ID, clean_chat_id)
        config_setting_service.set_setting(db, KEY_INTERVAL_VALUE, int(interval_value))
        config_setting_service.set_setting(db, KEY_INTERVAL_UNIT, interval_unit)
        config_setting_service.set_setting(db, KEY_INCLUDE_LOGS, bool(include_logs))
        config_setting_service.set_setting(db, KEY_COMPRESS, bool(compress))

    sync_telegram_backup_schedule(reset_timer=True)
    return get_telegram_backup_settings()


def send_backup_to_telegram(
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
    include_logs: Optional[bool] = None,
    compress: Optional[bool] = None,
    is_manual_test: bool = False,
) -> Dict:
    """Generate a database backup and send it via Telegram Bot API."""
    saved = get_telegram_backup_settings()
    token = (bot_token if bot_token is not None else saved["bot_token"]).strip()
    target_chat_ids_raw = (
        chat_id if chat_id is not None else saved["chat_id"]
    ).strip()
    use_logs = (
        bool(include_logs) if include_logs is not None else saved["include_logs"]
    )
    use_compress = (
        bool(compress) if compress is not None else saved["compress"]
    )

    if not token or ":" not in token:
        raise ValueError("توکن ربات تلگرام معتبر نیست.")
    chat_ids = [c.strip() for c in target_chat_ids_raw.split(",") if c.strip()]
    if not chat_ids:
        raise ValueError("شناسه چت یا کانال (Chat ID) وارد نشده است.")

    backup_path = ""
    try:
        backup_path, filename = generate_backup_file(
            include_logs=use_logs,
            compress=use_compress,
        )
        size_bytes = os.path.getsize(backup_path)
        if size_bytes > TELEGRAM_MAX_FILE_BYTES:
            raise ValueError(
                f"حجم فایل بکاپ ({_format_size(size_bytes)}) از سقف ۵۰ مگابایت تلگرام بیشتر است. "
                "لطفاً فشرده‌سازی (.sql.gz) را فعال و گزینه لاگ‌ها را غیرفعال کنید."
            )

        now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")
        accounts_info = _get_accounts_summary()
        mode_text = "کامل (با لاگ)" if use_logs else "سبک (بدون لاگ)"
        trigger_text = "تست دستی" if is_manual_test else "ارسال خودکار"

        caption_lines = [
            f"💾 <b>بکاپ دیتابیس پنل الورا ({trigger_text})</b>",
            f"📁 فایل: <code>{filename}</code>",
            f"📦 حجم: <b>{_format_size(size_bytes)}</b> ({mode_text})",
        ]
        if accounts_info:
            caption_lines.append(f"👥 اکانت‌ها: <b>{accounts_info}</b>")
        caption_lines.append(f"🕒 زمان: <code>{now_str}</code>")
        caption = "\n".join(caption_lines)

        url = f"https://api.telegram.org/bot{token}/sendDocument"
        proxies = None
        if config.TELEGRAM_PROXY_URL:
            proxies = {
                "http": config.TELEGRAM_PROXY_URL,
                "https": config.TELEGRAM_PROXY_URL,
            }

        for cid in chat_ids:
            with open(backup_path, "rb") as f:
                resp = requests.post(
                    url,
                    data={
                        "chat_id": cid,
                        "caption": caption,
                        "parse_mode": "HTML",
                    },
                    files={"document": (filename, f)},
                    proxies=proxies,
                    timeout=120,
                )
            try:
                payload = resp.json()
            except Exception:
                payload = {}

            if resp.status_code != 200 or not payload.get("ok"):
                desc = payload.get("description") or f"HTTP {resp.status_code}"
                raise RuntimeError(f"خطای تلگرام برای {cid}: {desc}")

        status_msg = f"موفق ({filename} - {_format_size(size_bytes)})"
        _update_last_run(status_msg)
        logger.info(f"Telegram backup sent successfully: {filename} ({size_bytes} bytes)")

        return {
            "ok": True,
            "filename": filename,
            "size_bytes": size_bytes,
            "size_readable": _format_size(size_bytes),
            "sent_at": now_str,
            "message": f"بکاپ {filename} ({_format_size(size_bytes)}) با موفقیت به تلگرام ارسال شد.",
        }
    except Exception as e:
        _update_last_run(f"خطا: {e}")
        raise
    finally:
        remove_file_silently(backup_path)


def run_scheduled_telegram_backup():
    """Scheduled APScheduler callback."""
    settings = get_telegram_backup_settings()
    if not settings["enabled"]:
        return
    if not settings["bot_token"] or not settings["chat_id"]:
        logger.warning("Telegram auto-backup skipped: missing bot_token or chat_id")
        return

    logger.info("Running scheduled Telegram database backup...")
    try:
        send_backup_to_telegram(is_manual_test=False)
    except Exception as e:
        logger.error(f"Scheduled Telegram backup failed: {e}")


def sync_telegram_backup_schedule(reset_timer: bool = False):
    """Register, update, or remove the APScheduler job from saved DB settings."""
    from src import scheduler

    settings = get_telegram_backup_settings()

    if settings["enabled"] and settings["bot_token"] and settings["chat_id"]:
        multiplier = 60 if settings["interval_unit"] == "minutes" else 3600
        interval_seconds = max(settings["interval_value"] * multiplier, 60)
        now_utc = datetime.now(timezone.utc)

        next_run = now_utc + timedelta(seconds=interval_seconds)
        if not reset_timer:
            last_dt = _parse_utc_timestamp(settings.get("last_run_at", ""))
            if last_dt is not None:
                due_at = last_dt + timedelta(seconds=interval_seconds)
                if due_at <= now_utc:
                    next_run = now_utc + timedelta(seconds=20)
                else:
                    next_run = due_at

        scheduler.add_job(
            func=run_scheduled_telegram_backup,
            id=TELEGRAM_BACKUP_JOB_ID,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=300,
            trigger="interval",
            seconds=interval_seconds,
            next_run_time=next_run,
        )
        logger.info(
            f"Telegram auto-backup scheduled every {settings['interval_value']} {settings['interval_unit']} "
            f"(next run: {next_run.isoformat()})"
        )
    else:
        try:
            if scheduler.get_job(TELEGRAM_BACKUP_JOB_ID):
                scheduler.remove_job(TELEGRAM_BACKUP_JOB_ID)
                logger.info("Telegram auto-backup schedule disabled and removed")
        except Exception as e:
            logger.warning(f"Note while removing Telegram backup job: {e}")
