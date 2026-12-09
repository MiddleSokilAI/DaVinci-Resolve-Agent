"""Opt-in MCP smoke on an already open disposable project, never production."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run(args: argparse.Namespace) -> dict[str, Any]:
    parameters = StdioServerParameters(
        command=args.server,
        args=["--managed-profile", args.profile],
    )
    async with (
        stdio_client(parameters) as (reader, writer),
        ClientSession(reader, writer) as client,
    ):
        await client.initialize()

        async def tool(name: str, values: dict[str, Any]) -> dict[str, Any]:
            response = await client.call_tool(name, values)
            if response.is_error or response.structured_content is None:
                raise RuntimeError(f"{name} refused: {response.content}")
            result = response.structured_content
            if not isinstance(result, dict):
                raise RuntimeError("Expected an MCP object result")
            return result

        # This endpoint never launches Resolve or reopens a project from history.
        connection = await tool("resolve_free_connection_status", {})
        project = connection.get("project", {})
        if (
            connection.get("connected") is not True
            or project.get("id") != args.project_id
            or project.get("name") != args.project_name
        ):
            raise RuntimeError("An exact disposable project is not freshly connected.")
        before = await tool("resolve_list_timelines", {"timeout_seconds": 120})
        plan = await tool(
            "resolve_preview_xml_timeline",
            {"xml_path": args.xml, "name": args.name, "media_roots": args.media_root},
        )
        intent = dict(
            xml_path=args.xml,
            name=args.name,
            media_roots=args.media_root,
            plan_hash=plan["plan_hash"],
            expected_project_id=args.project_id,
            idempotency_key=args.key,
            confirm_import=True,
            timeout_seconds=300,
        )
        first = await tool("resolve_import_xml_timeline", intent)
        second = await tool("resolve_import_xml_timeline", intent)
        if first != second:
            raise AssertionError("Same-key replay changed the recorded result.")
        timeline = first["timeline"]
        if not first["project_settings_unchanged"]:
            raise AssertionError("Project settings changed.")
        if (
            timeline["start_frame"] != plan["start_frame"]
            or timeline["end_frame"] != plan["start_frame"] + plan["frames"]
            or len(timeline["clips"]) != len(plan["clips"])
            or any(
                t["subtype"].lower() != "stereo"
                for t in timeline["tracks"]
                if t["kind"] == "audio"
            )
        ):
            raise AssertionError("Structural timeline readback differs from preview.")
        after = await tool("resolve_list_timelines", {"timeout_seconds": 120})
        # Provider lists are wrapped by the MCP endpoint as {timelines: [...]}.
        old = before["timelines"]
        new = after["timelines"]
        if sum(t["timeline_id"] == timeline["id"] for t in new) != 1:
            raise AssertionError("Imported timeline UUID is missing or duplicated.")
        created = not any(t["timeline_id"] == timeline["id"] for t in old)
        if len(new) != len(old) + int(created):
            raise AssertionError("Unexpected additional timelines appeared.")
        return dict(
            status="native_verified",
            project=project,
            imported=first,
            plan_hash=plan["plan_hash"],
            same_key_replay=True,
            no_project_switch=True,
            no_ui=True,
            no_render=True,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for option in (
        "server",
        "profile",
        "xml",
        "project-id",
        "project-name",
        "name",
        "key",
        "report",
    ):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--media-root", action="append", required=True)
    parser.add_argument("--confirm-disposable-project", action="store_true")
    args = parser.parse_args()
    if not args.confirm_disposable_project or not args.project_name.startswith(
        "MCP XML Smoke "
    ):
        parser.error(
            "Require an already open MCP XML Smoke project and explicit opt-in."
        )
    report = asyncio.run(run(args))
    with Path(args.report).open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps({"status": report["status"], "report": args.report}))


if __name__ == "__main__":
    main()
