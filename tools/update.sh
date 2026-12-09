#!/usr/bin/env bash
# better-ride: ein Befehl für Updates (Entscheidung 2026-12-09).
#
#   holen -> Pakete -> Tests -> init-db -> Neustart -> Prüfung mit echten Daten
#
# Schlägt ein Schritt fehl, springt das Skript automatisch auf den bisherigen Stand
# zurück (Code, Pakete, Neustart) und prüft, ob der alte Stand wieder läuft.
# Jedes Update wird protokolliert (LOG_DIR, die letzten 20 bleiben).
#
# Läuft als root. Installiert als /usr/local/sbin/better-ride-update (root-eigen,
# für den Dienst nicht schreibbar), siehe docs/betrieb.md.
#
# Exit-Codes: 0 = aktualisiert oder nichts zu tun, 1 = fehlgeschlagen und zurückgesprungen,
#             2 = fehlgeschlagen und Rücksprung ebenfalls fehlgeschlagen (Ernstfall),
#             3 = nicht gestartet (läuft schon, Arbeitskopie verändert).
#
# Datenbank: Schemaänderungen sind nur additiv (CREATE ... IF NOT EXISTS, wiederholbare
# Migrationen), der alte Code läuft also auch mit dem neuen Schema weiter. Ein
# Rücksprung fasst die Datenbank deshalb nicht an.

set -uo pipefail

APP_DIR="${APP_DIR:-/opt/better-ride/app}"
SERVICE_USER="${SERVICE_USER:-better-ride}"
ENV_FILE="${ENV_FILE:-/etc/better-ride.env}"
BRANCH="${BRANCH:-main}"
SERVICES="${SERVICES:-better-ride-web better-ride-collector}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8000/healthz}"
CHECK_WAIT_SECONDS="${CHECK_WAIT_SECONDS:-150}"
LOG_DIR="${LOG_DIR:-/var/log/better-ride-update}"
LOCK_FILE="${LOCK_FILE:-/run/better-ride-update.lock}"
KEEP_LOGS="${KEEP_LOGS:-20}"
# Befehle (für Tests umlenkbar):
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
CURL="${CURL:-curl}"
UV="${UV:-uv}"
RUN_AS="${RUN_AS-sudo -u $SERVICE_USER -H}"
APP_RUN="${APP_RUN-systemd-run --uid=$SERVICE_USER --gid=$SERVICE_USER -p EnvironmentFile=$ENV_FILE --wait --pipe --quiet}"
PYTHON="${PYTHON:-$APP_DIR/.venv/bin/python}"

mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/update-$(date +%Y%m%d-%H%M%S).log"
exec > >(tee -a "$LOG") 2>&1

say() { echo "[$(date '+%F %T')] $*"; }

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    say "ABBRUCH: Es läuft bereits ein Update."
    exit 3
fi

as_user() { $RUN_AS "$@"; }
git_app() { as_user git -C "$APP_DIR" "$@"; }

health_ok() {
    local i
    for i in 1 2 3 4 5 6 7 8 9 10; do
        if $CURL -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then
            return 0
        fi
        sleep "${HEALTH_SLEEP:-3}"
    done
    return 1
}

prune_logs() {
    ls -1t "$LOG_DIR"/update-*.log 2>/dev/null | tail -n +"$((KEEP_LOGS + 1))" | xargs -r rm -f
}

say "Update better-ride: $APP_DIR, Zweig $BRANCH"

if [ -n "$(git_app status --porcelain --untracked-files=no)" ]; then
    say "ABBRUCH: Arbeitskopie hat lokale Änderungen:"
    git_app status --short --untracked-files=no
    exit 3
fi

OLD="$(git_app rev-parse HEAD)"
say "Bisheriger Stand: $OLD"

say "1/6 Holen"
if ! git_app fetch --quiet origin "$BRANCH"; then
    say "FEHLER: git fetch fehlgeschlagen, nichts geändert."
    prune_logs
    exit 1
fi
NEW="$(git_app rev-parse "origin/$BRANCH")"
if [ "$OLD" = "$NEW" ]; then
    say "Kein neuer Stand, nichts zu tun."
    prune_logs
    exit 0
fi
git_app log --oneline "$OLD..$NEW"

rollback() {
    local reason="$1"
    say "FEHLER: $reason"
    say "Rücksprung auf $OLD"
    local ok=0
    git_app reset --hard --quiet "$OLD" || ok=1
    (cd "$APP_DIR" && as_user "$UV" sync --frozen --quiet) || ok=1
    # shellcheck disable=SC2086
    $SYSTEMCTL restart $SERVICES || ok=1
    health_ok || ok=1
    if [ "$ok" -eq 0 ]; then
        say "Rücksprung erfolgreich, alter Stand läuft wieder. Protokoll: $LOG"
        prune_logs
        exit 1
    fi
    say "ERNSTFALL: Rücksprung fehlgeschlagen. Siehe docs/betrieb.md, Abschnitt Ernstfall. Protokoll: $LOG"
    prune_logs
    exit 2
}

git_app merge --ff-only --quiet "$NEW" || rollback "git merge fehlgeschlagen"

say "2/6 Pakete"
(cd "$APP_DIR" && as_user "$UV" sync --frozen --quiet) || rollback "Pakete (uv sync) fehlgeschlagen"

say "3/6 Tests"
(cd "$APP_DIR" && as_user "$UV" run --frozen pytest -q -rfE -p no:cacheprovider) || rollback "Tests fehlgeschlagen"

say "4/6 Datenbankschema (init-db)"
$APP_RUN "$PYTHON" -m better_ride init-db || rollback "init-db fehlgeschlagen"

say "5/6 Neustart: $SERVICES"
RESTART_AT="$(date +%s)"
# shellcheck disable=SC2086
$SYSTEMCTL restart $SERVICES || rollback "Neustart fehlgeschlagen"
health_ok || rollback "Web-App antwortet nicht ($HEALTH_URL)"

say "6/6 Prüfung mit echten Daten (bis ${CHECK_WAIT_SECONDS}s)"
$APP_RUN "$PYTHON" -m better_ride selfcheck --since "$RESTART_AT" --wait "$CHECK_WAIT_SECONDS" \
    || rollback "Prüfung mit echten Daten fehlgeschlagen"

say "Fertig: $OLD -> $NEW. Protokoll: $LOG"
# Root-Skripte und Zeitpläne sind Kopien außerhalb des Programmordners: bei Änderung melden.
for pair in update.sh:better-ride-update backup.sh:better-ride-backup restore-check.sh:better-ride-restore-check; do
    if ! git_app diff --quiet "$OLD" "$NEW" -- "tools/${pair%%:*}"; then
        say "HINWEIS: tools/${pair%%:*} hat sich geändert. Neu installieren mit:"
        say "  install -o root -g root -m 755 $APP_DIR/tools/${pair%%:*} /usr/local/sbin/${pair##*:}"
    fi
done
if ! git_app diff --quiet "$OLD" "$NEW" -- deploy/systemd; then
    say "HINWEIS: Zeitpläne in deploy/systemd haben sich geändert. Neu installieren mit:"
    say "  install -o root -g root -m 644 $APP_DIR/deploy/systemd/better-ride-backup.* $APP_DIR/deploy/systemd/better-ride-restore-check.* /etc/systemd/system/ && systemctl daemon-reload"
fi
prune_logs
exit 0
