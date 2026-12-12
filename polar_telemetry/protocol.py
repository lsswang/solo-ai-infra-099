"""遥测帧协议定义。

帧外形（类 NMEA，正文支持转义保护）::

    $ <转义后正文> * HH \\r \\n

- 起始符 ``$`` (0x24)，校验引导符 ``*`` (0x2A)，收口为 CRLF。
- 正文中凡出现五个特殊字节，一律以转义符 ``\\`` (0x5C) 加一个
  *普通 ASCII 字母码* 表示，保证编码后的正文里绝不会再出现裸
  起始符/星号/转义符/CR/LF，定界扫描无歧义：

      0x24 '$'  ->  \\ D
      0x2A '*'  ->  \\ A
      0x5C '\\\\' ->  \\ B
      0x0D CR   ->  \\ R
      0x0A LF   ->  \\ N

- 双字节十六进制异或校验，折叠对象是 **转义前的原始正文字节**，
  大写 HEX，范围 0x00~0xFF。
- 单帧（含起始符与收口）不得超过 MAX_FRAME 字节，超出即判脏帧。
"""

from dataclasses import dataclass

DOLLAR = 0x24
STAR = 0x2A
ESC = 0x5C
CR = 0x0D
LF = 0x0A
CRLF = b"\r\n"

# 单帧长度硬上限，防止噪声把缓冲撑爆
MAX_FRAME = 1024

HEADER = "PBUOY"

# 原始特殊字节 -> 转义后使用的普通字母码
_ESCAPE_CODE = {
    DOLLAR: ord("D"),
    STAR: ord("A"),
    ESC: ord("B"),
    CR: ord("R"),
    LF: ord("N"),
}
# 反转义表：字母码 -> 原始特殊字节
ESC_DECODE = {code: raw for raw, code in _ESCAPE_CODE.items()}
SPECIAL_RAW = bytes(_ESCAPE_CODE.keys())
_HEX_DIGITS = b"0123456789ABCDEF"


@dataclass(frozen=True)
class Reading:
    """一帧合规遥测解析出的气象读数。"""

    station: str
    seq: int
    timestamp: str
    wind: float
    ice: float
    remarks: str
    payload: str          # 完整原始正文（转义前）
    offset: int           # 起始符在字节流中的绝对偏移
    length: int           # 整帧字节长度

    def digest_line(self) -> str:
        # 摘要统一使用原始正文字符串，避免浮点表示差异
        return "\x1f".join(
            [self.station, str(self.seq), self.payload,
             str(self.offset), str(self.length)]
        )


def checksum_xor(raw_payload: bytes) -> int:
    v = 0
    for b in raw_payload:
        v ^= b
    return v & 0xFF


def encode_frame(payload: str | bytes) -> bytes:
    """把正文编码成完整帧，供生成器与测试使用。"""
    if isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = bytes(payload)
    if len(raw) + 5 > MAX_FRAME:
        raise ValueError("帧超长")
    body = bytearray()
    for b in raw:
        if b in _ESCAPE_CODE:
            body.append(ESC)
            body.append(_ESCAPE_CODE[b])
        else:
            body.append(b)
    cs = checksum_xor(raw)
    return b"$" + bytes(body) + b"*" + f"{cs:02X}".encode("ascii") + CRLF


def build_payload(station: str, seq: int, ts: str,
                  wind: float, ice: float, remarks: str) -> str:
    return ",".join([HEADER, station, f"{seq:06d}", ts,
                     f"{wind:.1f}", f"{ice:.2f}", remarks])


def parse_payload(body: bytes, offset: int, length: int) -> Reading | None:
    """正文 -> Reading；结构非法返回 None，由解码器按坏帧计数。"""
    try:
        text = body.decode("utf-8")
        parts = text.split(",", 6)
        if len(parts) != 7 or parts[0] != HEADER:
            return None
        _, station, seq_s, ts, wind_s, ice_s, remarks = parts
        seq = int(seq_s)
        wind = float(wind_s)
        ice = float(ice_s)
        if not station or not ts:
            return None
        return Reading(station, seq, ts, wind, ice, remarks,
                       text, offset, length)
    except (UnicodeDecodeError, ValueError):
        return None


def is_hex_pair(hi: int, lo: int) -> bool:
    return hi in _HEX_DIGITS and lo in _HEX_DIGITS


def hex_value(hi: int, lo: int) -> int:
    def v(c: int) -> int:
        if 0x30 <= c <= 0x39:
            return c - 0x30
        return c - 0x41 + 10
    return (v(hi) << 4) | v(lo)
