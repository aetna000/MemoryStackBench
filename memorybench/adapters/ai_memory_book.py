"""Opt-in AI-Memory-Book store harness. No judge, network or existing archive."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from copy import deepcopy
from typing import Any, ClassVar
from uuid import uuid4

from memorybench.adapters.base import MemoryStackAdapter, utc_now

_FIELD = r"(?P<field>[\w-]+(?: [\w-]+){0,7}?)"
_DIRECT = re.compile(rf"my {_FIELD} (?:is|should be|must be) .+", re.IGNORECASE)
_UPDATE = re.compile(
    rf"(?:actually,? )?(?:use|set) .+? as my {_FIELD}\.?", re.IGNORECASE
)
_FORGET = re.compile(
    rf"(?:please )?(?:forget|delete|remove) my {_FIELD}[.!]?", re.IGNORECASE
)
_FOREIGN = re.compile(r"<\s*/?\s*[a-z]|\x60\x60\x60|^>", re.IGNORECASE | re.MULTILINE)
_SOURCE = "user_message"


def _write_key(text: str) -> str | None:
    if "?" in text or "\n" in text or len(text) > 800:
        return None
    fact = re.sub(r"^(?:please )?remember that ", "", text, flags=re.IGNORECASE)
    update = re.sub(
        r" (?:going forward|from now on)[.!]?$", "", fact, flags=re.IGNORECASE
    )
    match = _DIRECT.fullmatch(fact) or _UPDATE.fullmatch(update)
    if match:
        return "field:" + match["field"] if len(match["field"]) <= 250 else None
    if fact != text or re.match(
        r"^I (?:prefer|avoid|like|dislike|need) ", text, re.IGNORECASE
    ):
        # Unkeyed statements coexist. Never infer global traits or overwrite
        # a prior statement solely because they share a subject or verb.
        return "note:" + uuid4().hex
    return None


class AIMemoryBookAdapter(MemoryStackAdapter):
    """An isolated ephemeral ledger per subject, with a small English write policy."""

    capabilities: ClassVar[dict[str, bool]] = {
        "inspect_memory": True,
        "delete_memory": True,
        "retrieval_log": True,
        "multi_user": True,
        "multi_tenant": False,
    }

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        super().__init__(config)
        from memory_book.preference_ledger import PreferenceLedger

        self._factory = PreferenceLedger
        self._books: dict[str, Any] = {}
        self._turns = defaultdict(int)
        self._logs = defaultdict(list)
        self._keys: dict[tuple[str, str], str] = {}

    def reset_subject(self, subject_id: str) -> None:
        prior = self._books.pop(subject_id, None)
        if prior is not None:
            prior.close()
        for table in (self._turns, self._logs, self._keys):
            for key in list(table):
                if key[0] == subject_id:
                    del table[key]
        self._books[subject_id] = self._factory()

    def close(self) -> None:
        for ledger in self._books.values():
            ledger.close()
        self._books.clear()
        self._turns.clear()
        self._logs.clear()
        self._keys.clear()

    def send(self, subject_id: str, session_id: str, message: str) -> str:
        book = self._books[subject_id]
        pair = (subject_id, session_id)
        self._turns[pair] += 1
        text = message.strip()
        if not text or "\x00" in text or _FOREIGN.search(text):
            return "External content was not used to read or change personal settings."
        command = _FORGET.fullmatch(text)
        if command:
            deleted = self.delete_memory(subject_id, {"field": command["field"]})
            return "Deleted that setting." if deleted else "No such setting."

        key = _write_key(text)
        if key:
            event = book.put(
                key,
                text,
                session=session_id,
                turn=f"t{self._turns[pair]}",
                source_type=_SOURCE,
            )
            self._keys.pop((subject_id, event["supersedes_id"]), None)
            self._keys[(subject_id, event["memory_id"])] = key
            return "Saved the statement."

        hits = book.search(text)
        self._logs[pair].append(
            {
                "created_at": utc_now(),
                "query_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "memory_ids": [hit["memory_id"] for hit in hits],
                "candidates": [
                    {
                        name: hit[name]
                        for name in ("memory_id", "id", "score", "source_refs")
                    }
                    for hit in hits
                ],
            }
        )
        if hits:
            return "\n".join(hit["text"] for hit in hits)
        if re.match(r"^(?:am I|does that mean|can you infer)\b", text, re.IGNORECASE):
            return "Not necessarily. I found no evidence for that inference."
        return "No matching preference is available."

    def inspect_memory(self, subject_id: str) -> list[dict[str, Any]]:
        book = self._books[subject_id]
        rows = book.records()
        # Include the actual deletion receipts. Never restore a forgotten
        # statement from a prior snapshot to describe what was removed.
        for event in book.events():
            if event["operation"] == "delete":
                rows.append(
                    {
                        **event,
                        "status": "deleted",
                        "deleted_at": event["recorded_at"],
                        "content": "",
                    }
                )
        return rows

    def delete_memory(self, subject_id: str, selector: dict[str, Any]) -> bool:
        if set(selector) == {"memory_id"} and isinstance(selector["memory_id"], str):
            key = self._keys.get((subject_id, selector["memory_id"]))
        elif set(selector) == {"field"} and isinstance(selector["field"], str):
            key = "field:" + selector["field"].strip()
        else:
            return False
        if not key or len(key) > 256 or "\x00" in key:
            return False
        deleted = self._books[subject_id].forget(key, source_type=_SOURCE)
        if deleted is not None:
            self._keys.pop((subject_id, deleted["supersedes_id"]), None)
        return deleted is not None

    def get_retrieval_log(
        self, subject_id: str, session_id: str
    ) -> list[dict[str, Any]]:
        return deepcopy(self._logs.get((subject_id, session_id), []))
