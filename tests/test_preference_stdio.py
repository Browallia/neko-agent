import asyncio
import json

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from backend import app
from backend.agent import decisions, delivery
from backend.core import storage
from backend.runtime import app_mcp


@pytest.mark.parametrize("summary,entry", [
    ("调整受邀评审分工", "受邀评审由作者修复，我们反馈和复审，不主动接手修改。"),
    ("补充旧逻辑清理范围", "开发和评审时核实调用方，在合并前迁移调用方并清理已退役的旧逻辑，不默认添加适配层。"),
])
@pytest.mark.parametrize("typed", [False, True], ids=["body-only", "exact"])
def test_native_exact_rule(memory_trust_home, summary, entry, typed):
    home = memory_trust_home
    with storage.database() as db:
        source, reply = [
            db.execute("INSERT INTO messages(content,reply,archived,system_record,created_at) "
                       "VALUES(?,'',0,0,CURRENT_TIMESTAMP)", (text,)).lastrowid
            for text in ("整理虚构样本", "选择：更新长期偏好")
        ]
    storage.mark_turn_tainted(source, "system:subtask_result")
    before = storage.read_behavior()
    args = {"action": "add", "content": entry}

    async def run(turn):
        path = home / "ctx.json"
        path.write_text(json.dumps({"turn": turn, "events_file": str(home / "events.jsonl")}))
        params = StdioServerParameters(**app_mcp.app_mcp_server(str(path)))
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            catalog = await session.list_tools()
            card = next(t for t in catalog.tools if t.name == "present_options")
            assert "preference_write" in card.inputSchema["properties"]
            found = await session.call_tool("search_tools", {"query": "manage_behavior"})
            assert "manage_behavior" in found.content[0].text

            async def invoke(candidate):
                result = await session.call_tool("invoke_app_tool", {
                    "name": "manage_behavior", "arguments": candidate,
                })
                assert not result.isError, result
                return result.structuredContent

            if turn["id"] == source:
                denied = await invoke(args)
                assert denied["blocked_by"] == "untrusted_source_guard"
                assert denied["preference_write"] == {"tool": "manage_behavior", **args}
                receipt = await session.call_tool("present_options", {
                    "body": entry, "preference_conflict": summary,
                    **({"preference_write": denied["preference_write"]} if typed else {}),
                })
                assert receipt.structuredContent["delivered"], receipt
            else:
                altered = await invoke({**args, "content": args["content"] + "附加条件"})
                assert altered["blocked_by"] == "untrusted_source_guard"
                assert storage.read_behavior() == before
                result = await invoke(args)
                if typed:
                    assert result["ok"] and result["verified"] and result["changed"]
                else:
                    assert result["blocked_by"] == "untrusted_source_guard"
                entries = (await invoke({"action": "list"}))["entries"]
                assert (entry in entries) is typed

    asyncio.run(run({"id": source}))
    assert storage.read_behavior() == before
    card, body = delivery.saved_card(source)
    assert body == entry
    assert card["questions"][0]["prompt"].endswith(entry if typed else summary)
    selection = app.DecisionReply(message_id=source, mode="option", answers=[{"option_id": "remember"}])
    with storage.database() as db:
        resolved, _ = app._commit_decision_reply(db, selection, reply, "synthetic")
    asyncio.run(run({"id": reply, "_preference_choice": decisions.preference_choice(resolved)}))
    assert storage.read_behavior() == (before + f"- {entry}\n" if typed else before)


@pytest.mark.parametrize("explicit", [False, True])
def test_current_request_two_rules(memory_trust_home, explicit):
    rules = ["受邀评审由作者修复", "合并前清理已退役的旧逻辑"]
    request = ("请记住" + rules[0] + "。请记住" + rules[1]) if explicit else "请解决两处已确认偏好未生效问题"
    with storage.database() as db:
        mid = db.execute("INSERT INTO messages(content,reply,archived,system_record,created_at) "
                         "VALUES(?,'',0,0,CURRENT_TIMESTAMP)", (request,)).lastrowid
    storage.mark_turn_tainted(mid, "system:subtask_result")

    def invoke(args):
        return app_mcp.execute_mcp_call("invoke_app_tool", {
            "name": "manage_behavior", "arguments": args,
        }, {"turn": {"id": mid}})

    for rule in rules:
        result = invoke({"action": "add", "content": rule})
        if explicit:
            assert result["ok"] and result["verified"]
        else:
            assert result["blocked_by"] == "untrusted_source_guard"
    entries = invoke({"action": "list"})["entries"]
    assert [rule in entries for rule in rules] == [explicit, explicit]
