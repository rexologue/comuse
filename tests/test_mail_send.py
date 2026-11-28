"""Sending as mail clients do: a reply stays in its thread, a hidden copy stays hidden,
a forward carries the letter and nothing of its own headers; and a letter whose fate
is unknown is not reported as unsent (sending it again would deliver it twice)."""

from __future__ import annotations

import smtplib

import pytest

from common.tools import ToolError
from internal_tools.mail.adapters import imap_smtp
from tests.test_mail import _send_context, _sent_context
from tests.test_mail_read import LETTER, Mailbox, _mime


CONFIG = {"email": "agent@company.ru"}


def _build(**kw):
    return imap_smtp.build_message(CONFIG, **{"to": ["boss@company.ru"], "cc": [], "subject": "Счёт", "body": "b", "attachments": [], **kw})


@pytest.mark.parametrize(
    ("parent", "in_reply_to", "references"),
    [
        ({"message_id": "<m2@x>", "references": ["<m0@x>", "<m1@x>"], "in_reply_to": "<m1@x>"}, "<m2@x>", "<m0@x> <m1@x> <m2@x>"),
        ({"message_id": "<m2@x>", "references": [], "in_reply_to": "<m1@x>"}, "<m2@x>", "<m1@x> <m2@x>"),   # no References: its In-Reply-To
        ({"message_id": "<m2@x>", "references": [], "in_reply_to": None}, "<m2@x>", "<m2@x>"),
        ({"message_id": None, "references": [], "in_reply_to": None}, None, None),                         # nothing to thread by
    ],
)
def test_a_reply_stays_in_its_thread(parent, in_reply_to, references):
    message = _build(parent={"subject": "Счёт", **parent})

    assert (message["In-Reply-To"], message["References"]) == (in_reply_to, references)
    assert message["Subject"] == "Re: Счёт"


@pytest.mark.parametrize("subject", ["Счёт", "Re: Счёт", "RE[2]: Счёт", "Ответ: Счёт", "AW: Счёт", "Re: Re: Счёт", "Re:Re: RE: Счёт"])
def test_a_reply_subject_gets_one_re(subject):
    """However many prefixes it came with (a template's «Re: {{ subject }}» on a «Re:» letter)."""
    assert _build(subject=subject, parent={"message_id": None, "references": [], "in_reply_to": None})["Subject"] == "Re: Счёт"


def test_the_message_id_names_the_senders_domain():
    assert _build()["Message-ID"].endswith("@company.ru>")


def test_a_hidden_copy_is_in_our_copy_only():
    message = _build(bcc=["secret@company.ru"], reply_to="pay@company.ru")

    assert message["Bcc"] == "secret@company.ru" and message["Reply-To"] == "pay@company.ru"


class FakeSMTP(smtplib.SMTP):
    """smtplib's own send_message over a talk we script: no socket."""

    def __init__(self, fail_at: str | None, error: Exception, extensions: tuple[str, ...] = ()):
        super().__init__()
        self.fail_at, self.error, self.extensions = fail_at, error, extensions
        # As after EHLO: smtplib passes MAIL options only then.
        self.does_esmtp = True
        self.envelope: list[str] = []
        self.options: list[str] = []
        self.sent: bytes | None = None


    def ehlo_or_helo_if_needed(self):
        pass


    def has_extn(self, name):
        return name.lower() in self.extensions


    def mail(self, sender, options=()):
        self.options = list(options)
        if self.fail_at == "mail":
            raise self.error
        return 250, b"ok"


    def rcpt(self, recipient, options=()):
        self.envelope.append(recipient)
        return 250, b"ok"


    def data(self, msg):
        if self.fail_at == "data":
            raise self.error
        self.sent = msg
        return 250, b"ok"


def _smtp(monkeypatch, fail_at=None, error=None, extensions=()) -> FakeSMTP:
    smtp = FakeSMTP(fail_at, error, extensions)
    monkeypatch.setattr(imap_smtp._smtp, "__enter__", lambda self: smtp)
    monkeypatch.setattr(imap_smtp._smtp, "__exit__", lambda self, *exc: None)
    return smtp


def test_a_hidden_copy_goes_in_the_envelope_not_the_letter(monkeypatch):
    smtp = _smtp(monkeypatch)

    imap_smtp.send(CONFIG, "", _build(bcc=["secret@company.ru"]))

    assert smtp.envelope == ["boss@company.ru", "secret@company.ru"]
    assert b"secret@company.ru" not in smtp.sent


@pytest.mark.parametrize(
    ("body", "extensions", "options"),
    [
        ("Добрый день", ("8bitmime",), ["BODY=8BITMIME"]),   # 8-bit text, said so
        ("Hello", ("8bitmime",), []),                         # plain ASCII: nothing to say
        ("Добрый день", (), []),                              # a server without it is not told what it does not know
    ],
)
def test_an_8bit_letter_is_said_to_be_one(monkeypatch, body, extensions, options):
    smtp = _smtp(monkeypatch, extensions=extensions)

    imap_smtp.send(CONFIG, "", _build(body=body))

    assert smtp.options == options


@pytest.mark.parametrize(
    ("fail_at", "error", "unknown"),
    [
        ("data", smtplib.SMTPServerDisconnected("Connection unexpectedly closed"), True),
        ("data", TimeoutError("timed out"), True),
        ("data", smtplib.SMTPDataError(554, b"rejected"), False),       # the server said no: nothing went out
        ("mail", smtplib.SMTPServerDisconnected("closed"), False),       # broke before the letter went
    ],
)
def test_a_letter_lost_in_transit_is_unknown(monkeypatch, fail_at, error, unknown):
    _smtp(monkeypatch, fail_at, error)

    with pytest.raises(ToolError) as caught:
        imap_smtp.send(CONFIG, "", _build())

    assert isinstance(caught.value, imap_smtp.DeliveryUnknown) is unknown


async def test_an_unknown_send_is_not_an_error_to_retry(monkeypatch):
    from internal_tools.mail.send import Input, send

    def lost(*a):
        raise imap_smtp.DeliveryUnknown("связь оборвалась")

    monkeypatch.setattr(imap_smtp, "send", lost)
    monkeypatch.setattr(imap_smtp, "append_sent", lambda *a: pytest.fail("no copy of a letter that may not have gone"))
    ctx = _sent_context({})

    out = await send(Input(account="work", to=["boss@company.local"], subject="s", body="b"), ctx)

    assert out.mode == "unknown" and "Неизвестно, ушло ли письмо" in ctx.notifications[0]


@pytest.mark.parametrize(("mode", "settings", "answered"), [("chat", {}, True), ("run", {}, False), ("run", {"send_directly": True}, True)])
async def test_the_letter_replied_to_is_marked_answered_once_the_reply_is_gone(monkeypatch, mode, settings, answered):
    from internal_tools.mail.send import Input, send

    flags = []
    monkeypatch.setattr(imap_smtp, "thread_of", lambda *a, **k: {"subject": "Счёт", "message_id": "<m@x>", "references": [], "in_reply_to": None})
    monkeypatch.setattr(imap_smtp, "send", lambda *a: {})
    monkeypatch.setattr(imap_smtp, "append_sent", lambda *a: "Sent")
    monkeypatch.setattr(imap_smtp, "append_draft", lambda *a: "Drafts")
    monkeypatch.setattr(imap_smtp, "set_flag", lambda *a, **k: flags.append((k["uid"], k["flag"])))

    await send(Input(account="work", to=["boss@company.local"], subject="Счёт", body="b", in_reply_to=7), _send_context(mode, settings))

    assert flags == ([(7, r"\Answered")] if answered else [])


async def test_a_flag_that_fails_does_not_fail_a_sent_reply(monkeypatch):
    from internal_tools.mail.send import Input, send

    def broken(*a, **k):
        raise ToolError("Письмо 7 в «INBOX» не найдено")

    monkeypatch.setattr(imap_smtp, "thread_of", lambda *a, **k: {"subject": "s", "message_id": None, "references": [], "in_reply_to": None})
    monkeypatch.setattr(imap_smtp, "send", lambda *a: {})
    monkeypatch.setattr(imap_smtp, "append_sent", lambda *a: "Sent")
    monkeypatch.setattr(imap_smtp, "set_flag", broken)
    ctx = _sent_context({})

    out = await send(Input(account="work", to=["boss@company.local"], subject="s", body="b", in_reply_to=7), ctx)

    assert out.mode == "sent" and "не помечено отвеченным" in ctx.logs[0]


@pytest.fixture
def source(monkeypatch):
    raw = LETTER.replace(b"From:", b"Received: from relay.internal\r\nBcc: hidden@company.ru\r\nFrom:", 1)
    box = Mailbox(raw)
    monkeypatch.setattr(imap_smtp._imap, "__enter__", lambda self: box)
    monkeypatch.setattr(imap_smtp._imap, "__exit__", lambda self, *exc: None)


def _forward(**kw):
    return imap_smtp.forward_message(CONFIG, "", **{"folder": "INBOX", "uid": 7, "to": ["boss@company.ru"], "cc": [], "bcc": [], "note": "Посмотри", "attachments": True, **kw})


def test_a_forward_carries_the_letter_under_the_note(source):
    message = _forward()

    assert message["Subject"] == "Fwd: Счёт"
    text = message.get_body(("plain",)).get_content()
    assert text.startswith("Посмотри\n\n---------- Пересылаемое письмо ----------\nОт: Бухгалтерия <buh@company.ru>")
    assert "Копия: boss@company.ru" in text and text.rstrip().endswith("Счёт во вложении")
    assert [(part.get_filename(), part.get_content()) for part in message.iter_attachments()] == [("счёт.txt", "42 300")]


def test_a_forward_keeps_none_of_the_sources_own_headers(source):
    sent = _forward().as_bytes()

    assert b"relay.internal" not in sent and b"hidden@company.ru" not in sent and b"<m2@company.ru>" not in sent


def test_a_forward_without_its_files(source):
    assert list(_forward(attachments=False).iter_attachments()) == []


def test_a_forwarded_letter_inside_is_forwarded_as_a_letter(monkeypatch):
    raw = ("Subject: Fwd: Акт\r\n" + _mime("Content-Type: text/plain\r\n\r\nсм.", "Content-Type: message/rfc822\r\n\r\nSubject: Акт\r\n\r\nтело")).encode()
    box = Mailbox(raw)
    monkeypatch.setattr(imap_smtp._imap, "__enter__", lambda self: box)
    monkeypatch.setattr(imap_smtp._imap, "__exit__", lambda self, *exc: None)

    message = _forward()
    inner = next(message.iter_attachments())

    assert message["Subject"] == "Fwd: Акт"          # one Fwd:, not two
    assert inner.get_content_type() == "message/rfc822" and inner.get_filename() == "Акт.eml"
    # The letter inside as it came: its bytes, its headers.
    assert "тело".encode() in message.as_bytes() and b"Subject: Fwd" not in inner.as_bytes()


async def test_a_forward_in_a_dry_run_is_a_draft(monkeypatch, source):
    from internal_tools.mail.forward import Input, forward

    monkeypatch.setattr(imap_smtp, "send", lambda *a: pytest.fail("a dry run sent a letter"))
    monkeypatch.setattr(imap_smtp, "append_draft", lambda *a: "Drafts")

    ctx = _send_context("run", {"send_directly": True}, dry_run=True)
    out = await forward(Input(account="work", uid=7, to=["boss@company.local"]), ctx)

    assert out.mode == "draft" and out.folder == "Drafts"
    # What the dry run left behind is said, not «nothing changed».
    assert ctx.logs == ["Пробный запуск: письмо «Fwd: Счёт» не отправлено, а сохранено черновиком в «Drafts» ящика «work»"]


def _guarded(mode="chat", **config):
    from common.tools import ToolContext
    from common.tools.context import Credential

    account = {"email": "agent@company.ru", "allowed_recipients": "*@company.ru, Partner@Other.ru", **config}
    return ToolContext(mode=mode, settings=None, paths=None, credentials={"account": Credential(name="work", kind="imap_smtp", config=account, secret="")})


@pytest.mark.parametrize(
    ("to", "cc", "bcc", "refused"),
    [
        (["boss@company.ru"], ["partner@other.ru"], [], None),             # masks and addresses, any case
        (["boss@company.ru"], [], ["spy@evil.ru"], "spy@evil.ru"),         # a hidden copy is a recipient too
        (["x@company.ru.evil.ru"], [], [], "x@company.ru.evil.ru"),       # the domain whole, not its start
    ],
)
async def test_a_mailbox_writes_only_to_whom_it_may(monkeypatch, to, cc, bcc, refused):
    from internal_tools.mail.send import Input, send

    monkeypatch.setattr(imap_smtp, "send", lambda *a: {})
    monkeypatch.setattr(imap_smtp, "append_sent", lambda *a: "Sent")

    letter = Input(account="work", to=to, cc=cc, bcc=bcc, subject="s", body="b")
    if refused is None:
        assert (await send(letter, _guarded())).mode == "sent"
    else:
        with pytest.raises(ToolError, match=f"не разрешены: {refused}"):
            await send(letter, _guarded())


async def test_a_refused_recipient_gets_no_draft_and_no_forward(monkeypatch, source):
    from internal_tools.mail import create_draft, forward
    from internal_tools.mail.send import Input

    monkeypatch.setattr(imap_smtp, "append_draft", lambda *a: pytest.fail("a draft to whom the mailbox may not write"))

    with pytest.raises(ToolError, match="можно писать только"):
        await create_draft.create_draft(Input(account="work", to=["spy@evil.ru"], subject="s", body="b"), _guarded())

    with pytest.raises(ToolError, match="можно писать только"):
        await forward.forward(forward.Input(account="work", uid=7, to=["spy@evil.ru"]), _guarded("run"))


@pytest.mark.parametrize(("value", "ok"), [("", True), ("*@company.ru, boss@other.ru", True), ("*", False), ("company.ru", False)])
def test_the_allowlist_is_checked_when_the_account_is_saved(value, ok):
    from common.tools.accounts import get_account_kind

    import internal_tools.mail.accounts  # noqa: F401  (registers the kind)

    config = {"email": "a@company.ru", "imap_host": "imap.test", "smtp_host": "smtp.test", "allowed_recipients": value}
    prepare = get_account_kind("imap_smtp").prepare

    if ok:
        prepare(config)
    else:
        with pytest.raises(ValueError):
            prepare(config)


def test_a_forward_keeps_the_senders_names_for_its_files(monkeypatch):
    """The recipient got `_COM1.txt`: the name made safe for our disk, not the sender's."""
    raw = ("Subject: Файлы\r\n" + _mime(
        "Content-Type: text/plain\r\n\r\nсм.",
        'Content-Type: text/plain\r\nContent-Disposition: attachment; filename="COM1.txt"\r\n\r\nraz',
    )).encode()
    box = Mailbox(raw)
    monkeypatch.setattr(imap_smtp._imap, "__enter__", lambda self: box)
    monkeypatch.setattr(imap_smtp._imap, "__exit__", lambda self, *exc: None)

    assert [part.get_filename() for part in _forward().iter_attachments()] == ["COM1.txt"]


def test_a_letter_attached_goes_as_a_letter(tmp_path):
    """inner.eml came back as 516 bytes of base64 text: message/rfc822 with base64."""
    from email import message_from_bytes, policy

    inner = tmp_path / "inner.eml"
    inner.write_bytes("Subject: Акт\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<p>тело</p>".encode())

    message = imap_smtp.build_message({"email": "me@company.ru"}, to=["me@company.ru"], cc=[], subject="s", body="b", attachments=[inner])
    [part] = list(message_from_bytes(message.as_bytes(), policy=policy.default).iter_attachments())

    assert part.get_content_type() == "message/rfc822" and part.get_filename() == "inner.eml"
    assert part.get_content()["Subject"] == "Акт"


def test_a_connection_the_server_dropped_is_said_in_words_and_a_read_is_tried_again(monkeypatch):
    """«Сбой `mail.search`: abort('command: UID => problems with connection')», and the
    run failed on a drop an immediate rerun did not have."""
    import imaplib

    class Conn:
        def logout(self):
            pass

        def shutdown(self):
            pass

    box = imap_smtp._imap({"imap_host": "imap.example.test"}, "")
    box.conn = Conn()

    dropped = imaplib.IMAP4.abort("command: UID => problems with connection")
    with pytest.raises(imap_smtp.ConnectionLost, match="Соединение с почтовым сервером imap.example.test оборвалось"):
        box.__exit__(type(dropped), dropped, None)

    # A read is tried once more; a second drop is said in words.
    tries = []

    class Cut:
        def __init__(self, config, secret):
            pass

        def __enter__(self):
            tries.append(1)
            raise imap_smtp.ConnectionLost("Соединение с почтовым сервером imap.example.test оборвалось: EOF")

        def __exit__(self, *exc):
            return None

    monkeypatch.setattr(imap_smtp, "_imap", Cut)
    with pytest.raises(ToolError, match="оборвалось"):
        imap_smtp.folder_list({"imap_host": "imap.example.test"}, "")
    assert len(tries) == 2
