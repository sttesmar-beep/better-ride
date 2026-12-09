# Entscheidungen

Warum etwas so gebaut ist. Neueste oben. Je Eintrag: Datum · Entscheidung · Begründung · verworfene Alternative.

| Datum | Entscheidung | Begründung | Verworfen |
|---|---|---|---|
| 2026-12-09 | RMV-Quelle ist **HAPI** (HAFAS ReST), Key als URL-Parameter `accessId` aus der Umgebung | RMV bietet laut OpenData-Team kein GTFS an; HAPI liefert Soll + Echtzeit. HAPI hat nur Abfahrtstafeln je Haltestelle, daher werden gebietsweite Zahlen bis zum ev_report-Adapter aus beobachteten Haltestellen angenähert. Parser beim ersten Live-Abruf gegenprüfen. | RMV-GTFS (nicht angeboten) |
| 2026-12-09 | **Adapter-Konzept** für alle Quellen (HAPI, ev_report, RTCockpit, GTFS-RT, VDV/Mobilithek, eigene RBL-Daten) | Eine Schnittstelle (`Source.fetch()` → normalisierte `Trip`s); neue Quellen ohne Umbau von Collector, Kennzahlen oder Web-App. Interne Quellen später zuschaltbar. | Je Quelle fest verdrahteter Collector |
| 2026-12-09 | **Mehrmandantenfähig ab Start:** Schlüssel `context` + `system_id` + `source` | Kontext (hrt1/hrt2) und Collector-Datenraum sind bei oepnvpulse getrennte, n:m-verknüpfte Dimensionen. Spätere Schemaänderung vermieden. | Nur ein Kontext |
| 2026-12-09 | **Speicherung:** Kennzahlen je 15-Minuten-Raster, letzter erfolgreicher Abruf gewinnt; fehlgeschlagene Raster bleiben Lücken | Wie oepnvpulse; Lücken werden nie interpoliert, damit Ausfälle sichtbar bleiben. Jeder Abruf wird in `fetch_run` protokolliert. | Rohdaten jeder Fahrt speichern (Volumen); Interpolation |
| 2026-12-09 | Technik: **Python 3.12+**, **Postgres**, FastAPI + Jinja, psycopg 3, httpx, uv (Lock-Datei) | Vorgabe Auftraggeber (Python, Postgres). FastAPI für Web-App und JSON-API aus einer Hand; uv für feste Versionen. | Node/TypeScript; SQLite |
| 2026-12-09 | Prüfung: **ruff** (Format + Linter) und **mypy strict**, pytest; Integrationstests gegen Wegwerf-Postgres in der CI | Ein Formatierer, ein Linter, eine Typprüfung (Projektregel). | black + flake8 (zwei Werkzeuge statt einem) |
| 2026-12-09 | Hosting: **kleiner Hostinger-Server**, Dienst + Reverse-Proxy mit HTTPS | Vorgabe Auftraggeber. Details in Schritt 4. | – |
| 2026-12-09 | Anmeldung: **ein Konto** (nur Auftraggeber), Passwort-Hash (scrypt, Standardbibliothek), Sperre nach Fehlversuchen, signiertes Sitzungscookie | Nur ein Nutzer; keine Benutzerverwaltung nötig. scrypt ohne zusätzliches Paket. | Benutzerverwaltung mit Rollen; bcrypt (zusätzliches Paket) |
| 2026-12-09 | Namenssprache: **englisch im Code**, deutsch in Oberfläche und Doku | Fachbegriffe (Trip, delay) passen zu Bibliotheken und HAFAS-Feldern; deutsche Texte zentral in `labels.py` und den Templates. | Alles deutsch |
