/**
 * FAB-0126 (13): todo horário do painel é exibido no fuso da operação (America/Sao_Paulo),
 * independente do fuso do navegador ou do servidor que renderiza (SSR roda em UTC).
 *
 * As ~40 telas usam Date#toLocaleString/DateString/TimeString. Em vez de mudar cada uma,
 * este módulo (carregado por lib/utils, importado por todo o app) define o fuso padrão dessas
 * três funções. Uma chamada que já passe timeZone explícito continua respeitada.
 */
export const DISPLAY_TIME_ZONE = "America/Sao_Paulo";

type LocaleMethod = "toLocaleString" | "toLocaleDateString" | "toLocaleTimeString";
const METHODS: LocaleMethod[] = ["toLocaleString", "toLocaleDateString", "toLocaleTimeString"];
const INSTALLED = Symbol.for("rc.displayTimeZone");

type PatchableDate = Record<LocaleMethod, (...args: unknown[]) => string> & {
  [INSTALLED]?: boolean;
};

export function installDisplayTimeZone(proto: object = Date.prototype): void {
  const target = proto as PatchableDate;
  if (target[INSTALLED]) return;
  for (const method of METHODS) {
    const original = target[method];
    target[method] = function (this: Date, locales?: unknown, options?: unknown) {
      const opts =
        options && typeof options === "object" ? (options as Intl.DateTimeFormatOptions) : {};
      return original.call(this, locales ?? "pt-BR", { timeZone: DISPLAY_TIME_ZONE, ...opts });
    };
  }
  target[INSTALLED] = true;
}

/** "dd/mm hh:mm" no fuso da operação (exportações, rótulos curtos). */
export function formatDisplayShort(value: Date | number): string {
  const date = typeof value === "number" ? new Date(value) : value;
  return date.toLocaleString("pt-BR", {
    timeZone: DISPLAY_TIME_ZONE,
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

installDisplayTimeZone();
