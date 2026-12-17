import { Tipped, tipId } from "./InfoTip";
import type { QueueNoticeView } from "../state/reducer";

interface Props {
  /**
   * The announcements this window is holding, newest first. Empty means nothing to say, and then
   * this component draws nothing at all — a popup frame around no news is a widget that lies.
   */
  notices: QueueNoticeView[];
  /** Open the Jobs queue drawer: the row and its report are where the story continues. */
  onShow: () => void;
  /**
   * Open the worker's own conversation, the same `history.load` press the History panel offers.
   * Only offered when the row still has a conversation to open — a deleted one left the row with
   * its sentence and no load path, and a button that loads nothing is the affordance people stop
   * trusting.
   */
  onOpenConversation: (conversationId: string) => void;
  /** Forget this one announcement. Nothing else goes: two jobs can end a second apart. */
  onDismiss: (queueId: string) => void;
}

/**
 * The word the kind paints as, in the person's own terms (ADR-202).
 *
 * `done` becomes "finished" because the popup announces an ending, and the row's status word in
 * the panel is `done` — two spellings of one ending, said apart on purpose: the popup answers
 * "did it finish", the row answers "which of the six endings was it". `needs_you` never arrives
 * on the wire — the window synthesises it when a tool-approval card lands on a turn the queue
 * owns — and its word says the one thing the engine could not know: WHO is needed.
 */
function kindWord(kind: QueueNoticeView["kind"]): string {
  switch (kind) {
    case "done":
      return "finished";
    case "failed":
      return "failed";
    case "cancelled":
      return "cancelled";
    case "interrupted":
      return "interrupted";
    case "needs_you":
      return "needs you";
  }
}

/**
 * The popup over the main window that says a background job ended — or stopped without you
 * (ADR-202).
 *
 * It sits in the band the approval cards use, outside the stage, because a notice a drawer can
 * cover is a notice that goes unseen, and the whole ask was to BE aware. Three laws it is built
 * to keep:
 *
 * * **It announces; it answers nothing.** The card that asks for a tool approval is already on
 *   this screen (that is the approval law, and it reaches every window); this strip only names
 *   which queued job the card belongs to. No button here decides anything — the panel and the
 *   card beside it do.
 * * **One banner, newest first.** Jobs can end a second apart; stacking popups over the
 *   transcript would be the app shouting itself into wallpaper. The newest rides the frame, the
 *   rest are counted, and dismissing the top reveals the next — which is also why the count is
 *   shown rather than hidden: "finished — +2 more" is one honest sentence, and silence about the
 *   other two is not.
 * * **It is the window's, not the store's.** Dismissing forgets only this window's shout. The
 *   row stays in the panel with its status, the record stays in the store, and another window
 *   keeps its own popup until that window says otherwise — the `clearAboutReport` posture, per
 *   row rather than all at once.
 */
export function QueueBanner({ notices, onShow, onOpenConversation, onDismiss }: Props) {
  if (notices.length === 0) return null;
  const top = notices[0];
  return (
    <aside
      className="queue-banner"
      data-kind={top.kind}
      role="status"
      aria-live="polite"
      aria-label="Jobs queue announcement"
    >
      <span className={`queue-banner-kind kind-${top.kind}`}>{kindWord(top.kind)}</span>
      <span className="queue-banner-sentence">{top.sentence}</span>
      {notices.length > 1 ? (
        <span className="queue-banner-more">+{notices.length - 1} more</span>
      ) : null}
      <Tipped
        id={tipId("queue_banner_show")}
        text={
          "Opens the jobs queue panel, where this job's row says its status and holds its " +
          "report. The popup is the announcement; the row is the record."
        }
      >
        <button type="button" className="queue-banner-action" onClick={onShow}>
          jobs queue
        </button>
      </Tipped>
      {top.conversation_id !== "" ? (
        <Tipped
          id={tipId("queue_banner_load")}
          text={
            "Loads this worker's conversation into the panel you are typing in — the same load " +
            "the History panel offers. The worker answers in its own conversation, never in " +
            "yours; this is how you go read what it did."
          }
        >
          <button
            type="button"
            className="queue-banner-action"
            onClick={() => onOpenConversation(top.conversation_id)}
          >
            read it
          </button>
        </Tipped>
      ) : null}
      <Tipped
        id={tipId("queue_banner_dismiss")}
        text={
          "Stops this popup announcing. It deletes nothing: the job's row and its whole " +
          "conversation stay exactly as they are, and any other announcement keeps its own " +
          "popup until you dismiss that one too."
        }
      >
        <button
          type="button"
          className="queue-banner-dismiss"
          aria-label="Dismiss this announcement"
          onClick={() => onDismiss(top.queue_id)}
        >
          ×
        </button>
      </Tipped>
    </aside>
  );
}
