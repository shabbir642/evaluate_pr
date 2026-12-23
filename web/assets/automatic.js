/* Automatic approval: the two switches, the rules, and what is posted in the Slack channel. */
import { $, ago, api, el, link, say } from "./common.js";

const EVERY = 30000;
const switches = [$("#auto-on"), $("#auto-merge")];
let again = null;
let saving = false;

function draw({ on, merge, channel, problem, rules, posts }) {
  $("#auto-title").textContent = !on ? "Automatic approval is off" : merge ? "Automatic approval and merging are on" : "Automatic approval is on";
  for (const name of document.querySelectorAll(".channel")) name.textContent = channel;
  $("#auto-problem").textContent = problem && `${problem} Nothing is approved automatically until that works.`;
  $("#auto-problem").hidden = !problem;
  $("#auto-rules").replaceChildren(...rules.map((text) => el("li", { textContent: text })));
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
  try {
    const page = await api("/api/automatic");
    if (!saving) draw(page);
    say("");
  } catch (error) {
    say(error.message);
  }
  again = setTimeout(tick, EVERY);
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
