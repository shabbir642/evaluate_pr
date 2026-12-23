"use strict";
const said = {
  cancelled: "Sign-in was cancelled.",
  failed: "Sign-in didn't go through. Please try again.",
}[new URLSearchParams(location.search).get("signin")];
if (said) {
  const notice = document.querySelector(".notice");
  notice.textContent = said;
  notice.hidden = false;
  history.replaceState(null, "", "/");
}
