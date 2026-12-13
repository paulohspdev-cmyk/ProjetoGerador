import type { Generator } from "@/data/generators";
import type { IndustrialCommandAction } from "@/lib/api";
import { cn } from "@/lib/utils";
import { Hand } from "lucide-react";

function modeShort(mode: Generator["mode"]) {
  if (mode === "MANUAL") return "MAN";
  if (mode === "AUTO") return "AUT";
  if (mode === "TESTE") return "TEST";
  return "OFF";
}

export function headerMode(mode: Generator["mode"], known: boolean) {
  return known ? modeShort(mode) : "N/D";
}

function modeEnabled(gen: Generator, action: IndustrialCommandAction) {
  if (action === "off") return gen.capabilities?.off === true;
  if (action === "manual") return gen.capabilities?.manual === true;
  if (action === "auto") return gen.capabilities?.auto === true;
  if (action === "test") return gen.capabilities?.test === true;
  return false;
}

export function VerticalControls({
  gen,
  dse,
  modeKnown,
  canOperate,
  canStart,
  canStop,
  blockReason = "",
  busy,
  onCommand,
}: {
  gen: Generator;
  dse: boolean;
  modeKnown: boolean;
  canOperate: boolean;
  canStart: boolean;
  canStop: boolean;
  /** FAB-0126: motivo quando os comandos estão indisponíveis (ex.: gerador sem comunicação). */
  blockReason?: string;
  busy: IndustrialCommandAction | null;
  onCommand: (action: IndustrialCommandAction) => void;
}) {
  const activeMode = modeKnown ? modeShort(gen.mode) : "";

  const canManual = Boolean(canOperate && modeEnabled(gen, "manual"));
  const canAuto = Boolean(canOperate && modeEnabled(gen, "auto"));

  const startStopRow = (
    <div className={cn("vref-command-row", dse && "is-dse")}>
      <button
        type="button"
        className="vref-flow-html-btn start"
        disabled={!canStart || busy !== null}
        aria-label="START"
        title={canStart ? "Partir o gerador" : blockReason || "Partida indisponível agora"}
        onClick={() => canStart && onCommand("start")}
      >
        {busy === "start" ? "…" : "START"}
      </button>
      <button
        type="button"
        className="vref-flow-html-btn stop"
        disabled={!canStop || busy !== null}
        aria-label="STOP"
        title={canStop ? "Parar o gerador" : blockReason || "Parada indisponível agora"}
        onClick={() => canStop && onCommand("stop")}
      >
        {busy === "stop" ? "…" : "STOP"}
      </button>
      {blockReason ? (
        <p className="vref-command-blocked" role="note">
          {blockReason}
        </p>
      ) : null}
    </div>
  );

  if (dse) {
    return (
      <section className="vref-section vref-control" aria-label="Controle de modo DSE">
        <div className="vref-mode-row is-dse">
          <button
            type="button"
            className={cn("vref-dse-hand", activeMode === "MAN" && "is-active")}
            disabled={!canManual || busy !== null}
            aria-pressed={activeMode === "MAN"}
            aria-label="Manual"
            title={
              canManual
                ? "Comando Manual homologado para esta controladora"
                : blockReason || "Comando ainda não homologado para esta controladora"
            }
            onClick={() => canManual && onCommand("manual")}
          >
            {busy === "manual" ? "..." : <Hand aria-hidden="true" />}
          </button>
          <button
            type="button"
            className={cn("vref-dse-auto", activeMode === "AUT" && "is-active")}
            disabled={!canAuto || busy !== null}
            aria-pressed={activeMode === "AUT"}
            aria-label="Automático"
            title={
              canAuto
                ? "Comando Automático homologado para esta controladora"
                : blockReason || "Comando ainda não homologado para esta controladora"
            }
            onClick={() => canAuto && onCommand("auto")}
          >
            {busy === "auto" ? (
              "..."
            ) : (
              <>
                <span className="vref-auto-badge">A</span>
                <span>AUTO</span>
                <i aria-hidden="true" />
              </>
            )}
          </button>
        </div>
        {startStopRow}
      </section>
    );
  }

  const modeButton = (label: "OFF" | "MAN" | "AUT" | "TEST", action?: IndustrialCommandAction) => {
    const available = Boolean(action && canOperate && modeEnabled(gen, action));
    const active = activeMode === label;
    return (
      <button
        key={label}
        type="button"
        disabled={!available || busy !== null}
        aria-pressed={active}
        aria-label={label}
        className={cn(active && "is-active")}
        title={
          available
            ? `Comando ${label} homologado para esta controladora`
            : blockReason || "Comando ainda não homologado para esta controladora"
        }
        onClick={() => action && available && onCommand(action)}
      >
        {busy === action ? "..." : label}
      </button>
    );
  };

  return (
    <section className="vref-section vref-control" aria-label="Controle de modo">
      <div className="vref-mode-row">
        {modeButton("OFF", "off")}
        {modeButton("MAN", "manual")}
        {modeButton("AUT", "auto")}
        {modeButton("TEST", "test")}
      </div>
      {startStopRow}
    </section>
  );
}
