# better-ride

**Zweck:** Echtzeit-Diagnose- und Auswertetool für die **Qualität der Fahrgastinformation** und die
**Fehlersuche** (nach dem Vorbild von oepnvpulse). Ein Collector ruft die Quellen regelmäßig ab, berechnet
Kennzahlen (sichtbare Fahrten, ohne Prognose, Verspätungen, Zusatz-/Doppelfahrten, …) und speichert sie
im 15-Minuten-Raster in Postgres. Die Web-App zeigt Live-Kennzahlen und Verläufe je Kontext (hrt1, hrt2, …).

## Lokal starten
```bash
uv sync
docker compose up -d db                     # lokales Postgres (oder eigenes Postgres)
cp .env.beispiel .env                       # Werte eintragen; .env ist git-ignoriert
export BETTER_RIDE_ENV_FILE=$PWD/.env
uv run python -m better_ride init-db        # Schema anlegen
uv run python -m better_ride collect        # Collector (eigenes Terminal)
uv run python -m better_ride serve          # Web-App auf http://127.0.0.1:8000
```
Passwort-Hash für die Anmeldung erzeugen: `uv run python -m better_ride hash-password` und als
`APP_PASSWORD_HASH` eintragen. Ohne Hash ist die App offen (nur für lokal gedacht).

## Prüfen (wie in der CI)
```bash
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest
```
Die Datenbank-Integrationstests laufen nur mit einer **Wegwerf**-Datenbank (sie leeren die Tabellen):
`BETTER_RIDE_TEST_DATABASE_URL=postgresql://… uv run pytest`. Die CI startet dafür ein eigenes Postgres.

## Aufbau
| Bereich | Ordner/Dateien |
|---|---|
| Datenmodell, Kennzahlen | `src/better_ride/model.py`, `src/better_ride/kpi.py` (einzige Stelle für Kennzahlen) |
| Quellen-Adapter | `src/better_ride/sources/` (`base.py` Schnittstelle, `hapi.py` RMV, `ev_report.py`, `merge.py`, `registry.py`) |
| Collector | `src/better_ride/collector/` |
| Datenbank | `src/better_ride/db/` (`schema.sql`, `migrations.sql`, `store.py`) |
| Web-App | `src/better_ride/web/` |
| Tests | `tests/` |
| Werkzeuge/Betrieb | `tools/update.sh` (Update mit Rücksprung), `src/better_ride/selfcheck.py` |
| Doku | `docs/` |

## Quellen
| Quelle | Status |
|---|---|
| RMV HAPI (HAFAS ReST) | Adapter live geprüft (5 Knoten); jede Fahrt wird einmal gezählt; Kontext `hapi` |
| ev_report (intern, hrt1) | Adapter fertig, alle 5 Minuten; Adresse nur in der Geheimnis-Datei (`EV_REPORT_URL`) |
| RTCockpit (intern) | vorgesehen, Adapter folgt bei Zugang |
| GTFS-RT, VDV/Mobilithek, eigene RBL-Daten | vorgesehen |

## Gegenprobe mit einer Wochendatei
Vergleicht das Tagesgedächtnis (`trip_day`) mit einer Wochendatei im Format der RBL-Auswertung, je Betriebstag:
```bash
uv run python -m better_ride compare-week /pfad/zur/woche.csv
```
Die Datei wird nur gelesen. Echte Wochendateien gehören nicht ins Repository.

## Betrieb
Update (`better-ride-update`, mit automatischem Rücksprung), Zustand prüfen und Ernstfall: siehe
[`docs/betrieb.md`](docs/betrieb.md). Sicherung und Probe-Wiederherstellung: ebenda.

## Code-Stil
ruff (Format + Linter) und mypy (strict), Konfiguration in `pyproject.toml`, in der CI erzwungen.
Namen im Code englisch, Oberfläche und Doku deutsch.

## Entscheidungen
Siehe [`docs/entscheidungen.md`](docs/entscheidungen.md).
