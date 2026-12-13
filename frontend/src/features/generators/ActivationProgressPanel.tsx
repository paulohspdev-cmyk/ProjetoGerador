import { useEffect, useState } from "react";
import { Check, Circle, LoaderCircle, X } from "lucide-react";

import { industrialApi, type GeneratorLifecycle } from "@/lib/industrial-api";
import { cn } from "@/lib/utils";
import {
  ACTIVATION_STATE_LABEL,
  activationProgress,
  boundChannelCount,
  type ActivationState,
  type OperationPhase,
  type StepStatus,
} from "./activation-progress";
import { useGenerators } from "./GeneratorsProvider";

const LIFECYCLE_POLL_MS = 3000;

const STATE_TONE: Record<ActivationState, string> = {
  cadastrado: "border-border text-muted-foreground",
  provisionando: "border-border text-foreground",
  aguardando_comunicacao: "border-border text-muted-foreground",
  online: "border-online/50 text-online",
  comunicando_com_alarme: "border-alert/50 text-alert",
  falha_configuracao: "border-offline/50 text-offline",
  sem_comunicacao: "border-offline/50 text-offline",
};

const STEP_ICON: Record<StepStatus, typeof Check> = {
  done: Check,
  active: LoaderCircle,
  pending: Circle,
  failed: X,
};

/**
 * RCG-09 Fase 6: os 7 passos da ativação depois de salvar. Estado só com prova (operação do
 * backend, binding com canais, telemetria real); fechar o diálogo não cancela nada no backend.
 */
export function ActivationProgressPanel({
  generatorId,
  operation,
  operationError,
}: {
  generatorId: string;
  operation: OperationPhase;
  operationError: string;
}) {
  const { generators } = useGenerators();
  const generator = generators.find((item) => item.id === generatorId);
  const [lifecycle, setLifecycle] = useState<GeneratorLifecycle | null>(null);
  const [lifecycleError, setLifecycleError] = useState("");

  useEffect(() => {
    let active = true;
    const load = () =>
      industrialApi.lifecycle
        .get(generatorId)
        .then((row) => {
          if (!active) return;
          setLifecycle(row);
          setLifecycleError("");
        })
        .catch((cause: unknown) => {
          if (active)
            setLifecycleError(cause instanceof Error ? cause.message : "estado indisponível");
        });
    void load();
    const timer = window.setInterval(() => void load(), LIFECYCLE_POLL_MS);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [generatorId, operation]);

  const progress = activationProgress({
    saved: true,
    packRefusal: lifecycle ? (lifecycle.provisionRefusal ?? null) : null,
    operation,
    industrialStateConsistent: lifecycle?.industrialStateConsistent,
    channelsBound: boundChannelCount(lifecycle != null, lifecycle?.binding),
    telemetry: generator
      ? {
          status: generator.status,
          lastTelemetryAt: generator.lastTelemetryAt,
          telemetryStale: generator.telemetryStale,
          communicating: generator.communicating,
          communication: generator.communication,
          alarmActive: generator.alarmState?.active === true || generator.status === "alerta",
        }
      : null,
  });
  const state = progress.state;

  return (
    <section
      className="mt-4 rounded-xl border border-border bg-background/35 p-4"
      aria-label="Ativação do gerador"
      data-activation-state={state ?? "nao_salvo"}
    >
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-sm font-extrabold">Ativação</h4>
        {state && (
          <span
            className={cn("rounded-full border px-2 py-0.5 text-xs font-bold", STATE_TONE[state])}
          >
            {ACTIVATION_STATE_LABEL[state]}
          </span>
        )}
      </div>
      <ol className="mt-3 grid gap-1.5 text-sm">
        {progress.steps.map((step, index) => {
          const Icon = STEP_ICON[step.status];
          return (
            <li key={step.label} className="flex items-center gap-2" data-step-status={step.status}>
              <Icon
                aria-hidden
                className={cn(
                  "size-4 shrink-0",
                  step.status === "done" && "text-online",
                  step.status === "active" && "animate-spin text-muted-foreground",
                  step.status === "pending" && "text-muted-foreground/50",
                  step.status === "failed" && "text-offline",
                )}
              />
              <span className={cn(step.status === "pending" && "text-muted-foreground")}>
                {index + 1}. {step.label}
              </span>
            </li>
          );
        })}
      </ol>
      {operationError && (
        <p className="mt-3 rounded-lg border border-offline/40 bg-offline/10 p-3 text-xs text-offline">
          {operationError}
        </p>
      )}
      {state === "cadastrado" && lifecycle?.provisionRefusal && (
        <p className="mt-3 text-xs text-muted-foreground">
          Sem provisionamento automático: {lifecycle.provisionRefusal}.
        </p>
      )}
      {lifecycleError && (
        <p className="mt-3 text-xs text-muted-foreground">Ciclo de vida: N/D ({lifecycleError})</p>
      )}
      <p className="mt-3 text-xs text-muted-foreground">
        Fechar não cancela a ativação; o andamento continua no card do gerador.
      </p>
    </section>
  );
}
