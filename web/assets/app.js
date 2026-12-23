/* The page around everything: who is signed in, their token, the repos, the history, and which of them is shown. */
import { $, ago, api, day, el, link, say, toggle } from "./common.js";
import { loadAutomatic, noteAutomatic } from "./automatic.js";
import { forgetPrs, loadPrs, openFromAddress } from "./prs.js";

const ACCESS = { ADMIN: "Admin", MAINTAIN: "Maintain", WRITE: "Write", TRIAGE: "Triage", READ: "Read" };
const state = { me: null, repos: null, show: "approve" };

/* --- the token -------------------------------------------------------------------- */

const daysLeft = (iso) => Math.floor((new Date(iso) - Date.now()) / 86400000);

function expiryText(iso) {
  if (!iso) return ["No expiry date", false];
  const days = daysLeft(iso);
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
  $("#expiring").hidden = !token.expiresAt || daysLeft(token.expiresAt) >= 7;
  $("#expiring span").textContent = `Your GitHub token stops working on ${token.expiresAt && day(token.expiresAt)}.`;
}

function showConnect(canKeep) {
  for (const page of document.querySelectorAll("[data-page]")) page.hidden = true;
  $("#expiring").hidden = true;
  $("#auto-note").hidden = true;
  $("#connect-auto").hidden = !state.me.automatic || state.me.automatic.chosen;
  $("#connect").hidden = false;
  $("#keep").hidden = !canKeep;
  $("#token").value = "";
  $("#token-problem").textContent = "";
  $("#token").focus({ preventScroll: true });
}

function tokenChanged(me) {
  state.me = me;
  state.repos = null;
  forgetPrs();
  render();
}

$("#token-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("#token-form button");
  $("#token-problem").textContent = "";
  button.disabled = true;
  button.textContent = "Checking with GitHub";
  try {
    const me = await api("/api/token", "POST", { token: $("#token").value });
    $("#token").value = "";
    tokenChanged(me);
  } catch (error) {
    $("#token-problem").textContent = error.message;
    $("#token").focus();
  } finally {
    button.disabled = false;
    button.textContent = "Add token";
  }
});

$("#replace").addEventListener("click", () => showConnect(true));
$("#expiring button").addEventListener("click", () => showConnect(true));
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
    tokenChanged(await api("/api/token", "DELETE"));
  } catch (error) {
    say(error.message);
  }
});

/* --- repos ------------------------------------------------------------------------ */

function repoRow(repo) {
  return el("li", {},
    link(`https://github.com/${encodeURIComponent(state.repos.org)}/${encodeURIComponent(repo.name)}/pulls`, repo.name),
    el("span", { className: repo.canApprove ? "access can" : "access",
      textContent: (ACCESS[repo.permission] || repo.permission) + (repo.archived ? ", archived" : "") }));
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
$("#find").addEventListener("input", () => state.repos && drawRepos());
toggle($("#repo-filter"), (show) => {
  state.show = show;
  if (state.repos) drawRepos();
});

/* --- history ---------------------------------------------------------------------- */

async function loadHistory() {
  try {
    const { items } = await api("/api/history");
    say("");
    $("#history-list").replaceChildren(...items.map((item) => el("li", {},
      el("p", {}, el("b", { textContent: item.name }), item.kind === "merge" ? " merged " : " approved ", link(item.url, item.title)),
      el("p", { className: "quiet" }, `${item.repo} #${item.number} into ${item.base}, ${item.how === "automatic" ? "automatically, " : ""}${ago(item.at)}`),
      item.ownCode && el("p", { className: "soon", textContent: item.kind === "merge" ? "Their own code." : "They approved their own code." }),
      item.despite.length > 0 && el("p", { className: "quiet", textContent: `Went ahead although: ${item.despite.join(" ")}` }))));
    $("#history-empty").hidden = items.length > 0;
  } catch (error) {
    say(error.message);
  }
}

/* --- which page ------------------------------------------------------------------- */

const OPEN = {
  prs: () => loadPrs(),
  repos: () => (state.repos ? drawRepos() : loadRepos(false)),
  automatic: loadAutomatic,
  history: loadHistory,
};

function route() {
  const { token } = state.me;
  if (!token || token.problem) return;
  const [wanted, repo, number] = location.hash.slice(1).split("/");
  const page = OPEN[wanted] && (wanted !== "automatic" || state.me.automatic) ? wanted : "prs";
  $("#connect").hidden = true;
  for (const section of document.querySelectorAll("[data-page]")) section.hidden = section.dataset.page !== page;
  for (const item of document.querySelectorAll(".pages a")) {
    if (item.hash === `#${page}`) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  }
  OPEN[page]();
  if (page === "prs" && /^[\w.-]+$/.test(repo || "") && /^\d+$/.test(number || "")) openFromAddress(`${repo}/${number}`);
}

function render() {
  const { me } = state;
  $(".login").textContent = me.login;
  if (me.avatar) {
    $(".avatar").src = me.avatar;
    $(".avatar").hidden = false;
  }
  const ready = me.token && !me.token.problem;
  $(".pages").hidden = !ready;
  $('.pages [href="#automatic"]').hidden = !me.automatic;
  for (const name of document.querySelectorAll(".channel")) name.textContent = me.automatic ? me.automatic.channel : "Slack";
  say(me.token && me.token.problem);
  if (!ready) {
    showConnect(false);
    return;
  }
  showToken(me.token);
  noteAutomatic(me.automatic);
  route();
}

window.addEventListener("hashchange", route);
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
