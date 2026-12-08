"""The single point of contact with fprime-gds, which does all frame and packet handling.

fprime-gds is an optional dependency (``pip install fprime-link-emulator[framing]``):
raw mode works without it.
"""

from __future__ import annotations

from typing import Any

from .errors import ConfigError

_PREFIX = "FW_PACKET_"


def _need(module: str) -> Any:
    import importlib

    try:
        return importlib.import_module(module)
    except ImportError as error:
        raise ConfigError(
            "frame awareness and packet-type names need fprime-gds: "
            f"pip install 'fprime-link-emulator[framing]' ({error})"
        ) from None


def _config_manager() -> Any:
    return _need("fprime_gds.common.utils.config_manager").ConfigManager()


def load_dictionary(path: str) -> None:
    """Load a deployment dictionary so packet types and ComCfg constants match the FSW."""
    dictionaries = _need("fprime_gds.common.models.dictionaries").Dictionaries
    try:
        dictionaries.load_dictionaries_into_config(path)
    except Exception as error:
        raise ConfigError(f"dictionary: cannot load {path}: {error}") from None


def packet_types() -> dict[str, int]:
    """Packet-type names and values from the fprime-gds ``ComCfg.Apid`` enumeration."""
    members = _config_manager().get_type("ComCfg.Apid").ENUM_DICT
    return {name.removeprefix(_PREFIX): value for name, value in members.items()}


def packet_type_name(ptype: int) -> str:
    try:
        for name, value in packet_types().items():
            if value == ptype:
                return name
    except ConfigError:
        pass
    return f"0x{ptype:X}"


def fprime_framer() -> Any:
    return _need("fprime_gds.common.communication.framing").FpFramerDeframer()


def space_data_link_framer(spacecraft_id: int, virtual_channel_id: int, frame_size: int) -> Any:
    module = _need("fprime_gds.common.communication.ccsds.space_data_link")
    return module.SpaceDataLinkFramerDeframer(spacecraft_id, virtual_channel_id, frame_size)


def space_packet_splitter() -> Any:
    module = _need("fprime_gds.common.communication.ccsds.space_packet_splitter")
    return module.SpacePacketSplitterFramerDeframer()


def descriptor_types(packet: bytes) -> tuple[int, ...]:
    """Packet type of an F Prime packet, read with the fprime-gds descriptor type."""
    descriptor = _config_manager().get_type("FwPacketDescriptorType")()
    if len(packet) < descriptor.getSize():
        return ()
    descriptor.deserialize(packet, 0)
    return (descriptor.val,)


def space_packet_types(splitter: Any, packets: bytes) -> tuple[int, ...]:
    """APIDs of the space packets fprime-gds splits out of ``packets``, in order."""
    header = _need("spacepackets.ccsds.spacepacket").SpacePacketHeader
    whole, _, _ = splitter.deframe_all(packets, True)
    return tuple(header.unpack(packet).apid for packet in whole)
