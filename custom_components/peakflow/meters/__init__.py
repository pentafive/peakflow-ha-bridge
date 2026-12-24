"""Supported meter families."""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import cmi_protocol, sonmol_protocol
from .base import MeterDriver, MeterReading, ModelInfo
from .cmi import INFO as CMI_INFO
from .cmi import CmiDriver
from .sonmol import INFO as SONMOL_INFO
from .sonmol import SonmolDriver

if TYPE_CHECKING:
    from ..coordinator import PeakFlowCoordinator

DEFAULT_MODEL = SONMOL_INFO.key  # entries created before models existed

_DRIVERS: dict[str, type[MeterDriver]] = {
    SONMOL_INFO.key: SonmolDriver,
    CMI_INFO.key: CmiDriver,
}
MODELS: dict[str, ModelInfo] = {key: cls.info for key, cls in _DRIVERS.items()}

# Errors a driver may raise for a frame it cannot build or understand.
PROTOCOL_ERRORS = (sonmol_protocol.ProtocolError, cmi_protocol.ProtocolError)


def detect(name: str | None, service_uuids: list[str], *, need_service: bool = False) -> ModelInfo | None:
    """Which supported meter an advertisement belongs to, if any.

    `need_service`: also require the family's service UUID where the name alone is a
    pattern other devices could match (used for automatic discovery).
    """
    name = name or ""
    if name.startswith("HCF-") and SONMOL_INFO.service_uuid in service_uuids:
        return SONMOL_INFO
    if cmi_protocol.is_meter_name(name) and (
        not need_service or CMI_INFO.service_uuid in service_uuids
    ):
        return CMI_INFO
    return None


def create_driver(model: str | None, link: PeakFlowCoordinator) -> MeterDriver:
    return _DRIVERS.get(model or DEFAULT_MODEL, SonmolDriver)(link)


__all__ = [
    "DEFAULT_MODEL",
    "MODELS",
    "PROTOCOL_ERRORS",
    "MeterDriver",
    "MeterReading",
    "ModelInfo",
    "create_driver",
    "detect",
]
