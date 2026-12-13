import { Settings2 } from "lucide-react";

import type { FieldDevice } from "@/lib/api";
import { cn } from "@/lib/utils";
import { NetworkDiscoveryPanel } from "./NetworkDiscoveryPanel";

/**
 * RCG-09 Fase 2: o cadastro oferece só duas formas de conexão. Gateway Ethernet (rtu_over_tcp)
 * e Serial local (modbus_rtu_serial) saíram do formulário; o backend continua aceitando os
 * cadastros existentes nesses transportes.
 */
export type RegistrationTransport = "reverse_tcp" | "modbus_tcp_direct";

export const connectionOptions: Array<{
  id: RegistrationTransport;
  title: string;
  description: string;
}> = [
  {
    id: "reverse_tcp",
    title: "POR PORTA",
    description: "O modem 4G liga para o servidor em uma porta TCP.",
  },
  {
    id: "modbus_tcp_direct",
    title: "POR IP",
    description: "O servidor acessa a controladora pelo IP (MikroTik / VPN).",
  },
];

/** Opções que o Controller Pack homologa. Sem lista (modelo sem pack), as duas. */
export function allowedConnectionOptions(allowedTransports: string[] | undefined) {
  if (!allowedTransports?.length) return connectionOptions;
  return connectionOptions.filter((option) => allowedTransports.includes(option.id));
}

type Props = {
  transport: RegistrationTransport;
  setTransport: (value: RegistrationTransport) => void;
  allowedTransports?: string[] | undefined;
  approvedModems: FieldDevice[];
  selectedModemId: string;
  setSelectedModemId: (value: string) => void;
  host: string;
  setHost: (value: string) => void;
  tag: string;
  setTag: (value: string) => void;
  listenPort: string;
  setListenPort: (value: string) => void;
  modbusUnit: string;
  setModbusUnit: (value: string) => void;
  suggestedTag: string;
  advanced: boolean;
  setAdvanced: (value: boolean) => void;
  canScan: boolean;
  setError: (value: string | null) => void;
};

export function GeneratorConnectionFields(props: Props) {
  const byPort = props.transport === "reverse_tcp";
  const options = allowedConnectionOptions(props.allowedTransports);
  const effectivePort = Number(props.listenPort || (byPort ? 0 : 502));
  return (
    <div className="space-y-4">
      <div>
        <p className="text-sm font-semibold">Como este gerador se conecta?</p>
        <div className="mt-2 grid gap-2 sm:grid-cols-2">
          {options.map((option) => (
            <button
              key={option.id}
              type="button"
              onClick={() => {
                props.setTransport(option.id);
                props.setListenPort(option.id === "modbus_tcp_direct" ? "502" : "");
                props.setError(null);
              }}
              className={cn(
                "rounded-xl border p-3 text-left transition-colors",
                props.transport === option.id
                  ? "border-primary bg-primary/10"
                  : "border-border hover:bg-secondary/40",
              )}
            >
              <b className="text-sm">{option.title}</b>
              <p className="mt-1 text-xs text-muted-foreground">{option.description}</p>
            </button>
          ))}
        </div>
        {!options.length && (
          <p className="mt-2 text-xs text-alert">
            Esta controladora não tem conexão por porta nem por IP homologada no Controller Pack.
          </p>
        )}
      </div>

      <div className="rounded-xl border border-border bg-background/35 p-3">
        <label className="block text-sm font-semibold">
          {byPort ? "Modem aprovado" : "Modem / VPN (opcional)"}
          <select
            value={props.selectedModemId}
            onChange={(event) => {
              const modemId = event.target.value;
              props.setSelectedModemId(modemId);
              const modem = props.approvedModems.find((item) => item.id === modemId);
              const port = Number(modem?.metadata?.["admissionPort"] || 0);
              if (byPort) props.setListenPort(port > 0 ? String(port) : "");
              props.setError(null);
            }}
            className="mt-2 h-11 w-full rounded-lg border border-input bg-background px-3 text-sm"
            required={byPort}
          >
            <option value="">
              {byPort ? "Selecione um modem aprovado" : "Sem modem (rota MikroTik / VPN)"}
            </option>
            {props.approvedModems.map((modem) => {
              const port = Number(modem.metadata?.["admissionPort"] || 0);
              const route = String(modem.host || modem.metadata?.["configuredIp"] || "").trim();
              const detail = byPort && port > 0 ? `TCP ${port}` : route || "VPN / rota cadastrada";
              return (
                <option key={modem.id} value={modem.id}>
                  {modem.name} · {detail}
                </option>
              );
            })}
          </select>
        </label>
        {byPort && !props.approvedModems.length && (
          <p className="mt-2 text-xs text-alert">
            Nenhum modem aprovado está disponível. Vá em Comunicação → Modems e aprove primeiro a
            conexão recebida.
          </p>
        )}
        {byPort && !!props.selectedModemId && (
          <p className="mt-2 text-xs text-muted-foreground">
            A porta TCP vem do modem aprovado. Informe abaixo o endereço Modbus da controladora.
          </p>
        )}
      </div>

      {!byPort && (
        <>
          <label className="block text-sm font-semibold">
            IP da controladora
            <input
              value={props.host}
              onChange={(event) => props.setHost(event.target.value)}
              placeholder="Ex.: 10.8.0.20 (rota MikroTik / VPN)"
              className="mt-2 h-11 w-full rounded-lg border border-input bg-background px-3 text-sm"
              required
            />
          </label>
          {props.canScan && (
            <NetworkDiscoveryPanel
              port={effectivePort || 502}
              onSelect={props.setHost}
              onError={props.setError}
            />
          )}
        </>
      )}

      {/* RCG-09: o endereço Modbus fica visível. Escondido nas opções avançadas, o padrão 1
          levava a cadastro com endereço errado quando a controladora estava em outro. */}
      <Field
        label="Endereço Modbus (Unit ID)"
        value={props.modbusUnit}
        numeric
        onChange={props.setModbusUnit}
      />

      <div className="rounded-xl border border-online/30 bg-online/8 p-3 text-sm">
        <b>Configuração automática</b>
        <p className="mt-1 text-xs text-muted-foreground">
          {byPort
            ? "A porta vem do modem aprovado. Cada controladora na mesma porta é diferenciada pelo endereço Modbus."
            : "O servidor acessa a controladora pelo IP informado, na porta 502 (altere nas opções avançadas se a instalação usar outra)."}
        </p>
      </div>

      <button
        type="button"
        onClick={() => props.setAdvanced(!props.advanced)}
        className="inline-flex items-center gap-2 text-xs font-semibold text-muted-foreground hover:text-foreground"
      >
        <Settings2 className="size-4" />
        {props.advanced ? "Ocultar opções avançadas" : "Opções avançadas"}
      </button>

      {props.advanced && (
        <div className="grid gap-3 rounded-xl border border-border bg-background/35 p-3 sm:grid-cols-2">
          <Field
            label="Identificação"
            value={props.tag}
            placeholder={props.suggestedTag}
            onChange={(value) => props.setTag(value.toUpperCase())}
          />
          {!byPort && (
            <Field
              label="Porta TCP"
              value={props.listenPort}
              placeholder="502"
              numeric
              onChange={props.setListenPort}
            />
          )}
        </div>
      )}
    </div>
  );
}

function Field({
  label,
  value,
  placeholder,
  numeric,
  onChange,
}: {
  label: string;
  value: string;
  placeholder?: string;
  numeric?: boolean;
  onChange: (value: string) => void;
}) {
  return (
    <label className="block text-xs font-semibold">
      {label}
      <input
        inputMode={numeric ? "numeric" : undefined}
        value={value}
        onChange={(event) =>
          onChange(numeric ? event.target.value.replace(/\D/g, "") : event.target.value)
        }
        placeholder={placeholder}
        className="mt-1.5 h-10 w-full rounded-md border border-input bg-background px-3 text-sm"
      />
    </label>
  );
}
