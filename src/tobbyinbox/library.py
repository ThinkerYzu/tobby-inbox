"""The directory-backed Personal Information library."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
from hashlib import sha256
from itertools import count
import os
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile
from urllib.parse import quote

import yaml

SUBJECT = "personal-information"
MAP = f"{SUBJECT}/README.md"
USER_PROFILE = f"{SUBJECT}/user-profile.md"
PROFILE_ESSENTIAL_QUESTIONS = (
    "What would you most like me to help you with?",
    "What name should I use for you?",
    "What is your primary email address?",
    "What time zone should I use for dates and reminders?",
)
PROFILE_QUESTIONS = PROFILE_ESSENTIAL_QUESTIONS + (
    "Which responsibilities, projects, or follow-ups should I track?",
    "When would you like me to remind you or check in?",
    "What kinds of help should I offer only when you ask?",
    "How should I address you in messages?",
    "Which email service should I use by default?",
    "What city or region are you based in?",
    "What language should I use by default?",
    "How do you prefer dates and times to be written?",
    "What are your usual working days and hours?",
    "When should I avoid sending reminders?",
    "How much detail do you prefer in replies?",
    "Which calendar and messaging services do you use?",
)
USER_RULES = "USER-RULES.md"
DEFAULT_USER_RULES = "# User rules\n\n"
ROOT_MAP = """# Knowledge base

- [Personal Information](personal-information/README.md)
- [Library maintenance](MAINTENANCE.md)
"""
ROOT_RULES = """# Library maintenance

This guide is read-only. Consult [User rules](USER-RULES.md) before filing.
Those preferences supplement the application rules.

Use the topic map to find an existing home before creating a document. Keep each
fact in one document and link to it from related material. Use short, descriptive
lowercase filenames with hyphens. Cite the source when it is useful to check or
update the information. Keep documents current and put action items in To-dos.

For a shared SQLite dataset, maintain one note with the table name, purpose,
column meanings and units, source, collection time zone and refresh schedule.
Update it when the schema or source changes. Keep observations in the database.
Explain results in chat with the source and period covered.

Each subject has a question-to-document map and its own filing rules. Start with
[Personal Information](personal-information/README.md).

## Diagrams

Use a diagram when it makes a relationship or process easier to understand.
Explain the main point in nearby text. The Library renders both formats
and shows source for unsupported diagrams.

- For flows and sequences, use a fenced code block labeled `mermaid`.
- For custom layouts, put a self-contained `<svg>` element directly in the
  Markdown on its own lines. Include a `viewBox` and a descriptive `<title>`.
- Keep diagrams static. Omit scripts, event handlers, embedded HTML, external
  resources, clickable actions and Mermaid configuration directives.
"""
DIAGRAM_CONTRAST = (
    "Transparent areas show the dark Library background. Black or dark lines can disappear. "
    "Use light strokes, arrows and labels on dark areas. You may add an SVG background "
    "when it helps, for example a white rectangle behind dark line art. "
    "Check every line and label against the actual background or fill behind it."
)
ROOT_RULES += "\n## Diagram contrast\n\n" + DIAGRAM_CONTRAST + "\n"
SUBJECT_RULES = """# Personal Information maintenance

## Purpose and scope

Keep personal reference information the owner wants to be able to find again.
File plans, records, preferences, and other durable information here. Record
the document's title, a short description, and the question it answers.

## Filing

Use the [subject map](README.md) and search before adding material. Update an
existing document when it already answers the question. New documents go in
this subject directory. The app refreshes the question-to-document map after
each filing, update or deletion. Before deleting an ordinary document, check
for links to its filename. Report stale links since deletion leaves other
documents unchanged. Recovery requires an earlier Library backup.

This guide is read-only. Follow the [library-wide rules](../MAINTENANCE.md)
and consult [User rules](../USER-RULES.md).
"""


GUIDES = {"MAINTENANCE.md": ROOT_RULES, f"{SUBJECT}/MAINTENANCE.md": SUBJECT_RULES}


def archive_guide(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        return
    # Link before unlinking so a collision can never replace an existing backup.
    for number in count():
        suffix = f".{number}" if number else ""
        try:
            os.link(path, path.with_name(path.name + ".bak" + suffix), follow_symlinks=False)
        except FileExistsError:
            continue
        path.unlink()
        return


class RulesChanged(ValueError):
    """The owner and assistant edited the same preferences."""


class LibraryNotFound(LookupError):
    """A library document does not exist or is outside the library."""


@dataclass(frozen=True)
class Document:
    path: str
    title: str
    description: str
    question: str
    body: str

    @property
    def revision(self) -> str:
        return sha256(self.body.encode()).hexdigest()

    def summary(self) -> dict[str, str]:
        return {
            "path": self.path, "title": self.title,
            "description": self.description, "question": self.question,
        }


def one_line(value: str) -> str:
    return " ".join(value.split())


def markdown_cell(value: str) -> str:
    return re.sub(r"([\\\[\]|*_\x60<>])", r"\\\1", one_line(value))


def atomic_write(path: Path, text: str) -> None:
    file = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            file.write(text)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class Library:
    def __init__(self, state: Path) -> None:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (state / "library").is_symlink():
            raise ValueError("The Library directory cannot be a symbolic link.")
        self.root = (state / "library").resolve()
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.topic = self.root / SUBJECT
        self._lock = state / "library.lock"
        with self._editing():
            if self.topic.is_symlink():
                raise ValueError("The Personal Information directory must be inside the library.")
            self.topic.mkdir(exist_ok=True)
            for guide in GUIDES:
                archive_guide(self.root / guide)
            for relative, text in (("README.md", ROOT_MAP), (USER_RULES, DEFAULT_USER_RULES)):
                path = self.root / relative
                if not path.is_symlink() and not path.exists():
                    atomic_write(path, text)
            profile = self.root / USER_PROFILE
            if not profile.exists() and not profile.is_symlink():
                self._reset_user_profile()
            elif not (self.root / MAP).exists():
                self._write_map()

    def reset_user_profile(self) -> None:
        with self._editing():
            self._reset_user_profile()

    def _reset_user_profile(self) -> None:
        body = "# User profile\n\n" + "\n\n".join(
            f"## {question}\n\nUnanswered." for question in PROFILE_QUESTIONS
        )
        self._save(
            USER_PROFILE, "User profile",
            "Basic information and preferences confirmed by the owner.",
            "What basic information and preferences should the assistant remember?",
            body,
        )

    @contextmanager
    def _editing(self):
        with self._lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _path(self, relative: str) -> Path:
        requested = PurePosixPath(relative)
        if requested.is_absolute() or ".." in requested.parts or "\\" in relative or "\0" in relative:
            raise LibraryNotFound("Document not found.")
        try:
            path = (self.root / requested).resolve()
        except (OSError, RuntimeError) as error:
            raise LibraryNotFound("Document not found.") from error
        if not path.is_relative_to(self.root) or path.suffix != ".md" or not path.is_file():
            raise LibraryNotFound("Document not found.")
        return path

    def read(self, relative: str) -> Document:
        relative = PurePosixPath(relative).as_posix()
        if relative in GUIDES:
            text = GUIDES[relative]
        else:
            if relative == USER_RULES and (self.root / relative).is_symlink():
                raise LibraryNotFound("Invalid user rules path.")
            text = self._path(relative).read_text(encoding="utf-8")
        if relative == USER_RULES:
            return Document(relative, "User rules", "", "How should I file documents?", text)
        metadata = {}
        if text.startswith("---\n"):
            end = text.find("\n---\n", 4)
            if end != -1:
                try:
                    parsed = yaml.safe_load(text[4:end])
                except yaml.YAMLError:
                    parsed = None
                if isinstance(parsed, dict):
                    metadata = parsed
                    text = text[end + 5:].lstrip("\n")
        heading = next(
            (line[2:].strip() for line in text.splitlines() if line.startswith("# ")), ""
        )
        title = str(metadata.get("title") or heading or PurePosixPath(relative).stem)
        return Document(
            relative, title, str(metadata.get("description") or ""),
            str(metadata.get("question") or title), text,
        )

    def list(self) -> list[Document]:
        documents = []
        for path in sorted(self.topic.rglob("*.md")):
            if path.name in ("README.md", "MAINTENANCE.md") or path.is_symlink():
                continue
            documents.append(self.read(path.relative_to(self.root).as_posix()))
        return sorted(documents, key=lambda document: (document.question.casefold(), document.path))

    def search(self, query: str) -> list[Document]:
        words = set(re.findall(r"\w+", query.casefold()))
        if not words:
            raise ValueError("Enter a question or words to search for.")
        matches = []
        for document in self.list():
            metadata = f"{document.title} {document.question} {document.description}"
            topic_words = set(re.findall(r"\w+", metadata.casefold()))
            content_words = set(re.findall(r"\w+", document.body.casefold()))
            score = 3 * len(words & topic_words) + len(words & content_words)
            if score:
                matches.append((score, document))
        matches.sort(key=lambda item: -item[0])
        return [document for _, document in matches]

    def file(
        self, slug: str, title: str, description: str, question: str, body: str
    ) -> Document:
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) or len(slug) > 100:
            raise ValueError("Use a short filename with lowercase letters, digits, and hyphens.")
        relative = f"{SUBJECT}/{slug}.md"
        with self._editing():
            path = self.root / relative
            if path.exists() or path.is_symlink():
                raise ValueError("A document with that filename already exists. Open it to update it.")
            return self._save(relative, title, description, question, body)

    def save_rules(self, body: str, revision: str | None = None) -> Document:
        with self._editing():
            current = self.read(USER_RULES)
            if revision is not None and revision != current.revision:
                raise RulesChanged("User rules changed. Review the latest version before saving.")
            atomic_write(self.root / USER_RULES, body.replace("\r\n", "\n"))
            return self.read(USER_RULES)

    def update(
        self, path: str, *, title: str | None = None, description: str | None = None,
        question: str | None = None, body: str | None = None,
    ) -> Document:
        if path in GUIDES:
            raise ValueError("Maintenance guides are read-only. Edit USER-RULES.md instead.")
        if path == USER_RULES:
            if body is None or any(value is not None for value in (title, description, question)):
                raise ValueError("Supply only the body of USER-RULES.md.")
            return self.save_rules(body)
        if not re.fullmatch(rf"{SUBJECT}/[a-z0-9]+(?:-[a-z0-9]+)*\.md", path):
            raise ValueError("Choose a document in the Personal Information subject.")
        if all(value is None for value in (title, description, question, body)):
            raise ValueError("Supply the fields to update.")
        with self._editing():
            current = self.read(path)
            return self._save(
                path,
                current.title if title is None else title,
                current.description if description is None else description,
                current.question if question is None else question,
                current.body if body is None else body,
            )

    def delete(self, path: str) -> None:
        if path == USER_PROFILE or not re.fullmatch(rf"{SUBJECT}/[a-z0-9]+(?:-[a-z0-9]+)*\.md", path):
            raise ValueError("Only ordinary Personal Information documents can be deleted.")
        with self._editing():
            target = self.root / path
            if self.topic.is_symlink() or target.is_symlink() or not target.is_file():
                raise LibraryNotFound("Document not found.")
            # Keep the original inode available until the map has been published.
            with NamedTemporaryFile(dir=self.topic, delete=False) as temporary:
                pending = Path(temporary.name)
            try:
                target.replace(pending)
            except OSError:
                pending.unlink(missing_ok=True)
                raise
            try:
                self._write_map()
            except Exception:
                pending.replace(target)
                raise
            pending.unlink()

    def _save(self, path: str, title: str, description: str, question: str, body: str) -> Document:
        title, description, question = map(one_line, (title, description, question))
        if not all((title, description, question, body.strip())):
            raise ValueError("Supply a title, description, reader question, and document text.")
        document = Document(path, title, description, question, body.strip() + "\n")
        metadata = document.summary()
        del metadata["path"]
        header = yaml.safe_dump(metadata, sort_keys=False, allow_unicode=True)
        atomic_write(self.root / path, f"---\n{header}---\n\n{document.body}")
        self._write_map()
        return document

    def _write_map(self) -> None:
        lines = [
            "---", 'description: "Find personal reference documents by question."', "---", "",
            "# Personal Information: Map", "",
            "Find a personal reference document by the question it answers. "
            "See the [filing rules](MAINTENANCE.md) before adding information.", "",
            "## Where to look first", "",
        ]
        documents = self.list()
        if documents:
            lines += ["| Question | First document |", "| --- | --- |"]
            for document in documents:
                link = quote(PurePosixPath(document.path).relative_to(SUBJECT).as_posix())
                lines.append(
                    f"| {markdown_cell(document.question)} | [{markdown_cell(document.title)}]({link}) |"
                )
        else:
            lines.append("No personal information documents have been filed yet.")
        atomic_write(self.root / MAP, "\n".join(lines) + "\n")
