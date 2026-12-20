type InstallChoice = { outcome: "accepted" | "dismissed" };
type InstallPromptEvent = Event & {
  prompt(): Promise<InstallChoice>;
  userChoice: Promise<InstallChoice>;
};

export function createPwaInstall(win: Window) {
  const displayMode = win.matchMedia("(display-mode: standalone)");
  const desktop = win.matchMedia("(min-width: 1024px)");
  const navigator = win.navigator as Navigator & { standalone?: boolean };
  const listeners = new Set<() => void>();
  let deferredPrompt: InstallPromptEvent | undefined;
  let installed = false;
  let prompting = false;

  const isStandalone = () => displayMode.matches || navigator.standalone === true;
  const getStatus = () => {
    if (installed || isStandalone()) return "installed";
    return deferredPrompt ? "prompt" : "guide";
  };
  const notify = () => listeners.forEach((listener) => listener());
  const onPrompt = (event: Event) => {
    if (!desktop.matches || getStatus() === "installed") return;
    event.preventDefault();
    deferredPrompt = event as InstallPromptEvent;
    notify();
  };
  const onInstalled = () => {
    installed = true;
    deferredPrompt = undefined;
    notify();
  };

  win.addEventListener("beforeinstallprompt", onPrompt);
  win.addEventListener("appinstalled", onInstalled);
  displayMode.addEventListener("change", notify);

  return {
    isStandalone,
    getStatus,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    async requestInstall() {
      if (prompting || getStatus() === "installed") return;
      const prompt = deferredPrompt;
      if (!prompt) return "guide";

      // Each event can prompt once. Invoke it within the original click gesture.
      deferredPrompt = undefined;
      prompting = true;
      try {
        await prompt.prompt();
        return (await prompt.userChoice).outcome;
      } catch {
        if (getStatus() === "guide") return "guide";
      } finally {
        prompting = false;
        notify();
      }
    },
    dispose() {
      win.removeEventListener("beforeinstallprompt", onPrompt);
      win.removeEventListener("appinstalled", onInstalled);
      displayMode.removeEventListener("change", notify);
      listeners.clear();
    },
  };
}
