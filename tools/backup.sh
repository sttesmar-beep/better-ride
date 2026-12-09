#!/usr/bin/env bash
# better-ride: tägliche Sicherung der Datenbank mit Kopie an einem zweiten Ort.
#
#   pg_dump (Custom-Format) -> lesbar prüfen -> Prüfsumme -> alte Stände aufräumen
#   -> Kopie per rsync/SSH auf einen anderen Rechner -> Statusdatei
#
# Läuft als root (systemd-Timer better-ride-backup.timer). Installiert als
# /usr/local/sbin/better-ride-backup (root-eigen), siehe docs/betrieb.md.
#
# Zweiter Ort: BACKUP_REMOTE in /etc/better-ride.env, z. B. sicherung@nas.example:better-ride
# (rsync-Ziel), Zugang mit eigenem Schlüssel BACKUP_SSH_KEY (Standard
# /root/.ssh/better-ride-backup). Aus der Geheimnis-Datei werden nur BACKUP_*-Zeilen
# gelesen, die Datei wird nie ausgeführt.
#
# Exit-Codes: 0 = Sicherung erstellt und an den zweiten Ort kopiert,
#             1 = Sicherung fehlgeschlagen (KEIN neuer Stand),
#             2 = Sicherung lokal erstellt, aber zweiter Ort fehlgeschlagen oder nicht eingerichtet,
#             3 = nicht gestartet (läuft schon).

set -uo pipefail

ENV_FILE="${ENV_FILE:-/etc/better-ride.env}"
DB_NAME="${DB_NAME:-better_ride}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/better-ride}"
KEEP="${KEEP:-14}"
LOG_DIR="${LOG_DIR:-/var/log/better-ride-backup}"
KEEP_LOGS="${KEEP_LOGS:-30}"
LOCK_FILE="${LOCK_FILE:-/run/better-ride-backup.lock}"
STATUS_FILE="${STATUS_FILE:-$BACKUP_DIR/STATUS}"
# Befehle (für Tests umlenkbar):
PG_AS="${PG_AS-sudo -u postgres}"
PG_DUMP="${PG_DUMP:-pg_dump}"
PG_RESTORE="${PG_RESTORE:-pg_restore}"
RSYNC="${RSYNC:-rsync}"
SSH="${SSH:-ssh}"

# Nur einzelne Einstellungen lesen, die Geheimnis-Datei nie ausführen.
read_setting() {
    local value
    value="$(grep -E "^$1=" "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2-)"
    value="${value%\"}"
    value="${value#\"}"
    printf '%s' "$value"
}
BACKUP_REMOTE="${BACKUP_REMOTE-$(read_setting BACKUP_REMOTE)}"
BACKUP_SSH_KEY="${BACKUP_SSH_KEY-$(read_setting BACKUP_SSH_KEY)}"
BACKUP_SSH_KEY="${BACKUP_SSH_KEY:-/root/.ssh/better-ride-backup}"

umask 077
mkdir -p "$LOG_DIR" "$BACKUP_DIR"
STAMP="${STAMP:-$(date +%Y%m%d-%H%M%S)}"
LOG="$LOG_DIR/backup-$STAMP.log"
exec > >(tee -a "$LOG") 2>&1

say() { echo "[$(date '+%F %T')] $*"; }

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    say "ABBRUCH: Es läuft bereits eine Sicherung."
    exit 3
fi

status() { printf '%s %s %s\n' "$1" "$(date -Is)" "$2" > "$STATUS_FILE"; }

prune_logs() {
    # shellcheck disable=SC2012  # file names are our own, without spaces
    ls -1t "$LOG_DIR"/backup-*.log 2>/dev/null | tail -n +"$((KEEP_LOGS + 1))" | xargs -r rm -f --
}

fail() {
    say "FEHLGESCHLAGEN: $1"
    status fehler "$1"
    rm -f "$TMP"
    prune_logs
    exit 1
}

say "Sicherung der Datenbank $DB_NAME nach $BACKUP_DIR"
NAME="better_ride-$STAMP.dump"
FILE="$BACKUP_DIR/$NAME"
TMP="$BACKUP_DIR/.tmp-$NAME"

# Die Datei schreibt root (Umleitung), postgres braucht keine Rechte am Sicherungsordner.
# shellcheck disable=SC2086  # PG_AS is a command prefix and may be empty
$PG_AS $PG_DUMP --format=custom --dbname="$DB_NAME" > "$TMP" || fail "pg_dump fehlgeschlagen"
[ -s "$TMP" ] || fail "Sicherungsdatei ist leer"

# Lesbar und vollständig? Das Inhaltsverzeichnis muss die Tagesdaten enthalten.
CONTENTS="$($PG_RESTORE --list "$TMP" 2>&1)" || fail "Sicherungsdatei nicht lesbar: ${CONTENTS:0:200}"
for table in fetch_run kpi_snapshot trip_day; do
    grep -qE "TABLE DATA [^ ]+ $table " <<<"$CONTENTS" || fail "Tabelle $table fehlt in der Sicherung"
done

mv "$TMP" "$FILE" || fail "Umbenennen fehlgeschlagen"
(cd "$BACKUP_DIR" && sha256sum "$NAME" > "$NAME.sha256") || fail "Prüfsumme fehlgeschlagen"
SIZE="$(du -h "$FILE" | cut -f1)"
say "Erstellt: $NAME ($SIZE)"

# Alte Stände aufräumen (die neuesten KEEP bleiben).
# shellcheck disable=SC2012
ls -1t "$BACKUP_DIR"/better_ride-*.dump | tail -n +"$((KEEP + 1))" | while read -r old; do
    rm -f -- "$old" "$old.sha256"
    say "Alter Stand entfernt: $(basename "$old")"
done

# Zweiter Ort. Ohne --delete: ein leerer oder beschädigter Ordner hier löscht dort nichts.
if [ -z "$BACKUP_REMOTE" ]; then
    say "WARNUNG: Zweiter Ort nicht eingerichtet (BACKUP_REMOTE in $ENV_FILE). Sicherung liegt nur lokal."
    status unvollstaendig "$NAME nur lokal, BACKUP_REMOTE fehlt"
    prune_logs
    exit 2
fi
if ! $RSYNC --archive --partial \
    -e "$SSH -i $BACKUP_SSH_KEY -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=20" \
    "$FILE" "$FILE.sha256" "$BACKUP_REMOTE/"; then
    say "WARNUNG: Kopie an den zweiten Ort fehlgeschlagen. Sicherung liegt nur lokal."
    status unvollstaendig "$NAME nur lokal, Kopie fehlgeschlagen"
    prune_logs
    exit 2
fi

say "Kopiert an den zweiten Ort."
status ok "$NAME $SIZE"
prune_logs
say "ERGEBNIS: Sicherung erfolgreich."
exit 0
