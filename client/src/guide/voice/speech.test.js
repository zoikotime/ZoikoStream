import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanForSpeech, pickVoice, speakText } from "./speech";

const v = (name, lang) => ({ name, lang });

describe("pickVoice", () => {
  it("prefers the named UK female voices, in order", () => {
    const voices = [v("Microsoft Sonia Online", "en-GB"), v("Google UK English Female", "en-GB"), v("Daniel", "en-GB")];
    expect(pickVoice(voices).name).toBe("Google UK English Female");
  });
  it("falls back to the first UK female match", () => {
    expect(pickVoice([v("Daniel", "en-GB"), v("Emma", "en-GB")]).name).toBe("Emma");
  });
  it("never uses a male, non-UK or unknown voice", () => {
    expect(pickVoice([v("Daniel", "en-GB"), v("Google UK English Male", "en-GB")])).toBeNull();
    expect(pickVoice([v("Samantha", "en-US"), v("Karen", "en-AU")])).toBeNull();
    expect(pickVoice([v("Alex", "en-US")])).toBeNull();
    expect(pickVoice([])).toBeNull();
  });
  it("accepts a UK name when the language tag is unhelpful", () => {
    expect(pickVoice([v("Samantha (British)", "")]).name).toBe("Samantha (British)");
  });
});

describe("cleanForSpeech", () => {
  it("strips tags, links, emoji and symbols but keeps speech punctuation and £", () => {
    expect(cleanForSpeech("<b>Hello</b> 🎉 see https://x.io/a?b=1 now — it's £5, ok! #1 *bold*"))
      .toBe("Hello see now it's £5, ok! 1 bold");
  });
  it("returns an empty string for nothing speakable", () => {
    expect(cleanForSpeech("🎙️ <br/> ★")).toBe("");
    expect(cleanForSpeech(null)).toBe("");
  });
});

describe("speakText", () => {
  afterEach(() => { delete window.speechSynthesis; delete window.SpeechSynthesisUtterance; });
  const install = () => {
    const synth = { cancel: vi.fn(), speak: vi.fn() };
    window.speechSynthesis = synth;
    window.SpeechSynthesisUtterance = function (t) { this.text = t; };
    return synth;
  };
  it("cancels first, then speaks with the voice, en-GB, rate 0.9 and pitch 1.06", () => {
    const synth = install();
    const voice = v("Emma", "en-GB");
    expect(speakText("Hello <i>there</i> 🎉", voice)).toBe(true);
    expect(synth.cancel).toHaveBeenCalledBefore(synth.speak);
    const u = synth.speak.mock.calls[0][0];
    expect(u).toMatchObject({ text: "Hello there", voice, lang: "en-GB", rate: 0.9, pitch: 1.06 });
  });
  it("stays silent with no voice, no speech support or nothing to say", () => {
    const synth = install();
    expect(speakText("Hello", null)).toBe(false);
    expect(speakText("🎉", v("Emma", "en-GB"))).toBe(false);
    expect(synth.speak).not.toHaveBeenCalled();
    delete window.speechSynthesis;
    expect(speakText("Hello", v("Emma", "en-GB"))).toBe(false);
  });
});
