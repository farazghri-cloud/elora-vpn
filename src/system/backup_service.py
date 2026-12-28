import glob
import gzip
import json
import os
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime
from typing import List, Optional, Tuple
from urllib.parse import urlparse

from src.db_config import SQLALCHEMY_DATABASE_URL
from src.logger import logger
from src.system.maintenance import LOG_TABLES


def remove_file_silently(path: str):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception as e:
            logger.warning(f"Failed to remove temporary file {path}: {e}")


def is_gzip_file(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(2) == b"\x1f\x8b"
    except Exception:
        return False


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


def generate_backup_file(
    include_logs: bool = False,
    compress: bool = True,
) -> Tuple[str, str]:
    """
    Generate a database backup file in the system temp directory.
    Returns (file_path, filename). Caller is responsible for cleaning up file_path.
    """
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
    backup_file_path = os.path.join(tempfile.gettempdir(), backup_filename)

    exclude_flags: List[str] = []
    if not include_logs:
        for tbl in LOG_TABLES:
            exclude_flags.append(f"--exclude-table-data=*.{tbl}")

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

    if not dump_success:
        try:
            logger.info("Exporting database backup via SQLAlchemy engine fallback...")
            export_via_sqlalchemy(
                backup_file_path,
                include_logs=include_logs,
                compress=compress,
            )
            logger.info(
                f"Backup generated via SQLAlchemy engine ({os.path.getsize(backup_file_path)} bytes)"
            )
        except Exception as e:
            remove_file_silently(backup_file_path)
            raise RuntimeError(f"Backup generation failed: {e}") from e

    return backup_file_path, backup_filename
