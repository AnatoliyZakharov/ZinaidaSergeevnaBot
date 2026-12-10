"use strict";

const entryIds = { landing: "landing", email: "email-step", code: "code-step", welcome: "welcome-step", appearance: "appearance-step", name: "name-step" };
let entryEmail = "";
let challenge = "";
let passwordLogin = false;

function enablePreviewPassword() {
  passwordLogin = true;
  byId("entry-email-heading").textContent = "Вход в Neuroday";
  byId("entry-email-description").textContent = "Введите email и пароль тестовой учётной записи.";
  byId("preview-password-field").hidden = false;
  byId("preview-password").required = true;
  byId("entry-submit").textContent = "Войти";
  byId("entry-email-help").textContent = "Используйте выданную тестовую учётную запись.";
}

async function signInPreview() {
  const password = byId("preview-password");
  try {
    await request("/api/email/login", { method: "POST",
      data: { email: byId("entry-email").value.trim(), password: password.value } });
    await showSession(await request("/api/session"));
  } finally {
    password.value = "";
  }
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
  void entryAction(event.submitter, passwordLogin ? signInPreview : beginCode);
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
