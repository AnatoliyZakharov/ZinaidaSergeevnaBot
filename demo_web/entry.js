"use strict";

const entryIds = { landing: "landing", email: "email-step", code: "code-step" };
let entryEmail = "";
let challenge = "";

function showEntry(step) {
  for (const [name, id] of Object.entries(entryIds)) byId(id).hidden = name !== step;
  showNotice("");
  if (step === "email") byId("entry-email").focus();
  if (step === "code") byId("entry-code").focus();
}

async function beginCode() {
  const email = byId("entry-email").value.trim();
  const result = await request("/api/email/code", { method: "POST", data: { email } });
  entryEmail = email;
  challenge = result.challenge;
  byId("code-target").textContent = "Код помещён в тестовый почтовый ящик для " + email + ".";
  byId("entry-code").value = "";
  showEntry("code");
}

async function entryAction(button, action) {
  button.disabled = true;
  showNotice("");
  try {
    await action();
  } catch (error) {
    showNotice(error.message);
  } finally {
    button.disabled = false;
  }
}

document.querySelectorAll("[data-entry]").forEach((button) => {
  button.addEventListener("click", () => showEntry(button.dataset.entry));
});
byId("request-code").addEventListener("submit", (event) => {
  event.preventDefault();
  void entryAction(event.submitter, beginCode);
});
byId("resend-code").addEventListener("click", (event) => {
  void entryAction(event.currentTarget, beginCode);
});
byId("verify-code").addEventListener("submit", (event) => {
  event.preventDefault();
  void entryAction(event.submitter, async () => {
    await request("/api/email/verify", { method: "POST", data: {
      email: entryEmail, challenge, code: byId("entry-code").value
    } });
    challenge = "";
    byId("entry-code").value = "";
    await showSession(await request("/api/session"));
  });
});
