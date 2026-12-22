// Voice controls shared by the Guide chats. Styled by voice.css; every colour falls back to the
// host chat's own tokens.
import { Mic, MicOff, Square, Volume2, VolumeX } from "lucide-react";
import "./voice.css";

export function MicButton({ voice, className = "" }) {
  return (
    <button
      type="button"
      className={`zv-mic${voice.listening ? " listening" : ""} ${className}`.trim()}
      aria-label="Voice input"
      aria-pressed={voice.listening}
      title={voice.supported ? "Voice input" : "Speech not supported in this browser"}
      onClick={voice.toggleMic}
    >
      {voice.supported ? <Mic aria-hidden="true" /> : <MicOff aria-hidden="true" />}
    </button>
  );
}

// "Mute voice" / "Unmute voice" — an icon button for headers, a labelled row for menus.
export function MuteButton({ voice, className = "", labelled = false, plain = false, onDone }) {
  const label = voice.muted ? "Unmute voice" : "Mute voice";
  const Icon = voice.muted ? VolumeX : Volume2;
  return (
    <button
      type="button"
      role={labelled ? "menuitem" : undefined}
      className={`${labelled || plain ? "" : "zv-mute"} ${className}`.trim() || undefined}
      aria-label={label}
      aria-pressed={labelled ? undefined : voice.muted}
      title={label}
      onClick={() => {
        voice.toggleMute();
        onDone?.();
      }}
    >
      <Icon aria-hidden="true" />
      {labelled && label}
    </button>
  );
}

// The speaker button under a bot reply: reads that message aloud; press again to stop.
// Renders nothing when this browser has no speech output.
export function SpeakButton({ voice, id, text, className = "" }) {
  if (!voice?.canSpeak || !text) return null;
  const on = voice.playing === id;
  const label = on ? "Stop reading aloud" : "Read this reply aloud";
  return (
    <button
      type="button"
      className={`zv-speak${on ? " playing" : ""} ${className}`.trim()}
      aria-label={label}
      aria-pressed={on}
      title={label}
      onClick={() => voice.speakMessage(id, text)}
    >
      {on ? <Square aria-hidden="true" fill="currentColor" /> : <Volume2 aria-hidden="true" />}
    </button>
  );
}

// One polite line: a toast (mute state) wins over the mic status while it shows.
export function VoiceStatus({ voice, className = "" }) {
  const text = voice.toast || voice.status;
  return (
    <p className={`zv-status ${className}`.trim()} role="status" aria-live="polite" hidden={!text}>
      {text}
    </p>
  );
}
