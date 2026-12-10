# Betrieb

Alle Befehle als root auf dem Server, kopierbar, in Reihenfolge.

## Übersicht
| Was | Wo |
|---|---|
| Programmordner | `/opt/better-ride/app` (git-Arbeitskopie, gehört `better-ride`) |
| Dienste / Benutzer | `better-ride-web` (Web-App, Port 8000), `better-ride-collector` (Abrufe); Benutzer `better-ride` |
| Datenbank | Postgres 16, lokal, Datenbank `better_ride` |
| Geheimnisse | `/etc/better-ride.env` (chmod 600, root) |
| Update-Befehl | `/usr/local/sbin/better-ride-update` (Kopie von `tools/update.sh`, gehört root) |
| Protokolle | Update: `/var/log/better-ride-update/` (die letzten 20) · Dienste: `journalctl -u better-ride-web -u better-ride-collector` |
| Sicherungen | `/var/backups/better-ride/` (die neuesten 14, Status in `STATUS`), Kopie per SSH an `BACKUP_REMOTE`; Befehle `better-ride-backup`, `better-ride-restore-check`; Protokolle `/var/log/better-ride-backup/` |
| Benachrichtigung | **bewusst keine** (Entscheidung 2026-12-09); Fehlschläge selbst nachsehen, siehe „Zustand prüfen“ |

## Zustand prüfen
Dienste:
```bash
systemctl status better-ride-web better-ride-collector --no-pager
```
Letzte Abrufe je Quelle (ok = t, Fehlertext bei Störung):
```bash
sudo -u postgres psql -d better_ride -c "SELECT DISTINCT ON (source) source, observed_at, ok, row_count, limit_hit, left(error, 80) AS error FROM fetch_run ORDER BY source, observed_at DESC;"
```
Fehler des Collectors seit heute:
```bash
journalctl -u better-ride-collector --since today --no-pager | grep -iE "error|unexpected|traceback" | tail -20
```
Fehlgeschlagene Sicherung, Probe-Wiederherstellung oder Dienste (ohne Benachrichtigung regelmäßig selbst ansehen):
```bash
systemctl --failed --no-pager; cat /var/backups/better-ride/STATUS
```
Tagesgedächtnis und Platz:
```bash
sudo -u postgres psql -d better_ride -c "SELECT service_day, count(*) AS fahrten, pg_size_pretty(pg_total_relation_size('trip_day')) AS groesse FROM trip_day GROUP BY service_day ORDER BY service_day DESC LIMIT 7;"
```
```bash
df -h /
```

## Update
Ein Befehl: holen, Pakete, Tests, `init-db`, Neustart, Prüfung mit echten Daten. Bei jedem Fehler springt er
automatisch auf den bisherigen Stand zurück und prüft, ob der wieder läuft.
```bash
better-ride-update
```
Ergebnis steht am Ende der Ausgabe und im Protokoll (`/var/log/better-ride-update/`):

| Exit-Code | Bedeutung |
|---|---|
| 0 | aktualisiert, oder kein neuer Stand |
| 1 | fehlgeschlagen, **alter Stand läuft wieder** (Grund im Protokoll) |
| 2 | fehlgeschlagen, Rücksprung ebenfalls fehlgeschlagen → **Ernstfall** unten |
| 3 | nicht gestartet: läuft schon, oder lokale Änderungen im Programmordner |

Die Prüfung mit echten Daten (`selfcheck`) wartet bis 150 s, bis jede aktive Quelle nach dem Neustart wieder
abgerufen hat. Ein Programmfehler („unexpected …“) oder ein unvollständiges Schema lässt sie fehlschlagen; eine
Störung der externen Quelle (z. B. HTTP 503) gibt nur eine Warnung.

Die Datenbank wird beim Rücksprung nicht angefasst: Schemaänderungen sind nur Ergänzungen, der alte Stand läuft
auch mit dem neuen Schema.

### Update-Befehl einrichten (einmalig, und wenn das Update es meldet)
Der Befehl läuft als root, gehört deshalb root und ist für den Dienst nicht schreibbar:
```bash
install -o root -g root -m 755 /opt/better-ride/app/tools/update.sh /usr/local/sbin/better-ride-update
```

## Sicherung
Täglich um 03:17 Uhr (Timer `better-ride-backup.timer`): `pg_dump` der Datenbank, Prüfung, ob die Datei lesbar
ist und die Tagesdaten enthält, Prüfsumme, Aufräumen (die neuesten 14 bleiben), Kopie an den zweiten Ort per
rsync über SSH. Am zweiten Ort wird nie etwas gelöscht; dort selbst aufräumen.

| Exit-Code | Bedeutung |
|---|---|
| 0 | Sicherung erstellt und an den zweiten Ort kopiert |
| 1 | **keine** neue Sicherung (Grund im Protokoll) |
| 2 | Sicherung nur lokal: zweiter Ort fehlgeschlagen oder nicht eingerichtet |
| 3 | lief schon |

Zustand der letzten Sicherung:
```bash
cat /var/backups/better-ride/STATUS
```
```bash
systemctl list-timers 'better-ride-*' --no-pager
```

### Einrichten (einmalig)
1. Befehle und Zeitpläne installieren (gehören root):
```bash
install -o root -g root -m 755 /opt/better-ride/app/tools/backup.sh /usr/local/sbin/better-ride-backup
```
```bash
install -o root -g root -m 755 /opt/better-ride/app/tools/restore-check.sh /usr/local/sbin/better-ride-restore-check
```
```bash
install -o root -g root -m 644 /opt/better-ride/app/deploy/systemd/better-ride-backup.* /opt/better-ride/app/deploy/systemd/better-ride-restore-check.* /etc/systemd/system/
```
```bash
systemctl daemon-reload
```
2. rsync muss auf **beiden** Rechnern vorhanden sein (gibt `/usr/bin/rsync` aus, sonst mit `apt install rsync` nachinstallieren):
```bash
command -v rsync
```
3. Eigener SSH-Schlüssel nur für die Sicherung (ohne Passphrase, damit der Timer ihn nutzen kann):
```bash
ssh-keygen -t ed25519 -N "" -C better-ride-backup -f /root/.ssh/better-ride-backup
```
```bash
cat /root/.ssh/better-ride-backup.pub
```
4. **Auf dem zweiten Rechner**: Konto für die Sicherung (Beispiel `sicherung`), Zielordner anlegen und die
ausgegebene Zeile in `~sicherung/.ssh/authorized_keys` eintragen.
5. **Zurück auf dem Server**: Den Rechner einmal bestätigen (Fingerabdruck prüfen, mit `yes` bestätigen; Name
und Ordner anpassen):
```bash
ssh -i /root/.ssh/better-ride-backup sicherung@ZWEITER-RECHNER true
```
6. Ziel in die Geheimnis-Datei eintragen (Name und Ordner anpassen):
```bash
echo 'BACKUP_REMOTE=sicherung@ZWEITER-RECHNER:better-ride-backup' >> /etc/better-ride.env
```
7. Erste Sicherung von Hand, danach Probe-Wiederherstellung (beide müssen mit Exit-Code 0 enden):
```bash
better-ride-backup; echo "Exit-Code: $?"
```
```bash
better-ride-restore-check; echo "Exit-Code: $?"
```
8. Zeitpläne einschalten:
```bash
systemctl enable --now better-ride-backup.timer better-ride-restore-check.timer
```

## Sicherung prüfen (monatlich)
Am 1. jedes Monats spielt `better-ride-restore-check` die neueste Sicherung in eine eigene Prüf-Datenbank
(`better_ride_restore_check`) ein, zählt die Tabellen und löscht sie wieder. Die laufende Datenbank wird nicht
angefasst. Von Hand, auch für eine bestimmte Datei:
```bash
better-ride-restore-check; echo "Exit-Code: $?"
```
```bash
better-ride-restore-check /var/backups/better-ride/better_ride-JJJJMMTT-HHMMSS.dump
```
Ergebnis des letzten Laufs:
```bash
journalctl -u better-ride-restore-check --since "-35 days" --no-pager | tail -15
```

## Blacklist
Pflege auf der Seite `/auswertung/blacklist`: einzelne Regeln hinzufügen/löschen, CSV im Format von rbl-auswertung
importieren (Vorschau, dann **ersetzt** der Import die ganze Liste) oder herunterladen. Darunter die ITCS/RBL-Quellen:
einzeln ausschließen/wieder einbeziehen oder die Quellenliste von rbl-auswertung importieren (ersetzt ebenfalls die ganze
Quellenliste) und herunterladen. Die Blacklist liegt in der
Datenbank und ist damit in der täglichen Sicherung; vor einem größeren Import lohnt trotzdem ein Export als Rückweg.
Rücksprung auf einen Stand vor der Regelliste: die alte Version kennt nur die (jetzt leere) Betreiberliste, dort
ist dann nichts ausgeblendet. Mit dem nächsten Update auf den aktuellen Stand wirken die Regeln wieder.

## Wochendatei für rbl-auswertung
Download im Browser: Auswertung → „Wochendatei“ (`/auswertung/wochendatei`). Auf dem Server als Datei, z. B. für KW 50:
```bash
systemd-run --uid=better-ride --gid=better-ride -p EnvironmentFile=/etc/better-ride.env --wait --pipe /opt/better-ride/app/.venv/bin/python -m better_ride export-week --woche 2026-W50 --datei /tmp/aggregiert_2026-kw50_infoev.csv
```
Alle Fahrten der Woche, ohne Blacklist. Eine Woche vollständig erst nach Sonntag; „unvollständig“ zeigt die Seite an.

## Ernstfall
### Update-Rücksprung fehlgeschlagen (Exit-Code 2)
1. Protokoll ansehen (neueste Datei):
```bash
ls -1t /var/log/better-ride-update/ | head -1
```
2. Welcher Stand ist ausgecheckt, welche Fehler melden die Dienste:
```bash
sudo -u better-ride -H git -C /opt/better-ride/app log --oneline -3
```
```bash
journalctl -u better-ride-web -u better-ride-collector --since "30 min ago" --no-pager | tail -40
```
3. Von Hand auf einen bekannten Stand (Commit aus dem Protokoll, Zeile „Bisheriger Stand“):
```bash
sudo -u better-ride -H git -C /opt/better-ride/app reset --hard <COMMIT>
```
```bash
sudo -u better-ride -H bash -c 'cd /opt/better-ride/app && uv sync --frozen'
```
```bash
systemctl restart better-ride-web better-ride-collector
```
### Collector meldet „Datenbankschema unvollständig“
`init-db` fehlt (der Update-Befehl macht das selbst; nur nach Handarbeit nötig):
```bash
systemd-run --uid=better-ride --gid=better-ride -p EnvironmentFile=/etc/better-ride.env --wait --pipe /opt/better-ride/app/.venv/bin/python -m better_ride init-db
```
```bash
systemctl restart better-ride-collector
```
### Datenbank wiederherstellen
Ersetzt die laufende Datenbank durch eine Sicherung. Alles nach dem Zeitpunkt der Sicherung ist danach weg.
1. Sicherung wählen und vorher prüfen (Exit-Code 0):
```bash
ls -1t /var/backups/better-ride/*.dump | head -5
```
```bash
better-ride-restore-check /var/backups/better-ride/better_ride-JJJJMMTT-HHMMSS.dump; echo "Exit-Code: $?"
```
2. Dienste anhalten, Datenbank neu anlegen, Sicherung einspielen (Dateiname anpassen):
```bash
systemctl stop better-ride-web better-ride-collector
```
Eigentümer der bisherigen Datenbank merken (die App meldet sich mit dieser Rolle an):
```bash
OWNER=$(sudo -u postgres psql -Atc "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'better_ride'"); echo "$OWNER"
```
```bash
sudo -u postgres dropdb better_ride && sudo -u postgres createdb -O "$OWNER" better_ride
```
```bash
sudo -u postgres pg_restore --no-owner --role="$OWNER" --exit-on-error --dbname=better_ride < /var/backups/better-ride/better_ride-JJJJMMTT-HHMMSS.dump
```
3. Schema ergänzen und Dienste starten, dann wie nach einem Update prüfen:
```bash
systemd-run --uid=better-ride --gid=better-ride -p EnvironmentFile=/etc/better-ride.env --wait --pipe /opt/better-ride/app/.venv/bin/python -m better_ride init-db
```
```bash
systemctl start better-ride-web better-ride-collector
```
Liegt die Sicherung nur noch am zweiten Ort: zuerst zurückholen (Name und Ordner anpassen):
```bash
rsync -a -e "ssh -i /root/.ssh/better-ride-backup" sicherung@ZWEITER-RECHNER:better-ride-backup/better_ride-JJJJMMTT-HHMMSS.dump* /var/backups/better-ride/
```
