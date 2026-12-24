/* The PR list, and one PR opened inside it. */
import { $, ago, api, el, link, say, toggle } from "./common.js";

const CHECKS = { passed: ["Checks passed", "good"], failed: ["Checks failed", "bad"], running: ["Checks running", ""], none: ["No checks", ""] };
const APPROVAL = { approved: ["Approved", "good"], changes: ["Changes requested", "bad"], needed: ["Needs approval", ""] };
const TITLE = {
  waiting: (n) => (n ? `${n} ${n === 1 ? "PR is" : "PRs are"} waiting for you` : "Nothing is waiting for you"),
  yours: (n) => (n ? `${n} open ${n === 1 ? "PR" : "PRs"} of yours` : "You have no open PRs"),
  all: (n) => `${n} open ${n === 1 ? "PR" : "PRs"}`,
};
const EMPTY = {
  waiting: "PRs that need an approval you can give show up here.",
  yours: "PRs with your code, or raised from your account, show up here.",
  all: "Your token can't see any open PRs.",
};
const EVERY = 60000;

const state = { list: null, show: "waiting", open: null, rows: new Map(), again: null };
const keyOf = (pr) => `${pr.repo}/${pr.number}`;

/* --- the list --------------------------------------------------------------------- */

function rowFor(pr) {
  const key = keyOf(pr);
  let row = state.rows.get(key);
  if (!row) {
    row = { key, pr, details: null, asking: null, busy: null, message: null };
    row.head = el("button", { type: "button", className: "pr-head", "aria-expanded": "false" });
    row.panel = el("div", { className: "pr-panel", hidden: true, tabIndex: -1 });
    row.item = el("li", {}, row.head, row.panel);
    row.head.addEventListener("click", () => {
      const top = row.head.getBoundingClientRect().top;
      if (state.open === key) close();
      else open(key);
      if (row.item.isConnected) scrollBy(0, row.head.getBoundingClientRect().top - top);    // a PR closing above moves it
    });
    state.rows.set(key, row);
  }
  row.pr = state.open === key && row.details ? { ...pr, ...summary(row.details) } : pr;    // the opened PR is the newer one
  drawHead(row);
  return row;
}

function drawHead(row) {
  const { pr, details } = row;
  if (!pr.title) {                                  // opened by its address, and not read yet
    row.head.replaceChildren(el("span", { className: "pr-title", textContent: `${pr.repo} #${pr.number}` }));
    return;
  }
  const tags = [];
  const tag = ([text, tone]) => tags.push(el("span", { className: `tag ${tone}`, textContent: text }));
  if (details && details.state !== "open") {
    tag(details.state === "merged" ? ["Merged", "good"] : ["Closed", ""]);
  } else {
    if (pr.draft) tag(["Draft", ""]);
    if (pr.selfApproved) tag(["Approved by its author", "soon"]);
    else if (state.show !== "waiting" && APPROVAL[pr.approval]) tag(APPROVAL[pr.approval]);
    tag(CHECKS[pr.checks]);
  }
  row.head.replaceChildren(
    el("span", { className: "pr-title", textContent: pr.title }),
    el("span", { className: "pr-tags" }, ...tags),
    el("span", { className: "pr-meta" }, `${pr.repo} #${pr.number} into `, el("b", { textContent: pr.base }),
      ` by ${pr.by.name}, updated ${ago(pr.updatedAt)}`),
  );
}

/** Puts the rows in the page without disturbing the focus or an open PR. */
function place(parent, items) {
  if (items.length === parent.children.length && items.every((item, i) => item === parent.children[i])) return;
  const focused = document.activeElement;
  parent.replaceChildren(...items);
  if (focused && parent.contains(focused)) focused.focus({ preventScroll: true });
}

function draw() {
  const { list, show } = state;
  if (!list) return;
  const inView = list.prs.filter((pr) => show === "all" || pr[show]);
  const waiting = list.prs.filter((pr) => pr.waiting).length;
  document.title = waiting ? `(${waiting}) Evaluate PR` : "Evaluate PR";
  $("#prs-title").textContent = TITLE[show](inView.length);

  const typed = $("#find-pr").value.trim();
  const words = typed.toLowerCase().split(/\s+/);
  const shown = inView.filter((pr) => {
    const text = `${pr.title} ${pr.repo} #${pr.number} ${pr.base} ${pr.by.name} ${pr.by.login}`.toLowerCase();
    return words.every((word) => text.includes(word));
  });
  const opened = state.rows.get(state.open);       // stays in view until it's closed, wherever it belongs now
  if (opened && !shown.some((pr) => keyOf(pr) === state.open)) {
    shown.unshift(list.prs.find((pr) => keyOf(pr) === state.open) || opened.pr);
  }
  place($("#pr-list"), shown.map((pr) => rowFor(pr).item));

  $("#pr-empty").hidden = shown.length > 0;
  $("#pr-empty").textContent = typed ? `No PR matches "${typed}".` : EMPTY[show];
  $("#pr-checked").textContent = (list.stale
    ? `GitHub isn't answering, so this is from ${ago(list.at)}.`
    : `Checked with GitHub ${ago(list.at)}.`) + ` PRs that nobody touched for ${list.days} days aren't listed.`;
}

export async function loadPrs(refresh = false) {
  clearTimeout(state.again);
  $("#pr-refresh").disabled = true;
  let wait = EVERY;
  try {
    const list = await api("/api/prs" + (refresh ? "?refresh=1" : ""));
    if (list.loading) wait = list.prs ? 3000 : 1000;          // that was the last list, or none; the new one is on its way
    if (list.prs) state.list = list;
    say("");
    draw();
  } catch (error) {
    say(error.message);
    if (!state.list) $("#prs-title").textContent = "The PRs couldn't be loaded";
    const me = await api("/api/me").catch(() => null);
    if (me && me.token && me.token.problem) location.reload();
  }
  $("#pr-refresh").disabled = wait !== EVERY;
  state.again = setTimeout(tick, wait);
}

function tick() {
  if (document.hidden || $("#page-prs").hidden) return;     // picked up again when the page is looked at
  loadPrs();
  const row = state.rows.get(state.open);
  if (row && row.details && !row.asking && !row.busy) read(row);
}

export function forgetPrs() {
  clearTimeout(state.again);
  Object.assign(state, { list: null, open: null, rows: new Map() });
  $("#pr-list").replaceChildren();
}

/* --- one PR ----------------------------------------------------------------------- */

function close() {
  const row = state.rows.get(state.open);
  state.open = null;
  history.replaceState(null, "", "#prs");
  if (row) {
    row.panel.hidden = true;
    row.head.setAttribute("aria-expanded", "false");
    row.asking = null;
  }
  draw();
}

function open(key) {
  if (state.open) close();
  state.open = key;
  history.replaceState(null, "", `#prs/${key}`);
  const row = state.rows.get(key);
  row.panel.hidden = false;
  row.head.setAttribute("aria-expanded", "true");
  row.message = null;
  drawPanel(row);
  read(row);
}

const summary = (d) => ({
  repo: d.repo, number: d.number, title: d.title, base: d.base, by: d.by, updatedAt: d.updatedAt,
  checks: d.checks.state,
  approval: d.approval,
  selfApproved: d.approvals.given.some((person) => person.ownCode),
});

/** Opens the PR an address like #prs/repo/12 names, also when it isn't in the list. */
export function openFromAddress(key) {
  if (!key || state.open === key) return;
  const listed = state.list && state.list.prs.find((pr) => keyOf(pr) === key);
  if (listed) {
    rowFor(listed);
  } else {
    const [repo, number] = key.split("/");
    rowFor({ repo, number: Number(number) });
    place($("#pr-list"), [state.rows.get(key).item, ...$("#pr-list").children]);
  }
  open(key);
  draw();
  state.rows.get(key).item.scrollIntoView({ block: "nearest" });
}

/** Reads the PR again; GitHub may need a moment to work out whether it can be merged. */
async function read(row, tries = 6) {
  try {
    const details = await api(`/api/prs/${row.key}`);
    if (row.asking || row.busy) return;           // don't change what someone is deciding on
    const same = JSON.stringify(details) === JSON.stringify(row.details) && !(row.message && row.message.unread);
    if (row.message && row.message.unread) row.message = null;
    row.details = details;
    row.pr = { ...row.pr, ...summary(details) };
    drawHead(row);
    if (details.settling && tries > 1) setTimeout(() => state.open === row.key && read(row, tries - 1), 2000);
    if (same) return;
  } catch (error) {
    if (row.asking || row.busy) return;
    row.message = { text: error.message, unread: true };
  }
  drawPanel(row);
}

async function act(row, kind) {
  const { head, base, warnings } = row.details;
  const seen = row.asking ? warnings[kind] : [];
  Object.assign(row, { busy: kind, asking: null, message: null });
  drawPanel(row);
  try {
    row.details = await api(`/api/prs/${row.key}/${kind}`, "POST", { head, seen });
    row.pr = { ...row.pr, ...summary(row.details) };
    row.message = { good: true, text: kind === "approve" ? "Approved in your name." : `Merged into ${base} in your name.` };
    loadPrs();
    setTimeout(() => state.open === row.key && read(row), 2000);
  } catch (error) {
    if (error.pr) row.details = error.pr;
    row.message = { text: error.message };
  }
  row.busy = null;
  drawHead(row);
  drawPanel(row);
}

/** Straight away, or after showing what to check first. */
function start(row, kind) {
  if (!row.details.warnings[kind].length) {
    act(row, kind);
    return;
  }
  row.asking = kind;
  row.message = null;
  drawPanel(row);
  row.panel.querySelector(".cancel").focus();
}

function approvalsText({ needed, given, changes }, approval) {
  const have = given.filter((person) => person.counts).length;
  const names = given.map((person) => {
    const notes = [person.ownCode && "wrote it", !person.latest && "an older version"].filter(Boolean);
    return person.name + (notes.length ? ` (${notes.join(", ")})` : "");
  });
  const parts = [needed ? `${have} of ${needed}` : approval === "needed" ? "Still needed" : given.length ? "Not required, but given" : "Not required"];
  if (names.length) parts[0] += `: ${names.join(", ")}`;
  if (changes.length) parts.push(`${changes.map((person) => person.name).join(", ")} asked for changes`);
  return parts.join(". ");
}

function checksText({ failed, running, missing, passed, skipped }) {
  const out = [];
  const named = (checks) => checks.flatMap((check, i) => [i ? ", " : "", check.url ? link(check.url, check.name) : check.name]);
  if (failed.length) out.push(`${failed.length} failed: `, ...named(failed), ". ");
  if (running.length) out.push(`${running.length} running: `, ...named(running), ". ");
  if (missing.length) out.push(`${missing.length} required but not started: ${missing.join(", ")}. `);
  if (passed || skipped) out.push([passed && `${passed} passed`, skipped && `${skipped} skipped`].filter(Boolean).join(", "));
  return out.length ? out : ["None ran"];
}

function peopleText(people) {
  if (!people.length) return "Only people with write access can see this";
  const names = people.slice(0, 8).map((person) => person.name);
  return names.join(", ") + (people.length > 8 ? ` and ${people.length - 8} more` : "");
}

const plural = (n, word) => `${n.toLocaleString("en")} ${word}${n === 1 ? "" : "s"}`;

/** Draws the panel anew. Someone using the keyboard stays where they were, or at least inside the PR. */
function drawPanel(row) {
  const at = row.panel.contains(document.activeElement) ? document.activeElement : null;
  fillPanel(row);
  if (!at || at === row.panel) return;
  const again = [...row.panel.querySelectorAll("a, button:enabled")].find((it) => (at.dataset.kind ? it.dataset.kind === at.dataset.kind : it.href && it.href === at.href));
  (again || row.panel).focus({ preventScroll: true });
}

function fillPanel(row) {
  const { details: d, asking, busy, message } = row;
  const said = message && el("p", { className: message.good ? "said good" : "said bad", role: "status", textContent: message.text });
  if (!d) {
    row.panel.replaceChildren(said || el("p", { className: "quiet", textContent: "Reading it from GitHub" }));
    return;
  }
  const { cannotApprove, cannotMerge, ownCode } = d.you;
  const fact = (name, ...value) => [el("dt", { textContent: name }), el("dd", {}, ...value)];
  const facts = el("dl", { className: "facts" },
    ...fact("Approvals", approvalsText(d.approvals, d.approval)),
    ...fact("Checks", ...checksText(d.checks)),
    ...fact("Size", `${plural(d.files, "file")}, ${plural(d.lines, "line")}`),
    ...fact("Can approve", peopleText(d.canApprove)));

  const kind = asking || (!cannotApprove ? "approve" : !cannotMerge ? "merge" : null);
  const warnings = kind && d.warnings[kind].length > 0 && el("div", { className: "warnings" },
    el("p", { textContent: kind === "merge" ? "Before you merge" : "Before you approve" }),
    el("ul", {}, ...d.warnings[kind].map((text) => el("li", { textContent: text }))));

  const actions = el("div", { className: "act" });
  if (asking) {
    const go = el("button", { type: "button", className: "button warn", textContent: asking === "merge" ? `Merge into ${d.base} anyway` : "Approve anyway" });
    const cancel = el("button", { type: "button", className: "link cancel", textContent: "Cancel" });
    go.addEventListener("click", () => act(row, asking));
    cancel.addEventListener("click", () => {
      row.asking = null;
      drawPanel(row);
      row.panel.querySelector(`[data-kind="${asking}"]`).focus();
    });
    actions.append(go, cancel);
  } else {
    const button = (of, className, text, doing) => {
      const it = el("button", { type: "button", className, disabled: Boolean(busy), textContent: busy === of ? doing : text });
      it.dataset.kind = of;
      it.addEventListener("click", () => start(row, of));
      return it;
    };
    if (!cannotApprove) actions.append(button("approve", "button", "Approve", "Approving"));
    if (!cannotMerge) actions.append(button("merge", cannotApprove ? "button" : "button second", `Merge into ${d.base}`, "Merging"));
    actions.append(link(`${d.url}/files`, "See the changes on GitHub", "strong"));
  }

  const done = message && message.good;              // then the message already says why not again
  const reasons = [...new Set([!done && cannotApprove, !(done && d.state !== "open") && cannotMerge].filter(Boolean))];
  if (ownCode && !cannotApprove) reasons.unshift("This is your own code. If you approve it, everyone here sees that.");
  row.panel.replaceChildren(...[facts, warnings, said, actions,
    !asking && reasons.length > 0 && el("p", { className: "quiet", textContent: reasons.join(" ") })].filter(Boolean));
}

/* --- once ------------------------------------------------------------------------- */

toggle($("#pr-filter"), (show) => {
  state.show = show;
  draw();
});
$("#find-pr").addEventListener("input", draw);
$("#pr-refresh").addEventListener("click", () => loadPrs(true));
document.addEventListener("visibilitychange", tick);
