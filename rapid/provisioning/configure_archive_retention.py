#!/usr/bin/env python3
"""Limite e rotação do arquivo histórico do Rapid SCADA (FAB-0109; FAB-0096 B2).

O arquivo de minutos (ModArcBasic, código ``Min``) gira por dia (pastas ``MinAAAAMMDD``) e o
Rapid apaga sozinho o que passa de ``Retention`` dias. A instalação veio com 365 dias: ~10,8 MB
por dia com 22 geradores (~4 GB/ano), ~175 GB/ano com 1000, contra 40 GB livres na VM.

Este utilitário versionado:
- mede o arquivo (tamanho atual, média por dia dos últimos 7 dias completos, disco livre);
- calcula a retenção por ``--days N`` ou pelo teto ``--max-gb G`` (dias = teto / média diária);
- por padrão só mostra o plano (dry-run); com ``--confirm`` muda SOMENTE o valor de
  ``<Option name="Retention">`` do arquivo escolhido em ScadaServerConfig.xml (backup antes,
  gravação atômica com o mesmo dono e modo, conferência depois); o resto do XML fica idêntico;
- com ``--restart`` (só junto com ``--confirm``) reinicia o scadaserver6 para aplicar. Sem ele,
  vale no próximo reinício do Rapid Server. Se o restart falhar, o XML original é reposto
  (nada fica pendente para a próxima partida) e a saída é 5.

DESLIGADO POR PADRÃO (Q01 rev 73): ``--confirm`` só grava com RC_RAPID_ARCHIVE_RETENTION_POLICY
preenchida com a referência da política de retenção aprovada pelo diretor (prazo e arquivo);
sem ela, saída 6 e nada gravado. O dry-run (medida e plano) funciona sempre.

Estrutura esperada (lida na VM no FAB-0096): ``<Archive code="Min" kind="Historical"
module="ModArcBasic">`` com filhos ``<Option name="..." value="..."/>``. Qualquer outra forma é
recusada (saída 3), sem adivinhar. Nenhum comando é enviado a geradores.

Saída: 0 ok; 2 uso; 3 estrutura inesperada; 4 projeção acima do disco disponível (só aviso no
dry-run; recusa no --confirm); 5 falha ao reiniciar (XML original reposto); 6 desligado (sem
política aprovada).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

SCADA = Path(os.environ.get("RC_RAPID_SCADA_ROOT", "/opt/scada"))
CONFIG = SCADA / "ScadaServer/Config/ScadaServerConfig.xml"
ARCHIVE_ROOT = Path(os.environ.get("RC_RAPID_ARCHIVE_DIR", SCADA / "Archive"))
SERVER_SERVICE = "scadaserver6.service"
MIN_DAYS, MAX_DAYS = 7, 3650
SAMPLE_DAYS = 7
EXIT_USAGE, EXIT_STRUCTURE, EXIT_DISK, EXIT_RESTART, EXIT_DISABLED = 2, 3, 4, 5, 6
POLICY_ENV = "RC_RAPID_ARCHIVE_RETENTION_POLICY"


class RetentionError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _archive_block(text: str, code: str) -> tuple[int, int]:
    """Posição (início, fim) do único <Archive ... code="X" ...>...</Archive> do texto."""
    pattern = re.compile(r"<Archive\b[^>]*>.*?</Archive>", re.S)
    hits = [m for m in pattern.finditer(text)
            if re.search(r'\bcode="%s"' % re.escape(code), m.group(0).split(">", 1)[0])]
    if len(hits) != 1:
        raise RetentionError(EXIT_STRUCTURE, f"esperado 1 <Archive code=\"{code}\">, achados {len(hits)}")
    return hits[0].start(), hits[0].end()


def read_retention(config: Path, code: str) -> tuple[int, dict]:
    """Retention atual (dias) do arquivo ``code``, validando a estrutura pelo parser XML."""
    try:
        root = ET.parse(config).getroot()
    except (OSError, ET.ParseError) as exc:
        raise RetentionError(EXIT_STRUCTURE, f"não foi possível ler {config}: {exc}") from exc
    archives = [a for a in root.iter("Archive") if a.get("code") == code]
    if len(archives) != 1:
        raise RetentionError(EXIT_STRUCTURE, f"esperado 1 <Archive code=\"{code}\">, achados {len(archives)}")
    archive = archives[0]
    if archive.get("module") != "ModArcBasic" or archive.get("kind") != "Historical":
        raise RetentionError(
            EXIT_STRUCTURE,
            f"arquivo {code} não é ModArcBasic/Historical ({archive.get('module')}/{archive.get('kind')})",
        )
    options = {}
    for option in archive.findall("Option"):
        options.setdefault(option.get("name"), []).append(option.get("value"))
    values = options.get("Retention") or []
    if len(values) != 1 or not str(values[0]).isdigit():
        raise RetentionError(EXIT_STRUCTURE, f"<Option name=\"Retention\"> do arquivo {code}: {values!r}")
    return int(values[0]), {k: v for k, v in options.items()}


def write_retention(config: Path, code: str, days: int) -> Path:
    """Troca só o value do Retention do arquivo ``code``; devolve o backup criado."""
    raw = config.read_bytes()
    text = raw.decode("utf-8")
    start, end = _archive_block(text, code)
    block = text[start:end]
    options = list(re.finditer(r"<Option\b[^>]*\bname=\"Retention\"[^>]*/>", block))
    if len(options) != 1:
        raise RetentionError(EXIT_STRUCTURE, f"esperado 1 <Option name=\"Retention\"> em {code}, achados {len(options)}")
    option = options[0].group(0)
    new_option, count = re.subn(r'\bvalue="\d+"', f'value="{int(days)}"', option)
    if count != 1:
        raise RetentionError(EXIT_STRUCTURE, f"Option Retention sem value numérico: {option}")
    new_block = block[: options[0].start()] + new_option + block[options[0].end():]
    new_text = text[:start] + new_block + text[end:]

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    backup = config.with_name(f"{config.name}.bak-retention-{stamp}")
    shutil.copy2(config, backup)
    _atomic_write(config, new_text.encode("utf-8"))
    return backup


def _atomic_write(config: Path, data: bytes) -> None:
    """Grava ``data`` em ``config`` de forma atômica, com o mesmo dono e modo."""
    st = config.stat()
    tmp = config.with_name(f".{config.name}.retention-{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, st.st_mode & 0o7777)
        if hasattr(os, "chown"):
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except PermissionError:
                pass
        os.replace(tmp, config)
    finally:
        tmp.unlink(missing_ok=True)


def measure(archive_dir: Path, code: str, today: str | None = None) -> dict:
    """Tamanho por dia das pastas/arquivos ``<code>AAAAMMDD``; média dos últimos dias completos."""
    today = today or time.strftime("%Y%m%d", time.gmtime())
    days: dict[str, int] = {}
    if archive_dir.is_dir():
        for entry in archive_dir.iterdir():
            match = re.fullmatch(re.escape(code) + r"(\d{8})", entry.name)
            if not match:
                continue
            if entry.is_dir():
                size = sum(p.stat().st_size for p in entry.rglob("*") if p.is_file())
            else:
                size = entry.stat().st_size
            days[match.group(1)] = days.get(match.group(1), 0) + size
    complete = sorted(day for day in days if day < today)[-SAMPLE_DAYS:]
    per_day = int(sum(days[d] for d in complete) / len(complete)) if complete else None
    usage = shutil.disk_usage(archive_dir if archive_dir.exists() else archive_dir.parent)
    return {
        "dir": str(archive_dir), "daysOnDisk": len(days), "bytesTotal": sum(days.values()),
        "bytesPerDay": per_day, "sampleDays": len(complete), "diskFree": usage.free,
    }


def plan_days(args, stats: dict) -> int:
    if args.days is not None:
        days = int(args.days)
    else:
        if not stats["bytesPerDay"]:
            raise RetentionError(EXIT_USAGE, "--max-gb sem medida de bytes/dia (arquivo vazio); use --days")
        days = int(math.floor(float(args.max_gb) * 1024**3 / stats["bytesPerDay"]))
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise RetentionError(EXIT_USAGE, f"retenção de {days} dias fora da faixa {MIN_DAYS}-{MAX_DAYS}")
    return days


def restart_server() -> None:
    result = subprocess.run(["systemctl", "restart", SERVER_SERVICE], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RetentionError(EXIT_RESTART, f"systemctl restart {SERVER_SERVICE}: {result.stderr.strip()}")


def run(argv: list[str] | None = None, out=None) -> int:
    out = out or sys.stdout
    parser = argparse.ArgumentParser(description="Limite/rotação do arquivo histórico do Rapid SCADA")
    size = parser.add_mutually_exclusive_group(required=True)
    size.add_argument("--days", type=int, help="retenção em dias")
    size.add_argument("--max-gb", type=float, help="teto em GB; dias = teto / média diária medida")
    parser.add_argument("--archive", default="Min", choices=("Min", "Hour"))
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--archive-dir", type=Path, default=None)
    parser.add_argument("--confirm", action="store_true", help="grava (padrão: só mostra)")
    parser.add_argument("--restart", action="store_true", help="reinicia o scadaserver6 após gravar")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return EXIT_USAGE if exc.code else 0
    try:
        if args.restart and not args.confirm:
            raise RetentionError(EXIT_USAGE, "--restart só junto com --confirm")
        current, _options = read_retention(args.config, args.archive)
        stats = measure(args.archive_dir or ARCHIVE_ROOT / args.archive, args.archive)
        days = plan_days(args, stats)
        projected = stats["bytesPerDay"] * days if stats["bytesPerDay"] else None
        available = stats["diskFree"] + stats["bytesTotal"]
        report = {
            "config": str(args.config), "archive": args.archive, "retentionNow": current,
            "retentionNew": days, "measure": stats, "projectedBytes": projected,
            "availableBytes": available, "mode": "confirm" if args.confirm else "dry-run",
        }
        over = projected is not None and projected > available * 0.8
        if over:
            report["warning"] = "projeção acima de 80% do disco disponível para o arquivo"
        if not args.confirm or days == current:
            report["result"] = "sem mudança" if days == current else "nada gravado (use --confirm)"
            out.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            return EXIT_DISK if over else 0
        if over:
            raise RetentionError(EXIT_DISK, f"projeção {projected} B > 80% de {available} B; escolha menos dias")
        policy = os.environ.get(POLICY_ENV, "").strip()
        if not policy:
            raise RetentionError(
                EXIT_DISABLED,
                f"retenção desligada: defina {POLICY_ENV} com a referência da política aprovada "
                "pelo diretor (prazo e arquivo); nada gravado",
            )
        report["policy"] = policy
        before = args.config.read_bytes()
        backup = write_retention(args.config, args.archive, days)
        after_value, _ = read_retention(args.config, args.archive)
        if after_value != days:
            _atomic_write(args.config, before)
            raise RetentionError(EXIT_STRUCTURE, "conferência após gravar falhou; arquivo original reposto")
        report.update({"result": "gravado", "backup": str(backup)})
        if args.restart:
            try:
                restart_server()
            except RetentionError as exc:
                # Não deixa a mudança armada para a próxima partida: volta o XML original.
                try:
                    _atomic_write(args.config, before)
                    restored = args.config.read_bytes() == before
                except OSError as restore_exc:
                    restored, exc_detail = False, f"{type(restore_exc).__name__}: {restore_exc}"
                else:
                    exc_detail = "conteúdo diferente após repor"
                if restored:
                    raise RetentionError(
                        EXIT_RESTART,
                        f"{exc}; XML original reposto (Retention={current}); "
                        f"verifique o estado do {SERVER_SERVICE}",
                    ) from exc
                raise RetentionError(
                    EXIT_RESTART,
                    f"{exc}; FALHA ao repor o XML original ({exc_detail}): restaure {backup} "
                    f"antes do próximo início do {SERVER_SERVICE}",
                ) from exc
            report["restarted"] = SERVER_SERVICE
        else:
            report["note"] = f"vale no próximo reinício do {SERVER_SERVICE}"
        out.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        return 0
    except RetentionError as exc:
        print(f"ERRO: {exc}", file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    raise SystemExit(run())
