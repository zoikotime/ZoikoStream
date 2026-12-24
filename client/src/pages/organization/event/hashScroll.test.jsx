// Bug report (Dec 23, 2026) #1 and #7: "Event details" and "Review event access" did nothing.
// Both link to a section of the page (#details, #access-by-event). The router changes the URL
// without scrolling, so the page has to, and it has to again when the link is used twice.
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link, MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useHashScroll } from "./workspace";

function Page({ ready = true }) {
  useHashScroll({ ready });
  return (
    <main className="zk-guide-safe">
      <Link to="#details">Event details</Link>
      <section id="details">the details</section>
    </main>
  );
}

let scrolls;
beforeEach(() => {
  scrolls = vi.fn();
  window.scrollTo = scrolls;
  Element.prototype.scrollTo = scrolls;
});
const show = (props, at = "/e/1") =>
  render(<MemoryRouter initialEntries={[at]}><Page {...props} /></MemoryRouter>);

describe("a link to a section of the page", () => {
  it("scrolls on every click, not only the first", async () => {
    const user = userEvent.setup();
    show();
    scrolls.mockClear();
    const link = screen.getByRole("link", { name: "Event details" });
    await user.click(link);
    expect(scrolls).toHaveBeenCalledTimes(1);
    await user.click(link);                       // THE BUG: the hash was unchanged, so nothing ran
    expect(scrolls).toHaveBeenCalledTimes(2);
  });

  it("waits until the page above the section has its height", () => {
    const { rerender } = show({ ready: false }, "/e/1#details");
    expect(scrolls).not.toHaveBeenCalled();
    act(() => rerender(<MemoryRouter initialEntries={["/e/1#details"]}><Page ready /></MemoryRouter>));
    expect(scrolls).toHaveBeenCalledTimes(1);
  });
});
