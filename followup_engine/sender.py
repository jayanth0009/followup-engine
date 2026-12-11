"""Where a message actually leaves the system.

The engine hands a Message to a Sender. That is the only seam where a real
delivery could happen, which is why the shipped senders are deliberately
local: an outbox of .eml files (the demo) and a recorder (the tests). Wiring
an SMTP sender in is a few lines, and doing so is a decision, not a default.
"""
from __future__ import annotations

import os
from email.message import EmailMessage
from pathlib import Path
from typing import Protocol

from .models import Message


class Sender(Protocol):
    def send(self, message: Message) -> None: ...


class RecordingSender:
    def __init__(self) -> None:
        self.sent: list[Message] = []
        self.fail_on_call: int | None = None
        self.calls = 0

    def send(self, message: Message) -> None:
        self.calls += 1
        if self.fail_on_call is not None and self.calls == self.fail_on_call:
            raise RuntimeError("simulated transport failure")
        self.sent.append(message)


class OutboxSender:
    """Writes one .eml per message, atomically, into a directory."""

    def __init__(self, directory: Path | str, sender_address: str = "no-reply@northgate.example"):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.sender_address = sender_address

    def path_for(self, message: Message) -> Path:
        safe = message.dedupe_key[:12]
        return self.directory / f"{message.customer_id}-{message.action}-{safe}.eml"

    def send(self, message: Message) -> None:
        email = EmailMessage()
        email["From"] = self.sender_address
        email["To"] = message.email
        email["Subject"] = message.subject
        email["X-Followup-Dedupe-Key"] = message.dedupe_key
        email.set_content(message.body)
        target = self.path_for(message)
        temp = target.with_suffix(".tmp")
        temp.write_bytes(bytes(email))
        os.replace(temp, target)
