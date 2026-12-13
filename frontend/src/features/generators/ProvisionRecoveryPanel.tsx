import { useEffect, useState } from "react";

import { useAuth } from "@/features/auth/AuthProvider";
import type { Generator } from "@/data/generators";
import { industrialApi, type GeneratorLifecycle } from "@/lib/industrial-api";
import { useGenerators } from "./GeneratorsProvider";

/**
 * RCG-09 CR-02: recuperação do provisionamento fora do modal de cadastro. Antes, se o modal
 * fechava, a provisão expirava ou um serviço estava fora, o gerador ficava salvo sem vínculo
 * no motor de telemetria e sem nenhuma ação no painel. Aqui o estado vem do backend
 * (/lifecycle) e a ação só aparece quando pode funcionar. O backend é idempotente: com uma
 * provisão já em andamento, devolve a mesma operação, sem duplicar.
 */
export function ProvisionRecoveryPanel({ generator }: { generator: Generator }) {
  const { can } = useAuth();
  const { refresh } = useGenerators();
  const [lifecycle, setLifecycle] = useState<GeneratorLifecycle | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const [message, setMessage] = useState<{ tone: "ok" | "err"; text: string } | null>(null);

  useEffect(() => {
    let active = true;
    industrialApi.lifecycle
      .get(generator.id)
      .then((row) => {
        if (active) setLifecycle(row);
      })
      .catch((error: unknown) => {
        if (active)
          setLoadError(error instanceof Error ? error.message : "Estado de provisão indisponível.");
      });
    return () => {
      active = false;
    };
  }, [generator.id]);

  if (loadError) {
    return <p className="text-xs text-muted-foreground">Provisão: N/D ({loadError})</p>;
  }
  if (!lifecycle) return null;
  if (lifecycle.provisioned) {
    return message?.tone === "ok" ? <p className="text-xs text-online">{message.text}</p> : null;
  }

  if (lifecycle.industrialStateConsistent === false) {
    return (
      <p className="rounded-lg border border-offline/40 bg-offline/10 p-3 text-xs text-offline">
        Estado industrial inconsistente: o cadastro tem número do motor de telemetria sem vínculo
        ativo. Não é possível provisionar até a reconciliação pelo administrador.
      </p>
    );
  }
  if (lifecycle.provisionRefusal) {
    return (
      <p className="rounded-lg border border-border bg-background/35 p-3 text-xs text-muted-foreground">
        Sem provisionamento automático: {lifecycle.provisionRefusal}.
      </p>
    );
  }
  if (generator.enabled === false || !can("create")) {
    return (
      <p className="text-xs text-muted-foreground">Ainda não configurado no motor de telemetria.</p>
    );
  }

  const provision = async () => {
    setRunning(true);
    setMessage(null);
    try {
      await industrialApi.lifecycle.provision(generator.id);
      setLifecycle(await industrialApi.lifecycle.get(generator.id));
      await refresh();
      setMessage({ tone: "ok", text: "Configurado. Aguardando a primeira comunicação." });
    } catch (error) {
      setMessage({
        tone: "err",
        text: `Provisionamento falhou${error instanceof Error ? `: ${error.message}` : "."} Corrija e tente novamente.`,
      });
    } finally {
      setRunning(false);
    }
  };

  return (
    <div className="space-y-2 rounded-lg border border-alert/40 bg-alert/10 p-3 text-xs">
      <p className="font-semibold text-foreground">
        Gerador cadastrado, mas ainda não configurado no motor de telemetria.
      </p>
      <button
        type="button"
        onClick={provision}
        disabled={running}
        className="h-9 rounded-md border border-alert/50 px-3 font-bold text-alert disabled:opacity-50"
      >
        {running ? "Provisionando…" : "Provisionar agora"}
      </button>
      {message && (
        <p className={message.tone === "ok" ? "text-online" : "text-offline"}>{message.text}</p>
      )}
    </div>
  );
}
