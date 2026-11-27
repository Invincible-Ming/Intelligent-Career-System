import { reactive } from "vue";
import { api, checked } from "../lib/api";
import type { User, Row } from "../lib/types";
function savedTheme() {
  try {
    return window.localStorage?.getItem("jmzs.theme") || "system";
  } catch {
    return "system";
  }
}
export type NoticeKind = "info" | "error";
export const session = reactive({
  user: null as User | null,
  ready: false,
  options: {} as Row,
  wallet: {} as Row,
  theme: savedTheme(),
  notices: [] as { id: number; text: string; kind: NoticeKind }[],
});
let boot: Promise<void> | undefined;
export function notify(error: unknown, kind?: NoticeKind) {
  const isErr = error instanceof Error;
  const text = isErr ? error.message : String(error);
  const resolvedKind: NoticeKind = kind || (isErr ? "error" : "info");
  if (session.notices.some((n) => n.text === text)) return;
  const id = Date.now() + Math.random();
  session.notices.push({ id, text, kind: resolvedKind });
  if (session.notices.length > 4) session.notices.shift();
  setTimeout(() => {
    session.notices = session.notices.filter((n) => n.id !== id);
  }, 6000);
}
export async function refreshUser() {
  [session.user, session.wallet] = await Promise.all([
    api("/auth/me"),
    api("/credits/me"),
  ]);
}
export function bootstrap(force = false) {
  // A new login (especially after a session expiry) must re-read auth options;
  // the cached promise would otherwise freeze the previous session's config.
  if (force) boot = undefined;
  return (boot ??= (async () => {
    try {
      session.options = await api("/auth/options");
      await refreshUser();
    } catch (e) {
      if ((e as any).status !== 401) notify(e);
    } finally {
      session.ready = true;
    }
  })());
}
export async function login(username: string, password: string) {
  await checked(
    await fetch("/api/auth/browser-login", {
      method: "POST",
      credentials: "same-origin",
      body: new URLSearchParams({
        username,
        password,
        return_to: location.origin + "/",
      }),
    }),
  );
  await bootstrap(true);
}
export async function logout() {
  await checked(
    await fetch("/api/auth/browser-logout", {
      method: "POST",
      credentials: "same-origin",
      body: new URLSearchParams({ return_to: location.origin + "/" }),
    }),
  );
  session.user = null;
  session.wallet = {};
}
export function setTheme(theme: string) {
  session.theme = theme;
  try {
    window.localStorage?.setItem("jmzs.theme", theme);
  } catch {
    /* Private browsing may disable storage; keep the in-memory preference. */
  }
  applyTheme();
}
export function applyTheme() {
  document.documentElement.dataset.theme =
    session.theme === "system"
      ? matchMedia("(prefers-color-scheme: dark)").matches
        ? "dark"
        : "light"
      : session.theme;
}
applyTheme();
matchMedia("(prefers-color-scheme: dark)").addEventListener(
  "change",
  applyTheme,
);