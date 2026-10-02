"""Reading a user's `__settings__` row, keyed by their Cognito sub.

Every per-user row in `smarthome-skills` — settings, prompts, skills, grants — is
keyed by the Cognito SUB, the same key `smarthome-scenarios` rows and the per-user
scheduling secret use. It used to be the email, and this module existed to cross
from a scene's sub to a settings row's email via Cognito. That crossing is gone on
purpose: several brands share one user pool, and a brand that federates its own IdP
can produce a user with the SAME email as another brand's user. Resolving sub ->
email -> row would hand one of them the other's coordinates and timezone.
`scripts/migrate-user-keys-to-sub.py` moves legacy email-keyed rows to their sub.

Shared by the two processes that read a scene owner's place (the admin API's
reconcile and the runner's nightly solar pass) so they cannot read it differently
and disagree about whether a user has a location.
"""

from __future__ import annotations

SETTINGS_SORT_KEY = "__settings__"


def read_settings(skills_table, user_id: str) -> dict:
    """The `__settings__` row for `user_id`, a Cognito sub. `{}` when absent.

    RAISES if the table read itself fails. That is deliberate and the caller must
    keep the distinction: "this user has no coordinates" and "we could not find out"
    look identical here (both are `{}`) and call for opposite actions — the first
    means a solar schedule should not exist, the second means leave the existing one
    alone. A caller that swallowed the difference would delete a working schedule on
    a momentary DynamoDB error and report success.
    """
    if skills_table is None or not user_id:
        return {}
    return skills_table.get_item(
        Key={"userId": user_id, "skillName": SETTINGS_SORT_KEY}
    ).get("Item") or {}


def coordinates(settings: dict) -> tuple[float, float] | None:
    """(latitude, longitude) as floats, or None when either is absent.

    Stored as Decimal because DynamoDB rejects a Python float. Both or neither:
    one without the other locates nothing, so a half-set pair is treated as unset
    rather than as an error to raise at 05:00.
    """
    lat, lon = settings.get("latitude"), settings.get("longitude")
    if lat is None or lon is None:
        return None
    try:
        return float(lat), float(lon)
    except (TypeError, ValueError):
        return None


def timezone_of(settings: dict) -> str:
    """The IANA timezone name, or "" meaning UTC."""
    return str(settings.get("timezone") or "")
