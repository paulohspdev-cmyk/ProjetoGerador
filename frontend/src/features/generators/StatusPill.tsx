import type { GeneratorDisplayStatus, GenStatus } from "@/data/generators";
import { generatorDisplayStatus, statusLabel } from "@/data/generators";
import { cn } from "@/lib/utils";

import { communicationStatusLabel } from "./dse-alarm-display";

const styles: Record<GeneratorDisplayStatus, string> = {
  online: "bg-online/15 text-online border-online/40",
  alerta: "bg-alert/15 text-alert border-alert/40",
  offline: "bg-offline/15 text-offline border-offline/40",
  nao_configurado: "bg-muted text-muted-foreground border-border",
  stale: "bg-offline/15 text-offline border-offline/40",
};

export function StatusPill({
  status,
  telemetryStale,
  communicating,
  className,
}: {
  status: GenStatus;
  telemetryStale?: boolean | undefined;
  /** FAB-0123: em alarme mas respondendo -> "COMUNICANDO · EM ALARME". */
  communicating?: boolean | undefined;
  className?: string;
}) {
  const displayStatus = generatorDisplayStatus({ status, telemetryStale });
  const label =
    displayStatus === "stale"
      ? "SEM COMUNICAÇÃO"
      : communicationStatusLabel(
          { id: "", status, telemetryStale, communicating },
          statusLabel[displayStatus],
        );
  return (
    <span
      className={cn(
        "num rounded-sm border px-1.5 py-0.5 text-[9px] font-bold tracking-wider",
        styles[displayStatus],
        className,
      )}
    >
      {label}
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
