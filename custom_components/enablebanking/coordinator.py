"""DataUpdateCoordinator for the Enable Banking integration.

Design notes (v0.5.0):

- **Fixed-schedule polling**: polls fire at ``POLL_HOURS`` local time
  (10:00, 14:00, 18:00, 22:00) with a per-entry minute jitter so multiple
  banks don't burst at ``HH:00:00``. The minute offset is a deterministic
  hash of ``entry_id`` so it's stable across HA restarts.

- **``update_interval = None``**: we opt out of ``DataUpdateCoordinator``'s
  built-in interval scheduler entirely. All polls come from our
  ``async_track_time_change`` listeners or the one-shot catch-up.

- **Catch-up on startup**: if cache's ``last_polled_at`` is older than the
  most recent scheduled time that has passed, we trigger one refresh
  (with 0-60 s jitter). Otherwise we just wait for the next slot. This is
  what keeps HA restarts from burning PSD2 quota.

- **``_async_update_data`` NEVER raises.** On any failure (rate limit,
  network, consent expiry, auth) it sets ``self.last_error`` and returns
  the cached snapshot so sensors keep displaying their last good value.
  Reauth UI is triggered directly via ``config_entry.async_start_reauth``.

- **Per-account 429 back-off**: a rate-limited UID gets
  ``rate_limited_until = now + 4 hours`` stamped on its cached entry. The
  next scheduled poll skips it; the one after resumes.

- **Per-account failures** do not fail the poll. They are tracked in
  ``self._health``, logged once per change, shown on that account's sensor, and
  raised as a repair issue when they persist.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .api import EnableBankingClient, mask_iban
from .const import (
    CONF_APP_ID,
    CONF_ASPSP_NAME,
    CONF_CONSENT_EXPIRES_AT,
    CONF_JWT,
    CONF_PRIVATE_KEY,
    CONF_SESSION_ID,
    CONSENT_WARNING_DAYS,
    DOMAIN,
    ERROR_ASPSP,
    ERROR_RATE_LIMITED,
    FAILURE_ISSUE_HOURS,
    FAILURE_ISSUE_POLLS,
    POLL_HOURS,
    STORAGE_VERSION,
)
from .errors import (
    EnableBankingAPIError,
    EnableBankingAuthenticationError,
    EnableBankingConnectionError,
    EnableBankingRateLimitError,
    EnableBankingSessionError,
)
from .jwt_helper import jwt_seconds_remaining, mint_jwt
from .models import AccountBalance, AccountFailure, AccountHealth, EnableBankingData

_LOGGER = logging.getLogger(__name__)

type EnableBankingConfigEntry = ConfigEntry[EnableBankingCoordinator]

# Back-off one scheduled cycle on a 429. With 4-hour gaps between polls
# this effectively retries at the next slot.
_BACK_OFF = timedelta(hours=4)


class EnableBankingCoordinator(DataUpdateCoordinator[EnableBankingData]):
    """Coordinator to fetch balances via Enable Banking on a fixed schedule."""

    config_entry: EnableBankingConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: EnableBankingConfigEntry,
        client: EnableBankingClient,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=None,  # scheduled polling > we drive refresh ourselves
        )
        self.client = client
        self.last_refresh: datetime | None = None
        self.last_error: str = ""
        self._warned_expiry = False
        self._cached: dict[str, AccountBalance] = {}
        self._health: dict[str, AccountHealth] = {}
        # Pre-0.6.5 cache entries were keyed by the session uid and carry no
        # stable_id, so they can't seed a (stable_id-keyed) sensor directly.
        # We hold them here and adopt them on the first poll > which knows the
        # uid-to-stable_id mapping > so last-known balances survive the upgrade
        # instead of the sensors going unavailable until a fresh poll succeeds.
        self._legacy_by_uid: dict[str, AccountBalance] = {}
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.cache"
        )
        # Deterministic per-entry minute offset in [0, 59] so multiple
        # banks don't all poll at xx:00:00. Hash of entry_id stays stable
        # across HA restarts.
        self._minute_offset: int = abs(hash(entry.entry_id)) % 60

    @property
    def minute_offset(self) -> int:
        return self._minute_offset

    # ------------------------------------------------------------------ #
    # Scheduling                                                           #
    # ------------------------------------------------------------------ #

    def register_scheduled_polls(self) -> list[CALLBACK_TYPE]:
        """Register an ``async_track_time_change`` per POLL_HOUR.

        Returns the unsub callbacks > caller should attach them to
        ``entry.async_on_unload``.
        """

        async def _on_scheduled(now: datetime) -> None:
            _LOGGER.debug(
                "Scheduled poll fired for entry %s at %s (minute_offset=%d)",
                self.config_entry.entry_id,
                now.isoformat(),
                self._minute_offset,
            )
            await self.async_refresh()

        unsubs: list[CALLBACK_TYPE] = []
        for hour in POLL_HOURS:
            unsubs.append(
                async_track_time_change(
                    self.hass,
                    _on_scheduled,
                    hour=hour,
                    minute=self._minute_offset,
                    second=0,
                )
            )
        _LOGGER.debug(
            "Registered %d scheduled polls for entry %s at %s local time, minute %02d",
            len(unsubs),
            self.config_entry.entry_id,
            ", ".join(f"{h:02d}:00" for h in POLL_HOURS),
            self._minute_offset,
        )
        return unsubs

    def most_recent_scheduled_time(self, now: datetime) -> datetime:
        """The most recent of the POLL_HOURS slots at or before ``now`` (UTC)."""
        local_now = dt_util.as_local(now)
        today = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        candidates = [today.replace(hour=h, minute=self._minute_offset) for h in POLL_HOURS]
        past = [c for c in candidates if c <= local_now]
        if past:
            return dt_util.as_utc(max(past))
        # Before today's first slot > most recent is yesterday's last slot
        yesterday_last = (today - timedelta(days=1)).replace(
            hour=POLL_HOURS[-1], minute=self._minute_offset
        )
        return dt_util.as_utc(yesterday_last)

    def needs_catchup(self) -> bool:
        """True if we should poll now rather than wait for the next slot.

        We catch up if the cache has never been populated, OR the most
        recent scheduled slot already passed and the cache is older than it.
        """
        now = dt_util.utcnow()
        if self.last_refresh is None:
            return True
        return self.last_refresh < self.most_recent_scheduled_time(now)

    # ------------------------------------------------------------------ #
    # Cache                                                                #
    # ------------------------------------------------------------------ #

    async def async_load_cache(self) -> None:
        """Hydrate ``self._cached`` from disk and seed ``coordinator.data``.

        Call this once in ``async_setup_entry`` before forwarding platforms.
        """
        stored = await self._store.async_load() or {}
        # The stored key is ignored on purpose: which key an entry belongs
        # under is re-derived below (stable_id, or uid for pre-0.6.5 files).
        for raw in (stored.get("accounts") or {}).values():
            if not isinstance(raw, dict):
                continue
            ab = _balance_from_stored(raw)
            if ab is None:
                continue
            if ab.stable_id:
                self._cached[ab.stable_id] = ab
            elif ab.account_id:
                # Pre-0.6.5 entry: keep by uid and adopt on the first poll.
                self._legacy_by_uid[ab.account_id] = ab

        self.last_refresh = _parse_iso(stored.get("last_polled_at"))

        # A different session means the user relinked since these failures were
        # recorded. Start counting afresh, so the repair issue does not return
        # before the new link has been tried.
        same_session = stored.get("session") == self._session_token()
        for stable_id, raw in (stored.get("health") or {}).items():
            if not isinstance(raw, dict):
                continue
            health = _health_from_stored(raw)
            if not same_session:
                health.consecutive_failures = 0
                health.failing_since = None
                health.failure_error = ""
            self._health[stable_id] = health
            # Issues do not survive a restart, and polls are hours apart.
            self._update_issue(stable_id, health)

        if self._cached:
            _LOGGER.debug(
                "Hydrated %d account(s) from cache for entry %s",
                len(self._cached),
                self.config_entry.entry_id,
            )
            self.async_set_updated_data(
                EnableBankingData(
                    accounts=dict(self._cached),
                    consent_expires_at=self._parse_consent_expires(),
                )
            )

    async def _save_cache(self) -> None:
        await self._store.async_save(
            {
                "last_polled_at": self.last_refresh.isoformat() if self.last_refresh else None,
                "accounts": {
                    stable_id: _balance_to_stored(ab) for stable_id, ab in self._cached.items()
                },
                "session": self._session_token(),
                "health": {
                    stable_id: _health_to_stored(health)
                    for stable_id, health in self._health.items()
                },
            }
        )

    def _session_token(self) -> str:
        """Identifies the bank session without storing its id a second time."""
        session_id = str(self.config_entry.data.get(CONF_SESSION_ID, ""))
        return hashlib.sha256(session_id.encode()).hexdigest()[:12]

    def account_error(self, stable_id: str) -> str:
        """Why the latest poll did not refresh this account, "" if it did.

        A poll that failed as a whole takes precedence over the account's own
        last known error.
        """
        if self.last_error:
            return self.last_error
        health = self._health.get(stable_id)
        return health.last_error if health is not None else ""

    def cached_account(self, stable_id: str) -> AccountBalance | None:
        return self._cached.get(stable_id)

    def cached_stable_ids(self) -> set[str]:
        """Every account we hold a cached balance for.

        The sensor platform needs this at boot: ``self.data`` only reflects the
        latest poll, while the cache also covers accounts whose last poll
        happened before the current HA run.
        """
        return set(self._cached)

    # ------------------------------------------------------------------ #
    # Refresh                                                              #
    # ------------------------------------------------------------------ #

    async def async_renew_jwt_if_needed(self) -> None:
        """Silently regenerate the JWT if it expires within 30 minutes.

        Only runs when a private key is stored in the config entry (new-style
        setup). Old entries without a private key are unaffected.
        """
        private_key = self.config_entry.data.get(CONF_PRIVATE_KEY)
        app_id = self.config_entry.data.get(CONF_APP_ID)
        if not private_key or not app_id:
            return

        remaining = jwt_seconds_remaining(self.client._jwt)
        if remaining > 1800:  # more than 30 min left > nothing to do
            return

        _LOGGER.debug(
            "JWT for entry %s expires in %ds > auto-renewing",
            self.config_entry.entry_id,
            remaining,
        )
        try:
            new_jwt = mint_jwt(private_key, app_id)
        except Exception as err:
            _LOGGER.warning("Failed to auto-renew JWT: %s", err)
            return

        self.client.update_jwt(new_jwt)
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_JWT: new_jwt},
        )
        _LOGGER.debug("JWT auto-renewed for entry %s", self.config_entry.entry_id)

    async def _async_update_data(self) -> EnableBankingData:
        """Fetch balances. NEVER raises > always returns cached data on error."""
        await self.async_renew_jwt_if_needed()
        now = dt_util.utcnow()
        skip_ids = {
            stable_id
            for stable_id, ab in self._cached.items()
            if ab.rate_limited_until is not None and ab.rate_limited_until > now
        }
        if skip_ids:
            _LOGGER.debug(
                "Skipping %d rate-limited account(s) this cycle: %s",
                len(skip_ids),
                sorted(s[:8] for s in skip_ids),
            )

        try:
            result = await self.client.async_get_all_balances(
                fallback=self._cached,
                skip_ids=skip_ids,
                legacy_by_uid=self._legacy_by_uid or None,
                aspsp_name=self._aspsp_name,
            )
        except EnableBankingAuthenticationError as err:
            self.last_error = "auth"
            _LOGGER.warning("JWT rejected: %s > triggering reauth", err)
            self.config_entry.async_start_reauth(self.hass)
            return self._cached_snapshot()
        except EnableBankingSessionError as err:
            self.last_error = "consent_expired"
            _LOGGER.warning("Session expired: %s > triggering reauth", err)
            self.config_entry.async_start_reauth(self.hass)
            return self._cached_snapshot()
        except EnableBankingRateLimitError as err:
            self.last_error = "rate_limited"
            _LOGGER.warning("Session-level PSD2 rate limit; keeping cached balances: %s", err)
            return self._cached_snapshot()
        except EnableBankingConnectionError as err:
            self.last_error = "network"
            _LOGGER.warning("Network error; keeping cached balances: %s", err)
            return self._cached_snapshot()
        except EnableBankingAPIError as err:
            self.last_error = "api"
            _LOGGER.warning("API error; keeping cached balances: %s", err)
            return self._cached_snapshot()

        self.last_error = ""
        self.last_refresh = now
        back_off_until = now + _BACK_OFF

        fresh = result.accounts
        for stable_id, ab in fresh.items():
            self._cached[stable_id] = ab
            if stable_id in skip_ids:
                continue  # not polled, so neither a success nor a failure
            if stable_id in result.rate_limited:
                ab.rate_limited_until = back_off_until
            elif stable_id in result.failures:
                ab.rate_limited_until = None
            else:
                ab.last_polled_at = now
                ab.rate_limited_until = None
                self._record_success(stable_id)

        for stable_id in result.rate_limited:
            # Expected under PSD2 and handled by the back-off: report it, but do
            # not count it towards (or against) a run of failures.
            self._health.setdefault(stable_id, AccountHealth()).last_error = ERROR_RATE_LIMITED
        for stable_id, failure in result.failures.items():
            self._record_failure(stable_id, failure, now)
        if result.seen:
            # No longer shared with us (relinked without it): nothing to repair.
            for stable_id in set(self._health) - result.seen:
                del self._health[stable_id]
                self._delete_issue(stable_id)

        # Drop legacy (pre-0.6.5) entries we've now adopted into the stable
        # cache so they aren't re-considered on later polls.
        if self._legacy_by_uid:
            for adopted in {ab.account_id for ab in fresh.values() if ab.account_id}:
                self._legacy_by_uid.pop(adopted, None)

        await self._save_cache()

        consent_expires_at = self._parse_consent_expires()
        self._maybe_warn_expiry(consent_expires_at)

        return EnableBankingData(
            accounts=dict(self._cached),
            consent_expires_at=consent_expires_at,
        )

    def _cached_snapshot(self) -> EnableBankingData:
        return EnableBankingData(
            accounts=dict(self._cached),
            consent_expires_at=self._parse_consent_expires(),
        )

    # ------------------------------------------------------------------ #
    # Per-account failures                                                 #
    # ------------------------------------------------------------------ #

    @property
    def _aspsp_name(self) -> str:
        return str(self.config_entry.data.get(CONF_ASPSP_NAME) or "")

    def _last_success(self, stable_id: str) -> datetime | None:
        ab = self._cached.get(stable_id)
        return ab.last_polled_at if ab is not None else None

    def _record_success(self, stable_id: str) -> None:
        health = self._health.pop(stable_id, None)
        self._delete_issue(stable_id)
        if health is not None and health.consecutive_failures:
            _LOGGER.info(
                "%s account %s is updating again after %d failed poll(s)",
                self._aspsp_name,
                mask_iban(health.iban) or health.name,
                health.consecutive_failures,
            )

    def _record_failure(self, stable_id: str, failure: AccountFailure, now: datetime) -> None:
        health = self._health.setdefault(stable_id, AccountHealth())
        changed = not health.consecutive_failures or failure.error != health.failure_error
        health.last_error = health.failure_error = failure.error
        health.consecutive_failures += 1
        health.failing_since = health.failing_since or now
        health.iban = failure.iban
        health.name = failure.name

        last_success = self._last_success(stable_id)
        _LOGGER.log(
            logging.WARNING if changed else logging.DEBUG,
            "%s account %s could not be updated (%s, %d poll(s) in a row, last success: %s): %s",
            self._aspsp_name,
            mask_iban(failure.iban) or failure.name,
            failure.error,
            health.consecutive_failures,
            _local_date(last_success) if last_success else "never",
            failure.message,
        )
        self._update_issue(stable_id, health)

    def _issue_id(self, stable_id: str) -> str:
        token = hashlib.sha256(stable_id.encode()).hexdigest()[:16]
        return f"{self._issue_prefix}{token}"

    @property
    def _issue_prefix(self) -> str:
        return f"account_failing_{self.config_entry.entry_id}_"

    def _delete_issue(self, stable_id: str) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(stable_id))

    def delete_issues(self) -> None:
        """Drop this entry's issues on unload; loading it raises them again."""
        for stable_id in self._health:
            self._delete_issue(stable_id)

    def _update_issue(self, stable_id: str, health: AccountHealth) -> None:
        """Raise the repair issue if this account has been failing for too long."""
        if health.failing_since is None:
            return
        failing_for = dt_util.utcnow() - health.failing_since
        if health.consecutive_failures < FAILURE_ISSUE_POLLS and failing_for <= timedelta(
            hours=FAILURE_ISSUE_HOURS
        ):
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id(stable_id),
            data={"entry_id": self.config_entry.entry_id},
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=(
                "account_refused" if health.failure_error == ERROR_ASPSP else "account_failing"
            ),
            translation_placeholders={
                "aspsp_name": self._aspsp_name or "Enable Banking",
                "account": health.iban or health.name,
                "since": _local_date(self._last_success(stable_id) or health.failing_since),
                "error": health.failure_error,
            },
        )

    # ------------------------------------------------------------------ #
    # Consent expiry                                                       #
    # ------------------------------------------------------------------ #

    def _parse_consent_expires(self) -> datetime | None:
        return _parse_iso(self.config_entry.data.get(CONF_CONSENT_EXPIRES_AT))

    def _maybe_warn_expiry(self, consent_expires_at: datetime | None) -> None:
        if consent_expires_at is None or self._warned_expiry:
            return
        notification_id = f"{DOMAIN}_expiry_{self.config_entry.entry_id}"
        days_remaining = (consent_expires_at - dt_util.utcnow()).days
        if days_remaining > CONSENT_WARNING_DAYS:
            # Renewed (reconfigure or reauth reloads the entry with the new
            # expiry), so the warning from the old consent no longer applies.
            persistent_notification.async_dismiss(self.hass, notification_id)
            return
        aspsp_name = self.config_entry.data.get(CONF_ASPSP_NAME, "your bank")
        # Reconfigure lives in the entry's three-dot menu; there is no button on
        # the integration card. The link opens the integration page directly.
        persistent_notification.async_create(
            self.hass,
            message=(
                f"Your {aspsp_name} Enable Banking consent expires in "
                f"{days_remaining} day(s). Open "
                f"[Enable Banking](/config/integrations/integration/{DOMAIN}), "
                f"click the **⋮** menu next to **{self.config_entry.title}** and "
                "choose **Reconfigure** to renew it at your bank before it expires "
                "and balances go stale."
            ),
            title="Enable Banking consent expiring soon",
            notification_id=notification_id,
        )
        self._warned_expiry = True


# ---------------------------------------------------------------------- #
# Cache serialisation helpers                                             #
# ---------------------------------------------------------------------- #


def _balance_from_stored(data: dict[str, Any]) -> AccountBalance | None:
    try:
        # ``stable_id`` may be absent in pre-0.6.5 cache files; such entries
        # get an empty stable_id and are held as legacy (adopted on first poll).
        stable_id = data.get("stable_id", "")
        if not isinstance(stable_id, str):
            stable_id = ""
        return AccountBalance(
            account_id=str(data["account_id"]),
            stable_id=stable_id,
            iban=str(data.get("iban", "")),
            name=str(data.get("name", "")),
            product=data.get("product") if isinstance(data.get("product"), str) else None,
            currency=str(data.get("currency", "EUR")),
            balance=float(data["balance"]),
            balance_type=data.get("balance_type")
            if isinstance(data.get("balance_type"), str)
            else None,
            reference_date=data.get("reference_date")
            if isinstance(data.get("reference_date"), str)
            else None,
            last_polled_at=_parse_iso(data.get("last_polled_at")),
            rate_limited_until=_parse_iso(data.get("rate_limited_until")),
        )
    except (KeyError, TypeError, ValueError):
        _LOGGER.debug("Skipping malformed cached entry: %r", data)
        return None


def _balance_to_stored(ab: AccountBalance) -> dict[str, Any]:
    return {
        "account_id": ab.account_id,
        "stable_id": ab.stable_id,
        "iban": ab.iban,
        "name": ab.name,
        "product": ab.product,
        "currency": ab.currency,
        "balance": ab.balance,
        "balance_type": ab.balance_type,
        "reference_date": ab.reference_date,
        "last_polled_at": ab.last_polled_at.isoformat() if ab.last_polled_at else None,
        "rate_limited_until": ab.rate_limited_until.isoformat() if ab.rate_limited_until else None,
    }


def _health_from_stored(data: dict[str, Any]) -> AccountHealth:
    failures = data.get("consecutive_failures")
    return AccountHealth(
        last_error=str(data.get("last_error", "")),
        consecutive_failures=failures if isinstance(failures, int) else 0,
        failing_since=_parse_iso(data.get("failing_since")),
        failure_error=str(data.get("failure_error", "")),
        iban=str(data.get("iban", "")),
        name=str(data.get("name", "")),
    )


def _health_to_stored(health: AccountHealth) -> dict[str, Any]:
    return {
        "last_error": health.last_error,
        "consecutive_failures": health.consecutive_failures,
        "failing_since": health.failing_since.isoformat() if health.failing_since else None,
        "failure_error": health.failure_error,
        "iban": health.iban,
        "name": health.name,
    }


def _local_date(value: datetime) -> str:
    return str(dt_util.as_local(value).date().isoformat())


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
