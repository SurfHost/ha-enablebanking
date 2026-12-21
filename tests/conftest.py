"""Shared fixtures: one bank entry with two accounts, mocked at the HTTP level."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.enablebanking.const import DOMAIN, ENABLE_BANKING_API_URL

IBAN_A = "ES0200730100550123450708"
IBAN_B = "NL91ABNA0417164300"
ASPSP_ERROR = {
    "code": 400,
    "message": "Error interacting with ASPSP",
    "error": "ASPSP_ERROR",
    "detail": None,
}


def balance(amount: str) -> dict[str, Any]:
    return {
        "balances": [
            {"balance_type": "ITAV", "balance_amount": {"amount": amount, "currency": "EUR"}}
        ]
    }


class FakeBank:
    """Serves a session with accounts A and B. Set ``a`` or ``b`` to (status, body)."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        self._mocker = mocker
        self.session_id = "session-1"
        self.a: tuple[int, dict[str, Any]] = (200, balance("10.00"))
        self.b: tuple[int, dict[str, Any]] = (200, balance("20.00"))
        self.session_status = 200
        self.shared = ["uid-a", "uid-b"]

    def balance_calls(self, uid: str) -> int:
        return sum(f"/accounts/{uid}/balances" in str(c[1]) for c in self._mocker.mock_calls)

    def apply(self) -> None:
        self._mocker.clear_requests()
        accounts = {
            "uid-a": {"identification_hash": "hash-a", "account_id": {"iban": IBAN_A}},
            "uid-b": {"identification_hash": "hash-b", "account_id": {"iban": IBAN_B}},
        }
        self._mocker.get(
            f"{ENABLE_BANKING_API_URL}/sessions/{self.session_id}",
            status=self.session_status,
            json={
                "status": "AUTHORIZED",
                "accounts": self.shared,
                "accounts_data": [{"uid": uid, **accounts[uid]} for uid in self.shared],
            },
        )
        for uid, (status, body) in (("uid-a", self.a), ("uid-b", self.b)):
            self._mocker.get(
                f"{ENABLE_BANKING_API_URL}/accounts/{uid}/balances", status=status, json=body
            )


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load custom_components/ from this repository."""


@pytest.fixture
def bank(aioclient_mock: AiohttpClientMocker) -> FakeBank:
    return FakeBank(aioclient_mock)


@pytest.fixture
async def entry(hass: HomeAssistant, bank: FakeBank) -> AsyncGenerator[MockConfigEntry]:
    """A loaded entry that has not polled yet."""
    assert await async_setup_component(hass, "repairs", {})
    # No private key: the JWT is then used as is instead of being renewed.
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Openbank",
        data={
            "jwt": "jwt",
            "session_id": "session-1",
            "aspsp_name": "Openbank",
            "aspsp_country": "NL",
            "psu_type": "personal",
        },
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    yield config_entry
    if config_entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()
