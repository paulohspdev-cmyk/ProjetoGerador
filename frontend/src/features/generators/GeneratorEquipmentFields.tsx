import { cn } from "@/lib/utils";

export type CatalogController = {
  catalogId?: string;
  manufacturer: string;
  family?: string;
  model: string;
  application?: string;
  provisionable?: boolean;
  registerable?: boolean;
  onboardingMode?: "production" | "lab_read_only" | "inventory";
  packLifecycle?: string | null;
  /** RCG-09 CR-03: transportes que o Controller Pack homologa (vem do catálogo). */
  transports?: string[] | undefined;
};

/** RCG-09 Fase 3: resposta explícita; "" = ainda não respondida (não há padrão). */
export type MainsAnswer = "" | "sim" | "nao";

export function powerTopologyFromMains(answer: MainsAnswer) {
  if (answer === "sim") return "mains_genset" as const;
  if (answer === "nao") return "genset_only" as const;
  return undefined;
}

export function GeneratorEquipmentFields({
  name,
  setName,
  site,
  setSite,
  sites,
  controller,
  setController,
  controllers,
  loading,
  mains,
  setMains,
}: {
  name: string;
  setName: (value: string) => void;
  site: string;
  setSite: (value: string) => void;
  sites: string[];
  controller: string;
  setController: (value: string) => void;
  controllers: CatalogController[];
  loading: boolean;
  mains: MainsAnswer;
  setMains: (value: MainsAnswer) => void;
}) {
  return (
    <div className="space-y-4">
      <label className="block text-sm font-semibold">
        Nome do gerador
        <input
          value={name}
          onChange={(event) => setName(event.target.value)}
          placeholder="Ex.: Gerador principal"
          className="mt-2 h-11 w-full rounded-lg border border-input bg-background px-3 text-sm"
          maxLength={160}
        />
      </label>

      <label className="block text-sm font-semibold">
        Unidade
        <input
          list="rc-generator-sites"
          value={site}
          onChange={(event) => setSite(event.target.value)}
          className="mt-2 h-11 w-full rounded-lg border border-input bg-background px-3 text-sm"
          required
        />
        <datalist id="rc-generator-sites">
          {sites.map((siteName) => (
            <option key={siteName} value={siteName} />
          ))}
        </datalist>
      </label>

      <label className="block text-sm font-semibold">
        Controladora
        <select
          value={controller}
          onChange={(event) => setController(event.target.value)}
          disabled={loading || !controllers.length}
          className="mt-2 h-11 w-full rounded-lg border border-input bg-background px-3 text-sm"
        >
          <option value="">{loading ? "Carregando…" : "Selecione"}</option>
          {controllers.map((item) => (
            <option key={item.catalogId || item.model} value={item.model}>
              {item.manufacturer} · {item.model}
              {item.onboardingMode === "lab_read_only"
                ? " · LAB (somente leitura)"
                : item.provisionable
                  ? " · PRODUÇÃO"
                  : " · CADASTRO LIBERADO"}
            </option>
          ))}
        </select>
      </label>
      <fieldset className="block">
        <legend className="text-sm font-semibold">Possui rede elétrica da concessionária?</legend>
        <p className="mt-1 text-xs text-muted-foreground">
          Define o card: com rede, mostra concessionária e transferência; sem rede, só o gerador.
        </p>
        <div className="mt-2 grid grid-cols-2 gap-2">
          {(
            [
              ["sim", "SIM", "Gerador com rede da concessionária"],
              ["nao", "NÃO", "Só gerador (sem rede)"],
            ] as const
          ).map(([value, title, detail]) => (
            <button
              key={value}
              type="button"
              aria-pressed={mains === value}
              onClick={() => setMains(value)}
              className={cn(
                "rounded-xl border p-3 text-left transition-colors",
                mains === value
                  ? "border-primary bg-primary/10"
                  : "border-border hover:bg-secondary/40",
              )}
            >
              <b className="text-sm">{title}</b>
              <p className="mt-1 text-xs text-muted-foreground">{detail}</p>
            </button>
          ))}
        </div>
      </fieldset>
    </div>
  );
}
