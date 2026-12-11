"""Email templates: merge fields live in files, decisions live in rules.py."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from jinja2 import Environment, FileSystemLoader, StrictUndefined

DEFAULT_DIR = Path(__file__).parent / "email_templates"


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    body: str


class TemplateSet:
    """Loads <name>.txt files whose first line is 'Subject: ...'."""

    def __init__(self, directory: Path | str = DEFAULT_DIR):
        self.directory = Path(directory)
        self._env = Environment(
            loader=FileSystemLoader(str(self.directory)),
            undefined=StrictUndefined,
            autoescape=False,
            keep_trailing_newline=True,
        )

    def names(self) -> list[str]:
        return sorted(path.stem for path in self.directory.glob("*.txt"))

    def render(self, name: str, context: Mapping[str, Any]) -> RenderedEmail:
        source = self._env.get_template(f"{name}.txt").render(**context)
        first_line, sep, body = source.partition("\n")
        if not sep or not first_line.lower().startswith("subject:"):
            raise ValueError(f"template {name!r} must start with a 'Subject:' line")
        subject = first_line.split(":", 1)[1].strip()
        if not subject:
            raise ValueError(f"template {name!r} has an empty subject")
        lines = body.split("\n")
        while lines and lines[0].strip() in ("", "---"):
            lines.pop(0)
        return RenderedEmail(subject=subject, body="\n".join(lines).rstrip() + "\n")
