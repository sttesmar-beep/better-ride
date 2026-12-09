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
| Sicherungen | **offen** (nächster Betriebsschritt) |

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
**Offen** (nächster Betriebsschritt): täglich, Kopie an einem zweiten Ort, Benachrichtigung bei Fehlschlag.

## Sicherung prüfen (monatlich)
**Offen**, kommt mit der Sicherung.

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
**Offen**, kommt mit der Sicherung.
