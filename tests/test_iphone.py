"""Tests voor de vertaling van iPhone-situaties naar begrijpelijke problemen.

Er is hier geen echte iPhone: de functies van pymobiledevice3 zijn vervangen
door nagemaakte versies. Zo testen we ONZE logica (welke fout hoort bij welk
probleem), niet de library zelf. Of het met een echt toestel werkt, test je
met de handmatige checklist.
"""

from types import SimpleNamespace

import pytest
from pymobiledevice3.exceptions import (
    ConnectionFailedToUsbmuxdError,
    InvalidServiceError,
    PasswordRequiredError,
    UserspaceTunnelUnavailableError,
)

from ghost.device import iphone as iphone_module
from ghost.device.base import DeviceError, Problem
from ghost.device.iphone import IPhone
from ghost.geo import LatLon


class NepLockdown:
    """Doet zich voor als de basisverbinding met een iPhone."""

    def __init__(self, *, paired=True, version="27.0", developer_mode=True):
        self.paired = paired
        self.product_version = version
        self.product_type = "iPhone17,1"
        self.display_name = "iPhone 16 Pro"
        self.all_values = {"DeviceName": "Test-iPhone"}
        self._developer_mode = developer_mode
        self.closed = False

    async def get_developer_mode_status(self):
        return self._developer_mode

    async def close(self):
        self.closed = True


def nep_usb(serial="00008140-000000000000001E"):
    return SimpleNamespace(serial=serial, is_usb=True)


@pytest.fixture
def toestel(monkeypatch):
    """Een IPhone waarvan de buitenwereld is nagemaakt: één iPhone aan de kabel, alles in orde."""
    state = SimpleNamespace(devices=[nep_usb()], lockdown=NepLockdown())

    async def list_devices():
        if isinstance(state.devices, Exception):
            raise state.devices
        return state.devices

    async def create_using_usbmux(**kwargs):
        if isinstance(state.lockdown, Exception):
            raise state.lockdown
        return state.lockdown

    async def ddi_mounted(lockdown):
        return True

    monkeypatch.setattr(iphone_module.usbmux, "list_devices", list_devices)
    monkeypatch.setattr(iphone_module, "create_using_usbmux", create_using_usbmux)
    monkeypatch.setattr(IPhone, "_is_ddi_mounted", staticmethod(ddi_mounted))
    phone = IPhone()
    phone.state = state
    return phone


async def test_apple_service_ontbreekt(toestel):
    toestel.state.devices = ConnectionFailedToUsbmuxdError()
    status = await toestel._probe()
    assert status.problem is Problem.APPLE_SERVICE_MISSING
    assert status.apple_service is False


async def test_geen_iphone_aan_de_kabel(toestel):
    toestel.state.devices = []
    status = await toestel._probe()
    assert status.problem is Problem.NO_DEVICE
    assert status.apple_service is True


async def test_iphone_alleen_via_wifi_telt_niet(toestel):
    toestel.state.devices = [SimpleNamespace(serial="x", is_usb=False)]
    status = await toestel._probe()
    assert status.problem is Problem.NO_DEVICE
    assert "wifi" in status.detail


async def test_vergrendelde_iphone(toestel):
    toestel.state.lockdown = PasswordRequiredError()
    status = await toestel._probe()
    assert status.problem is Problem.DEVICE_LOCKED


async def test_niet_vertrouwd(toestel):
    toestel.state.lockdown = NepLockdown(paired=False)
    status = await toestel._probe()
    assert status.problem is Problem.NOT_TRUSTED
    assert status.trusted is False
    assert toestel.state.lockdown.closed


@pytest.mark.parametrize("versie", ["16.7.2", "17.0", "17.3.1"])
async def test_te_oude_ios(toestel, versie):
    toestel.state.lockdown = NepLockdown(version=versie)
    status = await toestel._probe()
    assert status.problem is Problem.IOS_TOO_OLD


@pytest.mark.parametrize("versie", ["17.4", "17.4.1", "18.0", "26.2", "27.0"])
async def test_ondersteunde_ios(toestel, versie):
    toestel.state.lockdown = NepLockdown(version=versie)
    status = await toestel._probe()
    assert status.problem is None
    assert status.ios_supported is True
    assert status.name == "Test-iPhone"
    assert status.model == "iPhone 16 Pro"


async def test_developer_mode_uit(toestel):
    toestel.state.lockdown = NepLockdown(developer_mode=False)
    status = await toestel._probe()
    assert status.problem is Problem.DEVELOPER_MODE_OFF
    assert status.developer_mode is False


async def test_onbekende_fout_wordt_gemeld_en_niet_doorgegooid(toestel):
    toestel.state.lockdown = RuntimeError("iets vreemds")
    status = await toestel._probe()
    assert status.problem is Problem.UNKNOWN
    assert "iets vreemds" in status.detail


# --- tunnel en locatiedienst ------------------------------------------------


class NepTunnel:
    def __init__(self, fout=None):
        self.rsd = None
        self.fout = fout
        self.closed = False

    async def aopen(self):
        if self.fout is not None:
            raise self.fout
        self.rsd = object()
        return self.rsd

    async def aclose(self):
        self.closed = True
        self.rsd = None


class NepSimulatie:
    def __init__(self):
        self.calls = []

    async def set(self, lat, lon):
        self.calls.append(("set", lat, lon))

    async def clear(self):
        self.calls.append(("clear",))


def verbind(toestel, tunnel, *, bevestiging=True):
    """Zet een toestel in de toestand 'verbonden', zonder echte tunnel."""
    sim = NepSimulatie()

    async def mach_time_info():
        if not bevestiging:
            raise TimeoutError
        return {}

    async def connect_locked():
        if toestel._sim is None:
            toestel._tunnel, toestel._sim = tunnel, sim
            toestel._info = SimpleNamespace(service=SimpleNamespace(mach_time_info=mach_time_info))

    toestel._connect_locked = connect_locked
    return sim


async def test_te_oude_ios_bij_de_tunnel(toestel, monkeypatch):
    tunnel = NepTunnel(fout=UserspaceTunnelUnavailableError("geen CoreDeviceProxy"))
    monkeypatch.setattr("pymobiledevice3.remote.userspace_tunnel.UserspaceRsdTunnel", lambda **kwargs: tunnel)
    status = await toestel.status()
    assert status.problem is Problem.IOS_TOO_OLD
    assert status.tunnel is False


async def test_tunnel_mislukt(toestel, monkeypatch):
    tunnel = NepTunnel(fout=OSError("kabel los"))
    monkeypatch.setattr("pymobiledevice3.remote.userspace_tunnel.UserspaceRsdTunnel", lambda **kwargs: tunnel)
    status = await toestel.status()
    assert status.problem is Problem.TUNNEL_FAILED
    assert status.location_service is None


async def test_locatiedienst_ontbreekt_sluit_de_tunnel_weer(toestel, monkeypatch):
    tunnel = NepTunnel()
    monkeypatch.setattr("pymobiledevice3.remote.userspace_tunnel.UserspaceRsdTunnel", lambda **kwargs: tunnel)

    def dvt_zonder_dienst(rsd):
        raise InvalidServiceError("The device does not offer the service.", "udid", "27.0")

    monkeypatch.setattr(iphone_module, "DvtProvider", dvt_zonder_dienst)
    status = await toestel.status()
    assert status.problem is Problem.LOCATION_SERVICE_UNAVAILABLE
    assert status.tunnel is True
    assert status.location_service is False
    assert tunnel.closed


async def test_set_en_clear_geven_de_juiste_opdrachten(toestel):
    sim = verbind(toestel, NepTunnel())
    await toestel.set_location(LatLon(52.3676, 4.9041))
    assert await toestel.clear_location() is True
    assert sim.calls == [("set", 52.3676, 4.9041), ("clear",)]


async def test_clear_zonder_bevestiging_geeft_false_maar_geen_fout(toestel):
    sim = verbind(toestel, NepTunnel(), bevestiging=False)
    assert await toestel.clear_location() is False
    assert sim.calls == [("clear",)]


async def test_fout_bij_set_wordt_verbinding_verbroken(toestel):
    sim = verbind(toestel, NepTunnel())

    async def kapot(lat, lon):
        raise ConnectionResetError("weg")

    sim.set = kapot
    with pytest.raises(DeviceError) as fout:
        await toestel.set_location(LatLon(1, 2))
    assert fout.value.problem is Problem.CONNECTION_LOST
    assert toestel._sim is None  # de volgende actie bouwt een verse verbinding op


async def test_verbinding_leeft_tot_de_tunnel_wegvalt(toestel):
    """De bewaking kijkt elke seconde of de kabel er nog in zit, zonder iets naar de iPhone te sturen."""
    assert toestel.connection_alive() is False  # nog niet verbonden
    tunnel = NepTunnel()
    verbind(toestel, tunnel)
    tunnel.rsd = object()
    await toestel.connect()
    assert toestel.connection_alive() is True
    tunnel.rsd = None  # dit doet pymobiledevice3 zelf als de kabel eruit gaat
    assert toestel.connection_alive() is False


# --- zelfherstel en "Windows ziet hem wel" -----------------------------------


@pytest.fixture(autouse=True)
def geen_wachttijd_bij_zoeken(monkeypatch):
    monkeypatch.setattr(iphone_module, "FIND_RETRY_S", 0)

    async def windows_weet_het_niet():
        return None

    monkeypatch.setattr(iphone_module.hostusb, "apple_devices_seen_by_windows_cached", windows_weet_het_niet)


async def test_iphone_die_even_niet_in_de_lijst_staat_wordt_bij_een_volgende_poging_gevonden(toestel, monkeypatch):
    antwoorden = [[], [nep_usb()]]

    async def list_devices():
        return antwoorden.pop(0)

    monkeypatch.setattr(iphone_module.usbmux, "list_devices", list_devices)
    status = await toestel._probe()
    assert status.problem is None
    assert status.connected is True


async def test_windows_ziet_de_iphone_maar_de_apple_service_niet(toestel, monkeypatch):
    toestel.state.devices = []

    async def windows_ziet_hem():
        return ["Apple Mobile Device USB Composite Device | USB | OK"]

    monkeypatch.setattr(iphone_module.hostusb, "apple_devices_seen_by_windows_cached", windows_ziet_hem)
    status = await toestel._probe()
    assert status.problem is Problem.NOT_LISTED
    assert status.apple_service is True
    assert status.connected is False


async def test_windows_ziet_ook_niets_dan_is_het_gewoon_geen_iphone(toestel, monkeypatch):
    toestel.state.devices = []

    async def windows_ziet_niets():
        return []

    monkeypatch.setattr(iphone_module.hostusb, "apple_devices_seen_by_windows_cached", windows_ziet_niets)
    status = await toestel._probe()
    assert status.problem is Problem.NO_DEVICE


async def test_dode_verbinding_wordt_bij_het_zetten_vanzelf_vervangen(toestel):
    """De verbinding lijkt goed maar is stuk: de eerste poging mislukt, de tweede lukt over een verse verbinding."""
    verbindingen = []

    async def connect_locked():
        if toestel._sim is None:
            sim = NepSimulatie()
            if not verbindingen:  # alleen de eerste verbinding is stuk

                async def kapot(lat, lon):
                    raise ConnectionResetError("verbinding weg")

                sim.set = kapot
            verbindingen.append(sim)
            toestel._tunnel, toestel._sim = NepTunnel(), sim
            toestel._tunnel.rsd = object()

    toestel._connect_locked = connect_locked
    await toestel.connect()
    await toestel.set_location(LatLon(52.0, 5.0))
    assert len(verbindingen) == 2
    assert verbindingen[1].calls == [("set", 52.0, 5.0)]
    assert toestel.reconnects == 1


async def test_dode_verbinding_wordt_ook_bij_het_terugvragen_vervangen(toestel):
    """Het belangrijkste moment om niet op te geven: de echte locatie terugvragen."""
    verbindingen = []

    async def connect_locked():
        if toestel._sim is None:
            sim = NepSimulatie()
            if not verbindingen:

                async def kapot():
                    raise ConnectionResetError("verbinding weg")

                sim.clear = kapot
            verbindingen.append(sim)
            toestel._tunnel, toestel._sim = NepTunnel(), sim
            toestel._tunnel.rsd = object()

    toestel._connect_locked = connect_locked
    await toestel.connect()
    await toestel.clear_location()
    assert verbindingen[1].calls == [("clear",)]
    assert toestel.reconnects == 1


async def test_zonder_iphone_wordt_er_niet_eindeloos_opnieuw_geprobeerd(toestel):
    pogingen = []

    async def connect_locked():
        pogingen.append(1)
        raise DeviceError(Problem.NO_DEVICE)

    toestel._connect_locked = connect_locked
    with pytest.raises(DeviceError) as fout:
        await toestel.set_location(LatLon(1, 2))
    assert fout.value.problem is Problem.NO_DEVICE
    assert len(pogingen) == 1



# --- Developer Mode zichtbaar maken --------------------------------------


class NepAmfi:
    antwoord = {"success": True}  # wat de iPhone terugzegt; of een fout om te gooien
    aanroepen = 0


@pytest.fixture
def amfi(monkeypatch):
    NepAmfi.antwoord, NepAmfi.aanroepen = {"success": True}, 0

    async def nep_reveal(lockdown):
        NepAmfi.aanroepen += 1
        if isinstance(NepAmfi.antwoord, BaseException):
            raise NepAmfi.antwoord
        return NepAmfi.antwoord

    monkeypatch.setattr(iphone_module, "_amfi_reveal", nep_reveal)
    return NepAmfi


async def test_zichtbaar_maken_vraagt_het_aan_de_iphone(toestel, amfi):
    toestel.state.lockdown = NepLockdown(developer_mode=False)
    await toestel.reveal_developer_mode()
    assert amfi.aanroepen == 1
    assert toestel.state.lockdown.closed


async def test_zichtbaar_maken_slaat_over_als_developer_mode_al_aan_staat(toestel, amfi):
    toestel.state.lockdown = NepLockdown(developer_mode=True)
    await toestel.reveal_developer_mode()
    assert amfi.aanroepen == 0


async def test_iphone_weigert_zichtbaar_maken_wordt_een_begrijpelijk_probleem(toestel, amfi):
    from pymobiledevice3.exceptions import PyMobileDevice3Exception

    toestel.state.lockdown = NepLockdown(developer_mode=False)
    amfi.antwoord = PyMobileDevice3Exception("The device did not reveal the Developer Mode setting: {}")
    with pytest.raises(DeviceError) as fout:
        await toestel.reveal_developer_mode()
    assert fout.value.problem is Problem.REVEAL_FAILED
    assert toestel.state.lockdown.closed


async def test_zichtbaar_maken_met_vergrendelde_iphone(toestel, amfi):
    toestel.state.lockdown = NepLockdown(developer_mode=False)
    amfi.antwoord = PasswordRequiredError()
    with pytest.raises(DeviceError) as fout:
        await toestel.reveal_developer_mode()
    assert fout.value.problem is Problem.DEVICE_LOCKED


async def test_zichtbaar_maken_zonder_vertrouwen(toestel, amfi):
    toestel.state.lockdown = NepLockdown(paired=False, developer_mode=False)
    with pytest.raises(DeviceError) as fout:
        await toestel.reveal_developer_mode()
    assert fout.value.problem is Problem.NOT_TRUSTED
    assert amfi.aanroepen == 0



async def test_iphone_antwoordt_zonder_success_wordt_een_begrijpelijk_probleem(toestel, amfi, caplog):
    toestel.state.lockdown = NepLockdown(developer_mode=False)
    amfi.antwoord = {"Error": "iets nieuws in iOS"}
    with pytest.raises(DeviceError) as fout:
        await toestel.reveal_developer_mode()
    assert fout.value.problem is Problem.REVEAL_FAILED
    assert "iets nieuws in iOS" in fout.value.detail


async def test_antwoord_van_de_iphone_komt_in_het_log(toestel, amfi, caplog):
    import logging

    toestel.state.lockdown = NepLockdown(developer_mode=False)
    with caplog.at_level(logging.WARNING, logger="ghost.device.iphone"):
        await toestel.reveal_developer_mode()
    assert "antwoordde {'success': True}" in caplog.text
    assert "iOS 27.0" in caplog.text


async def test_echte_aanvraag_gebruikt_de_juiste_dienst_en_actie():
    """Controleer tegen pymobiledevice3 dat we precies hetzelfde vragen als de library zelf."""
    from pymobiledevice3.services.amfi import AmfiService

    verzonden = {}

    class NepDienst:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *fout):
            return None

        async def send_recv_plist(self, data):
            verzonden["data"] = data
            return {"success": True}

    class Lockdown:
        async def start_lockdown_service(self, naam):
            verzonden["dienst"] = naam
            return NepDienst()

    antwoord = await iphone_module._amfi_reveal(Lockdown())
    assert antwoord == {"success": True}
    assert verzonden == {"dienst": "com.apple.amfi.lockdown", "data": {"action": 0}}
    assert AmfiService.SERVICE_NAME == "com.apple.amfi.lockdown"
    assert AmfiService.DEVELOPER_MODE_REVEAL == 0
