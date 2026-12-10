const API_BASE = (import.meta.env["VITE_RC_API_BASE_URL"] ?? "").replace(/\/$/, "");

export class HttpError extends Error {
  status: number;
  detail: string;

  constructor(status: number, message: string) {
    super(message);
    this.name = "HttpError";
    this.status = status;
    this.detail = message;
  }
}

function formatValidationDetail(detail: unknown): string | null {
  if (typeof detail === "string" && detail.trim()) return detail.trim();
  if (!Array.isArray(detail)) return null;
  const parts = detail
    .map((item) => {
      if (typeof item === "string" && item.trim()) return item.trim();
      if (!item || typeof item !== "object") return null;
      const entry = item as { loc?: unknown; msg?: unknown };
      const msg = typeof entry.msg === "string" ? entry.msg.trim() : "";
      if (!msg) return null;
      const loc = Array.isArray(entry.loc)
        ? entry.loc
            .filter((segment) => segment !== "body" && segment !== "query" && segment !== "path")
            .map((segment) => String(segment))
            .join(".")
        : "";
      return loc ? `${loc}: ${msg}` : msg;
    })
    .filter((part): part is string => Boolean(part));
  return parts.length ? parts.join("; ") : null;
}

async function errorMessage(response: Response) {
  let message = `HTTP ${response.status}`;
  try {
    const payload = (await response.json()) as { detail?: unknown };
    const formatted = formatValidationDetail(payload.detail);
    if (formatted) message = formatted;
  } catch {
    // Corpo não JSON: mantém status HTTP sem expor HTML/proxy body ao operador.
  }
  return message;
}

function notifyUnauthorized(path: string) {
  if (path.startsWith("/api/auth/login") || path.startsWith("/api/auth/password/reset")) return;
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent("rc:unauthorized"));
  }
}

async function withResponse<T>(
  path: string,
  init: RequestInit,
  timeoutMs: number,
  consume: (response: Response) => Promise<T>,
): Promise<T> {
  const controller = new AbortController();
  const externalSignal = init.signal;
  if (externalSignal?.aborted) throw new HttpError(499, "Requisição cancelada");
  let timedOut = false;
  const abortExternal = () => controller.abort();
  externalSignal?.addEventListener("abort", abortExternal, { once: true });
  const timer = globalThis.setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  try {
    const response = await fetch(`${API_BASE}${path}`, {
      ...init,
      signal: controller.signal,
      credentials: "include",
    });
    return await consume(response);
  } catch (error) {
    if (controller.signal.aborted) {
      if (timedOut) throw new HttpError(408, "Tempo limite da requisição excedido");
      throw new HttpError(499, "Requisição cancelada");
    }
    throw error;
  } finally {
    globalThis.clearTimeout(timer);
    externalSignal?.removeEventListener("abort", abortExternal);
  }
}

export async function httpRequest<T>(
  path: string,
  init: RequestInit = {},
  timeoutMs = 15_000,
): Promise<T> {
  return withResponse(
    path,
    {
      ...init,
      headers: { "Content-Type": "application/json", ...(init.headers ?? {}) },
    },
    timeoutMs,
    async (response) => {
      if (!response.ok) {
        const message = await errorMessage(response);
        if (response.status === 401) notifyUnauthorized(path);
        throw new HttpError(response.status, message);
      }
      if (response.status === 204) return undefined as T;
      return (await response.json()) as T;
    },
  );
}

export async function httpDownload(path: string, fallback: string, timeoutMs = 60_000) {
  const result = await withResponse(path, {}, timeoutMs, async (response) => {
    if (!response.ok) {
      const message = await errorMessage(response);
      if (response.status === 401) notifyUnauthorized(path);
      throw new HttpError(response.status, message);
    }
    const disposition = response.headers.get("content-disposition") ?? "";
    const matched = /filename="?([^";]+)"?/i.exec(disposition);
    return { filename: matched?.[1] ?? fallback, blob: await response.blob() };
  });
  const href = URL.createObjectURL(result.blob);
  const anchor = document.createElement("a");
  anchor.href = href;
  anchor.download = result.filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  globalThis.setTimeout(() => URL.revokeObjectURL(href), 10_000);
}
