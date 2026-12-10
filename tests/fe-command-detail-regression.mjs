import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const detail = readFileSync("frontend/src/features/generators/GeneratorDetailScreen.tsx", "utf8");
assert.ok(
  detail.includes("result.ok === true && result.feedback_confirmed === true"),
  "FE-02: tela de detalhe deve exigir result.ok e feedback_confirmed para sucesso",
);
assert.ok(
  detail.includes(
    'result.ok === false || result.state === "failed" || result.state === "rejected"',
  ),
  "FE-02: tela de detalhe deve tratar resposta de falha/rejeição como erro",
);
assert.ok(
  !detail.includes("aceito pelo controlador"),
  "FE-02: fallback enganoso 'aceito pelo controlador' deve ser removido",
);
assert.ok(
  detail.includes("data-command-tone={message.tone}") &&
    detail.includes("border-offline/50") &&
    detail.includes("border-alert/50") &&
    detail.includes("border-online/50"),
  "FE-02: banner deve distinguir visualmente sucesso, aviso e erro",
);
assert.ok(
  detail.includes("if (commandBusy) return;"),
  "FE-02: deve impedir disparo concorrente enquanto commandBusy estiver ativo",
);
assert.ok(
  detail.includes("Gerador sem comunicação ou com telemetria desatualizada.") &&
    detail.includes("O gerador já está em operação.") &&
    detail.includes("O gerador já está parado."),
  "FE-02: blockReason deve informar o motivo real do bloqueio",
);

const delBtn = readFileSync("frontend/src/features/generators/DeleteGeneratorButton.tsx", "utf8");
assert.ok(
  delBtn.includes("const [busy, setBusy] = useState(false);") &&
    delBtn.includes("disabled={busy}") &&
    delBtn.includes("if (busy) return;") &&
    delBtn.includes("setBusy(false);"),
  "FE-12: DeleteGeneratorButton deve bloquear cliques concorrentes com estado busy",
);

console.log("FE-02 (detail) & FE-12 regression: OK");
