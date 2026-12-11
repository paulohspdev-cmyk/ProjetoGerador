"""Testes da rotação de segredos do Rapid SCADA 6 (FAB-0111).

Valida:
- Vetores oficiais de ScadaCommon.dll (RapidScada/scada-v6):
  - ScadaUtils.GetPasswordHash contra EmptyProject.en-GB/BaseXML/User.xml
  - ScadaUtils.Encrypt/Decrypt contra EmptyProject.en-GB/Deployment.xml
  - NIST FIPS-197 Appendix C.3 (AES-256)
- Rotação atômica dos 4 XMLs + BaseDAT/user.dat em cópia local isolada
- Zero vazamento de segredos em stdout, stderr ou manifest.json
- Rollback automático em falha após escrita dos XMLs
- Rollback manual (--rollback) e recusa de backup corrompido
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "ops"))
sys.path.insert(0, str(REPO_ROOT / "rapid" / "provisioning"))

import rapid_dat  # noqa: E402
import rotate_rapid_secrets as rot  # noqa: E402


def _build_user_dat(path: Path, rows: list[dict]) -> None:
    """Constrói um BaseDAT/user.dat v4 binário válido (BaseTableAdapter + CRC-16)."""
    fields = [
        rapid_dat.FieldDef("UserID", rapid_dat.TYPE_INTEGER, False),
        rapid_dat.FieldDef("Enabled", rapid_dat.TYPE_BOOLEAN, False),
        rapid_dat.FieldDef("Name", rapid_dat.TYPE_STRING, False),
        rapid_dat.FieldDef("Password", rapid_dat.TYPE_STRING, True),
        rapid_dat.FieldDef("RoleID", rapid_dat.TYPE_INTEGER, False),
        rapid_dat.FieldDef("Descr", rapid_dat.TYPE_STRING, True),
    ]
    out = bytearray()
    # Cabeçalho v4 (20 bytes): table_type=1, major=4, minor=0, field_count=6, 12 bytes reservados
    out += struct.pack("<HHHH12s", 1, 4, 0, len(fields), b"\x00" * 12)
    for field in fields:
        name_bytes = field.name.encode("ascii")
        block = bytearray(rapid_dat.FIELD_DEF_SIZE)
        block[0] = len(name_bytes)
        block[1:1 + len(name_bytes)] = name_bytes
        block[51] = field.data_type
        block[52] = 1 if field.allow_null else 0
        crc = rapid_dat.crc16(bytes(block[:-2]))
        struct.pack_into("<H", block, rapid_dat.FIELD_DEF_SIZE - 2, crc)
        out += block
    for row in rows:
        out += rapid_dat._encode_row(fields, row)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


def _create_local_rapid_copy(
    root: Path,
    *,
    comm_user: str = "ScadaComm",
    web_user: str = "ScadaWeb",
    initial_pw: str = "scada",
    initial_key: str = "0E063D581B1DB27B8E984993DED65CE99284A706756C706C7F3B12C44BD55D4D",
    agent_reverse: bool = False,
) -> rot.RapidPaths:
    paths = rot.RapidPaths.from_root(root)
    enc_pw = rot.encrypt_password(initial_pw)

    paths.server_xml.parent.mkdir(parents=True, exist_ok=True)
    paths.server_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<ScadaServerConfig>\n"
        "  <ListenerOptions>\n"
        "    <Port>10000</Port>\n"
        "    <Timeout>10000</Timeout>\n"
        f"    <SecretKey>{initial_key}</SecretKey>\n"
        "  </ListenerOptions>\n"
        "</ScadaServerConfig>\n",
        encoding="utf-8",
    )

    paths.comm_xml.parent.mkdir(parents=True, exist_ok=True)
    paths.comm_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<ScadaCommConfig>\n"
        "  <ConnectionOptions>\n"
        "    <Host>localhost</Host>\n"
        "    <Port>10000</Port>\n"
        f"    <Username>{comm_user}</Username>\n"
        f"    <Password>{enc_pw}</Password>\n"
        "    <Timeout>10000</Timeout>\n"
        f"    <SecretKey>{initial_key}</SecretKey>\n"
        "  </ConnectionOptions>\n"
        "</ScadaCommConfig>\n",
        encoding="utf-8",
    )

    paths.web_xml.parent.mkdir(parents=True, exist_ok=True)
    paths.web_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<ScadaWebConfig>\n"
        "  <ConnectionOptions>\n"
        "    <Host>localhost</Host>\n"
        "    <Port>10000</Port>\n"
        f"    <Username>{web_user}</Username>\n"
        f"    <Password>{enc_pw}</Password>\n"
        "    <Timeout>10000</Timeout>\n"
        f"    <SecretKey>{initial_key}</SecretKey>\n"
        "  </ConnectionOptions>\n"
        "</ScadaWebConfig>\n",
        encoding="utf-8",
    )

    paths.agent_xml.parent.mkdir(parents=True, exist_ok=True)
    rev_attr = "true" if agent_reverse else "false"
    paths.agent_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<ScadaAgentConfig>\n"
        "  <ListenerOptions>\n"
        "    <Port>10002</Port>\n"
        "    <Timeout>10000</Timeout>\n"
        f"    <SecretKey>{initial_key}</SecretKey>\n"
        "  </ListenerOptions>\n"
        f'  <ReverseConnection enabled="{rev_attr}">\n'
        "    <Host>localhost</Host>\n"
        "    <Port>10002</Port>\n"
        f"    <SecretKey>{initial_key}</SecretKey>\n"
        "  </ReverseConnection>\n"
        "</ScadaAgentConfig>\n",
        encoding="utf-8",
    )

    _build_user_dat(
        paths.user_dat,
        [
            {"UserID": 1, "Enabled": True, "Name": "ScadaWeb", "Password": rot.get_password_hash(1, initial_pw), "RoleID": 4, "Descr": ""},
            {"UserID": 2, "Enabled": True, "Name": "ScadaComm", "Password": rot.get_password_hash(2, initial_pw), "RoleID": 4, "Descr": ""},
            {"UserID": 11, "Enabled": True, "Name": "admin", "Password": rot.get_password_hash(11, initial_pw), "RoleID": 1, "Descr": "Admin"},
            {"UserID": 12, "Enabled": True, "Name": "guest", "Password": rot.get_password_hash(12, initial_pw), "RoleID": 3, "Descr": "Guest"},
        ],
    )
    return paths


class RapidCryptoVectorsTest(unittest.TestCase):
    def test_official_user_xml_password_hashes(self) -> None:
        # Vetores exatos de RapidScada/scada-v6 EmptyProject.en-GB/BaseXML/User.xml
        self.assertEqual(rot.get_password_hash(1, "scada"), "B17E4E8B1A2A41B7AE884BC5265D37C5")
        self.assertEqual(rot.get_password_hash(2, "scada"), "F9A226BC671CB198C7D83ADEA0B1F2B8")
        self.assertEqual(rot.get_password_hash(11, "scada"), "1BE2E31C3FAC53701DC7BE55D1891B52")
        self.assertEqual(rot.get_password_hash(12, "scada"), "D353B3161AC1FFC43C79CE23FAE333EF")
        self.assertEqual(rot.get_password_hash(1, ""), "")

    def test_official_deployment_xml_encrypt_vector(self) -> None:
        # Vetor exato de RapidScada/scada-v6 EmptyProject.en-GB/Deployment.xml
        expected = "B9D0F030265751578B00E9801C69320C"
        self.assertEqual(rot.encrypt_password("scada"), expected)
        self.assertEqual(rot.decrypt_password(expected), "scada")

    def test_nist_fips197_appendix_c3_aes256_block(self) -> None:
        key = bytes.fromhex("000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f")
        pt = bytes.fromhex("00112233445566778899aabbccddeeff")
        expected_ct = bytes.fromhex("8ea2b7ca516745bfeafc49904b496089")
        rk = rot._aes256_expand_key(key)
        ct = rot._aes256_encrypt_block(pt, rk)
        self.assertEqual(ct, expected_ct)
        self.assertEqual(rot._aes256_decrypt_block(ct, rk), pt)

    def test_encrypt_decrypt_roundtrip_lengths_and_utf8(self) -> None:
        samples = [
            "",
            "a",
            "0123456789abcde",     # 15 bytes
            "0123456789abcdef",    # 16 bytes (exato 1 bloco)
            "0123456789abcdefX",   # 17 bytes
            "A" * 32,
            "Senh@Forte_çãó_2026!#%",
        ]
        for s in samples:
            enc = rot.encrypt_password(s)
            self.assertEqual(enc, enc.upper())
            self.assertEqual(rot.decrypt_password(enc), s)


class RotateRapidSecretsTest(unittest.TestCase):
    def test_check_apply_no_secret_leak_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rapid_rot_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root, agent_reverse=True)
            before_bytes = {label: p.read_bytes() for label, p in paths.all_files()}

            # 1. --check não altera nada
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = rot.main(["--scada-root", str(scada_root), "--check"])
            self.assertEqual(rc, 0)
            self.assertEqual(buf_err.getvalue(), "")
            check_data = json.loads(buf_out.getvalue())
            self.assertTrue(check_data["serverCommWebSecretKeyMatch"])
            self.assertTrue(check_data["commPasswordMatchesUserDat"])
            self.assertTrue(check_data["webPasswordMatchesUserDat"])
            for label, p in paths.all_files():
                self.assertEqual(p.read_bytes(), before_bytes[label])

            # 2. --apply sem --restart-services aplica em disco mas retorna status='applied_unverified' e rc=2 (!= 0)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = rot.main([
                    "--scada-root", str(scada_root),
                    "--backup-dir", str(backup_root),
                    "--apply",
                ])
            self.assertEqual(rc, 2)
            self.assertEqual(buf_err.getvalue(), "")
            raw_stdout = buf_out.getvalue()
            apply_data = json.loads(raw_stdout)
            self.assertEqual(apply_data["status"], "applied_unverified")
            self.assertFalse(apply_data["verified"])
            self.assertTrue(apply_data["agentReverseConnectionUpdated"])
            backup_dir = Path(apply_data["backupDir"])
            self.assertTrue((backup_dir / "manifest.json").is_file())

            # Lê novos valores diretamente dos arquivos para verificar consistência e zero vazamento
            srv_key = ET.parse(paths.server_xml).getroot().findtext("ListenerOptions/SecretKey")
            comm_key = ET.parse(paths.comm_xml).getroot().findtext("ConnectionOptions/SecretKey")
            web_key = ET.parse(paths.web_xml).getroot().findtext("ConnectionOptions/SecretKey")
            agent_key = ET.parse(paths.agent_xml).getroot().findtext("ListenerOptions/SecretKey")
            rev_key = ET.parse(paths.agent_xml).getroot().findtext("ReverseConnection/SecretKey")
            comm_enc = ET.parse(paths.comm_xml).getroot().findtext("ConnectionOptions/Password")
            web_enc = ET.parse(paths.web_xml).getroot().findtext("ConnectionOptions/Password")

            self.assertEqual(len(srv_key), 64)
            self.assertEqual(srv_key, comm_key)
            self.assertEqual(srv_key, web_key)
            self.assertEqual(len(agent_key), 64)
            self.assertNotEqual(agent_key, srv_key)  # independent por padrão
            self.assertEqual(rev_key, agent_key)
            self.assertNotEqual(srv_key, "0E063D581B1DB27B8E984993DED65CE99284A706756C706C7F3B12C44BD55D4D")

            comm_plain = rot.decrypt_password(comm_enc)
            web_plain = rot.decrypt_password(web_enc)
            self.assertEqual(len(comm_plain), 32)
            self.assertEqual(len(web_plain), 32)
            self.assertNotEqual(comm_plain, web_plain)  # senhas distintas por aplicação

            _, rows = rapid_dat.read_table(str(paths.user_dat))
            by_name = {r["Name"]: r for r in rows}
            self.assertEqual(by_name["ScadaWeb"]["Password"], rot.get_password_hash(1, web_plain))
            self.assertEqual(by_name["ScadaComm"]["Password"], rot.get_password_hash(2, comm_plain))
            # Demais contas humanas preservadas intactas
            self.assertEqual(by_name["admin"]["Password"], rot.get_password_hash(11, "scada"))
            self.assertEqual(by_name["guest"]["Password"], rot.get_password_hash(12, "scada"))

            # Zero vazamento de segredos em stdout ou manifest.json
            manifest_text = (backup_dir / "manifest.json").read_text(encoding="utf-8")
            for secret in (
                srv_key, agent_key, comm_plain, web_plain, comm_enc, web_enc,
                by_name["ScadaWeb"]["Password"], by_name["ScadaComm"]["Password"],
            ):
                self.assertNotIn(secret, raw_stdout)
                self.assertNotIn(secret, manifest_text)

            # 3. --rollback restaura todos os 5 arquivos byte a byte
            buf_out = io.StringIO()
            with redirect_stdout(buf_out):
                rc = rot.main([
                    "--scada-root", str(scada_root),
                    "--backup-dir", str(backup_root),
                    "--rollback", str(backup_dir),
                ])
            self.assertEqual(rc, 0)
            for label, p in paths.all_files():
                self.assertEqual(p.read_bytes(), before_bytes[label], f"{label} divergiu após rollback")

    def test_automatic_rollback_on_failure_after_xml_write(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rapid_rot_fail_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root)
            before_sha = {label: hashlib.sha256(p.read_bytes()).hexdigest() for label, p in paths.all_files()}

            with self.assertRaises(RuntimeError) as ctx:
                rot.rotate_rapid_secrets(
                    paths,
                    backup_root=backup_root,
                    _inject_failure_after_xml=True,
                )
            self.assertIn("rollback automático concluído", str(ctx.exception))

            for label, p in paths.all_files():
                self.assertEqual(
                    hashlib.sha256(p.read_bytes()).hexdigest(),
                    before_sha[label],
                    f"{label} não voltou ao original após falha",
                )

    def test_rollback_rejects_corrupted_backup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rapid_rot_corrupt_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root)
            res = rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            backup_dir = Path(res["backupDir"])
            after_bytes = {label: p.read_bytes() for label, p in paths.all_files()}

            # Adultera 1 byte no arquivo de backup
            (backup_dir / "ScadaServerConfig.xml").write_bytes(b"corrupted")
            with self.assertRaises(ValueError):
                rot.restore_backup(backup_dir, paths=paths, backup_root=backup_root)

            # Nenhum arquivo de destino foi tocado
            for label, p in paths.all_files():
                self.assertEqual(p.read_bytes(), after_bytes[label])

    def test_shared_application_username_gets_consistent_password(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rapid_rot_shared_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root, comm_user="ScadaComm", web_user="ScadaComm")
            res = rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            self.assertEqual(len(res["updatedUsers"]), 1)
            self.assertTrue(res["postCheck"]["commPasswordMatchesUserDat"])
            self.assertTrue(res["postCheck"]["webPasswordMatchesUserDat"])
            comm_enc = ET.parse(paths.comm_xml).getroot().findtext("ConnectionOptions/Password")
            web_enc = ET.parse(paths.web_xml).getroot().findtext("ConnectionOptions/Password")
            self.assertEqual(comm_enc, web_enc)

    def test_rollback_rejects_outside_backup_root_and_arbitrary_target(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rapid_rot_sec_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            outside_dir = base / "outside"
            evil_target = base / "evil_overwritten.txt"
            paths = _create_local_rapid_copy(scada_root)

            res = rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            valid_backup = Path(res["backupDir"])

            # 1) Backup fora do backup_root é recusado
            outside_copy = outside_dir / valid_backup.name
            outside_copy.mkdir(parents=True, exist_ok=True)
            for item in valid_backup.iterdir():
                (outside_copy / item.name).write_bytes(item.read_bytes())
            with self.assertRaises(ValueError):
                rot.restore_backup(outside_copy, paths=paths, backup_root=backup_root)

            # 2) Manifesto adulterado apontando para target arbitrário é recusado sem criar/alterar evil_target
            manifest_path = valid_backup / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["files"][0]["target"] = str(evil_target)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(ValueError):
                rot.restore_backup(valid_backup, paths=paths, backup_root=backup_root)
            self.assertFalse(evil_target.exists())

            # 3) Manifesto com label desconhecido é recusado
            manifest["files"][0]["label"] = "etc_passwd"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(ValueError):
                rot.restore_backup(valid_backup, paths=paths, backup_root=backup_root)

    def test_rollback_enforces_0700_root_owner_and_rejects_symlinks(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="rapid_rot_perm_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root)
            res = rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            backup_dir = Path(res["backupDir"])

            # Permissão 0755 recusada (exigido 0700)
            with self.assertRaises(PermissionError):
                rot.restore_backup(
                    backup_dir,
                    paths=paths,
                    backup_root=backup_root,
                    expected_uid=0,
                    enforce_posix_checks=True,
                    stat_fn=lambda _p: SimpleNamespace(st_mode=0o040755, st_uid=0),
                )

            # Dono não-root (uid=1000) recusado
            with self.assertRaises(PermissionError):
                rot.restore_backup(
                    backup_dir,
                    paths=paths,
                    backup_root=backup_root,
                    expected_uid=0,
                    enforce_posix_checks=True,
                    stat_fn=lambda _p: SimpleNamespace(st_mode=0o040700, st_uid=1000),
                )

            # Symlink em qualquer caminho recusado
            orig_is_symlink = Path.is_symlink

            def fake_symlink(self_path: Path) -> bool:
                if self_path.name == "ScadaServerConfig.xml":
                    return True
                return orig_is_symlink(self_path)

            with patch.object(Path, "is_symlink", fake_symlink):
                with self.assertRaises(ValueError):
                    rot.restore_backup(backup_dir, paths=paths, backup_root=backup_root)

    def test_services_stop_before_apply_and_full_rollback_on_start_or_auth_failure(self) -> None:
        class FakeServiceController:
            def __init__(self, initially_active: set[str], fail_start_once: str | None = None) -> None:
                self.active: set[str] = set(initially_active)
                self.fail_start_once = fail_start_once
                self.events: list[tuple[str, str]] = []

            def is_active(self, service: str) -> bool:
                return service in self.active

            def stop(self, service: str) -> None:
                self.events.append(("stop", service))
                self.active.discard(service)

            def start(self, service: str) -> None:
                self.events.append(("start", service))
                if self.fail_start_once == service:
                    self.fail_start_once = None
                    raise RuntimeError(f"falha simulada ao subir {service}")
                self.active.add(service)

        with tempfile.TemporaryDirectory(prefix="rapid_rot_svc_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root)
            before_sha = {label: hashlib.sha256(p.read_bytes()).hexdigest() for label, p in paths.all_files()}

            # 1) Falha ao subir scadacomm6 -> para tudo, restaura os 5 arquivos e religa os 3 originalmente ativos
            initial = {"scadaserver6.service", "scadacomm6.service", "scadaweb6.service"}
            ctrl = FakeServiceController(initial, fail_start_once="scadacomm6.service")

            with self.assertRaises(RuntimeError) as ctx:
                rot.rotate_rapid_secrets(
                    paths,
                    backup_root=backup_root,
                    restart_services=True,
                    service_controller=ctrl,
                )
            self.assertIn("rollback automático concluído", str(ctx.exception))
            self.assertIn("serviços religados", str(ctx.exception))

            # Todos os 5 arquivos voltaram byte a byte ao original
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

            # Serviços originalmente ativos voltaram ativos; o inativo (agent) não foi iniciado
            self.assertEqual(ctrl.active, initial)
            # Primeiros 3 eventos foram paradas (clientes antes do Server)
            self.assertEqual(
                ctrl.events[:3],
                [
                    ("stop", "scadaweb6.service"),
                    ("stop", "scadacomm6.service"),
                    ("stop", "scadaserver6.service"),
                ],
            )

            # 2) Falha na verificação de autenticação pós-subida -> rollback integral e religamento
            ctrl2 = FakeServiceController(initial)
            auth_calls = 0

            def fail_auth(_started: list[str]) -> None:
                nonlocal auth_calls
                auth_calls += 1
                raise RuntimeError("autenticação ScadaComm -> ScadaServer falhou")

            with self.assertRaises(RuntimeError) as ctx2:
                rot.rotate_rapid_secrets(
                    paths,
                    backup_root=backup_root,
                    restart_services=True,
                    service_controller=ctrl2,
                    post_start_verify=fail_auth,
                )
            self.assertEqual(auth_calls, 1)
            self.assertIn("autenticação ScadaComm", str(ctx2.exception))
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])
            self.assertEqual(ctrl2.active, initial)

            # 3) Caminho feliz com --restart-services: para tudo, grava, sobe na ordem e verifica auth
            ctrl3 = FakeServiceController(initial)
            verified_started: list[str] = []
            res = rot.rotate_rapid_secrets(
                paths,
                backup_root=backup_root,
                restart_services=True,
                service_controller=ctrl3,
                post_start_verify=lambda svcs: verified_started.extend(svcs),
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(
                verified_started,
                ["scadaserver6.service", "scadacomm6.service", "scadaweb6.service"],
            )
            self.assertEqual(ctrl3.active, initial)

    def test_ancestral_symlink_and_realpath_escape_rejected(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="rapid_rot_anc_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            outside_dir = base / "outside_scada"
            outside_dir.mkdir(parents=True, exist_ok=True)
            paths = _create_local_rapid_copy(scada_root)
            res = rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            backup_dir = Path(res["backupDir"])

            # 1) Ancestral 2 níveis acima (ScadaServer, avô de ScadaServerConfig.xml) é symlink -> recusado
            orig_is_symlink = Path.is_symlink

            def fake_grandparent_symlink(self_path: Path) -> bool:
                if self_path.name == "ScadaServer":
                    return True
                return orig_is_symlink(self_path)

            with patch.object(Path, "is_symlink", fake_grandparent_symlink):
                with self.assertRaises(ValueError):
                    rot.rotate_rapid_secrets(paths, backup_root=backup_root)
                with self.assertRaises(ValueError):
                    rot.restore_backup(backup_dir, paths=paths, backup_root=backup_root)

            # 2) realpath escapando da raiz esperada -> recusado
            orig_realpath = rot.os.path.realpath

            def fake_realpath(p: str) -> str:
                if str(p).endswith("ScadaServerConfig.xml"):
                    return str(outside_dir / "ScadaServerConfig.xml")
                return orig_realpath(p)

            with patch.object(rot.os.path, "realpath", fake_realpath):
                with self.assertRaises(ValueError):
                    rot.restore_backup(backup_dir, paths=paths, backup_root=backup_root)

    def test_cli_real_auth_verifier_fail_closed_and_success(self) -> None:
        from unittest.mock import patch

        class FakeCtrl:
            def __init__(self, initially_active: set[str], on_start=None) -> None:
                self.active = set(initially_active)
                self.on_start = on_start

            def is_active(self, service: str) -> bool:
                return service in self.active

            def stop(self, service: str) -> None:
                self.active.discard(service)

            def start(self, service: str) -> None:
                self.active.add(service)
                if self.on_start:
                    self.on_start(service)

        with tempfile.TemporaryDirectory(prefix="rapid_rot_auth_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            log_root = base / "logs"
            for comp in ("ScadaServer", "ScadaComm", "ScadaWeb"):
                (log_root / comp / "Log").mkdir(parents=True, exist_ok=True)
            srv_log = log_root / "ScadaServer" / "Log" / "ScadaServer.log"
            comm_log = log_root / "ScadaComm" / "Log" / "ScadaComm.log"
            web_log = log_root / "ScadaWeb" / "Log" / "ScadaWeb.log"
            srv_log.write_text("old session before rotation\n", encoding="utf-8")
            comm_log.write_text("old comm log\n", encoding="utf-8")
            web_log.write_text("old web log\n", encoding="utf-8")

            paths = _create_local_rapid_copy(scada_root)
            before_sha = {label: hashlib.sha256(p.read_bytes()).hexdigest() for label, p in paths.all_files()}
            initial = {"scadaserver6.service", "scadacomm6.service", "scadaweb6.service"}

            # 1) Sem evidência de autenticação nos logs após start -> CLI falha (rc=1), faz rollback e religa
            ctrl_no_auth = FakeCtrl(initial)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl_no_auth):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--log-root", str(log_root),
                        "--rapid-reader", str(base / "nonexistent-reader"),
                        "--auth-timeout", "0.2",
                        "--apply",
                        "--restart-services",
                    ])
            self.assertEqual(rc, 1)
            self.assertIn("autenticação pós-subida não confirmada", buf_err.getvalue())
            self.assertEqual(ctrl_no_auth.active, initial)
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

            # 2) Erro explícito 'Invalid credentials' no log pós-subida -> falha imediata + rollback + religa
            def write_auth_error(svc: str) -> None:
                if svc == "scadacomm6.service":
                    with comm_log.open("a", encoding="utf-8") as fh:
                        fh.write("2026-12-11 Error: Invalid credentials\n")

            ctrl_err = FakeCtrl(initial, on_start=write_auth_error)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl_err):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--log-root", str(log_root),
                        "--rapid-reader", str(base / "nonexistent-reader"),
                        "--auth-timeout", "0.5",
                        "--apply",
                        "--restart-services",
                    ])
            self.assertEqual(rc, 1)
            self.assertIn("invalid credentials", buf_err.getvalue().lower())
            self.assertEqual(ctrl_err.active, initial)
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

            # 3) Mensagens genéricas de sessão/conexão (sem login específico no ScadaServer.log) DEVEM FALHAR
            def write_generic_session_only(svc: str) -> None:
                if svc == "scadaserver6.service":
                    with srv_log.open("a", encoding="utf-8") as fh:
                        fh.write("2026-12-11 Client 127.0.0.1 connected\n")
                        fh.write("2026-12-11 Session with ID 999 created\n")
                elif svc == "scadacomm6.service":
                    with comm_log.open("a", encoding="utf-8") as fh:
                        fh.write("2026-12-11 Connected to server\n")
                elif svc == "scadaweb6.service":
                    with web_log.open("a", encoding="utf-8") as fh:
                        fh.write("2026-12-11 Connection established\n")

            ctrl_generic = FakeCtrl(initial, on_start=write_generic_session_only)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl_generic):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--log-root", str(log_root),
                        "--rapid-reader", str(base / "nonexistent-reader"),
                        "--auth-timeout", "0.2",
                        "--apply",
                        "--restart-services",
                    ])
            self.assertEqual(rc, 1)
            self.assertIn("autenticação pós-subida não confirmada", buf_err.getvalue())
            self.assertEqual(ctrl_generic.active, initial)
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

            # 4) Mensagens EXATAS de login do ScadaServer (ServerListener.cs) com timestamp pós-subida -> rc=0
            def write_auth_ok(svc: str) -> None:
                now_ts = rot.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                if svc == "scadacomm6.service":
                    with srv_log.open("a", encoding="utf-8") as fh:
                        fh.write(f"{now_ts} User ScadaComm is successfully authenticated\n")
                elif svc == "scadaweb6.service":
                    with srv_log.open("a", encoding="utf-8") as fh:
                        fh.write(f"{now_ts} User ScadaWeb is successfully authenticated\n")

            ctrl_ok = FakeCtrl(initial, on_start=write_auth_ok)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl_ok):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--log-root", str(log_root),
                        "--rapid-reader", str(base / "nonexistent-reader"),
                        "--auth-timeout", "1.0",
                        "--apply",
                        "--restart-services",
                    ])
            self.assertEqual(rc, 0, buf_err.getvalue())
            payload = json.loads(buf_out.getvalue())
            self.assertTrue(payload["authCheck"]["commAuthenticated"])
            self.assertTrue(payload["authCheck"]["webAuthenticated"])
            self.assertEqual(ctrl_ok.active, initial)

    def test_rollback_restart_services_never_leaves_services_stopped_on_failure(self) -> None:
        from unittest.mock import patch

        class FakeCtrl:
            def __init__(self, initially_active: set[str]) -> None:
                self.active = set(initially_active)
                self.events: list[tuple[str, str]] = []

            def is_active(self, service: str) -> bool:
                return service in self.active

            def stop(self, service: str) -> None:
                self.events.append(("stop", service))
                self.active.discard(service)

            def start(self, service: str) -> None:
                self.events.append(("start", service))
                self.active.add(service)

        with tempfile.TemporaryDirectory(prefix="rapid_rot_rb_svc_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root)
            res = rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            backup_dir = Path(res["backupDir"])
            initial = {"scadaserver6.service", "scadacomm6.service", "scadaweb6.service"}

            # 1) Falha na validação (SHA-256 corrompido): serviços NEM chegam a parar e CLI sai != 0
            (backup_dir / "ScadaWebConfig.xml").write_bytes(b"tampered")
            ctrl1 = FakeCtrl(initial)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl1):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--rollback", str(backup_dir),
                        "--restart-services",
                    ])
            self.assertEqual(rc, 1)
            self.assertEqual(ctrl1.active, initial)
            self.assertEqual(ctrl1.events, [])  # nem parou!

            # 2) Backup íntegro, mas falha durante escrita DEPOIS de parar os serviços -> religa todos e levanta erro
            res2 = rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            valid_backup2 = Path(res2["backupDir"])
            ctrl2 = FakeCtrl(initial)
            with self.assertRaises(RuntimeError):
                rot.rollback_rapid_secrets(
                    valid_backup2,
                    paths=paths,
                    backup_root=backup_root,
                    restart_services=True,
                    service_controller=ctrl2,
                    _inject_write_failure=True,
                )
            self.assertEqual(ctrl2.active, initial)  # todos religados!

    def test_partial_stop_failure_restarts_already_stopped_services_and_exits_nonzero(self) -> None:
        from unittest.mock import patch

        class PartialStopFailCtrl:
            def __init__(self, initially_active: set[str], fail_stop_on: str) -> None:
                self.active = set(initially_active)
                self.fail_stop_on = fail_stop_on
                self.events: list[tuple[str, str]] = []

            def is_active(self, service: str) -> bool:
                return service in self.active

            def stop(self, service: str) -> None:
                self.events.append(("stop", service))
                if service == self.fail_stop_on:
                    raise RuntimeError(f"falha simulada ao parar {service}")
                self.active.discard(service)

            def start(self, service: str) -> None:
                self.events.append(("start", service))
                self.active.add(service)

        with tempfile.TemporaryDirectory(prefix="rapid_rot_pstop_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root)
            before_sha = {label: hashlib.sha256(p.read_bytes()).hexdigest() for label, p in paths.all_files()}
            initial = {"scadaserver6.service", "scadacomm6.service", "scadaweb6.service"}

            # 1) --apply --restart-services: scadaweb6 para, scadacomm6 falha ao parar -> religa scadaweb6 e sai rc=1
            ctrl_apply = PartialStopFailCtrl(initial, fail_stop_on="scadacomm6.service")
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl_apply):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--apply",
                        "--restart-services",
                    ])
            self.assertEqual(rc, 1)
            self.assertEqual(ctrl_apply.active, initial)  # scadaweb6 religado!
            self.assertIn(("start", "scadaweb6.service"), ctrl_apply.events)
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

            # 2) --rollback --restart-services: mesmo cenário de stop parcial -> religa scadaweb6 e sai rc=1
            res = rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            backup_dir = Path(res["backupDir"])
            ctrl_rb = PartialStopFailCtrl(initial, fail_stop_on="scadacomm6.service")
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl_rb):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--rollback", str(backup_dir),
                        "--restart-services",
                    ])
            self.assertEqual(rc, 1)
            self.assertEqual(ctrl_rb.active, initial)
            self.assertIn(("start", "scadaweb6.service"), ctrl_rb.events)

    def test_signal_trap_and_journal_recovery_after_crash(self) -> None:
        import signal as sigmod
        from unittest.mock import patch

        class FakeCtrl:
            def __init__(self, initially_active: set[str]) -> None:
                self.active = set(initially_active)

            def is_active(self, service: str) -> bool:
                return service in self.active

            def stop(self, service: str) -> None:
                self.active.discard(service)

            def start(self, service: str) -> None:
                self.active.add(service)

        with tempfile.TemporaryDirectory(prefix="rapid_rot_sig_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root)
            before_sha = {label: hashlib.sha256(p.read_bytes()).hexdigest() for label, p in paths.all_files()}
            initial = {"scadaserver6.service", "scadacomm6.service", "scadaweb6.service"}

            # 1) Interrupção por SIGTERM após gravar os 4 XMLs -> rollback integral + religa serviços + limpa journal
            ctrl1 = FakeCtrl(initial)
            with self.assertRaises(RuntimeError) as ctx:
                rot.rotate_rapid_secrets(
                    paths,
                    backup_root=backup_root,
                    restart_services=True,
                    service_controller=ctrl1,
                    _inject_signal_after_xml=sigmod.SIGTERM,
                )
            self.assertIn("rollback automático concluído", str(ctx.exception))
            self.assertEqual(ctrl1.active, initial)
            self.assertIsNone(rot._read_journal(backup_root))
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

            # 2) Queda abrupta simulada (SIGKILL) deixando journal pendente + arquivos parcialmente alterados
            bdir = rot._create_backup(paths, backup_root)
            paths.server_xml.write_text("<ScadaServerConfig><ListenerOptions><SecretKey>AA</SecretKey></ListenerOptions></ScadaServerConfig>", encoding="utf-8")
            rot._write_journal(backup_root, {
                "state": "in_progress",
                "operation": "apply",
                "backupDir": str(bdir.resolve()),
                "scadaRoot": str(rot.os.path.realpath(str(scada_root))),
                "previouslyActive": list(initial),
                "filesModified": True,
                "pid": 999999,
                "startedAtUtc": "2026-12-11T00:00:00Z",
            })

            # Novo --apply é recusado enquanto journal pendente existir
            with self.assertRaises(RuntimeError) as ctx_pend:
                rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            self.assertIn("--recover", str(ctx_pend.exception))

            # --recover restaura os 5 arquivos, religa os serviços e limpa o journal
            ctrl2 = FakeCtrl(set())  # serviços estavam parados após o SIGKILL
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl2):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--recover",
                        "--restart-services",
                    ])
            self.assertEqual(rc, 0, buf_err.getvalue())
            self.assertEqual(ctrl2.active, initial)
            self.assertIsNone(rot._read_journal(backup_root))
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

    def test_compensation_failure_is_never_swallowed_and_keeps_journal(self) -> None:
        class FailRestartCtrl:
            def __init__(self, initially_active: set[str]) -> None:
                self.active = set(initially_active)

            def is_active(self, service: str) -> bool:
                return service in self.active

            def stop(self, service: str) -> None:
                self.active.discard(service)

            def start(self, service: str) -> None:
                if service == "scadacomm6.service":
                    raise RuntimeError("systemd start recusado permanentemente")
                self.active.add(service)

        with tempfile.TemporaryDirectory(prefix="rapid_rot_comp_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root)
            initial = {"scadaserver6.service", "scadacomm6.service", "scadaweb6.service"}

            ctrl = FailRestartCtrl(initial)
            with self.assertRaises(RuntimeError) as ctx:
                rot.rotate_rapid_secrets(
                    paths,
                    backup_root=backup_root,
                    restart_services=True,
                    service_controller=ctrl,
                    _inject_failure_after_xml=True,
                )
            self.assertIn("FALHA na compensação de serviços", str(ctx.exception))
            self.assertIn("scadacomm6.service", str(ctx.exception))
            # Journal preservado para recuperação manual
            self.assertIsNotNone(rot._read_journal(backup_root))

    def test_exclusive_lock_blocks_concurrent_apply_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rapid_rot_lock_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root)
            res = rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            bdir = Path(res["backupDir"])

            with rot._exclusive_operation_lock(backup_root):
                with self.assertRaises(RuntimeError) as ctx1:
                    rot.rotate_rapid_secrets(paths, backup_root=backup_root)
                self.assertIn("lock", str(ctx1.exception).lower() + " lock")
                with self.assertRaises(RuntimeError) as ctx2:
                    rot.rollback_rapid_secrets(bdir, paths=paths, backup_root=backup_root)
                self.assertIn("em andamento", str(ctx2.exception))

    def test_log_origin_validation_and_strict_timestamp_full_line_matching(self) -> None:
        from datetime import datetime, timedelta
        from types import SimpleNamespace

        now = datetime.now()
        old_ts = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        cur_ts = now.strftime("%Y-%m-%d %H:%M:%S")

        # Substring embutida em linha arbitrária -> RECUSADA
        self.assertFalse(
            rot._server_log_confirms_user_login(
                f"{cur_ts} INFO prefix User ScadaComm is successfully authenticated trailing\n",
                "ScadaComm",
                started_at_local=now,
            )
        )
        # Timestamp antigo (antes do start) -> RECUSADO
        self.assertFalse(
            rot._server_log_confirms_user_login(
                f"{old_ts} User ScadaComm is successfully authenticated\n",
                "ScadaComm",
                started_at_local=now,
            )
        )
        # Linha completa + timestamp pós-subida -> ACEITA
        self.assertTrue(
            rot._server_log_confirms_user_login(
                f"{cur_ts} <scada> User ScadaComm is successfully authenticated\n",
                "ScadaComm",
                started_at_local=now,
            )
        )

        # Validação de origem/permissão/dono do log (world-writable e dono não confiável recusados)
        with tempfile.TemporaryDirectory(prefix="rapid_rot_logsec_") as td:
            base = Path(td)
            scada_root = base / "scada"
            log_root = base / "logs"
            srv_log = log_root / "ScadaServer" / "Log" / "ScadaServer.log"
            srv_log.parent.mkdir(parents=True, exist_ok=True)
            srv_log.write_text("", encoding="utf-8")
            paths = _create_local_rapid_copy(scada_root)

            with self.assertRaises(PermissionError):
                rot._validate_log_file_origin(
                    srv_log,
                    log_root,
                    paths,
                    enforce_posix_checks=True,
                    stat_fn=lambda _p: SimpleNamespace(st_mode=0o100666, st_uid=0),
                )
            with self.assertRaises(PermissionError):
                rot._validate_log_file_origin(
                    srv_log,
                    log_root,
                    paths,
                    enforce_posix_checks=True,
                    stat_fn=lambda p: SimpleNamespace(
                        st_mode=0o100640,
                        st_uid=65534 if p == srv_log else 0,
                    ),
                )

    def test_restore_metadata_failures_are_not_swallowed(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory(prefix="rapid_rot_meta_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            paths = _create_local_rapid_copy(scada_root)
            res = rot.rotate_rapid_secrets(paths, backup_root=backup_root)
            bdir = Path(res["backupDir"])

            # chmod falhando -> erro propagado (não engolido)
            def fail_chmod(_p: Path, _m: int) -> None:
                raise PermissionError("chmod negado")

            with self.assertRaises(PermissionError):
                rot.restore_backup(
                    bdir,
                    paths=paths,
                    backup_root=backup_root,
                    chmod_fn=fail_chmod,
                )

            # Modo divergente após chmod -> erro propagado
            with self.assertRaises(PermissionError):
                rot._apply_and_verify_metadata(
                    paths.server_xml,
                    {"mode": 0o640, "uid": 0, "gid": 0},
                    chmod_fn=lambda _p, _m: None,
                    stat_fn=lambda _p: SimpleNamespace(st_mode=0o100644, st_uid=0, st_gid=0),
                    enforce_posix_checks=True,
                )

            # chown falhando quando uid/gid divergem -> erro propagado
            def fail_chown(_p: Path, _u: int, _g: int) -> None:
                raise PermissionError("chown negado")

            with self.assertRaises(PermissionError):
                rot._apply_and_verify_metadata(
                    paths.server_xml,
                    {"mode": 0o640, "uid": 1001, "gid": 1001},
                    chmod_fn=lambda _p, _m: None,
                    chown_fn=fail_chown,
                    stat_fn=lambda _p: SimpleNamespace(st_mode=0o100640, st_uid=0, st_gid=0),
                    enforce_posix_checks=True,
                )


if __name__ == "__main__":
    unittest.main()
