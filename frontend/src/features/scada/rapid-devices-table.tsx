import type { RapidDeviceState } from "@/lib/api";
import { ScadaTable, Tone } from "./kit";

function formatSession(at: number | null) {
  return at ? new Date(at * 1000).toLocaleString("pt-BR") : "—";
}

/** FAB-0126 (14): linhas/devices Rapid parados aparecem, em vez de "tudo OK". */
export function RapidDevicesTable({ devices }: { devices: RapidDeviceState[] | undefined }) {
  if (!devices) return null;
  const stopped = devices
    .filter((d) => d.status !== "running")
    .map((d) => ({ ...d, id: `${d.line ?? 0}-${d.device}` }));
  if (!stopped.length) {
    return (
      <p className="mb-2 text-[12px] text-online">
        Todas as {devices.length} linhas/devices Rapid vinculados estão lendo.
      </p>
    );
  }
  return (
    <div className="mb-3">
      <p className="mb-1 text-[12px] font-semibold text-offline">
        {stopped.length} de {devices.length} linha(s)/device(s) Rapid parado(s)
      </p>
      <ScadaTable
        rows={stopped}
        columns={[
          { label: "Linha", render: (r) => (r.line ? <b>{r.line}</b> : "—") },
          { label: "Device", render: (r) => r.device },
          { label: "Gerador", render: (r) => r.generator || "—" },
          {
            label: "Situação",
            render: (r) => (
              <Tone tone="warn">{r.status === "stopped" ? "Parado" : "Não comprovado"}</Tone>
            ),
          },
          { label: "Última leitura", render: (r) => formatSession(r.sessionAt) },
          { label: "Motivo", render: (r) => r.detail || "—" },
        ]}
      />
    </div>
  );
}
