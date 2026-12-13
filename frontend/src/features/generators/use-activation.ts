import { useCallback, useState } from "react";

import type { OperationPhase } from "./activation-progress";

/**
 * RCG-09 Fase 6: fase da operação de provisão acompanhada depois de salvar. Repetir usa o
 * endpoint idempotente do backend (CR-02): com provisão em andamento, devolve a mesma operação;
 * nada é duplicado.
 */
export function useActivation(onSettled: () => Promise<unknown>) {
  const [operation, setOperation] = useState<OperationPhase>("idle");
  const [error, setError] = useState("");

  const run = useCallback(
    async (task: () => Promise<unknown>) => {
      setOperation("running");
      setError("");
      try {
        await task();
        setOperation("succeeded");
      } catch (cause: unknown) {
        setOperation("failed");
        setError(cause instanceof Error ? cause.message : "Configuração não concluída.");
      } finally {
        await onSettled();
      }
    },
    [onSettled],
  );

  const reset = useCallback(() => {
    setOperation("idle");
    setError("");
  }, []);

  return { operation, error, run, reset };
}
