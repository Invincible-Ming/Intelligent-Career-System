export const chatSpeechRates: readonly number[] = [0.85, 1, 1.15, 1.3, 1.5];
const storageKey = "jmzs.chat-speech-rate";
let currentRate = 1;

export function getChatSpeechRate() {
  try {
    const stored = Number(window.localStorage.getItem(storageKey));
    if (chatSpeechRates.includes(stored)) currentRate = stored;
  } catch {
    // Keep the current preference when browser storage is unavailable.
  }
  return currentRate;
}

export function setChatSpeechRate(rate: number) {
  if (!chatSpeechRates.includes(rate)) return;
  currentRate = rate;
  try {
    window.localStorage.setItem(storageKey, String(rate));
  } catch {
    // The selected rate still applies for the lifetime of this page.
  }
}
