// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  act,
  within,
} from "@testing-library/react";
import {
  describe,
  it,
  expect,
  vi,
  beforeEach,
  afterEach,
  onTestFinished,
} from "vitest";
import { ApiError, type ApiClient } from "@components/ApiClientProvider";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import type {
  StudioChangeSet,
  StudioChatEvent,
  StudioEvents,
  StudioTurn,
} from "../../../services/studio";
import { ChatPanel, POLL_MS, type ChatPanelProps } from "./ChatPanel";

const studio = vi.hoisted(() => ({
  sendStudioMessage: vi.fn(),
  listStudioEvents: vi.fn(),
  listStudioChangeSets: vi.fn(),
  discardStudioChangeSet: vi.fn(),
}));
vi.mock("../../../services/studio", async (importOriginal) => {
  const real =
    await importOriginal<typeof import("../../../services/studio")>();
  return {
    ...real,
    ...Object.fromEntries(
      Object.entries(studio).map(([name, fn]) => [
        name,
        (...a: unknown[]) => fn(...a),
      ]),
    ),
  };
});

const api = {} as ApiClient;
const T1 = "t-1";

function turn(status: StudioTurn["status"], turnId = T1): StudioTurn {
  return { turnId, status, author: "alice", startedAt: null, endedAt: null };
}

function events(
  list: StudioChatEvent[],
  status: StudioTurn["status"] | null,
  more = false,
): StudioEvents {
  return {
    events: list,
    lastSeq: list.length ? list[list.length - 1].seq : 0,
    more,
    turn: status ? turn(status) : null,
  };
}

const ASK: StudioChatEvent = {
  seq: 1,
  turnId: T1,
  at: null,
  type: "user_message",
  text: "Add a Supplier class",
  author: "alice",
  selection: [{ iri: "http://e/o#Party", label: "Party", kind: "class" }],
};
const LOOK: StudioChatEvent[] = [
  { seq: 2, turnId: T1, at: null, type: "thinking", text: "Let me look." },
  {
    seq: 3,
    turnId: T1,
    at: null,
    type: "tool_call",
    tool: "find_terms",
    input: 'query="party"',
  },
  {
    seq: 4,
    turnId: T1,
    at: null,
    type: "tool_result",
    tool: "find_terms",
    status: "success",
    summary: "1 term for 'party'",
  },
];
const PROPOSED: StudioChatEvent = {
  seq: 5,
  turnId: T1,
  at: null,
  type: "change_set",
  changeSetId: "cs-1",
  opSummaries: ["Added class Supplier"],
};
const ANSWER: StudioChatEvent = {
  seq: 6,
  turnId: T1,
  at: null,
  type: "answer",
  text: "I proposed a **Supplier** class.",
};
const ENDED: StudioChatEvent = {
  seq: 7,
  turnId: T1,
  at: null,
  type: "turn_ended",
  status: "completed",
  message: null,
};

const CS: StudioChangeSet = {
  changeSetId: "cs-1",
  turnId: T1,
  status: "pending",
  createdAt: null,
  createdRevision: 2,
  createdBy: "alice",
  rationale: "Contracts name suppliers",
  ops: [{ op: "add_class", label: "Supplier" }],
  summary: ["Added class Supplier"],
  warnings: [],
  diffCounts: null,
  appliedRevision: null,
  appliedOpIndexes: null,
  appliedBy: null,
  appliedAt: null,
  discardedBy: null,
  discardedAt: null,
  stale: null,
};

function props(overrides: Partial<ChatPanelProps> = {}): ChatPanelProps {
  return {
    apiClient: api,
    namespace: "ns",
    proposalId: "p-1",
    editable: true,
    busy: false,
    revision: 2,
    selection: [],
    previewId: null,
    onPreview: vi.fn().mockResolvedValue(null),
    onHidePreview: vi.fn(),
    onApply: vi.fn().mockResolvedValue(null),
    ...overrides,
  };
}

/** Advance fake timers inside act, so the state updates of the polls they fire are flushed. */
async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

/** The browser reports `platform` (a Mac is "MacIntel") until the test ends. */
function onPlatform(platform: string) {
  const spy = vi.spyOn(navigator, "platform", "get").mockReturnValue(platform);
  onTestFinished(() => spy.mockRestore());
}

const HOW_TO_START =
  "No messages yet. Ask about the draft or ask for a change, for example “Add a parent class Party to Customer.”";
/** The empty conversation where no message can be sent. */
const NO_MESSAGES = "No messages were sent on this draft.";
/** What stands in for a text the caller's grant may not read. */
const WITHHELD =
  "Hidden because it may name governed metrics that your role cannot see.";
/** The line above the conversation, whatever it holds. */
const ABOUT_CHAT =
  "Ask questions about the draft or ask for changes. The assistant suggests changes as a change set; nothing changes until you choose Apply.";

describe("ChatPanel", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    for (const fn of Object.values(studio)) fn.mockReset();
    studio.listStudioChangeSets.mockResolvedValue({
      revision: 2,
      changeSets: [],
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows the past conversation with its steps, card and answer", async () => {
    studio.listStudioEvents.mockResolvedValue(
      events([ASK, ...LOOK, PROPOSED, ANSWER, ENDED], "completed"),
    );
    studio.listStudioChangeSets.mockResolvedValue({
      revision: 2,
      changeSets: [CS],
    });
    render(<ChatPanel {...props()} />);
    expect(await screen.findByText("Add a Supplier class")).toBeTruthy();
    expect(screen.getByText("Party")).toBeTruthy(); // the selection sent with it
    expect(screen.getByText("Supplier")).toBeTruthy(); // the answer's Markdown
    expect(screen.getByText("Steps (3)")).toBeTruthy();
    expect(await screen.findByText("Contracts name suppliers")).toBeTruthy();
    expect(studio.listStudioEvents).toHaveBeenCalledWith(api, "ns", "p-1", 0);
  });

  it("brings the change set a question's check suggested into view and focuses it, once the conversation is on screen", async () => {
    studio.listStudioEvents.mockResolvedValue(
      events([ASK, ...LOOK, PROPOSED, ANSWER, ENDED], "completed"),
    );
    studio.listStudioChangeSets.mockResolvedValue({
      revision: 2,
      changeSets: [CS],
    });
    const scrolled: Element[] = [];
    const original = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = function (this: Element) {
      scrolled.push(this);
    };
    onTestFinished(() => {
      Element.prototype.scrollIntoView = original;
    });
    const onChangeSetShown = vi.fn();
    render(
      <ChatPanel {...props({ shownChangeSet: "cs-1", onChangeSetShown })} />,
    );
    expect(await screen.findByText("Contracts name suppliers")).toBeTruthy();
    await waitFor(() => expect(onChangeSetShown).toHaveBeenCalledTimes(1));
    const card = document.querySelector('[data-change-set="cs-1"]');
    expect(card).not.toBeNull();
    expect(document.activeElement).toBe(card);
    expect(scrolled).toEqual([card]);
    expect(card?.textContent).toContain("Contracts name suppliers");
  });

  it("reads every page of the past events", async () => {
    studio.listStudioEvents
      .mockResolvedValueOnce(events([ASK], "completed", true))
      .mockResolvedValueOnce(events([ANSWER, ENDED], "completed"));
    render(<ChatPanel {...props()} />);
    expect(await screen.findByText("Supplier")).toBeTruthy();
    expect(studio.listStudioEvents).toHaveBeenLastCalledWith(
      api,
      "ns",
      "p-1",
      1,
    );
  });

  it("says the conversation is loading and takes no message until it has", async () => {
    // "Ask the assistant" mounts the panel with a message in the box.
    const first = deferred<StudioEvents>();
    studio.listStudioEvents.mockReturnValueOnce(first.promise);
    render(
      <ChatPanel
        {...props({ prefill: "Explain the findings", onPrefillTaken: vi.fn() })}
      />,
    );
    expect(screen.getByText("Loading the conversation")).toBeTruthy();
    expect(screen.queryByText(HOW_TO_START)).toBeNull();
    const box = screen.getByLabelText(
      "Message to the assistant",
    ) as HTMLTextAreaElement;
    await waitFor(() => expect(box.value).toBe("Explain the findings"));
    const send = screen.getByRole("button", {
      name: "Send",
    }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    fireEvent.keyDown(box, { key: "Enter", ctrlKey: true });
    expect(studio.sendStudioMessage).not.toHaveBeenCalled();

    await act(async () =>
      first.resolve(events([ASK, ANSWER, ENDED], "completed")),
    );
    expect(screen.queryByText("Loading the conversation")).toBeNull();
    expect(screen.getAllByText("Add a Supplier class")).toHaveLength(1);
    expect(send.disabled).toBe(false);
  });

  it("starts a read of the events only once the one in flight has landed", async () => {
    // StrictMode runs the mount effect twice, as a remount would.
    const reads: { after: number; resolve: (v: StudioEvents) => void }[] = [];
    studio.listStudioEvents.mockImplementation(
      (_api: unknown, _ns: unknown, _p: unknown, after: number) =>
        new Promise<StudioEvents>((resolve) => reads.push({ after, resolve })),
    );
    render(
      <React.StrictMode>
        <ChatPanel {...props()} />
      </React.StrictMode>,
    );
    await act(async () => undefined);
    expect(reads.map((r) => r.after)).toEqual([0]);
    await act(async () =>
      reads[0].resolve(events([ASK, ANSWER, ENDED], "completed")),
    );
    // The second read asks only for what the first one did not bring.
    await waitFor(() => expect(reads).toHaveLength(2));
    expect(reads[1].after).toBe(ENDED.seq);
    await act(async () => reads[1].resolve(events([], "completed")));
    expect(screen.getAllByText("Add a Supplier class")).toHaveLength(1);
    expect(screen.getAllByText("Supplier")).toHaveLength(1);
  });

  it("reads what happened while it was hidden when it is shown again", async () => {
    studio.listStudioEvents.mockResolvedValueOnce(
      events([ASK, ANSWER, ENDED], "completed"),
    );
    const p = props();
    const { rerender } = render(<ChatPanel {...p} />);
    await screen.findByText("Add a Supplier class");
    rerender(<ChatPanel {...p} active={false} />);
    expect(studio.listStudioEvents).toHaveBeenCalledTimes(1);

    // Meanwhile a question check started a turn from the Questions tab.
    studio.listStudioEvents.mockResolvedValueOnce({
      events: [
        {
          seq: 8,
          turnId: "t-2",
          at: null,
          type: "user_message",
          text: "Check the question",
          author: "alice",
          selection: [],
        },
      ],
      lastSeq: 8,
      more: false,
      turn: turn("running", "t-2"),
    });
    rerender(<ChatPanel {...p} active />);
    expect(
      await screen.findByLabelText("The assistant is working"),
    ).toBeTruthy();
    expect(studio.listStudioEvents).toHaveBeenLastCalledWith(
      api,
      "ns",
      "p-1",
      ENDED.seq,
    );
    expect(screen.getAllByText("Add a Supplier class")).toHaveLength(1);
  });

  it("scrolls to what arrived while it was hidden when it is shown again", async () => {
    studio.listStudioEvents.mockResolvedValueOnce(events([ASK], "running"));
    const p = props();
    const { container, rerender } = render(<ChatPanel {...p} />);
    await screen.findByLabelText("The assistant is working");
    // No layout here: the scroller's height is what a browser would report.
    // A hidden tab panel (display: none) has none.
    const scroller = container.querySelector<HTMLDivElement>(
      'div[style*="overflow-y: auto"]',
    )!;
    let height = 0;
    let top = 0;
    Object.defineProperty(scroller, "scrollHeight", { get: () => height });
    Object.defineProperty(scroller, "scrollTop", {
      get: () => top,
      set: (v: number) => {
        top = v;
      },
    });
    rerender(<ChatPanel {...p} active={false} />);
    // The answer lands while another tab is shown.
    studio.listStudioEvents.mockResolvedValueOnce(
      events([ANSWER, ENDED], "completed"),
    );
    await advance(POLL_MS);
    expect(screen.getByText("Supplier")).toBeTruthy();

    // Shown again; its read on showing brings nothing new.
    studio.listStudioEvents.mockResolvedValue(events([], "completed"));
    height = 900;
    rerender(<ChatPanel {...p} active />);
    await waitFor(() => expect(top).toBe(900));
  });

  it("polls every second while a turn runs and stops when it ends", async () => {
    studio.listStudioEvents.mockResolvedValueOnce(events([ASK], "running"));
    render(<ChatPanel {...props()} />);
    expect(
      await screen.findByLabelText("The assistant is working"),
    ).toBeTruthy();
    studio.listStudioEvents.mockResolvedValueOnce(events(LOOK, "running"));
    await advance(POLL_MS);
    expect(screen.getByText("Steps (3)")).toBeTruthy();
    expect(studio.listStudioEvents).toHaveBeenLastCalledWith(
      api,
      "ns",
      "p-1",
      1,
    );
    studio.listStudioChangeSets.mockResolvedValue({
      revision: 2,
      changeSets: [CS],
    });
    studio.listStudioEvents.mockResolvedValueOnce(
      events([PROPOSED, ANSWER, ENDED], "completed"),
    );
    await advance(POLL_MS);
    expect(await screen.findByText("Contracts name suppliers")).toBeTruthy();
    expect(screen.queryByLabelText("The assistant is working")).toBeNull();
    const calls = studio.listStudioEvents.mock.calls.length;
    await advance(POLL_MS * 3);
    expect(studio.listStudioEvents.mock.calls.length).toBe(calls);
  });

  it("sends the text with the selection, clears it and starts polling", async () => {
    studio.listStudioEvents.mockResolvedValueOnce(events([], null));
    render(
      <ChatPanel
        {...props({ selection: [{ iri: "http://e/o#Party", label: "Party" }] })}
      />,
    );
    expect(await screen.findByText(HOW_TO_START)).toBeTruthy();
    expect(
      screen.getByText("Context: Party (selected in the graph)"),
    ).toBeTruthy();
    studio.sendStudioMessage.mockResolvedValue({ turnId: T1, seq: 1 });
    studio.listStudioEvents.mockResolvedValueOnce(events([ASK], "running"));
    const box = screen.getByLabelText("Message to the assistant");
    fireEvent.change(box, { target: { value: "Add a Supplier class" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() =>
      expect(studio.sendStudioMessage).toHaveBeenCalledWith(
        api,
        "ns",
        "p-1",
        "Add a Supplier class",
        ["http://e/o#Party"],
      ),
    );
    expect(
      await screen.findByLabelText("The assistant is working"),
    ).toBeTruthy();
    expect((box as HTMLTextAreaElement).value).toBe("");
    expect(
      (screen.getByRole("button", { name: "Send" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("sends without the selection once its context is removed, until the selection changes", async () => {
    studio.listStudioEvents.mockResolvedValue(events([], null));
    studio.sendStudioMessage.mockResolvedValue({ turnId: T1, seq: 1 });
    const party = [{ iri: "http://e/o#Party", label: "Party" }];
    const { rerender } = render(<ChatPanel {...props({ selection: party })} />);
    await screen.findByText("Context: Party (selected in the graph)");
    fireEvent.click(
      screen.getByRole("button", {
        name: "Remove the selected terms from the message",
      }),
    );
    expect(screen.queryByText(/^Context: /)).toBeNull();
    // The button took itself away: focus goes on to the message box.
    expect(document.activeElement).toBe(
      screen.getByLabelText("Message to the assistant"),
    );
    fireEvent.change(screen.getByLabelText("Message to the assistant"), {
      target: { value: "Add a Supplier class" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() =>
      expect(studio.sendStudioMessage).toHaveBeenCalledWith(
        api,
        "ns",
        "p-1",
        "Add a Supplier class",
        [],
      ),
    );

    rerender(
      <ChatPanel
        {...props({
          selection: [{ iri: "http://e/o#Customer", label: "Customer" }],
        })}
      />,
    );
    expect(
      screen.getByText("Context: Customer (selected in the graph)"),
    ).toBeTruthy();
    // A return to the selection left out brings it back too.
    rerender(<ChatPanel {...props({ selection: party })} />);
    expect(
      screen.getByText("Context: Party (selected in the graph)"),
    ).toBeTruthy();
  });

  it("turns off removing the context where the role may not send", async () => {
    studio.listStudioEvents.mockResolvedValue(events([], null));
    const deniedReason = "Your role on this namespace does not allow this.";
    render(
      <ChatPanel
        {...props({
          editable: false,
          deniedReason,
          selection: [{ iri: "http://e/o#Party", label: "Party" }],
        })}
      />,
    );
    await screen.findByText("Context: Party (selected in the graph)");
    const remove = screen.getByRole("button", {
      name: "Remove the selected terms from the message",
    });
    expect(remove.getAttribute("aria-disabled")).toBe("true");
    expect(remove).toHaveAccessibleDescription(deniedReason);
  });

  it("says when another turn is still running", async () => {
    studio.listStudioEvents.mockResolvedValue(events([], null));
    render(<ChatPanel {...props()} />);
    await screen.findByText(HOW_TO_START);
    studio.sendStudioMessage.mockRejectedValue(
      new ApiError(409, "TurnInProgress", "busy"),
    );
    fireEvent.change(screen.getByLabelText("Message to the assistant"), {
      target: { value: "Hello" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const busy = await screen.findByText(
      "The assistant is still working on the previous message.",
    );
    // Not a failure: the message waits for the turn that runs.
    expect(busy.closest('[class*="type-info"]')).not.toBeNull();
  });

  it("shows a message that could not be sent as an error", async () => {
    studio.listStudioEvents.mockResolvedValue(events([], null));
    render(<ChatPanel {...props()} />);
    await screen.findByText(HOW_TO_START);
    // A read-only role: the authorizer denies the POST.
    studio.sendStudioMessage.mockRejectedValue(
      new ApiError(403, "UNKNOWN_ERROR", "API POST failed (403)", {
        Message:
          "User is not authorized to access this resource with an explicit deny",
      }),
    );
    fireEvent.change(screen.getByLabelText("Message to the assistant"), {
      target: { value: "Hello" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const failure = await screen.findByText(
      "You are not authorized to perform this action.",
    );
    expect(failure.closest('[class*="type-error"]')).not.toBeNull();
    expect(failure.closest('[class*="type-info"]')).toBeNull();
  });

  it("shows why a turn ended early", async () => {
    studio.listStudioEvents.mockResolvedValue(
      events(
        [
          ASK,
          {
            seq: 2,
            turnId: T1,
            at: null,
            type: "turn_ended",
            status: "failed",
            message:
              "The assistant stopped unexpectedly. Send your message again.",
          },
        ],
        "failed",
      ),
    );
    render(<ChatPanel {...props()} />);
    expect(
      await screen.findByText(
        "The assistant stopped unexpectedly. Send your message again.",
      ),
    ).toBeTruthy();
  });

  it("shows a turn that reached its budget as a warning, and takes the next message", async () => {
    const limited =
      "The assistant reached its tool or time budget for this message.";
    studio.listStudioEvents.mockResolvedValue(
      events(
        [
          ASK,
          {
            seq: 2,
            turnId: T1,
            at: null,
            type: "answer",
            text: "I reached the limit of tool calls for this message. Any change sets I proposed are shown above; ask me to continue if you need more.",
          },
          {
            seq: 3,
            turnId: T1,
            at: null,
            type: "turn_ended",
            status: "limited",
            message: limited,
            messageCode: "TURN_LIMITED",
          },
        ],
        "limited",
      ),
    );
    studio.sendStudioMessage.mockResolvedValue({ turnId: "t-2", seq: 4 });
    render(<ChatPanel {...props()} />);
    const line = await screen.findByText(limited);
    expect(line.closest('[class*="status-warning"]')).not.toBeNull();
    expect(line.closest('[class*="status-error"]')).toBeNull();
    expect(screen.getByText(/^I reached the limit of tool calls/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Message to the assistant"), {
      target: { value: "Thanks." },
    });
    const send = screen.getByRole("button", {
      name: "Send",
    }) as HTMLButtonElement;
    expect(send.disabled).toBe(false);
    fireEvent.click(send);
    await waitFor(() =>
      expect(studio.sendStudioMessage).toHaveBeenCalledWith(
        api,
        "ns",
        "p-1",
        "Thanks.",
        [],
      ),
    );
  });

  describe("the line of a turn that ended early", () => {
    const BLOCKED =
      "The content filter blocked this message or the terms sent with it, so the assistant did not answer. Change the message or the selected terms and send it again.";
    const blocked: StudioChatEvent = {
      seq: 2,
      turnId: T1,
      at: null,
      type: "turn_ended",
      status: "limited",
      message: BLOCKED,
      messageCode: "MESSAGE_BLOCKED",
    };
    // A code this page does not know: the engine's English line shows.
    const unknown: StudioChatEvent[] = [
      { ...ASK, seq: 3, turnId: "t-2" },
      {
        ...blocked,
        seq: 4,
        turnId: "t-2",
        message: "A line of a newer engine.",
        messageCode: "NEW_CODE",
      },
    ];

    afterEach(() => {
      window.localStorage.clear();
      document.documentElement.lang = "";
    });

    it("is the engine's English in English", async () => {
      studio.listStudioEvents.mockResolvedValue(
        events([ASK, blocked, ...unknown], "limited"),
      );
      render(<ChatPanel {...props()} />);
      const line = await screen.findByText(BLOCKED);
      expect(line.closest('[class*="status-warning"]')).not.toBeNull();
      expect(screen.getByText("A line of a newer engine.")).toBeTruthy();
    });

    it("is written from its code in the user's language", async () => {
      window.localStorage.setItem("scl.locale", "ja");
      // Read again once the locale is set: only the events after the last one shown.
      studio.listStudioEvents.mockImplementation(
        async (_api: ApiClient, _ns: string, _p: string, after: number) =>
          events(
            [ASK, blocked, ...unknown].filter((e) => e.seq > after),
            "limited",
          ),
      );
      render(
        <LocaleProvider>
          <ChatPanel {...props()} />
        </LocaleProvider>,
      );
      const line = await screen.findByText(
        "コンテンツフィルターがこのメッセージまたは一緒に送信した用語をブロックしたため、アシスタントは回答しませんでした。メッセージまたは選択した用語を変更して、もう一度送信してください。",
      );
      expect(line.closest('[class*="status-warning"]')).not.toBeNull();
      expect(screen.queryByText(BLOCKED)).toBeNull();
      expect(screen.getByText("A line of a newer engine.")).toBeTruthy();
    });
  });

  it("reads every page of the change sets", async () => {
    studio.listStudioEvents.mockResolvedValue(
      events([ASK, PROPOSED, ENDED], "completed"),
    );
    studio.listStudioChangeSets
      .mockResolvedValueOnce({ revision: 2, changeSets: [], nextToken: "n-1" })
      .mockResolvedValueOnce({ revision: 2, changeSets: [CS] });
    render(<ChatPanel {...props()} />);
    expect(await screen.findByText("Contracts name suppliers")).toBeTruthy();
    expect(studio.listStudioChangeSets).toHaveBeenLastCalledWith(
      api,
      "ns",
      "p-1",
      { maxResults: 50, nextToken: "n-1" },
    );
  });

  it("applies and discards a change set through its card", async () => {
    studio.listStudioEvents.mockResolvedValue(
      events([ASK, PROPOSED, ANSWER, ENDED], "completed"),
    );
    studio.listStudioChangeSets.mockResolvedValue({
      revision: 2,
      changeSets: [CS],
    });
    const p = props();
    const { rerender } = render(<ChatPanel {...p} />);
    await screen.findByText("Contracts name suppliers");
    fireEvent.click(screen.getByRole("button", { name: "Apply all" }));
    await waitFor(() => expect(p.onApply).toHaveBeenCalledWith(CS, null));
    studio.listStudioChangeSets.mockResolvedValue({
      revision: 3,
      changeSets: [{ ...CS, status: "applied", appliedRevision: 3 }],
    });
    rerender(<ChatPanel {...p} revision={3} />);
    expect(await screen.findByText("Applied in revision 3")).toBeTruthy();
  });

  it("discards a change set and hides its preview", async () => {
    studio.listStudioEvents.mockResolvedValue(
      events([ASK, PROPOSED, ENDED], "completed"),
    );
    studio.listStudioChangeSets.mockResolvedValue({
      revision: 2,
      changeSets: [CS],
    });
    studio.discardStudioChangeSet.mockResolvedValue({
      ...CS,
      status: "discarded",
    });
    const p = props({ previewId: "cs-1" });
    render(<ChatPanel {...p} />);
    const card = (await screen.findByText("Contracts name suppliers")).closest(
      "div",
    ) as HTMLElement;
    expect(card).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(await screen.findByText("Discarded")).toBeTruthy();
    expect(p.onHidePreview).toHaveBeenCalled();
    expect(
      within(document.body).queryByRole("button", { name: "Discard" }),
    ).toBeNull();
  });

  it("sends at most twenty selected terms and says so", async () => {
    studio.listStudioEvents.mockResolvedValue(events([], null));
    studio.sendStudioMessage.mockResolvedValue({ turnId: T1, seq: 1 });
    const selection = Array.from({ length: 22 }, (_, n) => ({
      iri: `http://e/o#C${n}`,
      label: `C${n}`,
    }));
    render(<ChatPanel {...props({ selection })} />);
    expect(
      await screen.findByText(/\(the first 20 of 22 selected in the graph\)/),
    ).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Message to the assistant"), {
      target: { value: "Review these" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() =>
      expect(studio.sendStudioMessage.mock.calls[0][4]).toHaveLength(20),
    );
  });

  it("lists a change set whose chat event never arrived", async () => {
    studio.listStudioEvents.mockResolvedValue(events([ASK, ENDED], "failed"));
    studio.listStudioChangeSets.mockResolvedValue({
      revision: 2,
      changeSets: [CS],
    });
    render(<ChatPanel {...props()} />);
    expect(await screen.findByText("Other change sets")).toBeTruthy();
    expect(screen.getByText("Contracts name suppliers")).toBeTruthy();
  });

  it("takes no message too large for the API, though under the character limit", async () => {
    studio.listStudioEvents.mockResolvedValue(events([], null));
    render(<ChatPanel {...props()} />);
    await screen.findByText(HOW_TO_START);
    // 2,800 Hangul characters: fewer than 4,000, but over 8 KB as UTF-8.
    const box = screen.getByLabelText("Message to the assistant");
    fireEvent.change(box, { target: { value: "가".repeat(2800) } });
    expect(
      screen.getByText(
        /A message, with the terms sent with it, is at most 8 KB/,
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/at most 4000 characters/)).toBeNull();
    expect(
      (screen.getByRole("button", { name: "Send" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
    fireEvent.keyDown(box, { key: "Enter", ctrlKey: true });
    expect(studio.sendStudioMessage).not.toHaveBeenCalled();
  });

  it("says how to start in an empty conversation", async () => {
    studio.listStudioEvents.mockResolvedValue(events([], null));
    render(<ChatPanel {...props()} />);
    expect(await screen.findByText(HOW_TO_START)).toBeTruthy();
    expect(screen.getByText(ABOUT_CHAT)).toBeTruthy();
    expect(screen.queryByText(NO_MESSAGES)).toBeNull();
  });

  it("says nothing of how to start once the conversation has a message", async () => {
    studio.listStudioEvents.mockResolvedValue(
      events([ASK, ANSWER, ENDED], "completed"),
    );
    render(<ChatPanel {...props()} />);
    await screen.findByText("Add a Supplier class");
    expect(screen.queryByText(HOW_TO_START)).toBeNull();
    expect(screen.queryByText(NO_MESSAGES)).toBeNull();
    // What the assistant does, and that a change set waits to be applied, stays.
    expect(screen.getByText(ABOUT_CHAT)).toBeTruthy();
  });

  it.each([
    ["a draft being accepted", undefined],
    [
      "a role that may not change the draft",
      "Your role on this namespace does not allow this.",
    ],
  ])(
    "only says there is no message for %s, which cannot send one",
    async (_case, deniedReason) => {
      studio.listStudioEvents.mockResolvedValue(events([], null));
      render(<ChatPanel {...props({ editable: false, deniedReason })} />);
      expect(await screen.findByText(NO_MESSAGES)).toBeTruthy();
      expect(screen.queryByText(HOW_TO_START)).toBeNull();
      expect(screen.getByText(ABOUT_CHAT)).toBeTruthy();
    },
  );

  it("names Ctrl+Enter in the message box, and sends with it", async () => {
    onPlatform("Win32");
    studio.listStudioEvents.mockResolvedValue(events([], null));
    studio.sendStudioMessage.mockResolvedValue({ turnId: T1, seq: 1 });
    render(<ChatPanel {...props()} />);
    await screen.findByText(HOW_TO_START);
    const box = screen.getByLabelText("Message to the assistant");
    expect(box).toHaveAttribute(
      "placeholder",
      "Ask the assistant to review or change the draft… (Ctrl+Enter sends)",
    );
    fireEvent.change(box, { target: { value: "Hello" } });
    fireEvent.keyDown(box, { key: "Enter", ctrlKey: true });
    await waitFor(() =>
      expect(studio.sendStudioMessage).toHaveBeenCalledTimes(1),
    );
  });

  it("names ⌘+Enter in the message box on a Mac or an iPad, and sends with it", async () => {
    onPlatform("MacIntel");
    studio.listStudioEvents.mockResolvedValue(events([], null));
    studio.sendStudioMessage.mockResolvedValue({ turnId: T1, seq: 1 });
    render(<ChatPanel {...props()} />);
    await screen.findByText(HOW_TO_START);
    const box = screen.getByLabelText("Message to the assistant");
    expect(box).toHaveAttribute(
      "placeholder",
      "Ask the assistant to review or change the draft… (⌘+Enter sends)",
    );
    fireEvent.change(box, { target: { value: "Hello" } });
    fireEvent.keyDown(box, { key: "Enter", metaKey: true });
    await waitFor(() =>
      expect(studio.sendStudioMessage).toHaveBeenCalledTimes(1),
    );
  });

  it("takes no message while the draft takes no edits", async () => {
    studio.listStudioEvents.mockResolvedValue(events([], null));
    render(<ChatPanel {...props({ editable: false })} />);
    await screen.findByText(NO_MESSAGES);
    expect(
      (screen.getByLabelText("Message to the assistant") as HTMLTextAreaElement)
        .disabled,
    ).toBe(true);
    expect(
      (screen.getByRole("button", { name: "Send" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("shows only the conversation on a read-only draft", async () => {
    studio.listStudioEvents.mockResolvedValue(events([], null));
    render(<ChatPanel {...props({ editable: false, readOnly: true })} />);
    expect(await screen.findByText(NO_MESSAGES)).toBeTruthy();
    // Nothing that asks for a message: not the line about asking either.
    expect(screen.queryByText(ABOUT_CHAT)).toBeNull();
    expect(screen.queryByLabelText("Message to the assistant")).toBeNull();
    expect(screen.queryByRole("button", { name: "Send" })).toBeNull();
  });

  it("shows a read-only draft's change sets without their buttons", async () => {
    studio.listStudioEvents.mockResolvedValue(
      events([ASK, PROPOSED, ANSWER, ENDED], "completed"),
    );
    studio.listStudioChangeSets.mockResolvedValue({
      revision: 2,
      changeSets: [CS],
    });
    render(<ChatPanel {...props({ editable: false, readOnly: true })} />);
    expect(await screen.findByText("Added class Supplier")).toBeTruthy();
    // The draft can no longer change: a pending change set was never applied.
    expect(screen.getByText("Not applied")).toBeTruthy();
    expect(screen.queryByText("Pending")).toBeNull();
    expect(screen.queryByRole("button", { name: "Apply all" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Discard" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Show on graph" })).toBeNull();
  });
  it("puts a message handed over from another tab in the box, once", async () => {
    studio.listStudioEvents.mockResolvedValue(events([], null));
    const onPrefillTaken = vi.fn();
    render(
      <ChatPanel
        {...props({ prefill: "Explain the findings", onPrefillTaken })}
      />,
    );
    const box = (await screen.findByLabelText(
      "Message to the assistant",
    )) as HTMLTextAreaElement;
    await waitFor(() => expect(box.value).toBe("Explain the findings"));
    expect(onPrefillTaken).toHaveBeenCalledTimes(1);
  });

  it("offers a query the assistant ran in the query console", async () => {
    const ran: StudioChatEvent = {
      seq: 2,
      turnId: T1,
      at: null,
      type: "query",
      language: "sparql",
      target: "draft",
      query: "SELECT ?c WHERE { ?c a ?t }",
      rowCount: 3,
    };
    studio.listStudioEvents.mockResolvedValue(
      events([ASK, ran, ANSWER, ENDED], "completed"),
    );
    const onOpenQuery = vi.fn();
    render(<ChatPanel {...props({ onOpenQuery })} />);
    expect(await screen.findByText(/Ran a SPARQL query: 3 rows/)).toBeTruthy();
    fireEvent.click(
      screen.getByRole("button", { name: "Open in Query console" }),
    );
    expect(onOpenQuery).toHaveBeenCalledWith({
      language: "sparql",
      target: "draft",
      query: "SELECT ?c WHERE { ?c a ?t }",
    });
  });

  it("shows the questions the assistant suggested, each with Add", async () => {
    const suggested: StudioChatEvent = {
      seq: 2,
      turnId: T1,
      at: null,
      type: "question_suggestions",
      questions: [
        { text: "Which customers placed an order?", expectation: "Names" },
        { text: "What is the total of each order?" },
      ],
    };
    studio.listStudioEvents.mockResolvedValue(
      events([ASK, suggested, ANSWER, ENDED], "completed"),
    );
    render(<ChatPanel {...props()} />);
    expect(await screen.findByText("Suggested questions")).toBeTruthy();
    expect(
      screen.getByRole("button", {
        name: 'Add question "Which customers placed an order?"',
      }),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add all" })).toBeTruthy();
  });

  it("shows the start of each query the assistant ran, so two with as many rows can be told apart", async () => {
    const induced =
      "PREFIX ex: <http://e/o#>\nSELECT ?c WHERE {\n  ?c a ex:Customer\n}";
    const documents =
      "SELECT ?c ?label WHERE { ?c a <http://e/unstructured/class/Customer> ; <http://www.w3.org/2000/01/rdf-schema#label> ?label }";
    const ran = (seq: number, query: string): StudioChatEvent => ({
      seq,
      turnId: T1,
      at: null,
      type: "query",
      language: "sparql",
      target: "draft",
      query,
      rowCount: 1,
    });
    studio.listStudioEvents.mockResolvedValue(
      events(
        [ASK, ran(2, induced), ran(3, documents), ANSWER, ENDED],
        "completed",
      ),
    );
    const onOpenQuery = vi.fn();
    render(<ChatPanel {...props({ onOpenQuery })} />);
    expect(
      await screen.findAllByText("Ran a SPARQL query: 1 row"),
    ).toHaveLength(2);
    // On one line, in code type: a short query whole, a long one's first 80 characters.
    const short = screen.getByText(
      "PREFIX ex: <http://e/o#> SELECT ?c WHERE { ?c a ex:Customer }",
    );
    expect(short.tagName).toBe("CODE");
    expect(screen.getByText(`${documents.slice(0, 80)}…`).tagName).toBe("CODE");
    // Each line opens its own query.
    fireEvent.click(
      screen.getAllByRole("button", { name: "Open in Query console" })[1],
    );
    expect(onOpenQuery).toHaveBeenCalledWith({
      language: "sparql",
      target: "draft",
      query: documents,
    });
  });

  it("says why it shows no text of a turn that may name governed metrics the caller cannot see", async () => {
    const withheld: StudioChatEvent[] = [
      { ...ASK, text: "", withheld: true },
      { ...LOOK[0], text: "", withheld: true },
      { ...LOOK[1], input: "", withheld: true },
      { ...LOOK[2], summary: "", withheld: true },
      {
        seq: 5,
        turnId: T1,
        at: null,
        type: "query",
        language: "sparql",
        target: "draft",
        query: "",
        rowCount: 2,
        withheld: true,
      },
      { ...ANSWER, text: "", withheld: true },
      ENDED,
    ];
    studio.listStudioEvents.mockResolvedValue(events(withheld, "completed"));
    render(<ChatPanel {...props({ onOpenQuery: vi.fn() })} />);
    expect(await screen.findByText("Ran a SPARQL query: 2 rows")).toBeTruthy();
    expect(screen.getByText("Party")).toBeTruthy(); // the terms sent with it are the draft's
    expect(
      screen.queryByRole("button", { name: "Open in Query console" }),
    ).toBeNull();
    fireEvent.click(screen.getByText("Steps (3)"));
    // The message, the assistant's text while it worked, the tool's input and its result, and the answer.
    expect(screen.getAllByText(WITHHELD)).toHaveLength(5);
    // The tool call keeps its tool's name, and says its input is hidden rather than showing none.
    expect(screen.getByText("find_terms").parentElement?.textContent).toBe(
      `find_terms ${WITHHELD}`,
    );
  });

  it("writes the line of a change set it has not read in the user's language", async () => {
    window.localStorage.setItem("scl.locale", "ja");
    const coded: StudioChatEvent = {
      ...PROPOSED,
      opSummaryMessages: [{ code: "ADD_CLASS", params: { label: "Supplier" } }],
    };
    // An event written before the codes keeps the engine's English line.
    const older: StudioChatEvent = {
      ...PROPOSED,
      seq: 6,
      changeSetId: "cs-2",
      opSummaries: ["Added class Vendor"],
    };
    // Read again once the locale is set: only the events after the last one shown.
    studio.listStudioEvents.mockImplementation(
      async (_api: ApiClient, _ns: string, _p: string, after: number) =>
        events(
          [ASK, coded, older, ENDED].filter((e) => e.seq > after),
          "completed",
        ),
    );
    try {
      render(
        <LocaleProvider>
          <ChatPanel {...props()} />
        </LocaleProvider>,
      );
      expect(
        await screen.findByText("変更セット: クラス Supplier を追加しました"),
      ).toBeTruthy();
      expect(screen.getByText("変更セット: Added class Vendor")).toBeTruthy();
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });
});
