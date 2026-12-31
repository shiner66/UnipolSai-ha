"""Test per rinnovo sessione, guasto telematica e notifiche di allarme."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.unipolsai import coordinator as coordinator_module
from custom_components.unipolsai.binary_sensor import UnipolSaiCarMovedSensor
from custom_components.unipolsai.coordinator import UnipolSaiCoordinator
from custom_components.unipolsai.device_tracker import UnipolSaiTracker
from custom_components.unipolsai.sensor import (
    UnipolSaiContractNumberSensor,
    UnipolSaiSpeedSensor,
)

PLATE = "AA111AA"
OUTAGE = {"codice": "401", "messaggio": None, "dettaglio": "Errore nel recupero del token"}


class _Response:
    def __init__(self, status, payload):
        self.status, self._payload = status, payload

    async def __aenter__(self):
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, *, content_type=None):
        if self._payload is None:
            raise ValueError("unexpected character")
        return self._payload


class _Api:
    """Gateway che richiede sia il cookie di sessione sia l'ultimo JWT."""

    def __init__(self):
        self.cookie_jar = {}
        self.logins = 0
        self.login_status = 200
        self.telematics_down = False
        self.contract_down = False
        self.notification_id = "1"

    def post(self, url, *, headers=None, data=None, json=None, **kwargs):
        if url.endswith("/hub/login"):
            self.logins += 1
            if self.login_status != 200:
                return _Response(self.login_status, {})
            self.cookie_jar["session"] = str(self.logins)
            return _Response(200, {"JWT": {"token": f"jwt{self.logins}"}})
        return self._reply(url, headers, None)

    def get(self, url, *, headers=None, params=None, **kwargs):
        return self._reply(url, headers, params)

    def _reply(self, url, headers, params):
        if "session" not in self.cookie_jar:
            return _Response(403, {"errorCode": 403003, "errorMessage": "No credential"})
        if headers["Authorization"] != f"Bearer jwt{self.cookie_jar['session']}":
            return _Response(401, {})
        if "/telematici/" in url:
            if self.telematics_down:
                return _Response(500, OUTAGE)
            body = {"operationResult": {"type": 0}}
            if url.endswith("lastPosition"):
                body["lastPosition"] = {"lat": 40.0, "lon": 14.0, "speed": 0}
            if url.endswith("lastNotifications"):
                body["serviceNotifications"] = [{"id": self.notification_id}]
            return _Response(200, body)
        if self.contract_down:
            return _Response(500, None)
        if url.endswith("/me/polizze"):
            return _Response(200, {"polizze": [{"targaVeicolo": PLATE, "chiaveContratto": "k"}]})
        if "recuperoTitoli" in url:
            return _Response(200, {"listaPolizza": []})
        return _Response(200, {"rispostaTpdData": {"ramo": "030", "polizza": "9"}})


@pytest.fixture
def run(monkeypatch, tmp_path):
    api = _Api()
    monkeypatch.setattr(coordinator_module, "async_create_clientsession", lambda hass: api)

    def runner(scenario):
        async def main():
            from homeassistant.helpers import frame

            hass = HomeAssistant(str(tmp_path))
            frame.async_setup(hass)
            coordinator = UnipolSaiCoordinator(hass, "u", "p", PLATE)
            coordinator._schedule_reverse_geocode = lambda position: None
            await scenario(coordinator, api)

        asyncio.run(main())

    return runner


def test_expired_session_cookie_triggers_a_single_login(run):
    async def scenario(coordinator, api):
        await coordinator.async_refresh()
        assert api.logins == 1
        api.cookie_jar.clear()
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.position_available
        assert api.logins == 2

    run(scenario)


def test_failed_renewal_does_not_repeat_the_password(run):
    async def scenario(coordinator, api):
        await coordinator.async_refresh()
        api.cookie_jar.clear()
        api.login_status = 403
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert api.logins == 2
        api.login_status = 200
        await coordinator.async_refresh()
        assert coordinator.last_update_success

    run(scenario)


def test_telematics_outage_keeps_contract_entities(run):
    async def scenario(coordinator, api):
        entry = SimpleNamespace(entry_id="e")
        contract = UnipolSaiContractNumberSensor(coordinator, entry)
        gps = [
            cls(coordinator, entry)
            for cls in (UnipolSaiSpeedSensor, UnipolSaiTracker, UnipolSaiCarMovedSensor)
        ]
        api.telematics_down = True
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert contract.available and contract.native_value == "030/9"
        assert not any(entity.available for entity in gps)
        assert "Errore nel recupero del token" in coordinator.position_error

        api.telematics_down = False
        await coordinator.async_refresh()
        assert all(entity.available for entity in gps)

        # Un guasto successivo non deve lasciare esposta la vecchia posizione.
        api.telematics_down = True
        await coordinator.async_refresh()
        assert contract.available
        assert not any(entity.available for entity in gps)

    run(scenario)


def test_outage_without_contract_fails_the_update(run):
    async def scenario(coordinator, api):
        api.telematics_down = api.contract_down = True
        with pytest.raises(UpdateFailed, match="HTTP 500"):
            await coordinator._async_update_data()

    run(scenario)


def test_new_alarm_creates_persistent_notification(run, monkeypatch):
    created = []
    monkeypatch.setattr(
        coordinator_module.persistent_notification,
        "async_create",
        lambda hass, message, title=None, notification_id=None: created.append(notification_id),
    )

    async def scenario(coordinator, api):
        await coordinator.async_refresh()
        assert created == []
        api.notification_id = "2"
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert sorted(created) == [
            "unipolsai_car_moved_2",
            "unipolsai_speed_limit_2",
            "unipolsai_target_area_2",
        ]

    run(scenario)
