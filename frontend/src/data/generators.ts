// RCG-09 CR-05: "aguardando" = vínculo novo sem a 1ª amostra (nem perda, nem alarme).
export type GenStatus = "online" | "alerta" | "offline" | "nao_configurado" | "aguardando";
export type GeneratorTransport =
  "reverse_tcp" | "modbus_tcp_direct" | "rtu_over_tcp" | "modbus_rtu_serial";

export type MetricLimit = {
  displayMin?: number;
  displayMax?: number;
  warningLow?: number;
  warningHigh?: number;
  criticalLow?: number;
  criticalHigh?: number;
};

export type MetricState = {
  configured: boolean;
  defined: boolean;
  value: number | null;
  unit?: string | null;
  lastKnown?: boolean;
};

export type GeneratorCapabilities = {
  telemetry?: boolean;
  start?: boolean;
  stop?: boolean;
  off?: boolean;
  auto?: boolean;
  manual?: boolean;
  test?: boolean;
  mcb_open?: boolean;
  mcb_close?: boolean;
  gcb_open?: boolean;
  gcb_close?: boolean;
  paralleling?: boolean;
};

export type Generator = {
  id: string;
  tag: string;
  name?: string;
  customer?: string;
  controller: string;
  controllerType?: string;
  powerTopology?: "mains_genset" | "genset_only" | "unknown";
  powerTopologySource?:
    "configured" | "asset_metadata" | "asset_graph" | "catalog" | "binding" | "unknown";
  site: string;
  enabled?: boolean;
  status: GenStatus;
  mode: "AUTO" | "MANUAL" | "STOP" | "TESTE" | "OFF";
  ip: string;
  transport?: GeneratorTransport;
  listenPort?: number | null;
  modbusUnit?: number | null;
  battery: number | null;
  frequency: number | null;
  mainsFrequency?: number | null;
  nominalPower?: number | null;
  nominalPowerConfigured?: number | null;
  nominalPowerSource?: "telemetry" | "cadastral" | null;
  fuelCapacityLiters?: number | null;
  fuelCapacityConfigured?: number | null;
  fuelCapacitySource?: "telemetry" | "cadastral" | null;
  rpm: number | null;
  load: number | null;
  oilPressure: number | null;
  coolantTemp: number | null;
  fuelLevel: number | null;
  alternatorVoltage: number | null;
  maintenance: number | null;
  runHours: number | null;
  latency: number | null;
  alarms: number | null;
  mcb: boolean;
  gcb: boolean;
  mains: { l1: number | null; l2: number | null; l3: number | null; l12: number | null };
  gen: { l1: number | null; l2: number | null; l3: number | null; l12: number | null };
  metrics?: Record<string, number>;
  /** Valores realmente definidos na leitura atual. */
  availableMetrics?: string[];
  definedMetrics?: string[];
  /** Canais provisionados/configurados, mesmo quando a amostra atual está N/D. */
  configuredMetrics?: string[];
  metricStates?: Record<string, MetricState>;
  metricUnits?: Record<string, string>;
  metricLimits?: Record<string, MetricLimit>;
  capabilities?: GeneratorCapabilities;
  telemetrySource?: "rapid_scada" | "none" | string;
  telemetryStale?: boolean;
  staleMetrics?: string[];
  lastTelemetryAt?: number | null;
  dataAgeSeconds?: number | null;
  rapidDeviceNum?: number | null;
  lastError?: string;
  /** FAB-0123: controladora respondendo com telemetria atual, mesmo com alarme ativo. */
  communicating?: boolean;
  communication?: "online" | "degraded" | "offline" | "nao_configurado" | "aguardando";
  /** FAB-0123: alarme DSE decodificado pelo backend (só leitura, FC03). */
  alarmState?: GeneratorAlarmState | null;
};

export type GeneratorAlarmFlag = {
  code: string;
  kind: "control_unit_failure" | "shutdown" | "electrical_trip" | "warning" | string;
  severity: "fault" | "alarm" | "warning" | string;
  text: string;
};

export type GeneratorNamedAlarm = {
  name: string;
  condition: string;
  conditionCode: number;
  severity: "fault" | "alarm" | "warning" | string;
  text: string;
  registerOffset: number;
};

export type GeneratorAlarmState = {
  active: boolean;
  source: "dse_status_flags" | "dse_page154" | string;
  flags: GeneratorAlarmFlag[];
  /** null = page 154 não lida neste perfil; [] = lida, sem alarme nomeado ativo. */
  named: GeneratorNamedAlarm[] | null;
  text: string;
  acknowledgeLocally: boolean;
};

// Estes arrays servem apenas como opções de formulário. Dados operacionais nunca são
// criados a partir deles; a fonte de geradores é exclusivamente a API.
export const GEN_SITES: string[] = [];
export const CONTROLLER_MODELS = ["ComAp InteliGen 200"];

let liveGenerators: Generator[] = [];

export function getGenerators() {
  return liveGenerators;
}

export function syncLiveGenerators(list: Generator[]) {
  liveGenerators = list;
}

export function nextGeneratorTag(list: Generator[]) {
  const nums = list.map((g) => Number(g.tag.replace(/\D/g, "")) || 0);
  const n = Math.max(0, ...nums) + 1;
  return { n, tag: `GEN${String(n).padStart(3, "0")}` };
}

export function getGenerator(id: string) {
  return liveGenerators.find((g) => g.id === id || g.tag.toLowerCase() === id.toLowerCase());
}

export function displayGenName(tag: string) {
  const n = tag.replace(/\D/g, "");
  return n ? `Gerador ${String(Number(n)).padStart(2, "0")}` : tag;
}

export const statusLabel: Record<GenStatus, string> = {
  online: "ONLINE",
  alerta: "ALERTA",
  offline: "OFFLINE",
  nao_configurado: "NÃO CONFIGURADO",
  aguardando: "AGUARDANDO",
};

export type GeneratorDisplayStatus = GenStatus | "stale";

type DisplayInput = {
  status: GenStatus;
  telemetryStale?: boolean | undefined;
  communicating?: boolean | null | undefined;
  communication?: Generator["communication"] | null | undefined;
};

/**
 * R95-01 (RCG-08): mesma regra de generatorState. Sinal negativo de comunicação (offline,
 * communicating=false, communication offline/degraded) prevalece sobre status online/alerta;
 * online/alerta só com communicating === true; sem essa prova (snapshot ausente) = "offline"
 * (sem comunicação), pois o vocabulário legado não tem N/D (generatorState distingue "nd").
 * Telemetria expirada continua "stale".
 */
export function generatorDisplayStatus(generator: DisplayInput): GeneratorDisplayStatus {
  if (generator.status === "nao_configurado" || generator.communication === "nao_configurado")
    return "nao_configurado";
  if (generator.telemetryStale) return "stale";
  if (isAwaitingFirstSample(generator)) return "aguardando";
  if (
    generator.status === "offline" ||
    generator.communicating === false ||
    generator.communication === "offline" ||
    generator.communication === "degraded" ||
    generator.communicating !== true
  )
    return "offline";
  return generator.status;
}

export function isGeneratorOnline(generator: DisplayInput) {
  return generatorDisplayStatus(generator) === "online";
}

export function isGeneratorAlert(generator: DisplayInput) {
  return generatorDisplayStatus(generator) === "alerta";
}

export function isGeneratorConnected(generator: DisplayInput) {
  const status = generatorDisplayStatus(generator);
  return status === "online" || status === "alerta";
}

export type EventItem = {
  gen: string;
  message: string;
  time: string;
  date: string;
  kind: "ok" | "info" | "battery" | "warn" | "error";
};

export const recentEvents: EventItem[] = [];

// ---------------------------------------------------------------------------------------------
// FAB-0126: vocabulário ÚNICO de estado do gerador e texto para o usuário.
// Toda tela (cards, lista, detalhe, KPIs, mapa, centro de operação) usa estas funções, para que
// a mesma situação tenha o mesmo nome e as contagens batam entre telas.

// Estado desconhecido nunca vira estado positivo (RCG-08, Q01 rev 94): sem prova, "Estado N/D".
export type GeneratorState =
  | "online"
  | "comunicando_alarme"
  | "sem_comunicacao"
  | "aguardando_comunicacao"
  | "nao_configurado"
  | "retirado"
  | "nd";

export const generatorStateLabel: Record<GeneratorState, string> = {
  online: "Online",
  comunicando_alarme: "Comunicando com alarme",
  sem_comunicacao: "Sem comunicação",
  aguardando_comunicacao: "Aguardando comunicação",
  nao_configurado: "Sem vínculo de telemetria",
  retirado: "Retirado",
  nd: "Estado N/D",
};

type StateInput = {
  status: GenStatus;
  enabled?: boolean | undefined;
  telemetryStale?: boolean | undefined;
  communicating?: boolean | null | undefined;
  communication?: Generator["communication"] | null | undefined;
};

/**
 * RCG-09 CR-05: vínculo novo esperando a 1ª amostra (backend: status/communication
 * "aguardando"). Qualquer sinal negativo (stale, status offline) prevalece.
 */
function isAwaitingFirstSample(generator: DisplayInput): boolean {
  return (
    !generator.telemetryStale &&
    generator.status !== "offline" &&
    generator.communication !== "offline" &&
    (generator.status === "aguardando" || generator.communication === "aguardando")
  );
}

/**
 * Estado único do gerador (RCG-08, Q01 rev 94/95). Qualquer sinal negativo de comunicação
 * (stale, status offline, communicating=false, communication offline/degraded) PREVALECE sobre
 * status online/alerta: conflito nunca resolve para o lado positivo. Positivo só com prova:
 * communicating === true, sem stale e sem sinal negativo. Sem prova = "nd".
 */
export function generatorState(generator: StateInput): GeneratorState {
  if (generator.enabled === false) return "retirado";
  if (generator.status === "nao_configurado" || generator.communication === "nao_configurado")
    return "nao_configurado";
  if (isAwaitingFirstSample(generator)) return "aguardando_comunicacao";
  if (
    generator.telemetryStale ||
    generator.status === "offline" ||
    generator.communicating === false ||
    generator.communication === "offline" ||
    generator.communication === "degraded"
  )
    return "sem_comunicacao";
  // Só o backend (FAB-0123) prova que a controladora responde. Campo ausente = não sabemos.
  if (generator.communicating !== true) return "nd";
  if (generator.status === "online") return "online";
  if (generator.status === "alerta") return "comunicando_alarme";
  return "nd";
}

/**
 * R94-F3 (RCG-08): comando industrial só com comunicação COMPROVADA. Mesma regra no card e no
 * detalhe. Não substitui os gates do backend/Controller Pack: só impede que a interface ofereça
 * comando quando a comunicação está ausente, expirada ou desconhecida. Perfil e cooldown ficam
 * com o componente.
 */
export function commandAvailability(generator: StateInput): { available: boolean; reason: string } {
  const state = generatorState(generator);
  if (state === "online" || state === "comunicando_alarme") return { available: true, reason: "" };
  const reason =
    state === "sem_comunicacao"
      ? "Indisponível: gerador sem comunicação"
      : state === "aguardando_comunicacao"
        ? "Indisponível: aguardando a primeira comunicação do gerador"
        : state === "nd"
          ? "Indisponível: comunicação com o gerador não comprovada"
          : state === "nao_configurado"
            ? "Indisponível: gerador sem vínculo de telemetria"
            : "Indisponível: gerador retirado";
  return { available: false, reason };
}

export type GeneratorStateCounts = Record<GeneratorState, number> & { total: number };

export function generatorStateCounts(list: StateInput[]): GeneratorStateCounts {
  const counts: GeneratorStateCounts = {
    total: list.length,
    online: 0,
    comunicando_alarme: 0,
    sem_comunicacao: 0,
    aguardando_comunicacao: 0,
    nao_configurado: 0,
    retirado: 0,
    nd: 0,
  };
  for (const generator of list) counts[generatorState(generator)] += 1;
  return counts;
}

const USER_MESSAGES: Array<[RegExp, (match: RegExpMatchArray) => string]> = [
  [
    /COMM_LOSS|Sessão do device Rapid não está Normal|Transporte desconectado/i,
    // Sem causa especulativa (modem, sinal): o código não comprova a causa.
    () => "Sem comunicação com o gerador",
  ],
  [
    /Amostra do motor de telemetria expirada \((\d+)s\)/i,
    (m) =>
      `Última leitura há ${Math.max(1, Math.round(Number(m[1]) / 60))} min — dados podem estar desatualizados`,
  ],
  [/Telemetria expirada/i, () => "Última leitura não é atual — dados podem estar desatualizados"],
  [
    /causa nativa ainda não homologada|Controlador reporta estado de alerta/i,
    () => "Controlador em alarme — verificar no local",
  ],
  [/Aguardando primeira amostra/i, () => "Aguardando a primeira leitura do gerador"],
  [/Aguardando verificação do coletor/i, () => "Verificando a comunicação com o gerador"],
  [
    /sem dados definidos para esta controladora/i,
    () => "Gerador conectado, mas sem dados de leitura",
  ],
  [/^derived\.communication$/i, () => "Comunicação"],
  [/^derived\.|^controller(\.|$)|^native(\.|$)/i, () => "Controlador"],
];

/** Converte mensagem técnica (código interno, nome de serviço) em texto para o operador.
 *  O texto técnico original deve ficar só na dica (title) ou na exportação. */
export function userMessage(technical: string | null | undefined): string {
  const text = String(technical ?? "").trim();
  if (!text) return "";
  for (const [pattern, render] of USER_MESSAGES) {
    const match = text.match(pattern);
    if (match) return render(match);
  }
  return text;
}

/** Motivo curto do estado, para mostrar junto do rótulo. */
export function generatorStateReason(
  generator: StateInput & {
    lastError?: string | undefined;
    dataAgeSeconds?: number | null | undefined;
    alarmState?: GeneratorAlarmState | null | undefined;
  },
): string {
  const state = generatorState(generator);
  if (state === "sem_comunicacao") {
    const age = generator.dataAgeSeconds;
    const since =
      age != null && Number.isFinite(age) && age > 0
        ? ` · última leitura há ${age < 3600 ? `${Math.max(1, Math.round(age / 60))} min` : `${Math.round(age / 3600)} h`}`
        : "";
    return `Sem comunicação${since}`;
  }
  if (state === "comunicando_alarme") {
    const alarm = generator.alarmState;
    if (alarm?.active) {
      const items = alarm.named?.length ? alarm.named : alarm.flags;
      const text = items.map((item) => item.text).join("; ");
      if (text) return text;
    }
    return userMessage(generator.lastError) || "Controlador em alarme — verificar no local";
  }
  if (state === "aguardando_comunicacao")
    return userMessage(generator.lastError) || "Aguardando a primeira leitura do gerador";
  if (state === "retirado") return "Desativado no cadastro";
  if (state === "nao_configurado") return "Sem vínculo de telemetria";
  if (state === "nd") return "Comunicação com a controladora não informada";
  return "";
}
