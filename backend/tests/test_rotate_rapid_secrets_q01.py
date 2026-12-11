"""Q01 regression reproducers for FAB-0111 review 70.

Three cases intentionally fail against the audited implementation. The one-shot
start failure case restores regression coverage that was dropped when tests were
consolidated; it is expected to pass on the current code.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_rotate_rapid_secrets import (  # noqa: E402
    DEFAULT_ACTIVE,
    FakeServiceController,
    _auth_log_writer,
    _create_local_rapid_copy,
    _create_logs,
    rot,
)


class Q01Review70Reproducers(unittest.TestCase):
    def test_auth_verifier_must_not_approve_when_comm_and_web_were_not_started(self) -> None:
        with tempfile.TemporaryDirectory(prefix="q01_auth_missing_apps_") as td:
            base = Path(td)
            paths = _create_local_rapid_copy(base / "scada")
            log_root = base / "logs"
            server_log, comm_log, web_log = _create_logs(log_root)
            cursors = rot._snapshot_log_cursors(
                {"server": server_log, "comm": comm_log, "web": web_log}
            )

            class ServerOnlyController:
                def is_active(self, service: str) -> bool:
                    return service == "scadaserver6.service"

            with self.assertRaisesRegex(RuntimeError, "autenticação pós-subida não confirmada"):
                rot.verify_rapid_post_start_auth(
                    paths,
                    ["scadaserver6.service"],
                    comm_username="ScadaComm",
                    web_username="ScadaWeb",
                    controller=ServerOnlyController(),
                    log_cursors=cursors,
                    log_root=log_root,
                    reader_bin=base / "missing-reader",
                    timeout_s=0.2,
                    poll_interval_s=0.01,
                )

    def test_log_replacement_between_inode_check_and_open_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="q01_log_inode_race_") as td:
            base = Path(td)
            log_path = base / "ScadaServer.log"
            displaced = base / "ScadaServer.old.log"
            replacement = base / "replacement.log"
            prefix = b"captured-before-start\n"
            log_path.write_bytes(prefix + b"old log tail\n")
            replacement.write_bytes(
                prefix + b"User ScadaComm is successfully authenticated\n"
            )
            original_stat = log_path.stat()
            cursor = rot.LogCursor(
                path=log_path,
                offset=len(prefix),
                inode=original_stat.st_ino,
                existed=True,
            )
            original_open = Path.open
            swapped = False

            def replace_after_stat(path: Path, *args, **kwargs):
                nonlocal swapped
                if path == log_path and not swapped:
                    swapped = True
                    log_path.rename(displaced)
                    replacement.rename(log_path)
                return original_open(path, *args, **kwargs)

            with patch.object(Path, "open", replace_after_stat):
                with self.assertRaisesRegex(RuntimeError, "inode|rotação"):
                    rot._read_log_delta_strict(cursor)
            self.assertTrue(swapped)

    def test_retrying_rollback_preserves_original_service_set_from_journal(self) -> None:
        with tempfile.TemporaryDirectory(prefix="q01_rollback_retry_services_") as td:
            base = Path(td)
            paths = _create_local_rapid_copy(base / "scada")
            backup_root = base / "backups"
            backup_dir = rot._create_backup(paths, backup_root)
            original_services = set(DEFAULT_ACTIVE)
            currently_active = {"scadaserver6.service", "scadacomm6.service"}
            rot._write_journal(
                backup_root,
                {
                    "state": "in_progress",
                    "operation": "rollback",
                    "backupDir": str(backup_dir.resolve()),
                    "scadaRoot": str(Path(rot.os.path.realpath(str(paths.scada_root)))),
                    "previouslyActive": sorted(original_services),
                    "filesModified": True,
                    "pid": 123,
                    "startedAtUtc": "2026-12-11T00:00:00Z",
                },
            )
            controller = FakeServiceController(currently_active)

            rot.rollback_rapid_secrets(
                backup_dir,
                paths=paths,
                backup_root=backup_root,
                service_controller=controller,
            )

            self.assertEqual(controller.active, original_services)
            self.assertIsNone(rot._read_journal(backup_root))

    def test_one_shot_service_start_failure_restores_apply_and_service_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="q01_apply_start_once_") as td:
            base = Path(td)
            paths = _create_local_rapid_copy(base / "scada")
            log_root = base / "logs"
            server_log, _, _ = _create_logs(log_root)
            before = {label: path.read_bytes() for label, path in paths.all_files()}
            controller = FakeServiceController(
                DEFAULT_ACTIVE,
                on_start=_auth_log_writer(server_log),
                fail_start_once="scadacomm6.service",
            )

            with self.assertRaisesRegex(RuntimeError, "rollback automático concluído"):
                rot.rotate_rapid_secrets(
                    paths,
                    backup_root=base / "backups",
                    service_controller=controller,
                    log_root=log_root,
                    reader_bin=base / "missing-reader",
                    auth_timeout_s=0.5,
                )

            self.assertEqual(
                {label: path.read_bytes() for label, path in paths.all_files()}, before
            )
            self.assertEqual(controller.active, DEFAULT_ACTIVE)
            self.assertIsNone(rot._read_journal(base / "backups"))


if __name__ == "__main__":
    unittest.main()
