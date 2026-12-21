"""Per-account API errors: isolation, attributes, logging and the repair issue."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.enablebanking.api import EnableBankingClient
from custom_components.enablebanking.const import DOMAIN
from custom_components.enablebanking.entity import account_unique_id
from custom_components.enablebanking.errors import EnableBankingAPIError, EnableBankingASPSPError

from .conftest import ASPSP_ERROR, IBAN_A, FakeBank, balance

LOGGER = "custom_components.enablebanking.coordinator"


async def poll(hass: HomeAssistant, entry: MockConfigEntry, bank: FakeBank) -> None:
    bank.apply()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def entity_id(hass: HomeAssistant, entry: MockConfigEntry, stable_id: str) -> str | None:
    # By unique id: how the entity id is put together differs between HA releases.
    unique_id = account_unique_id(entry.entry_id, stable_id, "balance")
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)


def state(hass: HomeAssistant, entry: MockConfigEntry, stable_id: str) -> State:
    sensor = entity_id(hass, entry, stable_id)
    assert sensor is not None
    result = hass.states.get(sensor)
    assert result is not None
    return result


def issues(hass: HomeAssistant) -> list[ir.IssueEntry]:
    return [i for i in ir.async_get(hass).issues.values() if i.domain == DOMAIN and i.active]


def coordinator_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (ASPSP_ERROR, EnableBankingASPSPError),
        ({"code": 400, "error": "WRONG_REQUEST_PARAMETERS"}, EnableBankingAPIError),
        ({"code": 400, "message": "mentions ASPSP_ERROR only"}, EnableBankingAPIError),
    ],
)
async def test_error_class(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry, body: dict, expected: type
) -> None:
    bank.a = (400, body)
    bank.apply()
    client: EnableBankingClient = entry.runtime_data.client
    with pytest.raises(EnableBankingAPIError) as err:
        await client.async_get_account_balances("uid-a")
    assert type(err.value) is expected


async def test_one_account_fails_others_keep_working(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    first = dt_util.utcnow()
    await poll(hass, entry, bank)
    assert state(hass, entry, "hash-a").attributes["last_error"] == ""
    assert state(hass, entry, "hash-a").attributes["last_success_at"] == first.isoformat()

    freezer.tick(timedelta(hours=4))
    second = dt_util.utcnow()
    bank.a = (400, ASPSP_ERROR)
    bank.b = (200, balance("25.00"))
    await poll(hass, entry, bank)

    failing = state(hass, entry, "hash-a")
    assert failing.state == "10.0"
    assert failing.attributes["last_error"] == "aspsp_error"
    assert failing.attributes["last_success_at"] == first.isoformat()
    working = state(hass, entry, "hash-b")
    assert working.state == "25.0"
    assert working.attributes["last_error"] == ""
    assert working.attributes["last_success_at"] == second.isoformat()


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ((400, {"code": 400, "error": "WRONG_REQUEST_PARAMETERS"}), "api"),
        ((200, {"balances": []}), "no_balance"),
        ((200, balance("not a number")), "no_balance"),
        ((429, {"code": 429, "error": "ASPSP_RATE_LIMIT_EXCEEDED"}), "rate_limited"),
    ],
)
async def test_other_account_errors(
    hass: HomeAssistant,
    bank: FakeBank,
    entry: MockConfigEntry,
    response: tuple[int, dict],
    error: str,
) -> None:
    await poll(hass, entry, bank)
    bank.a = response
    await poll(hass, entry, bank)
    assert state(hass, entry, "hash-a").state == "10.0"
    assert state(hass, entry, "hash-a").attributes["last_error"] == error
    assert state(hass, entry, "hash-b").attributes["last_error"] == ""


async def test_failure_of_whole_poll_wins(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry
) -> None:
    await poll(hass, entry, bank)
    bank.session_status = 500
    await poll(hass, entry, bank)
    assert state(hass, entry, "hash-a").attributes["last_error"] == "api"
    assert state(hass, entry, "hash-b").attributes["last_error"] == "api"
    assert not entry.runtime_data._health


async def test_issue_after_three_polls_and_cleared_on_success(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry
) -> None:
    await poll(hass, entry, bank)
    bank.a = (400, ASPSP_ERROR)
    await poll(hass, entry, bank)
    await poll(hass, entry, bank)
    assert not issues(hass)

    await poll(hass, entry, bank)
    (issue,) = issues(hass)
    assert issue.is_fixable
    assert issue.translation_key == "account_refused"
    assert issue.translation_placeholders == {
        "aspsp_name": "Openbank",
        "account": IBAN_A,
        "since": dt_util.now().date().isoformat(),
        "error": "aspsp_error",
    }

    bank.a = (200, balance("11.00"))
    await poll(hass, entry, bank)
    assert not issues(hass)
    assert state(hass, entry, "hash-a").state == "11.0"
    assert state(hass, entry, "hash-a").attributes["last_error"] == ""


async def test_issue_after_a_day(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    bank.a = (400, {"code": 400, "error": "WRONG_REQUEST_PARAMETERS"})
    await poll(hass, entry, bank)
    freezer.tick(timedelta(hours=25))
    await poll(hass, entry, bank)
    # Also covers an account that never delivered a balance, so has no sensor.
    assert entity_id(hass, entry, "hash-a") is None
    (issue,) = issues(hass)
    assert issue.translation_key == "account_failing"


async def test_issue_and_count_survive_reload(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry
) -> None:
    bank.a = (400, ASPSP_ERROR)
    for _ in range(3):
        await poll(hass, entry, bank)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not issues(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert len(issues(hass)) == 1


async def test_relink_resets_issue(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry
) -> None:
    bank.a = (400, ASPSP_ERROR)
    for _ in range(3):
        await poll(hass, entry, bank)
    # What the end of the reconfigure flow does.
    hass.config_entries.async_update_entry(entry, data={**entry.data, "session_id": "session-2"})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not issues(hass)

    bank.session_id = "session-2"
    await poll(hass, entry, bank)
    assert not issues(hass)


async def test_account_no_longer_shared_clears_issue(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry
) -> None:
    bank.a = (400, ASPSP_ERROR)
    for _ in range(3):
        await poll(hass, entry, bank)
    assert issues(hass)
    bank.shared = ["uid-b"]
    await poll(hass, entry, bank)
    assert not issues(hass)


async def test_fix_flow_starts_reconfigure(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry
) -> None:
    bank.a = (400, ASPSP_ERROR)
    for _ in range(3):
        await poll(hass, entry, bank)
    (issue,) = issues(hass)

    manager = repairs_flow_manager(hass)
    assert manager is not None
    result = await manager.async_init(DOMAIN, context={"issue_id": issue.issue_id})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"] == issue.translation_placeholders

    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure"
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert result["next_flow"] == ("config_flow", flow["flow_id"])
    assert flow["context"]["source"] == "reconfigure"
    assert flow["context"]["entry_id"] == entry.entry_id
    # Still there: only a working account or a new link removes it.
    assert issues(hass) == [issue]


async def test_rate_limit_back_off(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry, freezer: FrozenDateTimeFactory
) -> None:
    first = dt_util.utcnow()
    await poll(hass, entry, bank)
    freezer.tick(timedelta(hours=4))
    bank.a = (429, {"code": 429, "error": "ASPSP_RATE_LIMIT_EXCEEDED"})
    await poll(hass, entry, bank)
    freezer.tick(timedelta(hours=1))
    for _ in range(3):
        await poll(hass, entry, bank)
        assert bank.balance_calls("uid-a") == 0
    # A skipped poll is not a success, and rate limits never raise an issue.
    assert state(hass, entry, "hash-a").attributes["last_success_at"] == first.isoformat()
    assert state(hass, entry, "hash-a").attributes["last_error"] == "rate_limited"
    assert not issues(hass)

    freezer.tick(timedelta(hours=4))
    bank.a = (200, balance("12.00"))
    await poll(hass, entry, bank)
    assert state(hass, entry, "hash-a").state == "12.0"
    assert state(hass, entry, "hash-a").attributes["last_error"] == ""


async def test_log_only_on_change(
    hass: HomeAssistant,
    bank: FakeBank,
    entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await poll(hass, entry, bank)
    caplog.clear()
    bank.a = (400, ASPSP_ERROR)
    await poll(hass, entry, bank)
    (message,) = coordinator_warnings(caplog)
    assert "Openbank account ES02…0708" in message
    assert IBAN_A not in message
    assert "1 poll(s) in a row" in message
    assert dt_util.now().date().isoformat() in message

    await poll(hass, entry, bank)
    assert len(coordinator_warnings(caplog)) == 1

    bank.a = (400, {"code": 400, "error": "WRONG_REQUEST_PARAMETERS"})
    await poll(hass, entry, bank)
    assert len(coordinator_warnings(caplog)) == 2


async def test_cached_token_name_is_replaced_without_changing_ids(
    hass: HomeAssistant, bank: FakeBank, entry: MockConfigEntry
) -> None:
    await poll(hass, entry, bank)
    before = entity_id(hass, entry, "hash-a")
    assert before is not None
    # sha256("hash-a")[:8], what older versions stored when the IBAN was unknown.
    entry.runtime_data.cached_account("hash-a").name = "40007506"
    bank.a = (400, ASPSP_ERROR)
    await poll(hass, entry, bank)
    assert state(hass, entry, "hash-a").attributes["account_name"] == "Openbank ES02…0708"
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entity_id(hass, entry, "hash-a") == before
    assert len(er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)) == 2
