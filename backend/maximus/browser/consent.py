"""The script that accepts a cookie banner in a visible browser window (ADR-089).

The person asked for this in their own words, and asked for it because of what it does *to them*:

    when in headed mode for web browsing, find a solution to always accept the "cookie approval
    popups", it will be easier for me to watch the ongoing actions

A banner is a modal that sits over the page and hides the thing they are watching. So the goal is
not "grant cookies"; the goal is that the window shows the page. Granting cookies is the means, and
the person was asked and said to go ahead — see the record in ``docs/DECISIONS.md``.

**How it works.** ``@playwright/mcp`` takes ``--init-script <path>``, and its own ``--help`` says
the file "will be evaluated in every page before any of the page's scripts". That is the only hook
that runs before a consent manager has had a chance to paint, so the file is written next to the
browser output directory at startup and named on the server's command line — headed only, because a
headless run has nobody watching and the person asked for this for the watching case.

**What it clicks, and what it refuses to.** Four predicates have to agree before anything is
clicked, and a control that survives all four still has to survive three rules about what a click
would *do*:

* the control's own text *starts* with an acceptance word, in the languages this machine's traffic
  actually meets (``accept``, ``accepter``, ``tout accepter``, ``agree``, ``consent``, ``allow``,
  ``akzeptieren``, ``j'accepte``, ``aceptar``, ``ik ga akkoord``, …);
* that text does not contain a word that would make the click cost money or an account —
  ``subscribe``, ``premium``, ``abonne``, ``buy``, ``pay``, ``regist``, ``log in``, ``terms``;
* some ancestor within eight hops of the control has text about cookies, consent, GDPR, tracking or
  privacy. This is the predicate that stops a page's ordinary "OK" button from being clicked: an
  "OK" in a login dialog has no consent-shaped ancestor, and an "OK" inside a cookie notice does.
* **the control cannot navigate away.** An element carrying an ``href`` is left alone unless that
  ``href`` is ``#`` or a bare fragment. Since 2026-11-03 an **empty** ``href`` counts as navigating:
  resolved against a document it *is* that document, and ADR-139 left it allowed on purpose — that
  is the hole the rrd page drove through. Since 2026-11-12 the ``href``/``target`` reads walk the
  control's first eight ancestors too, not only the control — the paragraph below.

The last one exists because of what the first three did on 2026-11-02. A search that reached
``maxiscoot.com`` was accepted correctly — ``accepted a consent banner: Tout accepter`` at 6 083 ms
— and then the same predicates matched the consent manager's own branding link in that banner
(``consentmanager.net``) and the browser left the shop. On ``consentmanager.net`` the predicates
match **two** anchors, both labelled "Consent Management Platform", and one of them has
``href=/fr/banniere-relative-aux-cookies/``: the page it is already on. They sit in that site's own
navigation menu, whose text contains *Consent* and *Cookies* because that is the company's name and
its product list, so the topic predicate is satisfied everywhere on a vendor whose name contains the
word. The acceptance predicate fires because ``consent`` is an acceptance word and the label is 27
characters. The result, read out of that page's own console log: **1 035** clicks of that wordmark,
**3 122** init-script installs and about **450** reloads in **103 seconds**, and the tool call
waiting on the page timed out at 30 003 ms because the page never settled. A consent accept is a
control that *dismisses*; a link is a control that *moves the window somewhere else*, and the second
one is not what this feature is for.

Three more rules were added on 2026-11-03, after the same search looped a second time on a
different page (ADR-141). ``rrd-preparation.com`` left **57** documents in ``data\\browser``
spanning **69.2 s** — one every **1.24 s** — with **193** clicks, **0** refusals and the same four
labels clicked **48 times each**. The control was the LGCOOKIESLAW consent-download badge,
``<a class="lgcookieslaw-badge …" role="tooltip" target="_blank" href="">Consentement</a>``. Each
of the three rules below closes one of the three ways that badge got through:

* **a control whose own ``target`` is not ``_self`` is left alone.** It opens a new browsing
  context, which is not a dismissal of anything; the measured chain was one ``target="_blank"``
  click per tab.
* **an empty ``href`` is a destination.** ADR-139 allowed it so that an anchor-shaped accept button
  would keep working; the two spellings such a button actually uses are ``#`` and a bare fragment,
  and both are still allowed.
* **a control reporting a 0x0 box inside an ancestor the page has ``display:none``d is left
  alone.** The 0x0 case on its own still clicks, because that is Didomi's measured accept button
  under a paywall layer. What is new is the hidden ancestor: a control the page has taken out of the
  layout is not a banner the person is looking at, and ``el.click()`` is a DOM click rather than a
  hit test, so its handler runs anyway. That is the branch the rrd badge walked through — its modal
  is hidden by the site's own stylesheet.

**The rule read the leaf; the click obeys the chain.** The 2026-11-12 deep audit named a fourth
way through the navigation rule: the attribute reads looked only at the element that matched the
selector, and a DOM click activates the nearest actionable ancestor. A
``<a target="_blank" href="https://…"><span role="button">Accepter</span></a>`` — a CMP pattern the
audit read in shipped consent UIs — carries neither attribute on the labeled element, so the
leaf-only guard called it immovable, the click landed on the span, and the anchor's navigation took
the person's visible page away while every refusal sentence stayed silent. The reads now walk the
same eight hops the topic and layout predicates walk, and the refusal line prints the offending
node's ``href`` rather than the leaf's empty one. ``href="#"`` no longer *stops* the walk — anchors
cannot nest, so nothing could sit above it — it just keeps the walk going upward.

And a bound: **``CLICKS_PER_DOCUMENT = 3``**. The two banners measured in a real browser need one
click each; a page that keeps re-offering acceptance-shaped controls in one document used to be
able to click 1 035 times, because the click mutates the DOM, the ``MutationObserver`` scans again,
and nothing counted. Spending the budget is a log line rather than a silence. It bounds **one
document**: a chain that crosses documents — a new tab, a reload — starts a fresh script with a
fresh count, which is why the navigation rules above and ADR-140's stop are the halves that reach
that one.

Every refusal prints its own sentence, so "it clicked nothing", "it refused a link", "it refused a
control that would have opened a window", "it refused a control the page hides" and "it spent its
budget" are five different lines in a log the person can read.

That rule costs nothing on the two banners measured in a real browser: Sourcepoint's accept control
is a ``BUTTON`` with a real box, and Didomi's is a ``BUTTON`` measured **0x0** on screen, which the
offline case keeps clicking. What was **not** read off that page is whether any of that button's
ancestors carry ``display:none`` — the 2026-10-24 measurement recorded the box and the layer that
covered it, not the computed style of eight ancestors. So the honest statement is that the 0x0
branch is pinned offline and the hidden-ancestor branch is not pinned in a window at all; if a real
banner ever stops clearing, that gap is the first thing to look at. It keeps working for the
anchor-shaped accept buttons some managers use, because
``href="#"`` and ``href="#privacy"`` do not navigate. The word list is deliberately unchanged:
``consent`` stays an acceptance word for a control that cannot leave the page.

Measured on 2026-10-24, in a real browser driven by the real server:

* **spiegel.de** — a Sourcepoint overlay (1264x569) whose accept control lives in a *cross-origin*
  frame (``sp-spiegel-de.spiegel.de``) as ``BUTTON.message-component.message-button`` labelled
  "Consent and continue". Clicked; the overlay and its frame were gone.
* **jeuxvideo.com** — a Didomi notice (``#didomi-popup``, 1264x625, "Exprimez vos choix") whose
  accept button "Accepter & Fermer" measured **0x0** on screen, covered by a paywall layer. Clicked
  through the 0x0 box; the notice and the paywall were both gone.
* **fr.wikipedia.org, github.com, deepl.com, amazon.fr** — nothing clicked, and no control on those
  four pages even had an acceptance-shaped label.

The 0x0 case is why visibility is checked the way it is below: a control the page has *covered*
still answers to a click, and Didomi's accept button is exactly that. A control with a partial box
that is hidden some other way is a different thing and is left alone.

The word lists are built with ``new RegExp`` rather than written as literals for one reason: a regex
literal cannot be broken across lines, and this repository's line-length rule applies to the text of
a string constant too. The alternatives are the same ones that were measured, in the same order.
"""

from __future__ import annotations

import logging
from pathlib import Path

from ..mcp.releases import compare

log = logging.getLogger("maximus.browser")

#: The file's name inside the browser output directory. Named rather than hashed: the person can
#: open it and read exactly what this build clicks on their behalf, which is the whole point of
#: writing a decision like this to a file instead of piping it into a launch.
CONSENT_FILENAME = "consent.js"

#: The first ``@playwright/mcp`` release that takes ``--init-script``. Measured on 2026-10-24 by
#: running the installed 0.0.83's own ``--help`` (388 ms) and reading the flag off it. An older
#: server treats an unknown flag as a startup error, which would take the browser tools away
#: entirely — a worse outcome than a banner — so the flag is only added when the installed
#: package's own manifest says it is new enough.
MIN_INIT_SCRIPT = "0.0.83"

#: The clicker. Written to a file rather than passed inline: the flag takes a path, and a path the
#: person can open is a decision they can check. Pure ASCII on purpose — the Romanian word is
#: written with a ``\\u`` escape — so nothing about this file depends on which encoding a reader
#: guessed.
CONSENT_SCRIPT = r"""(() => {
  const ACCEPT_HEAD = new RegExp("^(?:" + [
    "accept", "agree", "consent", "allow( all)?", "all (ok|fine|accept)", "ok(ay)?", "got it",
    "i (agree|accept|understand)", "continue with( cookies)?", "zustimme", "akzeptier",
    "alle(s)? akzeptieren", "j.?accepte", "accepter", "tout accepter", "accetta", "acept",
    "aceit", "acceptare", "accept\u0103", "ik ga akkoord", "accepteren",
  ].join("|") + ")", "i");
  const NOT = new RegExp([
    "subscribe", "premium", "abonne", "abonnement", "kaufen", "buy", "pay", "regist",
    "sign ?up", "log ?in", "login", "anmelden", "terms", "imprint", "deutsche seite",
  ].join("|"), "i");
  const TOPIC = new RegExp([
    "cookie", "consent", "rgpd", "gdpr", "tracking", "privacy", "privatsph", "datenschutz",
    "privacidad", "confidencial", "traceur", "vie priv", "cookies?",
  ].join("|"), "i");
  const SELECTORS = "button, a, [role=button], input[type=submit], input[type=button]";
  const CLICKS_PER_DOCUMENT = 3;
  const handled = new WeakSet();
  const reported = new WeakSet();
  let clicks = 0;
  let budgetSaid = false;
  const textOf = (el) => (
    el.innerText || el.value || el.getAttribute("aria-label") || el.textContent || ""
  ).trim().replace(/\s+/g, " ");
  const consentRoot = (el) => {
    for (let node = el, depth = 0; node && depth < 8; node = node.parentElement, depth++) {
      if (TOPIC.test(node.innerText || "")) return node;
    }
    return null;
  };
  // What a click on this control would do to the window, in words for the log, or null when it
  // cannot move it. An empty href is a destination: resolved against this document it is this
  // document. A target that is not _self opens a new browsing context whatever the href says.
  // The reads WALK - eight hops, the same bound the topic and layout predicates use - because a
  // click activates the nearest actionable ancestor: an anchor wrapped around a role=button
  // control carries the whole click's navigation while the leaf itself carries neither attribute
  // (ADR-179 audit: the CMP pattern that moved the person's page with every refusal silent).
  // The reason travels with the offending node's own href, so the log line prints the evidence
  // that fired rather than the leaf's empty one.
  const movesWindow = (el) => {
    for (let node = el, depth = 0; node && depth < 8; node = node.parentElement, depth++) {
      const target = (node.getAttribute("target") || "").trim().toLowerCase();
      const raw = node.getAttribute("href");
      if (target !== "" && target !== "_self") {
        return {why: "opens a new window (target=" + target + ")", href: (raw || "").trim()};
      }
      if (raw === null) continue;
      const href = raw.trim();
      if (href === "") return {why: "navigates to the page it is already on", href};
      if (href.charAt(0) !== "#") return {why: "navigates", href};
    }
    return null;
  };
  // An ancestor the page has taken out of the layout. The 0x0 box on its own is not enough to
  // refuse: Didomi's accept button measured 0x0 under a paywall layer and still answers to a
  // click (ADR-089). What is different is a control nobody can see because a rule says so.
  const hiddenByLayout = (el) => {
    for (let node = el, depth = 0; node && depth < 8; node = node.parentElement, depth++) {
      if (getComputedStyle(node).display === "none") return node;
    }
    return null;
  };
  const scan = () => {
    const root = document.documentElement;
    if (!root) return;
    for (const el of root.querySelectorAll(SELECTORS)) {
      if (handled.has(el)) continue;
      const label = textOf(el);
      if (!label || label.length > 40 || !ACCEPT_HEAD.test(label) || NOT.test(label)) continue;
      const box = consentRoot(el);
      if (box === null) continue;
      const hit = movesWindow(el);
      if (hit !== null) {
        handled.add(el);
        console.info("maximus: left a consent-shaped link alone because it " + hit.why
          + ": " + label + " -> " + JSON.stringify(hit.href));
        continue;
      }
      const r = el.getBoundingClientRect();
      const s = getComputedStyle(el);
      const shown = r.width >= 8 && r.height >= 8 && s.display !== "none"
        && s.visibility !== "hidden" && parseFloat(s.opacity || "1") > 0.05;
      if (!shown) {
        if (r.width !== 0 || r.height !== 0) continue;
        if (hiddenByLayout(el) !== null) {
          // Deliberately not added to `handled`: a manager that reveals this container later should
          // still be accepted. `reported` keeps the refusal to one line per control.
          if (!reported.has(el)) {
            reported.add(el);
            console.info("maximus: left a consent-shaped control alone because the page takes it "
              + "out of the layout: " + label);
          }
          continue;
        }
      }
      if (clicks >= CLICKS_PER_DOCUMENT) {
        if (!budgetSaid) {
          budgetSaid = true;
          console.info("maximus: clicked " + CLICKS_PER_DOCUMENT + " consent-shaped controls in "
            + "this page and stopped looking for more");
        }
        return;
      }
      handled.add(el);
      handled.add(box);
      clicks += 1;
      console.info("maximus: accepted a consent banner: " + label);
      el.click();
      return;
    }
  };
  try {
    const observer = new MutationObserver(scan);
    const start = () => {
      const root = document.documentElement;
      if (root) observer.observe(root, {childList: true, subtree: true});
      scan();
      setTimeout(scan, 800);
      setTimeout(scan, 2000);
      setTimeout(scan, 4000);
      // The promise this module makes is that the console is where the clicker reports, and
      // "installed" is the first line of that report. Saying it before the observer exists
      // makes the line a wish: if the observer or the first scan threw, the page still read
      // "installed" and the refusal vocabulary promised above silently reached zero lines.
      // Now the line follows the setup it describes.
      console.info("maximus: consent clicker installed");
    };
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
    else start();
  } catch (error) {
    console.error("maximus: the consent clicker failed to install: " + error);
  }
})();
"""


def supports_init_script(version: str | None) -> bool:
    """Whether the installed server can be given the flag at all.

    ``None`` — a manifest that could not be read — answers ``False``. The conservative direction is
    the one that keeps the browser tools working: an unknown version gets no flag and keeps its
    banners, rather than a command line an older server refuses to start on.
    """
    if not version:
        return False
    order = compare(version, MIN_INIT_SCRIPT)
    return order is not None and order >= 0


def write_consent_script(directory: Path) -> str:
    """Put the clicker on disk and answer with its path, or ``""`` when it could not be put there.

    Written whether or not this build starts visible, because the head switch is live: a person who
    flips it mid-session gets a relaunch built from the same probe (``browser/session.py``), and a
    flag naming a file that was never written is a browser that fails to start.
    """
    path = directory / CONSENT_FILENAME
    try:
        path.write_text(CONSENT_SCRIPT, encoding="utf-8")
    except OSError as exc:
        # A banner stays on screen. Said once, at the level that reaches the log file, because the
        # alternative is a person wondering why the popups came back.
        log.warning("browser: could not write the consent script to %s: %s", path, exc)
        return ""
    return str(path)
