import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import useVoice, { useSpokenReplies } from "./useVoice";

let rec;
let synth;
class FakeRecognition {
  constructor() { rec = this; this.start = vi.fn(() => this.onstart?.()); this.stop = vi.fn(() => this.onend?.()); this.abort = vi.fn(); }
}

beforeEach(() => {
  vi.useFakeTimers();
  window.localStorage.clear();
  synth = { cancel: vi.fn(), speak: vi.fn(), getVoices: () => [{ name: "Emma", lang: "en-GB" }], addEventListener: vi.fn(), removeEventListener: vi.fn() };
  window.speechSynthesis = synth;
  window.SpeechSynthesisUtterance = function (t) { this.text = t; };
  window.SpeechRecognition = FakeRecognition;
});
afterEach(() => {
  vi.useRealTimers();
  delete window.speechSynthesis; delete window.SpeechSynthesisUtterance; delete window.SpeechRecognition;
});

describe("speech to text", () => {
  it("configures one en-IN, single-shot recogniser and shows listening state", () => {
    const { result } = renderHook(() => useVoice({ onTranscript: vi.fn() }));
    act(() => result.current.toggleMic());
    expect(rec).toMatchObject({ lang: "en-IN", continuous: false, interimResults: false, maxAlternatives: 1 });
    expect(result.current.listening).toBe(true);
    expect(result.current.status).toBe("🎙️ Listening… speak now");
  });
  it("sends the heard text through the same path as a typed message", () => {
    const onTranscript = vi.fn();
    const { result } = renderHook(() => useVoice({ onTranscript }));
    act(() => result.current.toggleMic());
    act(() => rec.onresult({ results: [[{ transcript: "  show upcoming events " }]] }));
    expect(onTranscript).toHaveBeenCalledWith("show upcoming events");
    expect(result.current.status).toBe('✅ Heard: "show upcoming events"');
    act(() => rec.onend());
    act(() => vi.advanceTimersByTime(3000));
    expect(result.current.listening).toBe(false);
    expect(result.current.status).toBe("");
  });
  it("stops when toggled while listening", () => {
    const { result } = renderHook(() => useVoice({}));
    act(() => result.current.toggleMic());
    act(() => result.current.toggleMic());
    expect(rec.stop).toHaveBeenCalled();
  });
  it("reports errors and a busy mic", () => {
    const { result } = renderHook(() => useVoice({}));
    act(() => result.current.toggleMic());
    act(() => rec.onerror({ error: "no-speech" }));
    expect(result.current.status).toBe("No speech detected.");
    act(() => vi.advanceTimersByTime(3500));
    expect(result.current.status).toBe("");
    act(() => rec.onerror({ error: "not-allowed" }));
    expect(result.current.status).toBe("Mic error: not-allowed");
    rec.start = vi.fn(() => { throw new Error("busy"); });
    act(() => result.current.toggleMic());
    expect(result.current.status).toBe("Mic busy — try again.");
  });
  it("says so when speech recognition is missing", () => {
    delete window.SpeechRecognition;
    const { result } = renderHook(() => useVoice({}));
    expect(result.current.supported).toBe(false);
    act(() => result.current.toggleMic());
    expect(result.current.status).toBe("Speech not supported in this browser.");
    act(() => vi.advanceTimersByTime(3000));
    expect(result.current.status).toBe("");
  });
});

describe("text to speech", () => {
  it("speaks with the chosen voice, and not at all when muted", () => {
    const { result } = renderHook(() => useVoice({}));
    act(() => result.current.speak("Hello there"));
    expect(synth.speak).toHaveBeenCalledTimes(1);
    act(() => result.current.toggleMute());
    expect(result.current.muted).toBe(true);
    expect(result.current.toast).toBe("🔇 Voice muted");
    expect(synth.cancel).toHaveBeenCalled();
    act(() => result.current.speak("Quiet"));
    expect(synth.speak).toHaveBeenCalledTimes(1);
    act(() => vi.advanceTimersByTime(2200));
    expect(result.current.toast).toBe("");
    act(() => result.current.toggleMute());
    expect(result.current.toast).toBe("🔊 Voice on");
  });
  it("stays silent when no UK female voice exists", () => {
    synth.getVoices = () => [{ name: "Daniel", lang: "en-GB" }];
    const { result } = renderHook(() => useVoice({}));
    act(() => result.current.speak("Hello"));
    expect(synth.speak).not.toHaveBeenCalled();
  });
  it("picks the voice again when the voice list loads late", () => {
    synth.getVoices = () => [];
    const { result } = renderHook(() => useVoice({}));
    act(() => result.current.speak("Early"));
    expect(synth.speak).not.toHaveBeenCalled();
    synth.getVoices = () => [{ name: "Libby", lang: "en-GB" }];
    act(() => synth.addEventListener.mock.calls.find((c) => c[0] === "voiceschanged")[1]());
    act(() => result.current.speak("Later"));
    expect(synth.speak).toHaveBeenCalledTimes(1);
  });
});

describe("closing", () => {
  it("cancels speech and stops the mic when the chat is closed or minimised", () => {
    const { result, rerender } = renderHook(({ active }) => useVoice({ active }), { initialProps: { active: true } });
    act(() => result.current.toggleMic());
    synth.cancel.mockClear();
    rerender({ active: false });
    expect(synth.cancel).toHaveBeenCalled();
    expect(rec.abort).toHaveBeenCalled();
  });
});

describe("useSpokenReplies", () => {
  it("speaks each new reply once and never what was already there", () => {
    const speak = vi.fn();
    const a = { id: 1, text: "old" };
    const { rerender } = renderHook(({ e }) => useSpokenReplies(e, speak), { initialProps: { e: [a] } });
    expect(speak).not.toHaveBeenCalled();
    const b = { id: 2, text: "new" };
    rerender({ e: [a, b] });
    expect(speak).toHaveBeenCalledWith("new");
    rerender({ e: [a, b] });
    expect(speak).toHaveBeenCalledTimes(1);
  });
  it("does not read out a restored conversation", () => {
    const speak = vi.fn();
    const { rerender } = renderHook(({ e }) => useSpokenReplies(e, speak), { initialProps: { e: [] } });
    rerender({ e: [1, 2, 3, 4].map((id) => ({ id, text: "x" })) });
    expect(speak).not.toHaveBeenCalled();
  });
});

describe("interim results", () => {
  it("sends one message per mic press, never the interim guesses", () => {
    const onTranscript = vi.fn();
    const { result } = renderHook(() => useVoice({ onTranscript }));
    act(() => result.current.toggleMic());
    act(() => rec.onstart?.());
    act(() => rec.onresult({ resultIndex: 0, results: [Object.assign([{ transcript: "Hope" }], { isFinal: false })] }));
    act(() => rec.onresult({ resultIndex: 0, results: [Object.assign([{ transcript: "Hope to jo" }], { isFinal: false })] }));
    expect(onTranscript).not.toHaveBeenCalled();
    act(() => rec.onresult({ resultIndex: 0, results: [Object.assign([{ transcript: "Hope to join an event" }], { isFinal: true })] }));
    act(() => rec.onend());
    expect(onTranscript).toHaveBeenCalledTimes(1);
    expect(onTranscript).toHaveBeenCalledWith("Hope to join an event");
  });
  it("falls back to the last interim text if the session ends with no final", () => {
    const onTranscript = vi.fn();
    const { result } = renderHook(() => useVoice({ onTranscript }));
    act(() => result.current.toggleMic());
    act(() => rec.onresult({ resultIndex: 0, results: [Object.assign([{ transcript: "show events" }], { isFinal: false })] }));
    act(() => rec.onend());
    expect(onTranscript).toHaveBeenCalledWith("show events");
  });
});
