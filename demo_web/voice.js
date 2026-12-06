"use strict";

const voiceButton = byId("assistant-speak");
const voiceCaption = byId("assistant-speak-caption");
const voiceStatus = byId("assistant-voice-status");
const voiceTypes = ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/mp4"];
let voiceState;

function configureVoice(session) {
  const available = Boolean(session.linked && session.voiceFixture && navigator.mediaDevices?.getUserMedia
    && window.MediaRecorder && voiceTypes.some(type => MediaRecorder.isTypeSupported(type)));
  voiceButton.disabled = !available;
  voiceButton.title = available ? "" : "Распознавание речи пока недоступно";
}

function cancelVoice() {
  const active = voiceState;
  voiceState = null;
  if (active) {
    clearTimeout(active.timeout);
    clearTimeout(active.uploadTimeout);
    active.upload?.abort();
    if (active.recorder?.state === "recording") active.recorder.stop();
    active.stream?.getTracks().forEach(track => track.stop());
  }
  voiceCaption.textContent = "Говорить";
  showNotice("", voiceStatus);
}

voiceButton.addEventListener("click", async () => {
  if (voiceState?.recorder?.state === "recording") {
    voiceState.recorder.stop();
    return;
  }
  if (voiceState || voiceButton.disabled || !state.csrf) return;
  const active = { csrf: state.csrf };
  voiceState = active;
  const current = () => voiceState === active && state.csrf === active.csrf;
  try {
    active.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    if (!current()) {
      active.stream.getTracks().forEach(track => track.stop());
      return;
    }
    const mimeType = voiceTypes.find(type => MediaRecorder.isTypeSupported(type));
    const recorder = new MediaRecorder(active.stream, { mimeType, audioBitsPerSecond: 32000 });
    active.recorder = recorder;
    const chunks = [];
    recorder.addEventListener("dataavailable", event => {
      if (event.data.size) chunks.push(event.data);
    });
    recorder.addEventListener("error", () => {
      if (!current()) return;
      cancelVoice();
      showNotice("Не удалось записать звук.", voiceStatus);
    }, { once: true });
    recorder.addEventListener("stop", async () => {
      clearTimeout(active.timeout);
      active.stream.getTracks().forEach(track => track.stop());
      if (!current()) return;
      voiceCaption.textContent = "Говорить";
      showNotice("Распознаю запись…", voiceStatus);
      try {
        const recording = new Blob(chunks, { type: mimeType.split(";")[0] });
        if (!recording.size || recording.size > 131072) throw new Error();
        active.upload = new AbortController();
        active.uploadTimeout = setTimeout(() => active.upload.abort(), 15000);
        const response = await fetch("/api/fixture/voice", {
          method: "POST", credentials: "same-origin", cache: "no-store",
          headers: { "X-CSRF-Token": active.csrf }, body: recording, signal: active.upload.signal,
        });
        if (!response.ok) throw new Error();
        const { transcript } = await response.json();
        if (!current()) return;
        const input = byId("assistant-command");
        if (input.value.trim()) {
          showNotice("Распознано: " + transcript, voiceStatus);
        } else {
          input.value = transcript;
          input.focus();
          showNotice("Проверьте распознанный текст перед отправкой.", voiceStatus);
        }
      } catch {
        if (current()) showNotice("Не удалось распознать запись.", voiceStatus);
      } finally {
        clearTimeout(active.uploadTimeout);
        if (current()) voiceState = null;
      }
    }, { once: true });
    recorder.start();
    voiceCaption.textContent = "Остановить";
    showNotice("Идёт запись.", voiceStatus);
    active.timeout = setTimeout(() => {
      if (current() && recorder.state === "recording") recorder.stop();
    }, 8000);
  } catch {
    if (!current()) return;
    cancelVoice();
    showNotice("Не удалось получить доступ к микрофону.", voiceStatus);
  }
});

window.addEventListener("pagehide", cancelVoice);
