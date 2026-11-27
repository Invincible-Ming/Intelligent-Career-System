import { shallowRef } from "vue";

const hosts: HTMLElement[] = [];
export const activeModalNoticeHost = shallowRef<HTMLElement>();

export function attachModalNoticeHost(host: HTMLElement) {
  hosts.push(host);
  activeModalNoticeHost.value = host;
}

export function detachModalNoticeHost(host: HTMLElement) {
  const index = hosts.lastIndexOf(host);
  if (index !== -1) hosts.splice(index, 1);
  activeModalNoticeHost.value = hosts.at(-1);
}
