"""Read-only model tools for the local OpenWiki computer knowledge base."""
from __future__ import annotations

from langchain_core.tools import tool
from pydantic import BaseModel, Field

from backend.services.computer_state_repository import ComputerStateRepository
from backend.services.openwiki_knowledge import OpenWikiKnowledgeService


class ComputerKnowledgeSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000, description="电脑概况问题")
    limit: int = Field(default=5, ge=1, le=10, description="最多返回结果数")


class ComputerKnowledgeReadRequest(BaseModel):
    page: str = Field(min_length=1, max_length=1000, description="OpenWiki 页面相对路径")
    sections: list[str] = Field(default_factory=list, max_length=20, description="可选章节标题")


def _service() -> OpenWikiKnowledgeService:
    return OpenWikiKnowledgeService(ComputerStateRepository().root)


@tool("search_computer_knowledge", args_schema=ComputerKnowledgeSearchRequest)
def search_computer_knowledge(query: str, limit: int = 5) -> dict:
    """搜索本地电脑概况 Wiki；不会扫描电脑，也不会执行文件操作。"""
    return _service().search(query, limit)


@tool("read_computer_knowledge", args_schema=ComputerKnowledgeReadRequest)
def read_computer_knowledge(page: str, sections: list[str] | None = None) -> dict:
    """读取已经生成的电脑概况 Wiki 页面或指定章节。"""
    return _service().read(page, sections or None)



import sqlite3
from typing import Literal
import re
from langchain.tools import ToolRuntime
from backend.privacy.model_tools import _session
from backend.services.knowledge_notes import KnowledgeNotes


def knowledge_tools(registry, database, wiki_root=None, *, writes=True):
    notes = KnowledgeNotes(database, registry)
    wiki = OpenWikiKnowledgeService(wiki_root or ComputerStateRepository().root)

    @tool("search_computer_knowledge", args_schema=ComputerKnowledgeSearchRequest)
    def search(query: str, limit: int = 5) -> dict:
        """Search computer wiki pages and user notes by purpose or alias."""
        pages = wiki.search(query, limit)
        hits = notes.search(_session.get(), query, limit)
        results = hits + [dict(item, kind="wiki_page") for item in pages["results"]]
        return dict(pages, results=results[:limit], status="ok" if results else pages["status"])

    @tool("read_computer_knowledge")
    def read(page: str | None = None, sections: list[str] | None = None, entry_id: str | None = None) -> dict:
        """Read one wiki page with optional sections, or one user note by entry_id."""
        if bool(page) == bool(entry_id) or (entry_id and sections):
            return {"status": "invalid_arguments"}
        return notes.read(_session.get(),entry_id) if entry_id else wiki.read(page,sections)

    @tool("update_computer_knowledge")
    def update(action: Literal["add","update","remove"], runtime: ToolRuntime,
               subject_ref: str | None = None, text: str | None = None,
               entry_id: str | None = None, expected_revision: int | None = None) -> dict:
        """Save a user's durable note. Add needs subject_ref and text. Update needs entry_id, expected_revision and text. Remove needs entry_id and expected_revision."""
        keys = {k for k,v in dict(subject_ref=subject_ref,text=text,entry_id=entry_id,
                                  expected_revision=expected_revision).items() if v is not None}
        required = {"add":{"subject_ref","text"}, "update":{"entry_id","expected_revision","text"},
                    "remove":{"entry_id","expected_revision"}}
        if keys != required[action] or (expected_revision is not None and expected_revision < 1):
            return {"status":"invalid_arguments"}
        human = next((m for m in reversed(runtime.state["messages"]) if m.type=="human"),None)
        # Tool output alone cannot supply evidence for a durable new fact.
        evidence = str(getattr(human, "content", ""))
        if text:
            normalized = re.sub(r"[^\w]", "", text.casefold())
            source = re.sub(r"[^\w]", "", evidence.casefold())
            if normalized not in source and not any(
                normalized[i:i+4] in source for i in range(len(normalized)-3)
            ):
                return {"status": "user_evidence_required"}
        message = getattr(human,"id",None)
        turn = runtime.config["configurable"].get("bear_turn_id") or message
        try:
            return notes.write((_session.get(),turn,message,runtime.tool_call_id),action,
                               subject_ref,text,entry_id,expected_revision)
        except ValueError as exc:
            return {"status":str(exc) if str(exc) in {"invalid_note","request_mismatch","missing_user_source","unsupported_database"} else "unavailable"}
        except (OSError, sqlite3.Error):
            return {"status":"storage_error"}

    return [search,read,update] if writes else [search,read]
