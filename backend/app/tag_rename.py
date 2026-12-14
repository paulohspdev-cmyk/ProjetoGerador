"""Troca da tag de gerador já provisionado (FAB-0133): regra única da API e da CLI.

O banco (``db.rename_generator_tag``) garante a transação e as recusas do cadastro. Aqui entra o
que só o ambiente sabe: as allowlists de comando (``RC_*_ALLOWLIST``) aceitam a tag no lugar do id,
então renomear com uma das duas tags citada daria ou tiraria permissão de comando sem ninguém pedir.
"""

import os

from . import db


def confirmation_text(current_tag: str, new_tag: str) -> str:
    return f"RENOMEAR {str(current_tag).strip().upper()} PARA {str(new_tag).strip().upper()}"


def _assert_not_in_command_allowlists(tags: tuple[str, str]) -> None:
    wanted = {str(tag).strip().lower() for tag in tags}
    for name, value in sorted(os.environ.items()):
        if not (name.startswith("RC_") and name.endswith("_ALLOWLIST")):
            continue
        if wanted & {item.strip().lower() for item in value.split(",")}:
            raise db.GeneratorTagConflictError(
                f"{name} cita a tag antiga ou a nova; troque pelo id do gerador na configuração "
                "antes de renomear, para a permissão de comando não mudar junto"
            )


def rename(generator_id: str, current_tag: str, new_tag: str, *, actor: str, reason: str,
           dry_run: bool = False) -> dict:
    _assert_not_in_command_allowlists((current_tag, new_tag))
    return db.rename_generator_tag(
        generator_id, current_tag, new_tag, actor=actor, reason=reason, dry_run=dry_run
    )
