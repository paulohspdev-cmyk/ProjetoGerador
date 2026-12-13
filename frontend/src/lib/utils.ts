import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

// FAB-0126 (13): fuso de exibição America/Sao_Paulo em todo o painel (efeito ao carregar).
import "./display-timezone";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}
