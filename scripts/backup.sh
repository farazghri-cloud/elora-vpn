#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${APP_DIR}/.env"

DB_NAME="elora_db"
DB_USER="elora"

# Auto-detect DB_NAME and DB_USER from .env if present
if [[ -f "${ENV_FILE}" ]]; then
    DB_URL=$( (grep -E '^[[:space:]]*SQLALCHEMY_DATABASE_URL[[:space:]]*=' "${ENV_FILE}" || true) | tail -n 1 | cut -d'=' -f2- | tr -d '"' | tr -d "'" | tr -d '\r' | xargs || true )
    if [[ -n "${DB_URL}" && "${DB_URL}" == postgresql* ]]; then
        PARSED_DB="${DB_URL##*/}"
        PARSED_DB="${PARSED_DB%%\?*}"
        [[ -n "${PARSED_DB}" ]] && DB_NAME="${PARSED_DB}"

        CREDS="${DB_URL#*://}"
        CREDS="${CREDS%%@*}"
        PARSED_USER="${CREDS%%:*}"
        [[ -n "${PARSED_USER}" ]] && DB_USER="${PARSED_USER}"
    fi
fi

BACKUP_DIR="${APP_DIR}/backups"
OUTPUT_FILE=""
INCLUDE_LOGS=false
PLAIN_SQL=false
RESTORE_FILE=""
KEEP_COUNT=0
SHOW_STATS=false

usage() {
    cat <<EOF
Usage: sudo bash scripts/backup.sh [OPTIONS]

Lightweight PostgreSQL backup & restore utility for Elora VPN Panel.
By default, excludes bulky log tables data (account_used_traffic, monitoring_result,
notification) while keeping all table schemas and core data intact, and compresses
the dump with gzip (.sql.gz).

Options:
  -o, --output FILE    Write backup to a specific file path
  -d, --db NAME        PostgreSQL database name (default: auto-detected or elora_db)
  --plain              Save uncompressed .sql instead of .sql.gz
  --include-logs       Include log table rows (larger backup)
  --keep N             Keep only the N most recent backups in ${BACKUP_DIR}
  --restore FILE       Restore database from a .sql or .sql.gz backup file
  --stats              Show database & per-table sizes and exit
  -h, --help           Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -o|--output)
            OUTPUT_FILE="$2"
            shift 2
            ;;
        -d|--db)
            DB_NAME="$2"
            shift 2
            ;;
        --plain)
            PLAIN_SQL=true
            shift
            ;;
        --include-logs)
            INCLUDE_LOGS=true
            shift
            ;;
        --keep)
            KEEP_COUNT="$2"
            shift 2
            ;;
        --restore)
            RESTORE_FILE="$2"
            shift 2
            ;;
        --stats)
            SHOW_STATS=true
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage
            exit 1
            ;;
    esac
done

if [[ "${SHOW_STATS}" == true ]]; then
    echo "Database: ${DB_NAME}"
    sudo -u postgres psql -d "${DB_NAME}" -c "
        SELECT
            c.relname AS table_name,
            pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size,
            GREATEST(c.reltuples::bigint, 0) AS est_rows
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind = 'r' AND n.nspname = 'public'
        ORDER BY pg_total_relation_size(c.oid) DESC;
    "
    exit 0
fi

if [[ -n "${RESTORE_FILE}" ]]; then
    if [[ ! -f "${RESTORE_FILE}" ]]; then
        echo "Error: Backup file not found: ${RESTORE_FILE}" >&2
        exit 1
    fi

    echo "Restoring database '${DB_NAME}' from ${RESTORE_FILE}..."
    if [[ "${RESTORE_FILE}" == *.gz ]] || file -b "${RESTORE_FILE}" 2>/dev/null | grep -qi gzip; then
        gunzip -c "${RESTORE_FILE}" | sudo -u postgres psql -d "${DB_NAME}"
    else
        sudo -u postgres psql -d "${DB_NAME}" < "${RESTORE_FILE}"
    fi

    sudo -u postgres psql -d "${DB_NAME}" -c "
        ALTER DATABASE \"${DB_NAME}\" OWNER TO \"${DB_USER}\";
        GRANT ALL PRIVILEGES ON DATABASE \"${DB_NAME}\" TO \"${DB_USER}\";
        GRANT ALL ON SCHEMA public TO \"${DB_USER}\";
        GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO \"${DB_USER}\";
        GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO \"${DB_USER}\";
        DO \$\$ DECLARE r RECORD; BEGIN
            FOR r IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
                EXECUTE 'ALTER TABLE public.' || quote_ident(r.tablename) || ' OWNER TO ' || quote_ident('${DB_USER}');
            END LOOP;
            FOR r IN SELECT sequence_name FROM information_schema.sequences WHERE sequence_schema = 'public' LOOP
                EXECUTE 'ALTER SEQUENCE public.' || quote_ident(r.sequence_name) || ' OWNER TO ' || quote_ident('${DB_USER}');
            END LOOP;
        END \$\$;
    " >/dev/null

    echo "Restore completed successfully."
    exit 0
fi

TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
if [[ -z "${OUTPUT_FILE}" ]]; then
    mkdir -p "${BACKUP_DIR}"
    if [[ "${PLAIN_SQL}" == true ]]; then
        OUTPUT_FILE="${BACKUP_DIR}/elora_backup_${TIMESTAMP}.sql"
    else
        OUTPUT_FILE="${BACKUP_DIR}/elora_backup_${TIMESTAMP}.sql.gz"
    fi
else
    mkdir -p "$(dirname "${OUTPUT_FILE}")"
fi

DUMP_ARGS=(
    --clean
    --if-exists
    --no-owner
    --no-privileges
)

if [[ "${INCLUDE_LOGS}" == false ]]; then
    DUMP_ARGS+=(
        "--exclude-table-data=*.account_used_traffic"
        "--exclude-table-data=*.monitoring_result"
        "--exclude-table-data=*.notification"
    )
fi

echo "Creating backup of '${DB_NAME}' -> ${OUTPUT_FILE} (include_logs=${INCLUDE_LOGS}, plain=${PLAIN_SQL})..."
if [[ "${PLAIN_SQL}" == true ]]; then
    sudo -u postgres pg_dump "${DUMP_ARGS[@]}" "${DB_NAME}" > "${OUTPUT_FILE}"
else
    sudo -u postgres pg_dump "${DUMP_ARGS[@]}" "${DB_NAME}" | gzip -6 > "${OUTPUT_FILE}"
fi

FILE_SIZE="$(du -h "${OUTPUT_FILE}" | cut -f1)"
echo "Backup created successfully: ${OUTPUT_FILE} (${FILE_SIZE})"

if [[ "${KEEP_COUNT}" -gt 0 && -d "${BACKUP_DIR}" ]]; then
    (ls -1t "${BACKUP_DIR}"/elora_backup_*.sql* 2>/dev/null || true) | tail -n +"$((KEEP_COUNT + 1))" | xargs -r rm -f
fi
