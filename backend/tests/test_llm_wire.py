"""What an endpoint may be called by, in a sentence this program writes.

Every provider names the address it failed to reach — in a log line, in the health chip's detail,
and in the frame the settings panel draws when the person pressed "test". ``llm.base_url`` is free
text with no list of allowed values (``settings.ENGINE_FIELDS``), so the address can arrive written
the way a corporate proxy or an Azure endpoint often is: a credential in front of the host, or a
key in the query string.

The log path already scrubs both spellings — ``diagnostics.logging_setup.SECRET_PATTERNS`` carries a
userinfo guard and a ``name=value`` guard, and every handler runs it. What does not pass through
that filter is the *screen*: a health detail and an ``llm.tested`` frame are rendered as written. A
red error box is the thing a person screenshots and posts, so the endpoint has to be named in a form
that is safe to show, which is what ``safe_url`` produces.
"""

from __future__ import annotations

import pytest

from maximus.llm.wire import safe_url


def test_a_credential_written_into_the_endpoint_is_not_part_of_its_name():
    """Both spellings go: the userinfo in front of the host, and the query behind the path.

    The userinfo form is the one a proxy setting is written with; the query form is the one a
    hosted inference API is written with. Dropping the query costs nothing that the sentence needs
    — the host, the port and the path are what tell a person *which* endpoint did not answer.
    """
    assert (
        safe_url("https://user:hunter2@proxy.corp.example:8443/v1")
        == "https://proxy.corp.example:8443/v1"
    )
    assert (
        safe_url("https://host.example/v1?api-key=SECRET123&ver=2024") == "https://host.example/v1"
    )
    # A username with no password is still a username, and still not something to print.
    assert safe_url("https://svc-account@host/v1") == "https://host/v1"
    # The fragment is a client-side note; it says nothing about which server refused.
    assert safe_url("https://host/v1#frag") == "https://host/v1"
    # More than one ``@``: the userinfo is everything before the *last* one, which is what the
    # host is allowed to contain and a password is not.
    assert safe_url("https://a@b@host/v1") == "https://host/v1"


def test_the_parts_that_answer_which_endpoint_are_kept():
    """The ordinary spellings come back untouched, because they are the useful half.

    A health line that said only "cannot reach the endpoint" would be a worse fix than no fix: the
    person reading it has to be able to tell the local engine from the cloud one and the port they
    typed from the one the process fell back to.
    """
    for address in (
        "https://api.anthropic.com",
        "https://api.anthropic.com/",
        "http://127.0.0.1:11434",
        "http://127.0.0.1:11434/api/chat",
        "https://[::1]:8080/v1",
        "https://host.example/v1/engines/maximus",
    ):
        assert safe_url(address) == address


def test_an_address_that_is_not_a_url_is_handed_back_as_it_was():
    """Nothing to strip, and nothing to invent.

    ``localhost:11434`` parses to a path, not to a host: there is no userinfo in it to remove, and
    rewriting it into ``//localhost:11434`` would put a shape on the screen that the person never
    wrote and that no reader would recognise as their own setting.
    """
    for not_a_url in ("localhost:11434", "not a url at all", "", "   "):
        assert safe_url(not_a_url) == not_a_url


def test_an_address_the_parser_cannot_take_apart_is_named_as_unreadable():
    """The helper runs on the path that reports a broken configuration, so it must not break.

    Measured on this machine (3.13.14): ``urlsplit("https://[::1")`` raises ``ValueError: Invalid
    IPv6 URL``. An unbalanced bracket is exactly the kind of thing that lands in a settings box, and
    the line that exists to say "this address did not answer" must not itself be the failure.
    """
    assert safe_url("https://[::1") == "[an unreadable address]"
    assert safe_url("http://exa[mple.com/") == "[an unreadable address]"


def test_a_newline_cannot_be_smuggled_into_the_name():
    """One address in, one line out.

    Measured on this machine (3.13.14): ``urlsplit`` removes ASCII newlines and tabs from its input,
    so ``https://host/v1\\nsecond line`` comes back as one string with no break in it. That is not
    the reason this helper exists, but it is a property the fix now depends on — an address typed
    into a settings box is untrusted text, and a log line or a rendered detail that splits in two is
    a forged entry.
    """
    assert safe_url("https://host/v1\nsecond line") == "https://host/v1second line"


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("https://user:pw@host/v1", "https://host/v1"),
        ("HTTPS://User:PaSS@Host/V1", "https://Host/V1"),
        ("//user:pw@host/path", "//host/path"),
        ("ftp://u:p@h/p", "ftp://h/p"),
    ],
)
def test_the_rule_holds_across_schemes_and_letter_cases(address: str, expected: str) -> None:
    """Not an ``http``-only helper: a proxy or a model server can be spelled any of these ways.

    The scheme is lowercased by the parser and the host's own case is left alone, which is what the
    caller sees here — worth pinning, because a future reader may otherwise "tidy" the host too and
    change what a person recognises on screen.
    """
    assert safe_url(address) == expected
