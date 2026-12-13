export type ElectricalReadings = {
  title: string;
  voltages: string;
  currents: string;
  frequency: string;
  power: string;
  powerFactor: string;
};

export function reading(value: number | null, unit: string, digits: number) {
  if (value == null || !Number.isFinite(value)) return "";
  const formatted = value.toLocaleString("pt-BR", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  return unit ? `${formatted} ${unit}` : formatted;
}

export function joinReadings(parts: string[]) {
  const text = parts.filter(Boolean).join(" · ");
  return text || "N/D";
}

const labeled = (label: string, value: number | null, unit: string) =>
  reading(value, unit, 0) && `${label} ${reading(value, unit, 0)}`;

/**
 * RCG-09 Fase 4 (Q01 rev 120): bloco "Rede" do detalhe. A topologia decide só a omissão
 * estrutural (genset_only = sem bloco, decidido por quem chama); com rede cadastrada ou topologia
 * desconhecida/legada o bloco existe sempre e, sem leitura fresca da rede, mostra N/D (nunca valor
 * antigo nem zero inventado).
 */
export function mainsElectricalReadings(
  fresh: boolean,
  v: {
    l1: number | null;
    l2: number | null;
    l3: number | null;
    i1: number | null;
    i2: number | null;
    i3: number | null;
    frequency: number | null;
    power: number | null;
    powerFactor: number | null;
  },
): ElectricalReadings {
  const value = (item: number | null) => (fresh ? item : null);
  return {
    title: "Rede",
    voltages: joinReadings([
      labeled("L1", value(v.l1), "V"),
      labeled("L2", value(v.l2), "V"),
      labeled("L3", value(v.l3), "V"),
    ]),
    currents: joinReadings([
      labeled("I1", value(v.i1), "A"),
      labeled("I2", value(v.i2), "A"),
      labeled("I3", value(v.i3), "A"),
    ]),
    frequency: reading(value(v.frequency), "Hz", 1) || "N/D",
    power: reading(value(v.power), "kW", 0) || "N/D",
    powerFactor: value(v.powerFactor) == null ? "" : reading(value(v.powerFactor), "", 2),
  };
}
