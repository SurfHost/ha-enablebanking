"""Data models for the Enable Banking integration."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(slots=True)
class AccountBalance:
    """Balance snapshot for a single account.

    Mutable (not frozen) because the coordinator updates ``last_polled_at``
    and ``rate_limited_until`` in place as polls complete or back-offs
    trigger. The cache round-trip (disk to coordinator) relies on these
    fields being persisted alongside the balance itself so that, after an
    HA restart, the sensor can show exactly how old the displayed value
    is and whether a back-off is still in force.

    ``stable_id`` is Enable Banking's ``identification_hash`` > an
    account-intrinsic value (derived from IBAN+currency, or resource_id for
    IBAN-less accounts) that stays constant across sessions. It is the key we
    use for entity identity and the cache. ``account_id`` is the session-scoped
    ``uid`` which Enable Banking regenerates on every reauth; it is only used
    to call ``GET /accounts/{uid}/balances`` and to migrate old entity ids.
    """

    account_id: str
    stable_id: str
    iban: str
    name: str
    product: str | None
    currency: str
    balance: float
    balance_type: str | None
    reference_date: str | None
    last_polled_at: datetime | None = None
    rate_limited_until: datetime | None = None


@dataclass(slots=True)
class AccountFailure:
    """Why one account's balance could not be fetched in one poll."""

    error: str
    message: str
    iban: str
    name: str


@dataclass(slots=True)
class BalancesResult:
    """Outcome of polling every account in a session.

    ``accounts`` also holds previous balances kept as a fallback, so an account
    was only really refreshed if it is absent from ``rate_limited``,
    ``failures`` and the caller's own ``skip_ids``. ``seen`` is every account
    the session exposes, whatever its outcome.
    """

    accounts: dict[str, AccountBalance] = field(default_factory=dict)
    rate_limited: set[str] = field(default_factory=set)
    failures: dict[str, AccountFailure] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)


@dataclass(slots=True)
class AccountHealth:
    """Error state of one account across polls. Persisted with the cache.

    Kept apart from ``AccountBalance`` because an account can fail without ever
    having delivered a balance. The time of the last success is
    ``AccountBalance.last_polled_at``.
    """

    last_error: str = ""
    consecutive_failures: int = 0
    failing_since: datetime | None = None
    # The error behind the current run of failures. Differs from last_error
    # when a rate limit, which is not counted as a failure, came in between.
    failure_error: str = ""
    iban: str = ""
    name: str = ""


@dataclass(slots=True)
class EnableBankingData:
    """Container for all Enable Banking data from one coordinator poll."""

    accounts: dict[str, AccountBalance] = field(default_factory=dict)
    consent_expires_at: datetime | None = None
