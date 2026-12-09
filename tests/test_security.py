"""Password hashing: round-trip, rejection, malformed input."""

from __future__ import annotations

from better_ride.security import hash_password, verify_password


def test_hash_verify_roundtrip() -> None:
    # small cost params keep the test fast; production uses the defaults
    stored = hash_password("Korrekt-Pferd-Batterie-Ö", n=2**8)
    assert verify_password("Korrekt-Pferd-Batterie-Ö", stored)
    assert not verify_password("falsch", stored)


def test_missing_or_malformed_hash_is_rejected() -> None:
    assert not verify_password("x", None)
    assert not verify_password("x", "")
    assert not verify_password("x", "nonsense")
    assert not verify_password("x", "bcrypt$1$2$3$aa$bb")
    assert not verify_password("x", "scrypt$notanumber$8$1$aa$bb")


def test_hash_is_salted_so_two_hashes_differ() -> None:
    a = hash_password("same", n=2**8)
    b = hash_password("same", n=2**8)
    assert a != b
    assert verify_password("same", a)
    assert verify_password("same", b)
