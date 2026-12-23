"use strict";

const $ = (selector) => document.querySelector(selector);
const ACCESS = { ADMIN: "Admin", MAINTAIN: "Maintain", WRITE: "Write", TRIAGE: "Triage", READ: "Read" };
const state = { me: null, repos: null, show: "approve" };

async function api(path, method = "GET", body) {
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body && JSON.stringify(body),
    });
  } catch {
    throw new Error("Can't reach the server. Check your connection and try again.");
  }
  if (response.status === 401) {          // signed out meanwhile: the server shows the sign-in page
    location.reload();
    return new Promise(() => {});
  }
  const data = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) throw new Error((data && data.message) || "Something went wrong. Try again.");
  return data;
}

function say(text) {
  $("#notice").textContent = text || "";
  $("#notice").hidden = !text;
}

const day = (iso) => new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });

function ago(iso) {
  const minutes = Math.round((Date.now() - new Date(iso)) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  return hours < 24 ? `${hours} h ago` : day(iso);
}

/* --- the token ------------------------------------------------------------------ */

function expiryText(iso) {
  if (!iso) return ["No expiry date", false];
  const days = Math.floor((new Date(iso) - Date.now()) / 86400000);
  if (days < 0) return [`Expired on ${day(iso)}`, true];
  const left = days === 0 ? "less than a day" : days === 1 ? "1 day" : `${days} days`;
  return [`Expires on ${day(iso)}, in ${left}`, days < 14];
}

function showToken(token) {
  $(".tail").textContent = `Ends in ${token.last4}`;
  const [text, soon] = expiryText(token.expiresAt);
  $(".expiry").textContent = text;
  $(".expiry").classList.toggle("soon", soon);
  $(".confirm").hidden = true;
  $(".actions").hidden = false;
}

function showConnect(canKeep) {
  $("#home").hidden = true;
  $("#connect").hidden = false;
  $("#keep").hidden = !canKeep;
  $("#token").value = "";
  $("#token-problem").textContent = "";
  $("#token").focus({ preventScroll: true });
}

$("#token-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("#token-form button");
  $("#token-problem").textContent = "";
  button.disabled = true;
  button.textContent = "Checking with GitHub";
  try {
    state.me = await api("/api/token", "POST", { token: $("#token").value });
    $("#token").value = "";
    state.repos = null;
    render();
  } catch (error) {
    $("#token-problem").textContent = error.message;
    $("#token").focus();
  } finally {
    button.disabled = false;
    button.textContent = "Add token";
  }
});

$("#replace").addEventListener("click", () => showConnect(true));
$("#keep").addEventListener("click", () => render());
$("#remove").addEventListener("click", () => {
  $(".confirm").hidden = false;
  $(".actions").hidden = true;
  $("#remove-no").focus();
});
$("#remove-no").addEventListener("click", () => {
  showToken(state.me.token);
  $("#remove").focus();
});
$("#remove-yes").addEventListener("click", async () => {
  try {
    state.me = await api("/api/token", "DELETE");
    state.repos = null;
    render();
  } catch (error) {
    say(error.message);
  }
});

/* --- repos ---------------------------------------------------------------------- */

function repoRow(repo) {
  const item = document.createElement("li");
  const link = document.createElement("a");
  link.href = `https://github.com/${encodeURIComponent(state.repos.org)}/${encodeURIComponent(repo.name)}/pulls`;
  link.target = "_blank";
  link.rel = "noopener";
  link.textContent = repo.name;
  const access = document.createElement("span");
  access.className = repo.canApprove ? "access can" : "access";
  access.textContent = (ACCESS[repo.permission] || repo.permission) + (repo.archived ? ", archived" : "");
  item.append(link, access);
  return item;
}

function drawRepos() {
  const { repos } = state.repos;
  const can = repos.filter((repo) => repo.canApprove);
  $("#repos-title").textContent = can.length ? `You can approve in ${can.length} of ${repos.length} repos`
    : repos.length ? `You can see ${repos.length} repos, but approve in none`
    : "Your token can't open any repos";
  const wanted = $("#find").value.trim().toLowerCase();
  const shown = (state.show === "all" ? repos : can).filter((repo) => repo.name.toLowerCase().includes(wanted));
  $("#repos").replaceChildren(...shown.map(repoRow));
  $("#empty").hidden = shown.length > 0;
  $("#empty").textContent = wanted
    ? `No repo matches "${$("#find").value.trim()}".`
    : "Approvals that count need write access. Ask a repo's admin for it.";
  $("#checked").textContent = state.repos.stale
    ? `GitHub isn't answering, so this is from ${ago(state.repos.checkedAt)}.`
    : `Checked with GitHub ${ago(state.repos.checkedAt)}.`;
}

async function loadRepos(refresh) {
  $("#refresh").disabled = true;
  try {
    state.repos = await api("/api/repos" + (refresh ? "?refresh=1" : ""));
    say("");
    drawRepos();
  } catch (error) {
    say(error.message);
    if (!state.repos) $("#repos-title").textContent = "Your repos couldn't be loaded";
    const me = await api("/api/me").catch(() => null);      // the token may have stopped working just now
    if (me && me.token && me.token.problem) {
      state.me = me;
      render();
    }
  } finally {
    $("#refresh").disabled = false;
  }
}

$("#refresh").addEventListener("click", () => loadRepos(true));
$("#find").addEventListener("input", drawRepos);
for (const button of document.querySelectorAll(".toggle button")) {
  button.addEventListener("click", () => {
    state.show = button.dataset.show;
    for (const other of document.querySelectorAll(".toggle button")) {
      other.setAttribute("aria-pressed", String(other === button));
    }
    if (state.repos) drawRepos();
  });
}

/* --- the page --------------------------------------------------------------------- */

function render() {
  const { me } = state;
  $(".login").textContent = me.login;
  if (me.avatar) {
    $(".avatar").src = me.avatar;
    $(".avatar").hidden = false;
  }
  say(me.token && me.token.problem);
  if (!me.token || me.token.problem) {
    showConnect(false);
    return;
  }
  $("#connect").hidden = true;
  $("#home").hidden = false;
  showToken(me.token);
  if (state.repos) drawRepos();
  else loadRepos(false);
}

$("#signout").addEventListener("click", async () => {
  try {
    await api("/auth/signout", "POST");
    location.assign("/");
  } catch (error) {
    say(error.message);
  }
});

api("/api/me").then((me) => {
  state.me = me;
  render();
}).catch((error) => say(error.message));
