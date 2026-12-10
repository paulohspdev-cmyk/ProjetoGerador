"""Codec Modbus TCP (MBAP) e Modbus RTU (+ CRC16) + oráculo 1:1 com época por pedido."""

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
    """Assinatura determinística de 16 bits para (porta, unit, fc, endereço)."""
    high = ((unit & 0x3F) << 2) | (fc & 0x03)
    low = (address + (remote_port & 0xFF)) & 0xFF
    return ((high & 0xFF) << 8) | low


def oracle_registers(
    remote_port: int,
    unit: int,
    address: int,
    count: int,
    fc: int = FC_READ_HOLDING,
    *,
    epoch: int | None = None,
) -> list[int]:
    """Gera registradores com época monotônica por pedido (casamento 1:1).

    Quando ``epoch`` é informado e ``count >= 2``, ``reg[0]`` carrega ``epoch & 0xFFFF``
    e ``reg[1:]`` carregam a assinatura ``(porta, unit, fc, endereço)``.
    Para ``count == 1``, ``reg[0]`` codifica ``(unit << 10) | (epoch & 0x3FF)``.
    """
    if epoch is None:
        return [oracle_register_value(remote_port, unit, address + idx, fc) for idx in range(count)]
    if count == 1:
        return [(((unit & 0x3F) << 10) | (epoch & 0x3FF)) & 0xFFFF]
    regs = [epoch & 0xFFFF]
    for idx in range(1, count):
        regs.append(oracle_register_value(remote_port, unit, address + idx, fc))
    return regs


def verify_oracle_response(
    remote_port: int,
    unit: int,
    address: int,
    count: int,
    fc: int,
    pdu: bytes,
    *,
    expected_epoch: int | None = None,
) -> tuple[bool, str, int | None]:
    """Valida a integridade EXATA 1:1 da resposta recebida pelo cliente Rapid.

    Retorna ``(ok, detail, observed_epoch)``.
    Quando ``expected_epoch`` é informado, a resposta só é válida se ``observed_epoch``
    casar EXATAMENTE com ``expected_epoch`` (a época do pedido pendente atual).
    Qualquer época menor (inclusive época inédita de pedido anterior que deu timeout)
    ou diferente é reprovada como ``STALE/DELAYED EPOCH VIOLATION``.
    """
    if not pdu:
        return False, "PDU vazio", None
    resp_fc = pdu[0]
    if resp_fc == (fc | 0x80):
        detail = f"exception:0x{pdu[1]:02x}" if len(pdu) >= 2 else "exception:malformed"
        return True, detail, None
    if resp_fc != fc:
        return False, f"funcao trocada: esperado={fc} recebido={resp_fc}", None
    try:
        regs = parse_read_response_pdu(pdu)
    except ValueError as exc:
        return False, str(exc), None
    if len(regs) != count:
        return False, f"quantidade de registradores divergente: esperado={count} recebido={len(regs)}", None

    if expected_epoch is None:
        expected = oracle_registers(remote_port, unit, address, count, fc)
        if regs != expected:
            return (
                False,
                f"ZERO-SWAP VIOLATION porta={remote_port} unit={unit} addr={address} "
                f"esperado={[hex(x) for x in expected[:4]]} recebido={[hex(x) for x in regs[:4]]}",
                None,
            )
        return True, "ok", None

    # Modo casamento EXATO 1:1
    if count == 1:
        obs_unit = (regs[0] >> 10) & 0x3F
        obs_epoch = regs[0] & 0x3FF
        exp_mod = expected_epoch & 0x3FF
        if obs_unit != (unit & 0x3F):
            return False, f"ZERO-SWAP VIOLATION unit esperado={unit} recebido={obs_unit}", obs_epoch
        if obs_epoch != exp_mod:
            return (
                False,
                f"STALE/DELAYED EPOCH VIOLATION porta={remote_port} unit={unit} "
                f"obs_epoch={obs_epoch} != expected_epoch={exp_mod}",
                obs_epoch,
            )
        return True, "ok", obs_epoch

    obs_epoch = regs[0]
    expected_tail = [oracle_register_value(remote_port, unit, address + idx, fc) for idx in range(1, count)]
    if regs[1:] != expected_tail:
        return (
            False,
            f"ZERO-SWAP VIOLATION porta={remote_port} unit={unit} addr={address} "
            f"esperado_tail={[hex(x) for x in expected_tail[:3]]} recebido_tail={[hex(x) for x in regs[1:4]]}",
            obs_epoch,
        )
    exp_mod = expected_epoch & 0xFFFF
    if obs_epoch != exp_mod:
        return (
            False,
            f"STALE/DELAYED EPOCH VIOLATION porta={remote_port} unit={unit} addr={address} "
            f"obs_epoch={obs_epoch} != expected_epoch={exp_mod}",
            obs_epoch,
        )
    return True, "ok", obs_epoch


def verify_oracle_epoch_contract() -> None:
    """Auto-verificação determinística do oráculo EXATO 1:1 (cobre cenário Q01 R2)."""
    pdu_e5 = build_read_response_pdu(FC_READ_HOLDING, oracle_registers(15001, 1, 1000, 4, FC_READ_HOLDING, epoch=5))
    pdu_e6 = build_read_response_pdu(FC_READ_HOLDING, oracle_registers(15001, 1, 1000, 4, FC_READ_HOLDING, epoch=6))

    # Casamento exato 6 == 6 -> OK
    ok_exact, detail_exact, ep = verify_oracle_response(15001, 1, 1000, 4, FC_READ_HOLDING, pdu_e6, expected_epoch=6)
    assert ok_exact and detail_exact == "ok" and ep == 6, (ok_exact, detail_exact, ep)

    # Cenário exato Q01 R2: após aceitar época 4, pedido atual é época 6; PDU tardio da época 5 (inédito!) -> DEVE FALHAR
    ok_late5, detail_late5, _ = verify_oracle_response(15001, 1, 1000, 4, FC_READ_HOLDING, pdu_e5, expected_epoch=6)
    assert not ok_late5 and "STALE/DELAYED EPOCH" in detail_late5, (ok_late5, detail_late5)

    # Duplicata idêntica (época 5 recebida quando pedido atual é 6) -> DEVE FALHAR
    ok_dup, detail_dup, _ = verify_oracle_response(15001, 1, 1000, 4, FC_READ_HOLDING, pdu_e5, expected_epoch=7)
    assert not ok_dup and "STALE/DELAYED EPOCH" in detail_dup, (ok_dup, detail_dup)

    # Outro Unit mesmo com época correta 6 -> DEVE FALHAR
    pdu_u2 = build_read_response_pdu(FC_READ_HOLDING, oracle_registers(15001, 2, 1000, 4, FC_READ_HOLDING, epoch=6))
    ok_u2, detail_u2, _ = verify_oracle_response(15001, 1, 1000, 4, FC_READ_HOLDING, pdu_u2, expected_epoch=6)
    assert not ok_u2 and "ZERO-SWAP VIOLATION" in detail_u2, (ok_u2, detail_u2)

