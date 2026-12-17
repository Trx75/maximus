import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { GrantsBar } from "./GrantsBar";
import type { ApprovalGrant } from "../lib/protocol";
import { untippedControls } from "../lib/tipAudit";

/**
 * Rendered to a string rather than mounted — no jsdom in this project's test setup, same reason as
 * `JobsPanel.test.tsx`. What is under test is what the bar says about a standing permission: which
 * tool, for which tier, with how many calls behind it, and what the revoke button next to it means.
 * What the click sends is the backend's wire tests' business.
 */
function render(grants: ApprovalGrant[], online = true): string {
  return renderToStaticMarkup(
    <GrantsBar grants={grants} online={online} onRevoke={vi.fn()} />,
  );
}

describe("the grants bar", () => {
  it("draws nothing when there is no standing permission to audit", () => {
    // Not an empty box with a heading: a bar that announces "allowed for this session" while nothing
    // is allowed is the kind of line that teaches a person to ignore the bar.
    expect(render([])).toBe("");
  });

  it("names the tool, the tier it was granted for, and how many calls it has let through", () => {
    const html = render([{ tool: "filesystem_write", effect: "reversible-write", uses: 3 }]);
    expect(html).toContain("filesystem_write");
    expect(html).toContain("changes the page");
    expect(html).toContain("3 calls so far");
    // A grant that has never been used says so in words, because "1 call so far" and "nothing yet"
    // are different facts and the second is the one that matters when deciding to revoke.
    expect(render([{ tool: "shell_run", effect: "code-execution", uses: 0 }])).toContain(
      "not used yet",
    );
  });

  it("disables the revoke offline, where the safety control could only go nowhere (F1)", () => {
    // (F1, 2026-11-12 audit) The bar keeps showing the last list it was given even with the
    // session down — a bar of state does that — while the revoke button sent its command into
    // a dead socket: the one control that takes a permission back, inert at exactly the moment
    // a person reaches to pull one back. Online is the CONTROL that keeps the offline
    // assertions from being vacuous: the same pattern must FIND the live button when a
    // session stands. `Tipped` injects `aria-describedby` after `disabled`, so the shapes are
    // spelled whole (the E7 lesson in AboutPanel.test.tsx).
    // Typed, not inferred: the old inference widened `effect` to string and tsc -b reddened on
    // it — the inline literals in the tests above get their type from the parameter, a named
    // const does not.
    const grant: ApprovalGrant[] = [
      { tool: "filesystem_write", effect: "reversible-write", uses: 2 },
    ];
    const offline = render(grant, false);
    expect(offline).toContain(
      '<button type="button" class="ghost" disabled="" aria-describedby="tip_grant_filesystem_write_revoke">revoke</button>',
    );
    expect(offline).not.toMatch(
      /<button type="button" class="ghost" aria-describedby="tip_grant_[a-z_]*_revoke">revoke</,
    );
    // The beside-itself reason, only offline.
    expect(offline).toContain("the session with the backend is down");
    // The control: with a session standing, the button is live and the offline clause absent.
    const live = render(grant, true);
    expect(live).toMatch(
      /<button type="button" class="ghost" aria-describedby="tip_grant_[a-z_]*_revoke">revoke</,
    );
    expect(live).not.toContain("the session with the backend is down");
  });

  it("describes the tier and the revoke button, as every other control in the window does", () => {
    // The tier is the half a person is most likely to read wrongly — "allowed" sounds permanent and
    // general, and it is neither — and revoke is the one control here that changes anything.
    expect(
      untippedControls(
        render([
          { tool: "filesystem_write", effect: "reversible-write", uses: 3 },
          { tool: "shell_run", effect: "code-execution", uses: 0 },
        ]),
      ),
    ).toEqual([]);
  });
});
