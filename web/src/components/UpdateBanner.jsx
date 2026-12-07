import React, { useCallback, useEffect, useRef, useState } from "react";
import { Download, Loader2, X } from "lucide-react";
import { IS_DESKTOP, call, confirmAction } from "../desktop.js";

export const CHECK_UPDATES_EVENT = "casecraft:check-updates";

/**
 * Desktop app only. Shortly after start-up asks the app whether a newer release is published on
 * GitHub (the app limits automatic checks to every few hours and honours "Check for updates
 * automatically"). When one is, a card offers Install and restart / Later / Skip this version.
 * Nothing downloads until Install is pressed; the app then downloads and verifies the installer,
 * backs up the settings, closes, and the installer starts the new version.
 * The File menu's "Check for updates" fires CHECK_UPDATES_EVENT for a forced check.
 */
export default function UpdateBanner({ dirty, onNotice, onError }) {
  const [status, setStatus] = useState(null);
  const [hidden, setHidden] = useState(false);
  const poll = useRef(null);

  const stopPolling = () => {
    clearInterval(poll.current);
    poll.current = null;
  };

  const check = useCallback(
    async (force) => {
      const r = await call("check_for_updates", force);
      if (!r.ok) return;
      setStatus(r);
      if (r.state === "available") setHidden(false);
      if (force) {
        if (r.state === "none") onNotice?.({ text: `CaseCraft Studio ${r.current} is the newest version` });
        if (r.state === "error") onError?.(`Update check: ${r.error}`);
      }
    },
    [onNotice, onError]
  );

  useEffect(() => {
    if (!IS_DESKTOP) return undefined;
    const t = setTimeout(() => check(false), 4000);
    const onEvent = () => check(true);
    window.addEventListener(CHECK_UPDATES_EVENT, onEvent);
    return () => {
      clearTimeout(t);
      window.removeEventListener(CHECK_UPDATES_EVENT, onEvent);
      stopPolling();
    };
  }, [check]);

  if (!IS_DESKTOP || !status || hidden) return null;
  const busy = status.state === "downloading" || status.state === "installing";
  if (!busy && status.state !== "available") return null;
  const info = status.info || {};

  const install = async () => {
    if (!status.can_install) {
      onError?.("Updates install only in the installed app. Download the new installer from the releases page.");
      return;
    }
    if (dirty && !(await confirmAction("You have unsaved changes. CaseCraft Studio will close to install the update.\n\nInstall now? Your design is autosaved and can be restored after the update.")))
      return;
    const r = await call("install_update");
    if (!r.ok) {
      onError?.(r.error);
      return;
    }
    setStatus(r);
    stopPolling();
    poll.current = setInterval(async () => {
      const s = await call("update_status");
      if (!s.ok) return;
      setStatus(s);
      if (s.state === "available" && s.error) {
        stopPolling();
        onError?.(s.error);
      }
    }, 700);
  };

  const skip = async () => {
    const r = await call("skip_update", info.version);
    if (r.ok) setStatus(r);
  };

  const pct = Math.round((status.progress || 0) * 100);
  return (
    <div
      role="status"
      className="fixed bottom-4 right-4 z-50 w-80 rounded-xl border border-cyan-500/40 bg-slate-900/95 p-3.5 text-xs text-slate-200 shadow-2xl backdrop-blur"
    >
      <div className="flex items-start gap-2">
        <Download className="mt-0.5 h-4 w-4 shrink-0 text-cyan-300" />
        <div className="min-w-0 flex-1">
          <div className="font-semibold text-white">CaseCraft Studio {info.version} is available</div>
          <div className="mt-0.5 text-[11px] text-slate-400">
            You have {status.current}. Your settings, devices and autosave are kept and backed up first.
          </div>
        </div>
        {!busy && (
          <button type="button" aria-label="Later" onClick={() => setHidden(true)} className="text-slate-500 hover:text-slate-200">
            <X className="h-3.5 w-3.5" />
          </button>
        )}
      </div>
      {busy ? (
        <div className="mt-3 space-y-1.5">
          <div className="h-1.5 overflow-hidden rounded bg-slate-800">
            <div className="h-full bg-cyan-400 transition-all" style={{ width: `${pct}%` }} />
          </div>
          <div className="flex items-center gap-1.5 text-[11px] text-slate-400">
            <Loader2 className="h-3 w-3 animate-spin" />
            {status.state === "installing" ? "Verified. Closing to install…" : `Downloading and verifying… ${pct}%`}
          </div>
        </div>
      ) : (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={install}
            className="rounded-lg bg-cyan-500 px-3 py-1.5 font-semibold text-slate-950 hover:bg-cyan-400"
          >
            Install and restart
          </button>
          <button type="button" onClick={() => setHidden(true)} className="rounded-lg px-2 py-1.5 text-slate-300 hover:bg-slate-800">
            Later
          </button>
          <button type="button" onClick={skip} className="rounded-lg px-2 py-1.5 text-slate-500 hover:bg-slate-800 hover:text-slate-300">
            Skip this version
          </button>
          {info.page && (
            <button
              type="button"
              onClick={() => call("open_url", info.page)}
              className="text-[11px] text-cyan-300 underline-offset-2 hover:underline"
            >
              What's new
            </button>
          )}
        </div>
      )}
      {status.error && <p className="mt-2 text-[11px] text-rose-300">{status.error}</p>}
    </div>
  );
}
