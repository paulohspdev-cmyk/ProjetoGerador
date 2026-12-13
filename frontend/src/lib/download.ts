import { formatDisplayShort } from "./display-timezone";

export function downloadText(filename: string, content: string, mime = "text/csv;charset=utf-8") {
  const blob = new Blob(["\uFEFF" + content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

export function nowStamp() {
  // FAB-0126 (13): fuso da operação, não o do navegador/servidor.
  return formatDisplayShort(new Date());
}
