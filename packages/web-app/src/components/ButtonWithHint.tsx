// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useId, useRef, useState } from "react";
import type { ReactNode } from "react";
import Button from "@cloudscape-design/components/button";
import type { ButtonProps } from "@cloudscape-design/components/button";
import Tooltip from "@cloudscape-design/components/tooltip";
import "../pages/pages.css";

export type ButtonWithHintProps = ButtonProps & { hint: ReactNode };

/**
 * A Button that reveals an explanatory hint on hover/focus, via a Cloudscape
 * Tooltip anchored to the button. Keeps the explanation off the button's own
 * accessible name and avoids a separate info icon next to actionable controls.
 * The hint is also the button's accessible description, so a screen reader
 * reads it with the button.
 *
 * A button that is off with a `disabledReason` shows that reason (the Button's
 * own tooltip) instead of the hint, so the two never show at once.
 */
export function ButtonWithHint({ hint, ...buttonProps }: ButtonWithHintProps) {
  const [showHint, setShowHint] = useState(false);
  const wrapperRef = useRef<HTMLSpanElement>(null);
  const hintId = useId();
  const saysWhyOff = !!buttonProps.disabled && !!buttonProps.disabledReason;
  // A disabled button keeps keyboard focus and says why it is unavailable
  // (Cloudscape `disabledReason`), instead of dropping out of the tab order.
  const reasonOnButton =
    !!buttonProps.disabled && typeof hint === "string" && !buttonProps.loading;
  // Hover is tracked with native DOM listeners, not React's onMouseEnter/Leave.
  // The tooltip renders in a portal, which React counts as inside this span, so
  // with React's events a pointer resting on the tooltip kept it open, and the
  // tooltip covered the control below it (for example the next row's action).
  useEffect(() => {
    const el = wrapperRef.current;
    if (!el) return undefined;
    const show = () => setShowHint(true);
    const hide = () => setShowHint(false);
    el.addEventListener("mouseenter", show);
    el.addEventListener("mouseleave", hide);
    return () => {
      el.removeEventListener("mouseenter", show);
      el.removeEventListener("mouseleave", hide);
    };
  }, [reasonOnButton]);
  if (reasonOnButton && typeof hint === "string") {
    // The same plain wrapper as below, so the button sits in the layout the same way.
    return (
      <span>
        <Button
          {...buttonProps}
          disabledReason={buttonProps.disabledReason || hint}
        />
      </span>
    );
  }
  return (
    <span
      ref={wrapperRef}
      onFocus={() => setShowHint(true)}
      onBlur={() => setShowHint(false)}
    >
      <Button ariaDescribedby={hintId} {...buttonProps} />
      <span id={hintId} className="coa-visually-hidden">
        {hint}
      </span>
      {showHint && !saysWhyOff && (
        <Tooltip
          content={hint}
          position="bottom"
          getTrack={() => wrapperRef.current}
        />
      )}
    </span>
  );
}
