/**
 * RCG-08 F06-01: o painel de alarmes só mostra "OK / Sem alarmes ativos" com prova (contagem
 * lida = 0). Contagem ausente (sem canal, offline ou desatualizada) = N/D, nunca sucesso.
 */
export function detailAlarmPanel(
  rowCount: number,
  alarms: number | null | undefined,
): "rows" | "ok" | "count" | "nd" {
  if (rowCount > 0) return "rows";
  if (alarms == null || !Number.isFinite(alarms)) return "nd";
  return alarms <= 0 ? "ok" : "count";
}

/** RCG-08 F06-01: plano de manutenção só é "OK" com state === "ok"; ausente/unknown = N/D. */
export function maintenancePlanBadge(state: string | null | undefined): {
  tone: "ok" | "warn" | "muted";
  label: string;
} {
  if (state === "ok") return { tone: "ok", label: "OK" };
  if (state === "due" || state === "warning") return { tone: "warn", label: "Próx." };
  return { tone: "muted", label: "N/D" };
}
