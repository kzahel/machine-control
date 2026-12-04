import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import {
  Activity,
  ArrowUpRight,
  Check,
  ChevronDown,
  Command,
  Monitor,
  Settings2,
  ShieldCheck,
} from "lucide-react";
import "./style.css";
import { SurfaceAccess, SurfaceActivity, usableSurfacePolicy, type SurfacePolicy } from "./surface-access";
import {
  type Scope,
  defaultAccessChoices,
  readAccessChoices,
  validAccessChoices,
  writeAccessChoices,
} from "./access-choices";

type UpdateState = {
  phase: string;
  checking: boolean;
  installing: boolean;
  availableVersion: string | null;
  notes: string | null;
  reason: string | null;
  error: string | null;
  /** Access stopped for an operator-initiated update and its restoration. */
  accessResume?: {
    phase: "restoring" | "restored" | "failed";
    surfaces: string[];
    error?: string;
    /** Set when the resident restarted on its own rather than for an update. */
    reason?: "resident_restart";
  } | null;
};
type State = {
  accessPolicy?: SurfacePolicy;
  accessChoices?: { scopes: Scope[]; duration: number; browserProfileIds?: string[] };
  nativeApproval?: boolean;
  presentation?: {
    profile: "personal" | "minimal" | "appliance";
    temporaryOverride: boolean;
    setting: boolean;
    diagnostic: string | null;
  };
  controlPolicy?: {
    supported: boolean;
    mode: "when_idle" | "announce";
    noticeSeconds: number;
  };
  admission?: {
    active: number;
    waiting: number;
    requests: {
      intentId: string;
      state: string;
      reason: string;
      noticeRemainingSeconds: number | null;
      maximumDurationSeconds: number;
      caller?: string;
    }[];
  };
  updates?: UpdateState;
  platform?: string;
  supportedScopes?: Scope[];
  stopShortcut?: string;
  startOnLogin?: boolean;
  deployment: {
    policy: { preset: string; grantMode: string; protectedAdministration?: boolean };
    grant: null | {
      remainingSeconds: number | null;
      lifetime?: "timed" | "until_stopped";
      scopes: Scope[];
      requester: string;
      origin?: "person" | "request";
      reason: string;
    };
    pendingRequest: unknown;
    availability?: { paused: boolean; blockingReasons: string[] };
  };
  permissions: { accessibility: boolean; screenRecording: boolean };
  portal?: {
    state: string;
    error?: string;
    pointer: boolean;
    keyboard: boolean;
  };
  activityObserver?: { installed: boolean; healthy: boolean; setupState: string; setupError: string | null };
  nativeNotice?: { available: boolean; requiresNotificationActions: boolean };
  browser: { connected: boolean; available?: boolean; profileSelectionSupported?: boolean; approvedProfiles?: string[]; problems?: {reason: string}[];
    profiles?: { profileId: string; name: string; connected: boolean; enabled: boolean }[] };
  pending?: {
    id: string;
    reason: string;
    caller: string;
    scopes: Scope[];
    duration: number;
  };
  activity: {
    at: string;
    operation: string;
    accepted: boolean;
    errorCode: string | null;
  }[];
  logging?: {
    available: boolean;
    errorCode?: string;
    debugRemainingSeconds?: number;
    crashReportsSupported?: boolean;
    previousExitUnclean?: boolean;
  };
  version: string;
  socket: string;
  stopShortcutAvailable: boolean;
  manualUntilStoppedSupported?: boolean;
  pauseSupported?: boolean;
  updateInstallSupported?: boolean;
  browserWhileLocked?: {
    supported: boolean;
    enabled: boolean;
    active: boolean;
  };
  callerVerification?: {
    mode: "off" | "verified_only";
    supported: boolean;
    unsupportedReason?: string;
    storageInvalid?: boolean;
    approvedHosts: {
      teamId: string;
      identifier: string;
      name: string;
      publisher: string;
    }[];
  };
  uac?: {
    installed: boolean;
    helperStatus?: "ready" | "update_required" | "app_update_required" | "repair_needed" | "not_installed";
    enabled: boolean;
    setupState: string;
    setupError?: string | null;
  };
  lockedUse?: {
    permissionReady: boolean;
    helperApproval: string;
    credentialSource?: string;
    supported: boolean;
    enabled: boolean;
    phase: string;
    setupState: string;
    setupError: string | null;
    helperHealthy: boolean;
    helperNote?: string | null;
    unlockRulePeers?: string[];
    pausedUntilManualUnlock: boolean;
    controlSessionId: string | null;
  };
};
type AuditEvent = {
  eventId: string;
  at: string;
  phase: string;
  operation: string;
  accepted?: boolean;
  errorCode?: string;
  delivery?: string;
  effect?: string;
  uncertainty?: string;
  elapsedMs?: number;
  [key: string]: unknown;
};
type History = {
  entries: AuditEvent[];
  hasMore: boolean;
  offset: number;
  earliestAt?: string;
  health: { available: boolean; errorCode?: string; historyGap?: boolean };
};
const labels: Record<Scope, string> = {
  observe: "View desktop",
  control: "Control apps and input",
  browser: "Browser tabs",
  devtools: "Browser scripts and DevTools",
};
async function native(command: Record<string, unknown>) {
  return invoke<{
    busy?: boolean;
    state?: State;
    extensionPath?: string;
    history?: History;
    preview?: unknown;
    previewId?: string;
    path?: string;
    setupPending?: boolean;
  }>("operator_command", {
    command,
  });
}
function App() {
  const [state, setState] = useState<State>();
  const [platform, setPlatform] = useState<string>();
  const [page, setPage] = useState(
    new URLSearchParams(window.location.search).get("page") ?? "access",
  );
  const [revealCoveredAccess, setRevealCoveredAccess] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [actionBusy, setBusy] = useState(false);
  const [bundledBrowserSetup, setBundledBrowserSetup] = useState(false);
  const busy = actionBusy || state?.uac?.setupState === "pending";
  const [initialChoices] = useState(readAccessChoices);
  const choicesInitialized = useRef(initialChoices !== undefined);
  const [scopes, setScopes] = useState<Scope[]>(
    initialChoices?.scopes ?? defaultAccessChoices.scopes,
  );
  const [browserProfileIds, setBrowserProfileIds] = useState<string[]>(initialChoices?.browserProfileIds ?? []);
  const [pendingBrowserProfileIds, setPendingBrowserProfileIds] = useState<string[]>([]);
  const [pauseMenu, setPauseMenu] = useState(false);
  const [confirmUpdate, setConfirmUpdate] = useState(false);
  const [duration, setDuration] = useState(
    initialChoices?.duration ?? defaultAccessChoices.duration,
  );
  const rememberChoices = (nextScopes: Scope[], nextDuration: number) => {
    choicesInitialized.current = true;
    setScopes(nextScopes);
    setDuration(nextDuration);
    if (!writeAccessChoices({ scopes: nextScopes, duration: nextDuration, browserProfileIds })) {
      setError(
        "Could not save access choices. They may reset when Settings reopens.",
      );
    }
  };
  const [pendingScopes, setPendingScopes] = useState<Scope[]>([]);
  const [pendingDuration, setPendingDuration] = useState(900);
  const [history, setHistory] = useState<History>();
  const [historyOffset, setHistoryOffset] = useState(0);
  const [historyOperation, setHistoryOperation] = useState("");
  const [historyOutcome, setHistoryOutcome] = useState("");
  const [historyStream, setHistoryStream] = useState("audit");
  const [exportPreview, setExportPreview] = useState<unknown>();
  const [crashPreviewId, setCrashPreviewId] = useState<string>();
  const loadHistory = async () => {
    try {
      const r = await native({
        method: "logs.query",
        offset: historyOffset,
        operation: historyOperation,
        outcome: historyOutcome,
        stream: historyStream,
      });
      setHistory(r.history);
    } catch (e) {
      setError(String(e));
    }
  };
  useEffect(() => {
    if (page === "activity") void loadHistory();
  }, [page, historyOffset, historyOperation, historyOutcome, historyStream]);
  const update = state?.updates;
  const residentRestart =
    update?.accessResume?.reason === "resident_restart" ? update.accessResume : null;
  const updateResume =
    update?.accessResume?.reason === "resident_restart" ? null : update?.accessResume;
  const installUpdate = async (version: string) => {
    setConfirmUpdate(false);
    setBusy(true);
    try {
      await invoke("install_update", { version });
    } catch (e) {
      setError(String(e));
      setBusy(false);
    }
  };
  const checkUpdates = async () => {
    try {
      await invoke("check_update");
      await refresh();
    } catch (e) {
      setError(String(e));
    }
  };
  useEffect(() => {
    const listener = listen<string>("tray-command", ({ payload }) => {
      setPage(payload === "open" ? "access" : "settings");
      setRevealCoveredAccess(false);
      setNotice("");
    });
    return () => {
      void listener.then((unlisten) => unlisten());
    };
  }, []);
  useEffect(() => {
    if (!pauseMenu) return;
    const close = () => setPauseMenu(false);
    window.addEventListener("click", close);
    return () => window.removeEventListener("click", close);
  }, [pauseMenu]);
  const navigate = (next: string, showCoveredAccess = false) => {
    setPage(next);
    setRevealCoveredAccess(showCoveredAccess);
    setNotice("");
  };
  const refreshInFlight = useRef(false);
  const refresh = async () => {
    if (refreshInFlight.current) return;
    refreshInFlight.current = true;
    try {
      const r = await native({ method: "state" });
      // Housekeeping may yield to an operator action or update sync. A skipped
      // poll must not unmount the form and discard its unarmed profile edits.
      if (r.busy) return;
      if (r.setupPending) {
        setState(
          (previous) =>
            previous && {
              ...previous,
              uac: { ...previous.uac!, setupState: "pending", enabled: false },
            },
        );
        setNotice("Finish helper setup in the Windows dialogs.");
        return;
      }
      setState(r.state);
      // Seed existing Mac installations from the original saved operator
      // consent, never from a temporarily restricted or agent-request grant.
      // Subsequent polling must not overwrite an unarmed form edit.
      if (
        r.state &&
        (!choicesInitialized.current ||
          r.state.deployment.grant?.origin === "person")
      ) {
        choicesInitialized.current = true;
        const saved = r.state.accessChoices;
        if (validAccessChoices(saved)) {
          setScopes(saved.scopes);
          setDuration(saved.duration);
          if (JSON.stringify(readAccessChoices()) !== JSON.stringify(saved)) {
            writeAccessChoices(saved);
          }
        }
      }
      setNotice((previous) =>
        previous === "Finish helper setup in the Windows dialogs."
          ? ""
          : previous,
      );
      if (r.state?.platform) setPlatform(r.state.platform);
    } catch (e) {
      setState(undefined);
      setError(String(e));
    } finally {
      refreshInFlight.current = false;
    }
  };
  useEffect(() => {
    void refresh();
    const timer = setInterval(() => void refresh(), 1000);
    return () => clearInterval(timer);
  }, []);
  useEffect(() => {
    if (state?.pending) {
      setPendingScopes(state.pending.scopes);
      setPendingBrowserProfileIds([]);
      setPendingDuration(state.pending.duration);
    }
  }, [state?.pending?.id]);
  const actionCount = useRef(0);
  const actionGeneration = useRef(0);
  const act = async (
    command: Record<string, unknown>,
    reportError: (message: string) => void = setError,
  ) => {
    const generation = ++actionGeneration.current;
    actionCount.current += 1;
    setBusy(true);
    setError("");
    try {
      await native(command);
      await refresh();
      return true;
    } catch (e) {
      if (generation === actionGeneration.current) reportError(String(e));
      return false;
    } finally {
      actionCount.current -= 1;
      setBusy(actionCount.current > 0);
    }
  };
  const windows = platform === "windows";
  const linux = platform === "linux";
  const mac = !windows && !linux;
  const availableScopes =
    state?.supportedScopes ?? (Object.keys(labels) as Scope[]);
  const grant = state?.deployment.grant;
  const accessPolicy = state?.accessPolicy;
  const usablePolicy = usableSurfacePolicy(accessPolicy) ? accessPolicy : undefined;
  const unifiedPolicy = accessPolicy?.schema === "machine-control-admission/v2" ||
    state?.deployment.policy.grantMode === "surface_modes";
  const policyUnavailable = unifiedPolicy && !usablePolicy;
  const legacyApproval = !policyUnavailable && !!state?.pending;
  const unifiedOn = Object.values(usablePolicy?.surfaces ?? {}).some(
    (surface) => surface.mode !== "off" && !surface.expired,
  );
  const standing = state?.deployment.policy.grantMode === "standing" || state?.deployment.policy.protectedAdministration === true;
  const updateInstallBlockedReason = update?.installing
    ? "Installing the update. Wait for the app to restart."
    : update?.checking
      ? "Wait for the update check to finish before installing."
      : busy
        ? "Wait for the current operation to finish before installing."
        : state?.pending
          ? "Resolve the pending access request before installing the update."
          : standing
            ? "Updates for appliances with standing access are managed by your administrator."
            : undefined;
  // Installing stops live access, restarts, and turns the same access back on.
  const updateStopsAccess = !!grant || unifiedOn;
  const updateEndsTask =
    (state?.admission?.active ?? 0) > 0 || (state?.admission?.waiting ?? 0) > 0;
  const availability = state?.deployment.availability;
  const blocks = availability?.blockingReasons ?? [];
  const on = !!grant || unifiedOn;
  // Physical activity only delays a waiting agent; these hold access itself.
  const paused =
    (on || standing) &&
    blocks.some((reason) =>
      [
        "manual",
        "local_use_episode",
        "operator_deferral",
        "physical_takeover",
      ].includes(reason),
    );
  const agentWaiting =
    on && !paused && (state?.admission?.waiting ?? 0) > 0 && blocks.length > 0;
  const shownScopes = grant ? grant.scopes : scopes;
  const lockedOff = "Turn access off to change this";
  const switchReason = standing
    ? "Managed by appliance policy"
    : on
      ? "Turn access off"
      : scopes.length === 0
        ? "Choose at least one permission"
        : "Turn access on";
  const lockedUse =
    (mac || windows || linux) && !standing && (unifiedPolicy || state?.deployment.policy.grantMode === "approval")
      ? state?.lockedUse
      : undefined;
  const uacStatus = state?.uac?.helperStatus ??
    (state?.uac?.installed ? "ready" : "not_installed");
  const uacStatusLabel = {
    ready: "Ready",
    update_required: "Update required",
    app_update_required: "App update required",
    repair_needed: "Repair needed",
    not_installed: "Not installed",
  }[uacStatus];
  const accessTitle = !state
    ? "Connecting…"
    : !on && !standing
      ? "Access is off"
      : paused
        ? "Access paused"
        : (state.admission?.active ?? 0) > 0
          ? "Agent in control"
          : standing
            ? "Access always on"
            : "Access is on";
  const accessDetail = standing
    ? "Managed by appliance policy"
    : paused
      ? blocks.includes("operator_deferral")
        ? "Agents wait 1 minute."
        : blocks.includes("local_use_episode")
          ? "Agents wait while you use the computer."
          : blocks.includes("physical_takeover")
            ? "Control stopped when you used the keyboard or mouse. Agents wait for the locked screen to be quiet, or choose Resume access."
            : "No agent can start or continue."
      : grant
        ? [
            grant.requester === "local operator"
              ? "Any app running as you"
              : grant.requester,
            grant.lifetime === "until_stopped"
              ? "until you turn it off"
              : `${Math.ceil((grant.remainingSeconds ?? 0) / 60)} min left`,
          ].join(" · ")
        : "";
  const ready =
    state?.permissions.accessibility && state?.permissions.screenRecording;
  const selected = (values: Scope[], setter: (v: Scope[]) => void, s: Scope) =>
    setter(values.includes(s) ? values.filter((v) => v !== s) : [...values, s]);
  if (new URLSearchParams(window.location.search).has("control-notice")) {
    const request = state?.admission?.requests.find(
      (value) => value.state === "announcing",
    );
    return (
      <main className="control-notice" aria-live="polite">
        <h2>Computer control is about to start</h2>
        <p>{request?.reason ?? "Waiting for the current request…"}</p>
        <p className="note">Same-user caller; identity unverified.</p>
        {request && (
          <p>
            Starts in {Math.ceil(request.noticeRemainingSeconds ?? 0)}s ·
            Maximum control time {request.maximumDurationSeconds}s
          </p>
        )}
        <div className="group-footer">
          <button
            disabled={busy || !request}
            onClick={() =>
              request &&
              void act({ method: "start_control", intentId: request.intentId })
            }
          >
            Start now
          </button>
          <button
            disabled={busy}
            onClick={() => void act({ method: "defer_control" })}
          >
            Wait 1 minute
          </button>
          <button disabled={busy} onClick={() => void act({ method: "pause" })}>
            Pause until I resume
          </button>
        </div>
        {error && <p role="alert">{error}</p>}
      </main>
    );
  }
  const profilePicker = (chosenScopes: Scope[], chosen: string[], setChosen: (ids: string[]) => void, persist = false) => {
    if (!state?.browser.profileSelectionSupported || !chosenScopes.some(scope => scope === "browser" || scope === "devtools")) return null;
    return <div role="group" aria-label="Browser profiles" className="group">
      <strong>Browser profiles</strong>
      <p className="note">Choose exactly which profiles may be controlled. Enable and name each profile in its Chrome extension panel.</p>
      {!state.browser.profiles?.length && <p>Connect the Chrome extension to discover profiles.</p>}
      {state.browser.problems?.length ? <p role="alert">{state.browser.problems.some(problem => problem.reason.includes("protocol_required"))
        ? "Update the Chrome extension before approving its profiles."
        : "A profile connection was refused. Check its extension panel; a copied identity may need Reset profile identity and fresh approval."}</p> : null}
      {[...(state.browser.profiles ?? []), ...chosen.filter(id => !state.browser.profiles?.some(profile => profile.profileId === id)).map(profileId => ({ profileId, name: "Unavailable profile", connected: false, enabled: false }))].map(profile => <label key={profile.profileId} className="scope-choice">
        <input type="checkbox" disabled={!profile.enabled && !chosen.includes(profile.profileId)} checked={chosen.includes(profile.profileId)}
          onChange={event => {
            const next = event.target.checked ? [...chosen, profile.profileId] : chosen.filter(id => id !== profile.profileId);
            setChosen(next);
            if (persist) writeAccessChoices({ scopes, duration, browserProfileIds: next });
          }} />
        {profile.name} · {profile.profileId.slice(-8)} · {profile.connected ? "Connected" : "Disconnected"}{!profile.enabled ? " · Unavailable for approval" : ""}{state.browser.approvedProfiles?.includes(profile.profileId) ? " · Approved" : ""}
      </label>)}
    </div>;
  };
  return (
    <div className="shell">
      <nav aria-label="Sections" inert={legacyApproval}>
        {[
          ["access", "Access", Monitor],
          ["setup", "Permissions", ShieldCheck],
          ["activity", "Activity", Activity],
          ["settings", "Settings", Settings2],
        ].map(([id, label, Icon]) => {
          const I = Icon as typeof Monitor;
          return (
            <button
              key={id as string}
              className={page === id ? "selected" : ""}
              aria-current={page === id ? "page" : undefined}
              onClick={() => navigate(id as string)}
            >
              <I size={16} />
              {label as string}
              {id === "settings" && update?.availableVersion && (
                <span
                  className="dot"
                  aria-hidden="true"
                  title="Update available"
                />
              )}
              {id === "setup" && state && !ready && <span className="dot" />}
            </button>
          );
        })}
      </nav>
      <main inert={legacyApproval}>
        {policyUnavailable && (
          <p role="alert" className="message">
            Access policy unavailable. You can’t turn on access or approve tasks here.
            Restart Machine Control if this persists.
          </p>
        )}
        {error && (
          <div role="alert" className="message error">
            {error}
          </div>
        )}
        {notice && (
          <div role="status" className="message">
            {notice}
          </div>
        )}
        {residentRestart?.phase === "restoring" && (
          <div role="status" className="message">
            Machine Control restarted its background service. Turning access
            back on…
          </div>
        )}
        {residentRestart?.phase === "restored" && (
          <div role="status" className="message">
            Machine Control restarted its background service and turned access
            back on.
          </div>
        )}
        {residentRestart?.phase === "failed" && (
          <div role="alert" className="message error">
            Machine Control restarted its background service but could not
            turn access back on
            {residentRestart.error ? `: ${residentRestart.error}` : "."}{" "}
            {page !== "access" && (
              <button onClick={() => navigate("access")}>Go to Access</button>
            )}
          </div>
        )}
        {state && usablePolicy &&
          <SurfaceAccess visible={page === "access"} policy={usablePolicy} profiles={state.browser.profiles ?? []} browser={state.browser}
            busy={!!busy} act={act} protectedAccess={lockedUse} revealCoveredAccess={revealCoveredAccess}
            lockedBrowser={state.browserWhileLocked} platform={platform} />}
        {page === "access" && !unifiedPolicy && (
          <>
            {state && <p role="status" className="note">This platform uses the legacy control model while unified surface permissions are being migrated.</p>}
            <div className="access-status">
              <div>
                <h1>
                  <span
                    className={
                      "status-dot " +
                      (paused ? "paused" : on || standing ? "on" : "")
                    }
                  />
                  {accessTitle}
                </h1>
                {accessDetail && <p className="grant-detail">{accessDetail}</p>}
                {agentWaiting && (
                  <p className="grant-detail">
                    {blocks.includes("activity_unknown")
                      ? "An agent is waiting because local activity cannot be verified."
                      : blocks.includes("relock_pending")
                        ? "An agent is waiting for the screen to lock safely."
                        : "An agent is waiting for you to stop using the computer."}
                  </p>
                )}
                {state?.lockedUse?.pausedUntilManualUnlock && (
                  <p className="grant-detail">
                    Locked-screen access paused. Unlock your Mac manually to
                    continue.
                  </p>
                )}
              </div>
              <div className="access-actions">
                {(on || standing) &&
                  state?.pauseSupported &&
                  (paused ? (
                    <button
                      disabled={busy}
                      onClick={() => void act({ method: "resume" })}
                    >
                      Resume access
                    </button>
                  ) : (
                    <div className="split-button">
                      <button
                        disabled={busy}
                        onClick={() => void act({ method: "pause" })}
                      >
                        Pause access
                      </button>
                      <button
                        aria-label="Pause options"
                        aria-haspopup="menu"
                        aria-expanded={pauseMenu}
                        disabled={busy}
                        onClick={() => setPauseMenu(!pauseMenu)}
                      >
                        <ChevronDown size={13} />
                      </button>
                      {pauseMenu && (
                        <div className="menu" role="menu">
                          {(
                            [
                              [60, "Pause for 1 minute"],
                              [300, "Pause for 5 minutes"],
                            ] as const
                          ).map(([seconds, label]) => (
                            <button
                              key={seconds}
                              role="menuitem"
                              onClick={() =>
                                void act({ method: "pause", duration: seconds })
                              }
                            >
                              {label}
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  ))}
                <button
                  className={"switch " + (on || standing ? "on" : "")}
                  aria-label={
                    standing
                      ? "Access managed by appliance policy"
                      : on
                        ? "Stop access"
                        : "Enable access"
                  }
                  title={switchReason}
                  disabled={
                    (busy && !on) ||
                    !state ||
                    standing ||
                    (!on &&
                      (scopes.length === 0 ||
                        (!!state.browser.profileSelectionSupported && scopes.some(scope => scope === "browser" || scope === "devtools") && (!browserProfileIds.length || !browserProfileIds.every(id => state.browser.profiles?.some(profile => profile.profileId === id && profile.enabled))))))
                  }
                  onClick={() =>
                    void act(
                      on
                        ? { method: "stop" }
                        : {
                            method: "arm",
                            scopes,
                            browserProfileIds,
                            duration,
                            lifetime:
                              duration === 0 ? "until_stopped" : "timed",
                          },
                    )
                  }
                >
                  <span className="knob" />
                </button>
              </div>
            </div>
            {state?.admission && state.admission.requests.length > 0 && (
              <section className="group requests" aria-label="Agent requests">
                {state.admission.requests.slice(0, 4).map((request) => (
                  <div className="control-request" key={request.intentId}>
                    <p>{request.reason}</p>
                    <p className="note">
                      {request.state.replaceAll("_", " ")}
                      {request.state === "announcing"
                        ? ` · starts in ${Math.ceil(request.noticeRemainingSeconds ?? 0)}s`
                        : ""}{" "}
                      · Maximum {request.maximumDurationSeconds}s
                    </p>
                    <div className="request-actions">
                      {request.state === "announcing" && (
                        <button
                          disabled={busy}
                          onClick={() =>
                            void act({
                              method: "start_control",
                              intentId: request.intentId,
                            })
                          }
                        >
                          Start now
                        </button>
                      )}
                      <button
                        disabled={busy}
                        onClick={() => void act({ method: "defer_control" })}
                      >
                        Wait 1 minute
                      </button>
                      <button
                        disabled={busy}
                        onClick={() =>
                          void act({
                            method: "cancel_control",
                            intentId: request.intentId,
                          })
                        }
                      >
                        Cancel request
                      </button>
                    </div>
                  </div>
                ))}
              </section>
            )}
            {!standing && (
              <fieldset
                className="group access-config"
                aria-label="Access scopes"
                disabled={on || !state || busy}
              >
                {profilePicker(scopes, browserProfileIds, setBrowserProfileIds, true)}
                <div className="scope-list">
                  {availableScopes.map((s) => {
                    return (
                      <label
                        className="scope"
                        key={s}
                        title={on ? lockedOff : undefined}
                      >
                        <input
                          type="checkbox"
                          checked={shownScopes.includes(s)}
                          onChange={() =>
                            rememberChoices(
                              scopes.includes(s)
                                ? scopes.filter((value) => value !== s)
                                : [...scopes, s],
                              duration,
                            )
                          }
                        />
                        {labels[s]}
                      </label>
                    );
                  })}
                </div>
                {windows &&
                  shownScopes.some(
                    (s) => s === "browser" || s === "devtools",
                  ) && (
                    <p className="note group-note">
                      Browser access can attach local files to websites.
                    </p>
                  )}
                {lockedUse && (
                  <div className="lock-row">
                    <label
                      className="scope"
                      title={
                        on
                          ? lockedOff
                          : !lockedUse.supported
                            ? windows
                              ? "Requires Windows 10 version 2004 or later and one display"
                              : "Requires macOS 14 or later"
                            : state?.pending
                                ? "Answer the pending request first"
                                : lockedUse.enabled
                                  ? undefined
                                  : lockedUse.setupState === "approval"
                                    ? "Finish approving the helper in System Settings"
                                    : lockedUse.setupState !== "idle"
                                      ? "Helper setup is in progress"
                                      : !lockedUse.permissionReady
                                        ? "Set up the Machine Control helper first"
                                        : undefined
                      }
                    >
                      <input
                        type="checkbox"
                        checked={lockedUse.enabled}
                        disabled={
                          busy ||
                          !lockedUse.supported ||
                          (!lockedUse.enabled &&
                            (!lockedUse.permissionReady ||
                              lockedUse.setupState !== "idle")) ||
                          !!state?.pending
                        }
                        onChange={(e) =>
                          void act({
                            method: "locked_use",
                            enabled: e.target.checked,
                          })
                        }
                      />
                      {windows
                        ? "Covered desktop access while locked"
                        : "Also while the screen is locked"}
                    </label>
                    <span className="row-status">
                      {!lockedUse.supported
                        ? windows
                          ? "Requires one display and active desktop composition"
                          : "Requires macOS 14 or later"
                        : lockedUse.setupState === "approval"
                            ? "Approve in System Settings"
                            : lockedUse.setupState === "capture"
                              ? "Approve the screen capture prompt"
                              : lockedUse.setupState !== "idle"
                                ? "Preparing…"
                                : lockedUse.enabled
                                  ? windows
                                    ? "Locked-screen tasks run behind an opaque cover"
                                    : "Keep your Mac awake, lid open"
                                  : ""}
                    </span>
                    {!on &&
                      lockedUse.supported &&
                      (!lockedUse.permissionReady ||
                        (windows &&
                          lockedUse.credentialSource !==
                            "service_enrolled_password")) &&
                      ["idle", "approval"].includes(lockedUse.setupState) && (
                        <button
                          aria-label={
                            lockedUse.setupState === "approval"
                              ? "Open Machine Control helper settings"
                              : windows
                                ? "Set up covered desktop access"
                                : "Set up Machine Control helper"
                          }
                          disabled={
                            busy ||
                            !!lockedUse.controlSessionId ||
                            !!state?.pending
                          }
                          onClick={() =>
                            void act({
                              method: "permission",
                              permission: "lockedUse",
                            })
                          }
                        >
                          {lockedUse.setupState === "approval"
                            ? "Open Settings"
                            : windows
                              ? "Set up…"
                              : "Set up…"}
                        </button>
                      )}
                  </div>
                )}
                {lockedUse?.setupError && (
                  <p className="note group-note">{lockedUse.setupError}</p>
                )}
                {windows && lockedUse && (
                  <p className="note group-note">
                    Setup asks for your Windows account password once in a
                    native dialog. The helper saves an encrypted copy on this PC
                    for approved tasks. Windows unlocks behind an opaque cover
                    on one display and relocks when the task ends. If you change
                    your password, run setup again. For browser-only work,
                    enable “Allow approved browser access while locked” in
                    Settings; Windows stays locked.
                  </p>
                )}
                {windows &&
                  lockedUse?.credentialSource === "service_enrolled_password" &&
                  !on && (
                    <div className="lock-row">
                      <button
                        disabled={
                          busy ||
                          !!lockedUse.controlSessionId ||
                          !!state?.pending
                        }
                        onClick={() =>
                          void act({
                            method: "permission",
                            permission: "lockedUse",
                          })
                        }
                      >
                        Update saved password…
                      </button>
                      <button
                        disabled={
                          busy ||
                          !!lockedUse.controlSessionId ||
                          !!state?.pending
                        }
                        onClick={() =>
                          void act({
                            method: "permission",
                            permission: "lockedUse",
                            remove: true,
                          })
                        }
                      >
                        Remove unlock setup…
                      </button>
                    </div>
                  )}
                {!on && (
                  <div className="group-footer">
                    <label className="duration">
                      For
                      <select
                        aria-label="Access duration"
                        value={duration}
                        onChange={(e) =>
                          rememberChoices(scopes, Number(e.target.value))
                        }
                      >
                        <option value={60}>1 minute</option>
                        <option value={300}>5 minutes</option>
                        <option value={900}>15 minutes</option>
                        <option value={1800}>30 minutes</option>
                        <option value={3600}>1 hour</option>
                        {duration !== 0 &&
                          ![60, 300, 900, 1800, 3600].includes(duration) && (
                            <option value={duration}>
                              {duration % 3600 === 0
                                ? `${duration / 3600} hours`
                                : `${duration} seconds`}
                            </option>
                          )}
                        {state?.manualUntilStoppedSupported && (
                          <option value={0}>Until I turn it off</option>
                        )}
                      </select>
                    </label>
                  </div>
                )}
              </fieldset>
            )}
            {!standing && (
              <p className="note">
                {on
                  ? "Turn access off to change these."
                  : "Any agent or script running as your user can use this access."}
              </p>
            )}
            {state && !ready && (
              <button className="text-button" onClick={() => navigate("setup")}>
                Permissions needed <ArrowUpRight size={13} />
              </button>
            )}
          </>
        )}
        {page === "setup" && (
          <>
            <section className="group" aria-label="Permissions">
              {windows && (
                <>
                  <div className="setting-row">
                    <span className="row-label">Desktop session</span>
                    <span className="row-status">
                      {ready ? "Available" : "Unavailable"}
                    </span>
                  </div>
                  <div className="setting-row">
                    <span className="row-label">UAC and elevated apps</span>
                    <span className="row-status">
                      {state?.uac?.setupState === "pending" ? "Updating…" : uacStatusLabel}
                    </span>
                    <button
                      disabled={busy || !!grant || unifiedOn || !!state?.pending}
                      onClick={() => {
                        if (uacStatus === "app_update_required") {
                          navigate("settings");
                          void checkUpdates();
                          return;
                        }
                        void act({
                          method: "permission.uac",
                          remove: uacStatus === "ready",
                          upgrade: uacStatus === "update_required" || uacStatus === "repair_needed",
                        });
                      }}
                    >
                      {{
                        ready: "Remove helper…",
                        update_required: "Update helper…",
                        app_update_required: "Check for app updates",
                        repair_needed: "Repair helper…",
                        not_installed: "Install helper…",
                      }[uacStatus]}
                    </button>
                  </div>
                  <p className="note">
                    Windows asks for administrator approval when you install
                    the helper or update a legacy helper. Installing leaves
                    UAC control off.
                  </p>
                  {state?.uac?.setupError && (
                    <p className="note">{state.uac.setupError}</p>
                  )}
                  {state?.uac?.installed && uacStatus !== "ready" && (
                    <button
                      className="text-button"
                      disabled={busy || !!grant || unifiedOn || !!state?.pending}
                      onClick={() => void act({ method: "permission.uac", remove: true })}
                    >
                      Remove helper…
                    </button>
                  )}
                  <div className="setting-row">
                    <span className="row-label">
                      Other users and cold login
                    </span>
                    <span className="row-status">
                      Not supported by this app
                    </span>
                  </div>
                  <p className="note">
                    Cold login means signing in after startup or signing out.
                    This desktop app controls your already signed-in account.
                    Other accounts and cold login require the separate dedicated
                    appliance service.
                  </p>
                </>
              )}
              {linux && (
                <>
                  {state?.nativeNotice?.available === false && <p role="alert" className="note">Native safety notifications are unavailable. Enable notification banners and actions in your GNOME session, then restart Machine Control before enabling access.</p>}
                  <div className="setting-row">
                    <span className="row-label">Accessibility</span>
                    <span className="row-status">
                      {state?.permissions.accessibility
                        ? "Available"
                        : "Unavailable"}
                    </span>
                  </div>
                  <div className="setting-row">
                    <span className="row-label">Screen and input</span>
                    <span className="row-status">
                      {state?.portal?.state === "pending"
                        ? "Awaiting consent"
                        : state?.portal?.state === "ready"
                          ? "Shared"
                          : "Off"}
                    </span>
                    <button
                      disabled={
                        busy ||
                        state?.portal?.state === "pending"
                      }
                      onClick={() =>
                        void act({
                          method:
                            state?.portal?.state === "ready"
                              ? "permission.disconnect"
                              : "permission",
                        })
                      }
                    >
                      {state?.portal?.state === "ready"
                        ? "Disconnect"
                        : "Share…"}
                    </button>
                  </div>
                  {state?.portal?.error && (
                    <p className="note">{state.portal.error}</p>
                  )}
                  {state?.activityObserver && <>
                    <div className="setting-row">
                      <span className="row-label">Physical activity observer</span>
                      <span className="row-status">{state.activityObserver.healthy ? "Ready" : state.activityObserver.installed ? "Waiting for native input coverage" : "Not installed"}</span>
                      <button disabled={busy || state.activityObserver.setupState === "authorizing"}
                        onClick={() => void act({ method: "activity.setup" })}>
                        {state.activityObserver.setupState === "authorizing" ? "Authorizing…" : "Set up activity observer"}
                      </button>
                    </div>
                    <p className="note">Administrator approval installs a read-only observer. It keeps no input content. During a covered task, local mouse movement, clicks, and keys relock the console. Desktop work waits while observation is unavailable.</p>
                    {state.activityObserver.setupError && <p role="alert" className="note">{state.activityObserver.setupError}</p>}
                  </>}
                  <div className="setting-row">
                    <span className="row-label">
                      Covered desktop while locked
                    </span>
                    <span className="row-status">{state?.lockedUse?.enabled ? "Enabled" : "Off"}</span>
                    {state?.lockedUse?.supported && <button onClick={() => navigate("access", true)}>Open access settings</button>}
                  </div>
                </>
              )}
              {mac &&
                [
                  ["accessibility", "Accessibility"],
                  ["screenRecording", "Screen Recording"],
                ].map(([id, title]) => {
                  const granted =
                    state?.permissions[id as keyof State["permissions"]];
                  return (
                    <div className="setting-row" key={id}>
                      <span
                        className={"permission-icon " + (granted ? "done" : "")}
                      >
                        {granted ? <Check size={15} /> : <Monitor size={15} />}
                      </span>
                      <span className="row-label">{title}</span>
                      <span className="row-status">
                        {!state ? "—" : granted ? "Granted" : "Required"}
                      </span>
                      <button
                        aria-label={`Open ${title} settings`}
                        disabled={busy}
                        onClick={() =>
                          void act({ method: "permission", permission: id })
                        }
                      >
                        Open Settings
                      </button>
                    </div>
                  );
                })}
              {mac &&
                state?.lockedUse?.supported &&
                !standing && (
                  <>
                    <div className="setting-row">
                      <span
                        className={
                          "permission-icon " +
                          (state.lockedUse.permissionReady ? "done" : "")
                        }
                      >
                        {state.lockedUse.permissionReady ? (
                          <Check size={15} />
                        ) : (
                          <ShieldCheck size={15} />
                        )}
                      </span>
                      <span className="row-label">Machine Control helper</span>
                      <span className="row-status">
                        {state.lockedUse.permissionReady
                          ? "Granted"
                          : state.lockedUse.setupState === "approval"
                            ? "Awaiting approval"
                            : state.lockedUse.setupState !== "idle"
                              ? "Preparing"
                              : "Required for locked use"}
                      </span>
                      <button
                        aria-label={
                          state.lockedUse.setupState === "approval"
                            ? "Open Machine Control helper settings"
                            : state.lockedUse.permissionReady
                              ? "Repair Machine Control helper"
                              : "Set up Machine Control helper"
                        }
                        disabled={
                          busy ||
                          !!state.lockedUse.controlSessionId ||
                          !!state.pending ||
                          !["idle", "approval"].includes(
                            state.lockedUse.setupState,
                          )
                        }
                        onClick={() =>
                          void act({
                            method: "permission",
                            permission: "lockedUse",
                          })
                        }
                      >
                        {state.lockedUse.setupState === "approval"
                          ? "Open Settings"
                          : state.lockedUse.permissionReady
                            ? "Repair"
                            : "Set up"}
                      </button>
                      {["granted", "requires_approval"].includes(
                        state.lockedUse.helperApproval,
                      ) && (
                        <button
                          aria-label="Remove Machine Control helper"
                          disabled={
                            busy ||
                            !!state.lockedUse.controlSessionId ||
                            !!state.pending ||
                            !["idle", "approval"].includes(
                              state.lockedUse.setupState,
                            )
                          }
                          onClick={() =>
                            void act({
                              method: "permission.remove",
                              permission: "lockedUse",
                            })
                          }
                        >
                          Remove
                        </button>
                      )}
                    </div>
                    <p className="note">
                      Needed for locked-screen access. Approve Machine Control
                      in macOS Login Items &amp; Extensions.
                    </p>
                    {state.lockedUse.setupState === "capture" && (
                      <p className="note">
                        Preparing screen capture… Approve any macOS capture
                        prompt.
                      </p>
                    )}
                    {state.lockedUse.setupError && (
                      <p className="note">{state.lockedUse.setupError}</p>
                    )}
                    {state.lockedUse.helperNote && (
                      <p className="note">{state.lockedUse.helperNote}</p>
                    )}
                    {!!state.lockedUse.unlockRulePeers?.length && (
                      <p className="note">
                        Other lock screen plug-ins can also unlock this Mac:{" "}
                        {state.lockedUse.unlockRulePeers.join(", ")}
                      </p>
                    )}
                  </>
                )}
              {state?.browser.available !== false && (
                <>
                  <div className="setting-row">
                    <span
                      className={
                        "permission-icon " +
                        (state?.browser.connected ? "done" : "")
                      }
                    >
                      <Command size={15} />
                    </span>
                    <span className="row-label">
                      Browser extension{" "}
                      <span className="optional">(optional)</span>
                    </span>
                    <span className="row-status">
                      {state?.browser.connected ? "Connected" : "Not connected"}
                    </span>
                    <button
                      aria-label="Install Chrome extension from the Web Store"
                      disabled={busy}
                      onClick={async () => {
                        setBusy(true);
                        setError("");
                        setNotice("");
                        try {
                          await native({ method: "browser.setup" });
                          setNotice(
                            "Chrome Web Store opened. Install the Machine Control extension to connect your browser.",
                          );
                        } catch (e) {
                          setError(String(e));
                        } finally {
                          setBusy(false);
                        }
                      }}
                    >
                      Install Chrome extension
                    </button>
                  </div>
                  <div className="browser-bundled">
                    <button
                      className="text-button"
                      aria-expanded={bundledBrowserSetup}
                      aria-controls="bundled-browser-instructions"
                      onClick={() =>
                        setBundledBrowserSetup(!bundledBrowserSetup)
                      }
                    >
                      Use bundled extension (Developer mode)
                    </button>
                    {bundledBrowserSetup && (
                      <div id="bundled-browser-instructions">
                        <p className="note">
                          In Chrome, open chrome://extensions, enable Developer
                          mode, then choose Load unpacked and paste the copied
                          folder path. Load one extension copy per profile, then name and enable each profile in the extension.
                        </p>
                        <button
                          disabled={busy}
                          onClick={async () => {
                            setBusy(true);
                            setError("");
                            setNotice("");
                            try {
                              await native({
                                method: "browser.setup",
                                bundled: true,
                              });
                              setNotice(
                                "Extension folder path copied. Paste it in Chrome's Load unpacked dialog.",
                              );
                            } catch (e) {
                              setError(String(e));
                            } finally {
                              setBusy(false);
                            }
                          }}
                        >
                          Copy folder path
                        </button>
                      </div>
                    )}
                  </div>
                </>
              )}
            </section>
            {mac && (
              <div className="restart-row">
                <p className="note">Restart after changing Screen Recording.</p>
                <button
                  disabled={busy}
                  onClick={async () => {
                    setBusy(true);
                    setError("");
                    try {
                      await invoke("restart_application");
                    } catch (e) {
                      setError(String(e));
                      setBusy(false);
                    }
                  }}
                >
                  Restart
                </button>
              </div>
            )}
          </>
        )}
        {page === "activity" && (
          <>
            {state && usablePolicy && <SurfaceActivity profiles={state.browser.profiles ?? []} policy={usablePolicy} requests={state.admission?.requests ?? []} busy={!!busy} act={act} />}
            {state?.logging?.previousExitUnclean && (
              <p role="status">
                The previous session ended without a clean shutdown. Review
                diagnostics for context.
              </p>
            )}
            <section
              className="group history-controls"
              aria-label="Activity filters"
            >
              <select
                aria-label="History type"
                value={historyStream}
                onChange={(e) => {
                  setHistoryStream(e.target.value);
                  setHistoryOffset(0);
                }}
              >
                <option value="audit">Activity</option>
                <option value="diagnostics">Diagnostics</option>
              </select>
              <input
                aria-label="Filter operation"
                placeholder="Filter operation"
                value={historyOperation}
                onChange={(e) => {
                  setHistoryOperation(e.target.value);
                  setHistoryOffset(0);
                }}
              />
              <select
                aria-label="Filter outcome"
                value={historyOutcome}
                onChange={(e) => {
                  setHistoryOutcome(e.target.value);
                  setHistoryOffset(0);
                }}
              >
                <option value="">All outcomes</option>
                <option value="accepted">Accepted</option>
                <option value="refused">Refused</option>
              </select>
              <button onClick={() => void loadHistory()}>Refresh</button>
            </section>
            <p className="row-status">
              Audit: 30 days / 100 MB. Diagnostics: 30 days / 50 MB. Oldest
              entries are removed when either limit is reached.
            </p>
            {(history?.health.available === false ||
              state?.logging?.available === false) && (
              <p role="alert">
                Logging needs attention:{" "}
                {history?.health.errorCode ?? state?.logging?.errorCode}. New
                control is paused; Stop remains available.
              </p>
            )}
            {history?.earliestAt && (
              <p className="row-status">
                Retained history starts{" "}
                {new Date(history.earliestAt).toLocaleString()}.
              </p>
            )}
            {history?.health.historyGap && (
              <p role="status">
                Some retained history is incomplete. Outcomes without a result
                remain unknown.
              </p>
            )}
            <section
              className="group activity-list"
              aria-label="Retained activity"
            >
              {!history?.entries.length ? (
                <p className="empty">No retained activity</p>
              ) : (
                history.entries.map((entry) => (
                  <details className="history-entry" key={entry.eventId}>
                    <summary>
                      <strong>{entry.operation}</strong>
                      <span>
                        {entry.phase === "intent"
                          ? history.entries.some(
                              (result) =>
                                result.phase === "result" &&
                                result.requestId === entry.requestId &&
                                result.runtimeId === entry.runtimeId,
                            )
                            ? "Intent — result recorded"
                            : "Intent — outcome pending or unknown"
                          : entry.accepted === true
                            ? "Accepted"
                            : (entry.errorCode ?? entry.phase)}
                      </span>
                      <time>{new Date(entry.at).toLocaleString()}</time>
                    </summary>
                    <p>
                      Delivery: {entry.delivery ?? "unknown"} · Effect:{" "}
                      {entry.effect ?? "unknown"}
                    </p>
                    <pre>{JSON.stringify(entry, null, 2)}</pre>
                  </details>
                ))
              )}
            </section>
            <div className="history-controls">
              <button
                disabled={historyOffset === 0}
                onClick={() =>
                  setHistoryOffset(Math.max(0, historyOffset - 50))
                }
              >
                Newer
              </button>
              <button
                disabled={!history?.hasMore}
                onClick={() => setHistoryOffset(historyOffset + 50)}
              >
                Older
              </button>
              <button
                onClick={() =>
                  void native({
                    method: "logs.debug",
                    enabled: !state?.logging?.debugRemainingSeconds,
                  })
                    .then(() => refresh())
                    .catch((e) => setError(String(e)))
                }
              >
                {state?.logging?.debugRemainingSeconds
                  ? "End detailed diagnostics"
                  : "Detailed diagnostics for 15 minutes"}
              </button>
              <button
                onClick={() =>
                  void native({ method: "logs.open" }).catch((e) =>
                    setError(String(e)),
                  )
                }
              >
                Open log folder
              </button>
              <button
                onClick={() =>
                  void native({ method: "logs.preview" })
                    .then((r) => {
                      setCrashPreviewId(undefined);
                      setExportPreview(r.preview);
                    })
                    .catch((e) => setError(String(e)))
                }
              >
                Preview diagnostic export
              </button>
              {state?.logging?.crashReportsSupported && (
                <button
                  onClick={() =>
                    void native({ method: "logs.crashes.preview" })
                      .then((r) => {
                        setCrashPreviewId(r.previewId);
                        setExportPreview(r.preview);
                      })
                      .catch((e) => setError(String(e)))
                  }
                >
                  Preview with crash reports
                </button>
              )}
            </div>
            {exportPreview !== undefined && (
              <section
                className="group history-export"
                aria-label="Diagnostic export preview"
              >
                <p>
                  Includes up to 500 recent events from each stream. Saved
                  locally; nothing is uploaded.
                </p>
                {crashPreviewId && (
                  <p>
                    Includes matching OS crash reports, which can contain
                    private paths and system details. Review before saving. This
                    preview expires after five minutes.
                  </p>
                )}
                <pre>{JSON.stringify(exportPreview, null, 2)}</pre>
                <button
                  onClick={() =>
                    void native(
                      crashPreviewId
                        ? {
                            method: "logs.crashes.export",
                            previewId: crashPreviewId,
                          }
                        : { method: "logs.export" },
                    )
                      .then((r) => {
                        setNotice(`Diagnostics saved to ${r.path}`);
                        setCrashPreviewId(undefined);
                        setExportPreview(undefined);
                      })
                      .catch((e) => setError(String(e)))
                  }
                >
                  Save diagnostics
                </button>
                <button
                  onClick={() => {
                    if (crashPreviewId)
                      void native({ method: "logs.crashes.cancel" }).catch(
                        () => {},
                      );
                    setCrashPreviewId(undefined);
                    setExportPreview(undefined);
                  }}
                >
                  Cancel
                </button>
              </section>
            )}
          </>
        )}
        {page === "settings" && (
          <>
            {state?.presentation && (
              <section className="group" aria-label="Presentation">
                <h2 className="group-title">Startup</h2>
                <label className="setting-row">
                  <span className="row-label">When Machine Control starts</span>
                  <select
                    aria-label="Startup behavior"
                    value={state.presentation.profile}
                    disabled={
                      busy ||
                      state.presentation.setting ||
                      !!state.pending ||
                      !!update?.installing
                    }
                    onChange={(event) =>
                      void act({
                        method: "presentation",
                        profile: event.target.value,
                      })
                    }
                  >
                    <option value="personal">Open Settings</option>
                    <option value="minimal">Stay in {state.platform === "macos" ? "menu bar" : "tray"}</option>
                    <option value="appliance">Stay hidden until needed</option>
                  </select>
                </label>
                <p className="note group-note">
                  Approvals and active control remain visible in every startup mode.
                </p>
                {state.presentation.temporaryOverride && (
                  <p className="note">
                    Temporary launch mode. Choosing a mode here saves it.
                  </p>
                )}
                {state.presentation.diagnostic && (
                  <p className="note">
                    Presentation preference could not be read. Personal mode is
                    in use.
                  </p>
                )}
              </section>
            )}
            {!unifiedPolicy && state?.browserWhileLocked?.supported && (
              <section
                className="group"
                aria-label="Browser access while locked"
              >
                <label className="scope">
                  <input
                    type="checkbox"
                    checked={state.browserWhileLocked.enabled}
                    disabled={busy || !!update?.installing}
                    onChange={(event) =>
                      void act({
                        method: "browser_while_locked",
                        enabled: event.target.checked,
                      })
                    }
                  />
                  Allow approved browser access while locked
                </label>
                <p className="note group-note">
                  Approve access before locking. Browser actions, CDP and JavaScript can keep working while your computer stays
                  locked. Desktop control and new approvals still require
                  unlocking. Pause, Stop and expiry still apply.
                </p>
              </section>
            )}
            {mac && state?.callerVerification && (
              <section className="group" aria-label="Verified callers">
                <h2 className="group-title">Callers</h2>
                <label
                  className="scope"
                  title={
                    !state.callerVerification.supported &&
                    state.callerVerification.mode === "off"
                      ? "Requires the signed Machine Control app"
                      : undefined
                  }
                >
                  <input
                    type="checkbox"
                    aria-label="Only verified callers"
                    checked={state.callerVerification.mode === "verified_only"}
                    disabled={
                      busy ||
                      !!update?.installing ||
                      (!state.callerVerification.supported &&
                        state.callerVerification.mode === "off")
                    }
                    onChange={(event) =>
                      void act({
                        method: "caller_verification",
                        enabled: event.target.checked,
                      })
                    }
                  />
                  Only verified callers
                </label>
                <p className="note group-note">
                  Machine Control accepts requests only from programs started
                  by an app you approve. The first time another signed app
                  asks, you choose whether to allow it. Background jobs and
                  unsigned apps are refused. This is not a sandbox: anything
                  an approved app runs can use Machine Control.
                </p>
                {state.callerVerification.storageInvalid && (
                  <p className="note group-note">
                    The saved choice could not be read, so only verified
                    callers are allowed. Turn this off to reset it.
                  </p>
                )}
                {!state.callerVerification.supported && (
                  <p className="note group-note">
                    Unavailable in this build
                    {state.callerVerification.unsupportedReason
                      ? ` (${state.callerVerification.unsupportedReason})`
                      : ""}
                    .
                  </p>
                )}
                {state.callerVerification.approvedHosts.map((host) => (
                  <div
                    className="setting-row"
                    key={`${host.teamId}/${host.identifier}`}
                  >
                    <span className="row-label">
                      {host.name} · {host.publisher}
                    </span>
                    <button
                      aria-label={`Remove ${host.name}`}
                      disabled={busy}
                      onClick={() =>
                        void act({
                          method: "caller_verification.remove",
                          teamId: host.teamId,
                          identifier: host.identifier,
                        })
                      }
                    >
                      Remove
                    </button>
                  </div>
                ))}
              </section>
            )}
            {!unifiedPolicy && state?.controlPolicy?.supported && (
              <section className="group" aria-label="Polite computer control">
                <h2 className="group-title">When an agent wants control</h2>
                <label className="setting-row">
                  <span className="row-label">Takeover</span>
                  <select
                    aria-label="Takeover policy"
                    value={state.controlPolicy.mode}
                    disabled={busy || !!state.admission?.active}
                    onChange={(event) =>
                      void act({
                        method: "control_policy",
                        mode: event.target.value,
                        noticeSeconds: state.controlPolicy?.noticeSeconds ?? 10,
                      })
                    }
                  >
                    <option value="when_idle">
                      Wait for quiet, then announce
                    </option>
                    <option value="announce">
                      Announce even when I’m using the computer
                    </option>
                  </select>
                </label>
                <label className="setting-row">
                  <span className="row-label">Notice countdown</span>
                  <select
                    aria-label="Notice countdown"
                    value={state.controlPolicy.noticeSeconds}
                    disabled={busy || !!state.admission?.active}
                    onChange={(event) =>
                      void act({
                        method: "control_policy",
                        mode: state.controlPolicy?.mode ?? "when_idle",
                        noticeSeconds: Number(event.target.value),
                      })
                    }
                  >
                    <option value={5}>5 seconds</option>
                    <option value={10}>10 seconds</option>
                    <option value={30}>30 seconds</option>
                    <option value={60}>1 minute</option>
                  </select>
                </label>
                <p className="note group-note">
                  Using the keyboard or mouse interrupts an agent. On a locked
                  screen, displays stay covered and agents start once the
                  computer is quiet.
                </p>
              </section>
            )}
            {windows && state?.uac && (
              <section className="group" aria-label="UAC control">
                <label className="setting-row">
                  <span className="row-label">
                    Allow UAC and elevated app control
                  </span>
                  <input
                    type="checkbox"
                    checked={state.uac.enabled}
                    disabled={busy || uacStatus !== "ready" || !!state.pending}
                    onChange={(e) =>
                      void act({
                        method: "uac.enable",
                        enabled: e.target.checked,
                      })
                    }
                  />
                </label>
                <p className="note">
                  Approved tasks can approve or cancel UAC consent prompts and
                  control elevated apps. Changing this setting stops access. It
                  starts off on an ordinary launch.
                </p>
                {uacStatus !== "ready" && (
                  <button
                    className="text-button"
                    onClick={() => navigate("setup")}
                  >
                    {{
                      update_required: "Update the helper in Permissions",
                      app_update_required: "Check the installed helper in Permissions",
                      repair_needed: "Repair the helper in Permissions",
                      not_installed: "Install the helper in Permissions",
                    }[uacStatus]} <ArrowUpRight size={13} />
                  </button>
                )}
                <p className="note">
                  Password prompts and lock/login control are unavailable.
                </p>
              </section>
            )}
            {(windows || linux) && (
              <section className="group" aria-label="Startup">
                {linux && (
                  <label className="setting-row">
                    <span className="row-label">Stop shortcut</span>
                    <input
                      type="checkbox"
                      checked={!!state?.stopShortcutAvailable}
                      disabled={busy || !state}
                      onChange={(e) =>
                        void act({
                          method: "shortcut",
                          enabled: e.target.checked,
                        })
                      }
                    />
                  </label>
                )}
                <label className="setting-row">
                  <span className="row-label">Start at login</span>
                  <input
                    type="checkbox"
                    checked={!!state?.startOnLogin}
                    disabled={busy || !state}
                    onChange={(e) =>
                      void act({ method: "startup", enabled: e.target.checked })
                    }
                  />
                </label>
              </section>
            )}
            <section className="group" aria-label="Application">
              {usablePolicy?.startup && (
                <>
                  <label className="setting-row">
                    <span className="row-label">Restore access when Machine Control starts</span>
                    <input
                      type="checkbox"
                      checked={usablePolicy.startup.enabled}
                      disabled={busy}
                      onChange={(e) => void act({ method: "access_startup", enabled: e.target.checked })}
                      aria-describedby="startup-access-note"
                    />
                  </label>
                  <p className="note" id="startup-access-note">
                    Restores surfaces set to Until I turn it off. Stop access clears saved access.
                    {usablePolicy.startup.pending.length > 0 && " Waiting to restore saved access."}
                  </p>
                </>
              )}
              <div className="setting-row">
                <span className="row-label">Restart</span>
                <button
                  disabled={busy}
                  onClick={() =>
                    void invoke("restart_application").catch((e) =>
                      setError(String(e)),
                    )
                  }
                >
                  Restart
                </button>
              </div>
            </section>
            <section className="group" aria-label="Updates">
              <div className="setting-row">
                <span className="row-label">Updates</span>
                <button
                  disabled={busy || update?.checking || update?.installing}
                  onClick={() => void checkUpdates()}
                >
                  Check for updates
                </button>
                {update?.availableVersion &&
                  state?.updateInstallSupported !== false && (
                    <button
                      disabled={!!updateInstallBlockedReason}
                      aria-describedby={
                        updateInstallBlockedReason
                          ? "update-install-blocked-reason"
                          : undefined
                      }
                      onClick={() =>
                        updateEndsTask && !confirmUpdate
                          ? setConfirmUpdate(true)
                          : void installUpdate(update.availableVersion!)
                      }
                    >
                      Install and restart
                    </button>
                  )}
              </div>
              {linux && state?.updateInstallSupported === false && (
                <p className="note">
                  Install updates with the package manager.
                </p>
              )}
              {update?.checking && (
                <p className="note">Checking for updates…</p>
              )}
              {update?.availableVersion && (
                <p className="note">
                  Version {update.availableVersion} available.
                  {updateStopsAccess &&
                    !updateInstallBlockedReason &&
                    state?.updateInstallSupported !== false &&
                    " Access pauses while Machine Control restarts, then turns back on."}
                </p>
              )}
              {confirmUpdate && !updateInstallBlockedReason && update?.availableVersion && (
                <div className="group-footer" role="alert">
                  <p className="note">
                    An agent task is running or waiting. Installing ends it;
                    access turns back on after the restart.
                  </p>
                  <button onClick={() => void installUpdate(update.availableVersion!)}>
                    Install anyway
                  </button>
                  <button onClick={() => setConfirmUpdate(false)}>Cancel</button>
                </div>
              )}
              {updateResume?.phase === "restoring" && (
                <p className="note" role="status">
                  Turning access back on after the update…
                </p>
              )}
              {updateResume?.phase === "restored" && (
                <p className="note" role="status">
                  Access was turned back on after the update.
                </p>
              )}
              {updateResume?.phase === "failed" && (
                <div className="group-footer">
                  <p className="note" role="status">
                    Access could not be turned back on after the update
                    {updateResume.error
                      ? `: ${updateResume.error}`
                      : "."}
                  </p>
                  <button onClick={() => navigate("access")}>Go to Access</button>
                </div>
              )}
              {update?.availableVersion &&
                state?.updateInstallSupported !== false &&
                updateInstallBlockedReason && (
                  <div className="group-footer">
                    <p
                      className="note"
                      id="update-install-blocked-reason"
                      role="status"
                    >
                      {updateInstallBlockedReason}
                    </p>
                  </div>
                )}
              {update?.phase === "up_to_date" && update.reason === "manual" && (
                <p className="note">Up to date.</p>
              )}
              {update?.phase === "error" && update.error && (
                <p className="note">{update.error}</p>
              )}
            </section>
            <section className="group details" aria-label="Installation">
              <dl>
                <dt>Version</dt>
                <dd>
                  {state?.version ?? "—"}{" "}
                  <span className="optional">(preview)</span>
                </dd>
                <dt>Policy</dt>
                <dd>{state?.deployment.policy.preset ?? "—"}</dd>
                <dt>Stop shortcut</dt>
                <dd>
                  {state?.stopShortcutAvailable
                    ? (state.stopShortcut ?? "⌃⌥⌘.")
                    : "Unavailable; use Stop access"}
                </dd>
                <dt>{windows ? "Endpoint" : "Socket"}</dt>
                <dd>{state?.socket ?? "—"}</dd>
              </dl>
            </section>
            <p className="note">
              {windows || linux
                ? "Close hides the window."
                : "Closing Settings keeps the runtime running."}{" "}
              Quit from the {windows || linux ? "tray" : "menu bar"}.
            </p>
          </>
        )}
      </main>
      {!policyUnavailable && state?.pending && !state.nativeApproval && (
        <div className="scrim">
          <section
            className="approval"
            role="dialog"
            aria-modal="true"
            aria-labelledby="approval-title"
          >
            <h2 id="approval-title">Allow access?</h2>
            <p className="request-reason">{state.pending.reason}</p>
            <p className="caller">
              {state.pending.caller} <span>(unverified)</span>
            </p>
            <div className="approval-scopes">
              {state.pending.scopes.map((s) => (
                <label className="scope" key={s}>
                  <input
                    type="checkbox"
                    checked={pendingScopes.includes(s)}
                    onChange={() =>
                      selected(pendingScopes, setPendingScopes, s)
                    }
                  />
                  {labels[s]}
                </label>
              ))}
            </div>
            {windows &&
              pendingScopes.some(
                (s) => s === "browser" || s === "devtools",
              ) && (
                <p className="note">
                  Browser access can attach local files to websites.
                </p>
              )}
            <label className="duration">
              Duration
              <select
                aria-label="Approval duration"
                value={pendingDuration}
                onChange={(e) => setPendingDuration(Number(e.target.value))}
              >
                {[60, 300, 900, 1800, 3600, state.pending.duration]
                  .filter(
                    (v, i, a) =>
                      v <= state.pending!.duration && a.indexOf(v) === i,
                  )
                  .sort((a, b) => a - b)
                  .map((v) => (
                    <option key={v} value={v}>
                      {v / 60} {v === 60 ? "minute" : "minutes"}
                    </option>
                  ))}
              </select>
            </label>
            {profilePicker(pendingScopes, pendingBrowserProfileIds, setPendingBrowserProfileIds)}
            <p className="note">
              Applies to all callers running as your user. Input is paused.
            </p>
            <div className="approval-actions">
              <button
                disabled={busy}
                autoFocus
                onClick={() =>
                  void act({
                    method: "decision",
                    id: state.pending!.id,
                    allow: false,
                  })
                }
              >
                Deny
              </button>
              <button
                className="primary"
                disabled={busy || !pendingScopes.length || !!state.browser.profileSelectionSupported && pendingScopes.some(scope => scope === "browser" || scope === "devtools") && (!pendingBrowserProfileIds.length || !pendingBrowserProfileIds.every(id => state.browser.profiles?.some(profile => profile.profileId === id && profile.enabled)))}
                onClick={() =>
                  void act({
                    method: "decision",
                    id: state.pending!.id,
                    allow: true,
                    scopes: pendingScopes,
                    browserProfileIds: pendingBrowserProfileIds,
                    duration: pendingDuration,
                  })
                }
              >
                Allow access
              </button>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
createRoot(document.getElementById("root")!).render(<App />);
