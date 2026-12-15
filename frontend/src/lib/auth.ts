export type UserRole = "administrador" | "operador" | "cadastro" | "visualizacao" | "cliente";

export type Permission = "view" | "operate" | "create" | "edit" | "remove" | "manageUsers";

export type AppUser = {
  id: string;
  name: string;
  email: string;
  role: UserRole;
  rentals?: Record<string, string>;
  active: boolean;
  lastAccess: string | null;
  twoFactorEnabled: boolean;
};

export const ROLE_LABEL: Record<UserRole, string> = {
  administrador: "Gestor do sistema",
  operador: "Operador",
  cadastro: "Cadastro",
  visualizacao: "Visualização",
  cliente: "Cliente",
};

export const ROLE_META: Array<{ id: UserRole; name: string; perms: string }> = [
  {
    id: "administrador",
    name: "Gestor do sistema",
    perms:
      "Acesso administrativo completo. Ações privilegiadas exigem 2FA; comandos industriais continuam limitados às capacidades homologadas da controladora.",
  },
  {
    id: "operador",
    name: "Operador",
    perms:
      "Visualização, reconhecimento operacional e comandos industriais homologados. Não gerencia usuários, cadastros, comunicação ou infraestrutura. Ações de comando exigem 2FA.",
  },
  {
    id: "cadastro",
    name: "Cadastro",
    perms:
      "Visualizar e cadastrar/editar equipamentos. Sem comandos industriais e sem gestão de usuários.",
  },
  {
    id: "cliente",
    name: "Cliente",
    perms:
      "Somente leitura dos geradores selecionados até o fim de cada locação. Sem seleção, nenhum gerador fica visível.",
  },
  {
    id: "visualizacao",
    name: "Visualização",
    perms: "Somente leitura. Sem alterações e sem comandos industriais.",
  },
];

export const ROLE_PERMS: Record<UserRole, Record<Permission, boolean>> = {
  administrador: {
    view: true,
    operate: true,
    create: true,
    edit: true,
    remove: true,
    manageUsers: true,
  },
  operador: {
    view: true,
    operate: true,
    create: false,
    edit: false,
    remove: false,
    manageUsers: false,
  },
  cadastro: {
    view: true,
    operate: false,
    create: true,
    edit: true,
    remove: false,
    manageUsers: false,
  },
  cliente: {
    view: false,
    operate: false,
    create: false,
    edit: false,
    remove: false,
    manageUsers: false,
  },
  visualizacao: {
    view: true,
    operate: false,
    create: false,
    edit: false,
    remove: false,
    manageUsers: false,
  },
};

export function canRole(role: UserRole, perm: Permission) {
  return ROLE_PERMS[role]?.[perm] ?? false;
}
