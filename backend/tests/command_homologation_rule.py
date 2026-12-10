"""RCG-07 FAB-0089 (Q01 B5 / E01 N21): regra única de homologação de comando no pack.

controller_library.command_homologation_block é o ponto único usado pela API e pela bridge.
Tabela de política sobre TODOS os packs de produção e cada condição isolada.
"""

import os
import tempfile

os.environ.setdefault("RC_DATA_DIR", tempfile.mkdtemp(prefix="rc-command-rule-"))

from app.controller_library import (  # noqa: E402
    COMMAND_FIELD_STATES_ALLOWED,
    command_homologation_block,
    list_controller_packs,
)

assert COMMAND_FIELD_STATES_ALLOWED == {"field_validated", "authorized_first_field_validation_pending"}

opened, blocked = set(), {}
for pack in list_controller_packs():
    if pack.get("lifecycle") != "production":
        continue
    for action in ("start", "stop"):
        reason = command_homologation_block(pack, action)
        if reason is None:
            opened.add(pack["model"])
        else:
            blocked[(pack["model"], action)] = reason
assert opened == {"InteliGen 200", "InteliGen NT BaseBox", "InteliLite 4 AMF 25", "InteliCompact NT"}, opened
assert "capability" in blocked[("IG4 200", "start")] and "capability" in blocked[("IG4 200", "stop")]
print(f"Política dos packs de produção: liberado só {sorted(opened)}; {len(blocked)} combinações "
      "bloqueadas (IG4 200 START/STOP incluídos): OK")

base = {
    "capabilities": {"start": True},
    "commands": {"start": {"executor": "x"}},
    "homologationCandidates": {"start": {"documented": True, "fieldState": "field_validated"}},
}
assert command_homologation_block(base, "START ") is None
first = {**base, "homologationCandidates": {"start": {"fieldState": "authorized_first_field_validation_pending"}}}
assert command_homologation_block(first, "start") is None
cases = {
    "pack ausente": (None, "não encontrado"),
    "capability desligada": ({**base, "capabilities": {"start": False}}, "capability"),
    "capability ausente": ({**base, "capabilities": {}}, "capability"),
    "capability string": ({**base, "capabilities": {"start": "true"}}, "capability"),
    "commands vazio": ({**base, "commands": {}}, "commands vazio"),
    "commands não-dict": ({**base, "commands": {"start": True}}, "commands vazio"),
    "fieldState pending": ({**base, "homologationCandidates": {"start": {"fieldState": "pending"}}}, "fieldState=pending"),
    "fieldState lab": ({**base, "homologationCandidates": {"start": {"fieldState": "lab_path_prepared_field_validation_pending"}}}, "lab_path"),
    "fieldState ausente": ({**base, "homologationCandidates": {}}, "fieldState=ausente"),
    "só documented": ({**base, "homologationCandidates": {"start": {"documented": True}}}, "fieldState=ausente"),
}
for label, (pack, fragment) in cases.items():
    reason = command_homologation_block(pack, "start")
    assert reason and fragment in reason, (label, reason)
print(f"Cada condição faltante bloqueia sozinha com motivo explícito ({len(cases)} casos): OK")
print("RC Geradores regra única de homologação de comando (FAB-0089 B5/N21): OK")
