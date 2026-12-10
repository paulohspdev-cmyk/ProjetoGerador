import { useEffect, useMemo, useState } from "react";

import { useAuth } from "@/features/auth/AuthProvider";
import { useCommandGuard } from "@/features/scada/ScadaOpsProvider";
import type { Generator } from "@/data/generators";
import { rcApi, type IndustrialCommandAction } from "@/lib/api";
import { industrialApi, type MaintenancePlan } from "@/lib/industrial-api";

import { useGenerators } from "./GeneratorsProvider";
import { buildGeneratorDetailModel } from "./detail/generator-detail-model";
import { GeneratorDetailProfessionalLower } from "./detail/GeneratorDetailProfessionalLower";
import { GeneratorDetailProfessionalTop } from "./detail/GeneratorDetailProfessionalTop";
import { useGeneratorDetailData } from "./detail/useGeneratorDetailData";
import "./generator-detail.css";

export type CommandBanner = {
  tone: "success" | "warning" | "error";
  text: string;
};

export const IN_PROGRESS_COOLDOWN_MS = 60_000;

export function classifyCommandBanner(
  label: string,
  result: {
    ok?: boolean | undefined;
    feedback_confirmed?: boolean | undefined;
    state?: string | undefined;
    reason?: string | null | undefined;
    rpm_after?: number | null | undefined;
  },
): CommandBanner {
  const rpmConfirmation =
    result.rpm_after != null
      ? ` · RPM após comando: ${Math.round(result.rpm_after)} · sincronizando telemetria`
      : " · aguardando sincronização da telemetria";
  if (result.state === "in_progress") {
    const base = result.reason || `Comando ${label} em andamento, aguarde — não repita o comando`;
    return {
      tone: "warning",
      text: `${base}${rpmConfirmation}`,
    };
  }
  const failed = result.ok === false || result.state === "failed" || result.state === "rejected";
  const confirmed = !failed && result.ok === true && result.feedback_confirmed === true;
  if (confirmed) {
    return {
      tone: "success",
      text: `${result.reason || `Comando ${label} confirmado pelo controlador`}${rpmConfirmation}`,
    };
  }
  if (failed) {
    return {
      tone: "error",
      text: `${result.reason || `Comando ${label} rejeitado ou sem confirmação física`}${rpmConfirmation}`,
    };
  }
  return {
    tone: "warning",
    text: `${result.reason || `Comando ${label} enviado sem confirmação física`}${rpmConfirmation}`,
  };
}

export function GeneratorDetailScreen({ gen }: { gen: Generator }) {
  const { can } = useAuth();
  const { refresh } = useGenerators();
  const confirmCmd = useCommandGuard();
  const [commandBusy, setCommandBusy] = useState<IndustrialCommandAction | null>(null);
  const [inProgressCooldown, setInProgressCooldown] = useState<{
    action: IndustrialCommandAction;
    expectedRunning: boolean | null;
  } | null>(null);
  const [message, setMessage] = useState<CommandBanner | null>(null);
  const [plans, setPlans] = useState<MaintenancePlan[]>([]);
  const [maintenanceError, setMaintenanceError] = useState("");

  const model = useMemo(() => buildGeneratorDetailModel(gen), [gen]);
  const { events, eventError, trends, trendErrors, trendsLoading, configuredTrendMetrics } =
    useGeneratorDetailData(gen);

  useEffect(() => {
    let active = true;
    void industrialApi.maintenance
      .list()
      .then((rows) => {
        if (!active) return;
        setPlans(
          rows.filter((row) => row.generator_id === gen.id || row.generator_tag === gen.tag),
        );
        setMaintenanceError("");
      })
      .catch((error) => {
        if (active) {
          setMaintenanceError(
            error instanceof Error ? error.message : "Falha ao consultar manutenção.",
          );
        }
      });
    return () => {
      active = false;
    };
  }, [gen.id, gen.tag]);

  useEffect(() => {
    if (!inProgressCooldown) return;
    const timer = window.setTimeout(() => setInProgressCooldown(null), IN_PROGRESS_COOLDOWN_MS);
    return () => window.clearTimeout(timer);
  }, [inProgressCooldown]);

  useEffect(() => {
    if (!inProgressCooldown || inProgressCooldown.expectedRunning === null) return;
    if (model.runningKnown && model.running === inProgressCooldown.expectedRunning) {
      setInProgressCooldown(null);
    }
  }, [inProgressCooldown, model.running, model.runningKnown]);

  const configured = gen.enabled !== false && gen.status !== "nao_configurado";
  const operationallyReachable = !gen.telemetryStale && gen.status !== "offline";
  const canAction = (action: IndustrialCommandAction) => {
    if (inProgressCooldown !== null) return false;
    const base =
      can("operate") && configured && operationallyReachable && gen.capabilities?.[action] === true;
    if (!base) return false;
    if (action === "start") return model.runningKnown && model.running === false;
    if (action === "stop") return model.runningKnown && model.running === true;
    return true;
  };
  const blockReason = (action: IndustrialCommandAction, label: string): string | null => {
    if (inProgressCooldown !== null) return "Comando em andamento, aguarde — não repita o comando.";
    if (!can("operate")) return "Seu perfil não possui permissão para operar o gerador.";
    if (!configured) return "Gerador não está configurado ou está desativado.";
    if (!operationallyReachable) return "Gerador sem comunicação ou com telemetria desatualizada.";
    if (gen.capabilities?.[action] !== true)
      return `${label} não está homologado para esta controladora.`;
    if (action === "start") {
      if (!model.runningKnown) return "Estado do motor desconhecido; aguarde a telemetria.";
      if (model.running === true) return "O gerador já está em operação.";
    }
    if (action === "stop") {
      if (!model.runningKnown) return "Estado do motor desconhecido; aguarde a telemetria.";
      if (model.running === false) return "O gerador já está parado.";
    }
    return null;
  };
  const command = async (action: IndustrialCommandAction) => {
    if (commandBusy) return;
    const label = action.toUpperCase().replaceAll("_", " ");
    const blocked = blockReason(action, label);
    if (blocked) {
      setMessage({ tone: "error", text: blocked });
      return;
    }
    if (!confirmCmd(label)) return;

    setCommandBusy(action);
    setMessage(null);
    try {
      const result = await rcApi.generators.command(gen.id, action);
      if ((result.state as string | undefined) === "in_progress") {
        setInProgressCooldown({
          action,
          expectedRunning: action === "start" ? true : action === "stop" ? false : null,
        });
      }
      setMessage(classifyCommandBanner(label, result));
      await refresh();
    } catch (error) {
      setMessage({
        tone: "error",
        text: error instanceof Error ? error.message : "Falha ao executar o comando.",
      });
    } finally {
      setCommandBusy(null);
    }
  };

  const bannerToneClass =
    message?.tone === "error"
      ? "border-offline/50 bg-offline/15 text-offline"
      : message?.tone === "warning"
        ? "border-alert/50 bg-alert/15 text-alert"
        : "border-online/50 bg-online/15 text-online";

  return (
    <article className="gen-detail-professional gen-detail-fit scroll-slim relative min-h-0 min-w-0 flex-1 overflow-hidden">
      {message && (
        <div
          role={message.tone === "error" ? "alert" : "status"}
          data-command-tone={message.tone}
          className={`absolute right-3 top-3 z-20 flex max-w-md items-center justify-between gap-3 rounded-xl border px-4 py-3 text-sm ${bannerToneClass}`}
        >
          <span>{message.text}</span>
          <button
            type="button"
            onClick={() => setMessage(null)}
            aria-label="Fechar"
            className="grid size-7 place-items-center rounded-md hover:bg-white/5"
          >
            ×
          </button>
        </div>
      )}

      <GeneratorDetailProfessionalTop
        gen={gen}
        model={model}
        canAction={canAction}
        commandBusy={commandBusy}
        onCommand={command}
      />
      <GeneratorDetailProfessionalLower
        model={model}
        events={events}
        eventError={eventError}
        plans={plans}
        maintenanceError={maintenanceError}
        trends={trends}
        trendErrors={trendErrors}
        trendsLoading={trendsLoading}
        configuredTrendMetrics={configuredTrendMetrics}
      />
    </article>
  );
}
