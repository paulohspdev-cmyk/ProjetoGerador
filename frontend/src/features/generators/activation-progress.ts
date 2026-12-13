import { generatorState, type Generator } from "@/data/generators";

/**
 * RCG-09 Fase 6: acompanhamento da ativação depois de salvar o gerador. Estado e passos vêm só de
 * prova: operação de provisão do backend, binding Rapid com canais e telemetria real. Salvar o
 * cadastro nunca é sucesso de comunicação.
 */
export type ActivationState =
  | "cadastrado"
  | "provisionando"
  | "aguardando_comunicacao"
  | "online"
  | "comunicando_com_alarme"
  | "falha_configuracao"
  | "sem_comunicacao";

export const ACTIVATION_STATE_LABEL: Record<ActivationState, string> = {
  cadastrado: "Cadastrado",
  provisionando: "Provisionando",
  aguardando_comunicacao: "Aguardando comunicação",
  online: "Online",
  comunicando_com_alarme: "Comunicando com alarme",
  falha_configuracao: "Falha de configuração",
  sem_comunicacao: "Sem comunicação",
};

export const ACTIVATION_STEPS = [
  "Cadastro",
  "Validação do Controller Pack",
  "Configuração de comunicação",
  "Provisionamento Rapid SCADA",
  "Vínculo dos canais",
  "Primeira telemetria válida",
  "Confirmação de comunicação",
] as const;

export type StepStatus = "done" | "active" | "pending" | "failed";
export type OperationPhase = "idle" | "running" | "succeeded" | "failed";

export type ActivationInput = {
  saved: boolean;
  /** "" = o pack permite provisionar; texto = recusa; null = ainda não sabido. */
  packRefusal: string | null;
  operation: OperationPhase;
  /** true = backend confirma; false = inconsistente; undefined = não sabido (nunca Online). */
  industrialStateConsistent: boolean | undefined;
  /** Canais do binding Rapid; null = ainda não sabido. */
  channelsBound: number | null;
  telemetry: {
    status: Generator["status"];
    lastTelemetryAt?: number | null | undefined;
    telemetryStale?: boolean | undefined;
    communicating?: boolean | null | undefined;
    communication?: Generator["communication"] | null | undefined;
    alarmActive: boolean;
  } | null;
};

export type ActivationProgress = {
  state: ActivationState | null;
  steps: Array<{ label: (typeof ACTIVATION_STEPS)[number]; status: StepStatus }>;
};

export function activationProgress(input: ActivationInput): ActivationProgress {
  const statuses: StepStatus[] = ACTIVATION_STEPS.map(() => "pending");
  const result = (state: ActivationState | null): ActivationProgress => ({
    state,
    steps: ACTIVATION_STEPS.map((label, index) => ({
      label,
      status: statuses[index] ?? "pending",
    })),
  });
  if (!input.saved) {
    statuses[0] = "active";
    return result(null);
  }
  statuses[0] = "done";

  const refused = Boolean(input.packRefusal);
  if (refused) {
    statuses[1] = "failed";
    return result("cadastrado");
  }
  if (input.packRefusal === "" || input.operation !== "idle") {
    statuses[1] = "done";
    statuses[2] = "done";
  } else {
    statuses[1] = "active";
    return result("provisionando");
  }

  if (input.operation === "failed" || input.industrialStateConsistent === false) {
    statuses[3] = "failed";
    return result("falha_configuracao");
  }
  if (input.operation !== "succeeded") {
    statuses[3] = "active";
    return result("provisionando");
  }
  statuses[3] = "done";

  if (input.channelsBound === 0) {
    statuses[4] = "failed";
    return result("falha_configuracao");
  }
  if (input.channelsBound == null) {
    statuses[4] = "active";
    return result("provisionando");
  }
  statuses[4] = "done";

  const telemetry = input.telemetry;
  const firstSample = Boolean(telemetry?.lastTelemetryAt && telemetry.lastTelemetryAt > 0);
  if (!telemetry || !firstSample) {
    statuses[5] = "active";
    return result("aguardando_comunicacao");
  }
  statuses[5] = "done";

  // Q01 rev 124: mesma semântica da RCG-08 (generatorState): sinal negativo prevalece e o
  // positivo exige prova. Online só com status online, communicating=true, communication
  // "online", telemetryStale=false explícito e consistência industrial true explícita.
  // Qualquer campo ausente ou desconhecido = Aguardando comunicação, nunca Online.
  const state = generatorState(telemetry);
  if (state === "sem_comunicacao") {
    statuses[6] = "failed";
    return result("sem_comunicacao");
  }
  const proven =
    (state === "online" || state === "comunicando_alarme") &&
    telemetry.communication === "online" &&
    telemetry.telemetryStale === false &&
    input.industrialStateConsistent === true;
  if (!proven) {
    statuses[6] = "active";
    return result("aguardando_comunicacao");
  }
  statuses[6] = "done";
  return result(
    state === "comunicando_alarme" || telemetry.alarmActive ? "comunicando_com_alarme" : "online",
  );
}

/** Canais do binding devolvido por /lifecycle (null = binding ainda não lido). */
export function boundChannelCount(lifecycleLoaded: boolean, binding: unknown): number | null {
  if (!lifecycleLoaded) return null;
  if (!binding || typeof binding !== "object") return 0;
  const channels = (binding as { channels?: unknown }).channels;
  return channels && typeof channels === "object" ? Object.keys(channels).length : 0;
}
