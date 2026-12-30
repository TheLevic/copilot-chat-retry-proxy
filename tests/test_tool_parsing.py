"""Tests for Assist `<tool_call>` parsing: partial batches, bad arguments, tool-name matching."""
import json
import unittest

import tests.test_proxy as t

proxy = t.proxy

READ = '<tool_call>{"name": "read_file", "arguments": {"filePath": "%s"}}</tool_call>'
BAD = '<tool_call>{"name": "read_file", "arguments": {"filePath": "/x" "oops": }</tool_call>'
EDIT_TOOL = {"type": "function", "function": {
    "name": "edit_file", "description": "Edit a file",
    "parameters": {"type": "object", "properties": {"filePath": {"type": "string"}}},
}}


class PartialBatchTests(unittest.TestCase):
    def test_failed_block_is_recorded_not_dropped(self):
        tail = READ % "/a" + READ % "/b" + BAD + READ % "/c"
        calls = proxy.parse_tool_calls(tail, {"read_file"})
        self.assertEqual([json.loads(c["function"]["arguments"])["filePath"] for c in calls], ["/a", "/b", "/c"])
        self.assertEqual(len(calls.failures), 1)
        error, block = calls.failures[0]
        self.assertTrue(error.startswith("block 3 of 4: invalid JSON"), error)
        self.assertEqual(block, BAD)

    def test_parse_error_describes_the_failed_block(self):
        error = proxy.tool_call_parse_error(READ % "/a" + BAD, {"read_file"})
        self.assertTrue(error.startswith("block 2 of 2: invalid JSON"), error)
        single = proxy.tool_call_parse_error(BAD, {"read_file"})
        self.assertTrue(single.startswith("invalid JSON"), single)

    def test_truncated_trailing_block_counts_as_failure(self):
        calls = proxy.parse_tool_calls(READ % "/a" + '<tool_call>{"name": "read_file", "argu', {"read_file"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls.failures), 1)

    def test_complete_unclosed_trailing_block_still_parses(self):
        calls = proxy.parse_tool_calls(READ % "/a" + READ[: -len("</tool_call>")] % "/b", {"read_file"})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls.failures, [])

    def test_correction_asks_for_all_calls_and_shows_failed_block(self):
        body = json.dumps({"messages": [{"role": "user", "content": "prompt"}]}).encode()
        error, block = proxy.describe_tool_call_failures([("block 2 of 2: invalid JSON", BAD)])
        note = json.loads(proxy.add_tool_call_correction(body, error, block))["messages"][0]["content"]
        self.assertIn(BAD, note)
        self.assertIn("None of the tool calls in that response were run", note)
        self.assertIn("ALL", note)

    def test_extract_adds_notice_for_partial_batch(self):
        text, calls = proxy.extract_tool_calls("Reading. " + READ % "/a" + BAD + BAD, {"read_file"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(text, "Reading.\n\n" + proxy.partial_tool_call_notice(2))
        self.assertIn("2 tool calls", text)

    def test_stream_partial_batch_is_re_asked(self):
        first = "Reading. " + READ % "/a" + BAD
        second = READ % "/a" + READ % "/b"
        content, calls, finish = t.call_proxy([first, second])
        self.assertEqual(len(t.FakeUpstream.requests), 2)
        retry_prompt = t.FakeUpstream.requests[1]["messages"][0]["content"]
        self.assertIn("<tool_call_error>", retry_prompt)
        self.assertIn("block 2 of 2", retry_prompt)
        self.assertEqual([json.loads(c["arguments"])["filePath"] for c in calls], ["/a", "/b"])
        self.assertEqual(content.strip(), "Reading.")
        self.assertEqual(finish, "tool_calls")

    def test_stream_partial_batch_out_of_retries_runs_good_calls_with_notice(self):
        reply = "Reading. " + READ % "/a" + BAD + READ % "/c"
        content, calls, finish = t.call_proxy([reply, reply])
        self.assertEqual(len(t.FakeUpstream.requests), 2)
        self.assertEqual([json.loads(c["arguments"])["filePath"] for c in calls], ["/a", "/c"])
        self.assertIn(proxy.partial_tool_call_notice(1), content)
        self.assertNotIn("<tool_call>", content)
        self.assertEqual(finish, "tool_calls")

    def test_unary_partial_batch_gets_notice(self):
        content, calls, finish = t.call_proxy(READ % "/a" + BAD, stream=False)
        self.assertEqual(len(calls), 1)
        self.assertEqual(content, proxy.partial_tool_call_notice(1))
        self.assertEqual(finish, "tool_calls")


class ArgumentTests(unittest.TestCase):
    def test_unrepairable_string_arguments_fail_the_block(self):
        tail = '<tool_call>{"name": "read_file", "arguments": "filePath = /a"}</tool_call>'
        calls = proxy.parse_tool_calls(tail, {"read_file"})
        self.assertEqual(len(calls), 0)
        self.assertIn('"arguments" is not valid JSON', calls.failures[0][0])

    def test_string_arguments_that_repair_still_work(self):
        tail = '<tool_call>{"name": "read_file", "arguments": "{\\"filePath\\": \\"/a\\"}"}</tool_call>'
        calls = proxy.parse_tool_calls(tail, {"read_file"})
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"filePath": "/a"})

    def test_non_object_arguments_fail_the_block(self):
        calls = proxy.parse_tool_calls('<tool_call>{"name": "read_file", "arguments": [1]}</tool_call>', {"read_file"})
        self.assertEqual(len(calls), 0)
        self.assertEqual(len(calls.failures), 1)

    def test_stream_bad_string_arguments_are_re_asked(self):
        bad = '<tool_call>{"name": "read_file", "arguments": "filePath = /a"}</tool_call>'
        content, calls, finish = t.call_proxy([bad, READ % "/a"])
        self.assertEqual(len(t.FakeUpstream.requests), 2)
        self.assertEqual(json.loads(calls[0]["arguments"]), {"filePath": "/a"})


class ToolNameTests(unittest.TestCase):
    TOOLS = {"read_file", "edit_file", "run_in_terminal", "grep_search", "get_terminal_output"}

    def resolve(self, name, tools=None):
        return proxy.resolve_tool_name(name, tools or self.TOOLS)

    def test_exact_and_normalised_names_resolve(self):
        self.assertEqual(self.resolve("read_file"), "read_file")
        self.assertEqual(self.resolve("Read-File"), "read_file")
        self.assertEqual(self.resolve("readFile"), "read_file")
        self.assertEqual(self.resolve("run in terminal"), "run_in_terminal")

    def test_vendor_prefix_resolves_both_ways_for_read_tools(self):
        self.assertEqual(self.resolve("read_file", {"copilot_read_file", "edit_file"}), "copilot_read_file")
        self.assertEqual(self.resolve("copilot_read_file"), "read_file")

    def test_unambiguous_read_only_fuzzy_match_resolves(self):
        self.assertEqual(self.resolve("grep"), "grep_search")

    def test_ambiguous_names_stay_unresolved(self):
        self.assertEqual(self.resolve("file"), "file")
        self.assertEqual(self.resolve("terminal"), "terminal")

    def test_loose_match_never_picks_write_or_terminal_tools(self):
        self.assertEqual(self.resolve("edit"), "edit")
        self.assertEqual(self.resolve("terminal_run", {"read_file", "run_in_terminal"}), "terminal_run")
        self.assertEqual(self.resolve("replace_string", {"copilot_replace_string_in_file"}), "replace_string")
        self.assertEqual(self.resolve("task", {"read_file", "create_and_run_task"}), "task")

    def test_unknown_tool_fails_the_block_with_tool_list(self):
        calls = proxy.parse_tool_calls(
            '<tool_call>{"name": "edit", "arguments": {"filePath": "/a"}}</tool_call>', {"read_file", "edit_file"})
        self.assertEqual(len(calls), 0)
        error = calls.failures[0][0]
        self.assertIn('"edit" is not one of the available tools', error)
        self.assertIn("edit_file, read_file", error)

    def test_stream_unknown_tool_is_re_asked_not_forwarded(self):
        bad = '<tool_call>{"name": "edit", "arguments": {"filePath": "/a"}}</tool_call>'
        good = '<tool_call>{"name": "edit_file", "arguments": {"filePath": "/a"}}</tool_call>'
        content, calls, finish = t.call_proxy([bad, good], tools=(t.READ_TOOL, EDIT_TOOL))
        self.assertEqual(len(t.FakeUpstream.requests), 2)
        self.assertIn("is not one of the available tools", t.FakeUpstream.requests[1]["messages"][0]["content"])
        self.assertEqual([c["name"] for c in calls], ["edit_file"])

    def test_stream_unknown_tool_out_of_retries_is_not_forwarded(self):
        bad = '<tool_call>{"name": "edit", "arguments": {"filePath": "/a"}}</tool_call>'
        content, calls, finish = t.call_proxy([bad, bad], tools=(t.READ_TOOL, EDIT_TOOL))
        self.assertEqual(calls, [])
        self.assertIn(proxy.UNPARSED_TOOL_CALL_NOTICE, content)
        self.assertEqual(finish, "stop")


if __name__ == "__main__":
    unittest.main()
