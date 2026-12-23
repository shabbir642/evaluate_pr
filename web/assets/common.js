export const $ = (selector) => document.querySelector(selector);

/** An element with its properties (or attributes) and children; empty children are left out. */
export function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name in node) node[name] = value;
    else node.setAttribute(name, value);
  }
  node.append(...children.filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

/** A link to GitHub, in a new tab. */
export const link = (href, text, className = "") => el("a", { href, className, target: "_blank", rel: "noopener", textContent: text });

/** Asks the server; throws an Error with a message for the person, and the PR as it is now if the server sent it. */
export async function api(path, method = "GET", body) {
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
  if (!response.ok) {
    throw Object.assign(new Error((data && data.message) || "Something went wrong. Try again."), { pr: data && data.pr });
  }
  return data;
}

export function say(text) {
  $("#notice").textContent = text || "";
  $("#notice").hidden = !text;
}

export const day = (iso) => new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });

export function ago(iso) {
  const minutes = Math.round((Date.now() - new Date(iso)) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours} h ago`;
  const days = Math.round(hours / 24);
  return days < 7 ? `${days} ${days === 1 ? "day" : "days"} ago` : `on ${day(iso)}`;
}

/** The pressed button of a group of filters, and what to do when another one is pressed. */
export function toggle(group, change) {
  for (const button of group.children) {
    button.addEventListener("click", () => {
      for (const other of group.children) other.setAttribute("aria-pressed", String(other === button));
      change(button.dataset.show);
    });
  }
}
