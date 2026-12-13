import "./vertical-card/vertical-reference-card.css";
import { cn } from "@/lib/utils";
import { VerticalPowerFlow } from "./vertical-card/VerticalPowerFlow";
import type { MainsAnswer } from "./GeneratorEquipmentFields";

export type PreviewFamily = "dse" | "comap" | "generic";

/** Família visual pelo fabricante do Controller Pack/catálogo (mesma regra do card vertical). */
export function previewFamily(manufacturer: string | undefined, model: string): PreviewFamily {
  const text = `${manufacturer ?? ""} ${model}`.toLowerCase();
  if (text.includes("dse") || text.includes("deep sea")) return "dse";
  if (text.includes("comap") || text.includes("inteli")) return "comap";
  return "generic";
}

const ND = "N/D";
const NOOP = () => undefined;

/**
 * RCG-09 Fase 5: prévia do card no cadastro. Reaproveita o fluxo do card vertical com tudo
 * desconhecido (N/D, contatos "—", sem comando) e a topologia escolhida. Não há telemetria antes
 * do cadastro: nenhum valor, estado elétrico ou alarme é inventado.
 */
export function GeneratorCardPreview({
  name,
  tag,
  model,
  manufacturer,
  mains,
}: {
  name: string;
  tag: string;
  model: string;
  manufacturer: string | undefined;
  mains: MainsAnswer;
}) {
  const family = previewFamily(manufacturer, model);
  const hasMainsSource = mains !== "nao";
  const rows: Array<{ label: string; values: number; alignRight?: boolean }> = [
    ...(hasMainsSource ? [{ label: "Rede (V)", values: 3 }] : []),
    { label: "Gerador (V)", values: 3 },
    { label: "Frequência (Hz)", values: hasMainsSource ? 2 : 1, alignRight: true },
    { label: "Fator de potência", values: 3 },
    { label: "Corrente (A)", values: 3 },
  ];

  return (
    <article
      className={cn(
        "vref-card generator-card-preview",
        family === "dse" ? "is-dse" : "is-comap",
        hasMainsSource ? "has-mains-source" : "no-mains-source",
      )}
      aria-label="Prévia do card"
      data-preview-family={family}
      data-power-topology={mains === "nao" ? "genset_only" : "mains_genset"}
    >
      <header className="vref-header">
        <span className="vref-generator-badge">G</span>
        <div className="vref-header-title">
          <strong>{tag || ND}</strong>
          <small className="vref-header-name">{name || model || ND}</small>
        </div>
        <span title="Sem telemetria antes do cadastro">PRÉVIA · SEM TELEMETRIA</span>
      </header>
      <VerticalPowerFlow
        hasMainsSource={hasMainsSource}
        mainsPresent={false}
        mainsKnown={false}
        mainsFrequency={null}
        generatorFrequency={null}
        generatorPowerKw={null}
        mainsPowerKw={null}
        generatorKnown={false}
        generatorPresent={false}
        modeLabel={ND}
        mcb={false}
        mcbKnown={false}
        gcb={false}
        gcbKnown={false}
        canMcbOpen={false}
        canMcbClose={false}
        canGcbOpen={false}
        canGcbClose={false}
        busy={null}
        onCommand={NOOP}
      />
      <div className="vref-measurements">
        <div className="vref-table-heading">
          <h4>ELÉTRICA</h4>
        </div>
        <div className="vref-data-table">
          {rows.map((row) => (
            <div key={row.label} className="vref-data-row">
              <span>{row.label}</span>
              <div className={cn("vref-data-values", row.alignRight && "is-right")}>
                {Array.from({ length: row.values }, (_, index) => (
                  <b key={`${row.label}-${index}`}>{ND}</b>
                ))}
              </div>
            </div>
          ))}
        </div>
      </div>
    </article>
  );
}
