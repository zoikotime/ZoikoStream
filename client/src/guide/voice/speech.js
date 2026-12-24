// Browser-only speech helpers for the Guide chatbots (Web Speech API: no service, no key, no
// backend). Pure functions plus thin guards, so they are unit-testable and safe where the API
// is missing (SSR, jsdom, older browsers).

export const LANG = "en-GB"; // read-aloud voice
export const RECOGNITION_LANG = "en-IN"; // what the mic listens for (Indian English)

export function getRecognitionCtor() {
  if (typeof window === "undefined") return null;
  return window.SpeechRecognition || window.webkitSpeechRecognition || null;
}

export function getSynth() {
  if (typeof window === "undefined") return null;
  return window.speechSynthesis && window.SpeechSynthesisUtterance ? window.speechSynthesis : null;
}

// Voice policy: a UK English FEMALE voice, or silence. Never another voice.
const FEMALE = /\b(female|serena|kate|sonia|libby|hazel|fiona|samantha|karen|moira|victoria|aria|jenny|emma|amy|susan|stephanie|martha|tessa|catherine|lucy|kathy|zira)\b/i;
const MALE = /\b(male|daniel|alex|george|oliver|james|ryan|thomas|arthur|rishi|gordon|fred|ralph|tom|mark|david|guy|brian|christopher|eric|roger|steffan|aaron|liam|connor)\b/i;
const UK_NAME = /\b(UK|United Kingdom|British|Great Britain)\b/i;
// Tried in this order before falling back to the first matching voice.
const PREFERRED = [/google uk english female/i, /libby/i, /sonia/i, /hazel/i, /serena/i, /kate/i, /fiona/i];

export const isUkVoice = (v) => /^en[-_]gb$/i.test(v.lang || "") || UK_NAME.test(v.name || "");

export function pickVoice(voices) {
  const ok = (voices || []).filter((v) => isUkVoice(v) && FEMALE.test(v.name || "") && !MALE.test(v.name || ""));
  for (const re of PREFERRED) {
    const hit = ok.find((v) => re.test(v.name));
    if (hit) return hit;
  }
  return ok[0] || null;
}

// Spoken text: no markup, links, emoji or symbols — letters, digits, spaces and ' , . ! ? £ -
export function cleanForSpeech(text) {
  return String(text ?? "")
    .replace(/<[^>]*>/g, " ")
    .replace(/(?:https?:\/\/|www\.)\S+/gi, " ")
    .replace(/[^\p{L}\p{N}\s',.!?£-]/gu, " ")
    .replace(/\s+/g, " ")
    .trim();
}

export function cancelSpeech() {
  try {
    getSynth()?.cancel();
  } catch {
    /* nothing to cancel */
  }
}

// Speaks one reply, cancelling whatever is still playing so replies never overlap.
export function speakText(text, voice, onEnd) {
  const synth = getSynth();
  if (!synth || !voice) return false;
  synth.cancel();
  const clean = cleanForSpeech(text);
  if (!clean) return false;
  const u = new window.SpeechSynthesisUtterance(clean);
  u.voice = voice;
  u.lang = LANG;
  u.rate = 0.9;
  u.pitch = 1.06;
  if (onEnd) {
    u.onend = onEnd;
    u.onerror = onEnd;
  }
  synth.speak(u);
  return true;
}
