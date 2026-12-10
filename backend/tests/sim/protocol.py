"""Codec Modbus TCP (MBAP) e Modbus RTU (+ CRC16) + oráculo EXATO 1:1 com época 32-bit anti-aliasing."""

from __future__ import annotations

import hashlib
import struct

FC_READ_HOLDING = 3
FC_READ_INPUT = 4
FC_WRITE_SINGLE = 6
READ_FUNCTIONS = {FC_READ_HOLDING, FC_READ_INPUT}

# Capacidade sem wrap: 2^32 - 1 = 4.294.967.295 pedidos por Unit (~49,7 dias contínuos a 1.000 req/s;
# mais de 49x superior a um soak de 24 h a 1.000 req/s = 86.400.000 pedidos).
MAX_ORACLE_EPOCH = 0xFFFFFFFF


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
    """Assinatura determinística de 16 bits via SHA-256 sobre contexto completo (sem truncamento 8-bit)."""
    digest = hashlib.sha256(
        struct.pack(">HBBH", remote_port & 0xFFFF, unit & 0xFF, fc & 0xFF, address & 0xFFFF)
    ).digest()
    return struct.unpack(">H", digest[:2])[0]


def _context_mask32(remote_port: int, unit: int, address: int, count: int, fc: int) -> int:
    """Máscara determinística de 32 bits via SHA-256 sobre o contexto completo sem truncar:
    porta (16 bits) + unit (8 bits) + fc (8 bits) + endereço (16 bits) + quantidade (16 bits).
    """
    digest = hashlib.sha256(
        struct.pack(">HBBHH", remote_port & 0xFFFF, unit & 0xFF, fc & 0xFF, address & 0xFFFF, count & 0xFFFF)
    ).digest()
    return struct.unpack(">I", digest[:4])[0]


def oracle_registers(
    remote_port: int,
    unit: int,
    address: int,
    count: int,
    fc: int = FC_READ_HOLDING,
    *,
    epoch: int | None = None,
) -> list[int]:
    """Gera registradores com época 32-bit anti-aliasing (casamento EXATO 1:1).

    Quando ``epoch`` é informado:
    - Exige ``count >= 2`` (1 registrador de 16 bits não suporta época anti-aliasing em soak 24 h);
    - Exige ``1 <= epoch <= MAX_ORACLE_EPOCH`` (sem wrap silencioso);
    - ``reg[0..1]`` carregam ``epoch ^ mask32(porta, unit, addr, count, fc)`` (32 bits completos);
    - ``reg[2:]`` carregam a assinatura explícita ``oracle_register_value`` de cada registrador.
    """
    if epoch is None:
        return [oracle_register_value(remote_port, unit, address + idx, fc) for idx in range(count)]
    if count < 2:
        raise ValueError("oráculo de época 32-bit exige count >= 2 registradores para impedir aliasing")
    if not (1 <= int(epoch) <= MAX_ORACLE_EPOCH):
        raise ValueError(f"época fora da faixa 32-bit sem wrap: {epoch}")

    encoded = int(epoch) ^ _context_mask32(remote_port, unit, address, count, fc)
    regs = [(encoded >> 16) & 0xFFFF, encoded & 0xFFFF]
    for idx in range(2, count):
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
    Quando ``expected_epoch`` é informado:
    - Exige ``count >= 2`` e ``1 <= expected_epoch <= MAX_ORACLE_EPOCH``;
    - Decodifica a época 32-bit completa usando a máscara do contexto ``(porta, unit, addr, count, fc)``;
    - Exige ``observed_epoch == expected_epoch`` (sem módulo 10-bit nem 16-bit -> zero aliasing!).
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

    if count < 2:
        raise ValueError("oráculo de época 32-bit exige count >= 2 registradores para impedir aliasing")
    if not (1 <= int(expected_epoch) <= MAX_ORACLE_EPOCH):
        raise ValueError(f"expected_epoch fora da faixa 32-bit sem wrap: {expected_epoch}")

    if count > 2:
        expected_tail = [oracle_register_value(remote_port, unit, address + idx, fc) for idx in range(2, count)]
        if regs[2:] != expected_tail:
            return (
                False,
                f"ZERO-SWAP VIOLATION porta={remote_port} unit={unit} addr={address} "
                f"esperado_tail={[hex(x) for x in expected_tail[:3]]} recebido_tail={[hex(x) for x in regs[2:5]]}",
                None,
            )

    encoded = ((regs[0] & 0xFFFF) << 16) | (regs[1] & 0xFFFF)
    obs_epoch = encoded ^ _context_mask32(remote_port, unit, address, count, fc)
    if obs_epoch != int(expected_epoch):
        return (
            False,
            f"STALE/DELAYED EPOCH VIOLATION porta={remote_port} unit={unit} addr={address} "
            f"obs_epoch={obs_epoch} != expected_epoch={int(expected_epoch)}",
            obs_epoch,
        )
    return True, "ok", obs_epoch


def verify_oracle_epoch_contract() -> None:
    """Auto-verificação determinística do oráculo 32-bit EXATO 1:1 + testes anti-aliasing (Q01 R2/R3)."""
    # 1. count=1 com época deve ser recusado (impede aliasing de 10 bits como 1 vs 1025)
    try:
        oracle_registers(15001, 1, 1000, 1, FC_READ_HOLDING, epoch=1)
        raise AssertionError("count=1 com época deveria levantar ValueError")
    except ValueError:
        pass

    # 2. Casamento exato em count=4 e count=2
    pdu_e6_4 = build_read_response_pdu(FC_READ_HOLDING, oracle_registers(15001, 1, 1000, 4, FC_READ_HOLDING, epoch=6))
    ok, det, ep = verify_oracle_response(15001, 1, 1000, 4, FC_READ_HOLDING, pdu_e6_4, expected_epoch=6)
    assert ok and det == "ok" and ep == 6, (ok, det, ep)

    pdu_e6_2 = build_read_response_pdu(FC_READ_INPUT, oracle_registers(15001, 1, 2000, 2, FC_READ_INPUT, epoch=6))
    ok, det, ep = verify_oracle_response(15001, 1, 2000, 2, FC_READ_INPUT, pdu_e6_2, expected_epoch=6)
    assert ok and det == "ok" and ep == 6, (ok, det, ep)

    # 3. Q01 R2: época 5 inédita quando pedido atual é 6 -> DEVE FALHAR
    pdu_e5_4 = build_read_response_pdu(FC_READ_HOLDING, oracle_registers(15001, 1, 1000, 4, FC_READ_HOLDING, epoch=5))
    ok, det, _ = verify_oracle_response(15001, 1, 1000, 4, FC_READ_HOLDING, pdu_e5_4, expected_epoch=6)
    assert not ok and "STALE/DELAYED EPOCH" in det, (ok, det)

    # 4. Q01 R3 anti-aliasing 16-bit: época 5 NÃO pode casar com pedido 65541 (= 5 + 65536)!
    ok, det, _ = verify_oracle_response(15001, 1, 1000, 4, FC_READ_HOLDING, pdu_e5_4, expected_epoch=65541)
    assert not ok and "STALE/DELAYED EPOCH" in det, (ok, det)

    pdu_e1_2 = build_read_response_pdu(FC_READ_INPUT, oracle_registers(15001, 1, 2000, 2, FC_READ_INPUT, epoch=1))
    ok, det, _ = verify_oracle_response(15001, 1, 2000, 2, FC_READ_INPUT, pdu_e1_2, expected_epoch=1025)
    assert not ok and "STALE/DELAYED EPOCH" in det, (ok, det)

    # 5. Anti-aliasing na escala de soak 24h a 1000 req/s (86.400.000 pedidos)
    soak_24h_epoch = 86_400_000
    pdu_soak = build_read_response_pdu(
        FC_READ_HOLDING, oracle_registers(15001, 1, 1000, 4, FC_READ_HOLDING, epoch=soak_24h_epoch)
    )
    ok, det, ep = verify_oracle_response(
        15001, 1, 1000, 4, FC_READ_HOLDING, pdu_soak, expected_epoch=soak_24h_epoch
    )
    assert ok and ep == soak_24h_epoch, (ok, det, ep)
    ok, det, _ = verify_oracle_response(
        15001, 1, 1000, 4, FC_READ_HOLDING, pdu_soak, expected_epoch=soak_24h_epoch + 65536
    )
    assert not ok and "STALE/DELAYED EPOCH" in det, (ok, det)

    # 6. Outro Unit / outra porta (+256) / outro endereço (+256) / outro FC mesmo com época idêntica -> DEVE FALHAR
    pdu_u2 = build_read_response_pdu(FC_READ_HOLDING, oracle_registers(15001, 2, 1000, 4, FC_READ_HOLDING, epoch=6))
    ok, det, _ = verify_oracle_response(15001, 1, 1000, 4, FC_READ_HOLDING, pdu_u2, expected_epoch=6)
    assert not ok and "ZERO-SWAP VIOLATION" in det, (ok, det)

    pdu_u2_2 = build_read_response_pdu(FC_READ_INPUT, oracle_registers(15001, 2, 2000, 2, FC_READ_INPUT, epoch=6))
    ok, det, _ = verify_oracle_response(15001, 1, 2000, 2, FC_READ_INPUT, pdu_u2_2, expected_epoch=6)
    assert not ok, (ok, det)

    # 7. Q01 R4 anti-colisão de contexto completo (porta +256 = 15257, endereço +256 = 1256, etc.)
    for test_count in (2, 4):
        pdu_base = build_read_response_pdu(
            FC_READ_HOLDING, oracle_registers(15001, 1, 1000, test_count, FC_READ_HOLDING, epoch=6)
        )
        # Porta 15257 (+256) e porta 15002 (+1) devem falhar
        for wrong_port in (15257, 15002, 15513):
            ok, det, _ = verify_oracle_response(
                wrong_port, 1, 1000, test_count, FC_READ_HOLDING, pdu_base, expected_epoch=6
            )
            assert not ok, f"colisao de porta {wrong_port} count={test_count}: {det}"
        # Endereço 1256 (+256) e 1001 (+1) devem falhar
        for wrong_addr in (1256, 1001, 1512):
            ok, det, _ = verify_oracle_response(
                15001, 1, wrong_addr, test_count, FC_READ_HOLDING, pdu_base, expected_epoch=6
            )
            assert not ok, f"colisao de endereco {wrong_addr} count={test_count}: {det}"
        # Unit diferente deve falhar
        ok, det, _ = verify_oracle_response(15001, 2, 1000, test_count, FC_READ_HOLDING, pdu_base, expected_epoch=6)
        assert not ok, f"colisao de unit count={test_count}: {det}"
        # FC diferente deve falhar
        ok, det, _ = verify_oracle_response(15001, 1, 1000, test_count, FC_READ_INPUT, pdu_base, expected_epoch=6)
        assert not ok, f"colisao de fc count={test_count}: {det}"
