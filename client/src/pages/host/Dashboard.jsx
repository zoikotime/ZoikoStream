// client/src/pages/host/Dashboard.jsx
// Host / Producer console — broadcast control room. Routes: /host/dashboard?event=<id>, and
// /host/live/<id> while that event is on air (the console moves between them; see below).
// Standalone full-screen page (NOT the Organization Dashboard).
//
// Live state comes from hooks/useLiveEvent — the same socket and reducer the viewer watch
// page uses. Local camera/mic come from hooks/useMediaPreview (native getUserMedia).
//
// LAYOUT: three fixed bands (header / workspace / control deck) with the workspace split
// into a scrolling main column and a fixed-width panel rail. Only the main column and the
// panel body scroll — the header and the deck are always reachable, which is the whole
// point of a control room. `min-w-0` on every flex child is what keeps a long event title
// or a wide filmstrip from forcing the page to scroll sideways.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { FiRadio, FiAlertTriangle } from "react-icons/fi";
import useLiveEvent from "../../hooks/useLiveEvent";
import { useHostConsoleUrl } from "../../hooks/useConsoleEventId";
import useMediaPreview from "../../hooks/useMediaPreview";
import useLiveKitPublish from "../../hooks/useLiveKitPublish";
import useEventOverrun from "../../hooks/useEventOverrun";
import api, { errMsg } from "../../api";
import { notify } from "../../ui/Toast";
import Skeleton from "../../ui/Skeleton";
import { cx } from "../../ui/tokens";
import EmptyState from "../../components/organization/OrganizationEmptyState";
import { STUDIO } from "../../components/host/studio";
import AskGuideButton from "../../operator-guide/AskGuideButton";
import HostHeader from "../../components/host/HostHeader";
import SummaryCards from "../../components/host/SummaryCards";
import StudioStage from "../../components/host/StudioStage";
import ControlBar from "../../components/host/ControlBar";
import HostPanel from "../../components/host/HostPanel";
import FeatureModal from "../../components/host/FeatureModal";
import StartMeetingPrompt from "../../components/host/StartMeetingPrompt";
import useKeepAwake from "../../hooks/useKeepAwake";
import { useSessionHold } from "../../auth/useSessionKeeper";
import useBroadcastKeepAlive from "../../native/useBroadcastKeepAlive";
export default function HostDashboard() {
  const navigate = useNavigate();
  // `reactions` is the live reaction channel, not state: hooks/useLiveEvent.js emits every
  // `reaction.burst` envelope into it, and StudioStage passes it to the overlay over the
  // monitor. Nothing here re-renders when the audience reacts.
  const {
    state, resolved, loading, error, status, closeReason, latency, attempt, send, sendGoLive,
    sendEnd, reactions,
  } = useLiveEvent();

  // Local capture state. Deliberately NOT server state: whether this host's camera is on is
  // a property of this machine, not of the broadcast.
  const [previewOn, setPreviewOn] = useState(false);
  const [camera, setCamera] = useState(true);
  const [mic, setMic] = useState(true);
  const [screenShare, setScreenShare] = useState(false);
  // The live capture itself. `screenTrack` (state, not just the ref) is what actually
  // drives publishing — useLiveKitPublish swaps it in for the camera video track while
  // sharing (see that hook). `screenShare` above stays purely a UI flag.
  const screenStreamRef = useRef(null);
  const screenVideoRef = useRef(null);
  const [screenTrack, setScreenTrack] = useState(null);
  // The shared tab/window's own sound (e.g. playing a video during the share) — separate
  // from the mic, which keeps publishing throughout a share. Not every capture has one:
  // Chrome only offers it for "Chrome Tab" (and "Entire Screen" on some platforms), never
  // for "Window", and other browsers may not support it at all.
  const [screenAudioTrack, setScreenAudioTrack] = useState(null);
  const [tab, setTab] = useState("participants");
  const [modal, setModal] = useState(null);

  // Media settings come from the server so they survive a refresh and every producer on the
  // event sees the same targets.
  const settings = useMemo(() => state.broadcast?.settings || {}, [state.broadcast]);
  const media = useMediaPreview({ enabled: previewOn, camera, mic, settings });

  // Honest control-plane state for the producer console. Deliberately says nothing about
  // host authorisation (that is canHost, which requires the snapshot) and nothing about media
  // (that is the publish banner on the stage) — this line is only ever about the socket.
  const controlNotice =
    status === "unauthorized"
      ? { tone: "error",
          text: closeReason
            ? `The studio connection was refused — ${closeReason}. Refresh the page, or sign in again.`
            : "The studio connection was refused. Refresh the page, or sign in again." }
      : status === "offline"
        ? { tone: "error",
            text: `Can't reach the studio service (attempt ${attempt}) — still retrying. Broadcast controls unlock once it connects.` }
        : status === "reconnecting"
          ? { tone: "warn", text: "Reconnecting to the studio…" }
          : null;

  const canHost = state.canHost;
  const live = state.broadcast?.status === "live";
  // /host/live/<id> while the broadcast is live or paused, /host/dashboard?event=<id> otherwise
  // (hooks/useConsoleEventId.js). Settled once the snapshot has said which.
  useHostConsoleUrl({ ready: state.ready, onAir: live || state.broadcast?.status === "paused" });
  // While this console is ON AIR the producer's sign-in is kept alive (auth/useSessionKeeper):
  // someone watching their own broadcast may not touch the mouse for half an hour, and must
  // not be signed out mid-event. The hold ends with the broadcast; an abandoned console that
  // is not live lets its session expire like any other tab. It also applies while this tab is
  // hidden (`whileHidden`): the broadcast runs from this console, and a producer routinely
  // works from another window (OBS, slides) meanwhile. The server's absolute limit still ends
  // the session regardless.
  useSessionHold(live, { whileHidden: true });
  const scheduledEnd = state.event?.scheduled_end || state.event?.end_time;
  const overrun = useEventOverrun({
    scheduledEnd,
    isLive: live,
  });

  const [extending, setExtending] = useState(false);
  const handleExtendSchedule = async (minutes) => {
    if (!state.event?.id || extending) return;
    setExtending(true);
    try {
      const baseMs = Math.max(
        scheduledEnd ? new Date(scheduledEnd).getTime() : Date.now(),
        Date.now()
      );
      const newEnd = new Date(baseMs + minutes * 60 * 1000);
      await api.patch(`/events/${state.event.id}`, { end_time: newEnd.toISOString() });
      notify.success(`Extended event by ${minutes} minutes`);
    } catch (err) {
      notify.error(errMsg(err, "Failed to extend event schedule"));
    } finally {
      setExtending(false);
    }
  };

  // From PREVIEW, not from air. A locked screen suspends the WebView, which tears down the
  // camera capture — so a host who set up their shot and then waited two minutes for their
  // slot would find the preview dead at the moment they needed to start. `previewOn ||
  // live || paused` covers the whole time this console owns the camera; it stops at
  // `ended`, when there is nothing left to keep awake for.
  useKeepAwake(previewOn || live || state.broadcast?.status === "paused");
  // The Android half of the same problem. useKeepAwake stops the SCREEN turning off, which
  // only helps while the app is in front; this stops Android suspending the app when it is
  // not — a locked phone or a switch to another app otherwise revokes the camera and takes
  // the broadcast down with it. Driven from the identical condition so the foreground
  // service exists exactly as long as this console holds a capture. No-op on the web.
  useBroadcastKeepAlive(previewOn || live || state.broadcast?.status === "paused");
  const ended = state.broadcast?.status === "ended";

  // Idle -> pending -> (live | goLiveError). Owned by hooks/useLiveEvent's reducer (state.
  // goLivePending) and driven entirely by dispatched actions — sendGoLive sets it the
  // moment the click fires, and it's cleared by whichever resolution actually arrives
  // (broadcast.update, host/broadcast.error, or its own internal timeout). See that hook
  // for why: this used to be tracked here with a ref + effect, which is exactly the
  // "adjust state when a prop changes" pattern React normally documents for this — but
  // this project's stricter hook lint (react-hooks/refs) forbids reading a ref during
  // render at all, so the resolution logic has to live where the real transitions already
  // are (the reducer), not be reconstructed from watching this component's own props.
  const goLivePending = state.goLivePending;

  // Ask the server to reserve the room the first time the host opens the preview, so the
  // check happens against real infrastructure rather than just locally.
  const togglePreview = () => {
    setPreviewOn((on) => {
      if (!on && canHost) send("broadcast.preview", {});
      return !on;
    });
  };

  // Turn the preview ON, idempotently — never off. The deck's Preview key is a toggle (that
  // is what a host expects of it), but every "Start preview" affordance means exactly one
  // thing, and wiring those to the toggle made them destructive in the one state that shows
  // them: while getUserMedia is still pending, the stage read "Preview is off", and a host
  // who clicked the CTA it offered cancelled their own pending camera request. See
  // StudioStage's acquiring branch.
  const startPreview = () => {
    setPreviewOn((on) => {
      if (!on && canHost) send("broadcast.preview", {});
      return true;
    });
  };

  // Re-arm a preview that FAILED. startPreview alone cannot do this: previewOn is already
  // true after a failed attempt, so setting it to true again changes nothing and the
  // acquisition effect never re-runs. Turning it off and straight back on is what actually
  // retries — the off pass also runs the hook's cleanup, which stops any half-open device and
  // clears the stale error.
  const retryPreview = () => {
    setPreviewOn(false);
    setTimeout(() => setPreviewOn(true), 0);
  };

  // Publishes whatever the preview above is currently holding — camera/mic tracks, muted
  // state and all — into the LiveKit room once the broadcast is actually live. Gated on
  // media.active (not just previewOn) so publishing waits for getUserMedia to have really
  // resolved, rather than racing it.
  // `publishing` (NOT `connected`) is what the console and the server treat as "on air":
  // the hook derives it from room.localParticipant's real, LiveKit-acked track publications.
  // `connected` only means the signalling session is up, and using it as isPublishing is what
  // let the stage show "Live — this feed is being published to viewers" over a room with zero
  // published tracks. `roomConnected` is kept separately so the banner can still distinguish
  // "connecting the publisher" from "not publishing at all".
  const {
    connected: roomConnected,
    publishing: isPublishing,
    publishedVideo,
    publishedAudio,
    reconnecting: isReconnecting,
    publishError,
    retry: retryPublish,
  } = useLiveKitPublish({
    enabled: live && media.active,
    url: state.livekitUrl,
    token: state.publishToken,
    streamRef: media.streamRef,
    screenTrack,
    screenAudioTrack,
    videoTrack: media.videoTrack,
    audioTrack: media.audioTrack,
  });

  // Report the VERIFIED publication state to the server, which has no other reliable way to
  // know it: the LiveKit track_published webhook is the only other source, and nothing in
  // this repo provisions that webhook (see services/broadcast.py::health_of). This is what
  // stops "the host clicked Go Live" from being mistaken for "media is reaching viewers" —
  // services/broadcast.py's broadcast.media_state handler persists it and reconciles
  // Event.status live <-> degraded, which routers/events.py exposes to viewers as
  // media_status. Only sent on an actual change, and only while live, so it is a handful of
  // frames per broadcast rather than a per-render stream.
  const lastMediaReport = useRef(null);
  useEffect(() => {
    if (!canHost || !live || status !== "open") {
      // Cleared (rather than kept) so the next open socket re-reports from scratch: a
      // server restart or a worker failover loses the bus state this feeds, and a dedupe
      // that survived the reconnect would leave the backend permanently unaware.
      lastMediaReport.current = null;
      return;
    }
    const report = { publishing: isPublishing, video: publishedVideo, audio: publishedAudio };
    const key = `${report.publishing}|${report.video}|${report.audio}`;
    if (lastMediaReport.current === key) return;
    // Only remember it as reported if it actually went out — send() returns false when the
    // socket isn't open, and recording the key regardless would drop the report silently.
    if (send("broadcast.media_state", report)) lastMediaReport.current = key;
  }, [canHost, live, status, isPublishing, publishedVideo, publishedAudio, send]);

  // Once, the first time this host lands on a console they're allowed to run: ask whether
  // to start, rather than making them hunt for the "Preview" button. Confirming just arms
  // the preview above — "Go Live" is still a separate, deliberate click, so the host always
  // gets to check their camera/mic before anyone else can see them.
  const [showStartPrompt, setShowStartPrompt] = useState(false);
  const promptedRef = useRef(false);
  useEffect(() => {
    if (promptedRef.current || !canHost || previewOn || live || ended) return;
    promptedRef.current = true;
    setShowStartPrompt(true);
  }, [canHost, previewOn, live, ended]);

  // Screen share uses the native picker. getDisplayMedia is the whole feature — no library.
  // The captured track is kept (not discarded) so it can actually be published — see
  // screenTrack -> useLiveKitPublish above — and shown in the host's own preview below.
  const stopScreenShare = () => {
    screenStreamRef.current?.getTracks().forEach((t) => t.stop());
    screenStreamRef.current = null;
    if (screenVideoRef.current) screenVideoRef.current.srcObject = null;
    setScreenTrack(null);
    setScreenAudioTrack(null);
    setScreenShare(false);
  };

  const toggleScreen = async () => {
    if (screenShare) {
      stopScreenShare();
      return;
    }
    if (!navigator.mediaDevices?.getDisplayMedia) return;
    try {
      // audio: true asks for the shared tab/window's own sound — the browser only actually
      // grants it for capture types/platforms that support it (see screenAudioTrack above),
      // so getAudioTracks() below can still come back empty even on success.
      const stream = await navigator.mediaDevices.getDisplayMedia({ video: true, audio: true });
      screenStreamRef.current = stream;
      if (screenVideoRef.current) screenVideoRef.current.srcObject = stream;
      setScreenTrack(stream.getVideoTracks()[0] || null);
      setScreenAudioTrack(stream.getAudioTracks()[0] || null);
      setScreenShare(true);
      // The browser's own "Stop sharing" button ends the track directly, bypassing our
      // button — mirror that back into state so the deck and preview stay honest.
      stream.getVideoTracks()[0]?.addEventListener("ended", stopScreenShare);
    } catch {
      setScreenShare(false);   // the host cancelled the picker
    }
  };

  // Belt-and-suspenders: release the capture if the host navigates away mid-share, so the
  // browser's "sharing this tab/screen" indicator doesn't outlive the console.
  useEffect(() => () => {
    screenStreamRef.current?.getTracks().forEach((t) => t.stop());
  }, []);

  const clearCountdown = useCallback(() => {
    // Same action as the Go Live button (a shared countdown just fires it automatically at
    // zero), so it goes through the same sendGoLive — the pending state, dedupe guard, and
    // readiness-error surfacing all apply here too, not only to the manual click.
    if (canHost && state.broadcast?.status !== "live") sendGoLive();
  }, [canHost, state.broadcast?.status, sendGoLive]);

  // The event has ended, by this host's End Event or somebody else's: leave the studio. Leaving
  // unmounts this page, which releases the camera, microphone and any screen share. Feedback is
  // a viewer-only prompt (see components/watch/EventWatch.jsx), the host doesn't get one.
  useEffect(() => {
    if (state.ending !== "done" && state.ending !== "elsewhere") return;
    if (state.ending === "elsewhere") notify.info("This event has ended, so you've left the studio.");
    navigate("/");
  }, [state.ending, navigate]);

  // Producer keyboard shortcuts. Skipped while typing so chat input never fires a control.
  useEffect(() => {
    const onKey = (e) => {
      if (/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || e.target.isContentEditable) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const map = {
        d: () => setMic((v) => !v),                    // (d)eafen/mute self
        v: () => setCamera((v) => !v),                 // (v)ideo
        p: togglePreview,                              // (p)review
        r: () => canHost && send(state.recording ? "recording.stop" : "recording.start", {}),
        s: () => setModal("settings"),
      };
      if (map[e.key]) {
        e.preventDefault();
        map[e.key]();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [canHost, state.recording]);

  if (loading) return <StudioSkeleton />;
  if (error || !resolved) {
    return (
      <div className={cx("flex min-h-screen items-center justify-center p-6", STUDIO.page)}>
        <div className={cx("w-full max-w-md", STUDIO.card)}>
          <EmptyState
            icon={FiRadio}
            title={error ? "Couldn't load your events" : "No event to broadcast"}
            description={
              error
                ? "The events API didn't respond. The console reconnects on its own once it's back."
                : "The studio attaches to your organization's live event. Publish an event and open it here, or use ?event=<id>."
            }
          />
        </div>
      </div>
    );
  }

  return (
    <div className={cx("flex min-h-screen flex-col lg:h-screen lg:overflow-hidden", STUDIO.page, STUDIO.body)}>
      <HostHeader
        event={state.event}
        broadcast={state.broadcast}
        analytics={state.analytics}
        health={state.health}
        recording={state.recording}
        connection={status}
        latency={latency}
        attempt={attempt}
        canHost={canHost}
        ready={state.ready}
        recovering={state.recovering}
        media={media}
        overrun={overrun}
      />
      <AskGuideButton question="How is the broadcast doing?" eventId={state.event?.id} className="mx-4 my-1 self-end" />

      {live && overrun.isOvertime && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 border-b border-rose-500/30 bg-rose-500/10 px-4 py-2 text-xs font-medium text-rose-700 dark:text-rose-300 sm:text-sm"
        >
          <div className="flex items-center gap-2">
            <FiAlertTriangle className="shrink-0 text-base text-rose-600 dark:text-rose-400" />
            <span>
              <strong>⚠ Event is running {overrun.overrunMinutesText} past scheduled end</strong>
              <span className="hidden sm:inline opacity-80"> — broadcast will continue until ended</span>
            </span>
          </div>
          <div className="flex items-center gap-2">
            {canHost && (
              <>
                <button
                  type="button"
                  onClick={() => handleExtendSchedule(15)}
                  disabled={extending}
                  className="rounded bg-rose-500/20 px-2.5 py-1 text-xs font-semibold text-rose-800 transition-colors hover:bg-rose-500/30 dark:text-rose-200"
                  title="Extend scheduled end by 15 minutes"
                >
                  {extending ? "Extending…" : "+15m"}
                </button>
                <button
                  type="button"
                  onClick={() => handleExtendSchedule(30)}
                  disabled={extending}
                  className="rounded bg-rose-500/20 px-2.5 py-1 text-xs font-semibold text-rose-800 transition-colors hover:bg-rose-500/30 dark:text-rose-200"
                  title="Extend scheduled end by 30 minutes"
                >
                  {extending ? "Extending…" : "+30m"}
                </button>
              </>
            )}
          </div>
        </div>
      )}

      <div className="flex flex-1 flex-col lg:min-h-0 lg:flex-row">
        <main className="flex min-w-0 flex-1 flex-col lg:min-h-0">
          {/* A flex COLUMN, not a spaced block: StudioStage's monitor is the flex-1 item
              that soaks up leftover height, so the workspace fits any viewport without the
              stage needing to guess at vh. overflow-y-auto stays as the safety valve for
              viewports too short even for the monitor's min-height floor. */}
          <div className="flex flex-1 flex-col gap-2 p-3 sm:px-4 sm:py-3 lg:min-h-0 lg:overflow-y-auto">
            <SummaryCards analytics={state.analytics} live={live} />
            <StudioStage
              onStartPreview={startPreview}
              onRetryPreview={retryPreview}
              broadcast={state.broadcast}
              recording={state.recording}
              analytics={state.analytics}
              media={media}
              camera={camera}
              mic={mic}
              screenShare={screenShare}
              screenVideoRef={screenVideoRef}
              countdownUntil={state.countdownUntil}
              onCountdownDone={clearCountdown}
              publishToken={state.publishToken}
              isPublishing={isPublishing}
              roomConnected={roomConnected}
              isReconnecting={isReconnecting}
              publishError={publishError}
              onRetryPublish={retryPublish}
              eventStatus={state.event?.status}
              reactionChannel={reactions}
            />
          </div>

          <ControlBar
            broadcast={state.broadcast}
            recording={state.recording}
            canHost={canHost}
            previewOn={previewOn}
            camera={camera}
            mic={mic}
            screenShare={screenShare}
            media={media}
            onTogglePreview={togglePreview}
            onToggleCamera={() => setCamera((v) => !v)}
            onFlipCamera={media.flipCamera}
            onToggleMic={() => setMic((v) => !v)}
            onToggleScreen={toggleScreen}
            goLivePending={goLivePending}
            goLiveError={state.goLiveError}
            ready={state.ready}
            onGoLive={() => {
              // A host who never clicked "Preview" still needs a live stream to publish —
              // arm it now so useLiveKitPublish has tracks to grab once `live` flips true.
              startPreview();
              // Double-click / duplicate-send guarding lives in sendGoLive itself (state.
              // goLivePending), not here.
              sendGoLive();
            }}
            onPause={() => send("broadcast.pause", {})}
            onResume={() => send("broadcast.resume", {})}
            // Leaving the studio waits for the server's confirmation (the effect above).
            onEnd={sendEnd}
            ending={state.ending === "pending"}
            onEmergencyStop={() => {
              if (!send("broadcast.emergency_stop", {})) {
                notify.error("Not connected, so nothing was stopped. Try again once the connection is back.",
                  { id: "live-error:broadcast.emergency_stop" });
              }
            }}
            onCountdown={(seconds) => send("broadcast.countdown", { seconds })}
            onRecord={() => send("recording.start", {})}
            onPauseRecord={() =>
              send(state.recording?.status === "paused" ? "recording.resume" : "recording.pause", {})}
            onStopRecord={() => send("recording.stop", {})}
            onInvite={() => setModal("invite")}
            onSettings={() => setModal("settings")}
          />
        </main>

        {/* Panel rail: full width below lg (stacks under the stage), then a fixed column
            that widens with the viewport instead of stealing space from the monitor. */}
        <HostPanel
          tab={tab}
          setTab={setTab}
          state={state}
          canModerate={state.canModerate}
          send={send}
          eventId={resolved.id}
          className={cx(
            "min-h-[70vh] w-full shrink-0 border-t lg:min-h-0 lg:w-[340px] lg:border-l lg:border-t-0 xl:w-[380px] 2xl:w-[420px]",
            STUDIO.divider
          )}
        />
      </div>

      <FeatureModal
                modal={modal}
                onClose={() => setModal(null)}
                state={state}
                media={media}
                send={send}
                eventId={state.event?.id}
                eventVisibility={state.event?.visibility}
                onInvited={() => {
                  // Optional: refresh/reload live state if needed.
                  // The invitation itself is already handled by the API.
                }}
              />
      <StartMeetingPrompt
        open={showStartPrompt}
        eventTitle={state.event?.title}
        onConfirm={() => {
          setShowStartPrompt(false);
          startPreview();
        }}
        onDismiss={() => setShowStartPrompt(false)}
      />

      {/* The CONTROL SOCKET's state — not a verdict on this user's host assignment.
          `status` here comes from useEventStream and means the socket was refused or has
          dropped; it never consults EventAssignment. It used to render "You're not signed in
          as a host of this event", which is a claim the console has no basis for and which
          was actively wrong in production: a correctly-assigned host whose socket was failing
          (header "Offline · 11") was told they were not the host. The real host verdict is
          canHost, and it only exists once the snapshot arrives. */}
      {controlNotice && (
        <p
          role="alert"
          className={cx(
            "shrink-0 border-t px-4 py-1.5 text-center text-[12px] font-medium",
            controlNotice.tone === "error"
              ? "border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-500/30 dark:bg-rose-500/10 dark:text-rose-300"
              : "border-amber-200 bg-amber-50 text-amber-800 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-300"
          )}
        >
          {controlNotice.text}
        </p>
      )}
    </div>
  );
}

// Mirrors the real layout's bands and radii so the page doesn't reflow when data lands.
function StudioSkeleton() {
  return (
    <div className={cx("flex min-h-screen flex-col", STUDIO.page)}>
      <div className={cx("shrink-0 border-b px-3 py-2 sm:px-4", STUDIO.chrome)}>
        <Skeleton className="h-9 w-full rounded-lg" />
      </div>
      <div className="flex flex-1 flex-col lg:min-h-0 lg:flex-row">
        <div className="flex min-w-0 flex-1 flex-col">
          <div className="flex-1 space-y-3 p-3 sm:p-4">
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-6 xl:gap-3">
              {[0, 1, 2, 3, 4, 5].map((i) => <Skeleton key={i} className="h-[92px] rounded-xl" />)}
            </div>
            <Skeleton className="aspect-video max-h-[54vh] w-full rounded-xl" />
            <div className="grid grid-cols-3 gap-2 sm:grid-cols-6">
              {[0, 1, 2, 3, 4, 5].map((i) => <Skeleton key={i} className="aspect-video rounded-lg" />)}
            </div>
          </div>
          <div className={cx("shrink-0 border-t px-3 py-2 sm:px-4", STUDIO.chrome)}>
            <Skeleton className="h-14 w-full rounded-lg" />
          </div>
        </div>
        <Skeleton
          variant="block"
          className={cx("h-full min-h-[420px] shrink-0 border-t lg:w-[340px] lg:border-l lg:border-t-0 xl:w-[380px] 2xl:w-[420px]", STUDIO.divider)}
        />
      </div>
    </div>
  );
}
