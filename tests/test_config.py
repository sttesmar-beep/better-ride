"""Config loading, incl. the redirectable env-file path (tests touch no real files)."""

from __future__ import annotations

from pathlib import Path

from better_ride.config import ENV_FILE_VAR, load_env_file, load_settings


def test_env_file_parsing_handles_comments_quotes_umlauts(tmp_path: Path) -> None:
    env = tmp_path / "test.env"
    env.write_text(
        "# Kommentar\n"
        "DATABASE_URL=postgresql://u:p@h/db\n"
        'SESSION_SECRET="mit=Gleichheitszeichen"\n'
        "RMV_HAPI_ACCESS_ID=\n"
        "LEER\n",
        encoding="utf-8",
    )
    values = load_env_file(env)
    assert values["DATABASE_URL"] == "postgresql://u:p@h/db"
    assert values["SESSION_SECRET"] == "mit=Gleichheitszeichen"
    assert values["RMV_HAPI_ACCESS_ID"] == ""
    assert "LEER" not in values


def test_missing_env_file_is_empty(tmp_path: Path) -> None:
    assert load_env_file(tmp_path / "nope.env") == {}


def test_settings_read_from_redirected_file(monkeypatch, tmp_path: Path) -> None:
    env = tmp_path / "secret.env"
    env.write_text("RMV_HAPI_ACCESS_ID=abc-123\nLOG_LEVEL=DEBUG\n", encoding="utf-8")
    monkeypatch.delenv("RMV_HAPI_ACCESS_ID", raising=False)
    monkeypatch.setenv(ENV_FILE_VAR, str(env))
    settings = load_settings()
    assert settings.hapi_access_id == "abc-123"
    assert settings.hapi_configured
    assert settings.log_level == "DEBUG"


def test_env_variable_wins_over_file(monkeypatch, tmp_path: Path) -> None:
    env = tmp_path / "secret.env"
    env.write_text("LOG_LEVEL=DEBUG\n", encoding="utf-8")
    monkeypatch.setenv(ENV_FILE_VAR, str(env))
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    assert load_settings().log_level == "WARNING"


def test_stop_ext_ids_are_read_from_env_file(monkeypatch, tmp_path: Path) -> None:
    env = tmp_path / "secret.env"
    env.write_text("RMV_HAPI_STOP_EXT_IDS= 3000010, ,3000510 \n", encoding="utf-8")
    monkeypatch.delenv("RMV_HAPI_STOP_EXT_IDS", raising=False)
    monkeypatch.setenv(ENV_FILE_VAR, str(env))
    assert load_settings().hapi_stop_ext_ids == ("3000010", "3000510")


def test_stop_ext_ids_default_empty(monkeypatch) -> None:
    monkeypatch.delenv("RMV_HAPI_STOP_EXT_IDS", raising=False)
    monkeypatch.delenv(ENV_FILE_VAR, raising=False)
    assert load_settings().hapi_stop_ext_ids == ()


def test_ev_report_url_is_read_from_env_file(monkeypatch, tmp_path: Path) -> None:
    env = tmp_path / "secret.env"
    env.write_text("EV_REPORT_URL=https://example.invalid/ev?x=1&y=2\n", encoding="utf-8")
    monkeypatch.delenv("EV_REPORT_URL", raising=False)
    monkeypatch.setenv(ENV_FILE_VAR, str(env))
    settings = load_settings()
    assert settings.ev_report_url == "https://example.invalid/ev?x=1&y=2"
    assert settings.ev_report_configured


def test_ev_report_unconfigured_by_default(monkeypatch) -> None:
    monkeypatch.delenv("EV_REPORT_URL", raising=False)
    monkeypatch.delenv(ENV_FILE_VAR, raising=False)
    settings = load_settings()
    assert settings.ev_report_url is None
    assert not settings.ev_report_configured


def test_empty_ev_report_url_counts_as_unconfigured(monkeypatch) -> None:
    monkeypatch.setenv("EV_REPORT_URL", "")
    assert not load_settings().ev_report_configured


def test_trip_day_retention_default_and_override(monkeypatch) -> None:
    monkeypatch.delenv(ENV_FILE_VAR, raising=False)
    monkeypatch.delenv("TRIP_DAY_RETENTION_DAYS", raising=False)
    assert load_settings().trip_day_retention_days == 91
    monkeypatch.setenv("TRIP_DAY_RETENTION_DAYS", "30")
    assert load_settings().trip_day_retention_days == 30
