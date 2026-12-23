"""Spec-scenario tests for the agent-config linter (issue #774).

The workflow linter (``nebuko.engine.lint``) covers graph-level defects; these
scenarios pin the sibling ``ConfigLinter`` contract (rules C1–C8) for the layered
agent-config: every fixture is a complete providers → llms → agents mapping so
the other rules stay quiet unless they are the subject of the scenario.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import yaml

from nebuko.engine.config_lint import ConfigLinter, KNOWN_TOOLS, RULE_SEVERITY
from nebuko.engine.lint import LintIssue

FIXTURES = Path(__file__).parent / "config_lint_fixtures"
REPO_ROOT = Path(__file__).resolve().parents[2]

# Rules and severities fixed by the approved plan (issue #774) plus C8 from
# issue #476: C6 and C8 are the warnings that ``strict`` promotes; every other
# rule is an error.
RULE_SEVERITY_EXPECTED = {
    "C1-schema": "error",
    "C2-dangling-ref": "error",
    "C3-unknown-tool": "error",
    "C4-prompt-file": "error",
    "C5-skill-file": "error",
    "C6-unreferenced-entry": "warning",
    "C7-mcp-servers": "error",
    "C8-missing-role": "warning",
    "C9-unknown-backend": "error",
    "C10-backend-tool": "error",
    "C11-skills-discover": "error",
    "C12-claude-credentials": "error",
    "C13-run-limits": "error",
}

FILE_RULES = ("C4-prompt-file", "C5-skill-file")

KNOWN_TOOLS_EXPECTED = frozenset(
    {
        "terminal",
        "terminal_batch",
        "file_editor",
        "task_tracker",
        "read",
        "edit",
        "write",
        "think",
        "finish",
        "finalize",
        "report_scaffold_branch",
        "complexity_review",
        "fetch_comment_bodies",
        "handoff",
        "write_epic_doc",
        "reply_review_comment",
        "list_pending_review_comments",
    }
)


def _lint(fixture: str, *, strict: bool = False) -> list[LintIssue]:
    return ConfigLinter(strict=strict).lint(FIXTURES / fixture)


def _by_rule(issues: list[LintIssue], rule: str) -> list[LintIssue]:
    return [issue for issue in issues if issue.rule == rule]


class TestLintIssueContract:
    def test_field_order_matches_the_frozen_contract(self):
        assert [f.name for f in dataclasses.fields(LintIssue)] == [
            "rule",
            "severity",
            "message",
            "step",
            "location",
            "hint",
        ]

    def test_config_issues_leave_step_empty(self):
        issue = _lint("c3_unknown_tool.yaml")[0]
        assert issue.step == ""
        assert issue.location == "agents.a.tools"


class TestConfigLinterContract:
    def test_rule_severities_match_the_plan(self):
        assert RULE_SEVERITY == RULE_SEVERITY_EXPECTED

    def test_known_tools_match_the_runtime_whitelist(self):
        assert KNOWN_TOOLS == KNOWN_TOOLS_EXPECTED

    def test_exposes_the_plan_rule_methods(self):
        for name in (
            "_check_refs",
            "_check_schema",
            "_check_tools",
            "_check_backends",
            "_check_roles",
            "_check_mcp_servers",
            "_check_prompt_files",
            "_check_skill_files",
            "_check_unreferenced",
        ):
            assert callable(getattr(ConfigLinter, name))

    def test_defaults_to_non_strict_without_a_root(self):
        linter = ConfigLinter()
        assert linter._strict is False
        assert linter._root is None


class TestRuleScenarios:
    def test_c1_collects_every_schema_error_not_just_the_first(self):
        # ``c1_schema.yaml`` declares no ``role``, so C8 is reported alongside —
        # the scenario is about C1 collecting every schema error, not the first.
        issues = _by_rule(_lint("c1_schema.yaml"), "C1-schema")
        locations = {issue.location for issue in issues}
        assert {"agents.a.temperature", "agents.a.prompt_file"} <= locations

    def test_c2_reports_every_dangling_ref(self):
        refs = _by_rule(_lint("c2_dangling_ref.yaml"), "C2-dangling-ref")
        assert {issue.location for issue in refs} == {
            "agents.a.model",
            "agents.b.model",
        }
        assert all(issue.severity == "error" for issue in refs)

    def test_c3_flags_an_unknown_tool(self):
        issues = _by_rule(_lint("c3_unknown_tool.yaml"), "C3-unknown-tool")
        assert len(issues) == 1
        assert issues[0].location == "agents.a.tools"
        assert "warp_drive" in issues[0].message

    def test_c4_flags_a_missing_prompt_file(self):
        issues = _by_rule(_lint("c4_missing_prompt.yaml"), "C4-prompt-file")
        assert [issue.location for issue in issues] == ["agents.a.prompt_file"]

    def test_c4_accepts_a_url_prompt_file(self):
        assert _by_rule(_lint("url_prompt.yaml"), "C4-prompt-file") == []

    def test_c5_flags_a_missing_skill_file(self):
        issues = _by_rule(_lint("c5_missing_skill.yaml"), "C5-skill-file")
        assert [issue.location for issue in issues] == ["agents.a.skills"]

    def test_c5_validates_names_inside_mode_entries(self):
        """Issue #955: `- discover: [...]` entries are walked, not skipped."""
        issues = _by_rule(_lint("c5_missing_skill_entry.yaml"), "C5-skill-file")

        assert [issue.location for issue in issues] == ["agents.a.skills"]
        assert "ghost-skill" in issues[0].message

    def test_c5_accepts_a_resolvable_name_in_a_mode_entry(self):
        assert _by_rule(_lint("clean_mode_skills.yaml"), "C5-skill-file") == []

    def test_c8_warns_on_a_missing_or_blank_role(self):
        issues = _by_rule(_lint("c8_missing_role.yaml"), "C8-missing-role")
        assert [issue.location for issue in issues] == [
            "agents.a.role",
            "agents.b.role",
        ]
        assert all(issue.severity == "warning" for issue in issues)

    def test_c6_warns_on_dead_llm_and_provider_entries(self):
        issues = _by_rule(_lint("c6_unreferenced.yaml"), "C6-unreferenced-entry")
        assert {issue.location for issue in issues} == {
            "llms.l_unused",
            "providers.p_unused",
        }
        assert all(issue.severity == "warning" for issue in issues)

    def test_c7_flags_every_malformed_mcp_server(self):
        issues = _by_rule(_lint("c7_mcp_servers.yaml"), "C7-mcp-servers")
        locations = {issue.location for issue in issues}
        assert locations == {
            "agents.a.mcp_servers[0].name",
            "agents.a.mcp_servers[0].command",
            "agents.a.mcp_servers[0].args",
            "agents.a.mcp_servers[0].env.BRAVE_API_KEY",
            "agents.a.mcp_servers[0].env.2BAD",
            "agents.a.mcp_servers[2].name",
            "agents.a.mcp_servers[2].transport",
        }
        assert all(issue.severity == "error" for issue in issues)
        assert _by_rule(_lint("clean.yaml"), "C7-mcp-servers") == []

    def test_c7_flags_root_catalog_and_ref_entries(self):
        issues = _by_rule(_lint("c7_mcp_catalog.yaml"), "C7-mcp-servers")
        locations = {issue.location for issue in issues}
        assert locations == {
            "mcp_servers.brave-search.name",
            "mcp_servers.brave-search.command",
            "mcp_servers.brave-search.args",
            "mcp_servers.brave-search.env.BRAVE_API_KEY",
            "mcp_servers.malformed",
        }
        assert all(issue.severity == "error" for issue in issues)

    def test_c2_reports_a_dangling_mcp_catalog_ref(self):
        issues = _by_rule(_lint("c7_mcp_catalog.yaml"), "C2-dangling-ref")
        assert [issue.location for issue in issues] == ["agents.a.mcp_servers[2]"]

    def test_c12_rejects_a_subscription_token_on_an_openhands_agent(self):
        """ADR 0017 rule 1: the token may only run through Claude Code."""
        issues = _by_rule(_lint("c12_token_on_openhands.yaml"), "C12-claude-credentials")

        assert [issue.location for issue in issues] == ["agents.a.model"]
        assert issues[0].severity == "error"
        assert "CLAUDE_CODE_OAUTH_TOKEN" in issues[0].message

    def test_c12_rejects_a_claude_code_model_on_an_openhands_agent(self):
        issues = _by_rule(
            _lint("c12_claude_model_on_openhands.yaml"), "C12-claude-credentials"
        )

        assert [issue.location for issue in issues] == ["agents.a.model"]
        assert "claude-code/sonnet" in issues[0].message

    def test_c12_rejects_a_claude_code_tier_swap_on_an_openhands_agent(self):
        issues = _by_rule(
            _lint("c12_tier_swap_on_openhands.yaml"), "C12-claude-credentials"
        )

        assert [issue.location for issue in issues] == [
            "agents.a.complexity_overrides.high.model"
        ]

    def test_c12_rejects_a_claude_code_backend_with_a_metered_provider(self):
        issues = _by_rule(
            _lint("c12_claude_backend_metered_model.yaml"), "C12-claude-credentials"
        )

        assert [issue.location for issue in issues] == ["agents.a.backend"]
        assert "ANTHROPIC_API_KEY" in issues[0].message
        # The message must not claim the token env is the only legal credential:
        # a metered key is accepted as long as the model path is claude-code/*.
        assert "claude-code/*" in issues[0].hint

    def test_c12_accepts_a_claude_code_backend_with_claude_credentials(self):
        assert _lint("clean_claude_code.yaml") == []

    def test_c12_accepts_a_metered_key_on_the_claude_code_backend(self):
        """ADR 0017 Lane K runs the binary with ANTHROPIC_API_KEY too."""
        assert _lint("clean_claude_code_api_key.yaml") == []

    def test_c6_warns_on_an_unreferenced_mcp_catalog_entry(self):
        issues = _by_rule(_lint("c6_mcp_unreferenced.yaml"), "C6-unreferenced-entry")
        assert {issue.location for issue in issues} == {"mcp_servers.dead-server"}
        assert all(issue.severity == "warning" for issue in issues)

    def test_a_clean_config_reports_no_issues(self):
        assert _lint("clean.yaml") == []

    def test_a_clean_catalog_config_reports_no_issues(self):
        assert _lint("clean_mcp_catalog.yaml") == []

    def test_multi_error_covers_every_rule(self):
        rules = {issue.rule for issue in _lint("multi_error.yaml")}
        # C13 reads the repo manifest, not an agent config, so no agent fixture hits it.
        assert set(RULE_SEVERITY_EXPECTED) - {"C13-run-limits"} <= rules

    def test_lint_all_concatenates_per_file_issues(self):
        issues = ConfigLinter().lint_all(
            [FIXTURES / "clean.yaml", FIXTURES / "c3_unknown_tool.yaml"]
        )
        assert any(issue.rule == "C3-unknown-tool" for issue in issues)

    def test_strict_promotes_warnings_to_errors(self):
        issues = _lint("c6_unreferenced.yaml", strict=True)
        assert all(issue.severity == "error" for issue in issues)

    def test_every_reported_severity_matches_the_plan(self):
        for fixture in (
            "c1_schema.yaml",
            "c2_dangling_ref.yaml",
            "c3_unknown_tool.yaml",
            "c4_missing_prompt.yaml",
            "c5_missing_skill.yaml",
            "c6_unreferenced.yaml",
            "multi_error.yaml",
        ):
            for issue in _lint(fixture):
                assert issue.severity == RULE_SEVERITY_EXPECTED[issue.rule]


class TestShippedConfigs:
    """The configs Nebuko ships must resolve through the layered file lookup."""

    def test_shipped_configs_have_no_prompt_or_skill_issues(self):
        shipped = sorted((REPO_ROOT / "defaults" / "agents").glob("agent-config*.yaml"))
        assert shipped
        for path in shipped:
            issues = ConfigLinter().lint(path)
            assert [issue for issue in issues if issue.rule in FILE_RULES] == []

    def test_tracked_claude_profile_is_backend_clean(self):
        """The tracked Claude Code profile must satisfy C9-C12 (issue #1368).

        It was silently inert before the ``backend`` field existed: every role
        ran OpenHands with the key dropped. The linter now fails loud, so the
        profile has to stay servable by the backend it declares.
        """
        path = REPO_ROOT / ".nebuko" / "agents" / "agent-config-anthropic.yaml"
        issues = ConfigLinter().lint(path)
        backend_rules = {
            "C9-unknown-backend",
            "C10-backend-tool",
            "C11-skills-discover",
            "C12-claude-credentials",
        }
        assert [issue for issue in issues if issue.rule in backend_rules] == []


class TestStepToolBackendScan:
    """C10 on workflow steps: a step's ``tools`` must be servable by its agent's backend (issue #1630)."""

    def _workflow(self, tmp_path: Path, tools: list[str]) -> Path:
        path = tmp_path / "wf.yaml"
        path.write_text(
            yaml.safe_dump({
                "name": "wf",
                "description": "Step-tool backend scan",
                "steps": [{"name": "impl", "agent": "a", "tools": tools, "next": None}],
            })
        )
        return path

    def test_unservable_step_tool_is_flagged_at_the_step(self, tmp_path: Path):
        issues = ConfigLinter().lint_all(
            [FIXTURES / "clean_claude_code.yaml", self._workflow(tmp_path, ["file_editor"])]
        )
        assert [
            (issue.rule, issue.location)
            for issue in issues
            if issue.rule == "C10-backend-tool"
        ] == [("C10-backend-tool", "workflows.wf.steps.impl.tools")]

    def test_servable_step_tool_is_clean(self, tmp_path: Path):
        issues = ConfigLinter().lint_all(
            [FIXTURES / "clean_claude_code.yaml", self._workflow(tmp_path, ["terminal_batch"])]
        )
        assert not [issue for issue in issues if issue.rule == "C10-backend-tool"]
