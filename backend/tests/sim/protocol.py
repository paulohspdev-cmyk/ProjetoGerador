"""Codec Modbus TCP (MBAP) e Modbus RTU (+ CRC16) + oráculo zero-swap."""

from __future__ import annotations

import struct

FC_READ_HOLDING = 3
FC_READ_INPUT = 4
FC_WRITE_SINGLE = 6
READ_FUNCTIONS = {FC_READ_HOLDING, FC_READ_INPUT}


def crc16_modbus(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def encode_mbap(tid: int, unit: int, pdu: bytes) -> bytes:
    return struct.pack(">HHHB", tid & 0xFFFF, 0, len(pdu) + 1, unit & 0xFF) + pdu


def encode_rtu(unit: int, pdu: bytes, *, bad_crc: bool = False) -> bytes:
    body = bytes([unit & 0xFF]) + pdu
    crc = crc16_modbus(body)
    if bad_crc:
        crc ^= 0x0001
    return body + struct.pack("<H", crc)


def validate_rtu_crc(frame: bytes) -> bool:
    if len(frame) < 4:
        return False
    expected = crc16_modbus(frame[:-2])
    received = struct.unpack("<H", frame[-2:])[0]
    return expected == received


def build_read_pdu(fc: int, address: int, count: int) -> bytes:
    return struct.pack(">BHH", fc & 0xFF, address & 0xFFFF, count & 0xFFFF)


def build_write_single_pdu(address: int, value: int) -> bytes:
    return struct.pack(">BHH", FC_WRITE_SINGLE, address & 0xFFFF, value & 0xFFFF)


def build_read_response_pdu(fc: int, registers: list[int]) -> bytes:
    payload = b"".join(struct.pack(">H", reg & 0xFFFF) for reg in registers)
    return bytes([fc & 0xFF, len(payload)]) + payload


def build_exception_pdu(fc: int, code: int) -> bytes:
    return bytes([(fc & 0x7F) | 0x80, code & 0xFF])


def parse_read_request_pdu(pdu: bytes) -> tuple[int, int, int]:
    if len(pdu) != 5:
        raise ValueError(f"PDU de leitura inválido: len={len(pdu)}")
    fc, address, count = struct.unpack(">BHH", pdu)
    return fc, address, count


def parse_read_response_pdu(pdu: bytes) -> list[int]:
    if len(pdu) < 2:
        raise ValueError("PDU de resposta curto demais")
    byte_count = pdu[1]
    if byte_count % 2 != 0 or len(pdu) != 2 + byte_count:
        raise ValueError(f"byte_count inválido: {byte_count} len={len(pdu)}")
    return [
        struct.unpack(">H", pdu[2 + i : 4 + i])[0]
        for i in range(0, byte_count, 2)
    ]


def oracle_register_value(remote_port: int, unit: int, address: int, fc: int = FC_READ_HOLDING) -> int:
    """Valor determinístico de 16 bits que identifica (porta, unit, fc, endereço).

    Qualquer entrega trocada entre Units, endereços ou portas diverge imediatamente.
    """
    high = ((unit & 0x3F) << 2) | (fc & 0x03)
    low = (address + (remote_port & 0xFF)) & 0xFF
    return ((high & 0xFF) << 8) | low


def oracle_registers(remote_port: int, unit: int, address: int, count: int, fc: int = FC_READ_HOLDING) -> list[int]:
    return [oracle_register_value(remote_port, unit, address + idx, fc) for idx in range(count)]


def verify_oracle_response(
    remote_port: int,
    unit: int,
    address: int,
    count: int,
    fc: int,
    pdu: bytes,
) -> tuple[bool, str]:
    """Valida a integridade da resposta recebida pelo cliente Rapid."""
    if not pdu:
        return False, "PDU vazio"
    resp_fc = pdu[0]
    if resp_fc == (fc | 0x80):
        return True, f"exception:0x{pdu[1]:02x}" if len(pdu) >= 2 else "exception:malformed"
    if resp_fc != fc:
        return False, f"funcao trocada: esperado={fc} recebido={resp_fc}"
    try:
        regs = parse_read_response_pdu(pdu)
    except ValueError as exc:
        return False, str(exc)
    expected = oracle_registers(remote_port, unit, address, count, fc)
    if regs != expected:
        return False, (
            f"ZERO-SWAP VIOLATION porta={remote_port} unit={unit} addr={address} "
            f"esperado={[hex(x) for x in expected[:4]]} recebido={[hex(x) for x in regs[:4]]}"
        )
    return True, "ok"
