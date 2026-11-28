"""Delivery sinks (mail) and optional Markdown archive exporters."""

from .archive import write_markdown_archive
from .mail import (
    DeliverySink,
    MCPMailSink,
    MailNotSent,
    NoopSink,
    SMTPSink,
    SendOutcomeUnknown,
    build_mail_sink,
)

__all__ = [
    "DeliverySink",
    "MCPMailSink",
    "MailNotSent",
    "NoopSink",
    "SMTPSink",
    "SendOutcomeUnknown",
    "build_mail_sink",
    "write_markdown_archive",
]
