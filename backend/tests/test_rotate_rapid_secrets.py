"""Testes da rotação de segredos do Rapid SCADA 6 (FAB-0111 — até Q01 rev 69).

Cobre:
- Vetores oficiais ScadaCommon.dll (User.xml, Deployment.xml, NIST FIPS-197)
- Ciclo obrigatório e implícito de serviços em --apply, --rollback e --recover (sem flag --restart-services)
- Zero vazamento de segredos em stdout, stderr ou manifest.json
- Segurança do rollback: backup_dir filho direto de backup_root, 0700/root, lista fixa de 5 destinos,
  SHA-256, recusa de symlinks em toda a cadeia ancestral e realpath estrito
- Journal de intenção + trap de sinais em apply E rollback + recuperação via --recover
- Compensação estrita (nunca engole falhas ao religar) e lock exclusivo (flock/msvcrt)
- Prova de autenticação por offset+inode pós-subida com falha segura em truncamento/rotação de log
- Validação de origem/dono/permissão do log e metadados (mode/uid/gid) no restore
"""

from __future__ import annotations

import hashlib
import io
import json
import signal as sigmod
import struct
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "ops"))
sys.path.insert(0, str(REPO_ROOT / "rapid" / "provisioning"))

import rapid_dat  # noqa: E402
import rotate_rapid_secrets as rot  # noqa: E402

DEFAULT_ACTIVE = {"scadaserver6.service", "scadacomm6.service", "scadaweb6.service"}


def _build_user_dat(path: Path, rows: list[dict]) -> None:
    fields = [
        rapid_dat.FieldDef("UserID", rapid_dat.TYPE_INTEGER, False),
        rapid_dat.FieldDef("Enabled", rapid_dat.TYPE_BOOLEAN, False),
        rapid_dat.FieldDef("Name", rapid_dat.TYPE_STRING, False),
        rapid_dat.FieldDef("Password", rapid_dat.TYPE_STRING, True),
        rapid_dat.FieldDef("RoleID", rapid_dat.TYPE_INTEGER, False),
        rapid_dat.FieldDef("Descr", rapid_dat.TYPE_STRING, True),
    ]
    out = bytearray()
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


def _create_logs(log_root: Path) -> tuple[Path, Path, Path]:
    for comp in ("ScadaServer", "ScadaComm", "ScadaWeb"):
        (log_root / comp / "Log").mkdir(parents=True, exist_ok=True)
    srv = log_root / "ScadaServer" / "Log" / "ScadaServer.log"
    comm = log_root / "ScadaComm" / "Log" / "ScadaComm.log"
    web = log_root / "ScadaWeb" / "Log" / "ScadaWeb.log"
    srv.write_text("2026-12-11 10:00:00 User ScadaComm is successfully authenticated\n", encoding="utf-8")
    comm.write_text("2026-12-11 10:00:00 old comm line\n", encoding="utf-8")
    web.write_text("2026-12-11 10:00:00 old web line\n", encoding="utf-8")
    return srv, comm, web


class FakeServiceController:
    def __init__(
        self,
        initially_active: set[str] | None = None,
        *,
        on_start=None,
        fail_stop_on: str | None = None,
        fail_start_once: str | None = None,
        fail_start_always: str | None = None,
    ) -> None:
        self.active: set[str] = set(DEFAULT_ACTIVE if initially_active is None else initially_active)
        self.on_start = on_start
        self.fail_stop_on = fail_stop_on
        self.fail_start_once = fail_start_once
        self.fail_start_always = fail_start_always
        self.events: list[tuple[str, str]] = []

    def is_active(self, service: str) -> bool:
        return service in self.active

    def stop(self, service: str) -> None:
        self.events.append(("stop", service))
        if self.fail_stop_on == service:
            raise RuntimeError(f"falha simulada ao parar {service}")
        self.active.discard(service)

    def start(self, service: str) -> None:
        self.events.append(("start", service))
        if self.fail_start_always == service:
            raise RuntimeError(f"falha permanente ao subir {service}")
        if self.fail_start_once == service:
            self.fail_start_once = None
            raise RuntimeError(f"falha simulada ao subir {service}")
        self.active.add(service)
        if self.on_start:
            self.on_start(service)


def _auth_log_writer(srv_log: Path, comm_user: str = "ScadaComm", web_user: str = "ScadaWeb"):
    def _on_start(svc: str) -> None:
        if svc == "scadacomm6.service":
            with srv_log.open("a", encoding="utf-8") as fh:
                fh.write(f"2026-12-11 15:50:01 User {comm_user} is successfully authenticated\n")
        elif svc == "scadaweb6.service":
            with srv_log.open("a", encoding="utf-8") as fh:
                fh.write(f"2026-12-11 15:50:02 User {web_user} is successfully authenticated\n")
    return _on_start


class RapidCryptoVectorsTest(unittest.TestCase):
    def test_official_user_xml_password_hashes(self) -> None:
        self.assertEqual(rot.get_password_hash(1, "scada"), "B17E4E8B1A2A41B7AE884BC5265D37C5")
        self.assertEqual(rot.get_password_hash(2, "scada"), "F9A226BC671CB198C7D83ADEA0B1F2B8")
        self.assertEqual(rot.get_password_hash(11, "scada"), "1BE2E31C3FAC53701DC7BE55D1891B52")
        self.assertEqual(rot.get_password_hash(12, "scada"), "D353B3161AC1FFC43C79CE23FAE333EF")
        self.assertEqual(rot.get_password_hash(1, ""), "")

    def test_official_deployment_xml_encrypt_vector(self) -> None:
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
        for s in ("", "a", "0123456789abcde", "0123456789abcdef", "0123456789abcdefX", "A" * 32, "Senh@Forte_çãó!"):
            enc = rot.encrypt_password(s)
            self.assertEqual(enc, enc.upper())
            self.assertEqual(rot.decrypt_password(enc), s)


class RotateRapidSecretsTest(unittest.TestCase):
    def test_restart_services_flag_removed_and_always_implicit(self) -> None:
        # Q01 rev 69 (1): modo sem restart foi removido da CLI
        with self.assertRaises(SystemExit) as ctx:
            rot.build_parser().parse_args(["--apply", "--restart-services"])
        self.assertEqual(ctx.exception.code, 2)

        # Sem nenhum serviço ativo, --apply falha segura
        with tempfile.TemporaryDirectory(prefix="rapid_no_svc_") as td:
            base = Path(td)
            paths = _create_local_rapid_copy(base / "scada")
            ctrl = FakeServiceController(set())
            with self.assertRaises(RuntimeError) as err:
                rot.rotate_rapid_secrets(paths, backup_root=base / "backups", service_controller=ctrl)
            self.assertIn("nenhum serviço Rapid SCADA ativo", str(err.exception))

    def test_check_apply_no_secret_leak_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rapid_rot_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            log_root = base / "logs"
            srv_log, _, _ = _create_logs(log_root)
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

            # 2. --apply (restart obrigatório/implícito + auth pós-offset) sem exibir segredos
            ctrl = FakeServiceController(DEFAULT_ACTIVE, on_start=_auth_log_writer(srv_log))
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--log-root", str(log_root),
                        "--rapid-reader", str(base / "no-reader"),
                        "--auth-timeout", "1.0",
                        "--apply",
                    ])
            self.assertEqual(rc, 0, buf_err.getvalue())
            raw_stdout = buf_out.getvalue()
            apply_data = json.loads(raw_stdout)
            self.assertEqual(apply_data["status"], "ok")
            self.assertTrue(apply_data["verified"])
            self.assertTrue(apply_data["agentReverseConnectionUpdated"])
            self.assertIsNone(rot._read_journal(backup_root))
            backup_dir = Path(apply_data["backupDir"])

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
            self.assertNotEqual(agent_key, srv_key)
            self.assertEqual(rev_key, agent_key)

            comm_plain = rot.decrypt_password(comm_enc)
            web_plain = rot.decrypt_password(web_enc)
            self.assertNotEqual(comm_plain, web_plain)

            _, rows = rapid_dat.read_table(str(paths.user_dat))
            by_name = {r["Name"]: r for r in rows}
            self.assertEqual(by_name["ScadaWeb"]["Password"], rot.get_password_hash(1, web_plain))
            self.assertEqual(by_name["ScadaComm"]["Password"], rot.get_password_hash(2, comm_plain))
            self.assertEqual(by_name["admin"]["Password"], rot.get_password_hash(11, "scada"))
            self.assertEqual(by_name["guest"]["Password"], rot.get_password_hash(12, "scada"))

            manifest_text = (backup_dir / "manifest.json").read_text(encoding="utf-8")
            for secret in (
                srv_key, agent_key, comm_plain, web_plain, comm_enc, web_enc,
                by_name["ScadaWeb"]["Password"], by_name["ScadaComm"]["Password"],
            ):
                self.assertNotIn(secret, raw_stdout)
                self.assertNotIn(secret, manifest_text)

            # 3. --rollback restaura todos os 5 arquivos byte a byte e religa serviços
            ctrl_rb = FakeServiceController(DEFAULT_ACTIVE)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl_rb):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--rollback", str(backup_dir),
                    ])
            self.assertEqual(rc, 0, buf_err.getvalue())
            self.assertEqual(ctrl_rb.active, DEFAULT_ACTIVE)
            self.assertIsNone(rot._read_journal(backup_root))
            for label, p in paths.all_files():
                self.assertEqual(p.read_bytes(), before_bytes[label])

    def test_shared_application_username_gets_consistent_password(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rapid_shared_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            log_root = base / "logs"
            srv_log, _, _ = _create_logs(log_root)
            paths = _create_local_rapid_copy(scada_root, comm_user="ScadaComm", web_user="ScadaComm")
            ctrl = FakeServiceController(DEFAULT_ACTIVE, on_start=_auth_log_writer(srv_log, "ScadaComm", "ScadaComm"))
            res = rot.rotate_rapid_secrets(
                paths,
                backup_root=backup_root,
                service_controller=ctrl,
                log_root=log_root,
                reader_bin=base / "no-reader",
                auth_timeout_s=1.0,
            )
            self.assertEqual(len(res["updatedUsers"]), 1)
            self.assertEqual(
                ET.parse(paths.comm_xml).getroot().findtext("ConnectionOptions/Password"),
                ET.parse(paths.web_xml).getroot().findtext("ConnectionOptions/Password"),
            )

    def test_rollback_security_outside_root_arbitrary_target_0700_root_symlinks_corrupted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rapid_sec_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            outside_dir = base / "outside"
            evil_target = base / "evil.txt"
            log_root = base / "logs"
            srv_log, _, _ = _create_logs(log_root)
            paths = _create_local_rapid_copy(scada_root)

            ctrl = FakeServiceController(DEFAULT_ACTIVE, on_start=_auth_log_writer(srv_log))
            res = rot.rotate_rapid_secrets(
                paths, backup_root=backup_root, service_controller=ctrl, log_root=log_root, reader_bin=base / "no"
            )
            valid_backup = Path(res["backupDir"])

            # 1) Backup fora de backup_root
            outside_copy = outside_dir / valid_backup.name
            outside_copy.mkdir(parents=True, exist_ok=True)
            for item in valid_backup.iterdir():
                (outside_copy / item.name).write_bytes(item.read_bytes())
            with self.assertRaises(ValueError):
                rot.restore_backup(outside_copy, paths=paths, backup_root=backup_root)

            # 2) Permissão 0755 e dono != root recusados
            with self.assertRaises(PermissionError):
                rot.restore_backup(
                    valid_backup, paths=paths, backup_root=backup_root,
                    expected_uid=0, enforce_posix_checks=True,
                    stat_fn=lambda _p: SimpleNamespace(st_mode=0o040755, st_uid=0, st_gid=0),
                )
            with self.assertRaises(PermissionError):
                rot.restore_backup(
                    valid_backup, paths=paths, backup_root=backup_root,
                    expected_uid=0, enforce_posix_checks=True,
                    stat_fn=lambda _p: SimpleNamespace(st_mode=0o040700, st_uid=1000, st_gid=1000),
                )

            # 3) Ancestral 2 níveis acima (ScadaServer) como symlink e realpath fora da raiz
            orig_is_symlink = Path.is_symlink
            with patch.object(Path, "is_symlink", lambda p: True if p.name == "ScadaServer" else orig_is_symlink(p)):
                with self.assertRaises(ValueError):
                    rot.restore_backup(valid_backup, paths=paths, backup_root=backup_root)
            orig_realpath = rot.os.path.realpath
            with patch.object(
                rot.os.path, "realpath",
                lambda p: str(outside_dir / "ScadaServerConfig.xml") if str(p).endswith("ScadaServerConfig.xml") else orig_realpath(p),
            ):
                with self.assertRaises(ValueError):
                    rot.restore_backup(valid_backup, paths=paths, backup_root=backup_root)

            # 4) Target arbitrário e label desconhecido no manifesto
            mpath = valid_backup / "manifest.json"
            orig_manifest = mpath.read_text(encoding="utf-8")
            m = json.loads(orig_manifest)
            m["files"][0]["target"] = str(evil_target)
            mpath.write_text(json.dumps(m), encoding="utf-8")
            with self.assertRaises(ValueError):
                rot.restore_backup(valid_backup, paths=paths, backup_root=backup_root)
            self.assertFalse(evil_target.exists())

            m["files"][0]["label"] = "etc_passwd"
            mpath.write_text(json.dumps(m), encoding="utf-8")
            with self.assertRaises(ValueError):
                rot.restore_backup(valid_backup, paths=paths, backup_root=backup_root)
            mpath.write_text(orig_manifest, encoding="utf-8")

            # 5) Arquivo corrompido no backup -> recusado sem parar serviços
            (valid_backup / "ScadaServerConfig.xml").write_bytes(b"corrupted")
            ctrl_corrupt = FakeServiceController(DEFAULT_ACTIVE)
            with self.assertRaises(ValueError):
                rot.rollback_rapid_secrets(valid_backup, paths=paths, backup_root=backup_root, service_controller=ctrl_corrupt)
            self.assertEqual(ctrl_corrupt.events, [])

    def test_auth_offset_inode_ignores_pre_offset_rejects_generic_and_fails_safe_on_rotation(self) -> None:
        # Q01 rev 69 (3): abandona timestamps; usa offset+inode com falha segura em rotação/truncamento
        with tempfile.TemporaryDirectory(prefix="rapid_offset_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            log_root = base / "logs"
            srv_log, comm_log, _ = _create_logs(log_root)
            paths = _create_local_rapid_copy(scada_root)
            before_sha = {label: hashlib.sha256(p.read_bytes()).hexdigest() for label, p in paths.all_files()}

            # 1) Login antigo JÁ presente antes do offset em ScadaServer.log (escrito por _create_logs)
            #    + apenas mensagens genéricas depois do offset -> DEVE FALHAR e reverter!
            def write_generic_after(svc: str) -> None:
                if svc == "scadaserver6.service":
                    with srv_log.open("a", encoding="utf-8") as fh:
                        fh.write("Client 127.0.0.1 connected\nSession with ID 42 created\n")
                        fh.write("prefix User ScadaComm is successfully authenticated trailing\n")

            ctrl1 = FakeServiceController(DEFAULT_ACTIVE, on_start=write_generic_after)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl1):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--log-root", str(log_root),
                        "--rapid-reader", str(base / "no"),
                        "--auth-timeout", "0.2",
                        "--apply",
                    ])
            self.assertEqual(rc, 1)
            self.assertIn("autenticação pós-subida não confirmada", buf_err.getvalue())
            self.assertEqual(ctrl1.active, DEFAULT_ACTIVE)
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

            # 2) Truncamento / rotação de ScadaServer.log (arquivo encolhe < offset) -> falha segura + rollback!
            def truncate_log_on_start(svc: str) -> None:
                if svc == "scadaserver6.service":
                    srv_log.write_text("rotated\n", encoding="utf-8")  # menor que o offset anterior!

            ctrl2 = FakeServiceController(DEFAULT_ACTIVE, on_start=truncate_log_on_start)
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl2):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main([
                        "--scada-root", str(scada_root),
                        "--backup-dir", str(backup_root),
                        "--log-root", str(log_root),
                        "--rapid-reader", str(base / "no"),
                        "--auth-timeout", "0.5",
                        "--apply",
                    ])
            self.assertEqual(rc, 1)
            self.assertIn("rotação", buf_err.getvalue().lower())
            self.assertEqual(ctrl2.active, DEFAULT_ACTIVE)
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

            # 3) Troca de inode durante verificação -> falha segura imediata!
            cursor = rot.LogCursor(path=srv_log, offset=5, inode=11111, existed=True)
            with self.assertRaises(RuntimeError) as ino_err:
                rot._read_log_delta_strict(
                    cursor,
                    stat_fn=lambda _p: SimpleNamespace(st_size=50, st_ino=22222),
                )
            self.assertIn("inode", str(ino_err.exception).lower())

            # 4) Erro explícito 'Invalid credentials' no delta -> falha imediata + rollback!
            def write_err_after(svc: str) -> None:
                if svc == "scadacomm6.service":
                    with comm_log.open("a", encoding="utf-8") as fh:
                        fh.write("Error: Invalid credentials\n")

            ctrl3 = FakeServiceController(DEFAULT_ACTIVE, on_start=write_err_after)
            with self.assertRaises(RuntimeError) as err_auth:
                rot.rotate_rapid_secrets(
                    paths, backup_root=backup_root, service_controller=ctrl3,
                    log_root=log_root, reader_bin=base / "no", auth_timeout_s=0.5,
                )
            self.assertIn("invalid credentials", str(err_auth.exception).lower())
            self.assertEqual(ctrl3.active, DEFAULT_ACTIVE)

    def test_rollback_uses_same_journal_and_trap_and_recover_restores_and_restarts(self) -> None:
        # Q01 rev 69 (1)+(2): rollback interrompido preserva journal; --recover restaura E religa antes de limpar
        with tempfile.TemporaryDirectory(prefix="rapid_rb_j_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            log_root = base / "logs"
            srv_log, _, _ = _create_logs(log_root)
            paths = _create_local_rapid_copy(scada_root)
            before_sha = {label: hashlib.sha256(p.read_bytes()).hexdigest() for label, p in paths.all_files()}

            ctrl_apply = FakeServiceController(DEFAULT_ACTIVE, on_start=_auth_log_writer(srv_log))
            res = rot.rotate_rapid_secrets(
                paths, backup_root=backup_root, service_controller=ctrl_apply,
                log_root=log_root, reader_bin=base / "no", auth_timeout_s=1.0,
            )
            backup_dir = Path(res["backupDir"])

            # Interrompe rollback no meio da gravação via SIGTERM -> journal mantido para --recover!
            ctrl_rb = FakeServiceController(DEFAULT_ACTIVE)
            with self.assertRaises(RuntimeError) as ctx_rb:
                rot.rollback_rapid_secrets(
                    backup_dir,
                    paths=paths,
                    backup_root=backup_root,
                    service_controller=ctrl_rb,
                    _inject_signal_during_write=sigmod.SIGTERM,
                )
            self.assertIn("--recover", str(ctx_rb.exception))
            journal = rot._read_journal(backup_root)
            self.assertIsNotNone(journal)
            self.assertEqual(journal["operation"], "rollback")
            self.assertEqual(set(journal["previouslyActive"]), DEFAULT_ACTIVE)

            # Novo --apply é bloqueado enquanto journal do rollback existir
            with self.assertRaises(RuntimeError):
                rot.rotate_rapid_secrets(paths, backup_root=backup_root, service_controller=FakeServiceController(DEFAULT_ACTIVE))

            # Se --recover falhar ao religar um serviço, MANTÉM o journal e sai != 0
            ctrl_rec_fail = FakeServiceController(set(), fail_start_always="scadacomm6.service")
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl_rec_fail):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main(["--scada-root", str(scada_root), "--backup-dir", str(backup_root), "--recover"])
            self.assertEqual(rc, 1)
            self.assertIsNotNone(rot._read_journal(backup_root))

            # --recover com sucesso restaura os 5 arquivos, religa TODOS os serviços e limpa o journal
            ctrl_rec_ok = FakeServiceController(set())
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with patch.object(rot, "SystemdServiceController", return_value=ctrl_rec_ok):
                with redirect_stdout(buf_out), redirect_stderr(buf_err):
                    rc = rot.main(["--scada-root", str(scada_root), "--backup-dir", str(backup_root), "--recover"])
            self.assertEqual(rc, 0, buf_err.getvalue())
            self.assertEqual(ctrl_rec_ok.active, DEFAULT_ACTIVE)
            self.assertIsNone(rot._read_journal(backup_root))
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

    def test_apply_signal_trap_partial_stop_compensation_lock_log_origin_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory(prefix="rapid_all_") as td:
            base = Path(td)
            scada_root = base / "scada"
            backup_root = base / "backups"
            log_root = base / "logs"
            srv_log, _, _ = _create_logs(log_root)
            paths = _create_local_rapid_copy(scada_root)
            before_sha = {label: hashlib.sha256(p.read_bytes()).hexdigest() for label, p in paths.all_files()}

            # 1) SIGTERM após XMLs no apply -> rollback integral + religa serviços + limpa journal
            ctrl_sig = FakeServiceController(DEFAULT_ACTIVE)
            with self.assertRaises(RuntimeError) as ctx_sig:
                rot.rotate_rapid_secrets(
                    paths, backup_root=backup_root, service_controller=ctrl_sig,
                    _inject_signal_after_xml=sigmod.SIGTERM,
                )
            self.assertIn("rollback automático concluído", str(ctx_sig.exception))
            self.assertEqual(ctrl_sig.active, DEFAULT_ACTIVE)
            self.assertIsNone(rot._read_journal(backup_root))
            for label, p in paths.all_files():
                self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before_sha[label])

            # 2) Falha de stop parcial -> religa scadaweb6 já parado e sai rc=1
            ctrl_pstop = FakeServiceController(DEFAULT_ACTIVE, fail_stop_on="scadacomm6.service")
            with self.assertRaises(RuntimeError):
                rot.rotate_rapid_secrets(paths, backup_root=backup_root, service_controller=ctrl_pstop)
            self.assertEqual(ctrl_pstop.active, DEFAULT_ACTIVE)
            self.assertIn(("start", "scadaweb6.service"), ctrl_pstop.events)

            # 3) Compensação nunca engole falha ao religar e mantém journal
            ctrl_comp = FakeServiceController(DEFAULT_ACTIVE, fail_start_always="scadacomm6.service")
            with self.assertRaises(RuntimeError) as ctx_comp:
                rot.rotate_rapid_secrets(
                    paths, backup_root=backup_root, service_controller=ctrl_comp,
                    _inject_failure_after_xml=True,
                )
            self.assertIn("FALHA na compensação de serviços", str(ctx_comp.exception))
            self.assertIsNotNone(rot._read_journal(backup_root))
            rot._clear_journal(backup_root)

            # 4) Lock exclusivo bloqueia apply e rollback concorrentes
            bdir = rot._create_backup(paths, backup_root)
            with rot._exclusive_operation_lock(backup_root):
                with self.assertRaises(RuntimeError):
                    rot.rotate_rapid_secrets(paths, backup_root=backup_root, service_controller=FakeServiceController(DEFAULT_ACTIVE))
                with self.assertRaises(RuntimeError):
                    rot.rollback_rapid_secrets(bdir, paths=paths, backup_root=backup_root, service_controller=FakeServiceController(DEFAULT_ACTIVE))

            # 5) Origem/permissão/dono do log recusados quando inseguros
            with self.assertRaises(PermissionError):
                rot._validate_log_file_origin(
                    srv_log, log_root, paths, enforce_posix_checks=True,
                    stat_fn=lambda _p: SimpleNamespace(st_mode=0o100666, st_uid=0),
                )
            with self.assertRaises(PermissionError):
                rot._validate_log_file_origin(
                    srv_log, log_root, paths, enforce_posix_checks=True,
                    stat_fn=lambda p: SimpleNamespace(st_mode=0o100640, st_uid=65534 if p == srv_log else 0),
                )

            # 6) Metadados de restore nunca engolem erro de chmod/chown
            with self.assertRaises(PermissionError):
                rot.restore_backup(
                    bdir, paths=paths, backup_root=backup_root,
                    chmod_fn=lambda _p, _m: (_ for _ in ()).throw(PermissionError("chmod negado")),
                )
            with self.assertRaises(PermissionError):
                rot._apply_and_verify_metadata(
                    paths.server_xml, {"mode": 0o640, "uid": 1001, "gid": 1001},
                    chmod_fn=lambda _p, _m: None,
                    chown_fn=lambda _p, _u, _g: (_ for _ in ()).throw(PermissionError("chown negado")),
                    stat_fn=lambda _p: SimpleNamespace(st_mode=0o100640, st_uid=0, st_gid=0),
                    enforce_posix_checks=True,
                )


if __name__ == "__main__":
    unittest.main()
