"""RCG-07 FAB-0089 (Q01 B5 / E01 N21, H05): regra única de homologação de comando no pack.

controller_library.command_homologation_decision é o ponto único usado pela API e pela bridge.
Operação normal: só fieldState "field_validated" libera. "authorized_first_field_validation_pending"
só libera em modo de validação em campo explícito, por gerador, com expiração (desligado por padrão).
"""

import os
import tempfile
import time
from datetime import datetime, timezone

os.environ.setdefault("RC_DATA_DIR", tempfile.mkdtemp(prefix="rc-command-rule-"))
os.environ.pop("RC_FIELD_VALIDATION_WINDOWS", None)

from app.controller_library import (  # noqa: E402
    FIELD_VALIDATION_WINDOW_MAX_SECONDS,
    command_homologation_block,
    command_homologation_decision,
    field_validation_windows,
    list_controller_packs,
)


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


packs = [pack for pack in list_controller_packs() if pack.get("lifecycle") == "production"]
PENDING_MODELS = {"InteliGen NT BaseBox", "InteliLite 4 AMF 25", "InteliCompact NT"}

# 1) Operação normal (sem janela configurada): só IG200 libera. H05: 0 liberações pendentes.
opened, blocked = set(), {}
for pack in packs:
    for action in ("start", "stop"):
        reason = command_homologation_block(pack, action, "gen-qualquer")
        if reason is None:
            opened.add(pack["model"])
        else:
            blocked[(pack["model"], action)] = reason
assert opened == {"InteliGen 200"}, opened
for model in PENDING_MODELS:
    assert "modo de validação em campo" in blocked[(model, "start")], blocked[(model, "start")]
assert "capability" in blocked[("IG4 200", "start")] and "capability" in blocked[("IG4 200", "stop")]
print(f"Operação normal: liberado só {sorted(opened)}; {len(blocked)} combinações bloqueadas "
      "(BaseBox/IL4/ICNT pendentes e IG4 200 incluídos): OK")

# 2) Modo de validação em campo: libera SÓ o gerador configurado, SÓ o fieldState de 1ª validação.
now = time.time()
os.environ["RC_FIELD_VALIDATION_WINDOWS"] = f"gen-basebox@{iso(now + 3600)}"
for pack in packs:
    for action in ("start", "stop"):
        decision = command_homologation_decision(pack, action, "gen-basebox")
        other = command_homologation_decision(pack, action, "gen-outro")
        if pack["model"] in PENDING_MODELS:
            assert decision["allowed"] and decision["mode"] == "field_validation", (pack["model"], decision)
            assert abs(decision["expiresAt"] - (now + 3600)) < 2
            assert not other["allowed"], (pack["model"], other)
        elif pack["model"] == "InteliGen 200":
            assert decision["allowed"] and decision["mode"] == "normal"
        else:
            # Janela nunca promove pack sem capability/contrato ou com fieldState pending/lab.
            assert not decision["allowed"], (pack["model"], decision)
os.environ.pop("RC_FIELD_VALIDATION_WINDOWS")
print("Modo de validação em campo: libera só o gerador configurado e só fieldState de 1ª validação; "
      "IG4 200 e DSE continuam bloqueados: OK")

# 3) Janelas inválidas são ignoradas (fail-closed).
cases = {
    "sem expiração": "gen-a",
    "separador sem data": "gen-a@",
    "data ilegível": "gen-a@amanha",
    "sem fuso": f"gen-a@{iso(now + 600)[:-1]}",
    "vencida": f"gen-a@{iso(now - 1)}",
    "longa demais": f"gen-a@{iso(now + FIELD_VALIDATION_WINDOW_MAX_SECONDS + 3600)}",
    "id vazio": f"@{iso(now + 600)}",
}
for label, raw in cases.items():
    assert field_validation_windows(raw, now) == {}, (label, field_validation_windows(raw, now))
both = field_validation_windows(f"gen-a@{iso(now + 600)}, gen-b@{iso(now - 5)}", now)
assert set(both) == {"gen-a"}, both
assert field_validation_windows("", now) == {} and field_validation_windows(None, now) == {}
print(f"Janelas inválidas ignoradas ({len(cases)} casos); padrão desligado: OK")

# 4) Cada condição isolada bloqueia sozinha, com motivo; a janela não substitui nenhuma.
base = {
    "capabilities": {"start": True},
    "commands": {"start": {"executor": "x"}},
    "homologationCandidates": {"start": {"documented": True, "fieldState": "field_validated"}},
}
window = {"gen-a": now + 600}
assert command_homologation_decision(base, "START ", "gen-a", windows={})["allowed"]
first = {**base, "homologationCandidates": {"start": {"fieldState": "authorized_first_field_validation_pending"}}}
assert not command_homologation_decision(first, "start", "gen-a", windows={})["allowed"]
assert command_homologation_decision(first, "start", "gen-a", windows=window)["mode"] == "field_validation"
assert not command_homologation_decision(first, "start", None, windows=window)["allowed"]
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
    decision = command_homologation_decision(pack, "start", "gen-a", windows=window)
    assert not decision["allowed"] and fragment in decision["reason"], (label, decision)
print(f"Cada condição faltante bloqueia sozinha com motivo, mesmo com janela ativa ({len(cases)} casos): OK")
print("RC Geradores regra única de homologação de comando (FAB-0089 B5/N21/H05): OK")
