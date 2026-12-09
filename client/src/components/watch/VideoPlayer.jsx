// client/src/components/watch/VideoPlayer.jsx
// Large "broadcast" player surface. Live indicator, play/pause, volume control, a scrubber,
// and real fullscreen. When `watch` carries a live LiveKit token (GET /events/{id}/watch),
// this connects and renders the host's camera/mic via useLiveKitViewer. Once the event has
// ended, `watch.recording_url` (a time-limited signed GCS link — see services/livekit.py
// signed_url) plays back through a plain <video>, with the scrubber driven by its real
// currentTime/duration. No recording_url (never captured, or LiveKit egress unavailable) ->
// honest "no recording available" placeholder, never a fake scrubber.
import { useCallback, useEffect, useRef, useState } from "react";
import {
  FiPlay,
  FiPause,
  FiVolume2,
  FiVolume1,
  FiVolumeX,
  FiMaximize,
  FiMinimize,
  FiSettings,
  FiX,
  FiRotateCcw,
  FiChevronRight,
  FiCheck,
  FiMonitor,
  FiMic,
  FiMicOff,
  FiPauseCircle,
  FiWifi,
  FiClock,
  FiSlash,
} from "react-icons/fi";
import { cx } from "../../ui/tokens";
import { useViewerLanguage } from "../../pages/watch/viewerLanguage";
import { initials } from "../../data/watch";
import useLiveKitViewer, { resolveQuality } from "../../hooks/useLiveKitViewer";
import usePlaybackQoe, { usePlayerVisible } from "../../hooks/usePlaybackQoe";
import { isViewerPause, mediaErrorReason, playRejectionReason } from "../../data/playbackQoe";
import useMediaQuery from "../../hooks/useMediaQuery";
import Overlay from "../../ui/Overlay";
import Logo from "../../ui/Logo";

const STAGE = {
  violet: "from-violet-900 via-slate-900 to-black",
  emerald: "from-emerald-900 via-slate-900 to-black",
  blue: "from-blue-900 via-slate-900 to-black",
  amber: "from-amber-900 via-slate-900 to-black",
  indigo: "from-indigo-900 via-slate-900 to-black",
  rose: "from-rose-900 via-slate-900 to-black",
};

// Overlay badge skin, shared by the LIVE/REPLAY chip and the viewer counter so they always
// match. Solid-dark in both themes on purpose — these sit on video, not on the page.
const BADGE = "rounded-lg bg-black/55 px-2.5 py-1 text-xs font-semibold text-white shadow-sm ring-1 ring-white/10 backdrop-blur-md";

// Control-bar icon button: a 48×48 hit area (ZST-SPEC-VAP-001 §6.4 critical controls),
// quiet hover wash, brand tint on hover, and a focus ring that shows on video.
const CTRL =
  "grid h-12 w-12 place-items-center rounded-lg transition duration-150 hover:bg-white/15 hover:text-emerald-400 active:scale-95 motion-reduce:transition-none motion-reduce:active:scale-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-400";
// A row in the settings menu: also 48px tall.
const MENU_ROW = "flex min-h-12 w-full items-center justify-between rounded-lg px-3 text-left hover:bg-white/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-400";

// What a playback failure is called when the player reports it (moderation._playback_report
// accepts exactly these). Classified from what the viewer hook already knows; nothing more.
const failureKind = (message, everConnected) => {
  const m = String(message || "").toLowerCase();
  if (m.includes("another tab") || m.includes("removed") || m.includes("has ended")) return "disconnected";
  return everConnected ? "media" : "connect";
};

function VolumeIcon({ muted, volume }) {
  if (muted || volume === 0) return <FiVolumeX />;
  return volume < 50 ? <FiVolume1 /> : <FiVolume2 />;
}

const fmtTime = (secs) => {
  const s = Math.max(0, Math.floor(secs || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  return h > 0
    ? `${h}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`
    : `${m}:${String(r).padStart(2, "0")}`;
};

export default function VideoPlayer({ event, viewers, watch, onStage = false,
                                     unmuteRequest = null, onAnswerUnmute, onMuteChange,
                                     interrupted = false, onPlaybackStart, onPlaybackFailure,
                                     onNoticeChange, children }) {
  const { t } = useViewerLanguage();
  const isLive = event.status === "Live";
  const isEnded = event.status === "Completed";
  // The TOKEN is the gate, not a status string. GET /events/:id/watch only issues
  // livekit_token when the backend has decided this visitor may stream right now
  // (routers/events.py::watch_event's can_stream — which deliberately includes
  // status "degraded", so a viewer can sit connected and recover automatically once the
  // producer's media comes back). This used to also require watch.status === "live", which
  // threw that away: the moment services/broadcast.py's sampler marked an event "degraded"
  // (its normal reaction to a producer that isn't publishing), canStream went false, the
  // <video> element below was never mounted, useLiveKitViewer was never enabled, and the
  // page sat on the host placeholder with a "PREVIEW" badge — for an event the backend was
  // still streaming and still handing out tokens for. Recovery needed a manual reload,
  // because nothing re-armed when the host came back. Honest liveness messaging comes from
  // media_status (see the placeholder below), never from refusing to connect.
  const canStream = Boolean(watch?.livekit_token && watch?.livekit_url && !isEnded);
  const canReplay = isEnded && Boolean(watch?.recording_url);

  // Starts muted: an autoplaying <video> (playing=true, no click yet) with sound is blocked
  // outright by the browser — play() rejects with NotAllowedError and audio never starts.
  // Muted autoplay is always allowed; unmuteButton's onClick is a real user gesture, so
  // unmuting from there is guaranteed to work. Same reasoning every major video site uses.
  const [muted, setMuted] = useState(true);
  const [volume, setVolume] = useState(80);
  // Live audio plays through the hook's own <audio> elements, not the <video>, and the player
  // never passed its mute/volume to them — so the Mute button and the volume slider did
  // nothing to what the viewer heard. They do now, but only once the viewer has TOUCHED one
  // of them: until then the hook's elements keep exactly their previous behaviour (playing
  // at full volume), so nobody who hears the stream today hears less of it on first load.
  const [muteTouched, setMuteTouched] = useState(false);

  // The live player's quality measurement (liveQoe below) is created after this hook, from
  // its outputs; the hook's connection/subscription failures reach it through this relay.
  const liveFailRef = useRef(null);
  const onStreamFailure = useCallback((reason) => liveFailRef.current?.(reason), []);

  const {
    mediaRef, connected, reconnecting, hasVideo, hasAudio, error: streamError,
    streamPaused = false, stopped = false,
    micOn, micError, toggleMic, enableMic, micLive,
    videoLayers, hasVideoPublication, quality, selectQuality,
    captions = { available: false, text: "" },
  } = useLiveKitViewer({
    enabled: canStream,
    url: watch?.livekit_url,
    token: watch?.livekit_token,
    // The host promoted this viewer to speaker — see EventWatch.jsx, which derives this
    // from the viewer's own presence record (participants[you.identity]). The hook does
    // the actual mic capture + publish; this component only needs to show the control.
    canPublish: canStream && onStage,
    // Reports this speaker's OWN mute state to the server so the host renders presence
    // rather than a guess. The host console never writes this for somebody else.
    onMuteChange,
    onFailure: onStreamFailure,
    audioMuted: muteTouched ? muted : false,
    audioVolume: muteTouched ? volume : 100,
  });
  const [showCaptions, setShowCaptions] = useState(true);

  // ── Broadcaster interruption (ZST-SPEC-VAP-001 §6.3) ────────────────────────────────────
  // `interrupted` is the server's word for it (the host paused, or the producer's media was
  // confirmed down — EventWatch.jsx). `mediaLost` is this player's own observation: it HAD the
  // host's media, it is still connected to the room, and the media is gone. Either way the
  // viewer is told the same calm thing and the player stays exactly where it is. "Had media"
  // is what keeps a broadcast's normal warm-up ("Waiting for the host's camera…") from
  // reading as an interruption.
  const [hadMedia, setHadMedia] = useState(false);
  if ((hasVideo || hasAudio) && !hadMedia) setHadMedia(true);
  const mediaLost = canStream && connected && hadMedia && !hasVideo && !hasAudio && !reconnecting;
  const showInterruption = canStream && (interrupted || mediaLost);
  const statusNotice = showInterruption
    ? { icon: FiPauseCircle, text: t("paused") }
    : canStream && reconnecting ? { icon: FiWifi, text: t("reconnecting") } : null;
  // The page's persistent read-aloud control speaks this sentence while it is showing.
  const noticeText = statusNotice?.text || null;
  useEffect(() => {
    onNoticeChange?.(noticeText);
  }, [noticeText, onNoticeChange]);
  useEffect(() => () => onNoticeChange?.(null), [onNoticeChange]);

  // ── Playback QoE, reported by the player itself (EventWatch -> playback.report) ─────────
  // Time to first frame: from the moment this page was allowed to stream to the first remote
  // track. Reported once. A failure: each distinct error the viewer hook surfaces, once.
  const streamStartRef = useRef(null);
  const startupSentRef = useRef(false);
  const everConnectedRef = useRef(false);
  const lastFailureRef = useRef(null);
  useEffect(() => {
    if (canStream && streamStartRef.current == null) streamStartRef.current = performance.now();
  }, [canStream]);
  useEffect(() => {
    if (connected) everConnectedRef.current = true;
  }, [connected]);
  useEffect(() => {
    if (!(hasVideo || hasAudio) || startupSentRef.current || streamStartRef.current == null) return;
    startupSentRef.current = true;
    onPlaybackStart?.(Math.round(performance.now() - streamStartRef.current));
  }, [hasVideo, hasAudio, onPlaybackStart]);
  useEffect(() => {
    if (!canStream || !streamError || streamError === lastFailureRef.current) return;
    lastFailureRef.current = streamError;
    onPlaybackFailure?.(failureKind(streamError, everConnectedRef.current));
  }, [canStream, streamError, onPlaybackFailure]);

  const replayRef = useRef(null);
  const [replayStarted, setReplayStarted] = useState(false); // stays true once clicked, so
  // pausing mid-watch shows the frozen frame + resume overlay, not the "click to start" gate
  const [replayTime, setReplayTime] = useState(0);
  const [replayDuration, setReplayDuration] = useState(watch?.recording_duration_seconds || 0);

  const wrapRef = useRef(null);
  const [playing, setPlaying] = useState(isLive);
  // "Not now" on the speak invitation. The dismissal is scoped to the ONE invitation it
  // answered, rather than being a boolean that something has to remember to reset: a new
  // stage grant, or the host asking again, produces a different key and so is not covered
  // by it. Derived during render, so there is no effect and no stale flag to clear.
  const [dismissedInvite, setDismissedInvite] = useState(null);
  // Identifies THIS invitation: the stage grant, plus the timestamp of any explicit host
  // request. A second request from the host changes it, so a prior "Not now" stops applying.
  const inviteKey = `${onStage ? "stage" : "off"}:${unmuteRequest?.at || 0}`;
  const [fs, setFs] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [settingsPage, setSettingsPage] = useState("main");
  const settingsBtnRef = useRef(null);
  const settingsRef = useRef(null);
  // Phones get a bottom sheet instead of the in-player popover. A media query, not a `sm:`
  // class, because the two presentations render in DIFFERENT PLACES in the DOM — the sheet
  // is portalled to <body> so it escapes the player's `overflow-hidden` — and rendering
  // both would duplicate every control in the accessibility tree.
  const isPhone = useMediaQuery("(max-width: 639.98px)");
  const closeSettings = useCallback(() => {
    setShowSettings(false);
    setSettingsPage("main");
  }, []);
  const [playbackSpeed, setPlaybackSpeed] = useState(1);

  // ── Viewer-side playback quality (hooks/usePlaybackQoe.js -> /organization/playback) ─────
  // One measured session per mode, each on the token GET /events/:id/watch gave this
  // audience member with the media — staff get none, so they are never measured. This block
  // only reports the player's facts; what counts as a start, a stall or neither is decided in
  // data/playbackQoe.js. Separate from the onPlaybackStart/onPlaybackFailure reports above,
  // which feed the live session ledger, not this.
  const playerVisible = usePlayerVisible(wrapRef);

  // Live. Playing = the room is up, the watched video is not paused by the SFU (or, with no
  // video, audio is arriving), and the first frame has actually played — a room connection
  // or a subscribed track alone is not playback.
  const [liveRendered, setLiveRendered] = useState(false);
  // ...and again after every drop of the link. useLiveKitViewer's Reconnected handler (and a
  // retry's new room) detaches and re-attaches the video, so the element plays a fresh first
  // frame — its `playing` event again — and the wait for it is part of the stall, not watch
  // time. Reset on the DROP only (an edge, not "while down"): on the first connect the first
  // frame may legitimately play before `connected` lands.
  const liveLinkUp = connected && !reconnecting;
  const [liveLinkWasUp, setLiveLinkWasUp] = useState(liveLinkUp);
  if (liveLinkUp !== liveLinkWasUp) {
    setLiveLinkWasUp(liveLinkUp);
    if (!liveLinkUp) setLiveRendered(false);
  }
  // An audio-only broadcast (no video published at all) has no frame to wait for: its
  // attached audio track is the media.
  if (!liveRendered && canStream && hasAudio && !hasVideo && !hasVideoPublication) setLiveRendered(true);
  const liveQoe = usePlaybackQoe({
    token: watch?.qoe_token,
    active: canStream,
    // `playing` follows the <video> itself (its onPause/onPlay below), so a pause from media
    // keys, the OS, Picture-in-Picture or headphones is a pause here too — never a stall, and
    // never watch time.
    intent: playing,
    visible: playerVisible,
    // The broadcaster's media is gone (the server says so, or nothing is published, which
    // is also "waiting for the host's camera"): not a delivery stall, and not startup time.
    interrupted: showInterruption || (connected && !reconnecting && !hasVideo && !hasAudio),
    flowing: liveLinkUp && liveRendered && (hasVideo ? !streamPaused : hasAudio),
    // The room is gone for good, or the event completed under the viewer (which also ends
    // this session, canStream going false): the stream ending is not a stall, so a viewer
    // who was mid-reconnect at that moment is not charged for it.
    ended: stopped || isEnded,
  });
  const liveFail = liveQoe.fail;
  useEffect(() => {
    liveFailRef.current = liveFail;
  }, [liveFail]);

  // Replay: a file in an HTML5 <video>, measured from that element's own media events.
  const [replayFlowing, setReplayFlowing] = useState(false);
  const [replaySeeking, setReplaySeeking] = useState(false);
  const [replayDone, setReplayDone] = useState(false);
  const { fail: replayFail } = usePlaybackQoe({
    token: watch?.qoe_token,
    active: canReplay && replayStarted,
    // Follows the element too (onPause/onPlay on the replay <video>): a pause that did not
    // come from this page's button used to leave `playing` on and read as rebuffering.
    intent: playing,
    visible: playerVisible,
    seeking: replaySeeking,
    flowing: replayFlowing,
    ended: replayDone,
  });

  // Dismiss desktop Settings popover on outside pointer/click or Escape.
  // Phone sheet dismissal is handled by <Overlay> (backdrop click + Escape stack).
  useEffect(() => {
    if (!showSettings || isPhone) return undefined;

    const handleOutside = (e) => {
      if (
        settingsRef.current?.contains(e.target) ||
        settingsBtnRef.current?.contains(e.target)
      ) {
        return;
      }
      closeSettings();
    };

    const handleKeyDown = (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        closeSettings();
        settingsBtnRef.current?.focus();
      }
    };

    document.addEventListener("pointerdown", handleOutside);
    document.addEventListener("mousedown", handleOutside);
    document.addEventListener("click", handleOutside);
    document.addEventListener("keydown", handleKeyDown);

    return () => {
      document.removeEventListener("pointerdown", handleOutside);
      document.removeEventListener("mousedown", handleOutside);
      document.removeEventListener("click", handleOutside);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [showSettings, isPhone, closeSettings]);

  const progress =
    canReplay && replayDuration
      ? (replayTime / replayDuration) * 100
      : 0;

  // `playing` only seeds from `isLive` at mount (see useState(isLive) above) — it never
  // notices a LIVE EVENT ending under it without a remount. Left alone, the live stream's
  // playing=true survives straight into the ended state: showPlaceholder's `isEnded &&
  // !playing` check then never passes, so the placeholder falls through to the stale
  // "Host"/streaming caption instead of "This event has ended". A page refresh used to
  // paper over this by remounting with isLive already false. React's own pattern for
  // "adjusting state when a prop changes" (react.dev/learn/you-might-not-need-an-effect) —
  // same one EventWatch's loadedEventId reset uses — rather than a setState-in-effect: this
  // only fires on the actual live->ended transition, so it never stomps on a viewer who
  // already clicked "Watch the replay".
  const [wasEnded, setWasEnded] = useState(isEnded);
  if (isEnded !== wasEnded) {
    setWasEnded(isEnded);
    if (isEnded) setPlaying(false);
  }

  useEffect(() => {
    const onFs = () => {
      setFs(Boolean(document.fullscreenElement));
      closeSettings();
    };

    document.addEventListener("fullscreenchange", onFs);

    return () => {
      document.removeEventListener("fullscreenchange", onFs);
    };
  }, [closeSettings]);

  useEffect(() => {
    const video = canStream ? mediaRef.current : replayRef.current;

    if (!video) return undefined;

    const onWebkitBeginFullscreen = () => {
      setFs(true);
      closeSettings();
    };
    const onWebkitEndFullscreen = () => {
      setFs(false);
      closeSettings();
    };

    video.addEventListener(
      "webkitbeginfullscreen",
      onWebkitBeginFullscreen
    );

    video.addEventListener(
      "webkitendfullscreen",
      onWebkitEndFullscreen
    );

    return () => {
      video.removeEventListener(
        "webkitbeginfullscreen",
        onWebkitBeginFullscreen
      );

      video.removeEventListener(
        "webkitendfullscreen",
        onWebkitEndFullscreen
      );
    };
  }, [canStream, mediaRef, replayStarted]);

  // Real playback: mirror play/pause/volume state onto the actual <video> element —
  // whichever one is live right now (the LiveKit stream, or the recorded replay).
  useEffect(() => {
    if (!canStream || !mediaRef.current) return;
    if (playing) {
      // Rejection isn't always the expected "blocked pre-interaction" case this is muted
      // for — logging it (not just swallowing it) means a genuinely different autoplay
      // failure leaves a trace instead of nothing. Reverting `playing` to false keeps the
      // visible play/pause button honest: without this, the button showed "playing" while
      // the element sat paused, with no way to tell from the UI.
      mediaRef.current.play().catch((e) => {
        console.warn("Live video play() rejected:", e?.name || e);
        setPlaying(false);
        if (e?.name === "NotAllowedError") onPlaybackFailure?.("autoplay");
        liveFail(playRejectionReason(e));
      });
    } else {
      mediaRef.current.pause();
    }
  }, [canStream, playing, hasVideo, mediaRef, onPlaybackFailure, liveFail]);

  // livekit-client's own attachToElement() (called on every track.attach(), including a
  // reconnect's resubscribe) sets `element.muted = mediaStream.getAudioTracks().length ===
  // 0` as an autoplay-compliance side effect — the moment the audio track attaches, it
  // force-UNMUTES the element outright, silently overriding whatever the viewer had chosen.
  // Depending on hasVideo/hasAudio (flipped by useLiveKitViewer's TrackSubscribed/
  // Unsubscribed handlers, i.e. exactly when attach()/detach() run) re-asserts our own
  // muted/volume state right after LiveKit's reset instead of only reacting to the viewer's
  // own clicks — otherwise a track (re)attaching after the user muted quietly undoes it.
  useEffect(() => {
    if (!canStream || !mediaRef.current) return;
    mediaRef.current.muted = muted;
    mediaRef.current.volume = Math.min(1, Math.max(0, volume / 100));
  }, [canStream, muted, volume, mediaRef, hasVideo, hasAudio]);

  useEffect(() => {
    if (!canReplay || !replayRef.current) return;
    if (playing) {
      replayRef.current.play().catch((e) => {
        console.warn("Replay video play() rejected:", e?.name || e);
        setPlaying(false);
        replayFail(playRejectionReason(e));
      });
    } else {
      replayRef.current.pause();
    }
  }, [canReplay, playing, replayFail]);

  useEffect(() => {
    if (!canReplay || !replayRef.current) return;
    replayRef.current.muted = muted;
    replayRef.current.volume = Math.min(1, Math.max(0, volume / 100));
  }, [canReplay, muted, volume]);
  useEffect(() => {
    if (!canReplay || !replayRef.current) return;

    replayRef.current.playbackRate = playbackSpeed;
  }, [canReplay, playbackSpeed]);

  const togglePictureInPicture = async () => {
    const video = canStream ? mediaRef.current : replayRef.current;

    if (!video) return;

    try {
      if (document.pictureInPictureElement) {
        await document.exitPictureInPicture();
        return;
      }

      if (document.pictureInPictureEnabled && video.requestPictureInPicture) {
        await video.requestPictureInPicture();
      }
    } catch (error) {
      console.error("Picture-in-Picture failed:", error);
    }
  };
  const toggleFs = () => {
    if (document.fullscreenElement) {
      document.exitFullscreen?.();
      return;
    }

    const video = canStream ? mediaRef.current : replayRef.current;

    // iPhone / iPad Safari native fullscreen fallback
    if (video?.webkitEnterFullscreen) {
      video.webkitEnterFullscreen();
      return;
    }

    // Standard fullscreen for desktop/Android browsers
    if (wrapRef.current?.requestFullscreen) {
      wrapRef.current.requestFullscreen().catch(() => {});
    }
  };

  const onSeek = (pct) => {
    if (!canReplay || !replayRef.current || !replayDuration) return;
    replayRef.current.currentTime = (pct / 100) * replayDuration;
  };

  const showPlayOverlay = !playing || (!isLive && !isEnded);
  // !hasVideo && !hasAudio, not just !hasVideo: an audio-only stream (host's camera off, or
  // video simply hasn't attached yet while audio already has) used to stay stuck behind
  // "waiting for the host's camera" with no unmute prompt below ever appearing — the viewer
  // heard nothing and had no way to know why. Either track arriving is enough to drop the
  // placeholder.
  const showPlaceholder = canReplay ? !replayStarted : !canStream || (!hasVideo && !hasAudio);
  // Actually watchable right now, but silent because it started muted (autoplay policy) —
  // worth a visible nudge, since a silently-muted stream with no indicator reads as broken.
  // hasAudio alongside hasVideo for the same reason as showPlaceholder above.
  const showUnmutePrompt = muted && !showPlaceholder
    && ((canStream && (hasVideo || hasAudio)) || (canReplay && replayStarted));

  // The quality the menu should show as chosen. Resolved through the SAME function the hook
  // and applyQuality use, so the checkmark reports the rendition actually being requested
  // rather than the one that was clicked: a 1080p pick against a 720p ladder reads 720p here,
  // and a single-rendition stretch (screen share, or before layer metadata lands) reads Auto.
  const activeQuality = resolveQuality(videoLayers, quality);

  // ONE definition of the three settings pages, rendered by BOTH presentations below —
  // the desktop popover and the phone sheet. Written as JSX rather than a component so it
  // closes over the state and handlers it needs instead of drilling ten props, and so the
  // two surfaces cannot drift apart: a new option appears in both or in neither.
  const settingsBody = showSettings ? (
    <>
                  {settingsPage === "main" ? (
                    <>
                      {/* The popover has no chrome of its own, so it needs this title.
                          The phone sheet already has a header carrying the title and the
                          close button, and rendering both put "Settings" on screen twice. */}
                      {!isPhone && (
                        <div className="border-b border-white/10 px-3 py-2">
                          <p className="font-semibold">Settings</p>
                        </div>
                      )}

                      {/* Quality */}
                      <button
                        type="button"
                        onClick={() => setSettingsPage("quality")}
                        className={cx(MENU_ROW, "py-3")}
                      >
                        <div className="flex items-center gap-3">
                          <FiMonitor className="text-base text-white/80" />
                          <div>
                            <p className="font-medium">Quality</p>
                            {/* Was the literal string "Auto", so this row claimed Auto no
                                matter what the viewer had picked — the sub-page checkmark
                                and this line disagreed. Same `activeQuality` both places. */}
                            <p className="text-xs text-white/50">
                              {activeQuality === "auto" ? "Auto" : activeQuality}
                            </p>
                          </div>
                        </div>

                        <FiChevronRight className="text-white/50" />
                      </button>

                      {/* Playback speed */}
                      <button
                        type="button"
                        onClick={() => setSettingsPage("speed")}
                        className={cx(MENU_ROW, "py-3")}
                      >
                        <div>
                          <p className="font-medium">Playback speed</p>
                          <p className="text-xs text-white/50">
                            {playbackSpeed === 1 ? "Normal" : `${playbackSpeed}x`}
                          </p>
                        </div>

                        <FiChevronRight className="text-white/50" />
                      </button>

                      {/* Picture in Picture */}
                      <button
                        type="button"
                        onClick={togglePictureInPicture}
                        // Same condition that mounts <video ref={mediaRef}>/<video
                        // ref={replayRef}> below — refs can't be read during render (React
                        // doesn't know to re-render when a ref's .current changes, so a
                        // disabled-state derived from it can go stale), and this is the
                        // render-safe equivalent: the ref is populated exactly when one of
                        // these is true. togglePictureInPicture itself still no-ops safely
                        // on a null ref for the brief window before the element mounts.
                        disabled={!(canStream || canReplay)}
                        className={cx(MENU_ROW, "py-3 disabled:cursor-not-allowed disabled:opacity-40")}
                      >
                        <div>
                          <p className="font-medium">Picture-in-Picture</p>
                          <p className="text-xs text-white/50">
                            Watch while using other apps
                          </p>
                        </div>
                      </button>
                    </>
                  ) : settingsPage === "quality" ? (
                    <>
                      {/* Quality page */}
                      <div className="flex items-center gap-2 border-b border-white/10 px-2 py-2">
                        <button
                          type="button"
                          onClick={() => setSettingsPage("main")}
                          className="grid min-h-12 min-w-12 place-items-center rounded-md text-white/70 hover:bg-white/10 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-400"
                          aria-label="Back to settings"
                        >
                          ←
                        </button>

                        <p className="font-semibold">Quality</p>
                      </div>

                      {/* Built from the layers the publisher ACTUALLY sent
                          (publication.trackInfo.layers), never a fixed list — a 720p camera
                          simply has no 1080p layer, so an option only appears when there is
                          a real rendition behind it. Auto calls setVideoQuality(HIGH), which
                          is the call that releases a manual cap; a rendition calls
                          setVideoDimensions with that layer's real size, so every row is a
                          distinct request rather than the top row being a synonym for Auto
                          (see applyQuality). Either way it changes THIS viewer's subscription
                          in-session: no reload, no reconnect, and no effect on the publisher
                          or on anyone else watching. */}
                      <button
                        type="button"
                        onClick={() => { selectQuality("auto"); setSettingsPage("main"); }}
                        aria-pressed={activeQuality === "auto"}
                        className={MENU_ROW}
                      >
                        <span>Auto</span>
                        {activeQuality === "auto" && <FiCheck className="text-emerald-400" />}
                      </button>

                      {videoLayers.map((layer) => (
                        <button
                          key={layer.label}
                          type="button"
                          onClick={() => { selectQuality(layer.label); setSettingsPage("main"); }}
                          aria-pressed={activeQuality === layer.label}
                          className={MENU_ROW}
                        >
                          <span>{layer.label}</span>
                          {activeQuality === layer.label && <FiCheck className="text-emerald-400" />}
                        </button>
                      ))}

                      {videoLayers.length === 0 && (
                        <p className="px-3 pb-2 pt-2 text-[11px] leading-4 text-white/40">
                          {hasVideoPublication
                            ? // A real publication carrying one layer — screen share, or a
                              // publisher with simulcast off.
                              "This stream is being sent as a single rendition, so only Auto is available."
                            : // No remote video at all: Starting soon / PREVIEW, or the host
                              // has their camera off. Calling that a "single rendition"
                              // described a stream that was not arriving. The list fills in
                              // by itself once the host goes live — no refresh needed.
                              "Waiting for the host's video. Quality options appear once the stream starts."}
                        </p>
                      )}
                    </>
                  ) : (
                    <>
                      {/* Playback speed page */}
                      <div className="flex items-center gap-2 border-b border-white/10 px-2 py-2">
                        <button
                          type="button"
                          onClick={() => setSettingsPage("main")}
                          className="grid min-h-12 min-w-12 place-items-center rounded-md text-white/70 hover:bg-white/10 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-400"
                          aria-label="Back to settings"
                        >
                          ←
                        </button>

                        <p className="font-semibold">Playback speed</p>
                      </div>

                      {[0.5, 0.75, 1, 1.25, 1.5, 2].map((speed) => (
                        <button
                          key={speed}
                          type="button"
                          onClick={() => {
                            setPlaybackSpeed(speed);
                            setSettingsPage("main");
                          }}
                          aria-pressed={playbackSpeed === speed}
                          className={MENU_ROW}
                        >
                          <span>{speed === 1 ? "Normal" : `${speed}x`}</span>

                          {playbackSpeed === speed && (
                            <FiCheck className="text-emerald-400" />
                          )}
                        </button>
                      ))}
                    </>
                  )}
    </>
  ) : null;

  return (
    <div
      ref={wrapRef}
      className={cx(
        "group relative aspect-video w-full overflow-hidden rounded-2xl bg-gradient-to-br shadow-xl shadow-slate-900/10 ring-1 ring-slate-200 dark:shadow-black/40 dark:ring-white/10",
        STAGE[event.accent] || STAGE.emerald
      )}
    >
      <div className="pointer-events-none absolute inset-0 bg-[radial-gradient(circle_at_50%_40%,rgba(255,255,255,0.12),transparent_60%)]" />

      {/* Real video, when there's a live stream to show. Sits under the placeholder/overlay
          layers and simply has nothing to paint until a track is actually subscribed. */}
      {canStream && (
        <video
          ref={mediaRef}
          autoPlay
          playsInline
          // Set here, not just in the effect below: React commits this BEFORE any
          // useEffect runs, so the element is muted from the instant it exists — the
          // effect's play() call (which fires before the effect that syncs .muted) would
          // otherwise see muted=false on first mount and get NotAllowedError-blocked.
          muted={muted}
          // The first frame actually playing — what starts a measured live session.
          onPlaying={() => setLiveRendered(true)}
          // The element is the truth about play/pause, whoever did it: media keys, the OS
          // media session, the Picture-in-Picture window, native fullscreen controls,
          // unplugged headphones, LiveKit resuming it after a background tab. `playing`
          // follows it, so the button reads right and a paused element is measured as
          // paused rather than as watch time (or as a stall across a reconnect). Not the
          // stream's own end, though: isViewerPause leaves an inactive MediaStream to
          // LiveKit's state, so a delivery problem is never filed as the viewer's pause.
          onPlay={() => setPlaying(true)}
          onPause={(e) => { if (isViewerPause(e.currentTarget)) setPlaying(false); }}
          onError={(e) => liveFail(mediaErrorReason(e.currentTarget.error?.code))}
          className={cx("absolute inset-0 h-full w-full object-contain bg-black", hasVideo ? "opacity-100" : "opacity-0")}
        />
      )}

      {/* Recorded replay — a signed GCS URL, so it plays like any other file. */}
      {canReplay && (
        <video
          ref={replayRef}
          src={watch.recording_url}
          playsInline
          muted={muted}
          onLoadedMetadata={(e) => setReplayDuration(e.currentTarget.duration || replayDuration)}
          onTimeUpdate={(e) => setReplayTime(e.currentTarget.currentTime || 0)}
          // Media events for the replay's quality measurement: playing vs buffering, seeks
          // (their buffering is not rebuffering), the end, and real media errors.
          // play/pause are the element's, whoever caused them (this page's button, media
          // keys, the OS, Picture-in-Picture, native iOS fullscreen, headphones): `playing`
          // follows them so the button stays honest and a pause is measured as a pause.
          // `waiting` — buffering while NOT paused — is the only thing that reads as a stall.
          onPlay={() => { setReplayDone(false); setReplayStarted(true); setPlaying(true); }}
          onPlaying={() => setReplayFlowing(true)}
          onWaiting={() => setReplayFlowing(false)}
          onPause={(e) => {
            // Reaching the end pauses the element just before `ended`; onEnded owns that.
            if (e.currentTarget.ended) return;
            setReplayFlowing(false);
            if (isViewerPause(e.currentTarget)) setPlaying(false);
          }}
          onSeeking={() => setReplaySeeking(true)}
          onSeeked={() => setReplaySeeking(false)}
          onError={(e) => replayFail(mediaErrorReason(e.currentTarget.error?.code))}
          onEnded={() => { setPlaying(false); setReplayFlowing(false); setReplayDone(true); }}
          className={cx("absolute inset-0 h-full w-full object-contain bg-black", replayStarted ? "opacity-100" : "opacity-0")}
        />
      )}

      {/* Live indicator + viewer count */}
      <div className="pointer-events-none absolute inset-x-0 top-0 z-10 flex items-start justify-between bg-gradient-to-b from-black/45 to-transparent p-3 sm:p-4">
        {isLive ? (
          <span className="inline-flex items-center gap-1.5 rounded-lg bg-rose-600 px-2.5 py-1 text-xs font-bold tracking-wide text-white shadow-lg shadow-rose-900/40 ring-1 ring-white/20">
            <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-white" /> LIVE
          </span>
        ) : (
          <span className={BADGE}>{isEnded ? "REPLAY" : "PREVIEW"}</span>
        )}
        {isLive && viewers != null && (
          <span className={cx(BADGE, "zk-tnum")}>{viewers.toLocaleString()} watching</span>
        )}
      </div>

      {/* Stage state — only ever shown to the promoted viewer themselves (onStage is this
          viewer's OWN status, from EventWatch.jsx), never to the rest of the audience.
          Three distinct states, because collapsing them is what made the old console lie:

            invited, mic not published  -> an INVITATION. Being allowed to speak is not the
                                           same as speaking, and the badge used to claim
                                           "the host and audience can hear you" while the
                                           person was still silent.
            host asked you to unmute    -> a REQUEST, answered by the person, never for them.
            publishing                  -> the original badge, now actually true.

          Nothing here captures a microphone on its own: every capture below runs from a
          click, which is both the consent rule and what browsers reliably honour. */}
      {canStream && onStage && !micLive && dismissedInvite !== inviteKey && (
        <div className="absolute inset-x-0 top-11 z-10 flex justify-center px-3 sm:top-12">
          <div className="pointer-events-auto max-w-sm rounded-xl bg-slate-900/95 px-3.5 py-3 text-white shadow-xl ring-1 ring-white/15 backdrop-blur-md">
            <p className="text-sm font-semibold">
              {unmuteRequest
                ? `${unmuteRequest.askedBy} asked you to unmute`
                : "You're invited to speak"}
            </p>
            <p className="mt-0.5 text-xs text-white/70">
              Turn your microphone on when you&apos;re ready. Nobody can turn it on for you.
            </p>
            <div className="mt-2.5 flex gap-2">
              <button
                type="button"
                onClick={() => { enableMic(); onAnswerUnmute?.(); }}
                className="min-h-12 rounded-lg bg-emerald-500 px-3 text-sm font-semibold text-white hover:bg-emerald-400 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white"
              >
                Enable microphone
              </button>
              <button
                type="button"
                onClick={() => { setDismissedInvite(inviteKey); onAnswerUnmute?.(); }}
                className="min-h-12 rounded-lg bg-white/10 px-3 text-sm font-semibold text-white/80 hover:bg-white/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white"
              >
                Not now
              </button>
            </div>
          </div>
        </div>
      )}
      {canStream && onStage && micLive && (
        <div className="pointer-events-none absolute inset-x-0 top-11 z-10 flex justify-center px-3 sm:top-12">
          <span className="pointer-events-auto inline-flex items-center gap-1.5 rounded-lg bg-emerald-600/90 px-2.5 py-1 text-xs font-semibold text-white shadow-lg ring-1 ring-white/20 backdrop-blur-md">
            <FiMic aria-hidden="true" />
            You&apos;re on stage — the host and audience can hear you
          </span>
        </div>
      )}
      {canStream && onStage && micError && (
        <div className="pointer-events-none absolute inset-x-0 top-[4.5rem] z-10 flex justify-center px-3">
          <span className="pointer-events-auto rounded-lg bg-rose-600/90 px-2.5 py-1 text-xs font-medium text-white shadow-lg ring-1 ring-white/20 backdrop-blur-md">
            {micError}
          </span>
        </div>
      )}

      {/* Stage content — the placeholder. Shown until the host's video track actually
          arrives, so "live but nobody's camera is on yet" reads honestly instead of a
          blank black rectangle. */}
      {showPlaceholder && (
        <div
          data-testid="player-placeholder"
          className={cx(
            "absolute inset-0 grid place-items-center px-4 text-center",
            // Bug #18: below sm the control bar is always on screen (there is no hover to
            // reveal it) and the status bar sits along the top, and a phone's 16:9 player is
            // only ~160-200px tall. Centred across the whole player, the host and the
            // broadcast status line ran under both. Reserve the two bars' height so the
            // status is centred in the space between them. The ended placeholder (the
            // replay states) is left exactly as it was.
            !isEnded && "pb-16 pt-10 sm:pb-0 sm:pt-0"
          )}
        >
          {/* Decorative brand watermark + wave lines — sits behind the host-avatar
              placeholder content below, never replaces it. Purely cosmetic, so it's
              skipped entirely once real video is attached (showPlaceholder is false). */}
          <div className="pointer-events-none absolute inset-0 overflow-hidden">
            <div className="absolute inset-x-0 top-[18%] flex flex-col items-center gap-2 opacity-40">
              <Logo height="h-5" />
              <p className="text-[10px] font-medium uppercase tracking-[0.2em] text-white/70">
                Secure · Scalable · Reliable
              </p>
            </div>
            <svg viewBox="0 0 400 220" preserveAspectRatio="none" className="absolute inset-x-0 bottom-0 h-2/5 w-full" aria-hidden>
              <path d="M0 150 C70 120 110 170 190 145 C270 120 310 165 400 140 L400 220 L0 220 Z" fill="#8b5cf6" opacity="0.18" />
              <path d="M0 180 C90 160 150 195 230 175 C310 155 350 190 400 175 L400 220 L0 220 Z" fill="#6d28d9" opacity="0.22" />
            </svg>
          </div>
          {isEnded && !playing ? (
            // The replay states of ZST-SPEC-VAP-001 §6.3, each named by the server
            // (watch.replay_state, routers/events.py) rather than guessed from a missing URL:
            // Available, Processing (this page polls and switches by itself) and Expired.
            // Anything else is the honest "no recording".
            canReplay ? (
              <div role="status" className="flex flex-col items-center gap-3">
                <p className="text-lg font-semibold text-white">{t("endedTitle")}</p>
                <button
                  type="button"
                  onClick={() => { setPlaying(true); setReplayStarted(true); }}
                  className="inline-flex min-h-12 items-center gap-2 rounded-xl bg-white/15 px-5 text-sm font-semibold text-white backdrop-blur transition hover:bg-white/25 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-400"
                >
                  <FiRotateCcw aria-hidden="true" /> {t("watchReplay")}
                </button>
                {watch?.replay_available_until && (
                  <p className="text-xs text-white/75">
                    {t("availableUntil", { date: new Date(watch.replay_available_until).toLocaleDateString(undefined, { dateStyle: "long" }) })}
                  </p>
                )}
              </div>
            ) : (
              <div role="status" aria-live="polite" className="flex flex-col items-center gap-2" data-testid={`replay-${watch?.replay_state || "unavailable"}`}>
                <p className="text-lg font-semibold text-white">{t("endedTitle")}</p>
                <p className="inline-flex items-center gap-1.5 text-sm text-white/80">
                  {watch?.replay_state === "processing" ? (
                    <><FiClock aria-hidden="true" /> {t("replayProcessing")}</>
                  ) : watch?.replay_state === "expired" ? (
                    <><FiSlash aria-hidden="true" /> {t("replayExpired")}</>
                  ) : (
                    t("replayUnavailable")
                  )}
                </p>
              </div>
            )
          ) : (
            // Below sm the host is one compact row (initials beside name and status), which
            // fits the space between the bars; from sm up, the original stacked avatar.
            <div data-testid="player-host" className="flex items-center gap-2.5 text-left sm:flex-col sm:gap-3 sm:text-center">
              <span className="grid h-9 w-9 shrink-0 place-items-center rounded-full bg-gradient-to-br from-white/25 to-white/5 text-sm font-bold text-white shadow-lg backdrop-blur sm:h-24 sm:w-24 sm:text-3xl">
                {initials(event.host)}
              </span>
              <div>
                <p className="text-sm font-semibold text-white">{event.host}</p>
                <p className="text-xs text-white/70">
                  {canStream && streamError
                    ? streamError
                    : canStream && reconnecting
                      ? t("reconnecting")
                      // The broadcaster interruption (ZST-SPEC-VAP-001 §6.3): the host paused,
                      // the SERVER confirmed the producer's media dropped (media_status, via
                      // services/broadcast.py mark_degraded), or this player had the host's
                      // media and lost it while still connected. One calm sentence for all
                      // three, and the player stays put — it recovers by itself.
                      : showInterruption || (canStream && watch?.media_status === "reconnecting")
                        ? t("paused")
                        : canStream && connected
                          ? "Waiting for the host's camera…"
                          : isLive
                            ? "On air now"
                            : "Host"}
                </p>
              </div>
            </div>
          )}
        </div>
      )}

      {/* Unmute nudge — the stream is genuinely silent right now purely because the browser
          blocked unmuted autoplay, not because anything's broken. A real click here is a
          user gesture, so the unmute it triggers is guaranteed to succeed. Dead-center and
          pulsing rather than a small bottom pill: a muted stream with no visible sound
          control reads as "the audio is broken" to a viewer who never notices a quiet
          corner button — this has to be impossible to miss. */}
      {/* Paused / reconnecting, OVER a player that keeps its picture (the last frame, or the
          placeholder). Icon + text, polite live region, never a modal and never an error. */}
      {statusNotice && !showPlaceholder && (
        <div className="pointer-events-none absolute inset-x-0 top-12 z-30 flex justify-center px-3 sm:top-14">
          <p role="status" aria-live="polite" data-testid="player-status-notice"
             className="inline-flex max-w-md items-center gap-2 rounded-xl bg-slate-900/90 px-3.5 py-2.5 text-sm font-medium text-white shadow-xl ring-1 ring-white/15 backdrop-blur-md">
            <statusNotice.icon aria-hidden="true" className="shrink-0 text-lg" />
            {statusNotice.text}
          </p>
        </div>
      )}
      {statusNotice && showPlaceholder && (
        // The placeholder already shows the sentence; this keeps it announced.
        <p role="status" aria-live="polite" className="sr-only" data-testid="player-status-notice">{statusNotice.text}</p>
      )}

      {/* Live captions, when the room carries them (useLiveKitViewer captions). */}
      {captions.available && showCaptions && captions.text && (
        <div className="pointer-events-none absolute inset-x-0 bottom-20 z-20 flex justify-center px-4">
          <p data-testid="live-captions" className="max-w-2xl rounded-lg bg-black/75 px-3 py-1.5 text-center text-base font-medium leading-snug text-white">
            {captions.text}
          </p>
        </div>
      )}

      {showUnmutePrompt && (
        <button
          onClick={() => { setMuteTouched(true); setMuted(false); }}
          className="absolute inset-0 z-20 flex flex-col items-center justify-center gap-3 bg-black/45 text-white transition hover:bg-black/55"
        >
          <span className="grid h-16 w-16 place-items-center rounded-full bg-white/15 ring-4 ring-white/30 backdrop-blur motion-safe:animate-pulse motion-reduce:animate-none">
            <FiVolumeX className="text-3xl" />
          </span>
          <span className="rounded-full bg-black/70 px-4 py-1.5 text-sm font-semibold backdrop-blur">
            Click anywhere to unmute
          </span>
        </button>
      )}

      {/* Center play/pause overlay */}
      {/* Suppressed only while the ended-state placeholder owns the click target (its own
          "Watch the replay" / "no recording" message) — once replayStarted, a pause needs
          this resume button back like any other paused player. */}
      {showPlayOverlay && !(isEnded && showPlaceholder) && (
        <button
          onClick={() => setPlaying((p) => !p)}
          className="absolute inset-0 z-10 grid place-items-center bg-black/25 transition"
          aria-label={playing ? "Pause" : "Play"}
        >
          <span className="grid h-16 w-16 place-items-center rounded-full bg-white/15 text-white backdrop-blur transition hover:scale-105 hover:bg-white/25">
            {playing ? <FiPause className="text-2xl" /> : <FiPlay className="ml-1 text-2xl" />}
          </span>
        </button>
      )}

      {/* Control bar */}
      {/* focus-within keeps the bar visible for keyboard users, who never trigger :hover. */}
      <div className="absolute inset-x-0 bottom-0 z-20 bg-gradient-to-t from-black/85 via-black/45 to-transparent p-2 opacity-100 transition duration-200 motion-reduce:transition-none sm:p-3 sm:opacity-0 sm:group-hover:opacity-100 sm:focus-within:opacity-100">
        {/* Replay scrubber — only seekable once there's a real recording under it */}
        {!isLive && (
          <input
            type="range"
            min={0}
            max={100}
            value={progress}
            onChange={(e) => onSeek(Number(e.target.value))}
            disabled={!canReplay}
            aria-label="Seek"
            className="mb-2 h-1 w-full cursor-pointer accent-emerald-500 disabled:cursor-not-allowed disabled:opacity-40"
          />
        )}

        <div className="flex items-center gap-1 text-white sm:gap-3">
          <button onClick={() => setPlaying((p) => !p)} aria-label={playing ? "Pause" : "Play"} className={CTRL}>
            {playing ? <FiPause className="text-xl" /> : <FiPlay className="text-xl" />}
          </button>

          {/* Volume */}
          <div className="flex items-center gap-1 sm:gap-2">
            <button onClick={() => { setMuteTouched(true); setMuted((m) => !m); }} aria-label={muted ? "Unmute" : "Mute"} className={CTRL}>
              <VolumeIcon muted={muted} volume={volume} />
            </button>
            <input
              type="range"
              min={0}
              max={100}
              value={muted ? 0 : volume}
              onChange={(e) => { setMuteTouched(true); setVolume(Number(e.target.value)); setMuted(false); }}
              aria-label="Volume"
              className="hidden h-1 w-20 cursor-pointer accent-emerald-500 sm:block"
            />
          </div>

          {/* Own-mic control — only present while this viewer is actually on stage. A
              separate control from the volume button above: that one controls what THIS
              viewer hears, this one controls what everyone else hears FROM them. */}
          {canStream && onStage && (
            <button
              onClick={toggleMic}
              aria-label={micOn ? "Mute your mic" : "Unmute your mic"}
              title={micOn ? "Mute your mic" : "Unmute your mic"}
              className={cx(CTRL, micOn ? "text-emerald-400" : "text-rose-400")}
            >
              {micOn ? <FiMic className="text-lg" /> : <FiMicOff className="text-lg" />}
            </button>
          )}

          {isLive ? (
            <span className="inline-flex items-center gap-1.5 text-xs font-semibold">
              <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-rose-500" /> LIVE
            </span>
          ) : (
            <span className="text-xs font-medium tabular-nums text-white/80">
              {canReplay ? `${fmtTime(replayTime)} / ${fmtTime(replayDuration)}` : "—"}
            </span>
          )}

          <div className="ml-auto flex items-center gap-1 sm:gap-2">
            {/* Captions at player level, not inside Settings (ZST-SPEC-VAP-001 §6.4) — and
                only when the stream actually carries them. */}
            {captions.available && (
              <button
                type="button"
                onClick={() => setShowCaptions((v) => !v)}
                aria-pressed={showCaptions}
                aria-label={showCaptions ? t("captionsOff") : t("captionsOn")}
                title={showCaptions ? t("captionsOff") : t("captionsOn")}
                className={cx(CTRL, "text-xs font-bold", showCaptions && "text-emerald-400")}
              >
                CC
              </button>
            )}
            <div className="relative">
              <button
                ref={settingsBtnRef}
                type="button"
                onClick={() => {
                  setShowSettings((v) => !v);
                  if (!showSettings) {
                    setSettingsPage("main");
                  }
                }}
                aria-expanded={showSettings}
                aria-haspopup="menu"
                aria-controls={showSettings && !isPhone ? "video-player-settings-menu" : undefined}
                aria-label="Settings"
                title="Settings"
                className={CTRL}
              >
                <FiSettings className="text-lg" />
              </button>

              {/* DESKTOP: the popover. Anchored to the gear, inside the player.
                  Dismissed on outside click, toggle click, Escape, or fullscreen change. */}
              {showSettings && !isPhone && (
                <div
                  ref={settingsRef}
                  id="video-player-settings-menu"
                  role="menu"
                  aria-label="Settings menu"
                  className="absolute bottom-12 right-0 z-50 w-56 overflow-hidden rounded-xl bg-slate-900 p-2 text-sm text-white shadow-2xl ring-1 ring-white/10"
                >
                  {settingsBody}
                </div>
              )}

              {/* PHONE: a bottom sheet instead. The popover above is positioned inside the
                  player, which on a phone means a 224px menu over a ~200px-tall video —
                  cramped, and clipped by the player's own overflow.
                  <Overlay> portals to <body>, so the sheet is not inside the video element
                  at all: it cannot be clipped by it, and the <video> is never unmounted or
                  moved, so playback is untouched by opening this. Overlay also supplies the
                  backdrop click, Escape (via ui/dismissStack, so it closes only the top
                  layer) and the body scroll lock. */}
              <Overlay open={showSettings && isPhone} onClose={closeSettings}>
                <div
                  role="dialog"
                  aria-modal="true"
                  aria-label="Video settings"
                  // The backdrop's own onClick sits on the layer behind this, so a tap
                  // inside the sheet must not bubble out and dismiss it.
                  onClick={(e) => e.stopPropagation()}
                  className={cx(
                    "absolute inset-x-0 bottom-0 flex flex-col rounded-t-2xl bg-slate-900 text-sm text-white",
                    "shadow-2xl ring-1 ring-white/10 motion-safe:animate-[zk-slide-up_.3s]",
                    // svh, not vh: iOS Safari's vh includes the retracted URL bar, so a
                    // vh-capped sheet is taller than the visible viewport and its last row
                    // sits under the browser chrome.
                    "max-h-[80svh]"
                  )}
                  // Clears the iOS home indicator / Android gesture bar without a
                  // Tailwind arbitrary value that would need a config entry.
                  style={{ paddingBottom: "env(safe-area-inset-bottom)" }}
                >
                  <div className="flex shrink-0 items-center justify-between border-b border-white/10 px-4 py-3">
                    <p className="font-semibold">Settings</p>
                    <button
                      type="button"
                      onClick={closeSettings}
                      aria-label="Close settings"
                      className="grid h-12 w-12 place-items-center rounded-lg text-white/70 transition hover:bg-white/10 hover:text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-emerald-400"
                    >
                      <FiX className="text-lg" />
                    </button>
                  </div>
                  {/* Scrolls internally when the quality list is long; overscroll-contain
                      stops that scroll chaining to the page behind the sheet. */}
                  <div className="zk-scroll-thin min-h-0 flex-1 overflow-y-auto overscroll-contain p-2">
                    {settingsBody}
                  </div>
                </div>
              </Overlay>
            </div>
            <button onClick={toggleFs} aria-label={fs ? "Exit fullscreen" : "Fullscreen"} title={fs ? "Exit fullscreen" : "Fullscreen"} className={CTRL}>
              {fs ? <FiMinimize className="text-lg" /> : <FiMaximize className="text-lg" />}
            </button>
          </div>
        </div>
      </div>

      {/* Floating reaction bursts (EventWatch.jsx) sit above every other layer,
          including the control bar, so a tap never gets hidden behind it. */}
      {children}
    </div>
  );
}