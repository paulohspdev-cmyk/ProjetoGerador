import { Activity, AlertTriangle, Gauge, PowerOff, Server, XCircle } from "lucide-react";

import { generatorStateCounts, generatorStateLabel } from "@/data/generators";
import { useGenerators } from "./GeneratorsProvider";

export function KpiStrip() {
  const { generators } = useGenerators();
  // FAB-0126: uma fonte só para as contagens (as mesmas regras em todas as telas).
  const counts = generatorStateCounts(generators);
  const total = counts.total;
  // FAB-0145: quem comunica com alarme está online; o cartão de alarme detalha esse subconjunto.
  const online = counts.online + counts.comunicando_alarme;
  const pct = (n: number) =>
    `${total ? ((n / total) * 100).toFixed(1).replace(".", ",") : "0,0"}% do total`;
  const latencyRows = generators.filter((g) => g.latency != null && Number.isFinite(g.latency));
  const avgLatency = latencyRows.length
    ? Math.round(latencyRows.reduce((sum, g) => sum + Number(g.latency), 0) / latencyRows.length)
    : null;

  const cards = [
    {
      icon: Server,
      label: "Total de Geradores",
      value: total,
      sub: total ? "100% do parque" : "Parque vazio",
      tone: "text-foreground",
    },
    {
      icon: Activity,
      label: generatorStateLabel.online,
      value: online,
      sub: pct(online),
      tone: "text-online",
    },
    {
      icon: AlertTriangle,
      label: generatorStateLabel.comunicando_alarme,
      value: counts.comunicando_alarme,
      sub: "Incluídos em Online",
      tone: "text-alert",
    },
    {
      icon: XCircle,
      label: generatorStateLabel.sem_comunicacao,
      value: counts.sem_comunicacao,
      sub: pct(counts.sem_comunicacao),
      tone: "text-offline",
    },
    {
      icon: PowerOff,
      // R94-F2: desconhecido e sem vínculo não são contados como alarme nem como retirado;
      // ficam neste cartão neutro, discriminados, para a soma bater com o total.
      label: "Retirado / sem vínculo / N/D",
      value: counts.retirado + counts.nao_configurado + counts.nd,
      sub: `${counts.retirado} ${generatorStateLabel.retirado.toLowerCase()} · ${counts.nao_configurado} sem vínculo · ${counts.nd} N/D`,
      tone: "text-muted-foreground",
    },
    {
      icon: Gauge,
      label: "Latência média",
      value: avgLatency == null ? "N/D" : avgLatency,
      sub: latencyRows.length
        ? `${latencyRows.length} medição(ões) disponível(is)`
        : "Sem canal/medição de latência",
      tone: "text-foreground",
      unit: avgLatency == null ? "" : "ms",
    },
  ];

  return (
    <div className="grid min-w-0 grid-cols-1 gap-2 min-[420px]:grid-cols-2 md:grid-cols-3 xl:grid-cols-6 3xl:gap-3">
      {cards.map((c) => (
        <div
          key={c.label}
          className="flex min-w-0 items-center gap-2 rounded-lg border border-border bg-card p-2.5 sm:gap-3 sm:p-3"
        >
          <span className="grid size-8 shrink-0 place-items-center rounded-md bg-secondary sm:size-9">
            <c.icon className={`size-4 ${c.tone}`} />
          </span>
          <div className="min-w-0">
            <p className="truncate text-[11px] text-muted-foreground">{c.label}</p>
            <p className={`num break-words text-lg font-bold leading-tight sm:text-xl ${c.tone}`}>
              {c.value}
              {c.unit && <span className="ml-1 text-[11px] font-normal">{c.unit}</span>}
            </p>
            <p className="truncate text-[10px] text-muted-foreground">{c.sub}</p>
          </div>
        </div>
      ))}
    </div>
  );
}
