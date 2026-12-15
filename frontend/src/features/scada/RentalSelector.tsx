import { useState } from "react";
import { useGenerators } from "@/features/generators/GeneratorsProvider";

export function RentalSelector({
  rentals,
  setRentals,
}: {
  rentals: Record<string, string>;
  setRentals: (next: Record<string, string>) => void;
}) {
  const { generators } = useGenerators();
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-semibold">
        Geradores autorizados ({Object.keys(rentals).length})
      </legend>
      <p className="text-xs text-muted-foreground">
        Marque cada gerador e informe o último dia de acesso, inclusive (horário de Brasília).
        Desmarque para retirar o acesso ao salvar.
      </p>
      <CustomerLink rentals={rentals} />
      <div className="max-h-64 overflow-y-auto rounded-lg border divide-y">
        {!generators.length && <p className="p-3 text-sm">Nenhum gerador disponível.</p>}
        {generators.map((g) => (
          <div key={g.id} className="flex flex-wrap items-center justify-between gap-2 p-3 text-sm">
            <label className="flex gap-2 items-center">
              <input
                type="checkbox"
                checked={Object.hasOwn(rentals, g.id)}
                onChange={(e) => {
                  const next = { ...rentals };
                  if (e.target.checked) next[g.id] = "";
                  else delete next[g.id];
                  setRentals(next);
                }}
              />
              {g.tag} · {g.site}
            </label>
            {Object.hasOwn(rentals, g.id) && (
              <input
                aria-label={"Último dia de acesso a " + g.tag}
                className="rounded border bg-background p-1"
                type="date"
                required
                value={rentals[g.id]}
                onChange={(e) => setRentals({ ...rentals, [g.id]: e.target.value })}
              />
            )}
          </div>
        ))}
      </div>
    </fieldset>
  );
}

export function CustomerLink({ rentals }: { rentals: Record<string, string> }) {
  const { generators } = useGenerators();
  const [fallback, setFallback] = useState("");
  const [copied, setCopied] = useState(false);
  const tags = generators.filter((g) => Object.hasOwn(rentals, g.id)).map((g) => g.tag);
  async function copy() {
    const url = new URL("/cliente", window.location.origin).href;
    try {
      await navigator.clipboard.writeText(url);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2500);
    } catch {
      setFallback(url);
    }
  }
  return (
    <span className="flex flex-wrap gap-2 items-center text-xs">
      <span>Usuário: {tags.join(", ") || "selecione um gerador"}</span>
      <button
        type="button"
        className="rounded border px-3 py-2 font-semibold text-foreground"
        onClick={() => void copy()}
      >
        {copied ? "Link copiado" : "Copiar link do cliente"}
      </button>
      {fallback && (
        <input
          aria-label="Link do cliente"
          readOnly
          value={fallback}
          onFocus={(e) => e.target.select()}
          className="w-full rounded border bg-background p-2"
        />
      )}
    </span>
  );
}
