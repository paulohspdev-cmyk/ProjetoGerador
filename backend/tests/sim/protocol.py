"""Codec Modbus TCP (MBAP) e Modbus RTU (+ CRC16) + oráculo EXATO 1:1 com época GLOBAL única 32-bit (sem XOR)."""

from __future__ import annotations

import hashlib
import random
import struct
import threading

FC_READ_HOLDING = 3
FC_READ_INPUT = 4
FC_WRITE_SINGLE = 6
READ_FUNCTIONS = {FC_READ_HOLDING, FC_READ_INPUT}

# Capacidade sem wrap: 2^32 - 1 = 4.294.967.295 pedidos globais (~49,7 dias contínuos a 1.000 req/s).
MAX_ORACLE_EPOCH = 0xFFFFFFFF

_EPOCH_LOCK = threading.Lock()
_GLOBAL_EPOCH_SEQ = 0


def alloc_global_epoch() -> int:
    """Aloca uma época inteira de 32 bits GLOBALMENTE ÚNICA (nunca reutilizada entre portas/Units)."""
    global _GLOBAL_EPOCH_SEQ
    with _EPOCH_LOCK:
        nxt = _GLOBAL_EPOCH_SEQ + 1
        if nxt > MAX_ORACLE_EPOCH:
            raise OverflowError("Limite global de épocas 32-bit atingido (sem wrap)")
        _GLOBAL_EPOCH_SEQ = nxt
        return nxt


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


def oracle_registers(
    remote_port: int,
    unit: int,
    address: int,
    count: int,
    fc: int = FC_READ_HOLDING,
    *,
    epoch: int | None = None,
) -> list[int]:
    """Gera registradores com época GLOBAL pura de 32 bits (sem XOR -> zero colisões entre contextos).

    Quando ``epoch`` é informado:
    - Exige ``count >= 2`` e ``1 <= epoch <= MAX_ORACLE_EPOCH`` (sem wrap);
    - ``reg[0] = (epoch >> 16) & 0xFFFF``, ``reg[1] = epoch & 0xFFFF`` (valor puro de 32 bits);
    - ``reg[2:]`` carregam a assinatura explícita SHA-256 do contexto ``(porta, unit, fc, endereço)``.
    Como a época é globalmente única (``alloc_global_epoch``), nenhuma resposta de outro contexto
    jamais possui a época esperada do pedido pendente.
    """
    if epoch is None:
        return [oracle_register_value(remote_port, unit, address + idx, fc) for idx in range(count)]
    if count < 2:
        raise ValueError("oráculo de época 32-bit exige count >= 2 registradores para impedir aliasing")
    ep = int(epoch)
    if not (1 <= ep <= MAX_ORACLE_EPOCH):
        raise ValueError(f"época fora da faixa 32-bit sem wrap: {epoch}")

    regs = [(ep >> 16) & 0xFFFF, ep & 0xFFFF]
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
    """Valida a integridade EXATA 1:1 da resposta recebida pelo cliente Rapid (sem XOR).

    Retorna ``(ok, detail, observed_epoch)``.
    Exige ``observed_epoch == expected_epoch`` (32 bits puros) e, para ``count > 2``,
    assinatura SHA-256 exata nos registradores restantes.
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
    exp = int(expected_epoch)
    if not (1 <= exp <= MAX_ORACLE_EPOCH):
        raise ValueError(f"expected_epoch fora da faixa 32-bit sem wrap: {expected_epoch}")

    obs_epoch = ((regs[0] & 0xFFFF) << 16) | (regs[1] & 0xFFFF)
    if obs_epoch != exp:
        return (
            False,
            f"STALE/DELAYED EPOCH VIOLATION porta={remote_port} unit={unit} addr={address} "
            f"obs_epoch={obs_epoch} != expected_epoch={exp}",
            obs_epoch,
        )

    if count > 2:
        expected_tail = [oracle_register_value(remote_port, unit, address + idx, fc) for idx in range(2, count)]
        if regs[2:] != expected_tail:
            return (
                False,
                f"ZERO-SWAP VIOLATION porta={remote_port} unit={unit} addr={address} "
                f"esperado_tail={[hex(x) for x in expected_tail[:3]]} recebido_tail={[hex(x) for x in regs[2:5]]}",
                obs_epoch,
            )
    return True, "ok", obs_epoch


def verify_oracle_epoch_contract() -> None:
    """Auto-verificação exaustiva do oráculo 32-bit global puro (Q01 R2/R3/R4/R5)."""
    # 1. count=1 com época deve ser recusado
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

    # 3. Q01 R2/R3: época 5 vs 6, 5 vs 65541, 1 vs 1025, 86.4M vs 86.4M+65536 -> TODOS FALHAM
    pdu_e5_4 = build_read_response_pdu(FC_READ_HOLDING, oracle_registers(15001, 1, 1000, 4, FC_READ_HOLDING, epoch=5))
    for wrong_exp in (6, 65541, 5 + 1024):
        ok, det, _ = verify_oracle_response(15001, 1, 1000, 4, FC_READ_HOLDING, pdu_e5_4, expected_epoch=wrong_exp)
        assert not ok and "STALE/DELAYED EPOCH" in det, (wrong_exp, ok, det)

    soak_24h_epoch = 86_400_000
    pdu_soak = build_read_response_pdu(
        FC_READ_HOLDING, oracle_registers(15001, 1, 1000, 4, FC_READ_HOLDING, epoch=soak_24h_epoch)
    )
    ok, _, ep = verify_oracle_response(15001, 1, 1000, 4, FC_READ_HOLDING, pdu_soak, expected_epoch=soak_24h_epoch)
    assert ok and ep == soak_24h_epoch
    ok, det, _ = verify_oracle_response(
        15001, 1, 1000, 4, FC_READ_HOLDING, pdu_soak, expected_epoch=soak_24h_epoch + 65536
    )
    assert not ok and "STALE/DELAYED EPOCH" in det

    # 4. Q01 R5 par reproduzido (porta 15037 época 1 vs porta 15211 época 32104) -> REJEITADO em count=2 e count=4
    for cnt in (2, 4):
        pdu_15037 = build_read_response_pdu(
            FC_READ_HOLDING, oracle_registers(15037, 1, 1000, cnt, FC_READ_HOLDING, epoch=1)
        )
        ok, det, _ = verify_oracle_response(15211, 1, 1000, cnt, FC_READ_HOLDING, pdu_15037, expected_epoch=32104)
        assert not ok, f"falso positivo Q01 R5 count={cnt}: {det}"

    # 5. Q01 R4 colisões de contexto em count=4 (mesma época, porta/addr/unit/fc diferentes) -> TODOS FALHAM
    for wrong_port in (15257, 15002, 15513):
        ok, _, _ = verify_oracle_response(wrong_port, 1, 1000, 4, FC_READ_HOLDING, pdu_e6_4, expected_epoch=6)
        assert not ok
    for wrong_addr in (1256, 1001, 1512):
        ok, _, _ = verify_oracle_response(15001, 1, wrong_addr, 4, FC_READ_HOLDING, pdu_e6_4, expected_epoch=6)
        assert not ok
    ok, _, _ = verify_oracle_response(15001, 2, 1000, 4, FC_READ_HOLDING, pdu_e6_4, expected_epoch=6)
    assert not ok
    ok, _, _ = verify_oracle_response(15001, 1, 1000, 4, FC_READ_INPUT, pdu_e6_4, expected_epoch=6)
    assert not ok

    # 6. Q01 R5 busca aleatória: 10.000 pares de contextos distintos com épocas globais únicas -> 0 colisões!
    rng = random.Random(20261210)
    for _ in range(10_000):
        cnt = 2 if rng.random() < 0.5 else 4
        fc_a = FC_READ_HOLDING if rng.random() < 0.5 else FC_READ_INPUT
        fc_b = FC_READ_HOLDING if rng.random() < 0.5 else FC_READ_INPUT
        port_a = rng.randint(15001, 16000)
        port_b = rng.randint(15001, 16000)
        unit_a = rng.randint(1, 32)
        unit_b = rng.randint(1, 32)
        addr_a = rng.randint(0, 65000)
        addr_b = rng.randint(0, 65000)
        ep_a = alloc_global_epoch()
        ep_b = alloc_global_epoch()
        pdu_a = build_read_response_pdu(fc_a, oracle_registers(port_a, unit_a, addr_a, cnt, fc_a, epoch=ep_a))
        ok_cross, _, _ = verify_oracle_response(port_b, unit_b, addr_b, cnt, fc_b, pdu_a, expected_epoch=ep_b)
        assert not ok_cross, f"colisao aleatoria detectada: ep_a={ep_a} ep_b={ep_b}"
