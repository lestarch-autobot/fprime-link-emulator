"""Test traffic. Frames are built by fprime-gds wherever it has a framer.

fprime-gds frames TC but not TM (it only receives TM), so the TM frame is laid out here.
"""

import struct

from fprime_gds.common.communication.ccsds.space_data_link import SpaceDataLinkFramerDeframer
from fprime_gds.common.communication.framing import FpFramerDeframer
from spacepackets.ccsds.spacepacket import PacketType, SpacePacketHeader

IDLE_APID = 0x7FF
FHP_NO_PACKET_START = 0x7FF
crc16 = SpaceDataLinkFramerDeframer.CCITT_CRC_FUNCTION


def build_frame(payload: bytes) -> bytes:
    return FpFramerDeframer().frame(payload)


def fprime_frame(ptype: int, body: bytes = b"abc") -> bytes:
    return build_frame(struct.pack(">H", ptype) + body)


def build_space_packet(apid: int, data: bytes) -> bytes:
    header = SpacePacketHeader(
        packet_type=PacketType.TM, apid=apid, seq_count=0, data_len=len(data) - 1
    )
    return bytes(header.pack()) + data


def build_tm_frame(
    packets: bytes,
    frame_size: int = 1024,
    spacecraft_id: int = 0x44,
    virtual_channel_id: int = 1,
    count: int = 0,
    first_header: int = 0,
) -> bytes:
    """TM transfer frame whose data field is ``packets`` padded with an idle packet."""
    room = frame_size - 6 - 2 - len(packets)
    assert room == 0 or room > 6, "packets do not fit the frame with room for an idle packet"
    if room:
        packets += build_space_packet(IDLE_APID, bytes(room - 6))
    identification = (spacecraft_id & 0x3FF) << 4 | (virtual_channel_id & 0x7) << 1
    body = struct.pack(">HBBH", identification, 0, count, 0x4000 | first_header) + packets
    return body + struct.pack(">H", crc16(body))


def build_tc_frame(packet: bytes, spacecraft_id: int = 0x44) -> bytes:
    return SpaceDataLinkFramerDeframer(spacecraft_id, 1, 1024).frame(packet)
