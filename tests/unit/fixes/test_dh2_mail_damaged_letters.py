"""A letter the mail gateway cannot decode is shown as damaged, not left out (D14)."""

from __future__ import annotations

from email.message import Message

import pytest

from weebot.interfaces.gateways.email import _decode_text


@pytest.mark.parametrize("charset", ["utf-8", "no-such-charset", None])
def test_a_damaged_letter_stays_visible(charset):
    part = Message()
    if charset:
        part["Content-Type"] = f'text/plain; charset="{charset}"'
    assert _decode_text(part, b"do not p\xffay") == "do not p\ufffday"


def test_a_named_charset_is_still_used():
    part = Message()
    part["Content-Type"] = 'text/plain; charset="iso-8859-7"'
    assert _decode_text(part, "γεια".encode("iso-8859-7")) == "γεια"
