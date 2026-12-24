/* Automatic approval: the note that it is on, the switches, the rules, and what is posted in the Slack channel. */
import { $, ago, api, el, link, say } from "./common.js";

const EVERY = 20000, MOVING = 3000;        // the second one while something is about to happen to a PR
const switches = [$("#auto-on"), $("#auto-merge")];
let mine = { chosen: true };       // this person's switches: the same object as in what /api/me said
let again = null;
let saving = false;

const title = () => !mine.on ? "Automatic approval is off" : mine.merge ? "Automatic approval and merging are on" : "Automatic approval is on";

/* --- on by default ---------------------------------------------------------------- */

/** Says that it is on, until they have chosen. */
function drawNote() {
  $("#auto-note").hidden = mine.chosen || !mine.on;
  $("#auto-note b").textContent = `${title()}.`;
  $("#auto-note span").textContent = `When someone posts a PR link in ${mine.channel} and it meets every rule, it's approved ${mine.merge ? "and merged " : ""}in your name, without a click.`;
  $("#auto-note .choices").hidden = false;
}

/** It is on by default: what /api/me says about it, or null when Slack isn't connected. */
export function noteAutomatic(automatic) {
  mine = automatic || { chosen: true };
  drawNote();
}

async function choose(on) {
  try {
    draw(await api("/api/automatic", "POST", { on, merge: on && mine.merge }));
    say("");
  } catch (error) {
    say(error.message);
    return;
  }
  if (!on) {
    $("#auto-note").hidden = false;
    $("#auto-note span").textContent = "You can switch it on again under Automatic.";
    $("#auto-note .choices").hidden = true;
  }
  $(".pages [aria-current]").focus();
}

$("#auto-keep").addEventListener("click", () => choose(true));
$("#auto-stop").addEventListener("click", () => choose(false));
window.addEventListener("hashchange", drawNote);

/* --- someone's own rules ------------------------------------------------------------ */

const form = $("#rules-form");
const names = (text) => text.split(",").map((name) => name.trim()).filter(Boolean);
let standard = null;               // the rules of whoever has changed nothing
let edited = false;                // something in the form isn't saved yet

function drawRules(own, byDefault) {
  standard = byDefault;
  $("#rules-default").hidden = JSON.stringify(own) === JSON.stringify(byDefault);
  if (edited) return;
  $("#rule-failing").value = own.failing.join(", ");
  $("#rule-skip").value = own.skip.join(", ");
  for (const name of ["files", "lines"]) $(`#rule-${name}`).value = own[name];
  for (const name of ["unchecked", "sensitive"]) $(`#rule-${name}`).checked = own[name];
}

async function saveRules(rules) {
  const button = $("#rules-form .button");
  button.disabled = true;
  $("#rules-problem").textContent = "";
  $("#rules-saved").textContent = "";
  try {
    const page = await api("/api/automatic/rules", "POST", rules);
    edited = false;
    draw(page);
    $("#rules-saved").textContent = "Saved. It counts from now on, also for PRs that are posted already.";
  } catch (error) {
    $("#rules-problem").textContent = error.message;
  }
  button.disabled = false;
}

form.addEventListener("input", () => {
  edited = true;
  $("#rules-saved").textContent = "";
});
form.addEventListener("submit", (event) => {
  event.preventDefault();
  const number = (name) => parseInt($(`#rule-${name}`).value, 10) || 0;
  saveRules({
    failing: names($("#rule-failing").value), skip: names($("#rule-skip").value),
    files: number("files"), lines: number("lines"),
    unchecked: $("#rule-unchecked").checked, sensitive: $("#rule-sensitive").checked,
  });
});
$("#rules-default").addEventListener("click", async () => {
  await saveRules(standard);
  $("#auto-own summary").focus();
});

/* --- the page ---------------------------------------------------------------------- */

function draw({ on, merge, chosen, problem, rules, own, default: byDefault, posts }) {
  Object.assign(mine, { on, merge, chosen });
  drawNote();
  $("#auto-title").textContent = title();
  $("#auto-problem").textContent = problem && `${problem} Nothing is approved automatically until that works.`;
  $("#auto-problem").hidden = !problem;
  $("#auto-rules").replaceChildren(...rules.map((text) => el("li", { textContent: text })));
  drawRules(own, byDefault);
  $("#auto-on").checked = on;
  $("#auto-merge").checked = merge;
  $("#auto-merge").disabled = !on;
  $("#auto-posts").replaceChildren(...posts.map((post) => el("li", {},
    el("p", {}, link(post.url, post.title || `${post.repo} #${post.number}`)),
    el("p", { className: "quiet" }, `${post.repo} #${post.number}${post.by ? ` by ${post.by}` : ""}, posted ${ago(post.at)}`),
    el("p", { textContent: post.text }))));
  $("#auto-empty").hidden = posts.length > 0;
}

export async function loadAutomatic() {
  clearTimeout(again);
  let wait = EVERY;
  try {
    const page = await api("/api/automatic");
    if (page.moving) wait = MOVING;
    if (!saving) draw(page);
    say("");
  } catch (error) {
    say(error.message);
  }
  again = setTimeout(tick, wait);
}

function tick() {
  if (!document.hidden && !$("#page-automatic").hidden) loadAutomatic();     // else when the page is looked at again
}

async function save(event) {
  const wanted = { on: $("#auto-on").checked, merge: $("#auto-on").checked && $("#auto-merge").checked };
  saving = true;
  for (const it of switches) it.disabled = true;
  try {
    draw(await api("/api/automatic", "POST", wanted));
    say("");
  } catch (error) {
    event.target.checked = !event.target.checked;
    say(error.message);
  }
  saving = false;
  $("#auto-on").disabled = false;
  $("#auto-merge").disabled = !$("#auto-on").checked;
  event.target.focus();
}

for (const it of switches) it.addEventListener("change", save);
document.addEventListener("visibilitychange", tick);
