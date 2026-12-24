// Voice for a Guide chat: speech-to-text (mic) and spoken replies (text-to-speech), both from
// the browser's Web Speech API. One instance per chat surface.
//
//   const voice = useVoice({ onTranscript: send, active: open });
//   useSpokenReplies(entries, voice.speak);
//
// `active` false (chat closed or minimised) cancels speech and stops the microphone.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { RECOGNITION_LANG, cancelSpeech, getRecognitionCtor, getSynth, pickVoice, speakText } from "./speech";

const MUTE_KEY = "zs.guide.voiceMuted";

const readMuted = () => {
  try {
    return window.localStorage.getItem(MUTE_KEY) === "1";
  } catch {
    return false;
  }
};
const writeMuted = (v) => {
  try {
    window.localStorage.setItem(MUTE_KEY, v ? "1" : "0");
  } catch {
    /* private mode: the choice lasts for this page only */
  }
};

export default function useVoice({ onTranscript, active = true } = {}) {
  const [listening, setListening] = useState(false);
  const [status, setStatusText] = useState("");
  const [toast, setToastText] = useState("");
  const [muted, setMuted] = useState(readMuted);
  const [canSpeak, setCanSpeak] = useState(false); // a matching voice exists in this browser
  const [playing, setPlaying] = useState(null); // key of the message being read aloud

  const recRef = useRef(null);
  const sentRef = useRef(false); // this mic press has already produced its message
  const interimRef = useRef("");
  const voiceRef = useRef(null);
  const mutedRef = useRef(muted);
  const playingRef = useRef(null);
  const transcriptRef = useRef(onTranscript);
  const statusTimer = useRef(0);
  const toastTimer = useRef(0);
  useLayoutEffect(() => {
    transcriptRef.current = onTranscript;
    mutedRef.current = muted;
    playingRef.current = playing;
  });

  const supported = !!getRecognitionCtor();

  const flashStatus = useCallback((text, ms) => {
    window.clearTimeout(statusTimer.current);
    setStatusText(text);
    if (ms) statusTimer.current = window.setTimeout(() => setStatusText(""), ms);
  }, []);
  const flashToast = useCallback((text, ms) => {
    window.clearTimeout(toastTimer.current);
    setToastText(text);
    toastTimer.current = window.setTimeout(() => setToastText(""), ms);
  }, []);

  // Voices load asynchronously: choose again whenever the list changes.
  useEffect(() => {
    const synth = getSynth();
    if (!synth) return undefined;
    const load = () => {
      voiceRef.current = pickVoice(synth.getVoices());
      setCanSpeak(!!voiceRef.current);
    };
    load();
    synth.addEventListener?.("voiceschanged", load);
    return () => synth.removeEventListener?.("voiceschanged", load);
  }, []);

  const stopListening = useCallback(() => {
    try {
      recRef.current?.abort();
    } catch {
      /* already stopped */
    }
  }, []);

  const speak = useCallback((text) => {
    if (mutedRef.current || !voiceRef.current) return;
    speakText(text, voiceRef.current);
  }, []);

  // The speaker button under a reply: reads that message, or stops it if it is already playing.
  // An explicit click plays even while auto-speak is muted.
  const speakMessage = useCallback((key, text) => {
    if (!voiceRef.current) return;
    if (playingRef.current === key) {
      cancelSpeech();
      setPlaying(null);
      return;
    }
    const ok = speakText(text, voiceRef.current, () => setPlaying((k) => (k === key ? null : k)));
    setPlaying(ok ? key : null);
  }, []);

  const ensureRecognition = useCallback(() => {
    if (recRef.current) return recRef.current;
    const SR = getRecognitionCtor();
    if (!SR) return null;
    const rec = new SR();
    rec.lang = RECOGNITION_LANG;
    rec.continuous = false;
    rec.interimResults = false;
    rec.maxAlternatives = 1;
    // One mic press sends one message. Some browsers report interim guesses ("How", "Hope to
    // jo") even with interimResults off: only a final result is sent, and an interim one only
    // if the session ends without ever producing a final.
    const deliver = (text) => {
      if (sentRef.current || !text) return;
      sentRef.current = true;
      flashStatus(`✅ Heard: "${text}"`, 0);
      transcriptRef.current?.(text);
    };
    rec.onstart = () => {
      sentRef.current = false;
      interimRef.current = "";
      setListening(true);
      flashStatus("🎙️ Listening… speak now", 0);
    };
    rec.onresult = (e) => {
      let finalText = "";
      let interim = "";
      for (let i = e.resultIndex || 0; i < (e.results?.length || 0); i += 1) {
        const r = e.results[i];
        const t = (r?.[0]?.transcript || "").trim();
        if (!t) continue;
        if (r.isFinal === false) interim = t;
        else finalText = `${finalText} ${t}`.trim();
      }
      if (finalText) deliver(finalText);
      else if (interim) interimRef.current = interim;
    };
    rec.onend = () => {
      deliver(interimRef.current);
      setListening(false);
      window.clearTimeout(statusTimer.current);
      statusTimer.current = window.setTimeout(() => setStatusText(""), 3000);
    };
    rec.onerror = (e) => {
      setListening(false);
      if (e.error === "aborted") return; // we stopped it (chat closed / toggled)
      flashStatus(e.error === "no-speech" ? "No speech detected." : `Mic error: ${e.error}`, 3500);
    };
    recRef.current = rec;
    return rec;
  }, [flashStatus]);

  const toggleMic = useCallback(() => {
    const rec = ensureRecognition();
    if (!rec) {
      flashStatus("Speech not supported in this browser.", 3000);
      return;
    }
    if (listening) {
      rec.stop();
      return;
    }
    try {
      cancelSpeech(); // never listen to our own voice
      rec.start();
    } catch {
      flashStatus("Mic busy — try again.", 3000);
    }
  }, [ensureRecognition, listening, flashStatus]);

  const toggleMute = useCallback(() => {
    const next = !mutedRef.current;
    mutedRef.current = next;
    setMuted(next);
    writeMuted(next);
    if (next) cancelSpeech();
    flashToast(next ? "🔇 Voice muted" : "🔊 Voice on", 2200);
  }, [flashToast]);

  // Closed or minimised: stop talking and stop listening.
  useEffect(() => {
    if (active) return;
    cancelSpeech();
    stopListening();
  }, [active, stopListening]);

  useEffect(() => () => {
    cancelSpeech();
    stopListening();
    window.clearTimeout(statusTimer.current);
    window.clearTimeout(toastTimer.current);
  }, [stopListening]);

  return useMemo(
    () => ({ supported, listening, status, toast, muted, canSpeak, playing, speak, speakMessage, toggleMic, toggleMute }),
    [supported, listening, status, toast, muted, canSpeak, playing, speak, speakMessage, toggleMic, toggleMute],
  );
}

// Speaks each NEW bot reply once. `entries` is [{id, text}] of finished bot messages. What was
// already on screen when the chat mounted is never read out, and a big batch (a restored
// conversation) is marked as seen without speaking.
export function useSpokenReplies(entries, speak) {
  const seen = useRef(null);
  useEffect(() => {
    if (seen.current === null) {
      seen.current = new Set(entries.map((e) => e.id));
      return;
    }
    const fresh = entries.filter((e) => !seen.current.has(e.id));
    entries.forEach((e) => seen.current.add(e.id));
    if (fresh.length > 0 && fresh.length <= 2) speak(fresh[fresh.length - 1].text);
  }, [entries, speak]);
}

// The welcome greeting, spoken once the first time the chat is open and showing it.
export function useSpokenGreeting(text, shouldSpeak, speak) {
  const done = useRef(false);
  useEffect(() => {
    if (done.current || !shouldSpeak || !text) return;
    done.current = true;
    speak(text);
  }, [text, shouldSpeak, speak]);
}
