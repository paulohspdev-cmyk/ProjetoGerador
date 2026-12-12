import type { GenStatus, Generator, GeneratorState } from "@/data/generators";
import { generatorState } from "@/data/generators";
import { cn } from "@/lib/utils";

// FAB-0126: a pílula usa o vocabulário único de estado (mesmo nome em todas as telas).
// Rótulo da pílula (caixa alta) = generatorStateLabel; stale entra em "SEM COMUNICAÇÃO".
const PILL_LABEL: Record<GeneratorState, string> = {
  online: "ONLINE",
  comunicando_alarme: "COMUNICANDO COM ALARME",
  sem_comunicacao: "SEM COMUNICAÇÃO",
  nao_configurado: "SEM VÍNCULO",
  retirado: "RETIRADO",
  // R94-F2: desconhecido fica neutro e diz N/D (nunca cor operacional forte)
  nd: "ESTADO N/D",
};

const styles: Record<GeneratorState, string> = {
  online: "bg-online/15 text-online border-online/40",
  comunicando_alarme: "bg-alert/15 text-alert border-alert/40",
  sem_comunicacao: "bg-offline/15 text-offline border-offline/40",
  nao_configurado: "bg-muted text-muted-foreground border-border",
  retirado: "bg-muted text-muted-foreground border-border",
  nd: "bg-muted text-muted-foreground border-border",
};

export function StatusPill({
  status,
  telemetryStale,
  communicating,
  communication,
  enabled,
  reason,
  className,
}: {
  status: GenStatus;
  telemetryStale?: boolean | undefined;
  /** FAB-0123: em alarme mas respondendo -> "Comunicando com alarme". */
  communicating?: boolean | null | undefined;
  /** R95-01: comunicação "offline"/"degraded" prevalece sobre status online. */
  communication?: Generator["communication"] | null | undefined;
  enabled?: boolean | undefined;
  /** Motivo do estado (generatorStateReason), mostrado na dica. */
  reason?: string | undefined;
  className?: string;
}) {
  const state = generatorState({ status, telemetryStale, communicating, communication, enabled });
  return (
    <span
      title={reason || undefined}
      className={cn(
        "num rounded-sm border px-1.5 py-0.5 text-[9px] font-bold tracking-wider",
        styles[state],
        className,
      )}
    >
      {PILL_LABEL[state]}
    </span>
  );
}
export function StatusDot({ status }: { status: GenStatus }) {
  const color =
    status === "online"
      ? "text-online"
      : status === "alerta"
        ? "text-alert"
        : status === "offline"
          ? "text-offline"
          : "text-idle";
  return (
    <span className={cn("led inline-block size-2", color)} style={{ background: "currentColor" }} />
  );
}
