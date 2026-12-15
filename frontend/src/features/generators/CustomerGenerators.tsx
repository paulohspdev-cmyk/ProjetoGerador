import { useState, useEffect } from "react";
import { useAuth } from "@/features/auth/AuthProvider";
import { httpRequest } from "@/lib/http-client";

import type { Generator } from "@/data/generators";
import { RentalCard } from "./PowerFlowCard";

type Rental = {
  tag: string;
  endDate: string;
  alarms: number | null;
  card: Generator;
};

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
          if (data.some((item) => !item.card)) throw new Error("Telemetria indisponível");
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
      <div className="mx-auto max-w-[1400px] px-2 pb-5 pt-3 sm:px-5">
        <header className="mx-auto mb-3 flex max-w-5xl items-center justify-between gap-2 px-2">
          <div>
            <p className="text-xs text-muted-foreground">RC Geradores · {user?.name}</p>
            <h1 className="text-lg font-semibold">Meus geradores</h1>
          </div>
          <button className="rounded-lg border px-4 py-2 text-sm" onClick={() => void logout()}>
            Sair
          </button>
        </header>
        {(!items?.length || failed) && (
          <p className="py-6 text-center text-sm text-muted-foreground" role="status">
            {failed
              ? "Falha na consulta. Tentando novamente…"
              : !items
                ? "Consultando locações…"
                : "Nenhum gerador com acesso vigente."}
          </p>
        )}
        <div className="flex flex-wrap justify-center gap-4">
          {items?.map(({ card, tag, endDate, alarms }) => (
            <div
              key={tag}
              className="w-full max-w-[430px]"
              style={{ height: "clamp(740px, calc(100dvh - 96px), 900px)" }}
            >
              <div className="vref-card-frame">
                <RentalCard
                  gen={{ ...card, alarms }}
                  endDate={endDate.split("-").reverse().join("/")}
                />
              </div>
            </div>
          ))}
        </div>
      </div>
    </main>
  );
}
