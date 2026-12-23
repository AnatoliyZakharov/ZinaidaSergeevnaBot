"use strict";

const entryIds = { landing: "landing", email: "email-step", code: "code-step", welcome: "welcome-step", appearance: "appearance-step", name: "name-step" };
let entryEmail = "";
let challenge = "";

function configureSignIn(available) {
  // The server decides; without a sign-in method the form would only answer with errors.
  byId("entry-submit").disabled = !available;
  if (available) return;
  byId("entry-email-description").textContent = "Вход пока не открыт.";
  byId("entry-email-help").hidden = true;
}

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
    const verified = await request("/api/email/verify", { method: "POST", data: {
      email: entryEmail, challenge, code: byId("entry-code").value
    } });
    challenge = "";
    byId("entry-code").value = "";
    state.csrf = verified.csrf; // another tab may have signed in since: showSession() compares
    await showSession(await request("/api/session"));
  });
});

function chosenPortrait() {
  return document.querySelector('input[name="assistant-portrait"]:checked').value;
}

function portraitSource(portrait) {
  return portrait === "male" ? "/assistant-male.png" : "/assistant-portrait.png";
}

function applyEntryProfile(session) {
  if (!session.assistant) {
    byId("workspace").hidden = true;
    byId("link-screen").hidden = false;
    showEntry("welcome");
    return true;
  }
  byId("workspace-portrait").src = session.assistant.portrait === "male" ? portraitSource("male") : "/workday/img.png";
  byId("workspace-assistant-name").textContent = session.assistant.name;
  return false;
}

document.querySelectorAll('input[name="assistant-portrait"]').forEach((input) => {
  input.addEventListener("change", () => { byId("entry-portrait").src = portraitSource(chosenPortrait()); });
});
byId("assistant-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void entryAction(event.submitter, async () => {
    await request("/api/assistant", { method: "POST", csrf: true,
      data: { portrait: chosenPortrait(), name: byId("assistant-name").value } });
    await showSession(await request("/api/session"));
  });
});
