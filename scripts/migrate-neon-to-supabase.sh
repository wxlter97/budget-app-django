#!/usr/bin/env bash
# Migra una base PostgreSQL entre proveedores sin imprimir credenciales.
#
# Uso:
#   bash scripts/migrate-neon-to-supabase.sh
#
# La URL de origen es la de Neon. La URL de destino debe ser la conexión
# directa o el pooler de sesión de Supabase. No usar el pooler de transacciones
# (puerto 6543) para restaurar.
set -euo pipefail

if ! command -v pg_dump >/dev/null 2>&1 ||
  ! command -v pg_restore >/dev/null 2>&1 ||
  ! command -v psql >/dev/null 2>&1; then
  echo "ERROR: se necesitan pg_dump, pg_restore y psql (cliente PostgreSQL)." >&2
  exit 1
fi

pg_bin_dir="$(dirname "$(command -v pg_dump)")"
pg_dump_major="$(pg_dump --version | sed -E 's/.* ([0-9]+)(\.[0-9]+)?.*/\1/')"
if [[ "$pg_dump_major" -lt 18 ]]; then
  if command -v brew >/dev/null 2>&1; then
    pg18_prefix="$(brew --prefix postgresql@18 2>/dev/null || true)"
    if [[ -x "$pg18_prefix/bin/pg_dump" ]]; then
      pg_bin_dir="$pg18_prefix/bin"
      pg_dump_major="$("$pg_bin_dir/pg_dump" --version | sed -E 's/.* ([0-9]+)(\.[0-9]+)?.*/\1/')"
    fi
  fi
fi

if [[ "$pg_dump_major" -lt 18 ]]; then
  echo "ERROR: Neon usa PostgreSQL 18; este cliente es PostgreSQL ${pg_dump_major}." >&2
  echo "Instala el cliente compatible con: brew install postgresql@18" >&2
  echo "El script usará automáticamente /opt/homebrew/opt/postgresql@18/bin cuando exista." >&2
  exit 1
fi

PG_DUMP="$pg_bin_dir/pg_dump"
PG_RESTORE="$pg_bin_dir/pg_restore"
PSQL="$pg_bin_dir/psql"

read -r -s -p "URL de Neon (origen): " SOURCE_DATABASE_URL
printf '\n'
read -r -s -p "URL de Supabase (directa o pooler de sesión, puerto 5432): " TARGET_DATABASE_URL
printf '\n'

if [[ -z "$SOURCE_DATABASE_URL" || -z "$TARGET_DATABASE_URL" ]]; then
  echo "ERROR: ambas URLs son obligatorias." >&2
  exit 1
fi

dump_dir="$(mktemp -d "${TMPDIR:-/tmp}/budget-migration.XXXXXX")"
dump_file="$dump_dir/budget.dump"
cleanup() {
  rm -rf "$dump_dir"
}
trap cleanup EXIT

echo "Creando dump de Neon..."
"$PG_DUMP" \
  --format=custom \
  --no-owner \
  --no-privileges \
  --file="$dump_file" \
  "$SOURCE_DATABASE_URL"

echo "Restaurando en Supabase..."
"$PG_RESTORE" \
  --no-owner \
  --no-privileges \
  --exit-on-error \
  --dbname="$TARGET_DATABASE_URL" \
  "$dump_file"

echo "Validando tablas y filas..."
"$PSQL" --no-password "$TARGET_DATABASE_URL" <<'SQL'
\set ON_ERROR_STOP on
SELECT format('tablas=%s', count(*))
FROM pg_catalog.pg_tables
WHERE schemaname = 'public';

SELECT format('usuarios=%s', count(*)) FROM users_user;
SELECT format('workspaces=%s', count(*)) FROM workspaces_workspace;
SELECT format('transacciones=%s', count(*)) FROM transactions_transaction;
SQL

echo "Migración de datos terminada. Neon no fue modificado."
