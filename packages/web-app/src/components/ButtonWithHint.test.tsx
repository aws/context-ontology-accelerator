// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { act, render, screen } from "@testing-library/react";
import { describe, it, expect } from "vitest";
import { ButtonWithHint } from "./ButtonWithHint";

const HINT = "Reject this rule — it is Disabled and never published.";

// The hint is always present once, as the button's hidden description; the
// visible tooltip adds a second copy.
const tooltipShown = () => screen.queryAllByText(HINT).length > 1;

function dispatch(target: Element, type: string, init: MouseEventInit = {}) {
  act(() => {
    target.dispatchEvent(new MouseEvent(type, init));
  });
}

describe("ButtonWithHint", () => {
  it("shows the hint while the pointer is over the button and hides it after", () => {
    render(<ButtonWithHint hint={HINT}>Reject</ButtonWithHint>);
    const wrapper = screen
      .getByRole("button", { name: "Reject" })
      .closest("span:not([class])");
    expect(wrapper).not.toBeNull();
    expect(tooltipShown()).toBe(false);
    dispatch(wrapper!, "mouseenter");
    expect(tooltipShown()).toBe(true);
    dispatch(wrapper!, "mouseleave");
    expect(tooltipShown()).toBe(false);
  });

  it("hides the hint when the pointer moves from the button onto the tooltip", () => {
    // The tooltip renders in a portal, outside the button's DOM. Moving onto it
    // leaves the button, so the tooltip must close instead of covering the
    // control underneath it.
    render(<ButtonWithHint hint={HINT}>Reject</ButtonWithHint>);
    const button = screen.getByRole("button", { name: "Reject" });
    const wrapper = button.closest("span:not([class])")!;
    dispatch(wrapper, "mouseenter");
    dispatch(button, "mouseover", { bubbles: true });
    const tooltip = screen
      .getAllByText(HINT)
      .find((el) => !wrapper.contains(el))!;
    expect(tooltip).toBeDefined();
    dispatch(button, "mouseout", { bubbles: true, relatedTarget: tooltip });
    dispatch(wrapper, "mouseleave", { relatedTarget: tooltip });
    dispatch(tooltip, "mouseover", { bubbles: true, relatedTarget: button });
    expect(tooltipShown()).toBe(false);
  });

  it("shows the hint while the button has keyboard focus", () => {
    render(<ButtonWithHint hint={HINT}>Reject</ButtonWithHint>);
    const button = screen.getByRole("button", { name: "Reject" });
    act(() => button.focus());
    expect(tooltipShown()).toBe(true);
    act(() => button.blur());
    expect(tooltipShown()).toBe(false);
  });

  it("says why it is off instead of showing its hint", () => {
    render(
      <ButtonWithHint
        hint={HINT}
        disabled
        disabledReason="Your role does not allow this."
      >
        Reject
      </ButtonWithHint>,
    );
    const button = screen.getByRole("button", { name: "Reject" });
    dispatch(button.closest("span:not([class])")!, "mouseenter");
    expect(tooltipShown()).toBe(false);
    expect(button).toHaveAccessibleDescription(
      "Your role does not allow this.",
    );
  });

  it("keeps its hint while it is on, whatever reason it was given", () => {
    render(
      <ButtonWithHint hint={HINT} disabledReason="Not now.">
        Reject
      </ButtonWithHint>,
    );
    const button = screen.getByRole("button", { name: "Reject" });
    dispatch(button.closest("span:not([class])")!, "mouseenter");
    expect(tooltipShown()).toBe(true);
  });
});

describe("ButtonWithHint — disabled", () => {
  it("stays focusable and gives its hint as the disabled reason", () => {
    render(
      <ButtonWithHint hint="Unavailable for a reason" disabled>
        Act
      </ButtonWithHint>,
    );
    const button = screen.getByText("Act").closest("button")!;
    expect(button).not.toHaveAttribute("disabled");
    expect(button).toHaveAttribute("aria-disabled", "true");
    button.focus();
    expect(document.activeElement).toBe(button);
  });
});
