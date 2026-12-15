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
