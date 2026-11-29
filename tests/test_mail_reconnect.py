"""A connection the network dropped while it opened (Yandex cut the TLS handshake now
and then: the letter went, its copy in Sent did not) is tried again; a refused login or
a server that hangs is not."""

from __future__ import annotations

import imaplib
import ssl

import pytest

from common.tools import ToolError
from internal_tools.mail.adapters import imap_smtp


CONFIG = {"imap_host": "imap.example.test", "imap_port": 993, "imap_security": "ssl", "email": "me@example.test"}


class _Conn:
    def __init__(self, login_error=None):
        self.login_error = login_error

    def login(self, *_):
        if self.login_error:
            raise self.login_error

    def logout(self):
        pass

    def shutdown(self):
        pass


@pytest.fixture
def opened(monkeypatch):
    monkeypatch.setattr(imap_smtp, "_RETRY_PAUSE_SEC", 0)
    outcomes: list = []
    tries: list[int] = []

    def open_(*_, **__):
        tries.append(1)
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(imap_smtp.imaplib, "IMAP4_SSL", open_)
    return outcomes, tries


def test_a_dropped_handshake_is_tried_again(opened):
    outcomes, tries = opened
    outcomes += [ssl.SSLEOFError(8, "EOF occurred in violation of protocol"), _Conn()]

    with imap_smtp._imap(CONFIG, "secret"):
        pass

    assert len(tries) == 2


def test_a_refused_login_is_not_tried_again(opened):
    outcomes, tries = opened
    outcomes += [_Conn(login_error=imaplib.IMAP4.error("AUTHENTICATIONFAILED")), _Conn()]

    with pytest.raises(ToolError, match="AUTHENTICATIONFAILED"):
        with imap_smtp._imap(CONFIG, "secret"):
            pass

    assert len(tries) == 1


def test_a_hanging_server_is_not_tried_again(opened):
    outcomes, tries = opened
    outcomes += [TimeoutError("timed out"), _Conn()]

    with pytest.raises(ToolError, match="timed out"):
        with imap_smtp._imap(CONFIG, "secret"):
            pass

    assert len(tries) == 1


def test_three_drops_in_a_row_are_reported(opened):
    outcomes, tries = opened
    outcomes += [ConnectionResetError("reset")] * 3

    with pytest.raises(ToolError, match="reset"):
        with imap_smtp._imap(CONFIG, "secret"):
            pass

    assert len(tries) == 3
