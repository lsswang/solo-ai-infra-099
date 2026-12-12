"""极地浮标抗噪流式遥测解码与科考出海放行台。

模块组成：
- protocol   : 帧协议常量、编码、载荷解析
- decoder_buffer : 路线一，起止定界符块搜索 + 滑动前瞻缓冲
- decoder_fsm    : 路线二，单字节确定性自动机，零回溯恒定驻留
- legacy     : 旧版按换行切块、坏块整废的值班程序（用于故障复现）
- link       : 流式链路层，偏移续接、重叠重发去重、摘要
- clearance  : 单机关系库出海放行台
"""

from .protocol import (
    DOLLAR,
    ESC,
    STAR,
    CR,
    LF,
    MAX_FRAME,
    Reading,
    encode_frame,
    parse_payload,
    build_payload,
)
from .decoder_buffer import BufferRouteDecoder
from .decoder_fsm import FsmRouteDecoder
from .legacy import LegacyBlockDecoder
from .link import StreamLink
from .clearance import ClearancePlatform, WIND_LIMIT, ICE_LIMIT

__all__ = [
    "DOLLAR",
    "ESC",
    "STAR",
    "CR",
    "LF",
    "MAX_FRAME",
    "Reading",
    "encode_frame",
    "parse_payload",
    "build_payload",
    "BufferRouteDecoder",
    "FsmRouteDecoder",
    "LegacyBlockDecoder",
    "StreamLink",
    "ClearancePlatform",
    "WIND_LIMIT",
    "ICE_LIMIT",
]
