import glob
import gzip
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
from datetime import datetime
from typing import List, Optional, Tuple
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

from src.admins.schemas import Admin
from src.db_config import SQLALCHEMY_DATABASE_URL
from src.logger import logger
from src.system.maintenance import (
    LOG_TABLES,
    cleanup_database_logs,
    get_database_stats,
)
from src.system.version_manager import version_manager
from src.utils.jwt import get_admin_payload

router = APIRouter()


def _remove_file_silently(path: str):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception as e:
            logger.warning(f"Failed to remove temporary file {path}: {e}")


def _is_gzip_file(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(2) == b"\x1f\x8b"
    except Exception:
        return False


def _run_pg_dump_to_file(
    cmd: List[str],
    env: dict,
    output_file_path: str,
    compress: bool,
    timeout: int = 300,
) -> Tuple[bool, str]:
    """Stream pg_dump stdout directly to disk (optionally gzip-compressed)."""
    stderr_chunks: List[bytes] = []
    bytes_written = 0

    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    def _drain_stderr():
        if proc.stderr:
            while True:
                chunk = proc.stderr.read(65536)
                if not chunk:
                    break
                stderr_chunks.append(chunk)

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    try:
        opener = (
            (lambda p: gzip.open(p, "wb", compresslevel=6))
            if compress
            else (lambda p: open(p, "wb"))
        )
        with opener(output_file_path) as out:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                bytes_written += len(chunk)

        proc.wait(timeout=timeout)
        stderr_thread.join(timeout=5)
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()

        if proc.returncode == 0 and bytes_written > 0:
            return True, stderr_text
        return False, stderr_text or f"pg_dump exited with code {proc.returncode}"
    except Exception as e:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        return False, str(e)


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


def find_pg_tool(name: str) -> Optional[str]:
    """Locate PostgreSQL utility (pg_dump, psql) anywhere on the system."""
    p = shutil.which(name)
    if p:
        return p
    for candidate in [
        f"/usr/bin/{name}",
        f"/usr/local/bin/{name}",
        f"/bin/{name}",
        f"/opt/elora-vpn/venv/bin/{name}",
    ]:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    matches = glob.glob(f"/usr/lib/postgresql/*/bin/{name}")
    if matches:
        return sorted(matches)[-1]
    return None


def _format_sql_value(item) -> str:
    if item is None:
        return "NULL"
    if isinstance(item, bool):
        return "TRUE" if item else "FALSE"
    if isinstance(item, (int, float)):
        return str(item)
    if isinstance(item, (dict, list)):
        escaped = json.dumps(item).replace("'", "''")
        return f"'{escaped}'"
    if hasattr(item, "isoformat"):
        return f"'{item.isoformat()}'"
    escaped = str(item).replace("'", "''")
    return f"'{escaped}'"


def export_via_sqlalchemy(
    output_file_path: str,
    include_logs: bool = False,
    compress: bool = False,
):
    """Reliable pure-Python database exporter streaming rows in batches."""
    from sqlalchemy import inspect, text
    from src.database import engine

    inspector = inspect(engine)
    table_names = inspector.get_table_names()
    excluded = set() if include_logs else set(LOG_TABLES)

    opener = (
        (lambda p: gzip.open(p, "wt", encoding="utf-8", compresslevel=6))
        if compress
        else (lambda p: open(p, "w", encoding="utf-8"))
    )

    with opener(output_file_path) as out:
        out.write("-- BESTPRIME V2RAY Database Backup\n")
        out.write(f"-- Generated: {datetime.utcnow().isoformat()} UTC\n")
        if excluded:
            out.write(f"-- Excluded log tables data: {', '.join(sorted(excluded))}\n")
        out.write("\nSET session_replication_role = 'replica';\n\n")

        with engine.connect() as conn:
            for table in table_names:
                cols = [col["name"] for col in inspector.get_columns(table)]
                if not cols:
                    continue
                quoted_cols = ", ".join([f'"{c}"' for c in cols])
                out.write(f'TRUNCATE TABLE "{table}" CASCADE;\n')

                if table in excluded:
                    out.write(f'-- Skipped log data for "{table}"\n\n')
                    continue

                result = conn.execute(text(f'SELECT {quoted_cols} FROM "{table}"'))
                while True:
                    batch = result.fetchmany(500)
                    if not batch:
                        break
                    val_rows = [
                        f"  ({', '.join(_format_sql_value(item) for item in row)})"
                        for row in batch
                    ]
                    out.write(
                        f'INSERT INTO "{table}" ({quoted_cols}) VALUES\n'
                        + ",\n".join(val_rows)
                        + ";\n"
                    )
                out.write("\n")

            # Sequence reset for serial/auto-increment columns
            for table in table_names:
                pk_constraint = inspector.get_pk_constraint(table)
                pks = pk_constraint.get("constrained_columns", [])
                if pks and len(pks) == 1:
                    pk = pks[0]
                    out.write("DO $$ BEGIN\n")
                    seq_cmd = (
                        "  PERFORM setval(pg_get_serial_sequence('\"{}\"', '{}'), "
                        "COALESCE((SELECT MAX(\"{}\") FROM \"{}\"), 1), true);\n"
                    ).format(table, pk, pk, table)
                    out.write(seq_cmd)
                    out.write("EXCEPTION WHEN OTHERS THEN NULL;\nEND $$;\n\n")

            out.write("SET session_replication_role = 'origin';\n")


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
    traffic_days: int = Query(7, ge=0, description="Keep last N days of traffic history (0 = clear all)"),
    monitoring_days: int = Query(7, ge=0, description="Keep last N days of monitoring results (0 = clear all)"),
    notification_days: int = Query(30, ge=0, description="Keep last N days of sent/failed notifications (0 = clear all)"),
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

    parsed = urlparse(SQLALCHEMY_DATABASE_URL)
    db_name = parsed.path.lstrip("/")
    db_user = parsed.username or "elora"
    db_host = parsed.hostname or "localhost"
    db_port = str(parsed.port or 5432)
    db_pass = parsed.password or ""

    env = os.environ.copy()
    if db_pass:
        env["PGPASSWORD"] = db_pass

    timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    ext = "sql.gz" if compress else "sql"
    backup_filename = f"elora_backup_{timestamp}.{ext}"
    temp_dir = tempfile.gettempdir()
    backup_file_path = os.path.join(temp_dir, backup_filename)

    exclude_flags: List[str] = []
    if not include_logs:
        for tbl in LOG_TABLES:
            exclude_flags.append(f"--exclude-table-data=*.{tbl}")

    # 1. Try pg_dump first if available
    pg_dump_bin = find_pg_tool("pg_dump")
    dump_success = False

    if pg_dump_bin:
        base_flags = [
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-privileges",
            *exclude_flags,
        ]
        direct_cmd = [
            pg_dump_bin,
            "-h",
            db_host,
            "-p",
            db_port,
            "-U",
            db_user,
            *base_flags,
            db_name,
        ]
        ok, err = _run_pg_dump_to_file(
            direct_cmd, env=env, output_file_path=backup_file_path, compress=compress
        )
        if ok:
            dump_success = True
            logger.info(
                f"Backup generated via pg_dump ({os.path.getsize(backup_file_path)} bytes)"
            )
        else:
            logger.warning(f"Direct pg_dump failed: {err}")
            # 1b. Try local postgres superuser if running on the DB server
            sudo_bin = shutil.which("sudo")
            if sudo_bin and db_host in ("localhost", "127.0.0.1", ""):
                sudo_cmd = [
                    sudo_bin,
                    "-n",
                    "-u",
                    "postgres",
                    pg_dump_bin,
                    *base_flags,
                    db_name,
                ]
                ok2, err2 = _run_pg_dump_to_file(
                    sudo_cmd,
                    env=os.environ.copy(),
                    output_file_path=backup_file_path,
                    compress=compress,
                )
                if ok2:
                    dump_success = True
                    logger.info(
                        f"Backup generated via postgres superuser pg_dump ({os.path.getsize(backup_file_path)} bytes)"
                    )
                else:
                    logger.warning(f"Superuser pg_dump failed: {err2}")

    # 2. Seamless fallback to pure-Python SQLAlchemy export
    if not dump_success:
        try:
            logger.info("Exporting database backup via SQLAlchemy engine fallback...")
            export_via_sqlalchemy(
                backup_file_path,
                include_logs=include_logs,
                compress=compress,
            )
            dump_success = True
            logger.info(
                f"Backup generated via SQLAlchemy engine ({os.path.getsize(backup_file_path)} bytes)"
            )
        except Exception as e:
            logger.error(f"SQLAlchemy export failed: {e}")
            _remove_file_silently(backup_file_path)
            raise HTTPException(status_code=500, detail=f"Backup generation failed: {str(e)}")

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

    try:
        with open(uploaded_file_path, "wb") as f:
            shutil.copyfileobj(file.file, f, length=1024 * 1024)

        if os.path.getsize(uploaded_file_path) < 10:
            raise HTTPException(status_code=400, detail="Uploaded file is empty")

        # Transparently decompress gzip-compressed backups (.sql.gz or gzipped .sql)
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
            raise HTTPException(status_code=400, detail="Decompressed backup file is empty")

        restore_success = False
        psql_bin = find_pg_tool("psql")
        sudo_bin = shutil.which("sudo")
        scheduler_paused = False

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

        # Ensure permissions and schema rights for the application user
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

        # Automatically schedule reload 2.5 seconds after returning HTTP response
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
        if "scheduler_paused" in locals() and scheduler_paused:
            try:
                from src import scheduler

                scheduler.resume()
            except Exception:
                pass
        raise
    except Exception as e:
        if "scheduler_paused" in locals() and scheduler_paused:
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
