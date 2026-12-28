import gzip
import os
import shutil
import signal
import subprocess
import tempfile
import threading
from datetime import datetime
from typing import Optional
from urllib.parse import urlparse

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from src.admins.schemas import Admin
from src.db_config import SQLALCHEMY_DATABASE_URL
from src.logger import logger
from src.system.backup_service import (
    _run_pg_dump_to_file,
    export_via_sqlalchemy,
    find_pg_tool,
    generate_backup_file,
    is_gzip_file as _is_gzip_file,
    remove_file_silently as _remove_file_silently,
)
from src.system.maintenance import (
    LOG_TABLES,
    cleanup_database_logs,
    get_database_stats,
)
from src.system.telegram_backup import (
    get_telegram_backup_settings,
    save_telegram_backup_settings,
    send_backup_to_telegram,
)
from src.system.version_manager import version_manager
from src.utils.jwt import get_admin_payload

router = APIRouter()


class TelegramBackupSettingsPayload(BaseModel):
    enabled: bool = False
    bot_token: str = ""
    chat_id: str = ""
    interval_value: int = 6
    interval_unit: str = "hours"
    include_logs: bool = False
    compress: bool = True


class TelegramBackupTestPayload(BaseModel):
    bot_token: Optional[str] = None
    chat_id: Optional[str] = None
    include_logs: Optional[bool] = None
    compress: Optional[bool] = None


@router.get("/version")
async def get_version():
    """Get application version information."""
    return version_manager.get_version_info()


def verify_admin_token(request: Request, token: Optional[str] = Query(None)):
    """Allow downloading backup using query token or Authorization header."""
    raw_token = token
    if not raw_token:
        auth_header = request.headers.get("authorization")
        if auth_header:
            if auth_header.lower().startswith("bearer "):
                raw_token = auth_header[7:].strip()
            else:
                raw_token = auth_header.strip()

    if not raw_token:
        raise HTTPException(status_code=401, detail="Authentication token required")

    payload = get_admin_payload(raw_token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def import_via_sqlalchemy(input_file_path: str):
    """Reliable pure-Python database importer streaming statements to support large backups."""
    from sqlalchemy import text
    from src.database import engine

    with engine.begin() as conn:
        conn.execute(text("SET session_replication_role = 'replica';"))
        statement_buffer = []
        with open(input_file_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                stripped = line.strip()
                if not stripped or stripped.startswith("--"):
                    continue
                statement_buffer.append(line)
                if stripped.endswith(";"):
                    stmt = "".join(statement_buffer).strip()
                    statement_buffer = []
                    if stmt:
                        try:
                            conn.execute(text(stmt))
                        except Exception as e:
                            logger.warning(f"Warning during SQL statement import: {e}")
        conn.execute(text("SET session_replication_role = 'origin';"))


@router.get("/db-stats")
@router.get("/system/db-stats")
def database_stats(admin: Admin = Depends(Admin.get_current)):
    """Return database size and per-table breakdown (including log tables)."""
    try:
        return get_database_stats()
    except Exception as e:
        logger.error(f"Failed to fetch database stats: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/cleanup-logs")
@router.post("/system/cleanup-logs")
def cleanup_logs(
    traffic_days: int = Query(
        7, ge=0, description="Keep last N days of traffic history (0 = clear all)"
    ),
    monitoring_days: int = Query(
        7, ge=0, description="Keep last N days of monitoring results (0 = clear all)"
    ),
    notification_days: int = Query(
        30,
        ge=0,
        description="Keep last N days of sent/failed notifications (0 = clear all)",
    ),
    vacuum: bool = Query(True, description="Run VACUUM ANALYZE on PostgreSQL log tables"),
    admin: Admin = Depends(Admin.get_current),
):
    """Prune old rows from high-growth log tables without affecting account quotas."""
    try:
        result = cleanup_database_logs(
            traffic_days=traffic_days,
            monitoring_days=monitoring_days,
            notification_days=notification_days,
            vacuum=vacuum,
        )
        result["db_stats"] = get_database_stats()
        return result
    except Exception as e:
        logger.error(f"Manual log cleanup failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/telegram-backup")
@router.get("/system/telegram-backup")
def get_telegram_backup_config(admin: Admin = Depends(Admin.get_current)):
    """Get current Telegram auto-backup settings and schedule status."""
    try:
        return get_telegram_backup_settings()
    except Exception as e:
        logger.error(f"Failed to load Telegram backup settings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/telegram-backup")
@router.post("/system/telegram-backup")
def update_telegram_backup_config(
    body: TelegramBackupSettingsPayload,
    admin: Admin = Depends(Admin.get_current),
):
    """Save Telegram auto-backup settings and update schedule immediately."""
    try:
        return save_telegram_backup_settings(
            enabled=body.enabled,
            bot_token=body.bot_token,
            chat_id=body.chat_id,
            interval_value=body.interval_value,
            interval_unit=body.interval_unit,
            include_logs=body.include_logs,
            compress=body.compress,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Failed to save Telegram backup settings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/telegram-backup/test")
@router.post("/system/telegram-backup/test")
def test_telegram_backup(
    body: Optional[TelegramBackupTestPayload] = None,
    admin: Admin = Depends(Admin.get_current),
):
    """Generate a live backup and send it immediately to Telegram to verify settings."""
    try:
        return send_backup_to_telegram(
            bot_token=body.bot_token if body else None,
            chat_id=body.chat_id if body else None,
            include_logs=body.include_logs if body else None,
            compress=body.compress if body else None,
            is_manual_test=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Manual Telegram backup test failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/backup")
@router.get("/system/backup")
def download_backup(
    background_tasks: BackgroundTasks,
    include_logs: bool = Query(
        False,
        description="Include bulky log tables data (account_used_traffic, monitoring_result, notification)",
    ),
    compress: bool = Query(
        False,
        description="Return gzip-compressed .sql.gz backup (80-90% smaller)",
    ),
    payload: dict = Depends(verify_admin_token),
):
    """Generate a clean lightweight PostgreSQL backup (.sql or .sql.gz) and send it as a download."""
    logger.info(
        f"Admin initiated database backup (include_logs={include_logs}, compress={compress})"
    )

    try:
        backup_file_path, backup_filename = generate_backup_file(
            include_logs=include_logs,
            compress=compress,
        )
    except Exception as e:
        logger.error(f"Backup generation failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    background_tasks.add_task(_remove_file_silently, backup_file_path)

    return FileResponse(
        path=backup_file_path,
        filename=backup_filename,
        media_type="application/gzip" if compress else "application/sql",
    )


@router.post("/restore")
@router.post("/system/restore")
async def restore_backup(
    file: UploadFile = File(...),
    admin: Admin = Depends(Admin.get_current),
):
    """Restore database from an uploaded .sql or .sql.gz backup file."""
    lower_name = (file.filename or "").lower()
    if not lower_name or not (
        lower_name.endswith(".sql") or lower_name.endswith(".gz")
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid file format. Please upload a .sql or .sql.gz file",
        )

    logger.info(f"Admin restoring database from file: {file.filename}")

    parsed = urlparse(SQLALCHEMY_DATABASE_URL)
    db_name = parsed.path.lstrip("/")
    db_user = parsed.username or "elora"
    db_host = parsed.hostname or "localhost"
    db_port = str(parsed.port or 5432)
    db_pass = parsed.password or ""

    env = os.environ.copy()
    if db_pass:
        env["PGPASSWORD"] = db_pass

    temp_dir = tempfile.gettempdir()
    stamp = datetime.utcnow().timestamp()
    uploaded_file_path = os.path.join(temp_dir, f"restore_upload_{stamp}.bin")
    sql_file_path = os.path.join(temp_dir, f"restore_{stamp}.sql")
    temp_files = [uploaded_file_path, sql_file_path]
    scheduler_paused = False

    try:
        with open(uploaded_file_path, "wb") as f:
            shutil.copyfileobj(file.file, f, length=1024 * 1024)

        if os.path.getsize(uploaded_file_path) < 10:
            raise HTTPException(status_code=400, detail="Uploaded file is empty")

        if _is_gzip_file(uploaded_file_path):
            try:
                with gzip.open(uploaded_file_path, "rb") as gz_in, open(
                    sql_file_path, "wb"
                ) as sql_out:
                    shutil.copyfileobj(gz_in, sql_out, length=1024 * 1024)
            except (gzip.BadGzipFile, OSError) as e:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid or corrupted gzip backup file: {e}",
                )
        else:
            sql_file_path = uploaded_file_path

        if os.path.getsize(sql_file_path) < 10:
            raise HTTPException(
                status_code=400, detail="Decompressed backup file is empty"
            )

        restore_success = False
        psql_bin = find_pg_tool("psql")
        sudo_bin = shutil.which("sudo")

        # Pause background jobs & close idle DB connections to avoid lock waits during DROP/CREATE TABLE
        try:
            from src import scheduler
            from src.database import engine

            if scheduler.running:
                scheduler.pause()
                scheduler_paused = True
            engine.dispose()
        except Exception as e:
            logger.warning(f"Pre-restore scheduler/pool pause note: {e}")

        if psql_bin and sudo_bin and db_host in ("localhost", "127.0.0.1", ""):
            try:
                safe_db_name = db_name.replace("'", "''")
                subprocess.run(
                    [
                        sudo_bin,
                        "-n",
                        "-u",
                        "postgres",
                        psql_bin,
                        "-d",
                        "postgres",
                        "-c",
                        (
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            f"WHERE datname = '{safe_db_name}' AND pid <> pg_backend_pid();"
                        ),
                    ],
                    capture_output=True,
                    timeout=15,
                )
            except Exception as e:
                logger.warning(f"Pre-restore connection termination note: {e}")

        # 1. Pipe directly into psql as postgres superuser
        if psql_bin and sudo_bin and db_host in ("localhost", "127.0.0.1", ""):
            try:
                with open(sql_file_path, "rb") as sql_in:
                    proc_pg = subprocess.run(
                        [sudo_bin, "-n", "-u", "postgres", psql_bin, "-d", db_name],
                        stdin=sql_in,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=300,
                    )
                if proc_pg.returncode == 0:
                    restore_success = True
                    logger.info(
                        "Database restored successfully via postgres superuser psql stdin"
                    )
                else:
                    logger.warning(
                        f"Superuser psql exited with code {proc_pg.returncode}: "
                        f"{proc_pg.stderr.decode('utf-8', errors='replace')[:500]}"
                    )
            except Exception as e:
                logger.warning(f"Superuser psql stdin execution note: {e}")

        # 2. Direct psql connection using application credentials
        if not restore_success and psql_bin:
            try:
                with open(sql_file_path, "rb") as sql_in:
                    proc_user = subprocess.run(
                        [
                            psql_bin,
                            "-h",
                            db_host,
                            "-p",
                            db_port,
                            "-U",
                            db_user,
                            "-d",
                            db_name,
                        ],
                        env=env,
                        stdin=sql_in,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=300,
                    )
                if proc_user.returncode == 0:
                    restore_success = True
                    logger.info("Database restored successfully via direct psql stdin")
                else:
                    logger.warning(
                        f"Direct psql exited with code {proc_user.returncode}: "
                        f"{proc_user.stderr.decode('utf-8', errors='replace')[:500]}"
                    )
            except Exception as e:
                logger.warning(f"Direct psql execution note: {e}")

        # 3. Fallback to pure-Python SQLAlchemy importer
        if not restore_success:
            logger.info("Restoring database via SQLAlchemy engine fallback...")
            import_via_sqlalchemy(sql_file_path)
            restore_success = True
            logger.info("Database restored successfully via SQLAlchemy engine")

        # Ensure permissions and ownership for the application user
        if psql_bin and sudo_bin and db_host in ("localhost", "127.0.0.1", ""):
            try:
                safe_db_user = db_user.replace("'", "''")
                subprocess.run(
                    [
                        sudo_bin,
                        "-n",
                        "-u",
                        "postgres",
                        psql_bin,
                        "-d",
                        db_name,
                        "-c",
                        (
                            f'ALTER DATABASE "{db_name}" OWNER TO "{db_user}"; '
                            f'GRANT ALL PRIVILEGES ON DATABASE "{db_name}" TO "{db_user}"; '
                            f'GRANT ALL ON SCHEMA public TO "{db_user}"; '
                            f'GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO "{db_user}"; '
                            f'GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO "{db_user}"; '
                            "DO $$ DECLARE r RECORD; BEGIN "
                            "FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP "
                            f"EXECUTE 'ALTER TABLE public.' || quote_ident(r.tablename) || ' OWNER TO ' || quote_ident('{safe_db_user}'); "
                            "END LOOP; "
                            "FOR r IN SELECT sequence_name FROM information_schema.sequences WHERE sequence_schema = 'public' LOOP "
                            f"EXECUTE 'ALTER SEQUENCE public.' || quote_ident(r.sequence_name) || ' OWNER TO ' || quote_ident('{safe_db_user}'); "
                            "END LOOP; END $$;"
                        ),
                    ],
                    capture_output=True,
                    timeout=30,
                )
                if db_pass:
                    escaped_pass = db_pass.replace("'", "''")
                    subprocess.run(
                        [
                            sudo_bin,
                            "-n",
                            "-u",
                            "postgres",
                            psql_bin,
                            "-c",
                            f"ALTER USER \"{db_user}\" WITH PASSWORD '{escaped_pass}';",
                        ],
                        capture_output=True,
                        timeout=30,
                    )
            except Exception as e:
                logger.warning(f"Post-restore user permission grant note: {e}")

        logger.info("Database restore process finished successfully")

        def delayed_restart():
            import time

            time.sleep(2.5)
            try:
                os.kill(os.getpid(), signal.SIGTERM)
            except Exception:
                pass

        threading.Thread(target=delayed_restart, daemon=True).start()

        return JSONResponse(
            content={
                "message": "Database restored successfully. Server is restarting..."
            }
        )
    except HTTPException:
        if scheduler_paused:
            try:
                from src import scheduler

                scheduler.resume()
            except Exception:
                pass
        raise
    except Exception as e:
        if scheduler_paused:
            try:
                from src import scheduler

                scheduler.resume()
            except Exception:
                pass
        logger.error(f"Restore exception: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        for path in temp_files:
            _remove_file_silently(path)
