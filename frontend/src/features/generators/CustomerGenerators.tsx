import { useState, useEffect } from "react";
import { useAuth } from "@/features/auth/AuthProvider";
import { httpRequest } from "@/lib/http-client";

type Rental = {
  tag: string;
  endDate: string;
  fuelUnit: string | null;
  communication: string | null;
  alarms: number | null;
  metrics: Record<string, number | null>;
};
const labels: Record<string, string> = {
  online: "Online",
  offline: "Offline",
  degraded: "Comunicação instável",
  nao_configurado: "Não configurado",
};
const readings = [
  ["fuel_level", "Combustível", ""],
  ["run_hours", "Horímetro", "h"],
  ["frequency", "Frequência", "Hz"],
  ["power_kw", "Potência", "kW"],
  ["rpm", "Rotação", "rpm"],
  ["voltage_l1", "Tensão L1", "V"],
  ["voltage_l2", "Tensão L2", "V"],
  ["voltage_l3", "Tensão L3", "V"],
  ["current_l1", "Corrente L1", "A"],
  ["current_l2", "Corrente L2", "A"],
  ["current_l3", "Corrente L3", "A"],
] as const;

export function CustomerGenerators() {
  const { logout, user } = useAuth();
  const [items, setItems] = useState<Rental[] | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let active = true;
    let timer: number;
    async function refresh() {
      try {
        const data = await httpRequest<Rental[]>(
          "/api/customer/generators",
          { cache: "no-store" },
          10000,
        );
        if (active) {
          setItems(data);
          setFailed(false);
        }
      } catch {
        if (active) {
          setItems(null);
          setFailed(true);
        }
      } finally {
        if (active) timer = window.setTimeout(refresh, 5000);
      }
    }
    void refresh();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, []);
  return (
    <main className="min-h-screen bg-background text-foreground">
      <div className="mx-auto max-w-6xl px-5 py-8">
        <header className="flex items-center justify-between border-b pb-5">
          <div>
            <p className="text-sm text-muted-foreground">RC Geradores · {user?.name}</p>
            <h1 className="text-2xl font-semibold">Meus geradores</h1>
          </div>
          <button className="rounded-lg border px-4 py-2" onClick={() => void logout()}>
            Sair
          </button>
        </header>
        <p className="my-5 text-sm text-muted-foreground" role="status">
          {failed
            ? "Falha na consulta. Tentando novamente…"
            : !items
              ? "Consultando locações…"
              : items.length === 0
                ? "Nenhum gerador com acesso vigente."
                : "Atualização automática · N/D indica leitura indisponível."}
        </p>
        <div className="grid gap-5 lg:grid-cols-2">
          {items?.map((item) => (
            <article key={item.tag} className="rounded-xl border bg-card p-5 shadow-sm">
              <div className="flex justify-between items-center">
                <h2 className="font-semibold text-xl">{item.tag}</h2>
                <span className="rounded-full border px-3 py-1 text-sm">
                  {labels[item.communication ?? ""] ?? "N/D"}
                </span>
              </div>
              <p className="text-sm text-muted-foreground">
                Acesso até {item.endDate.split("-").reverse().join("/")}
              </p>
              <dl className="mt-5 grid grid-cols-2 gap-4 sm:grid-cols-3">
                <div>
                  <dt className="text-sm text-muted-foreground">Alarmes ativos</dt>
                  <dd className="text-lg font-semibold">{item.alarms ?? "N/D"}</dd>
                </div>
                {readings.map(([key, label, unit]) => {
                  const value = item.metrics[key];
                  const displayUnit = key === "fuel_level" ? item.fuelUnit : unit;
                  return (
                    <div key={key}>
                      <dt className="text-sm text-muted-foreground">{label}</dt>
                      <dd className="text-lg font-semibold tabular-nums">
                        {value == null || !displayUnit
                          ? "N/D"
                          : value.toLocaleString("pt-BR") + " " + displayUnit}
                      </dd>
                    </div>
                  );
                })}
              </dl>
            </article>
          ))}
        </div>
      </div>
    </main>
  );
}
