#!/usr/bin/env python3
"""Rotação atômica de SecretKey e senhas de aplicação do Rapid SCADA 6.x.

Implementa estritamente os formatos oficiais de ScadaCommon.dll (RapidScada/scada-v6):
- Hash de usuário (BaseDAT/user.dat):
    ScadaUtils.GetPasswordHash(UserID, password) =
      MD5(MD5(utf8(password)).HEX + MD5(int32_le(UserID)).HEX + "aEGnwn3CCSFdth7kNXc3").HEX
- Cifra de senha nos XMLs (<Password> em ConnectionOptions / UserCredentials):
    ScadaUtils.Encrypt(password) =
      HEX(AES-256-CBC(PKCS7(utf8(password)), DefaultSecretKey, DefaultIV))
- SecretKey (<ListenerOptions>/<ConnectionOptions>):
    32 bytes CSPRNG em HEX maiúsculo (64 caracteres).

Garantias de segurança:
- 100% Python stdlib (zero dependências externas, zero subprocesso com segredo em argv).
- NUNCA imprime SecretKey, senha em texto claro, senha cifrada ou hash em stdout/stderr/manifest.
- Cria backup 0700 com SHA-256 de todos os arquivos antes de qualquer escrita.
- Escrita atômica (mkstemp no diretório de destino + fchmod/fchown preservando modo/dono + fsync + os.replace).
- Validação cruzada pós-escrita (XML <-> user.dat) com rollback automático imediato em qualquer falha.
- Modo padrão somente verificação (--check); escrita exige --apply explícito; restauração via --rollback <dir>.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import string
import struct
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

# Permite importar rapid/provisioning/rapid_dat.py sem alterar o domínio rapid/
_REPO_ROOT = Path(__file__).resolve().parents[1]
_RAPID_PROV_DIR = _REPO_ROOT / "rapid" / "provisioning"
if str(_RAPID_PROV_DIR) not in sys.path:
    sys.path.insert(0, str(_RAPID_PROV_DIR))

import rapid_dat  # noqa: E402

# ---------------------------------------------------------------------------
# Constantes oficiais de ScadaCommon/ScadaCommon/ScadaUtils.Crypto.cs (RapidScada/scada-v6)
# ---------------------------------------------------------------------------

SCADA_DEFAULT_SECRET_KEY = bytes([
    0x0A, 0xBA, 0x06, 0xBC, 0x1A, 0x5D, 0x44, 0x3E,
    0x5A, 0xE8, 0x46, 0x7F, 0xB8, 0x85, 0x49, 0xF6,
    0xE9, 0xCC, 0x90, 0xF0, 0x80, 0x45, 0x33, 0xFC,
    0x2A, 0x67, 0xD9, 0xBA, 0x00, 0xCE, 0xC7, 0x8A,
])

SCADA_DEFAULT_IV = bytes([
    0xA5, 0x5C, 0x5A, 0x7B, 0x40, 0xD4, 0x2D, 0x33,
    0xA4, 0x6F, 0xF7, 0x84, 0x94, 0x1C, 0x47, 0x85,
])

SCADA_PASSWORD_SALT = "aEGnwn3CCSFdth7kNXc3"
SCADA_SECRET_KEY_SIZE = 32
SCADA_IV_SIZE = 16

_PASSWORD_ALPHABET = string.ascii_letters + string.digits + "-_"

# ---------------------------------------------------------------------------
# AES-256-CBC + PKCS#7 puro em Python stdlib (FIPS-197)
# ---------------------------------------------------------------------------

_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)

_INV_SBOX = tuple(_SBOX.index(i) for i in range(256))
_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1)


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _xtime(a)
        b >>= 1
    return p


def _aes256_expand_key(key: bytes) -> list[list[int]]:
    if len(key) != 32:
        raise ValueError(f"chave AES-256 deve ter 32 bytes (recebido {len(key)})")
    nk = 8
    nr = 14
    w: list[list[int]] = [list(key[i:i + 4]) for i in range(0, 32, 4)]
    for i in range(nk, 4 * (nr + 1)):
        temp = list(w[i - 1])
        if i % nk == 0:
            temp = [_SBOX[b] for b in (temp[1], temp[2], temp[3], temp[0])]
            temp[0] ^= _RCON[i // nk]
        elif i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        w.append([w[i - nk][j] ^ temp[j] for j in range(4)])
    round_keys: list[list[int]] = []
    for r in range(nr + 1):
        rk: list[int] = []
        for c in range(4):
            rk.extend(w[4 * r + c])
        round_keys.append(rk)
    return round_keys


def _aes256_encrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    s = [block[i] ^ round_keys[0][i] for i in range(16)]
    for r in range(1, 15):
        s = [_SBOX[b] for b in s]
        # ShiftRows (column-major)
        s = [
            s[0], s[5], s[10], s[15],
            s[4], s[9], s[14], s[3],
            s[8], s[13], s[2], s[7],
            s[12], s[1], s[6], s[11],
        ]
        if r < 14:
            for c in range(4):
                i = 4 * c
                a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
                t = a0 ^ a1 ^ a2 ^ a3
                s[i] = a0 ^ t ^ _xtime(a0 ^ a1)
                s[i + 1] = a1 ^ t ^ _xtime(a1 ^ a2)
                s[i + 2] = a2 ^ t ^ _xtime(a2 ^ a3)
                s[i + 3] = a3 ^ t ^ _xtime(a3 ^ a0)
        rk = round_keys[r]
        s = [s[i] ^ rk[i] for i in range(16)]
    return bytes(s)


def _aes256_decrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    s = [block[i] ^ round_keys[14][i] for i in range(16)]
    for r in range(13, -1, -1):
        # InvShiftRows
        s = [
            s[0], s[13], s[10], s[7],
            s[4], s[1], s[14], s[11],
            s[8], s[5], s[2], s[15],
            s[12], s[9], s[6], s[3],
        ]
        s = [_INV_SBOX[b] for b in s]
        rk = round_keys[r]
        s = [s[i] ^ rk[i] for i in range(16)]
        if r > 0:
            for c in range(4):
                i = 4 * c
                a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
                s[i] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                s[i + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                s[i + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                s[i + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
    return bytes(s)


def aes256_cbc_encrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    if len(iv) != SCADA_IV_SIZE:
        raise ValueError(f"IV deve ter 16 bytes (recebido {len(iv)})")
    round_keys = _aes256_expand_key(key)
    pad_len = 16 - (len(data) % 16)
    padded = data + bytes([pad_len] * pad_len)
    out = bytearray()
    prev = iv
    for offset in range(0, len(padded), 16):
        xored = bytes(padded[offset + i] ^ prev[i] for i in range(16))
        prev = _aes256_encrypt_block(xored, round_keys)
        out.extend(prev)
    return bytes(out)


def aes256_cbc_decrypt(ciphertext: bytes, key: bytes, iv: bytes) -> bytes:
    if len(iv) != SCADA_IV_SIZE:
        raise ValueError(f"IV deve ter 16 bytes (recebido {len(iv)})")
    if not ciphertext or len(ciphertext) % 16 != 0:
        raise ValueError("ciphertext AES-CBC inválido (tamanho não múltiplo de 16)")
    round_keys = _aes256_expand_key(key)
    out = bytearray()
    prev = iv
    for offset in range(0, len(ciphertext), 16):
        block = ciphertext[offset:offset + 16]
        dec = _aes256_decrypt_block(block, round_keys)
        out.extend(dec[i] ^ prev[i] for i in range(16))
        prev = block
    pad_len = out[-1]
    if pad_len < 1 or pad_len > 16 or any(b != pad_len for b in out[-pad_len:]):
        raise ValueError("padding PKCS#7 inválido")
    return bytes(out[:-pad_len])


# ---------------------------------------------------------------------------
# Primitivas criptográficas compatíveis com ScadaCommon.dll
# ---------------------------------------------------------------------------

def scada_md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest().upper()


def get_password_hash(user_id: int, password: str) -> str:
    """Compatível byte a byte com ScadaUtils.GetPasswordHash(int itemKey, string password)."""
    if not password:
        return ""
    hash1 = scada_md5_hex(password.encode("utf-8"))
    hash2 = scada_md5_hex(struct.pack("<i", int(user_id)))
    return scada_md5_hex((hash1 + hash2 + SCADA_PASSWORD_SALT).encode("utf-8"))


def encrypt_password(
    password: str,
    secret_key: bytes = SCADA_DEFAULT_SECRET_KEY,
    iv: bytes = SCADA_DEFAULT_IV,
) -> str:
    """Compatível byte a byte com ScadaUtils.Encrypt(string)."""
    raw = (password or "").encode("utf-8")
    return aes256_cbc_encrypt(raw, secret_key, iv).hex().upper()


def decrypt_password(
    hex_cipher: str,
    secret_key: bytes = SCADA_DEFAULT_SECRET_KEY,
    iv: bytes = SCADA_DEFAULT_IV,
) -> str:
    """Compatível byte a byte com ScadaUtils.Decrypt(string)."""
    cleaned = "".join((hex_cipher or "").split())
    if not cleaned:
        return ""
    raw = bytes.fromhex(cleaned)
    return aes256_cbc_decrypt(raw, secret_key, iv).decode("utf-8")


def generate_secret_key_hex() -> str:
    """Gera SecretKey CSPRNG de 32 bytes (64 caracteres hex maiúsculos)."""
    return secrets.token_bytes(SCADA_SECRET_KEY_SIZE).hex().upper()


def generate_app_password(length: int = 32) -> str:
    """Gera senha CSPRNG segura para contas de aplicação (~192 bits para 32 chars)."""
    if length < 16:
        raise ValueError("comprimento mínimo da senha de aplicação é 16 caracteres")
    return "".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(length))


# ---------------------------------------------------------------------------
# Manipulação de arquivos XML, backup 0700 e rollback
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RapidPaths:
    scada_root: Path
    server_xml: Path
    comm_xml: Path
    web_xml: Path
    agent_xml: Path
    user_dat: Path

    @classmethod
    def from_root(cls, root: Path) -> "RapidPaths":
        return cls(
            scada_root=root,
            server_xml=root / "ScadaServer" / "Config" / "ScadaServerConfig.xml",
            comm_xml=root / "ScadaComm" / "Config" / "ScadaCommConfig.xml",
            web_xml=root / "ScadaWeb" / "Config" / "ScadaWebConfig.xml",
            agent_xml=root / "ScadaAgent" / "Config" / "ScadaAgentConfig.xml",
            user_dat=root / "BaseDAT" / "user.dat",
        )

    def all_files(self) -> list[tuple[str, Path]]:
        return [
            ("ScadaServerConfig.xml", self.server_xml),
            ("ScadaCommConfig.xml", self.comm_xml),
            ("ScadaWebConfig.xml", self.web_xml),
            ("ScadaAgentConfig.xml", self.agent_xml),
            ("user.dat", self.user_dat),
        ]

    def by_label(self) -> dict[str, Path]:
        return dict(self.all_files())


RAPID_SERVICES_START_ORDER: tuple[str, ...] = (
    "scadaserver6.service",
    "scadacomm6.service",
    "scadaweb6.service",
    "scadaagent6.service",
)
RAPID_SERVICES_STOP_ORDER: tuple[str, ...] = (
    "scadaweb6.service",
    "scadacomm6.service",
    "scadaagent6.service",
    "scadaserver6.service",
)


class SystemdServiceController:
    """Controlador de serviços Rapid SCADA (injetável para testes sem systemd)."""

    def is_active(self, service: str) -> bool:
        proc = subprocess.run(["systemctl", "is-active", "--quiet", service], check=False)
        return proc.returncode == 0

    def stop(self, service: str) -> None:
        subprocess.run(["systemctl", "stop", service], check=True)

    def start(self, service: str) -> None:
        subprocess.run(["systemctl", "start", service], check=True)


def _reject_symlink_chain(path: Path, *, root: Path | None = None, label: str = "") -> None:
    """Recusa symlink em ``path`` e em TODOS os seus diretórios ancestrais.

    Quando ``root`` é informado, exige também que o realpath de ``path`` permaneça
    estritamente dentro do realpath de ``root``.
    """
    desc = f" ({label})" if label else ""
    cur = path
    while True:
        if cur.is_symlink():
            raise ValueError(f"symlink recusado na cadeia de diretórios{desc}: {cur}")
        parent = cur.parent
        if parent == cur:
            break
        cur = parent

    if root is not None:
        if root.is_symlink():
            raise ValueError(f"diretório raiz é symlink (recusado){desc}: {root}")
        resolved_root = Path(os.path.realpath(str(root)))
        resolved_path = Path(os.path.realpath(str(path)))
        if resolved_path != resolved_root and not resolved_path.is_relative_to(resolved_root):
            raise ValueError(
                f"caminho escapa da raiz autorizada ({resolved_root}){desc}: {resolved_path}"
            )


def _reject_symlink(path: Path, label: str = "") -> None:
    _reject_symlink_chain(path, label=label)


_FIXED_RAPID_RELPATHS: dict[str, Path] = {
    "ScadaServerConfig.xml": Path("ScadaServer") / "Config" / "ScadaServerConfig.xml",
    "ScadaCommConfig.xml": Path("ScadaComm") / "Config" / "ScadaCommConfig.xml",
    "ScadaWebConfig.xml": Path("ScadaWeb") / "Config" / "ScadaWebConfig.xml",
    "ScadaAgentConfig.xml": Path("ScadaAgent") / "Config" / "ScadaAgentConfig.xml",
    "user.dat": Path("BaseDAT") / "user.dat",
}


def _validate_target_paths(paths: RapidPaths) -> None:
    _reject_symlink_chain(paths.scada_root, label="scada_root")
    resolved_root = Path(os.path.realpath(str(paths.scada_root)))
    for label, target in paths.all_files():
        _reject_symlink_chain(target, root=paths.scada_root, label=label)
        expected_real = resolved_root / _FIXED_RAPID_RELPATHS[label]
        actual_real = Path(os.path.realpath(str(target)))
        if actual_real != expected_real:
            raise ValueError(
                f"caminho real de {label} diverge do caminho fixo esperado: "
                f"{actual_real} != {expected_real}"
            )
        if not target.is_file():
            raise FileNotFoundError(f"arquivo obrigatório ausente: {target}")


def _validate_backup_dir_security(
    backup_dir: Path,
    backup_root: Path,
    *,
    expected_uid: int | None = None,
    stat_fn: Callable[[Path], Any] | None = None,
    enforce_posix_checks: bool | None = None,
) -> Path:
    """Valida que backup_dir está dentro de backup_root, sem symlinks em toda a cadeia, 0700 e dono root (POSIX)."""
    _reject_symlink_chain(backup_root, label="backup_root")
    _reject_symlink_chain(backup_dir, root=backup_root, label="backup_dir")
    if not backup_root.is_dir():
        raise FileNotFoundError(f"diretório raiz de backup ausente: {backup_root}")
    if not backup_dir.is_dir():
        raise FileNotFoundError(f"diretório de backup ausente: {backup_dir}")

    resolved_root = Path(os.path.realpath(str(backup_root)))
    resolved_dir = Path(os.path.realpath(str(backup_dir)))
    if resolved_dir == resolved_root or resolved_dir.parent != resolved_root:
        raise ValueError(
            f"backup fora do diretório de backup autorizado ({resolved_root}): {resolved_dir}"
        )

    check_posix = (os.name != "nt") if enforce_posix_checks is None else enforce_posix_checks
    if check_posix:
        st_fn = stat_fn or (lambda p: p.lstat())
        dir_st = st_fn(resolved_dir)
        mode = stat.S_IMODE(dir_st.st_mode)
        if mode != 0o700:
            raise PermissionError(
                f"permissão insegura no diretório de backup {resolved_dir}: {oct(mode)} (exigido 0o700)"
            )
        if expected_uid is None:
            geteuid = getattr(os, "geteuid", None)
            expected_uid = 0 if (geteuid is None or geteuid() == 0) else geteuid()
        owner_uid = getattr(dir_st, "st_uid", None)
        if owner_uid != expected_uid:
            raise PermissionError(
                f"dono inválido no diretório de backup {resolved_dir}: uid={owner_uid} (exigido uid={expected_uid})"
            )

    return resolved_dir


def _atomic_write_bytes(path: Path, data: bytes, *, new_file_mode: int | None = None) -> None:
    """Escrita atômica (mkstemp no destino + fchmod/fchown preservando modo/dono + fsync + os.replace)."""
    _reject_symlink(path, path.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        previous = path.stat()
    except FileNotFoundError:
        previous = None
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    fchmod = getattr(os, "fchmod", None)
    fchown = getattr(os, "fchown", None)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            if previous is not None:
                if fchmod is not None:
                    fchmod(fh.fileno(), stat.S_IMODE(previous.st_mode))
                if fchown is not None:
                    try:
                        fchown(fh.fileno(), previous.st_uid, previous.st_gid)
                    except PermissionError:
                        pass
            elif new_file_mode is not None:
                if fchmod is not None:
                    fchmod(fh.fileno(), new_file_mode)
                if fchown is not None:
                    try:
                        fchown(fh.fileno(), -1, path.parent.stat().st_gid)
                    except PermissionError:
                        pass
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        if os.name != "nt":
            try:
                dir_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
    except Exception:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def _update_user_dat_password(user_dat: Path, user_id: int, new_hash: str) -> None:
    """Substitui apenas o bloco da linha UserID em BaseDAT/user.dat, preservando o restante byte a byte."""
    fields, rows = rapid_dat.read_table(str(user_dat))
    matches = [idx for idx, row in enumerate(rows) if int(row.get("UserID") or 0) == int(user_id)]
    if len(matches) != 1:
        raise ValueError(f"{user_dat}: UserID={user_id} encontrado {len(matches)} vezes (esperado 1)")
    idx = matches[0]
    raw = user_dat.read_bytes()
    spans = rapid_dat._row_spans(raw, len(fields))
    start, end = spans[idx]
    updated_row = {**rows[idx], "Password": new_hash}
    new_block = rapid_dat._encode_row(fields, updated_row)
    _atomic_write_bytes(user_dat, raw[:start] + new_block + raw[end:])
    # Releitura e verificação de CRC-16 + integridade
    _, verified_rows = rapid_dat.read_table(str(user_dat))
    verified = [r for r in verified_rows if int(r.get("UserID") or 0) == int(user_id)]
    if len(verified) != 1 or verified[0].get("Password") != new_hash:
        raise RuntimeError(f"{user_dat}: validação pós-escrita falhou para UserID={user_id}")


class _RotationInterrupted(BaseException):
    """Exceção controlada disparada por trap de sinal (SIGTERM/SIGINT/SIGHUP) para acionar rollback."""

    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"operação interrompida por sinal {signum}")


@contextlib.contextmanager
def _signal_trap() -> Iterator[None]:
    """Captura SIGTERM/SIGINT (e SIGHUP em POSIX) durante a transação para garantir rollback."""
    trapped: list[tuple[int, Any]] = []

    def _handler(signum: int, _frame: Any) -> None:
        raise _RotationInterrupted(signum)

    for sig_name in ("SIGTERM", "SIGINT", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            prev = signal.getsignal(sig)
            signal.signal(sig, _handler)
            trapped.append((sig, prev))
        except (OSError, ValueError):
            pass
    try:
        yield
    finally:
        for sig, prev in trapped:
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass


@contextlib.contextmanager
def _exclusive_operation_lock(backup_root: Path) -> Iterator[Path]:
    """Lock exclusivo (fcntl.flock em POSIX / msvcrt.locking em Windows) impedindo apply/rollback concorrente."""
    _reject_symlink_chain(backup_root, label="backup_root")
    backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = backup_root / ".rotation.lock"
    _reject_symlink_chain(lock_path, root=backup_root, label="rotation.lock")

    flags = os.O_CREAT | os.O_RDWR
    fd = os.open(str(lock_path), flags, 0o600)
    locked = False
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is not None:
            fchmod(fd, 0o600)
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                raise RuntimeError(
                    f"outra operação de rotação/rollback já está em andamento ({lock_path})"
                ) from exc
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                raise RuntimeError(
                    f"outra operação de rotação/rollback já está em andamento ({lock_path})"
                ) from exc
        yield lock_path
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _journal_path(backup_root: Path) -> Path:
    return backup_root / ".rotation-journal.json"


def _read_journal(backup_root: Path) -> dict[str, Any] | None:
    jp = _journal_path(backup_root)
    if not jp.exists():
        return None
    _reject_symlink_chain(jp, root=backup_root, label="rotation-journal")
    return json.loads(jp.read_text(encoding="utf-8"))


def _write_journal(backup_root: Path, payload: dict[str, Any]) -> Path:
    jp = _journal_path(backup_root)
    _reject_symlink_chain(jp, root=backup_root, label="rotation-journal")
    _atomic_write_bytes(
        jp,
        (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
        new_file_mode=0o600,
    )
    return jp


def _clear_journal(backup_root: Path) -> None:
    jp = _journal_path(backup_root)
    if jp.exists():
        _reject_symlink_chain(jp, root=backup_root, label="rotation-journal")
        jp.unlink()


def _apply_and_verify_metadata(
    target: Path,
    entry: dict[str, Any],
    *,
    chmod_fn: Callable[[Path, int], None] | None = None,
    chown_fn: Callable[[Path, int, int], None] | None = None,
    stat_fn: Callable[[Path], Any] | None = None,
    enforce_posix_checks: bool | None = None,
) -> None:
    """Restaura modo e dono/grupo e VERIFICA resultado (nunca engole falhas silenciosamente)."""
    check_posix = (os.name != "nt") if enforce_posix_checks is None else enforce_posix_checks
    do_chmod = chmod_fn or (lambda p, m: os.chmod(p, m))
    do_stat = stat_fn or (lambda p: p.lstat())

    expected_mode = entry.get("mode")
    if expected_mode is not None:
        mode_int = int(expected_mode)
        do_chmod(target, mode_int)
        if check_posix:
            actual_mode = stat.S_IMODE(do_stat(target).st_mode)
            if actual_mode != mode_int:
                raise PermissionError(
                    f"falha ao restaurar modo em {target}: esperado {oct(mode_int)}, atual {oct(actual_mode)}"
                )

    if check_posix and entry.get("uid") is not None and entry.get("gid") is not None:
        expected_uid = int(entry["uid"])
        expected_gid = int(entry["gid"])
        do_chown = chown_fn or (lambda p, u, g: os.chown(p, u, g))
        cur_st = do_stat(target)
        if getattr(cur_st, "st_uid", None) != expected_uid or getattr(cur_st, "st_gid", None) != expected_gid:
            do_chown(target, expected_uid, expected_gid)
            after_st = do_stat(target)
            if (
                getattr(after_st, "st_uid", None) != expected_uid
                or getattr(after_st, "st_gid", None) != expected_gid
            ):
                raise PermissionError(
                    f"falha ao restaurar dono/grupo em {target}: "
                    f"esperado {expected_uid}:{expected_gid}, atual "
                    f"{getattr(after_st, 'st_uid', None)}:{getattr(after_st, 'st_gid', None)}"
                )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_xml(path: Path) -> ET.ElementTree:
    _reject_symlink(path, path.name)
    if not path.is_file():
        raise FileNotFoundError(f"arquivo XML ausente: {path}")
    return ET.parse(path)


def _get_or_create_child(parent: ET.Element, tag: str) -> ET.Element:
    child = parent.find(tag)
    if child is None:
        child = ET.SubElement(parent, tag)
    return child


def _serialize_xml(tree: ET.ElementTree) -> bytes:
    root = tree.getroot()
    if hasattr(ET, "indent"):
        ET.indent(tree, space="  ")
    body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if not body.endswith(b"\n"):
        body += b"\n"
    return body


def _create_backup(paths: RapidPaths, backup_root: Path) -> Path:
    _reject_symlink(backup_root, "backup_root")
    _validate_target_paths(paths)
    backup_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(backup_root, 0o700)
    except OSError:
        pass
    ts = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    suffix = secrets.token_hex(3)
    backup_dir = backup_root / f"rapid-secrets-{ts}-{suffix}"
    backup_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
    try:
        os.chmod(backup_dir, 0o700)
    except OSError:
        pass

    manifest: dict[str, Any] = {
        "createdAtUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "scadaRoot": str(paths.scada_root.resolve()),
        "files": [],
    }
    for label, src in paths.all_files():
        st = src.lstat()
        dst = backup_dir / label
        shutil.copy2(src, dst)
        try:
            os.chmod(dst, 0o600)
        except OSError:
            pass
        manifest["files"].append({
            "label": label,
            "target": str(src.resolve()),
            "mode": stat.S_IMODE(st.st_mode),
            "uid": getattr(st, "st_uid", None),
            "gid": getattr(st, "st_gid", None),
            "sha256": _sha256_file(src),
        })

    manifest_path = backup_dir / "manifest.json"
    _atomic_write_bytes(
        manifest_path,
        (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
        new_file_mode=0o600,
    )
    return backup_dir


def _stage_verified_backup(
    backup_dir: Path,
    *,
    paths: RapidPaths,
    backup_root: Path,
    expected_uid: int | None = None,
    stat_fn: Callable[[Path], Any] | None = None,
    enforce_posix_checks: bool | None = None,
) -> tuple[Path, list[tuple[str, Path, dict[str, Any], bytes]]]:
    """Valida integralmente backup_dir, manifesto, permissões, symlinks, destinos fixos e SHA-256."""
    resolved_dir = _validate_backup_dir_security(
        backup_dir,
        backup_root,
        expected_uid=expected_uid,
        stat_fn=stat_fn,
        enforce_posix_checks=enforce_posix_checks,
    )
    _reject_symlink_chain(paths.scada_root, label="scada_root")
    resolved_scada_root = Path(os.path.realpath(str(paths.scada_root)))

    manifest_path = resolved_dir / "manifest.json"
    _reject_symlink_chain(manifest_path, root=backup_root, label="manifest.json")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"manifest.json ausente no backup: {resolved_dir}")

    check_posix = (os.name != "nt") if enforce_posix_checks is None else enforce_posix_checks
    if check_posix:
        st_fn = stat_fn or (lambda p: p.lstat())
        mst = st_fn(manifest_path)
        if expected_uid is None:
            geteuid = getattr(os, "geteuid", None)
            expected_uid = 0 if (geteuid is None or geteuid() == 0) else geteuid()
        if getattr(mst, "st_uid", None) != expected_uid:
            raise PermissionError(
                f"dono inválido em manifest.json: uid={getattr(mst, 'st_uid', None)} (exigido uid={expected_uid})"
            )
        if (stat.S_IMODE(mst.st_mode) & 0o077) != 0:
            raise PermissionError(
                f"permissão insegura em manifest.json: {oct(stat.S_IMODE(mst.st_mode))}"
            )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("files") or []
    allowed_targets = paths.by_label()

    if len(files) != len(allowed_targets):
        raise ValueError(
            f"manifest.json inválido: esperado {len(allowed_targets)} arquivos fixos, encontrado {len(files)}"
        )

    staged: list[tuple[str, Path, dict[str, Any], bytes]] = []
    seen_labels: set[str] = set()
    for entry in files:
        label = str(entry.get("label") or "")
        if label not in allowed_targets:
            raise ValueError(f"arquivo não permitido no manifesto de rollback: {label!r}")
        if label in seen_labels:
            raise ValueError(f"arquivo duplicado no manifesto de rollback: {label!r}")
        seen_labels.add(label)

        target = allowed_targets[label]
        _reject_symlink_chain(target, root=paths.scada_root, label=f"destino:{label}")
        expected_real_target = resolved_scada_root / _FIXED_RAPID_RELPATHS[label]
        actual_real_target = Path(os.path.realpath(str(target)))
        if actual_real_target != expected_real_target:
            raise ValueError(
                f"destino real de {label} fora dos 5 caminhos fixos do Rapid: "
                f"{actual_real_target} != {expected_real_target}"
            )

        declared_target = entry.get("target")
        if declared_target is not None:
            if Path(os.path.realpath(str(declared_target))) != expected_real_target:
                raise ValueError(
                    f"caminho de destino divergente no manifesto para {label}: "
                    f"{declared_target!r} != {str(expected_real_target)!r}"
                )

        src = resolved_dir / label
        _reject_symlink_chain(src, root=backup_root, label=f"backup:{label}")
        if not src.is_file():
            raise FileNotFoundError(f"arquivo ausente no backup: {src}")
        expected_sha = str(entry.get("sha256") or "")
        actual_sha = _sha256_file(src)
        if not expected_sha or actual_sha != expected_sha:
            raise ValueError(
                f"SHA-256 divergente no backup para {label}: "
                f"esperado {expected_sha}, atual {actual_sha}"
            )
        staged.append((label, target, entry, src.read_bytes()))

    return resolved_dir, staged


def restore_backup(
    backup_dir: Path,
    *,
    paths: RapidPaths,
    backup_root: Path,
    expected_uid: int | None = None,
    stat_fn: Callable[[Path], Any] | None = None,
    chmod_fn: Callable[[Path, int], None] | None = None,
    chown_fn: Callable[[Path, int, int], None] | None = None,
    enforce_posix_checks: bool | None = None,
) -> dict[str, Any]:
    """Restaura os 5 arquivos fixos do Rapid a partir de backup autorizado, validando SHA-256, sem symlinks e metadados."""
    resolved_dir, staged = _stage_verified_backup(
        backup_dir,
        paths=paths,
        backup_root=backup_root,
        expected_uid=expected_uid,
        stat_fn=stat_fn,
        enforce_posix_checks=enforce_posix_checks,
    )

    restored: list[str] = []
    for label, target, entry, data in staged:
        _atomic_write_bytes(target, data)
        _apply_and_verify_metadata(
            target,
            entry,
            chmod_fn=chmod_fn,
            chown_fn=chown_fn,
            stat_fn=stat_fn,
            enforce_posix_checks=enforce_posix_checks,
        )
        restored.append(label)

    return {"backupDir": str(resolved_dir), "restored": restored}


def _find_user_row(rows: list[dict[str, Any]], username: str) -> dict[str, Any]:
    wanted = (username or "").strip().lower()
    if not wanted:
        raise ValueError("Username de aplicação vazio no XML")
    matches = [r for r in rows if str(r.get("Name") or "").strip().lower() == wanted]
    if not matches:
        raise KeyError(f"usuário '{username}' não encontrado em BaseDAT/user.dat")
    if len(matches) != 1:
        raise ValueError(f"usuário '{username}' aparece {len(matches)} vezes em user.dat")
    return matches[0]


def inspect_rapid_config(paths: RapidPaths) -> dict[str, Any]:
    """Lê e valida os 4 XMLs + user.dat sem exibir nenhum segredo."""
    server_tree = _parse_xml(paths.server_xml)
    comm_tree = _parse_xml(paths.comm_xml)
    web_tree = _parse_xml(paths.web_xml)
    agent_tree = _parse_xml(paths.agent_xml)
    fields, user_rows = rapid_dat.read_table(str(paths.user_dat))

    field_names = {f.name for f in fields}
    for required in ("UserID", "Name", "Password"):
        if required not in field_names:
            raise ValueError(f"user.dat sem campo obrigatório {required}")

    server_listener = server_tree.getroot().find("ListenerOptions")
    comm_conn = comm_tree.getroot().find("ConnectionOptions")
    web_conn = web_tree.getroot().find("ConnectionOptions")
    agent_listener = agent_tree.getroot().find("ListenerOptions")
    if server_listener is None:
        raise ValueError("ScadaServerConfig.xml sem <ListenerOptions>")
    if comm_conn is None:
        raise ValueError("ScadaCommConfig.xml sem <ConnectionOptions>")
    if web_conn is None:
        raise ValueError("ScadaWebConfig.xml sem <ConnectionOptions>")
    if agent_listener is None:
        raise ValueError("ScadaAgentConfig.xml sem <ListenerOptions>")

    comm_user = (comm_conn.findtext("Username") or "").strip()
    web_user = (web_conn.findtext("Username") or "").strip()
    comm_row = _find_user_row(user_rows, comm_user)
    web_row = _find_user_row(user_rows, web_user)

    rev_node = agent_tree.getroot().find("ReverseConnection")
    rev_enabled = bool(rev_node is not None and (rev_node.attrib.get("enabled") or "").lower() == "true")

    # Validação de consistência atual (booleanos apenas — nunca expõe valores)
    srv_key = (server_listener.findtext("SecretKey") or "").strip().upper()
    comm_key = (comm_conn.findtext("SecretKey") or "").strip().upper()
    web_key = (web_conn.findtext("SecretKey") or "").strip().upper()
    agent_key = (agent_listener.findtext("SecretKey") or "").strip().upper()

    def _check_xml_pw_matches_dat(conn_node: ET.Element, row: dict[str, Any]) -> bool:
        enc = (conn_node.findtext("Password") or "").strip()
        if not enc:
            return False
        try:
            plain = decrypt_password(enc)
        except Exception:
            return False
        return str(row.get("Password") or "") == get_password_hash(int(row["UserID"]), plain)

    return {
        "scadaRoot": str(paths.scada_root),
        "usersCount": len(user_rows),
        "commUsername": comm_user,
        "commUserId": int(comm_row["UserID"]),
        "webUsername": web_user,
        "webUserId": int(web_row["UserID"]),
        "agentReverseConnectionEnabled": rev_enabled,
        "secretKeyLengths": {
            "server": len(srv_key),
            "comm": len(comm_key),
            "web": len(web_key),
            "agent": len(agent_key),
        },
        "serverCommWebSecretKeyMatch": bool(srv_key and srv_key == comm_key == web_key),
        "commPasswordMatchesUserDat": _check_xml_pw_matches_dat(comm_conn, comm_row),
        "webPasswordMatchesUserDat": _check_xml_pw_matches_dat(web_conn, web_row),
    }


def _stop_services_in_order(
    controller: SystemdServiceController, services: list[str]
) -> list[str]:
    """Para serviços na STOP_ORDER; se falhar no meio, religa os já parados e NUNCA engole falha ao religar."""
    stopped: list[str] = []
    wanted = set(services)
    try:
        for svc in RAPID_SERVICES_STOP_ORDER:
            if svc in wanted:
                controller.stop(svc)
                stopped.append(svc)
    except BaseException as exc:
        restart_errors: list[str] = []
        stopped_set = set(stopped)
        for svc in RAPID_SERVICES_START_ORDER:
            if svc in stopped_set:
                try:
                    controller.start(svc)
                    if not controller.is_active(svc):
                        restart_errors.append(f"{svc}: não ficou ativo após religamento")
                except Exception as r_exc:
                    restart_errors.append(f"{svc}: {type(r_exc).__name__}: {r_exc}")
        if restart_errors:
            raise RuntimeError(
                f"falha na parada parcial ({type(exc).__name__}: {exc}); "
                f"FALHA ao religar serviços já parados: {'; '.join(restart_errors)}"
            ) from exc
        raise
    return stopped


def _compensate_restart_services(
    controller: SystemdServiceController, services: list[str]
) -> tuple[list[str], list[str]]:
    """Tenta religar todos os serviços originalmente ativos e retorna (religados, erros) sem engolir falhas."""
    religated: list[str] = []
    errors: list[str] = []
    wanted = set(services)
    for svc in RAPID_SERVICES_START_ORDER:
        if svc not in wanted:
            continue
        try:
            if not controller.is_active(svc):
                controller.start(svc)
            if not controller.is_active(svc):
                errors.append(f"{svc}: permaneceu inativo após start")
            else:
                religated.append(svc)
        except Exception as exc:
            errors.append(f"{svc}: {type(exc).__name__}: {exc}")
    return religated, errors


def _start_and_verify_services(
    controller: SystemdServiceController,
    services: list[str],
    post_start_verify: Callable[[list[str]], None] | None = None,
) -> list[str]:
    started: list[str] = []
    wanted = set(services)
    for svc in RAPID_SERVICES_START_ORDER:
        if svc not in wanted:
            continue
        controller.start(svc)
        if not controller.is_active(svc):
            raise RuntimeError(f"serviço {svc} não permaneceu ativo após start")
        started.append(svc)
    if post_start_verify is not None:
        post_start_verify(started)
    return started


_AUTH_ERROR_MARKERS: tuple[str, ...] = (
    "invalid credentials",
    "secret keys do not match",
    "unable to connect",
    "failed to connect",
    "access denied",
    "authentication failed",
    "login failed",
    "incorrect username or password",
    "wrong password",
)


_LOG_LINE_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s+)?"
    r"(?:\[[^\]]+\]\s+)?(?:<[^>]+>\s+)?(?P<msg>.+?)\s*$"
)


@dataclass(frozen=True)
class LogCursor:
    path: Path
    offset: int
    inode: int | None
    existed: bool


def _server_log_confirms_user_login(server_log_delta: str, username: str) -> bool:
    """Confirma linha COMPLETA no delta pós-offset de ScadaServer.log com a mensagem EXATA de ServerListener.cs.

    - Não depende de parsing de timestamp: a garantia temporal vem exclusivamente do cursor (offset + inode).
    - Recusa substrings embutidas em texto arbitrário (exige linha inteira casada).
    - Mensagens genéricas de TCP/sessão ('Client connected', 'Session created') NÃO são aceitas.
    """
    uname = (username or "").strip().lower()
    if not uname or not server_log_delta:
        return False
    expected_messages = {
        f"user {uname} is successfully authenticated",
        f"checking username and password for user {uname} is successful",
        f"пользователь {uname} успешно аутентифицирован",
    }
    for raw_line in server_log_delta.splitlines():
        m = _LOG_LINE_RE.match(raw_line.strip())
        if not m:
            continue
        msg = m.group("msg").strip().lower()
        if msg in expected_messages:
            return True
    return False


def _validate_log_file_origin(
    path: Path,
    log_root: Path,
    paths: RapidPaths,
    *,
    stat_fn: Callable[[Path], Any] | None = None,
    enforce_posix_checks: bool | None = None,
) -> None:
    """Valida que o arquivo de log está sob raiz autorizada, sem symlinks e sem escrita mundial/dono não confiável."""
    allowed_roots = (log_root, paths.scada_root)
    chosen_root = next(
        (r for r in allowed_roots if Path(os.path.realpath(str(path))).is_relative_to(Path(os.path.realpath(str(r))))),
        None,
    )
    if chosen_root is None:
        raise ValueError(f"arquivo de log fora das raízes autorizadas ({log_root}, {paths.scada_root}): {path}")
    _reject_symlink_chain(path, root=chosen_root, label=f"log:{path.name}")

    check_posix = (os.name != "nt") if enforce_posix_checks is None else enforce_posix_checks
    if check_posix and path.is_file():
        st_fn = stat_fn or (lambda p: p.lstat())
        lst = st_fn(path)
        mode = stat.S_IMODE(lst.st_mode)
        if (mode & 0o002) != 0:
            raise PermissionError(f"arquivo de log world-writable recusado: {path} ({oct(mode)})")
        allowed_uids = {0}
        geteuid = getattr(os, "geteuid", None)
        if geteuid is not None:
            allowed_uids.add(geteuid())
        try:
            allowed_uids.add(st_fn(paths.server_xml).st_uid)
        except OSError:
            pass
        if getattr(lst, "st_uid", None) not in allowed_uids:
            raise PermissionError(
                f"dono não confiável no arquivo de log {path}: uid={getattr(lst, 'st_uid', None)}"
            )


def _snapshot_log_cursors(
    log_files: dict[str, Path],
    *,
    stat_fn: Callable[[Path], Any] | None = None,
) -> dict[str, LogCursor]:
    """Captura (offset em bytes, inode) de cada log ANTES de subir os serviços."""
    st_fn = stat_fn or (lambda p: p.lstat())
    cursors: dict[str, LogCursor] = {}
    for key, path in log_files.items():
        if path.is_file():
            st = st_fn(path)
            cursors[key] = LogCursor(
                path=path,
                offset=int(st.st_size),
                inode=getattr(st, "st_ino", None),
                existed=True,
            )
        else:
            cursors[key] = LogCursor(path=path, offset=0, inode=None, existed=False)
    return cursors


def _read_log_delta_strict(
    cursor: LogCursor,
    *,
    stat_fn: Callable[[Path], Any] | None = None,
) -> str:
    """Abre o arquivo UMA vez e valida (inode, tamanho) via os.fstat(fd) no mesmo descritor (sem corrida TOCTOU)."""
    path = cursor.path
    try:
        fh = path.open("rb")
    except FileNotFoundError:
        if cursor.existed:
            raise RuntimeError(
                f"rotação/remoção detectada em {path.name} durante verificação de autenticação (falha segura)"
            )
        return ""
    with fh:
        st = stat_fn(path) if stat_fn is not None else os.fstat(fh.fileno())
        cur_size = int(st.st_size)
        cur_ino = getattr(st, "st_ino", None)
        if cursor.existed:
            if cursor.inode is not None and cur_ino is not None and cur_ino != cursor.inode:
                raise RuntimeError(
                    f"rotação de log detectada em {path.name} (inode {cursor.inode} -> {cur_ino}); falha segura"
                )
            if cur_size < cursor.offset:
                raise RuntimeError(
                    f"truncamento/rotação de log detectada em {path.name} "
                    f"(tamanho {cur_size} < offset {cursor.offset}); falha segura"
                )
        fh.seek(cursor.offset)
        return fh.read().decode("utf-8", errors="replace")


def _resolve_rapid_log_files(paths: RapidPaths, log_root: Path | None) -> dict[str, Path]:
    base = log_root if log_root is not None else Path("/var/log/scada")
    candidates = {
        "server": [
            base / "ScadaServer" / "Log" / "ScadaServer.log",
            paths.scada_root / "ScadaServer" / "Log" / "ScadaServer.log",
        ],
        "comm": [
            base / "ScadaComm" / "Log" / "ScadaComm.log",
            paths.scada_root / "ScadaComm" / "Log" / "ScadaComm.log",
        ],
        "web": [
            base / "ScadaWeb" / "Log" / "ScadaWeb.log",
            paths.scada_root / "ScadaWeb" / "Log" / "ScadaWeb.log",
        ],
    }
    resolved: dict[str, Path] = {}
    for key, opts in candidates.items():
        chosen = next((p for p in opts if p.is_file()), opts[0])
        resolved[key] = chosen
    return resolved


def _verify_reader_auth(reader_bin: Path, comm_xml: Path) -> bool:
    """Executa RcRapidReader (ScadaCommon.dll) contra ScadaCommConfig.xml para provar login real no ScadaServer."""
    if not reader_bin.is_file():
        return False
    proc = subprocess.run(
        [str(reader_bin), str(comm_xml), "current", "1"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"RcRapidReader falhou ao autenticar no ScadaServer (rc={proc.returncode})"
        )
    return True


def verify_rapid_post_start_auth(
    paths: RapidPaths,
    started_services: list[str],
    *,
    comm_username: str,
    web_username: str,
    controller: SystemdServiceController,
    log_cursors: dict[str, LogCursor],
    log_root: Path,
    reader_bin: Path | None = None,
    timeout_s: float = 30.0,
    poll_interval_s: float = 0.5,
    stat_fn: Callable[[Path], Any] | None = None,
    enforce_posix_checks: bool | None = None,
) -> dict[str, Any]:
    """Verificador REAL pós-subida (fail-closed) baseado exclusivamente em offset+inode pós-subida."""
    for cursor in log_cursors.values():
        _validate_log_file_origin(
            cursor.path,
            log_root,
            paths,
            stat_fn=stat_fn,
            enforce_posix_checks=enforce_posix_checks,
        )

    started_set = set(started_services)
    missing_apps = [
        svc for svc in ("scadacomm6.service", "scadaweb6.service")
        if svc not in started_set or not controller.is_active(svc)
    ]
    if missing_apps:
        raise RuntimeError(
            "autenticação pós-subida não confirmada: serviços de aplicação não iniciados/inativos: "
            + ", ".join(missing_apps)
        )
    comm_ok = False
    web_ok = False
    reader_verified = False

    deadline = time.monotonic() + max(0.2, float(timeout_s))
    last_reason = "sem evidência de autenticação pós-subida nos logs/leitor"

    while True:
        # 1. Todos os serviços iniciados precisam continuar ativos
        for svc in started_services:
            if not controller.is_active(svc):
                raise RuntimeError(f"serviço {svc} caiu durante verificação de autenticação pós-subida")

        # 2. Lê exclusivamente os bytes escritos DEPOIS do offset capturado antes de subir (falha em rotação/inode)
        srv_delta = _read_log_delta_strict(log_cursors["server"], stat_fn=stat_fn)
        comm_delta = _read_log_delta_strict(log_cursors["comm"], stat_fn=stat_fn)
        web_delta = _read_log_delta_strict(log_cursors["web"], stat_fn=stat_fn)

        # 3. Qualquer marcador de erro de credencial/chave falha imediatamente
        for name, text in (("ScadaServer.log", srv_delta), ("ScadaComm.log", comm_delta), ("ScadaWeb.log", web_delta)):
            low = text.lower()
            for marker in _AUTH_ERROR_MARKERS:
                if marker in low:
                    raise RuntimeError(f"erro de autenticação detectado em {name}: {marker}")

        # 4. Evidência ESPECÍFICA (linha completa pós-offset) de login de ScadaComm no ScadaServer
        if not comm_ok:
            if _server_log_confirms_user_login(srv_delta, comm_username):
                comm_ok = True
            elif reader_bin is not None and reader_bin.is_file():
                if _verify_reader_auth(reader_bin, paths.comm_xml):
                    comm_ok = True
                    reader_verified = True

        # 5. Evidência ESPECÍFICA (linha completa pós-offset) de login de ScadaWeb no ScadaServer
        if not web_ok:
            if _server_log_confirms_user_login(srv_delta, web_username):
                web_ok = True

        if comm_ok and web_ok:
            return {
                "commAuthenticated": comm_ok,
                "webAuthenticated": web_ok,
                "readerVerified": reader_verified,
            }

        missing = []
        if not comm_ok:
            missing.append(f"ScadaComm ({comm_username})")
        if not web_ok:
            missing.append(f"ScadaWeb ({web_username})")
        last_reason = "autenticação pós-subida não confirmada para: " + ", ".join(missing)

        if time.monotonic() >= deadline:
            raise RuntimeError(last_reason)
        time.sleep(min(poll_interval_s, max(0.05, deadline - time.monotonic())))


def rollback_rapid_secrets(
    backup_dir: Path,
    *,
    paths: RapidPaths,
    backup_root: Path,
    service_controller: SystemdServiceController | None = None,
    expected_uid: int | None = None,
    stat_fn: Callable[[Path], Any] | None = None,
    chmod_fn: Callable[[Path, int], None] | None = None,
    chown_fn: Callable[[Path, int, int], None] | None = None,
    enforce_posix_checks: bool | None = None,
    _inject_write_failure: bool = False,
    _inject_signal_during_write: int | None = None,
    _hold_lock: bool = True,
) -> dict[str, Any]:
    """Restaura backup com ciclo obrigatório de serviços, lock exclusivo, journal de intenção e trap de sinais."""
    lock_cm = _exclusive_operation_lock(backup_root) if _hold_lock else contextlib.nullcontext()
    with lock_cm, _signal_trap():
        # 1. Validação completa ANTES de tocar em serviços ou gravar journal
        resolved_dir, staged = _stage_verified_backup(
            backup_dir,
            paths=paths,
            backup_root=backup_root,
            expected_uid=expected_uid,
            stat_fn=stat_fn,
            enforce_posix_checks=enforce_posix_checks,
        )

        pending_journal = _read_journal(backup_root)
        if pending_journal is not None:
            j_dir = Path(os.path.realpath(str(pending_journal.get("backupDir") or "")))
            if j_dir != resolved_dir:
                raise RuntimeError(
                    f"journal pendente pertence a outro backup ({j_dir}); execute --recover primeiro"
                )

        controller = service_controller or SystemdServiceController()
        active_now = [
            svc for svc in RAPID_SERVICES_START_ORDER if controller.is_active(svc)
        ]
        # Se havia journal pendente para este backup, preserva SEMPRE a lista original de serviços do journal
        if pending_journal is not None:
            merged_set = set(pending_journal.get("previouslyActive") or []) | set(active_now)
            previously_active = [
                svc for svc in RAPID_SERVICES_START_ORDER if svc in merged_set
            ]
        else:
            previously_active = list(active_now)

        # Grava o MESMO journal de intenção do apply ANTES de parar serviços ou escrever arquivos
        journal_data: dict[str, Any] = {
            "state": "in_progress",
            "operation": "rollback",
            "backupDir": str(resolved_dir),
            "scadaRoot": str(Path(os.path.realpath(str(paths.scada_root)))),
            "previouslyActive": previously_active,
            "filesModified": False,
            "pid": os.getpid(),
            "startedAtUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _write_journal(backup_root, journal_data)

        services_stopped = False
        files_modified = False
        try:
            if active_now:
                _stop_services_in_order(controller, active_now)
                services_stopped = True

            files_modified = True
            journal_data["filesModified"] = True
            _write_journal(backup_root, journal_data)

            restored: list[str] = []
            for idx, (label, target, entry, data) in enumerate(staged):
                if idx == 2 and _inject_signal_during_write is not None:
                    raise _RotationInterrupted(_inject_signal_during_write)
                if idx == 2 and _inject_write_failure:
                    raise RuntimeError("falha simulada durante escrita no rollback")
                _atomic_write_bytes(target, data)
                _apply_and_verify_metadata(
                    target,
                    entry,
                    chmod_fn=chmod_fn,
                    chown_fn=chown_fn,
                    stat_fn=stat_fn,
                    enforce_posix_checks=enforce_posix_checks,
                )
                restored.append(label)

            restarted: list[str] = []
            if previously_active:
                restarted = _start_and_verify_services(controller, previously_active)
                services_stopped = False

            # Só limpa o journal depois que os 5 arquivos e todos os serviços estão restaurados e ativos
            _clear_journal(backup_root)

            return {
                "backupDir": str(resolved_dir),
                "restored": restored,
                "restartedServices": restarted,
            }
        except BaseException as exc:
            comp_errors: list[str] = []
            if not files_modified:
                if services_stopped and previously_active:
                    _rel, comp_errors = _compensate_restart_services(controller, previously_active)
                if not comp_errors and pending_journal is None:
                    _clear_journal(backup_root)
                if comp_errors:
                    raise RuntimeError(
                        f"rollback abortado antes de gravar ({type(exc).__name__}: {exc}); "
                        f"FALHA ao religar serviços: {'; '.join(comp_errors)} (journal mantido para --recover)"
                    ) from exc
                raise

            # Se interrompido no meio da gravação do rollback, mantém journal gravado para --recover
            # e tenta religar serviços apenas se não houve erro de escrita parcial? NÃO: arquivos podem estar
            # parcialmente restaurados; mantém journal para --recover e reporta claramente!
            raise RuntimeError(
                f"rollback interrompido durante gravação ({type(exc).__name__}: {exc}); "
                f"journal mantido em {_journal_path(backup_root)} — execute --recover para concluir restauração e religar serviços"
            ) from exc


def recover_interrupted_rotation(
    *,
    paths: RapidPaths,
    backup_root: Path,
    service_controller: SystemdServiceController | None = None,
) -> dict[str, Any]:
    """Recupera transação interrompida usando .rotation-journal.json: SEMPRE restaura E religa serviços antes de limpar o journal."""
    with _exclusive_operation_lock(backup_root), _signal_trap():
        journal = _read_journal(backup_root)
        if not journal:
            raise FileNotFoundError(f"nenhum journal pendente encontrado em {backup_root}")
        backup_dir = Path(str(journal.get("backupDir") or ""))
        journal_scada_root = Path(os.path.realpath(str(journal.get("scadaRoot") or "")))
        if journal_scada_root != Path(os.path.realpath(str(paths.scada_root))):
            raise ValueError(
                f"journal pertence a outro scadaRoot: {journal_scada_root} != {paths.scada_root}"
            )
        previously_active = list(journal.get("previouslyActive") or [])
        controller = service_controller or SystemdServiceController()

        # Para qualquer serviço eventualmente ativo antes de restaurar integralmente
        active_now = [svc for svc in RAPID_SERVICES_START_ORDER if controller.is_active(svc)]
        if active_now:
            _stop_services_in_order(controller, active_now)

        restore_info = restore_backup(backup_dir, paths=paths, backup_root=backup_root)

        religated: list[str] = []
        if previously_active:
            religated, comp_errors = _compensate_restart_services(controller, previously_active)
            if comp_errors:
                raise RuntimeError(
                    f"recuperação restaurou arquivos de {restore_info['backupDir']}, "
                    f"mas FALHOU ao religar serviços: {'; '.join(comp_errors)} (journal mantido)"
                )

        # Só limpa o journal após restauração E religamento confirmados
        _clear_journal(backup_root)
        return {
            "status": "recovered",
            "backupDir": restore_info["backupDir"],
            "restored": restore_info["restored"],
            "restartedServices": religated,
        }


def rotate_rapid_secrets(
    paths: RapidPaths,
    *,
    backup_root: Path,
    agent_key_mode: str = "independent",
    password_length: int = 32,
    service_controller: SystemdServiceController | None = None,
    post_start_verify: Callable[[list[str]], Any] | None = None,
    log_root: Path | None = None,
    reader_bin: Path | None = None,
    auth_timeout_s: float = 30.0,
    auth_poll_interval_s: float = 0.5,
    stat_fn: Callable[[Path], Any] | None = None,
    enforce_posix_checks: bool | None = None,
    _inject_failure_after_xml: bool = False,
    _inject_signal_after_xml: int | None = None,
) -> dict[str, Any]:
    """Rotaciona SecretKey + senhas de aplicação com ciclo OBRIGATÓRIO de serviços, prova de auth, lock, journal e signal trap.

    - Sempre para serviços ativos antes de gravar, sobe após gravar e exige prova REAL de autenticação pós-offset.
    - Em qualquer erro ou sinal (SIGTERM/SIGINT/SIGHUP), executa rollback integral + religamento sem engolir falhas.
    """
    if agent_key_mode not in ("independent", "shared"):
        raise ValueError(f"agent_key_mode inválido: {agent_key_mode}")

    with _exclusive_operation_lock(backup_root), _signal_trap():
        pending_journal = _read_journal(backup_root)
        if pending_journal is not None:
            raise RuntimeError(
                f"transação anterior interrompida detectada em {_journal_path(backup_root)} "
                f"(backup={pending_journal.get('backupDir')}); execute --recover antes de nova rotação"
            )

        # 1. Pré-validação (inclui recusa de symlinks em toda a cadeia ancestral)
        _validate_target_paths(paths)
        pre = inspect_rapid_config(paths)

        controller = service_controller or SystemdServiceController()
        previously_active = [
            svc for svc in RAPID_SERVICES_START_ORDER if controller.is_active(svc)
        ]
        if not previously_active:
            raise RuntimeError(
                "nenhum serviço Rapid SCADA ativo encontrado; não é possível comprovar autenticação pós-rotação"
            )

        # 2. Backup 0700 com SHA-256 de todos os 5 arquivos
        backup_dir = _create_backup(paths, backup_root)

        # 3. Geração CSPRNG em memória (nunca logada nem impressa)
        server_secret_key = generate_secret_key_hex()
        agent_secret_key = (
            server_secret_key if agent_key_mode == "shared" else generate_secret_key_hex()
        )

        app_passwords: dict[str, str] = {}
        for uname in (pre["commUsername"], pre["webUsername"]):
            key = uname.lower()
            if key not in app_passwords:
                app_passwords[key] = generate_app_password(password_length)

        comm_pw = app_passwords[pre["commUsername"].lower()]
        web_pw = app_passwords[pre["webUsername"].lower()]

        files_modified = False
        effective_log_root = log_root if log_root is not None else Path("/var/log/scada")
        log_files = _resolve_rapid_log_files(paths, effective_log_root)

        # Grava journal de intenção ANTES de parar serviços ou alterar qualquer arquivo
        journal_data: dict[str, Any] = {
            "state": "in_progress",
            "operation": "apply",
            "backupDir": str(backup_dir.resolve()),
            "scadaRoot": str(Path(os.path.realpath(str(paths.scada_root)))),
            "previouslyActive": previously_active,
            "filesModified": False,
            "pid": os.getpid(),
            "startedAtUtc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _write_journal(backup_root, journal_data)

        try:
            # 4. Para TODOS os serviços ativos ANTES de alterar credenciais e captura cursores (offset+inode) dos logs
            _stop_services_in_order(controller, previously_active)
            log_cursors = _snapshot_log_cursors(log_files, stat_fn=stat_fn)

            # 5. Carrega e prepara os 4 XMLs
            server_tree = _parse_xml(paths.server_xml)
            comm_tree = _parse_xml(paths.comm_xml)
            web_tree = _parse_xml(paths.web_xml)
            agent_tree = _parse_xml(paths.agent_xml)

            srv_listener = server_tree.getroot().find("ListenerOptions")
            assert srv_listener is not None
            _get_or_create_child(srv_listener, "SecretKey").text = server_secret_key

            comm_conn = comm_tree.getroot().find("ConnectionOptions")
            assert comm_conn is not None
            _get_or_create_child(comm_conn, "SecretKey").text = server_secret_key
            _get_or_create_child(comm_conn, "Password").text = encrypt_password(comm_pw)

            web_conn = web_tree.getroot().find("ConnectionOptions")
            assert web_conn is not None
            _get_or_create_child(web_conn, "SecretKey").text = server_secret_key
            _get_or_create_child(web_conn, "Password").text = encrypt_password(web_pw)

            agent_listener = agent_tree.getroot().find("ListenerOptions")
            assert agent_listener is not None
            _get_or_create_child(agent_listener, "SecretKey").text = agent_secret_key

            rev_node = agent_tree.getroot().find("ReverseConnection")
            rev_updated = False
            if rev_node is not None and (rev_node.attrib.get("enabled") or "").lower() == "true":
                _get_or_create_child(rev_node, "SecretKey").text = agent_secret_key
                rev_updated = True

            # 6. Escrita atômica dos 4 XMLs (marca filesModified=True no journal ANTES)
            files_modified = True
            journal_data["filesModified"] = True
            _write_journal(backup_root, journal_data)

            _atomic_write_bytes(paths.server_xml, _serialize_xml(server_tree))
            _atomic_write_bytes(paths.comm_xml, _serialize_xml(comm_tree))
            _atomic_write_bytes(paths.web_xml, _serialize_xml(web_tree))
            _atomic_write_bytes(paths.agent_xml, _serialize_xml(agent_tree))

            if _inject_signal_after_xml is not None:
                raise _RotationInterrupted(_inject_signal_after_xml)
            if _inject_failure_after_xml:
                raise RuntimeError("falha simulada após escrita dos XMLs para validação de rollback")

            # 7. Atualização de BaseDAT/user.dat
            updated_users: list[dict[str, Any]] = []
            seen_ids: set[int] = set()
            for uname, uid in (
                (pre["commUsername"], pre["commUserId"]),
                (pre["webUsername"], pre["webUserId"]),
            ):
                if uid in seen_ids:
                    continue
                seen_ids.add(uid)
                new_hash = get_password_hash(uid, app_passwords[uname.lower()])
                _update_user_dat_password(paths.user_dat, uid, new_hash)
                updated_users.append({"username": uname, "userId": uid})

            # 8. Validação cruzada pós-escrita (XML <-> user.dat + CRC-16)
            post = inspect_rapid_config(paths)
            if not (
                post["serverCommWebSecretKeyMatch"]
                and post["commPasswordMatchesUserDat"]
                and post["webPasswordMatchesUserDat"]
                and post["secretKeyLengths"]["server"] == 64
                and post["secretKeyLengths"]["agent"] == 64
            ):
                raise RuntimeError("validação pós-escrita falhou: inconsistência entre XMLs e user.dat")

            # 9. Sobe serviços originalmente ativos e exige verificação REAL de autenticação pós-offset
            auth_check: dict[str, Any] | None = None
            verifier = post_start_verify
            if verifier is None:
                default_reader = (
                    reader_bin
                    if reader_bin is not None
                    else Path("/opt/rc-geradores/.rapid-reader/RcRapidReader")
                )

                def _default_verifier(started: list[str]) -> dict[str, Any]:
                    return verify_rapid_post_start_auth(
                        paths,
                        started,
                        comm_username=pre["commUsername"],
                        web_username=pre["webUsername"],
                        controller=controller,
                        log_cursors=log_cursors,
                        log_root=effective_log_root,
                        reader_bin=default_reader,
                        timeout_s=auth_timeout_s,
                        poll_interval_s=auth_poll_interval_s,
                        stat_fn=stat_fn,
                        enforce_posix_checks=enforce_posix_checks,
                    )

                verifier = _default_verifier

            def _capture_verify(started: list[str]) -> None:
                nonlocal auth_check
                res_v = verifier(started)
                if isinstance(res_v, dict):
                    auth_check = res_v

            restarted = _start_and_verify_services(
                controller, previously_active, post_start_verify=_capture_verify
            )

            # Transação concluída e autenticada: limpa o journal de intenção
            _clear_journal(backup_root)

            return {
                "status": "ok",
                "verified": True,
                "backupDir": str(backup_dir),
                "agentKeyMode": agent_key_mode,
                "agentReverseConnectionUpdated": rev_updated,
                "updatedUsers": updated_users,
                "restartedServices": restarted,
                "authCheck": auth_check,
                "postCheck": post,
            }
        except BaseException as exc:
            comp_errors: list[str] = []
            if not files_modified:
                _rel, comp_errors = _compensate_restart_services(controller, previously_active)
                if not comp_errors:
                    _clear_journal(backup_root)
                    raise RuntimeError(
                        f"rotação abortada antes de alterar arquivos ({type(exc).__name__}: {exc}); "
                        "serviços originalmente ativos preservados"
                    ) from exc
                raise RuntimeError(
                    f"rotação abortada antes de alterar arquivos ({type(exc).__name__}: {exc}); "
                    f"FALHA ao religar serviços: {'; '.join(comp_errors)} (journal mantido para --recover)"
                ) from exc

            # Rollback integral: para serviços ativos, restaura os 5 arquivos e religa os originalmente ativos
            for svc in RAPID_SERVICES_STOP_ORDER:
                if svc in previously_active and controller.is_active(svc):
                    try:
                        controller.stop(svc)
                    except Exception as s_exc:
                        comp_errors.append(f"stop {svc}: {type(s_exc).__name__}: {s_exc}")

            rollback_info = restore_backup(
                backup_dir,
                paths=paths,
                backup_root=backup_root,
                stat_fn=stat_fn,
                enforce_posix_checks=enforce_posix_checks,
            )
            religated, start_errors = _compensate_restart_services(controller, previously_active)
            comp_errors.extend(start_errors)

            if not comp_errors:
                _clear_journal(backup_root)
                raise RuntimeError(
                    f"rotação falhou ({type(exc).__name__}: {exc}); "
                    f"rollback automático concluído a partir de {rollback_info['backupDir']}; "
                    f"serviços religados: {religated}"
                ) from exc

            raise RuntimeError(
                f"rotação falhou ({type(exc).__name__}: {exc}); "
                f"arquivos restaurados de {rollback_info['backupDir']}, "
                f"mas FALHA na compensação de serviços: {'; '.join(comp_errors)} "
                "(journal mantido para --recover)"
            ) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Rotaciona SecretKey e senhas de aplicação do Rapid SCADA 6 sem exibir segredos."
    )
    parser.add_argument(
        "--scada-root",
        type=Path,
        default=Path("/opt/scada"),
        help="Raiz da instalação Rapid SCADA (padrão: /opt/scada).",
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=Path("/var/backups/rc-geradores-rapid-secrets"),
        help="Diretório raiz onde o backup 0700 será gravado e validado no rollback.",
    )
    parser.add_argument(
        "--log-root",
        type=Path,
        default=Path("/var/log/scada"),
        help="Diretório raiz de logs do Rapid SCADA para verificação pós-subida.",
    )
    parser.add_argument(
        "--rapid-reader",
        type=Path,
        default=Path("/opt/rc-geradores/.rapid-reader/RcRapidReader"),
        help="Binário RcRapidReader para validação real de autenticação ScadaComm -> ScadaServer.",
    )
    parser.add_argument(
        "--auth-timeout",
        type=float,
        default=30.0,
        help="Prazo em segundos para comprovar autenticação pós-subida (padrão: 30s).",
    )
    parser.add_argument(
        "--agent-key-mode",
        choices=("independent", "shared"),
        default="independent",
        help="independent (padrão): Agent recebe SecretKey própria; shared: mesma do Server.",
    )
    parser.add_argument(
        "--password-length",
        type=int,
        default=32,
        help="Comprimento da senha gerada para contas de aplicação (mínimo 16, padrão 32).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="Somente leitura: valida XMLs e user.dat sem alterar nada (padrão).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Para os serviços ativos, aplica rotação com backup/journal/lock, sobe e valida autenticação real.",
    )
    mode.add_argument(
        "--rollback",
        type=Path,
        metavar="BACKUP_PATH",
        help="Para serviços ativos, restaura backup autorizado sob journal/lock/SHA-256 e religa serviços.",
    )
    mode.add_argument(
        "--recover",
        action="store_true",
        help="Recupera transação interrompida via .rotation-journal.json: restaura arquivos e religa serviços.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = RapidPaths.from_root(args.scada_root)

    try:
        if args.recover:
            result = recover_interrupted_rotation(
                paths=paths,
                backup_root=args.backup_dir,
            )
            print(json.dumps({"mode": "recover", **result}, indent=2, ensure_ascii=False))
            return 0

        if args.rollback is not None:
            result = rollback_rapid_secrets(
                args.rollback,
                paths=paths,
                backup_root=args.backup_dir,
            )
            print(json.dumps({"mode": "rollback", **result}, indent=2, ensure_ascii=False))
            return 0

        if args.apply:
            result = rotate_rapid_secrets(
                paths,
                backup_root=args.backup_dir,
                agent_key_mode=args.agent_key_mode,
                password_length=args.password_length,
                log_root=args.log_root,
                reader_bin=args.rapid_reader,
                auth_timeout_s=args.auth_timeout,
            )
            print(json.dumps({"mode": "apply", **result}, indent=2, ensure_ascii=False))
            return 0

        info = inspect_rapid_config(paths)
        print(json.dumps({"mode": "check", **info}, indent=2, ensure_ascii=False))
        return 0
    except BaseException as exc:
        print(f"ERRO: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
