"""De echte iPhone, via pymobiledevice3.

Dit is de ENIGE plek in Ghost die pymobiledevice3 importeert. Als die library
verandert, hoef je alleen hier te kijken.

Gecontroleerd tegen de broncode van pymobiledevice3 11.53.0:
- usbmux.list_devices()                       -> welke toestellen ziet Windows?
- lockdown.create_using_usbmux(autopair=False) -> basisgegevens en "vertrouwd?"
- UserspaceRsdTunnel                           -> tunnel zonder administratorrechten (iOS 17.4+)
- DvtProvider + LocationSimulation             -> set(lat, lon) en clear()

Belangrijk om te weten:
- set() wacht op antwoord van de iPhone. clear() NIET: de library verstuurt
  `stopLocationSimulation` zonder op antwoord te wachten. Daarom stellen we
  na clear() nog een onschuldige vraag over dezelfde verbinding. Komt daar
  antwoord op, dan is het clear-bericht in elk geval aangekomen.
- Er kan maar één tunnel per proces bestaan, dus één iPhone tegelijk.
- Een verbinding kan zomaar wegvallen (kabel, USB-poort, de iPhone zelf). Daarom
  probeert elke opdracht het na een mislukking één keer opnieuw over een verse
  verbinding, voordat hij een fout meldt. Elke herstelpoging komt in het log.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import AsyncExitStack
from typing import Any

from pymobiledevice3 import usbmux
from pymobiledevice3.exceptions import (
    AlreadyMountedError,
    ConnectionFailedToUsbmuxdError,
    InvalidServiceError,
    MuxException,
    PairingDialogResponsePendingError,
    PasscodeRequiredError,
    PasswordRequiredError,
    UserDeniedPairingError,
    UserspaceTunnelUnavailableError,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.amfi import AmfiService
from pymobiledevice3.services.dvt.instruments.device_info import DeviceInfo
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.mobile_image_mounter import (
    MobileImageMounterService,
    auto_mount,
    image_type_for_device,
)

from ghost import hostusb
from ghost.device.base import DeviceError, DeviceStatus, LocationDevice, Problem, ios_supported
from ghost.geo import LatLon

log = logging.getLogger(__name__)

TUNNEL_TIMEOUT_S = 20.0
#: De lijst met toestellen is soms een ogenblik leeg, bijvoorbeeld vlak na het
#: insteken van de kabel. Daarom een paar keer kijken voordat Ghost "niet gevonden" zegt.
FIND_ATTEMPTS = 3
FIND_RETRY_S = 0.5
SERVICE_TIMEOUT_S = 15.0
SET_TIMEOUT_S = 10.0
CONFIRM_TIMEOUT_S = 5.0

_LOCKED_ERRORS = (PasswordRequiredError, PasscodeRequiredError)


class IPhone(LocationDevice):
    def __init__(self) -> None:
        self._lock = asyncio.Lock()  # nooit twee acties tegelijk op de iPhone
        self._serial: str | None = None
        self._stack: AsyncExitStack | None = None
        self._tunnel: Any = None
        self._dvt: Any = None
        self._sim: Any = None
        self._info: Any = None  # alleen gebruikt om na clear() een antwoord uit te lokken
        self.reconnects = 0  #: hoe vaak een opdracht pas lukte na opnieuw verbinden
        self._connected_at: float | None = None

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    async def status(self) -> DeviceStatus:
        status = await self._probe()
        if status.problem is not None:
            return status
        try:
            await self.connect()
        except DeviceError as error:
            status.problem, status.detail = error.problem, error.detail
            if error.problem is Problem.LOCATION_SERVICE_UNAVAILABLE:
                status.tunnel, status.location_service = True, False
            elif error.problem in (Problem.TUNNEL_FAILED, Problem.IOS_TOO_OLD):
                status.tunnel = False
            return status
        status.tunnel = True
        status.location_service = True
        return status

    async def _probe(self) -> DeviceStatus:
        """Alle controles die zonder tunnel kunnen."""
        status = DeviceStatus()
        try:
            device, count = await self._find_usb_device()
        except DeviceError as error:
            status.problem, status.detail = error.problem, error.detail
            status.apple_service = error.problem is not Problem.APPLE_SERVICE_MISSING
            if status.apple_service:
                status.connected = False
            return status
        status.apple_service = True
        status.connected = True
        status.device_count = count

        try:
            lockdown = await create_using_usbmux(serial=device.serial, autopair=False, connection_type="USB")
        except _LOCKED_ERRORS as error:
            status.problem, status.detail = Problem.DEVICE_LOCKED, repr(error)
            return status
        except Exception as error:
            log.exception("Basisverbinding (lockdown) met de iPhone mislukt")
            status.problem, status.detail = Problem.UNKNOWN, repr(error)
            return status

        try:
            status.name = lockdown.all_values.get("DeviceName")
            status.model = lockdown.display_name or lockdown.product_type
            status.ios_version = lockdown.product_version
            status.trusted = bool(lockdown.paired)
            log.info("iPhone gevonden: model=%s iOS=%s vertrouwd=%s", status.model, status.ios_version, status.trusted)
            if not status.trusted:
                status.problem = Problem.NOT_TRUSTED
                return status
            status.ios_supported = ios_supported(status.ios_version)
            if not status.ios_supported:
                status.problem = Problem.IOS_TOO_OLD
                return status
            status.developer_mode = bool(await lockdown.get_developer_mode_status())
            status.ddi_mounted = await self._is_ddi_mounted(lockdown)
            if not status.developer_mode:
                status.problem = Problem.DEVELOPER_MODE_OFF
        except _LOCKED_ERRORS as error:
            status.problem, status.detail = Problem.DEVICE_LOCKED, repr(error)
        except Exception as error:
            log.exception("Status opvragen mislukt")
            status.problem, status.detail = Problem.UNKNOWN, repr(error)
        finally:
            await _close_quietly(lockdown)
        return status

    async def _find_usb_device(self) -> tuple[Any, int]:
        devices: list[Any] = []
        for attempt in range(FIND_ATTEMPTS):
            try:
                devices = await usbmux.list_devices()
            except (ConnectionFailedToUsbmuxdError, MuxException, OSError) as error:
                raise DeviceError(Problem.APPLE_SERVICE_MISSING, repr(error)) from error
            usb_devices = [device for device in devices if device.is_usb]
            if usb_devices:
                if attempt:
                    log.info("iPhone pas gevonden bij poging %d", attempt + 1)
                self._serial = usb_devices[0].serial
                return usb_devices[0], len(usb_devices)
            if attempt + 1 < FIND_ATTEMPTS:
                await asyncio.sleep(FIND_RETRY_S)

        # Niet gevonden. Vraag Windows zelf of er wel een iPhone aan de kabel hangt:
        # dan is de kabel goed en ligt het aan de Apple-service.
        seen = await hostusb.apple_devices_seen_by_windows_cached()
        if seen:
            log.warning("Windows ziet een Apple-toestel dat de Apple-service niet doorgeeft: %s", "; ".join(seen))
            raise DeviceError(Problem.NOT_LISTED, "; ".join(seen))
        detail = "Alleen via wifi zichtbaar; Ghost werkt via de kabel." if devices else ""
        if seen is not None:
            log.info("Windows ziet zelf ook geen iPhone op USB")
        raise DeviceError(Problem.NO_DEVICE, detail)

    @staticmethod
    async def _is_ddi_mounted(lockdown: Any) -> bool | None:
        """True/False, of None als het niet te bepalen was. Alleen ter informatie."""
        try:
            async with MobileImageMounterService(lockdown=lockdown) as mounter:
                return bool(await mounter.is_image_mounted(image_type_for_device(lockdown)))
        except Exception:
            log.info("Kon niet bepalen of het ontwikkelaars-image gemount is", exc_info=True)
            return None

    # ------------------------------------------------------------------
    # Eenmalige stappen
    # ------------------------------------------------------------------

    async def pair(self, timeout: float = 60.0) -> None:
        device, _ = await self._find_usb_device()
        try:
            lockdown = await create_using_usbmux(serial=device.serial, autopair=False, connection_type="USB")
        except _LOCKED_ERRORS as error:
            raise DeviceError(Problem.DEVICE_LOCKED, repr(error)) from error
        try:
            if lockdown.paired:
                return
            await lockdown.pair(timeout=timeout)
        except _LOCKED_ERRORS as error:
            raise DeviceError(Problem.DEVICE_LOCKED, repr(error)) from error
        except PairingDialogResponsePendingError as error:
            raise DeviceError(Problem.NOT_TRUSTED, "Er is niet op tijd op 'Vertrouw' getikt.") from error
        except UserDeniedPairingError as error:
            raise DeviceError(Problem.NOT_TRUSTED, "Op de iPhone is 'Vertrouw niet' gekozen.") from error
        finally:
            await _close_quietly(lockdown)

    async def reveal_developer_mode(self) -> None:
        device, _ = await self._find_usb_device()
        try:
            lockdown = await create_using_usbmux(serial=device.serial, autopair=False, connection_type="USB")
        except _LOCKED_ERRORS as error:
            raise DeviceError(Problem.DEVICE_LOCKED, repr(error)) from error
        try:
            if not lockdown.paired:
                raise DeviceError(Problem.NOT_TRUSTED)
            if await lockdown.get_developer_mode_status():
                log.info("Developer Mode staat al aan; zichtbaar maken is niet nodig")
                return
            answer = await _amfi_reveal(lockdown)
            # Het letterlijke antwoord van de iPhone in het log: dan is bij een probleem
            # te zien wat de iPhone zei (het komt ook in de diagnose).
            log.warning(
                "Schakelaar Developer Mode vrijgeven: iOS %s antwoordde %r", lockdown.product_version, answer
            )
            if not answer.get("success"):
                raise DeviceError(Problem.REVEAL_FAILED, f"antwoord van de iPhone: {answer!r}")
        except DeviceError:
            raise
        except _LOCKED_ERRORS as error:
            raise DeviceError(Problem.DEVICE_LOCKED, repr(error)) from error
        except Exception as error:
            # Vroeger kwam deze fout ongefilterd naar boven: op de pagina gebeurde
            # dan zichtbaar niets. Nu krijgt hij een eigen uitleg.
            log.exception("Schakelaar Developer Mode zichtbaar maken mislukt")
            raise DeviceError(Problem.REVEAL_FAILED, repr(error)) from error
        finally:
            await _close_quietly(lockdown)

    async def mount_ddi(self) -> None:
        # Na het mounten biedt de iPhone nieuwe diensten aan, en die ziet een
        # bestaande verbinding niet. Daarom: oude verbinding dicht, losse tunnel
        # voor het mounten, en daarna maakt connect() een verse.
        await self.close()
        if self._serial is None:
            await self._find_usb_device()
        async with self._lock:
            stack = AsyncExitStack()
            try:
                tunnel = await self._open_tunnel(stack)
                try:
                    await auto_mount(tunnel.rsd)
                except AlreadyMountedError:
                    log.info("Ontwikkelaars-image was al gemount")
                except Exception as error:
                    log.exception("Mounten van het ontwikkelaars-image mislukt")
                    raise DeviceError(Problem.LOCATION_SERVICE_UNAVAILABLE, repr(error)) from error
            finally:
                await _close_stack(stack)

    # ------------------------------------------------------------------
    # Verbinding
    # ------------------------------------------------------------------

    def _is_connected(self) -> bool:
        # De tunnel breekt zichzelf af als de kabel eruit gaat; `rsd` wordt dan None.
        return self._sim is not None and self._tunnel is not None and self._tunnel.rsd is not None

    def connection_alive(self) -> bool:
        return self._is_connected()

    async def connect(self) -> None:
        async with self._lock:
            await self._connect_locked()

    async def _connect_locked(self) -> None:
        if self._is_connected():
            return
        await self._drop_locked()  # ruim een eventuele dode verbinding op
        if self._serial is None:
            await self._find_usb_device()

        stack = AsyncExitStack()
        try:
            tunnel = await self._open_tunnel(stack)
            try:
                dvt = DvtProvider(tunnel.rsd)
                await asyncio.wait_for(stack.enter_async_context(dvt), SERVICE_TIMEOUT_S)
                sim = LocationSimulation(dvt)
                await asyncio.wait_for(stack.enter_async_context(sim), SERVICE_TIMEOUT_S)
            except InvalidServiceError as error:
                raise DeviceError(Problem.LOCATION_SERVICE_UNAVAILABLE, repr(error)) from error
            except Exception as error:
                log.exception("Locatiedienst openen mislukt")
                raise DeviceError(Problem.LOCATION_SERVICE_UNAVAILABLE, repr(error)) from error

            info = None
            try:
                info = DeviceInfo(dvt)
                await asyncio.wait_for(stack.enter_async_context(info), SERVICE_TIMEOUT_S)
            except Exception:
                # Niet erg: dan kunnen we na clear() alleen geen bevestiging vragen.
                log.info("Hulpkanaal voor bevestiging niet beschikbaar", exc_info=True)
                info = None
        except BaseException:
            await _close_stack(stack)
            raise

        self._stack, self._tunnel, self._dvt, self._sim, self._info = stack, tunnel, dvt, sim, info
        self._connected_at = time.monotonic()
        log.info("Verbonden met de locatiedienst van de iPhone")

    async def _open_tunnel(self, stack: AsyncExitStack) -> Any:
        # Laat importeren: dit laadt een complete netwerkstack in Python en is traag.
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

        # remotepairing_fallback=False: iOS 17.0-17.3 geeft dan meteen een
        # duidelijke fout in plaats van een poging via wifi.
        tunnel = UserspaceRsdTunnel(serial=self._serial, autopair=False, remotepairing_fallback=False)
        try:
            await asyncio.wait_for(tunnel.aopen(), TUNNEL_TIMEOUT_S)
        except UserspaceTunnelUnavailableError as error:
            raise DeviceError(Problem.IOS_TOO_OLD, repr(error)) from error
        except _LOCKED_ERRORS as error:
            raise DeviceError(Problem.DEVICE_LOCKED, repr(error)) from error
        except Exception as error:
            log.exception("Tunnel opzetten mislukt")
            raise DeviceError(Problem.TUNNEL_FAILED, repr(error)) from error
        stack.push_async_callback(tunnel.aclose)
        return tunnel

    async def close(self) -> None:
        async with self._lock:
            await self._drop_locked()

    async def _drop_locked(self) -> None:
        stack, self._stack = self._stack, None
        self._tunnel = self._dvt = self._sim = self._info = None
        if stack is not None:
            if self._connected_at is not None:
                log.info("Verbinding gesloten na %.0f seconden", time.monotonic() - self._connected_at)
            self._connected_at = None
            await _close_stack(stack)

    # ------------------------------------------------------------------
    # Locatie
    # ------------------------------------------------------------------

    async def set_location(self, point: LatLon) -> None:
        async with self._lock:
            await self._send_with_retry("Locatie zetten", lambda: self._sim.set(point.lat, point.lon))

    async def clear_location(self) -> bool:
        async with self._lock:
            await self._send_with_retry("Echte locatie terugvragen", lambda: self._sim.clear())
            return await self._confirm_delivery()

    async def _send_with_retry(self, what: str, send: Any) -> None:
        """Stuur een opdracht. Mislukt het, dan één keer opnieuw over een verse verbinding.

        Een verbinding kan stilletjes dood zijn gegaan sinds de vorige opdracht.
        Dat merk je pas als je hem gebruikt. In plaats van meteen op te geven,
        bouwt Ghost dan een nieuwe verbinding op en probeert het nog één keer.
        """
        was_connected = self._is_connected()
        try:
            await self._connect_locked()
            await asyncio.wait_for(send(), SET_TIMEOUT_S)
            return
        except DeviceError as error:
            # Verbinden zelf lukte niet. Was er geen verbinding, dan is opnieuw proberen zinloos.
            if not was_connected:
                raise
            first_error: Exception = error
        except Exception as error:
            first_error = error
        log.warning("%s mislukt (%r); nieuwe poging over een verse verbinding", what, first_error)
        await self._drop_locked()

        started = time.monotonic()
        try:
            await self._connect_locked()
            await asyncio.wait_for(send(), SET_TIMEOUT_S)
        except DeviceError:
            log.error("%s: opnieuw verbinden mislukt", what)
            await self._drop_locked()
            raise
        except Exception as error:
            log.exception("%s mislukt, ook over een verse verbinding", what)
            await self._drop_locked()
            raise DeviceError(Problem.CONNECTION_LOST, repr(error)) from error
        self.reconnects += 1
        log.warning(
            "%s gelukt na opnieuw verbinden (%.1f s; herstel nummer %d deze sessie)",
            what,
            time.monotonic() - started,
            self.reconnects,
        )

    async def _confirm_delivery(self) -> bool:
        """Lok een antwoord uit over dezelfde verbinding als het clear-bericht.

        Berichten over één verbinding komen in volgorde aan. Krijgen we antwoord
        op deze latere vraag, dan is het eerdere clear-bericht dus afgeleverd.
        """
        if self._info is None:
            return False
        try:
            await asyncio.wait_for(self._info.service.mach_time_info(), CONFIRM_TIMEOUT_S)
        except Exception:
            log.warning("Geen bevestiging van de iPhone na het clear-verzoek", exc_info=True)
            return False
        return True


async def _amfi_reveal(lockdown: Any) -> dict[str, Any]:
    """Vraag de iPhone de schakelaar Developer Mode te tonen en geef zijn letterlijke antwoord terug.

    Dit is wat `AmfiService.reveal_developer_mode_option_in_ui()` van
    pymobiledevice3 doet, maar die gooit het antwoord weg. Wij bewaren het,
    zodat in het log staat wat de iPhone precies zei.
    """
    async with await lockdown.start_lockdown_service(AmfiService.SERVICE_NAME) as service:
        answer = await service.send_recv_plist({"action": AmfiService.DEVELOPER_MODE_REVEAL})
    return dict(answer) if isinstance(answer, dict) else {"antwoord": answer}


async def _close_quietly(lockdown: Any) -> None:
    try:
        await lockdown.close()
    except Exception:
        log.debug("Sluiten van de basisverbinding gaf een fout", exc_info=True)


async def _close_stack(stack: AsyncExitStack) -> None:
    try:
        await stack.aclose()
    except Exception:
        log.info("Verbinding sluiten gaf een fout", exc_info=True)
