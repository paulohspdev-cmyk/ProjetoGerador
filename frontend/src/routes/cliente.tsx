import { createFileRoute } from "@tanstack/react-router";
import { useState, type FormEvent } from "react";
import { ArrowRight, Eye, EyeOff, Hash, LockKeyhole } from "lucide-react";
import { useAuth } from "@/features/auth/AuthProvider";
import { httpRequest, HttpError } from "@/lib/http-client";

export const Route = createFileRoute("/cliente")({
  component: CustomerLogin,
  head: () => ({ meta: [{ title: "Portal do Cliente | RC Geradores" }] }),
});

function CustomerLogin() {
  const { refreshCurrentUser } = useAuth();
  const [busy, setBusy] = useState(false);
  const [show, setShow] = useState(false);
  const [error, setError] = useState("");
  const [otp, setOtp] = useState(false);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const fields = new FormData(event.currentTarget);
    setBusy(true);
    setError("");
    try {
      await httpRequest("/api/auth/login/customer", {
        method: "POST",
        body: JSON.stringify(Object.fromEntries(fields)),
      });
      await refreshCurrentUser();
    } catch (e) {
      const message =
        e instanceof HttpError ? e.message : "Não foi possível conectar. Tente novamente.";
      if (message.includes("2FA")) setOtp(true);
      setError(message);
    } finally {
      setBusy(false);
    }
  }
  const input =
    "h-13 w-full rounded-xl border border-slate-600 bg-slate-950/60 pl-11 pr-12 text-base text-white placeholder:text-slate-500 focus:border-orange-400 focus:outline-none focus:ring-2 focus:ring-orange-400/20";
  return (
    <main
      className="grid min-h-dvh place-items-center bg-[#080f1c] px-4 py-8 text-slate-100"
      style={{ backgroundImage: "radial-gradient(ellipse at top, #203049 0, transparent 72%)" }}
    >
      <section className="w-full max-w-[420px]">
        <header className="mb-7 flex items-center justify-center gap-3">
          <img alt="" src="/images/auth/rc-bolt.svg" className="h-12 w-9" />
          <span className="text-2xl font-black tracking-wide text-white">RC GERADORES</span>
        </header>
        <div className="rounded-3xl border border-slate-700 bg-[#0f1929] p-6 shadow-2xl sm:p-8">
          <h1 className="text-2xl font-bold tracking-tight">Portal do Cliente</h1>
          <p className="mt-2 text-sm leading-6 text-slate-300">
            Acompanhe seu gerador em tempo real.
          </p>
          <form className="mt-7 space-y-5" onSubmit={submit}>
            <label className="block text-sm font-semibold">
              Número do gerador
              <span className="relative mt-2 block">
                <Hash className="absolute left-4 top-4 size-5 text-slate-400" />
                <input
                  className={input + " uppercase"}
                  name="tag"
                  placeholder="G-043"
                  autoComplete="username"
                  autoCapitalize="characters"
                  spellCheck={false}
                  required
                  maxLength={254}
                />
              </span>
            </label>
            <div>
              <label htmlFor="password" className="text-sm font-semibold">
                Senha
              </label>
              <div className="relative mt-2">
                <LockKeyhole className="absolute left-4 top-4 size-5 text-slate-400" />
                <input
                  id="password"
                  className={input}
                  type={show ? "text" : "password"}
                  name="password"
                  autoComplete="current-password"
                  placeholder="Digite sua senha"
                  required
                  maxLength={256}
                />
                <button
                  type="button"
                  aria-label={show ? "Ocultar senha" : "Mostrar senha"}
                  onClick={() => setShow(!show)}
                  className="absolute right-0 top-0 grid size-13 place-items-center text-slate-300"
                >
                  {show ? <EyeOff size={20} /> : <Eye size={20} />}
                </button>
              </div>
            </div>
            {otp && (
              <label className="block text-sm">
                Código de verificação
                <input
                  className={input}
                  name="otp"
                  required
                  inputMode="numeric"
                  pattern="[0-9]{6}"
                  autoComplete="one-time-code"
                />
              </label>
            )}
            {error && (
              <p className="text-sm text-orange-200" role="alert">
                {error}
              </p>
            )}
            <button
              disabled={busy}
              type="submit"
              className="flex h-13 w-full items-center justify-center gap-3 rounded-xl bg-orange-400 font-bold text-slate-950 hover:bg-orange-300 disabled:opacity-60"
            >
              {busy ? "Entrando…" : "Entrar"}
              <ArrowRight size={19} />
            </button>
          </form>
        </div>
        <p className="mt-6 text-center text-sm text-slate-400">
          Precisa de ajuda? Fale com a RC Geradores.
        </p>
      </section>
    </main>
  );
}
