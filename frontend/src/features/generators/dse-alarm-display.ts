import { generatorState, type Generator } from "@/data/generators";
import type { GeneratorAlarmRow } from "./vertical-card/VerticalTelemetrySections";

/**
 * FAB-0123: apresentação do alarme DSE. Comunicação e alarme são eixos separados:
 * um gerador "alerta" que ainda responde com telemetria atual está COMUNICANDO EM ALARME,
 * não offline. O texto vem do backend (alarmState); sem ele (backend antigo), cai na
 * decodificação local do bitfield page 3/offset 6.
 */

const LEGACY_FLAG_ROWS = [
  { mask: 0x2000, severity: "fault", text: "Falha da unidade de controle (Control Unit Failure)" },
  { mask: 0x1000, severity: "fault", text: "Parada por alarme (Shutdown)" },
  { mask: 0x0800, severity: "alarm", text: "Desarme elétrico (Electrical Trip)" },
  { mask: 0x0400, severity: "warning", text: "Aviso (Warning)" },
] as const;

const NOT_SPECIFIC = "alarme específico não disponível neste perfil (page 154 não lida)";
const ACK_LOCAL = "reconhecer no display da controladora";

export type AlarmGen = {
  id: Generator["id"];
  status: Generator["status"];
  enabled?: boolean | undefined;
  telemetryStale?: boolean | undefined;
  communicating?: boolean | undefined;
  communication?: Generator["communication"] | undefined;
  alarmState?: Generator["alarmState"] | undefined;
};

export function isCommunicatingWithAlarm(gen: AlarmGen): boolean {
  // R95-01: mesma regra única (sinal negativo de comunicação prevalece).
  return generatorState(gen) === "comunicando_alarme";
}

/**
 * FAB-0129: alarme DSE só vale como ATIVO com leitura atual. Telemetria expirada, comunicação
 * negada (offline/degraded/communicating=false), gerador retirado ou não configurado: o
 * alarmState e o bitfield são leitura antiga, e nenhuma linha de alarme ativo é produzida.
 * Campo de comunicação ausente (backend antigo) segue a decodificação local (estado "nd").
 */
function hasCurrentReading(gen: AlarmGen): boolean {
  // RCG-09 CR-05: "aguardando_comunicacao" (vínculo sem 1ª amostra) também não tem leitura atual;
  // comparado como string porque o estado entra em GeneratorState no PR de semântica (2/2).
  const state: string = generatorState(gen);
  return !["sem_comunicacao", "retirado", "nao_configurado", "aguardando_comunicacao"].includes(
    state,
  );
}

/** Rótulo curto do estado (pílula/cabeçalho do card). */
export function communicationStatusLabel(gen: AlarmGen, fallback: string): string {
  return isCommunicatingWithAlarm(gen) ? "COMUNICANDO COM ALARME" : fallback;
}

/** Resumo de uma linha do alarme ativo, ou "" quando não há alarme DSE explicado. */
export function dseAlarmSummary(gen: AlarmGen): string {
  if (!hasCurrentReading(gen)) return "";
  const state = gen.alarmState;
  if (!state?.active) return "";
  if (state.named?.length) return state.named.map((item) => item.text).join("; ");
  return state.flags.map((item) => item.text).join("; ");
}

/**
 * Linhas da tabela de alarmes do card. Prefere o alarme exato (page 154); senão a classe
 * do bitfield, deixando claro que o alarme específico não foi lido.
 */
export function dseAlarmRows(
  gen: AlarmGen,
  legacyFlagsRaw: number | null | undefined,
  vendor: string,
): GeneratorAlarmRow[] {
  if (!hasCurrentReading(gen)) return [];
  const state = gen.alarmState;
  if (state) {
    if (!state.active) return [];
    if (state.named?.length) {
      return state.named.map((item) => ({
        key: `${gen.id}-dse-p154-${item.registerOffset}-${item.name}`,
        severity: item.severity,
        message: `DSE: ${item.text} — ${ACK_LOCAL}`,
        code: `P154:${item.registerOffset}`,
      }));
    }
    const suffix = state.named === null ? NOT_SPECIFIC : "nenhum alarme nomeado ativo na page 154";
    return state.flags.map((item) => ({
      key: `${gen.id}-dse-${item.code}`,
      severity: item.severity,
      message: `DSE: ${item.text}; ${suffix} — ${ACK_LOCAL}`,
      code: item.code,
    }));
  }
  if (vendor !== "dse" || legacyFlagsRaw == null || !Number.isFinite(legacyFlagsRaw)) return [];
  const flags = Math.trunc(legacyFlagsRaw);
  return LEGACY_FLAG_ROWS.filter((row) => flags & row.mask).map((row) => {
    const code = `0x${row.mask.toString(16).toUpperCase().padStart(4, "0")}`;
    return {
      key: `${gen.id}-dse-${code}`,
      severity: row.severity,
      message: `DSE: ${row.text}; ${NOT_SPECIFIC}`,
      code,
    };
  });
}
