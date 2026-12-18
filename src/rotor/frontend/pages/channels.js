// Channels page — dense table view with filter, detail modal + actions.

import { api } from "../api.js?v=3";
import { t } from "../i18n.js";
import { channelDefaults, rememberChannelDefaults, applyChannelDefaults } from "../channel-form.js?v=2";
import {
  escapeHtml, parseCsv, parseJson, badge, statusBadge,
  skeletonCards, showInline, hideInline, refreshIcons, toast,
} from "../ui.js";

let state = { channels: [], filter: { q: "", provider: "", status: "" }, testResult: {}, authSyncError: {}, openMenu: null, detailChannelId: null, routingState: {}, routingError: null, quota: {} };

export const editState = { id: null, authType: "api_key", authStatus: null, authExpiresAt: null, authError: null, authSyncError: false, tariffs: undefined };
let editRequest = 0;
let oauthSession = null;
let oauthGeneration = 0;
let oauthStarting = false;
let oauthParsing = false;
let oauthCompleting = false;
let oauthInputRevision = 0;
let oauthPreview = null;
let oauthNotice = null;
let modelsProbing = false;
const probingChannels = new Set();
const authRequests = new Map();
const OAUTH_REDIRECT_URI = "http://localhost:1455/auth/callback";

const OAUTH_CONNECTION = {
  type: "openai_codex", protocol: "openai_responses",
  base_url: "https://chatgpt.com/backend-api/codex",
};

export function usesOAuth(form) {
  return form?.elements.credential_type?.value === "oauth";
}

export function authGeneration() { return oauthGeneration; }

export function oauthProbePath(form) {
  if (!usesOAuth(form) || oauthStarting) return null;
  if (oauthSession) {
    if (Date.now() / 1000 >= oauthSession.expires_at) {
      oauthSession.status = "expired";
      oauthNotice = null;
      clearOAuthPreview();
      return null;
    }
    return oauthSession.status === "authorized"
      ? `/api/admin/channels/oauth/sessions/${encodeURIComponent(oauthSession.session_id)}/probe-models`
      : null;
  }
  return editState.id && editState.authType === "oauth" && ["connected", "temporary_error", "error"].includes(editState.authStatus)
    ? `/api/admin/channels/${editState.id}/probe-models` : null;
}

export function setModelsProbing(probing) {
  modelsProbing = probing;
  renderOAuth();
}

function oauthStatus(message, type = "") {
  const result = document.getElementById("channelOAuthStatus");
  if (result) {
    result.textContent = message;
    result.className = `inline-result ${type}`;
  }
}

function renderOAuth() {
  const form = document.getElementById("channelForm");
  const oauth = usesOAuth(form);
  const probe = document.getElementById("probeModels");
  if (probe) probe.disabled = modelsProbing || (oauth && !oauthProbePath(form));
  const login = document.getElementById("channelOAuthLogin");
  if (login) {
    login.disabled = oauthStarting || oauthCompleting || oauthSession?.status === "exchanging";
    login.textContent = t(oauthStarting ? "oauthStarting" : editState.authType === "oauth" ? "oauthRelogin" : "oauthLogin");
  }
  const pending = oauthSession?.status === "pending";
  const callbackVisible = pending || oauthSession?.status === "exchanging";
  const expired = oauthSession && Date.now() / 1000 >= oauthSession.expires_at;
  document.getElementById("channelOAuthLink")?.classList.toggle("hidden", !oauth || !callbackVisible);
  document.getElementById("channelOAuthCallbackStep")?.classList.toggle("hidden", !oauth || !callbackVisible);
  document.getElementById("channelOAuthPreview")?.classList.toggle("hidden", !oauthPreview);
  const input = document.getElementById("channelOAuthCallback");
  if (input) input.disabled = oauthCompleting;
  const parse = document.getElementById("channelOAuthParse");
  if (parse) parse.disabled = !pending || expired || oauthParsing || oauthCompleting || !input?.value.trim();
  const complete = document.getElementById("channelOAuthComplete");
  if (complete) complete.disabled = !pending || expired || oauthParsing || oauthCompleting
    || !oauthPreview || oauthPreview.callback_url !== input?.value.trim();
  const cancel = document.getElementById("channelOAuthCancel");
  cancel?.classList.toggle("hidden", !oauthSession && !oauthStarting);
  const check = document.getElementById("channelOAuthCheck");
  check?.classList.toggle("hidden", !oauth || !editState.id || editState.authType !== "oauth" || !!oauthSession || oauthStarting);
  const checking = authRequests.get(String(editState.id));
  if (check) check.disabled = !!currentAuthStateRequest(checking) && checking.checking;
  const details = document.getElementById("channelOAuthDetails");
  details?.classList.toggle("hidden", !oauth || !!oauthSession || oauthStarting || editState.authType !== "oauth");
  if (details) details.textContent = savedOAuthDetails({
    auth_status: editState.authStatus, auth_expires_at: editState.authExpiresAt, auth_error: editState.authError,
  }, editState.authSyncError);
  if (!oauth) return;
  if (oauthStarting) oauthStatus(t("oauthStarting"));
  else if (oauthCompleting) oauthStatus(t("oauthCompleting"));
  else if (oauthParsing) oauthStatus(t("oauthParsing"));
  else if (oauthNotice) oauthStatus(t(oauthNotice.key), oauthNotice.type);
  else if (oauthSession) {
    const statusKeys = {
      pending: "oauthPending", authorized: "oauthAuthorized", failed: "oauthFailed",
      expired: "oauthExpired", cancelled: "oauthCancelled", consumed: "oauthExpired", exchanging: "oauthCompleting",
    };
    const status = oauthSession.status;
    oauthStatus(t(status === "pending" && oauthPreview ? "oauthCallbackMatched" : statusKeys[status] || "oauthFailed"),
      status === "authorized" || (status === "pending" && oauthPreview) ? "success" : ["pending", "exchanging"].includes(status) ? "" : "error");
  } else if (editState.authType === "oauth") {
    const saved = savedOAuthState(editState.authStatus, editState.authSyncError);
    oauthStatus(t(saved.key), saved.type);
  } else oauthStatus(t("oauthLoginRequired"));
}

function savedOAuthState(status, unavailable = false) {
  if (unavailable) return { key: "oauthStatusUnavailable", type: "warning" };
  switch (status) {
    case "connected": return { key: "oauthSaved", type: "info" };
    case "reauth_required": return { key: "oauthReauthRequired", type: "error" };
    case "temporary_error":
    case "error": return { key: "oauthTemporaryError", type: "warning" };
    default: return { key: "oauthUnauthed", type: "warning" };
  }
}

function savedOAuthDetails(channel, unavailable = false) {
  if (unavailable) return t("oauthRetryCheck");
  if (!channel.auth_status || channel.auth_status === "unauthed") return "";
  const parts = [];
  const expiry = Number(channel.auth_expires_at);
  const date = new Date(expiry * 1000);
  if (expiry > 0 && Number.isFinite(date.getTime())) {
    parts.push(`${t("oauthExpiry")}: ${date.toLocaleString()} (${t("oauthLocalTime")})`);
  }
  parts.push(t("oauthAutoRefresh"));
  if (["temporary_error", "error"].includes(channel.auth_status)) parts.push(t("oauthRetryCheck"));
  if (channel.auth_error) parts.push(channel.auth_error);
  return parts.join(" · ");
}

export function beginAuthStateRequest(id) {
  if (!id) return null;
  const request = { id: String(id), loadGeneration, authGeneration: oauthGeneration, editRequest, checking: true };
  authRequests.set(request.id, request);
  return request;
}

function currentAuthStateRequest(request) {
  return request && authRequests.get(request.id) === request && request.loadGeneration === loadGeneration
    && (String(editState.id) !== request.id || request.authGeneration === oauthGeneration);
}

export async function finishAuthStateRequest(request) {
  if (!currentAuthStateRequest(request)) return false;
  try {
    const channel = await api(`/api/admin/channels/${request.id}`);
    if (!currentAuthStateRequest(request)) return false;
    if (String(channel.id) !== request.id || channel.auth_type !== "oauth") throw new Error("Unexpected channel authorization state");
    const metadata = { auth_status: channel.auth_status, auth_expires_at: channel.auth_expires_at, auth_error: channel.auth_error };
    const saved = state.channels.find((entry) => String(entry.id) === request.id);
    if (saved?.auth_type === "oauth") Object.assign(saved, metadata);
    delete state.authSyncError[request.id];
    if (String(editState.id) === request.id && request.editRequest === editRequest && !oauthSession && !oauthStarting) {
      Object.assign(editState, { authStatus: metadata.auth_status, authExpiresAt: metadata.auth_expires_at, authError: metadata.auth_error, authSyncError: false });
    }
    return true;
  } catch (error) {
    if (!currentAuthStateRequest(request)) return false;
    state.authSyncError[request.id] = true;
    if (String(editState.id) === request.id && request.editRequest === editRequest && !oauthSession && !oauthStarting) editState.authSyncError = true;
    return false;
  } finally {
    if (currentAuthStateRequest(request)) {
      request.checking = false;
      renderOAuth();
      if (active) render();
    }
  }
}

export async function checkEditedOAuth() {
  if (editState.id && editState.authType === "oauth" && !oauthSession && !oauthStarting) await runTest(editState.id);
}

export function cancelOAuthLogin({ consumed = false } = {}) {
  const sessionId = oauthSession?.session_id;
  oauthGeneration += 1;
  resetSaveButton();
  modelsProbing = false;
  const probe = document.getElementById("probeModels");
  if (probe) {
    probe.innerHTML = `<i data-lucide="radar"></i><span>${t("probeModels")}</span>`;
    refreshIcons(probe);
  }
  const probeResult = document.getElementById("probeResult");
  if (probeResult) {
    probeResult.textContent = "";
    probeResult.className = "inline-result hidden";
  }
  oauthSession = null;
  oauthStarting = false;
  oauthParsing = false;
  oauthCompleting = false;
  oauthNotice = null;
  oauthInputRevision += 1;
  clearOAuthPreview();
  const input = document.getElementById("channelOAuthCallback");
  if (input) input.value = "";
  const link = document.getElementById("channelOAuthUrl");
  if (link) {
    link.textContent = "";
    link.removeAttribute?.("href");
  }
  if (sessionId && !consumed) {
    api(`/api/admin/channels/oauth/sessions/${encodeURIComponent(sessionId)}`, { method: "DELETE" }).catch(() => {});
  }
  renderOAuth();
}

function clearOAuthPreview() {
  oauthPreview = null;
  for (const id of ["channelOAuthCode", "channelOAuthState", "channelOAuthRedirect"]) {
    const el = document.getElementById(id);
    if (el) el.textContent = "";
  }
}

export function changeOAuthCallback() {
  oauthInputRevision += 1;
  oauthNotice = null;
  clearOAuthPreview();
  renderOAuth();
}

function oauthSessionReady() {
  if (!oauthSession || oauthSession.status !== "pending") return false;
  if (Date.now() / 1000 >= oauthSession.expires_at) {
    oauthSession.status = "expired";
    oauthNotice = null;
    clearOAuthPreview();
    renderOAuth();
    return false;
  }
  return true;
}

function resetSaveButton() {
  const button = document.getElementById("saveChannelBtn");
  if (button) {
    button.disabled = false;
    button.innerHTML = `<i data-lucide="check"></i><span>${t("saveChannel")}</span>`;
  }
}

export function closeForm() {
  editRequest += 1;
  cancelOAuthLogin();
  document.getElementById("channelModal")?.classList.add("hidden");
}

export function changeCredentialType(form, { resetConnection = true } = {}) {
  cancelOAuthLogin();
  const oauth = usesOAuth(form);
  for (const [name, id] of [
    ["type", "channelProviderField"], ["base_url", "channelBaseUrlField"],
    ["protocol", "channelProtocolField"], ["auth_type", "channelHeaderAuthField"],
    ["models_path", "channelModelsPathField"], ["request_path", "channelRequestPathField"],
    ["key", "channelKeyField"],
  ]) {
    if (form.elements[name]) form.elements[name].disabled = oauth;
    document.getElementById(id)?.classList.toggle("hidden", oauth);
  }
  document.getElementById("channelOAuthProviderField")?.classList.toggle("hidden", !oauth);
  document.getElementById("channelOAuthPanel")?.classList.toggle("hidden", !oauth);
  document.getElementById("probeModels")?.classList.remove("hidden");
  const key = form.elements.key;
  key.required = !oauth && (!editState.id || editState.authType === "oauth");
  key.placeholder = key.required ? "provider api key" : t("keepUnchanged");
  if (oauth) {
    key.value = "";
    for (const [name, value] of Object.entries(OAUTH_CONNECTION)) form.elements[name].value = value;
    form.elements.auth_type.value = "bearer";
    form.elements.models_path.value = "/models";
    form.elements.request_path.value = "/responses";
    rememberChannelDefaults(form);
  } else if (resetConnection && form.elements.type.value === "openai_codex") {
    form.elements.type.value = "openai";
    form.elements.protocol.value = "openai";
    applyChannelDefaults(form, { reset: true });
  }
  renderOAuth();
}

export async function startOAuthLogin() {
  const form = document.getElementById("channelForm");
  if (!usesOAuth(form) || oauthStarting || oauthCompleting) return;
  cancelOAuthLogin();
  const generation = oauthGeneration;
  oauthStarting = true;
  renderOAuth();
  let startedSessionId = null;
  try {
    const result = await api("/api/admin/channels/oauth/sessions", {
      method: "POST", body: JSON.stringify(editState.id ? { channel_id: editState.id } : {}),
    });
    if (generation !== oauthGeneration) {
      if (result.session_id) api(`/api/admin/channels/oauth/sessions/${encodeURIComponent(result.session_id)}`, { method: "DELETE" }).catch(() => {});
      return;
    }
    startedSessionId = result.session_id;
    const uri = new URL(result.authorization_url);
    if (uri.origin !== "https://auth.openai.com" || uri.pathname !== "/oauth/authorize"
      || uri.username || uri.password || uri.hash || result.redirect_uri !== OAUTH_REDIRECT_URI
      || uri.searchParams.get("redirect_uri") !== OAUTH_REDIRECT_URI || !uri.searchParams.get("state")) {
      throw new Error("Invalid authorization URL");
    }
    oauthSession = {
      session_id: result.session_id, status: result.status, expires_at: result.expires_at,
      authorization_url: uri.href,
    };
    document.getElementById("channelOAuthUrl").href = uri.href;
    document.getElementById("channelOAuthUrl").textContent = uri.href;
  } catch {
    if (generation !== oauthGeneration) return;
    if (startedSessionId) api(`/api/admin/channels/oauth/sessions/${encodeURIComponent(startedSessionId)}`, { method: "DELETE" }).catch(() => {});
    oauthSession = { status: "failed" };
  } finally {
    if (generation === oauthGeneration) {
      oauthStarting = false;
      renderOAuth();
    }
  }
}

export async function parseOAuthCallback() {
  const form = document.getElementById("channelForm");
  if (!usesOAuth(form) || oauthParsing || oauthCompleting || !oauthSessionReady()) return;
  const callbackUrl = document.getElementById("channelOAuthCallback")?.value.trim();
  if (!callbackUrl) return;
  const generation = oauthGeneration;
  const revision = oauthInputRevision;
  clearOAuthPreview();
  oauthNotice = null;
  oauthParsing = true;
  renderOAuth();
  try {
    const result = await api(`/api/admin/channels/oauth/sessions/${encodeURIComponent(oauthSession.session_id)}/parse`, {
      method: "POST", body: JSON.stringify({ callback_url: callbackUrl }),
    });
    if (generation !== oauthGeneration || revision !== oauthInputRevision || !oauthSessionReady()) return;
    const expectedState = new URL(oauthSession.authorization_url).searchParams.get("state");
    if (typeof result.code !== "string" || !result.code || result.state !== expectedState
      || result.redirect_uri !== OAUTH_REDIRECT_URI) throw new Error("Invalid callback values");
    oauthPreview = { callback_url: callbackUrl };
    document.getElementById("channelOAuthCode").textContent = result.code;
    document.getElementById("channelOAuthState").textContent = result.state;
    document.getElementById("channelOAuthRedirect").textContent = result.redirect_uri;
  } catch {
    if (generation === oauthGeneration && revision === oauthInputRevision) {
      oauthNotice = { key: "oauthCallbackInvalid", type: "error" };
    }
  } finally {
    if (generation === oauthGeneration) {
      oauthParsing = false;
      renderOAuth();
    }
  }
}

export async function completeOAuthLogin() {
  const form = document.getElementById("channelForm");
  if (!usesOAuth(form) || oauthParsing || oauthCompleting || !oauthSessionReady() || !oauthPreview) return;
  const callbackUrl = document.getElementById("channelOAuthCallback")?.value.trim();
  if (callbackUrl !== oauthPreview.callback_url) {
    changeOAuthCallback();
    return;
  }
  const generation = oauthGeneration;
  const revision = oauthInputRevision;
  oauthNotice = null;
  oauthCompleting = true;
  renderOAuth();
  try {
    const result = await api(`/api/admin/channels/oauth/sessions/${encodeURIComponent(oauthSession.session_id)}/complete`, {
      method: "POST", body: JSON.stringify({ callback_url: callbackUrl }),
    });
    if (generation !== oauthGeneration || !oauthSessionReady()) return;
    if (revision !== oauthInputRevision) {
      oauthSession.status = "failed";
      clearOAuthPreview();
      oauthNotice = { key: "oauthCompleteFailed", type: "error" };
      return;
    }
    oauthSession.status = result.status;
    clearOAuthPreview();
  } catch {
    if (generation === oauthGeneration) {
      oauthSession.status = "failed";
      clearOAuthPreview();
      oauthNotice = { key: "oauthCompleteFailed", type: "error" };
    }
  } finally {
    if (generation === oauthGeneration) {
      oauthCompleting = false;
      renderOAuth();
    }
  }
}

export function oauthSaveFields(form) {
  if (!usesOAuth(form)) return {};
  if (oauthSession?.status === "authorized") {
    if (Date.now() / 1000 < oauthSession.expires_at) return { oauth_session_id: oauthSession.session_id };
    oauthSession.status = "expired";
    renderOAuth();
  }
  if (!oauthSession && !oauthStarting && editState.id && editState.authType === "oauth"
    && ["connected", "temporary_error", "reauth_required", "error"].includes(editState.authStatus)) return {};
  throw new Error(t("oauthLoginRequired"));
}

export function refreshAuthLabels() { renderOAuth(); }

const cooldownKey = (model, channelId) => `${model}\u0000${channelId}`;

function routingEntries(channelId) {
  return Object.values(state.routingState).filter((entry) => entry.channel_id === channelId);
}

function routingLabel(entry) {
  return t(entry.phase === "probe" ? "recoveryProbeBadge" : "coolingDownBadge")
    .replace("{{model}}", entry.model)
    .replace("{{seconds}}", String(entry.remaining_seconds));
}

function sortedRoutingEntries(channelId) {
  const entries = routingEntries(channelId);
  if (!entries.length) return [];
  const order = { cooldown: 0, probe: 1 };
  return entries.sort((a, b) => (order[a.phase] - order[b.phase])
    || (b.remaining_seconds - a.remaining_seconds)
    || a.model.localeCompare(b.model));
}

function hasAnyCooldown() {
  return Object.keys(state.routingState).length > 0;
}

// Keep detecting new cooldowns while healthy, and refresh active cooldowns faster.
const ROUTING_POLL_MS = 5000;
const HEALTHY_ROUTING_POLL_MS = 15000;
let routingTimer = null;
let active = false;
let loadGeneration = 0;

function scheduleRoutingPoll() {
  clearTimeout(routingTimer);
  routingTimer = null;
  if (!active || document.hidden) return;
  const generation = loadGeneration;
  routingTimer = setTimeout(() => {
    if (generation === loadGeneration) return refreshRoutingState();
  }, hasAnyCooldown() ? ROUTING_POLL_MS : HEALTHY_ROUTING_POLL_MS);
  routingTimer?.unref?.();
}

async function refreshRoutingState() {
  if (!active || document.hidden) return;
  const generation = loadGeneration;
  const previousState = JSON.stringify(state.routingState);
  const previousError = state.routingError?.message;
  try {
    const routingState = await api("/api/admin/channels/routing-state");
    if (!active || generation !== loadGeneration) return;
    state.routingState = indexRoutingState(routingState);
    state.routingError = null;
  } catch (error) {
    if (!active || generation !== loadGeneration) return;
    state.routingError = error;
  } finally {
    if (active && generation === loadGeneration) {
      if (previousState !== JSON.stringify(state.routingState)
        || previousError !== state.routingError?.message) render();
      scheduleRoutingPoll();
    }
  }
}

function indexRoutingState(routingState) {
  return Object.fromEntries(
    (routingState?.cooldowns || [])
      .map((entry) => [cooldownKey(entry.model, entry.channel_id), entry]),
  );
}

export function unload() {
  active = false;
  loadGeneration += 1;
  editRequest += 1;
  state.detailChannelId = null;
  clearTimeout(routingTimer);
  routingTimer = null;
  clearTimeout(renderTimer);
  cancelOAuthLogin();
}

document.addEventListener("visibilitychange", () => {
  if (!active) return;
  if (document.hidden) {
    clearTimeout(routingTimer);
    routingTimer = null;
  } else {
    return refreshRoutingState();
  }
});

function orphanRoutingNotices() {
  const known = new Set(state.channels.map((c) => c.id));
  const notices = Object.values(state.routingState)
    .filter((entry) => !known.has(entry.channel_id))
    .map((entry) => escapeHtml(
      `${routingLabel(entry)} · ${t("coolingDownUnknownChannel").replace("{{id}}", String(entry.channel_id))}`,
    ));
  return notices.length
    ? `<div class="inline-result warning">${notices.join("<br>")}</div>`
    : "";
}

/* ---------- modal openers ---------- */
function withForm(fn) {
  const form = document.getElementById("channelForm");
  if (!form) return;
  fn(form);
}

export function buildTariffTemplate(form) {
  const firstModel = parseCsv(form?.elements?.models?.value || "")[0] || "*";
  return {
    [firstModel]: {
      version: "2026-01",
      currency: "USD",
      timezone: "Asia/Shanghai",
      rates: {
        input: 1.5,
        output: 6.0,
        cache_read: 0.3,
        cache_write: 1.875,
      },
      tiers: [
        {
          name: "above_128k",
          min_input_tokens: 128000,
          rates: {
            input: 3.0,
            output: 12.0,
          },
        },
      ],
      periods: [
        {
          name: "off_peak",
          start: "00:00",
          end: "08:00",
          weekdays: ["mon", "tue", "wed", "thu", "fri"],
          rates: {
            input: 0.75,
            output: 3.0,
          },
        },
      ],
    },
  };
}

export function fillTariffTemplate() {
  withForm((form) => {
    if (!form.elements.tariffs) return;
    form.elements.tariffs.value = JSON.stringify(buildTariffTemplate(form), null, 2);
  });
}

export function mergeTariffsIntoExtra(form, extra = {}) {
  const baseExtra = extra && typeof extra === "object" && !Array.isArray(extra) ? { ...extra } : {};
  const tariffsField = form?.elements?.tariffs;
  if (!tariffsField) {
    if (!("tariffs" in baseExtra) && editState.tariffs !== undefined) {
      baseExtra.tariffs = editState.tariffs;
    }
    return baseExtra;
  }
  const raw = String(tariffsField.value ?? "").trim();
  if (!raw) {
    delete baseExtra.tariffs;
    return baseExtra;
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    throw new Error(t("invalidTariffsJson"));
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error(t("invalidTariffsJson"));
  }
  baseExtra.tariffs = parsed;
  return baseExtra;
}

export function openCreate() {
  editRequest += 1;
  editState.id = null;
  editState.authType = "api_key";
  editState.authStatus = null;
  editState.authExpiresAt = null;
  editState.authError = null;
  editState.authSyncError = false;
  editState.tariffs = undefined;
  resetSaveButton();
  withForm((form) => {
    form.reset();
    form.elements.priority.value = "1";
    form.elements.weight.value = "1";
    form.elements.enabled.checked = true;
    if (form.elements.tariffs) form.elements.tariffs.value = "";
    const keyInput = form.elements.key;
    keyInput.value = "";
    keyInput.required = true;
    keyInput.placeholder = "provider api key";
    applyChannelDefaults(form, { reset: true });
    if (form.elements.credential_type) form.elements.credential_type.value = "api_key";
    changeCredentialType(form);
  });
  setTitle(t("addChannelTitle"));
  document.getElementById("probeResult").className = "inline-result hidden";
  document.getElementById("channelModal").classList.remove("hidden");
  refreshIcons(document.getElementById("channelModal"));
}

export async function openEdit(channel) {
  if (!channel) return;
  const request = ++editRequest;
  editState.id = null;
  cancelOAuthLogin();
  document.getElementById("channelModal").classList.add("hidden");
  try {
    channel = await api(`/api/admin/channels/${channel.id}`);
  } catch (error) {
    if (request === editRequest) toast(error.message, "error");
    return;
  }
  if (request !== editRequest) return;
  editState.id = channel.id;
  editState.authType = channel.auth_type || "api_key";
  editState.authStatus = channel.auth_status;
  editState.authExpiresAt = channel.auth_expires_at;
  editState.authError = channel.auth_error;
  editState.authSyncError = false;
  delete state.authSyncError[channel.id];
  const saved = state.channels.find((entry) => entry.id === channel.id);
  if (saved?.auth_type === "oauth" && channel.auth_type === "oauth") {
    Object.assign(saved, { auth_status: channel.auth_status, auth_expires_at: channel.auth_expires_at, auth_error: channel.auth_error });
    if (active) render();
  }
  resetSaveButton();
  const extra = channel.extra || {};
  const { models_path, request_path, auth_type, tariffs, ...restExtra } = extra;
  editState.tariffs = tariffs;
  withForm((form) => {
    form.elements.name.value = channel.name || "";
    form.elements.type.value = channel.type || "openai";
    form.elements.base_url.value = channel.base_url || "";
    form.elements.protocol.value = channel.protocol || "openai";
    const defaults = channelDefaults(form.elements.type.value, form.elements.protocol.value);
    form.elements.auth_type.value = auth_type || defaults.auth_type;
    form.elements.models_path.value = models_path || defaults.models_path;
    form.elements.request_path.value = request_path || defaults.request_path;
    form.elements.priority.value = channel.priority ?? 1;
    form.elements.weight.value = channel.weight ?? 1;
    form.elements.models.value = (channel.models || []).join(", ");
    form.elements.model_mapping.value = channel.model_mapping && Object.keys(channel.model_mapping).length
      ? JSON.stringify(channel.model_mapping, null, 2) : "";
    const hasTariffsField = Boolean(form.elements.tariffs);
    const visibleExtra = hasTariffsField ? restExtra : (tariffs !== undefined ? { ...restExtra, tariffs } : restExtra);
    form.elements.extra.value = Object.keys(visibleExtra).length ? JSON.stringify(visibleExtra, null, 2) : "";
    if (hasTariffsField) {
      form.elements.tariffs.value = tariffs && typeof tariffs === "object" && !Array.isArray(tariffs)
        ? JSON.stringify(tariffs, null, 2) : "";
    }
    form.elements.enabled.checked = channel.enabled !== false;
    const keyInput = form.elements.key;
    keyInput.value = "";
    keyInput.required = false;
    keyInput.placeholder = t("keepUnchanged");
    rememberChannelDefaults(form);
    if (form.elements.credential_type) form.elements.credential_type.value = editState.authType;
    changeCredentialType(form, { resetConnection: false });
  });
  setTitle(`${t("editChannel")} · ${channel.name}`);
  document.getElementById("probeResult").className = "inline-result hidden";
  document.getElementById("channelModal").classList.remove("hidden");
  refreshIcons(document.getElementById("channelModal"));
}

function setTitle(text) {
  const el = document.getElementById("channelModalTitle");
  if (el) el.textContent = text;
}

export async function load() {
  const container = document.getElementById("channels");
  const generation = ++loadGeneration;
  active = true;
  clearTimeout(routingTimer);
  routingTimer = null;
  skeletonCards(container, 3);
  let routingError = null;
  try {
    const [channels, routingState] = await Promise.all([
      api("/api/admin/channels"),
      api("/api/admin/channels/routing-state").catch((error) => {
        routingError = error;
        return null;
      }),
    ]);
    if (!active || generation !== loadGeneration) return;
    state.channels = channels;
    state.quota = {};
    state.authSyncError = {};
    state.routingState = indexRoutingState(routingState);
    state.routingError = routingError;
    render();
    void loadQuota();
  } catch (e) {
    if (!active || generation !== loadGeneration) return;
    container.innerHTML = `<div class="empty-state"><i data-lucide="alert-circle"></i><h3>${escapeHtml(e.message)}</h3></div>`;
    refreshIcons(container);
  } finally {
    if (active && generation === loadGeneration) scheduleRoutingPoll();
  }
}

const QUOTA_FRESH_MS = 90_000;

function isOpenCodeUsageChannel(c) {
  if (c.type !== "opencode" || c.auth_type !== "api_key" || typeof c.base_url !== "string") return false;
  if (/[\s\u001c-\u001f?#]/u.test(c.base_url)) return false;
  const parts = c.base_url.match(/^https:\/\/([^/]+)(\/.*)$/i);
  return !!parts && /^opencode\.ai(?::(?:0*443)?)?$/i.test(parts[1]) &&
    ["/zen/go/v1", "/zen/go/v1/"].includes(parts[2]);
}

function isCommandGoatUsageChannel(c) {
  if (c.type !== "command" || c.auth_type !== "api_key" || typeof c.base_url !== "string") return false;
  const normalized = c.base_url.replace(/^[\u0000-\u0020]+/, "").replace(/[\t\n\r]/g, "");
  const origin = normalized.match(/^https:\/\/([^/?#]*)(?:[/?#]|$)/i);
  return !!origin && /^api\.commandcode\.ai(?::(?:0*443)?)?$/i.test(origin[1]);
}

function hasUsagePanel(c) {
  if (c.auth_type === "oauth") return true;
  if (isOpenCodeUsageChannel(c)) return true;
  if (isCommandGoatUsageChannel(c)) return true;
  if (c.type !== "zhipu" || c.auth_type !== "api_key") return false;
  try {
    const url = new URL(c.base_url);
    return url.protocol === "https:" &&
      ["open.bigmodel.cn", "api.z.ai"].includes(url.hostname) &&
      (!url.port || url.port === "443") && !url.username && !url.password;
  } catch {
    return false;
  }
}

async function loadQuota(forceId = null) {
  const generation = loadGeneration;
  const targets = state.channels.filter((c) => {
    if (!hasUsagePanel(c) || (forceId && String(c.id) !== String(forceId))) return false;
    const cached = state.quota[c.id];
    return !cached?.loading && (forceId || !cached?.fetchedAt || Date.now() - cached.fetchedAt >= QUOTA_FRESH_MS);
  });
  if (!active || !targets.length) return;
  for (const c of targets) state.quota[c.id] = { ...state.quota[c.id], loading: true };
  render();
  await Promise.all(targets.map(async (c) => {
    try {
      const data = await api(`/api/admin/channels/${c.id}/oauth/usage${forceId ? "?refresh=1" : ""}`);
      if (!active || generation !== loadGeneration) return;
      if (typeof data.channel_enabled === "boolean") c.enabled = data.channel_enabled;
      state.quota[c.id] = { loading: false, data, fetchedAt: Date.now() };
    } catch (error) {
      if (!active || generation !== loadGeneration) return;
      // 404 = this server build predates quota reporting; hide the block instead of nagging.
      state.quota[c.id] = { loading: false, error, unsupported: error?.status === 404 };
    }
    // Render each settled channel independently; a slow request must not block its peers.
    if (active && generation === loadGeneration) render();
  }));
}

function quotaTone(percent) {
  if (percent == null) return "";
  if (percent >= 90) return "danger";
  if (percent >= 60) return "warn";
  return "ok";
}

function fmtDuration(ms) {
  const minutes = Math.max(0, Math.round(ms / 60000));
  if (minutes < 60) return `${minutes}${t("oauthUnitM")}`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) {
    return minutes % 60 ? `${hours}${t("oauthUnitH")} ${minutes % 60}${t("oauthUnitM")}` : `${hours}${t("oauthUnitH")}`;
  }
  return `${Math.round(hours / 24)}${t("oauthUnitD")}`;
}

function openCodeUsd(value) {
  if (typeof value !== "string" || !/^-?[0-9]+$/.test(value)) return null;
  const negative = value.startsWith("-");
  const digits = value.replace(/^-/, "").replace(/^0+(?=\d)/, "").padStart(9, "0");
  const whole = digits.slice(0, -8);
  const fraction = digits.slice(-8).replace(/0+$/, "").padEnd(2, "0");
  const sign = negative && /[1-9]/.test(digits) ? "-" : "";
  return `${sign}$${whole}.${fraction}`;
}

function openCodeDate(seconds) {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds <= 0) return null;
  const date = new Date(seconds * 1000);
  return Number.isNaN(date.getTime()) ? null : date.toLocaleString();
}

function renderOpenCodeBlock(c) {
  const q = state.quota[c.id];
  if (q?.unsupported || !q) return "";
  if (q.loading) return `<div class="oauth-block"><span class="muted text-sm">${t("oauthQuotaLoading")}</span></div>`;
  if (q.error) return `<div class="oauth-block"><span class="oauth-quota-error">${t("openCodeFetchFailed")}</span>
    <button class="oauth-quota-retry" data-channel-quota-refresh="${c.id}">${t("oauthRetry")}</button></div>`;
  const d = q.data;
  const info = d?.opencode;
  if (!info) return "";
  const meta = (label, value) => `<div class="opencode-meta"><span class="muted">${escapeHtml(label)}:</span> ${escapeHtml(value)}</div>`;
  const sourceState = (source) => t({
    unauthorized: "openCodeUnauthorized", forbidden: "openCodeForbidden",
    unavailable: "openCodeUnavailable", invalid_response: "openCodeUnavailable", error: "openCodeUnavailable",
  }[source] || "openCodeUnknown");
  const subscription = info.sources?.subscription === "ok" ? info.subscription : null;
  let subscriptionHtml;
  if (info.sources?.subscription !== "ok") {
    subscriptionHtml = meta(t("openCodeSubscription"), sourceState(info.sources?.subscription));
  } else {
    const inactiveStatus = subscription === null ? "oauthNoSubscription"
      : subscription?.access === null ? "openCodeNoPaidAccess" : "openCodeUnknown";
    const status = t({ active: "openCodeActive", pending: "openCodePending", expired: "openCodeExpired", inactive: inactiveStatus }[d.subscription_status] || "openCodeUnknown");
    subscriptionHtml = meta(t("openCodeSubscription"), `${subscription?.product || "Go"} · ${status}`);
    const endsAt = openCodeDate(subscription?.access?.ends_at);
    if (endsAt) subscriptionHtml += meta(t("openCodePaidUntil"), endsAt);
    if (typeof subscription?.use_balance === "boolean") {
      subscriptionHtml += meta(t("openCodeExtraUsage"), t(subscription.use_balance ? "openCodeOn" : "openCodeOff"));
    }
  }
  const usageOk = info.sources?.usage === "ok";
  const windows = [["five_hour", "oauthQuota5h"], ["weekly", "oauthQuotaWeek"], ["monthly", "openCodeMonthly"]];
  const windowHtml = windows.map(([key, label]) => {
    const win = usageOk ? info.usage?.[key] : null;
    const allowance = subscription?.access?.[key];
    const percent = win?.used_percent;
    const knownPercent = typeof percent === "number" && Number.isFinite(percent) && percent >= 0 && percent <= 100;
    const reset = openCodeDate(usageOk ? win?.reset_at : allowance?.reset_at);
    let row;
    if (knownPercent) {
      row = `<div class="quota-row"><span class="quota-label">${t(label)}</span>
        <div class="quota-bar"><div class="quota-fill ${quotaTone(percent)}" style="width:${percent}%"></div></div>
        <span class="quota-val">${Math.round(percent)}%</span></div>`;
    } else {
      const used = openCodeUsd(allowance?.used_microcents);
      const limit = openCodeUsd(allowance?.limit_microcents);
      row = meta(t(label), used !== null && limit !== null ? `${used} / ${limit}` : t("openCodeUnknown"));
    }
    if (reset) row += `<div class="opencode-meta muted">${t("openCodeResetsAt")}: ${escapeHtml(reset)}</div>`;
    return row;
  }).join("");
  const usageState = usageOk ? "" : meta(t("openCodeUsage"), sourceState(info.sources?.usage));
  const available = info.sources?.billing === "ok" ? openCodeUsd(info.billing?.available_microcents) : null;
  const billingHtml = meta(t("openCodeBalance"), info.sources?.billing === "ok" ? available ?? t("openCodeUnknown") : sourceState(info.sources?.billing));
  return `<div class="oauth-block opencode-block">${subscriptionHtml}${usageState}
    <div class="quota-rows">${windowHtml}</div>${billingHtml}
    <div class="quota-foot">${d.limit_reached === true ? `<span class="quota-limited">${t("openCodeLimitReached")}</span>` : ""}
      <button class="icon-btn" data-channel-quota-refresh="${c.id}" title="${t("oauthQuotaRefresh")}" aria-label="${t("oauthQuotaRefresh")}"><i data-lucide="refresh-cw"></i></button>
    </div></div>`;
}

function renderCommandGoatBlock(c) {
  const q = state.quota[c.id];
  if (q?.unsupported || !q) return "";
  if (q.loading) return `<div class="oauth-block"><span class="muted text-sm">${t("oauthQuotaLoading")}</span></div>`;
  if (q.error) return `<div class="oauth-block"><span class="oauth-quota-error">${t("commandGoatFetchFailed")}</span>
    <button class="oauth-quota-retry" data-channel-quota-refresh="${c.id}">${t("oauthRetry")}</button></div>`;
  const d = q.data;
  const info = d?.command_goat;
  if (!info) return "";
  const meta = (label, value) => `<div class="command-goat-meta"><span class="muted">${escapeHtml(label)}:</span> ${escapeHtml(value)}</div>`;
  const number = (value) => typeof value === "number" && Number.isFinite(value) ? value : null;
  const credits = (value) => number(value) === null ? t("commandGoatUnknown") : `${value} credits`;
  const subscription = info.subscription;
  const rawStatus = subscription?.status ?? d.subscription_status;
  const statuses = {
    active: "commandGoatActive", trialing: "commandGoatTrialing", past_due: "commandGoatPastDue",
    canceled: "commandGoatCanceled", unpaid: "commandGoatUnpaid", inactive: "oauthNoSubscription",
  };
  const status = Object.prototype.hasOwnProperty.call(statuses, rawStatus) ? t(statuses[rawStatus])
    : typeof rawStatus === "string" && rawStatus ? rawStatus : t("commandGoatUnknown");
  let subscriptionHtml = meta(t("commandGoatSubscription"), subscription?.plan_id ? `${subscription.plan_id} · ${status}` : status);
  const end = typeof subscription?.current_period_end === "string" ? Date.parse(subscription.current_period_end) : NaN;
  if (Number.isFinite(end) && end > 0) subscriptionHtml += meta(t("commandGoatPeriodEnd"), new Date(end).toLocaleString());
  if (subscription?.cancel_at_period_end === true) subscriptionHtml += `<div class="command-goat-meta muted">${t("commandGoatCancellationScheduled")}</div>`;
  const balances = [["monthly_remaining", "commandGoatMonthly"], ["purchased_remaining", "commandGoatPurchased"], ["free_remaining", "commandGoatFree"]]
    .map(([key, label]) => meta(t(label), credits(info.credits?.[key]))).join("");
  const windows = [["five_hour", "oauthQuota5h"], ["weekly", "oauthQuotaWeek"]].map(([key, label]) => {
    const win = info[key];
    const used = number(win?.used);
    const cap = number(win?.cap);
    let row = meta(t(label), cap !== null && cap > 0
      ? `${used ?? t("commandGoatUnknown")} / ${cap} credits` : `${credits(win?.used)} · ${t("commandGoatCapUnknown")}`);
    if (used !== null && used >= 0 && cap !== null && cap > 0) {
      const percent = Math.min(used / cap, 1) * 100;
      row += `<div class="quota-row"><span class="quota-label">${t("commandGoatUsed")}</span>
        <div class="quota-bar"><div class="quota-fill ${quotaTone(percent)}" style="width:${percent}%"></div></div>
        <span class="quota-val">${Math.round(percent * 100) / 100}%</span></div>`;
    }
    const reset = number(win?.reset_at);
    const date = reset !== null && reset > 0 ? new Date(reset * 1000) : null;
    if (date && !Number.isNaN(date.getTime())) row += meta(t("commandGoatResetsAt"), date.toLocaleString());
    return row;
  }).join("");
  const limited = d.limit_reached === true || info.five_hour?.exceeded === true || info.weekly?.exceeded === true;
  return `<div class="oauth-block command-goat-block">${subscriptionHtml}${balances}
    <div class="quota-rows">${windows}</div>
    <div class="quota-foot">${limited ? `<span class="quota-limited">${t("commandGoatLimitReached")}</span>` : ""}
      <button class="icon-btn" data-channel-quota-refresh="${c.id}" title="${t("oauthQuotaRefresh")}" aria-label="${t("oauthQuotaRefresh")}"><i data-lucide="refresh-cw"></i></button>
    </div></div>`;
}

function renderOAuthBlock(c) {
  if (isOpenCodeUsageChannel(c)) return renderOpenCodeBlock(c);
  if (isCommandGoatUsageChannel(c)) return renderCommandGoatBlock(c);
  const expiry = Number(c.auth_expires_at);
  let head = "";
  if (c.auth_type === "oauth" && expiry > 0 && Number.isFinite(expiry)) {
    const leftMs = expiry * 1000 - Date.now();
    const full = new Date(expiry * 1000).toLocaleString();
    const label = leftMs <= 0 ? t("oauthTokenExpired") : `${fmtDuration(leftMs)} ${t("oauthExpiresSuffix")}`;
    head = `<span class="oauth-expiry${leftMs < 3600000 ? " danger" : ""}" title="${t("oauthExpiry")}: ${full}">${escapeHtml(label)}</span>`;
  }
  const errorText = c.auth_error ? `<span class="oauth-quota-error">${escapeHtml(c.auth_error)}</span>` : "";
  const q = state.quota[c.id];
  let quotaHtml = "";
  if (q?.loading) {
    quotaHtml = `<span class="muted text-sm">${t("oauthQuotaLoading")}</span>`;
  } else if (q?.unsupported) {
    quotaHtml = "";
  } else if (q?.error) {
    quotaHtml = `<span class="oauth-quota-error">${t("oauthQuotaFailed")}</span>
      <button class="oauth-quota-retry" data-channel-quota-refresh="${c.id}">${t("oauthRetry")}</button>`;
  } else if (q?.data?.subscription_status === "inactive") {
    quotaHtml = `<div class="quota-foot">
      <span class="muted text-sm">${t("oauthNoSubscription")}</span>
      <button class="icon-btn" data-channel-quota-refresh="${c.id}" title="${t("oauthQuotaRefresh")}" aria-label="${t("oauthQuotaRefresh")}">
        <i data-lucide="refresh-cw"></i>
      </button>
    </div>`;
  } else if (q?.data) {
    const d = q.data;
    const row = (label, win) => {
      const pct = win?.used_percent ?? 0;
      const resetTitle = win?.reset_after_seconds != null
        ? `${t("oauthResetsIn")} ${fmtDuration(win.reset_after_seconds * 1000)}` : "";
      return `<div class="quota-row" title="${escapeHtml(resetTitle)}">
        <span class="quota-label">${escapeHtml(label)}</span>
        <div class="quota-bar"><div class="quota-fill ${quotaTone(win?.used_percent)}" style="width:${Math.min(100, pct)}%"></div></div>
        <span class="quota-val">${pct}%</span>
      </div>`;
    };
    const limited = d.limit_reached
      ? `<span class="quota-limited">${t("oauthLimitReached")}${d.primary?.reset_after_seconds != null ? ` · ${t("oauthResetsIn")} ${fmtDuration(d.primary.reset_after_seconds * 1000)}` : ""}</span>`
      : "";
    quotaHtml = `<div class="quota-rows">
      ${row(t("oauthQuota5h"), d.primary)}
      ${row(t("oauthQuotaWeek"), d.secondary)}
      <div class="quota-foot">
        ${limited}
        <span class="muted text-sm">${escapeHtml(d.plan || "")}</span>
        <button class="icon-btn" data-channel-quota-refresh="${c.id}" title="${t("oauthQuotaRefresh")}" aria-label="${t("oauthQuotaRefresh")}">
          <i data-lucide="refresh-cw"></i>
        </button>
      </div>
    </div>`;
  }
  if (!head && !errorText && !quotaHtml) return "";
  return `<div class="oauth-block">${head}${errorText}${quotaHtml}</div>`;
}

export function render() {
  const container = document.getElementById("channels");
  const activeEl = document.activeElement;
  const restoreSearchFocus = activeEl?.id === "chSearch";
  const selectionStart = restoreSearchFocus ? activeEl.selectionStart : null;
  const selectionEnd = restoreSearchFocus ? activeEl.selectionEnd : null;
  const providers = Array.from(new Set(state.channels.map((c) => c.type))).sort();
  const filtered = state.channels.filter((c) => {
    if (state.filter.q) {
      const q = state.filter.q.toLowerCase();
      const hit =
        c.name?.toLowerCase().includes(q) ||
        c.type?.toLowerCase().includes(q) ||
        (c.models || []).some((m) => String(m).toLowerCase().includes(q));
      if (!hit) return false;
    }
    if (state.filter.provider && c.type !== state.filter.provider) return false;
    if (state.filter.status === "enabled" && !c.enabled) return false;
    if (state.filter.status === "disabled" && c.enabled) return false;
    return true;
  });

  container.innerHTML = `
    <div class="section-head">
      <div>
        <h2>${t("channels")}</h2>
        <p>${t("channelsDescription")}</p>
      </div>
      <div class="actions">
        <button class="btn-secondary" id="refreshChannelsData"><i data-lucide="refresh-cw"></i>${t("refresh")}</button>
        <button class="btn-primary" id="openChannelModalBtn"><i data-lucide="plus"></i>${t("addChannel")}</button>
      </div>
    </div>

    ${state.routingError ? `<div class="inline-result error">${escapeHtml(t("routingStateUnavailable"))} · ${escapeHtml(state.routingError.message)}</div>` : ""}
    ${orphanRoutingNotices()}

    <div class="toolbar">
      <div class="search-box" style="display:flex">
        <i data-lucide="search"></i>
        <input id="chSearch" placeholder="${t("searchPlaceholder") || "搜索名称/Provider/模型..."}" value="${escapeHtml(state.filter.q)}">
      </div>
      <select class="select" id="chFilterProvider">
        <option value="">${t("allProviders") || "All providers"}</option>
        ${providers.map((p) => `<option value="${escapeHtml(p)}" ${state.filter.provider === p ? "selected" : ""}>${escapeHtml(p)}</option>`).join("")}
      </select>
      <select class="select" id="chFilterStatus">
        <option value="">${t("allStatus") || "All status"}</option>
        <option value="enabled" ${state.filter.status === "enabled" ? "selected" : ""}>${t("enable")}</option>
        <option value="disabled" ${state.filter.status === "disabled" ? "selected" : ""}>${t("disable")}</option>
      </select>
      <div class="spacer"></div>
      <span class="muted text-sm">${filtered.length} / ${state.channels.length}</span>
    </div>

    <div id="channelTestResult" class="inline-result hidden"></div>

    ${filtered.length === 0
      ? `<div class="empty-state"><i data-lucide="layers"></i><h3>${t("noChannels") || "暂无渠道"}</h3><p>${t("noChannelsHint") || "点击右上角新增一个渠道"}</p></div>`
      : `<div class="table-wrap channels-table-wrap"><div class="table-scroll"><table class="channels-table">
          <thead><tr>
            <th>${escapeHtml(t("channelCol"))}</th>
            <th>${escapeHtml(t("statusCol"))}</th>
            <th>${escapeHtml(t("quotaCol"))}</th>
            <th>${escapeHtml(t("modelsCol"))}</th>
            <th>${escapeHtml(t("trafficCol"))}</th>
            <th class="col-num">${escapeHtml(t("priorityCol"))}</th>
            <th class="col-actions">${escapeHtml(t("actionsCol"))}</th>
          </tr></thead>
          <tbody>${filtered.map(renderRow).join("")}</tbody>
        </table></div></div>`}
    ${renderDetailModal()}
  `;

  bindToolbar();
  if (restoreSearchFocus) {
    const search = document.getElementById("chSearch");
    if (search) {
      search.focus?.();
      if (typeof selectionStart === "number" && typeof selectionEnd === "number" && typeof search.setSelectionRange === "function") {
        search.setSelectionRange(selectionStart, selectionEnd);
      }
    }
  }
  refreshIcons(container);
}

function tariffSummary(c) {
  const tariffs = c?.extra?.tariffs;
  if (!tariffs || typeof tariffs !== "object" || Array.isArray(tariffs)) {
    return { configured: false, count: 0 };
  }
  const count = Object.keys(tariffs).length;
  return { configured: count > 0, count };
}

function renderRow(c) {
  const total = c.total_requests || 0;
  const succ = c.success_requests || 0;
  const fail = c.failed_requests || 0;
  const rate = total ? Math.round((succ / total) * 100) : 0;
  const succW = total ? (succ / total) * 100 : 0;
  const failW = total ? (fail / total) * 100 : 0;
  const allModels = c.models || [];
  const modelTitle = allModels.length
    ? allModels.slice(0, 3).join(", ") + (allModels.length > 3 ? ` … (+${allModels.length - 3})` : "")
    : "";
  const modelsLabel = String(t("modelsCount") || "{{count}} models").replace("{{count}}", String(allModels.length));
  const test = state.testResult[c.id];
  const menuOpen = state.openMenu === c.id;
  const auth = savedOAuthState(c.auth_status, state.authSyncError[c.id]);
  const reauthRequired = c.auth_type === "oauth" && c.auth_status === "reauth_required";
  const editLabel = t(reauthRequired ? "oauthSignInAgain" : "edit");
  const testLabel = t(c.auth_type === "oauth" ? "oauthCheck" : "test");
  const tariff = tariffSummary(c);
  const quotaHtml = hasUsagePanel(c) ? renderOAuthBlock(c) : "";

  return `
    <tr class="channel-row${c.enabled ? "" : " disabled"}${menuOpen ? " menu-open" : ""}">
      <td class="ch-col-name">
        <div class="ch-name-row">
          <span class="status-dot ${c.enabled ? "on" : ""}"></span>
          <button type="button" class="ch-name-btn" data-channel-detail="${c.id}" title="${escapeHtml(c.name)}">${escapeHtml(c.name)}</button>
          <span class="ch-id">#${c.id}</span>
        </div>
        <div class="ch-sub-meta">
          ${badge(c.type, "accent")}
          ${c.protocol ? `<span class="ch-proto">${escapeHtml(c.protocol)}</span>` : ""}
          ${c.auth_type === "oauth" ? badge("ChatGPT OAuth", "accent") : ""}
          ${tariff.configured ? badge(t("tariffsBadge"), "info") : ""}
        </div>
        ${test ? `<div class="inline-result ch-row-test ${test.ok ? "success" : "error"}">${escapeHtml(test.message)}</div>` : ""}
      </td>
      <td class="ch-col-status">
        <div class="ch-status-stack">
          ${statusBadge(c.enabled)}
          ${c.auth_type === "oauth" ? badge(t(auth.key), auth.type === "error" ? "danger" : auth.type) : ""}
        </div>
      </td>
      <td class="ch-col-quota">${quotaHtml || '<span class="muted">—</span>'}</td>
      <td class="ch-col-models">
        <div class="chips">
          <button type="button" class="ch-models-btn" data-channel-detail="${c.id}" title="${escapeHtml(modelTitle)}">
            ${escapeHtml(modelsLabel)}
          </button>
        </div>
      </td>
      <td class="ch-col-traffic">
        <div class="ch-traffic-meta">
          <span class="mono">${total}</span>
          <span class="muted">·</span>
          <span class="mono">${rate}%</span>
        </div>
        <div class="bar-mini">
          <div class="seg-success" style="width:${succW}%"></div>
          <div class="seg-failed" style="width:${failW}%"></div>
        </div>
      </td>
      <td class="ch-col-priority col-num"><span class="mono">P${c.priority ?? 0}</span></td>
      <td class="ch-col-actions col-actions">
        <div class="ch-row-actions">
          <button type="button" class="btn-secondary btn-sm ch-action-btn" data-channel-test="${c.id}" title="${escapeHtml(testLabel)}" aria-label="${escapeHtml(testLabel)}">
            <i data-lucide="activity"></i><span>${escapeHtml(testLabel)}</span>
          </button>
          <button type="button" class="btn-secondary btn-sm ch-action-btn" data-channel-edit="${c.id}" title="${escapeHtml(editLabel)}" aria-label="${escapeHtml(editLabel)}">
            <i data-lucide="${reauthRequired ? "log-in" : "pencil"}"></i><span>${escapeHtml(editLabel)}</span>
          </button>
          <div class="dropdown">
            <button type="button" class="dropdown-trigger" data-channel-menu="${c.id}" aria-label="${escapeHtml(t("actionsCol"))}">
              <i data-lucide="more-vertical"></i>
            </button>
            <div class="dropdown-menu ${menuOpen ? "" : "hidden"}" data-menu-for="${c.id}">
              <button type="button" class="dropdown-item" data-channel-detail="${c.id}">
                <i data-lucide="info"></i>${escapeHtml(t("details"))}
              </button>
              <button type="button" class="dropdown-item" data-channel-probe="${c.id}">
                <i data-lucide="radar"></i>${t("probeModels")}
              </button>
              <button type="button" class="dropdown-item" data-channel-toggle="${c.id}" data-enabled="${c.enabled}">
                <i data-lucide="${c.enabled ? "pause" : "play"}"></i>${c.enabled ? t("disable") : t("enable")}
              </button>
              <div class="dropdown-divider"></div>
              <button type="button" class="dropdown-item danger" data-channel-delete="${c.id}">
                <i data-lucide="trash-2"></i>${t("delete")}
              </button>
            </div>
          </div>
        </div>
      </td>
    </tr>`;
}

function renderDetailModal() {
  if (state.detailChannelId === null) return "";
  const c = state.channels.find((entry) => String(entry.id) === String(state.detailChannelId));
  if (!c) return "";
  const total = c.total_requests || 0;
  const succ = c.success_requests || 0;
  const fail = c.failed_requests || 0;
  const rate = total ? Math.round((succ / total) * 100) : 0;
  const succW = total ? (succ / total) * 100 : 0;
  const failW = total ? (fail / total) * 100 : 0;
  const allModels = c.models || [];
  const coolingEntries = sortedRoutingEntries(c.id);
  const coolingByModel = new Map(coolingEntries.map((entry) => [entry.model, entry]));
  const healthyModels = allModels.filter((m) => !coolingByModel.has(m));
  const totalModelsCount = coolingEntries.length + healthyModels.length;
  const coolingCountLabel = String(t("coolingModelsCount") || "{{count}} cooling").replace("{{count}}", String(coolingEntries.length));
  const test = state.testResult[c.id];
  const auth = savedOAuthState(c.auth_status, state.authSyncError[c.id]);
  const authSummary = c.auth_type === "oauth"
    ? `ChatGPT OAuth · ${t(auth.key)}`
    : (c.auth_type && c.auth_type !== "api_key" ? c.auth_type : t("apiKeyAuth"));
  const tariff = tariffSummary(c);
  const tariffLabel = tariff.configured
    ? `${t("tariffsConfigured")} (${tariff.count})`
    : t("tariffsNotConfigured");
  const metrics = Array.isArray(t("metrics")) ? t("metrics") : ["Requests", "Success", "Failed"];
  const reauthRequired = c.auth_type === "oauth" && c.auth_status === "reauth_required";

  const modelItems = [
    ...coolingEntries.map((entry) => {
      const isProbe = entry.phase === "probe";
      const type = isProbe ? "info" : "warning";
      const icon = isProbe ? "radar" : "hourglass";
      const shortState = isProbe
        ? t("recoveryProbeShort")
        : String(t("coolingDownShort") || "Cooling · {{seconds}}s").replace("{{seconds}}", String(entry.remaining_seconds));
      return `<div class="ch-model-item ${isProbe ? "probing" : "cooling"}" title="${escapeHtml(t("coolingDownHint"))}">
        <span class="ch-model-name"><i data-lucide="${icon}"></i>${escapeHtml(entry.model)}</span>
        <span class="badge ${type} cooldown-badge">${escapeHtml(shortState)}</span>
      </div>`;
    }),
    ...healthyModels.map((m) => `<div class="ch-model-item healthy">
      <span class="ch-model-name">${escapeHtml(m)}</span>
      <span class="ch-model-state muted">${escapeHtml(t("modelHealthy"))}</span>
    </div>`),
  ];

  return `
    <div class="modal channel-detail-modal" role="dialog" aria-modal="true" aria-labelledby="channelDetailTitle">
      <div class="modal-backdrop" data-channel-detail-close></div>
      <div class="modal-panel channel-detail-panel">
        <header class="modal-head">
          <div class="ch-detail-title">
            <span class="status-dot ${c.enabled ? "on" : ""}"></span>
            <h2 id="channelDetailTitle">${escapeHtml(c.name)}</h2>
            <span class="ch-id">#${c.id}</span>
            ${statusBadge(c.enabled)}
          </div>
          <button type="button" class="icon-btn" data-channel-detail-close aria-label="${escapeHtml(t("close"))}">
            <i data-lucide="x"></i>
          </button>
        </header>
        <div class="ch-detail-body">
          <div class="ch-detail-meta-grid">
            <div class="ch-detail-kv">
              <span class="ch-detail-k">${escapeHtml(t("provider"))}</span>
              <span class="ch-detail-v">${escapeHtml(c.type || "—")}</span>
            </div>
            <div class="ch-detail-kv">
              <span class="ch-detail-k">${escapeHtml(t("protocol"))}</span>
              <span class="ch-detail-v">${escapeHtml(c.protocol || "—")}</span>
            </div>
            <div class="ch-detail-kv">
              <span class="ch-detail-k">${escapeHtml(t("authType"))}</span>
              <span class="ch-detail-v">${escapeHtml(authSummary)}</span>
            </div>
            <div class="ch-detail-kv">
              <span class="ch-detail-k">${escapeHtml(t("priority"))}</span>
              <span class="ch-detail-v">P${c.priority ?? 0}</span>
            </div>
            <div class="ch-detail-kv">
              <span class="ch-detail-k">${escapeHtml(t("tariffsStatus"))}</span>
              <span class="ch-detail-v">${escapeHtml(tariffLabel)}</span>
            </div>
          </div>

          <div class="ch-detail-section">
            <div class="ch-detail-section-label">${escapeHtml(t("upstreamBaseUrl"))}</div>
            <div class="ch-detail-url-row">
              <code class="ch-detail-url">${escapeHtml(c.base_url || "—")}</code>
              ${c.base_url ? `<button type="button" class="btn-secondary btn-sm" data-copy-value="${escapeHtml(c.base_url)}"><i data-lucide="copy"></i>${escapeHtml(t("copy"))}</button>` : ""}
            </div>
          </div>

          <div class="ch-detail-section">
            <div class="ch-detail-section-head">
              <div class="ch-detail-section-label">
                ${escapeHtml(t("modelsAndCooldown"))} (${totalModelsCount})
                ${coolingEntries.length ? `<span class="badge warning ch-cooling-count">${escapeHtml(coolingCountLabel)}</span>` : ""}
              </div>
              ${coolingEntries.length ? `<button type="button" class="btn-secondary btn-tiny" data-channel-cooldown-reset="${c.id}" title="${escapeHtml(t("resetCooldownHint"))}"><i data-lucide="zap"></i>${escapeHtml(t("resetCooldown"))}</button>` : ""}
            </div>
            <div class="ch-detail-model-list">
              ${modelItems.length ? modelItems.join("") : `<span class="muted text-sm">—</span>`}
            </div>
          </div>

          ${hasUsagePanel(c) ? `
            <div class="ch-detail-section">
              <div class="ch-detail-section-label">${escapeHtml(t("quotaDetails"))}</div>
              ${renderOAuthBlock(c)}
            </div>` : ""}

          ${test ? `<div class="inline-result ${test.ok ? "success" : "error"}">${escapeHtml(test.message)}</div>` : ""}

          <div class="ch-detail-section">
            <div class="ch-detail-section-label">${escapeHtml(t("requestStats"))}</div>
            <div class="ch-detail-stats">
              <div class="stat-mini">
                <span class="lbl">${escapeHtml(metrics[0])}</span>
                <span class="val">${total}</span>
              </div>
              <div class="stat-mini">
                <span class="lbl">${escapeHtml(metrics[1])}</span>
                <span class="val">${succ}</span>
              </div>
              <div class="stat-mini">
                <span class="lbl">${escapeHtml(metrics[2])}</span>
                <span class="val">${fail}</span>
              </div>
              <div class="stat-mini">
                <span class="lbl">${escapeHtml(t("successRate") || "Success")}</span>
                <span class="val">${rate}%</span>
              </div>
            </div>
            <div class="bar-mini">
              <div class="seg-success" style="width:${succW}%"></div>
              <div class="seg-failed" style="width:${failW}%"></div>
            </div>
          </div>
        </div>
        <footer class="modal-actions">
          <button type="button" class="btn-secondary" data-channel-edit="${c.id}">
            <i data-lucide="${reauthRequired ? "log-in" : "pencil"}"></i>${escapeHtml(t(reauthRequired ? "oauthSignInAgain" : "edit"))}
          </button>
          <button type="button" class="btn-secondary" data-channel-test="${c.id}">
            <i data-lucide="activity"></i>${escapeHtml(t(c.auth_type === "oauth" ? "oauthCheck" : "chatTestConnection"))}
          </button>
          <button type="button" class="btn-secondary" data-channel-probe="${c.id}">
            <i data-lucide="radar"></i>${escapeHtml(t("probeModels"))}
          </button>
          <button type="button" class="btn-primary" data-channel-detail-close>
            ${escapeHtml(t("close"))}
          </button>
        </footer>
      </div>
    </div>`;
}

function bindToolbar() {
  const search = document.getElementById("chSearch");
  search?.addEventListener("input", (e) => { state.filter.q = e.target.value; debouncedRender(); });
  document.getElementById("chFilterProvider")?.addEventListener("change", (e) => { state.filter.provider = e.target.value; render(); });
  document.getElementById("chFilterStatus")?.addEventListener("change", (e) => { state.filter.status = e.target.value; render(); });
  document.getElementById("refreshChannelsData")?.addEventListener("click", () => load());
  document.getElementById("openChannelModalBtn")?.addEventListener("click", openCreate);
}

let renderTimer;
function debouncedRender() {
  clearTimeout(renderTimer);
  renderTimer = setTimeout(render, 200);
}

export async function onClick(target) {
  const detailBtn = target.closest?.("[data-channel-detail]") || (target.dataset?.channelDetail ? target : null);
  const detailId = detailBtn?.dataset.channelDetail;
  if (detailId) {
    state.openMenu = null;
    state.detailChannelId = Number(detailId);
    render();
    return true;
  }

  if (target.closest?.("[data-channel-detail-close]") || target.dataset?.channelDetailClose !== undefined) {
    state.detailChannelId = null;
    render();
    return true;
  }

  // toggle dropdown menu
  const menuTrigger = target.closest("[data-channel-menu]");
  if (menuTrigger) {
    const id = Number(menuTrigger.dataset.channelMenu);
    state.openMenu = state.openMenu === id ? null : id;
    render();
    return true;
  }

  const resetCooldown = target.closest("[data-channel-cooldown-reset]")?.dataset.channelCooldownReset;
  if (resetCooldown) {
    await resetChannelCooldown(resetCooldown);
    return true;
  }

  const quotaRefresh = target.closest("[data-channel-quota-refresh]")?.dataset.channelQuotaRefresh;
  if (quotaRefresh) {
    await loadQuota(quotaRefresh);
    return true;
  }

  const testBtn = target.closest?.("[data-channel-test]") || (target.dataset?.channelTest ? target : null);
  const test = testBtn?.dataset.channelTest;
  if (test) {
    state.openMenu = null;
    await runTest(test);
    return true;
  }

  const probe = target.closest("[data-channel-probe]")?.dataset.channelProbe;
  if (probe) {
    state.openMenu = null;
    render();
    await probeModels(probe);
    return true;
  }

  const editBtn = target.closest?.("[data-channel-edit]") || (target.dataset?.channelEdit ? target : null);
  const editId = editBtn?.dataset.channelEdit;
  if (editId) {
    if (state.detailChannelId !== null) {
      state.detailChannelId = null;
      render();
    }
    const channel = state.channels.find((c) => String(c.id) === String(editId));
    if (channel) await openEdit(channel);
    return true;
  }

  const toggleBtn = target.closest?.("[data-channel-toggle]") || (target.dataset?.channelToggle ? target : null);
  const toggle = toggleBtn?.dataset.channelToggle;
  if (toggle) {
    state.openMenu = null;
    const enabled = toggleBtn.dataset.enabled === "true";
    await api(`/api/admin/channels/${toggle}/${enabled ? "disable" : "enable"}`, { method: "POST" });
    toast(t("updated"), "success");
    await load();
    return true;
  }

  const delBtn = target.closest?.("[data-channel-delete]") || (target.dataset?.channelDelete ? target : null);
  const del = delBtn?.dataset.channelDelete;
  if (del && confirm(`${t("confirmDeleteChannel")} ${del}?`)) {
    state.openMenu = null;
    if (String(state.detailChannelId) === String(del)) state.detailChannelId = null;
    await api(`/api/admin/channels/${del}`, { method: "DELETE" });
    toast(t("deleted"), "success");
    await load();
    return true;
  }
  return false;
}

// Close any open channel menu when clicking outside (capture so it fires before click delegation).
if (typeof document !== "undefined") {
  document.addEventListener("mousedown", (event) => {
    if (state.openMenu === null) return;
    if (event.target instanceof Element && event.target.closest(".dropdown")) return;
    state.openMenu = null;
    render();
  }, true);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.detailChannelId !== null) {
      state.detailChannelId = null;
      render();
    }
  });
}

async function resetChannelCooldown(id) {
  if (!confirm(t("resetCooldownConfirm"))) return;
  try {
    const result = await api(`/api/admin/channels/${id}/cooldown/reset`, {
      method: "POST",
      body: JSON.stringify({}),
    });
    const released = result?.released || [];
    toast(
      released.length
        ? `${t("cooldownCleared")} · ${released.join(", ")}`
        : t("cooldownNone"),
      released.length ? "success" : "warning",
    );
    await refreshRoutingState();
  } catch (error) {
    toast(error.message, "error", 5000);
  }
}

async function runTest(id) {
  const oauth = state.channels.find((channel) => String(channel.id) === String(id))?.auth_type === "oauth"
    || (String(editState.id) === String(id) && editState.authType === "oauth");
  const request = oauth ? beginAuthStateRequest(id) : null;
  const generation = loadGeneration;
  let outcome;
  if (oauth) renderOAuth();
  const btn = document.querySelector(`[data-channel-test="${id}"]`);
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `<i data-lucide="loader-2" class="spin"></i><span>${t("testing") || "..."}</span>`;
    refreshIcons(btn);
  }
  try {
    const result = await api(`/api/admin/channels/${id}/test`, { method: "POST" });
    outcome = {
      ok: result.ok,
      message: result.ok
        ? result.check_type === "oauth"
          ? `${t("oauthCheckPassed")} · ${result.latency_ms} ms`
          : `${t("modelCatalogReachable")} · ${result.latency_ms} ms · ${result.models.length} models`
        : `${t("failed")} · ${result.latency_ms} ms · ${result.error || result.status_code}`,
    };
  } catch (e) {
    outcome = { ok: false, message: e.message };
  }
  if (request) {
    await finishAuthStateRequest(request);
    if (!currentAuthStateRequest(request)) return;
  } else if (generation !== loadGeneration) return;
  state.testResult[id] = outcome;
  if (active) render();
}

async function probeModels(id) {
  if (probingChannels.has(String(id))) return;
  probingChannels.add(String(id));
  const oauth = state.channels.find((channel) => String(channel.id) === String(id))?.auth_type === "oauth";
  const authRequest = oauth ? beginAuthStateRequest(id) : null;
  try {
    const result = await api(`/api/admin/channels/${id}/probe-models`, {
      method: "POST",
    });
    const models = result.models || [];
    const channel = state.channels.find((c) => String(c.id) === String(id));
    if (!models.length) {
      toast(t("probeNoModels") || "upstream returned no models", "warning", 5000);
      return;
    }
    const current = (channel?.models || []).join(", ");
    const next = models.join(", ");
    const confirmed = current === next
      || confirm(
        (t("confirmUpdateModels") || "Update channel models to the probed list?") +
        `\n\n[${next}]\n\n→ #${id} ${channel?.name || ""}` +
        (current ? `\n\n${t("currentLabel") || "current"}: [${current}]` : ""),
      );
    if (!confirmed) return;
    await api(`/api/admin/channels/${id}`, {
      method: "PUT",
      body: JSON.stringify({ models }),
    });
    toast(
      `${t("updated")} · ${models.length} ${t("foundModels")} ${result.latency_ms} ms`,
      "success",
      5000,
    );
    await load();
  } catch (error) {
    const oauth = state.channels.find((c) => String(c.id) === String(id))?.auth_type === "oauth";
    toast(oauth ? t("oauthProbeFailed") : error.message, "error", 5000);
  } finally {
    if (authRequest) await finishAuthStateRequest(authRequest);
    probingChannels.delete(String(id));
  }
}
