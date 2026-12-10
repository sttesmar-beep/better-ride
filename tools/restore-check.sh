#!/usr/bin/env bash
# better-ride: Probe-Wiederherstellung einer Sicherung (monatlich, Timer
# better-ride-restore-check.timer, oder von Hand).
#
#   neueste Sicherung (oder die angegebene Datei) -> Prüfsumme -> in eine eigene
#   Prüf-Datenbank einspielen -> Tabellen und Zeilen zählen -> Prüf-Datenbank löschen
#
# Die laufende Datenbank wird nie angefasst. Installiert als
# /usr/local/sbin/better-ride-restore-check (root-eigen), siehe docs/betrieb.md.
#
# Exit-Codes: 0 = Sicherung lässt sich vollständig wiederherstellen, 1 = nicht.

set -uo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/better-ride}"
CHECK_DB="${CHECK_DB:-better_ride_restore_check}"
PG_AS="${PG_AS-sudo -u postgres}"
PG_RESTORE="${PG_RESTORE:-pg_restore}"
PSQL="${PSQL:-psql}"
CREATEDB="${CREATEDB:-createdb}"
DROPDB="${DROPDB:-dropdb}"

say() { echo "[$(date '+%F %T')] $*"; }
fail() { say "FEHLGESCHLAGEN: $1"; exit 1; }

case "$CHECK_DB" in
    *restore_check*) ;;
    *) fail "Prüf-Datenbank muss 'restore_check' im Namen tragen (Schutz der echten Datenbank)" ;;
esac

if [ $# -ge 1 ]; then
    FILE="$1"
else
    # shellcheck disable=SC2012  # file names are our own, without spaces
    FILE="$(ls -1t "$BACKUP_DIR"/better_ride-*.dump 2>/dev/null | head -1)"
fi
[ -n "$FILE" ] && [ -s "$FILE" ] || fail "keine Sicherung gefunden in $BACKUP_DIR"
say "Prüfe $FILE"

if [ -f "$FILE.sha256" ]; then
    (cd "$(dirname "$FILE")" && sha256sum --check --quiet "$(basename "$FILE").sha256") \
        || fail "Prüfsumme stimmt nicht"
    say "Prüfsumme stimmt."
else
    say "WARNUNG: keine Prüfsummen-Datei, nur Einspielen wird geprüft."
fi

# shellcheck disable=SC2086  # PG_AS is a command prefix and may be empty
cleanup() { $PG_AS $DROPDB --if-exists "$CHECK_DB" >/dev/null 2>&1; }
trap cleanup EXIT
cleanup
# shellcheck disable=SC2086
$PG_AS $CREATEDB "$CHECK_DB" || fail "Prüf-Datenbank anlegen fehlgeschlagen"
# Eingabe über root (Umleitung): postgres braucht keine Rechte am Sicherungsordner.
# shellcheck disable=SC2086
$PG_AS $PG_RESTORE --no-owner --exit-on-error --dbname="$CHECK_DB" < "$FILE" \
    || fail "Einspielen fehlgeschlagen"

query() {
    # shellcheck disable=SC2086
    $PG_AS $PSQL --no-psqlrc --quiet --tuples-only --no-align --dbname="$CHECK_DB" --command="$1"
}
for table in fetch_run kpi_snapshot trip_day blacklist_rule itcs_source; do
    count="$(query "SELECT count(*) FROM $table" 2>/dev/null)" || fail "Tabelle $table fehlt"
    say "  $table: $count Zeilen"
done
[ "$(query "SELECT count(*) FROM fetch_run")" -gt 0 ] || fail "keine Abrufe in der Sicherung"
say "  neuester Abruf: $(query "SELECT max(observed_at) FROM fetch_run")"
say "  Betriebstage im Tagesgedächtnis: $(query "SELECT count(DISTINCT service_day) FROM trip_day")"
say "ERGEBNIS: Sicherung lässt sich vollständig wiederherstellen."
exit 0
