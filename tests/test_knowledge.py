"""Unit and actual stdio-protocol acceptance for read-only knowledge."""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

from shipready.knowledge import search_requirements

ROOT = Path(__file__).resolve().parents[1]


class RetrievalTest(unittest.TestCase):
    def test_bilingual_ranking_and_round_trip_citations(self) -> None:
        for fixture in ("good", "faulty"):
            for query, requirement in (
                ("Dashboard initial view", "REQ-100"),
                ("save persistence after refreshing", "REQ-101"),
                ("搜索空状态", "REQ-102"),
                ("csv export", "REQ-103"),
                ("order quantity unit price", "REQ-104"),
                ("mobile viewport horizontal scrolling", "REQ-105"),
                ("重复提交", "REQ-106"),
            ):
                with self.subTest(fixture=fixture, query=query):
                    hits = search_requirements(fixture, query)
                    first = hits[0]
                    self.assertEqual(requirement, first["requirement_id"])
                    self.assertEqual(f"knowledge_data/{fixture}.md", first["source"])
                    lines = (ROOT / "shipready" / first["source"]).read_text(encoding="utf-8").splitlines()
                    self.assertEqual(first["text"], "\n".join(lines[first["start_line"] - 1:first["end_line"]]))
                    self.assertEqual(hits, search_requirements(fixture, query))

    def test_no_hit_direct_id_and_limit(self) -> None:
        self.assertEqual([], search_requirements("good", "zqwxjkd"))
        self.assertEqual([], search_requirements("good", "REQ-999"))
        self.assertEqual(["REQ-103"], [hit["requirement_id"] for hit in search_requirements("good", "Req-103")])
        self.assertEqual(1, len(search_requirements("good", "order records", limit=1)))

    def test_scope_and_bounds(self) -> None:
        for fixture, query, limit in (
            ("../good", "search", 4),
            ("https://example.test", "search", 4),
            ("good", "   ", 4),
            ("good", "u" * 257, 4),
            ("good", "\x00", 4),
            ("good", "search", 0),
            ("good", "search", 9),
            ("good", "search", True),
        ):
            with self.subTest(fixture=fixture, query=query, limit=limit):
                with self.assertRaises(ValueError):
                    search_requirements(fixture, query, limit)


class StdioTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_mcp_client(self) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        parameters = StdioServerParameters(command=sys.executable, args=["-m", "shipready.mcp_server"], cwd=ROOT)
        async with asyncio.timeout(12), stdio_client(parameters) as (rx, tx), ClientSession(rx, tx) as session:
            await session.initialize()
            listing = await session.list_tools()
            self.assertEqual(["search_requirements"], [tool.name for tool in listing.tools])
            result = await session.call_tool("search_requirements", {"fixture": "faulty", "query": "csv export", "limit": 1})
            self.assertFalse(result.isError, result)
            content = json.loads(result.content[0].text)
            self.assertEqual("REQ-103", content["requirement_id"])
            self.assertEqual("knowledge_data/faulty.md", content["source"])
            invalid = await session.call_tool("search_requirements", {"fixture": "../good", "query": "csv", "limit": 1})
            self.assertTrue(invalid.isError)
