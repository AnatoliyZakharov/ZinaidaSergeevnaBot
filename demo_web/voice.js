"use strict";

const voiceButton = byId("assistant-speak");
const voiceCaption = byId("assistant-speak-caption");
const voiceStatus = byId("assistant-voice-status");
const voiceTypes = ["audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/mp4"];
let voiceState;
let voicePcm;

function configureVoice(session) {
  voicePcm = Boolean(session.voicePcm && !session.voiceFixture);
  const available = Boolean(session.linked && (session.voiceFixture || voicePcm && window.OfflineAudioContext)
    && navigator.mediaDevices?.getUserMedia
    && window.MediaRecorder && voiceTypes.some(type => MediaRecorder.isTypeSupported(type)));
  voiceButton.disabled = !available;
  voiceButton.title = available ? "" : "Распознавание речи пока недоступно";
}

async function speechPcm(recording) {
  const decoder = new OfflineAudioContext(1, 1, 16000);
  const audio = await decoder.decodeAudioData(await recording.arrayBuffer());
  if (!audio.length || audio.length > 144000) throw new Error();
  const context = new OfflineAudioContext(1, audio.length, 16000);
  const source = context.createBufferSource();
  source.buffer = audio;
  source.connect(context.destination);
  source.start();
  const samples = (await context.startRendering()).getChannelData(0);
  const bytes = new DataView(new ArrayBuffer(samples.length * 2));
  samples.forEach((value, index) => {
    const sample = Math.max(-1, Math.min(1, value));
    bytes.setInt16(index * 2, sample * (sample < 0 ? 32768 : 32767), true);
  });
  return new Blob([bytes], {type: "application/octet-stream"});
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
  const active = { csrf: state.csrf, pcm: voicePcm };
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
        const audio = active.pcm ? await speechPcm(recording) : recording;
        if (!current()) return;
        active.upload = new AbortController();
        active.uploadTimeout = setTimeout(() => active.upload.abort(), 15000);
        const response = await fetch(active.pcm ? "/api/assistant/voice" : "/api/fixture/voice", {
          method: "POST", credentials: "same-origin", cache: "no-store",
          headers: { "X-CSRF-Token": active.csrf }, body: audio, signal: active.upload.signal,
        });
        if (response.status === 401) return restartPage(true);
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
