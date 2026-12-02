"""Tests for the composite GitHub Action: action.yml, action/review-pr.sh and the skill's tools.

The static tests read action.yml as text (no PyYAML). The script tests run review-pr.sh as a
subprocess against throwaway git repos and fake `uvx`, `podman` and `review.py` executables, so
nothing here needs a network, a container runtime, a token or a real checkout of the plugin.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import (
    HAVE_UV,
    REPO_ROOT,
    PanelTestCase,
    commit,
    git,
    hermetic_env,
    make_repo,
    run,
    write,
)
from tests.test_github_review import review

ACTION_YML = REPO_ROOT / "action.yml"
SCRIPT = REPO_ROOT / "action/review-pr.sh"
SKILL = REPO_ROOT / "skills/github-code-review/SKILL.md"
README = REPO_ROOT / "README.md"
REVIEW_PY_REL = "skills/gitlab-code-review/scripts/review.py"

# The agentic-ci release the defaults pin: action.yml's agentic_ci_version, the image constants in
# review-pr.sh and the README row. Renovate bumps all of them together, and the E2E workflow runs
# the action on that release before the bump can merge.
VERIFIED_AGENTIC_CI_VERSION = "0.5.16"

FORBIDDEN_TOOLS = re.compile(r"\b(Bash|WebFetch|WebSearch)\b")
# A bare `claude` word: not the `claude-code` tool name, `claude-runner` image or a comment.
CLAUDE_COMMAND = re.compile(r"(?<![\w/:.-])claude(?![\w-])")


def action_steps() -> list[str]:
    """The text of each step in action.yml, from its first key to the next step."""
    text = ACTION_YML.read_text(encoding="utf-8")
    steps = text.split("\n  steps:\n", 1)[1]
    return re.split(r"(?m)^    - (?=\S)", steps)[1:]


def find_step(name: str) -> str:
    for block in action_steps():
        if re.search(rf"(?m)^\s*name:\s*{re.escape(name)}\s*$", block):
            return block
    raise AssertionError(f"no step named {name!r} in action.yml")


def run_text(block: str) -> str | None:
    """The command of a step's run: key, whether inline or a block scalar."""
    lines = block.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(\s*)run:\s*(.*)$", line)
        if not m:
            continue
        if m.group(2) not in ("|", "|-", ">", ">-"):
            return m.group(2)
        indent = len(m.group(1))
        body = []
        for follow in lines[i + 1 :]:
            if follow.strip() and len(follow) - len(follow.lstrip()) <= indent:
                break
            body.append(follow)
        return "\n".join(body)
    return None


def working_directory(block: str) -> str:
    m = re.search(r"(?m)^\s*working-directory:\s*(\S+)\s*$", block)
    assert m, f"no working-directory in {block!r}"
    return m.group(1)


def script_function(name: str) -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    m = re.search(rf"(?ms)^{name}\(\) \{{\n.*?^\}}$", text)
    assert m, f"function {name} not found in review-pr.sh"
    return m.group(0)


def skill_frontmatter_value(key: str) -> str:
    text = SKILL.read_text(encoding="utf-8")
    m = re.search(rf"(?m)^{re.escape(key)}:\s*(.+)$", text)
    assert m, f"{key} not found in the skill's frontmatter"
    return m.group(1).strip()


def script_constant(name: str) -> str:
    """A review-pr.sh constant as written: a double-quoted value keeps its quotes."""
    m = re.search(rf'(?m)^{name}=("[^"]*"|\S+)$', SCRIPT.read_text(encoding="utf-8"))
    assert m, f"constant {name} not found in review-pr.sh"
    return m.group(1)


def run_script_function(name: str, *args: str) -> subprocess.CompletedProcess:
    """Run one function of review-pr.sh with the script's constants, but not its main."""
    constants = "\n".join(
        line
        for line in SCRIPT.read_text(encoding="utf-8").splitlines()
        if re.match(r"^[A-Z_]+=", line)
    )
    source = "\n".join([constants, script_function("error"), script_function(name)])
    return subprocess.run(
        ["bash", "-c", f'{source}\n{name} "$@"', "bash", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def without_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def input_default(name: str) -> str:
    text = ACTION_YML.read_text(encoding="utf-8")
    m = re.search(rf"(?ms)^  {name}:\n.*?^    default:\s*'([^']*)'", text)
    assert m, f"no default for input {name}"
    return m.group(1)


def step_names() -> list[str]:
    return [re.search(r"(?m)^name:\s*(.+)$", block).group(1).strip() for block in action_steps()]


def step_env_value(step: str, var: str) -> str:
    """The value of one env: entry of a step, as written in action.yml."""
    m = re.search(rf"(?m)^\s*{var}:\s*(.+?)\s*$", find_step(step))
    assert m, f"no {var} in step {step!r}"
    return m.group(1)


def with_block(block: str) -> str:
    """The lines under a step's with: key."""
    lines = block.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^(\s*)with:\s*$", line)
        if not m:
            continue
        indent = len(m.group(1))
        body = []
        for follow in lines[i + 1 :]:
            if follow.strip() and len(follow) - len(follow.lstrip()) <= indent:
                break
            body.append(follow)
        return "\n".join(body)
    raise AssertionError(f"no with: in {block!r}")


def evaluate_expression(
    expression: str,
    inputs: dict[str, str],
    app_token: dict[str, str],
    github_token: str = "ghs_workflow",
) -> str:
    """Evaluate one ${{ }} expression of action.yml the way the runner does.

    Covers only what the post step's env uses: inputs, the app-token step's outputs,
    github.token, string literals, == and !=, && and || (which return an operand, like
    Python's and and or) and format(). An unset input or output is the empty string.
    """
    m = re.fullmatch(r"\$\{\{ (.+) \}\}", expression)
    assert m, f"not a single expression: {expression!r}"
    source = re.sub(
        r"steps\.app-token\.outputs\.([a-z-]+)", lambda o: f"app_token({o.group(1)!r})", m.group(1)
    )
    source = re.sub(r"inputs\.([a-z_]+)", lambda i: f"inputs({i.group(1)!r})", source)
    source = source.replace("github.token", "workflow_token")
    source = source.replace("&&", " and ").replace("||", " or ")
    assert "." not in re.sub(r"'[^']*'", "", source), f"unsupported expression: {expression!r}"
    namespace = {
        "__builtins__": {},
        "inputs": lambda name: inputs.get(name, ""),
        "app_token": lambda name: app_token.get(name, ""),
        "workflow_token": github_token,
        "format": lambda template, *args: template.format(*args),
    }
    # The source is action.yml's own text, limited to the forms above.
    return eval(source, namespace)


class ImagePinTests(unittest.TestCase):
    """The default images are a pinned agentic-ci release that Renovate can bump."""

    AGENTIC_CI_IMAGE = re.compile(r"quay\.io/aipcc/agentic-ci/[\w-]+:[\w.-]+")

    def test_no_default_floats_on_latest(self):
        for path in (ACTION_YML, SCRIPT):
            with self.subTest(path.name):
                tags = self.AGENTIC_CI_IMAGE.findall(path.read_text(encoding="utf-8"))
                self.assertFalse([t for t in tags if t.endswith(":latest")], tags)

    def renovate_matches(self, path: Path) -> dict[str, set[str]]:
        config = json.loads((REPO_ROOT / "renovate.json").read_text(encoding="utf-8"))
        found: dict[str, set[str]] = {}
        rel = path.relative_to(REPO_ROOT).as_posix()
        for manager in config["customManagers"]:
            if rel not in manager["managerFilePatterns"]:
                continue
            for pattern in manager["matchStrings"]:
                # Renovate writes named groups the JavaScript way.
                regex = re.compile(pattern.replace("(?<", "(?P<"))
                for m in regex.finditer(path.read_text(encoding="utf-8")):
                    name = m.groupdict().get("depName") or manager["depNameTemplate"]
                    found.setdefault(name, set()).add(m["currentValue"])
        return found

    def test_renovate_finds_every_default_image_at_the_verified_release(self):
        images = {
            f"quay.io/aipcc/agentic-ci/{harness}-{family}": {VERIFIED_AGENTIC_CI_VERSION}
            for harness in ("claude", "codex")
            for family in ("runner", "sandbox")
        }
        self.assertEqual(self.renovate_matches(SCRIPT), images)

    def test_renovate_finds_the_agentic_ci_version_everywhere_it_is_written(self):
        # The README row and this file's constant move with the default, so the bump's own
        # E2E run is what decides whether it merges.
        for path in (ACTION_YML, REPO_ROOT / "README.md", Path(__file__)):
            with self.subTest(path.name):
                self.assertEqual(
                    self.renovate_matches(path),
                    {"quay.io/aipcc/agentic-ci/openshell": {VERIFIED_AGENTIC_CI_VERSION}},
                )

    def test_the_readme_writes_the_version_only_where_renovate_finds_it(self):
        text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        row = f"| `agentic_ci_version` | `{VERIFIED_AGENTIC_CI_VERSION}` |"
        minimum = f"agentic-ci {VERIFIED_AGENTIC_CI_VERSION} or later"
        rest = text.replace(row, "").replace(minimum, "")
        self.assertNotIn(VERIFIED_AGENTIC_CI_VERSION, rest)

    def test_renovate_groups_the_agentic_ci_images(self):
        config = json.loads((REPO_ROOT / "renovate.json").read_text(encoding="utf-8"))
        names = [n for rule in config["packageRules"] for n in rule.get("matchPackageNames", [])]
        self.assertTrue(any(n.startswith("/^quay\\.io/aipcc/agentic-ci/") for n in names), names)


class ActionStaticTests(PanelTestCase):
    def test_composite_action(self):
        text = ACTION_YML.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^runs:\n  using: composite$")

    def test_every_run_step_names_a_shell(self):
        runs = 0
        for block in action_steps():
            if run_text(block) is not None:
                runs += 1
                self.assertRegex(block, r"(?m)^\s*shell:\s*\S+", block)
        self.assertGreater(runs, 0)

    def test_no_expression_inside_a_run_block(self):
        for block in action_steps():
            command = run_text(block)
            if command is not None:
                self.assertNotIn("${{", command, block)

    def test_every_uses_is_pinned_to_a_full_sha(self):
        uses = re.findall(r"(?m)^\s*uses:\s*(\S+)", ACTION_YML.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(uses), 2)
        for ref in uses:
            self.assertRegex(ref, r"@[0-9a-f]{40}$")

    def test_checkout_keeps_no_credentials_and_uses_its_own_directory(self):
        block = find_step("Check out the pull request head")
        self.assertRegex(block, r"(?m)^\s*persist-credentials:\s*false\s*$")
        self.assertRegex(block, r"(?m)^\s*fetch-depth:\s*0\s*$")
        self.assertRegex(block, r"(?m)^\s*path:\s*\.ai-review-head\s*$")
        self.assertRegex(
            block, r"(?m)^\s*ref:\s*\$\{\{ github\.event\.pull_request\.head\.sha \}\}"
        )

    def test_review_step_blanks_the_tokens(self):
        block = find_step("Review the pull request")
        for var in (
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
            "ACTIONS_ID_TOKEN_REQUEST_URL",
        ):
            self.assertRegex(block, rf"""(?m)^\s*{var}:\s*(''|"")\s*$""")
        self.assertNotIn("github.token", block)

    def test_only_the_standdown_threads_and_post_steps_hold_the_token(self):
        holders = [
            re.search(r"(?m)^name:\s*(.+)$", block).group(1).strip()
            for block in action_steps()
            if "github.token" in block
        ]
        self.assertEqual(
            holders,
            [
                "Check for a review that should win",
                "Collect prior review threads",
                "Post the review",
            ],
        )
        self.assertIn('review-pr.sh" standdown', run_text(find_step(holders[0])))
        self.assertIn('review-pr.sh" threads', run_text(find_step(holders[1])))
        self.assertIn('review-pr.sh" post', run_text(find_step(holders[2])))
        # The standdown and threads steps only read, so they keep the workflow token even with
        # an App, and run in RUNNER_TEMP, away from the PR's files.
        for step in holders[:2]:
            with self.subTest(step):
                self.assertEqual(step_env_value(step, "GITHUB_TOKEN"), "${{ github.token }}")
                self.assertRegex(
                    find_step(step), r"(?m)^\s*working-directory: \$\{\{ runner\.temp \}\}\s*$"
                )

    def test_the_post_token_is_the_callers_then_the_apps_then_the_workflows(self):
        self.assertEqual(
            step_env_value("Post the review", "GITHUB_TOKEN"),
            "${{ inputs.github_token || steps.app-token.outputs.token || github.token }}",
        )

    def test_the_bot_login_derives_from_the_app_slug_or_the_bot_login_input(self):
        self.assertEqual(
            step_env_value("Post the review", "AI_REVIEW_BOT_LOGIN"),
            "${{ inputs.github_token != '' && inputs.bot_login || inputs.github_token == '' && "
            "steps.app-token.outputs.app-slug && "
            "format('{0}[bot]', steps.app-token.outputs.app-slug) || '' }}",
        )

    def test_the_post_identity_for_each_token_source(self):
        # Past the skip and stand-down gates, the mint runs when this part of its if: holds.
        mint_if = re.search(
            r"(?m)^\s*if: steps\.check\.outputs\.skip != 'true' && "
            r"steps\.standdown\.outputs\.stand_down != 'true' && (.+?)\s*$",
            find_step("Mint the posting token"),
        ).group(1)
        mint = f"${{{{ {mint_if} }}}}"
        token = step_env_value("Post the review", "GITHUB_TOKEN")
        login = step_env_value("Post the review", "AI_REVIEW_BOT_LOGIN")
        caller_flag = step_env_value("Post the review", "AI_REVIEW_CALLER_TOKEN")
        minted = {"token": "ghs_app", "app-slug": "my-app"}
        caller = {"github_token": "github_pat_caller", "bot_login": "review-bot"}
        pat_only = {"github_token": "github_pat_caller"}
        # name, inputs, whether the mint runs, post token, bot login, caller token flag
        cases = (
            ("workflow token", {}, False, "ghs_workflow", "", "false"),
            ("App", {"app_id": "123"}, True, "ghs_app", "my-app[bot]", "false"),
            ("caller token", caller, False, "github_pat_caller", "review-bot", "true"),
            ("caller token without a login", pat_only, False, "github_pat_caller", "", "true"),
            (
                "caller token and App",
                {**caller, "app_id": "123"},
                False,
                "github_pat_caller",
                "review-bot",
                "true",
            ),
            (
                "caller token without a login and App",
                {**pat_only, "app_id": "123"},
                False,
                "github_pat_caller",
                "",
                "true",
            ),
            (
                "bot_login without a caller token",
                {"bot_login": "review-bot"},
                False,
                "ghs_workflow",
                "",
                "false",
            ),
            (
                "bot_login with an App",
                {"bot_login": "review-bot", "app_id": "123"},
                True,
                "ghs_app",
                "my-app[bot]",
                "false",
            ),
        )
        for name, inputs, want_mint, want_token, want_login, want_flag in cases:
            with self.subTest(name):
                mints = bool(evaluate_expression(mint, inputs, {}))
                self.assertEqual(mints, want_mint)
                outputs = minted if mints else {}
                self.assertEqual(evaluate_expression(token, inputs, outputs), want_token)
                self.assertEqual(evaluate_expression(login, inputs, outputs), want_login)
                flag = str(evaluate_expression(caller_flag, inputs, outputs)).lower()
                self.assertEqual(flag, want_flag)
                self.assertNotIn("github_pat", flag)

    def test_the_app_token_step_is_pinned_and_runs_directly_before_post(self):
        names = step_names()
        mint = names.index("Mint the posting token")
        self.assertEqual(names[mint - 1], "Review the pull request")
        self.assertEqual(names[mint + 1], "Post the review")
        block = find_step("Mint the posting token")
        self.assertRegex(block, r"(?m)^\s*id:\s*app-token\s*$")
        self.assertRegex(
            block,
            r"(?m)^\s*uses:\s*actions/create-github-app-token@"
            r"f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc # v3\.4\.0\s*$",
        )
        self.assertRegex(
            block,
            r"(?m)^\s*if: steps\.check\.outputs\.skip != 'true' && "
            r"steps\.standdown\.outputs\.stand_down != 'true' && "
            r"inputs\.app_id != '' && inputs\.github_token == ''\s*$",
        )
        # A failed mint must fail the job, not post under another identity.
        self.assertNotIn("continue-on-error", block)
        self.assertIsNone(run_text(block))

    def test_the_minted_token_is_scoped_to_this_repository_and_minimal_permissions(self):
        options = dict(
            re.findall(
                r"(?m)^\s*([a-z-]+):\s*(.+?)\s*$", with_block(find_step("Mint the posting token"))
            )
        )
        self.assertEqual(
            options,
            {
                "client-id": "${{ inputs.app_id }}",
                "private-key": "${{ inputs.app_private_key }}",
                "repositories": "${{ github.event.repository.name }}",
                "permission-pull-requests": "write",
                "permission-issues": "write",
                "permission-contents": "read",
                "permission-actions": "read",
            },
        )

    def test_the_private_key_appears_only_in_the_mint_steps_with(self):
        text = ACTION_YML.read_text(encoding="utf-8")
        self.assertEqual(text.count("inputs.app_private_key"), 1)
        mint = find_step("Mint the posting token")
        self.assertRegex(
            with_block(mint), r"(?m)^\s*private-key:\s*\$\{\{ inputs\.app_private_key \}\}\s*$"
        )

    def test_only_the_mint_step_reads_the_app_inputs(self):
        for var in ("inputs.app_id", "inputs.app_private_key"):
            readers = [
                re.search(r"(?m)^name:\s*(.+)$", block).group(1).strip()
                for block in action_steps()
                if var in block
            ]
            with self.subTest(var):
                self.assertEqual(readers, ["Mint the posting token"])

    def test_only_the_post_step_reads_the_caller_token_and_its_login(self):
        # The check step also reads bot_login, which is not secret, to validate it early, and the
        # threads step to recognize threads a personal access token posted.
        for var, expected in (
            (
                "inputs.bot_login",
                [
                    "Check the event and credentials",
                    "Collect prior review threads",
                    "Post the review",
                ],
            ),
            ("steps.app-token", ["Post the review"]),
        ):
            readers = [
                re.search(r"(?m)^name:\s*(.+)$", block).group(1).strip()
                for block in action_steps()
                if var in block
            ]
            with self.subTest(var):
                self.assertEqual(readers, expected)
        post = find_step("Post the review")
        env = post[post.index("\n      env:\n") :]
        self.assertIn("inputs.github_token", env)
        self.assertNotIn("inputs.github_token", post[: post.index("\n      env:\n")])

    def test_the_caller_token_value_reaches_only_the_post_steps_env(self):
        # Every mention outside the post step only compares it with '', in an if: or as a flag.
        mentions = {}
        for block in action_steps():
            name = re.search(r"(?m)^name:\s*(.+)$", block).group(1).strip()
            for line in block.splitlines():
                if "inputs.github_token" in line:
                    mentions.setdefault(name, []).append(line.strip())
        self.assertEqual(
            sorted(mentions),
            [
                "Check the event and credentials",
                "Collect prior review threads",
                "Mint the posting token",
                "Post the review",
            ],
        )
        (mint_line,) = mentions["Mint the posting token"]
        self.assertTrue(mint_line.startswith("if: "), mint_line)
        self.assertNotRegex(mint_line, r"inputs\.github_token(?! == '')")
        # The check and threads steps only compare it with '' to pick the bot_login.
        for step in ("Check the event and credentials", "Collect prior review threads"):
            with self.subTest(step):
                (line,) = mentions[step]
                self.assertTrue(line.startswith("AI_REVIEW_BOT_LOGIN: "), line)
                self.assertNotRegex(line, r"inputs\.github_token(?! != '')")
        self.assertEqual(
            step_env_value("Collect prior review threads", "AI_REVIEW_BOT_LOGIN"),
            step_env_value("Check the event and credentials", "AI_REVIEW_BOT_LOGIN"),
        )
        post_vars = sorted(line.split(":", 1)[0] for line in mentions["Post the review"])
        self.assertEqual(
            post_vars, ["AI_REVIEW_BOT_LOGIN", "AI_REVIEW_CALLER_TOKEN", "GITHUB_TOKEN"]
        )
        # Only GITHUB_TOKEN carries the value: the others compare it with ''.
        for var in ("AI_REVIEW_BOT_LOGIN", "AI_REVIEW_CALLER_TOKEN"):
            with self.subTest(var):
                value = step_env_value("Post the review", var)
                self.assertNotRegex(value, r"inputs\.github_token(?! [!=]= '')")
        self.assertEqual(
            step_env_value("Post the review", "AI_REVIEW_CALLER_TOKEN"),
            "${{ inputs.github_token != '' }}",
        )

    def test_the_review_step_holds_no_app_input_or_token(self):
        block = find_step("Review the pull request")
        for needle in (
            "app_id",
            "app_private_key",
            "app-token",
            "github_token",
            "bot_login",
            "org_review_rules",
        ):
            with self.subTest(needle):
                self.assertNotIn(needle, block)

    def test_the_new_identity_inputs_default_to_empty(self):
        for name in ("app_id", "app_private_key", "github_token", "bot_login"):
            with self.subTest(name):
                self.assertEqual(input_default(name), "")
        self.assertEqual(input_default("suggest_reviewers"), "false")

    def test_post_step_pins_uv_and_the_platform(self):
        self.assertIn('review-pr.sh" post', run_text(find_step("Post the review")))
        post = script_function("cmd_post")
        self.assertIn("UV_NO_CONFIG=1", post)
        self.assertIn("--platform github", post)

    def test_cleanup_step_always_runs(self):
        self.assertRegex(find_step("Remove the checkout"), r"(?m)^\s*if:\s*always\(\)\s*$")

    def test_steps_after_check_honor_skip(self):
        for block in action_steps():
            if "id: check" in block or "name: Remove the checkout" in block:
                continue
            self.assertIn("steps.check.outputs.skip != 'true'", block)

    def test_every_step_after_the_stand_down_honors_it(self):
        gated = [
            re.search(r"(?m)^name:\s*(.+)$", block).group(1).strip()
            for block in action_steps()
            if "steps.standdown.outputs.stand_down" in block
        ]
        self.assertEqual(
            gated,
            [
                "Check out the pull request head",
                "Prepare the diff",
                "Collect prior review threads",
                "Review the pull request",
                "Mint the posting token",
                "Post the review",
                "Export the telemetry to MLflow",
                "Upload the telemetry to the review relay",
            ],
        )
        # The mint adds its own app_id condition, checked with its other options.
        for step in (
            "Check out the pull request head",
            "Prepare the diff",
            "Collect prior review threads",
            "Review the pull request",
            "Post the review",
        ):
            with self.subTest(step):
                self.assertRegex(
                    find_step(step),
                    r"(?m)^\s*if: steps\.check\.outputs\.skip != 'true' && "
                    r"steps\.standdown\.outputs\.stand_down != 'true'\s*$",
                )

    def test_standdown_runs_right_after_the_check_and_uv_before_the_checkout(self):
        self.assertEqual(
            step_names()[:5],
            [
                "Check the event and credentials",
                "Set up uv",
                "Check for a review that should win",
                "Check out the pull request head",
                "Prepare the diff",
            ],
        )
        block = find_step("Check for a review that should win")
        self.assertRegex(block, r"(?m)^\s*id:\s*standdown\s*$")
        # Not the checkout, which does not exist yet, nor the workspace, which can hold the
        # PR's files.
        self.assertRegex(block, r"(?m)^\s*working-directory:\s*\$\{\{ runner\.temp \}\}\s*$")

    def test_stand_down_inputs_default_to_off_and_the_conventional_job_name(self):
        self.assertEqual(input_default("recommend_deep_review"), "false")
        self.assertEqual(input_default("deep_review_job"), "deep-review")
        self.assertEqual(script_constant("DEFAULT_DEEP_JOB"), '"deep-review"')

    def test_the_deep_label_defaults_to_the_conventional_label(self):
        self.assertEqual(input_default("deep_review_label"), "deep-review")
        self.assertEqual(script_constant("DEFAULT_DEEP_LABEL"), '"deep-review"')

    def test_every_input_is_documented_in_the_readme(self):
        text = ACTION_YML.read_text(encoding="utf-8")
        inputs_text = text.split("\ninputs:\n", 1)[1].split("\nruns:\n", 1)[0]
        names = re.findall(r"(?m)^  ([a-z_]+):\s*$", inputs_text)
        self.assertGreaterEqual(len(names), 6)
        readme = README.read_text(encoding="utf-8")
        for name in names:
            self.assertIn(f"`{name}`", readme)

    def test_claude_code_version_input_is_gone(self):
        text = ACTION_YML.read_text(encoding="utf-8")
        self.assertNotIn("claude_code_version", text)
        self.assertNotIn("claude_code_version", README.read_text(encoding="utf-8"))

    def test_the_api_key_is_not_an_input(self):
        # Credentials are the job environment's agentic-ci keys, not action inputs.
        for doc in (ACTION_YML, README):
            self.assertNotIn("anthropic_api_key", doc.read_text(encoding="utf-8"))
            self.assertNotIn("AI_REVIEW_API_KEY", doc.read_text(encoding="utf-8"))

    def test_agentic_ci_version_default_is_the_verified_one(self):
        self.assertEqual(input_default("agentic_ci_version"), VERIFIED_AGENTIC_CI_VERSION)

    def test_readme_advertises_the_verified_agentic_ci_version(self):
        row = next(
            line
            for line in README.read_text(encoding="utf-8").splitlines()
            if line.startswith("| `agentic_ci_version`")
        )
        self.assertIn(f"`{VERIFIED_AGENTIC_CI_VERSION}`", row)

    def test_codex_is_the_default_harness(self):
        self.assertEqual(input_default("harness"), "codex")
        script = SCRIPT.read_text(encoding="utf-8")
        # check, review and the export's image lookup.
        self.assertEqual(len(re.findall(r"AI_REVIEW_HARNESS:-", script)), 4)
        self.assertEqual(len(re.findall(r"AI_REVIEW_HARNESS:-codex\}", script)), 4)

    def test_the_action_description_names_no_harness_vendor(self):
        text = ACTION_YML.read_text(encoding="utf-8")
        description = text.split("\ndescription:", 1)[1].split("\nauthor:", 1)[0]
        self.assertNotRegex(description, r"(?i)claude|anthropic")

    def test_image_constants_name_both_families(self):
        self.assertEqual(input_default("image"), "")
        for harness in ("claude", "codex"):
            for family in ("runner", "sandbox"):
                with self.subTest(harness=harness, family=family):
                    self.assertEqual(
                        script_constant(f"{harness.upper()}_{family.upper()}_IMAGE"),
                        f'"quay.io/aipcc/agentic-ci/{harness}-{family}:{VERIFIED_AGENTIC_CI_VERSION}"',
                    )

    def test_default_image_picks_the_family_of_the_backend(self):
        cases = {
            (
                "codex",
                "podman",
            ): f"quay.io/aipcc/agentic-ci/codex-runner:{VERIFIED_AGENTIC_CI_VERSION}",
            (
                "claude-code",
                "podman",
            ): f"quay.io/aipcc/agentic-ci/claude-runner:{VERIFIED_AGENTIC_CI_VERSION}",
            (
                "codex",
                "openshell",
            ): f"quay.io/aipcc/agentic-ci/codex-sandbox:{VERIFIED_AGENTIC_CI_VERSION}",
            (
                "claude-code",
                "openshell",
            ): f"quay.io/aipcc/agentic-ci/claude-sandbox:{VERIFIED_AGENTIC_CI_VERSION}",
        }
        for (harness, backend), image in cases.items():
            with self.subTest(harness=harness, backend=backend):
                proc = run_script_function("default_image", harness, backend)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout, image + "\n")
        for args in (("opencode", "podman"), ("codex", "docker"), ("", "")):
            with self.subTest(args=args):
                proc = run_script_function("default_image", *args)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, "")

    def test_the_review_step_uses_the_family_of_its_backend(self):
        self.assertIn('default_image "$harness" "$backend"', script_function("cmd_review"))

    def test_backend_defaults_to_openshell(self):
        self.assertEqual(input_default("backend"), "openshell")
        self.assertIn('backend="${AI_REVIEW_BACKEND:-openshell}"', script_function("cmd_review"))

    def test_no_node_or_claude_invocation(self):
        action = ACTION_YML.read_text(encoding="utf-8")
        for word in ("npm", "setup-node", "node-version"):
            self.assertNotIn(word, action)
        for name, text in (
            ("action.yml", without_comments(action)),
            ("review-pr.sh", without_comments(SCRIPT.read_text(encoding="utf-8"))),
        ):
            self.assertIsNone(CLAUDE_COMMAND.search(text), name)

    def test_setup_uv_does_not_cache_the_pull_requests_tree(self):
        block = find_step("Set up uv")
        self.assertRegex(block, r"(?m)^\s*enable-cache:\s*false\s*$")

    def test_setup_uv_installs_a_pinned_version(self):
        block = find_step("Set up uv")
        self.assertRegex(block, r'(?m)^\s*version:\s*"\d+\.\d+\.\d+"\s*$')

    def test_setup_uv_reads_its_version_from_the_action_not_the_workspace(self):
        block = find_step("Set up uv")
        self.assertRegex(block, r"(?m)^\s*working-directory:\s*\$\{\{ github\.action_path \}\}\s*$")

    def test_readme_example_job_sets_a_timeout(self):
        self.assertRegex(README.read_text(encoding="utf-8"), r"(?m)^    timeout-minutes:\s*\d+\s*$")

    def test_skill_tools_cannot_run_commands_or_reach_the_web(self):
        self.assertIsNone(FORBIDDEN_TOOLS.search(skill_frontmatter_value("allowed-tools")))

    def test_skill_cannot_write(self):
        tools = skill_frontmatter_value("allowed-tools").split()
        self.assertEqual(tools, ["Read", "Grep", "Glob"])

    def test_poster_path_exists_and_is_executable(self):
        self.assertIn(REVIEW_PY_REL, SCRIPT.read_text(encoding="utf-8"))
        poster = REPO_ROOT / REVIEW_PY_REL
        self.assertTrue(poster.is_file())
        self.assertTrue(os.access(poster, os.X_OK))

    def test_script_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_checkout_path_matches_working_directories_and_cleanup(self):
        m = re.search(r"(?m)^\s*path:\s*(\S+)\s*$", find_step("Check out the pull request head"))
        path = m.group(1)
        for name in ("Prepare the diff", "Post the review"):
            self.assertEqual(working_directory(find_step(name)), path, name)
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn(f'HEAD_DIR="${{GITHUB_WORKSPACE:-}}/{path}"', text)
        self.assertIn('AI_DIR="${GITHUB_WORKSPACE:-}/.ai-review"', text)
        cleanup = script_function("cmd_cleanup")
        self.assertIn('rm -rf -- "$AI_DIR"', cleanup)
        self.assertIn('rm -rf -- "$HEAD_DIR"', cleanup)

    def test_checkout_is_not_under_the_mounted_workdir(self):
        m = re.search(r"(?m)^\s*path:\s*(\S+)\s*$", find_step("Check out the pull request head"))
        checkout = m.group(1)
        workdir = ".ai-review"
        self.assertNotEqual(checkout, workdir)
        self.assertFalse(checkout.startswith(workdir + "/"), checkout)

    def test_review_step_runs_in_the_workdir_not_the_checkout(self):
        m = re.search(r"(?m)^\s*path:\s*(\S+)\s*$", find_step("Check out the pull request head"))
        review = working_directory(find_step("Review the pull request"))
        self.assertEqual(review, ".ai-review")
        self.assertNotEqual(review, m.group(1))

    def test_the_checkout_state_guards_are_gone(self):
        action = ACTION_YML.read_text(encoding="utf-8")
        script = SCRIPT.read_text(encoding="utf-8")
        for word in ("git_config_sha256", "git_status_sha256", "AI_REVIEW_GIT_"):
            self.assertNotIn(word, action)
            self.assertNotIn(word, script)
        self.assertNotIn("checkout_state_sha", script)
        for doc in ("README.md", "AGENTS.md"):
            self.assertNotIn("checkout changed", (REPO_ROOT / doc).read_text(encoding="utf-8"))

    def test_agent_runs_under_an_interrupting_timeout_with_a_margin(self):
        for function in ("run_podman_agent", "run_openshell_agent"):
            with self.subTest(function):
                self.assertIn(
                    'timeout -s INT --kill-after=60s "${minutes}m"', script_function(function)
                )
        self.assertIn('--timeout "$(( (minutes + 5) * 60 ))"', script_function("cmd_review"))

    def test_image_is_pulled_in_its_own_bounded_step(self):
        podman = script_function("run_podman_agent")
        self.assertLess(
            podman.index('timeout 15m podman pull "$image"'), podman.index("timeout -s INT")
        )
        openshell = script_function("run_openshell_agent")
        self.assertLess(
            openshell.index('timeout 15m docker pull --quiet "$openshell_image"'),
            openshell.index("timeout -s INT --kill-after=60s"),
        )

    def test_effort_comes_from_one_constant(self):
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"(?m)^AGENT_EFFORT=", script)), 1)
        self.assertIn('--effort "$AGENT_EFFORT"', script_function("cmd_review"))
        self.assertIn('AGENT_REASONING_EFFORT="$AGENT_EFFORT"', script_function("cmd_post"))

    def test_inputs_reach_the_steps_that_use_them(self):
        wiring = (
            ("Post the review", "CHILL_MODE", "inputs.chill_mode"),
            ("Post the review", "INLINE_FIXES", "inputs.inline_fixes"),
            ("Post the review", "AGENT_MODEL", "inputs.model"),
            ("Post the review", "AI_REVIEW_HARNESS", "inputs.harness"),
            ("Check the event and credentials", "AI_REVIEW_HARNESS", "inputs.harness"),
            ("Check the event and credentials", "AI_REVIEW_MODE", "inputs.mode"),
            (
                "Check the event and credentials",
                "AI_REVIEW_DRAFT",
                "github.event.pull_request.draft",
            ),
            ("Prepare the diff", "AI_REVIEW_MODE", "inputs.mode"),
            ("Review the pull request", "AI_REVIEW_MODE", "inputs.mode"),
            ("Review the pull request", "AI_REVIEW_MODEL", "inputs.model"),
            ("Review the pull request", "AI_REVIEW_TIMEOUT_MINUTES", "inputs.timeout_minutes"),
            ("Review the pull request", "AI_REVIEW_HARNESS", "inputs.harness"),
            (
                "Review the pull request",
                "AI_REVIEW_AGENTIC_CI_VERSION",
                "inputs.agentic_ci_version",
            ),
            ("Review the pull request", "AI_REVIEW_IMAGE", "inputs.image"),
            ("Review the pull request", "AI_REVIEW_INSTRUCTIONS", "inputs.review_instructions"),
            ("Prepare the diff", "AI_REVIEW_INSTRUCTIONS", "inputs.review_instructions"),
            ("Prepare the diff", "AI_REVIEW_ORG_RULES", "inputs.org_review_rules"),
            ("Review the pull request", "AI_REVIEW_BACKEND", "inputs.backend"),
            ("Remove the checkout", "AI_REVIEW_BACKEND", "inputs.backend"),
            ("Prepare the diff", "AI_REVIEW_RECOMMEND_DEEP", "inputs.recommend_deep_review"),
            ("Check for a review that should win", "AI_REVIEW_MODE", "inputs.mode"),
            ("Check for a review that should win", "AI_REVIEW_DEEP_JOB", "inputs.deep_review_job"),
            ("Post the review", "AI_REVIEW_MODE", "inputs.mode"),
            ("Post the review", "AI_REVIEW_DEEP_JOB", "inputs.deep_review_job"),
            ("Post the review", "AI_REVIEW_RECOMMEND_DEEP", "inputs.recommend_deep_review"),
            ("Post the review", "AI_REVIEW_DEEP_LABEL", "inputs.deep_review_label"),
            (
                "Check the event and credentials",
                "AI_REVIEW_RECOMMEND_DEEP",
                "inputs.recommend_deep_review",
            ),
            ("Check the event and credentials", "AI_REVIEW_DEEP_LABEL", "inputs.deep_review_label"),
            ("Post the review", "AI_REVIEW_SUGGEST_REVIEWERS", "inputs.suggest_reviewers"),
            (
                "Remove the checkout",
                "AI_REVIEW_AGENTIC_CI_VERSION",
                "inputs.agentic_ci_version",
            ),
        )
        for step, var, expr in wiring:
            with self.subTest(var=var, step=step):
                self.assertRegex(
                    find_step(step), rf"(?m)^\s*{var}:\s*\$\{{\{{ {re.escape(expr)} \}}\}}\s*$"
                )


# Every credential the script passes to the openshell container, and the variables its
# application default credentials lookup reads, so a developer's own setup never leaks in.
SCRIPT_CREDENTIAL_VARS = frozenset(
    script_constant("CODEX_CREDENTIAL_VARS").strip('"').split()
    + script_constant("CLAUDE_CREDENTIAL_VARS").strip('"').split()
    + ["GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG"]
)


def script_env(**overrides: str) -> dict[str, str]:
    """hermetic_env without anything the script reads, plus overrides."""
    env = hermetic_env()
    for key in list(env):
        if (
            key.startswith(
                ("ANTHROPIC_", "CLAUDE_CODE_", "AI_REVIEW_", "AGENT_", "OPENAI_", "GCLOUD_", "GCP_")
            )
            or key in ("GH_TOKEN", "UV_NO_CONFIG", "UV_PYTHON")
            # The proxies and CA bundles of the machine running the tests reach the export.
            or key.lower().endswith("_proxy")
            or key in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE")
            or key in SCRIPT_CREDENTIAL_VARS
        ):
            del env[key]
    env.update(overrides)
    return env


def write_executable(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def write_fake_review_py(action_path: str, body: str) -> Path:
    """Put a stand-in review.py, with the lock the action requires next to it, in action_path."""
    path = write_executable(Path(action_path, REVIEW_PY_REL), body)
    path.with_name(path.name + ".lock").write_text("", encoding="utf-8")
    return path


# Stands in for agentic-ci's copy of its OTEL log to GITHUB_WORKSPACE, in the fake uvx and the
# fake docker: FAKE_OTEL is the log's content, and FAKE_OTEL_SHAPE makes it a link to a file
# elsewhere (link), the directory a link (dirlink) or a sparse file past the size cap (big).
WRITE_OTEL = """
def write_otel(env):
    content = env.get("FAKE_OTEL")
    if content is None or not env.get("GITHUB_WORKSPACE"):
        return
    target = env["GITHUB_WORKSPACE"]
    shape = env.get("FAKE_OTEL_SHAPE", "")
    if shape == "dirlink":
        elsewhere = target + ".elsewhere"
        os.makedirs(elsewhere, exist_ok=True)
        os.rmdir(target)
        os.symlink(elsewhere, target)
    log = os.path.join(target, "claude-otel.jsonl")
    if shape == "link":
        elsewhere = os.path.join(os.path.dirname(target), "elsewhere.jsonl")
        with open(elsewhere, "w", encoding="utf-8") as f:
            f.write(content)
        os.symlink(elsewhere, log)
        return
    with open(log, "w", encoding="utf-8") as f:
        f.write(content)
        if shape == "big":
            f.truncate(64 * 1024 * 1024 + 1)
"""

# Stands in for a container run of the usage totals (--entrypoint python3) or the MLflow export
# (--entrypoint agentic-ci) in the fake docker and the fake podman: appends the engine, its argv,
# the image, the command, the names passed with -e and the working directory to tools.jsonl next
# to the fake, and takes its settings from tools.json there: "stdout" and "stderr" to print,
# "touch", a file to write first, "status" to exit with, and "stub", a directory with a stand-in
# agentic_ci package that usage.py runs against on the host.
RUN_TOOL = """
def is_tool_run(args):
    if args[:1] != ["run"] or "--entrypoint" not in args:
        return False
    return args[args.index("--entrypoint") + 1] in ("python3", "agentic-ci")


def run_tool(engine, args):
    import subprocess

    value_flags = {"--label", "-v", "--workdir", "--entrypoint", "--user", "--network", "-e",
                   "--pull", "--name"}
    i = 1
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in value_flags else 1
    image, rest = args[i], args[i + 1:]
    entrypoint = args[args.index("--entrypoint") + 1]
    here = os.path.dirname(os.path.abspath(sys.argv[0]))
    record = {
        "engine": engine,
        "argv": args,
        "image": image,
        "command": [entrypoint, *rest],
        "env_names": [args[j + 1] for j, a in enumerate(args) if a == "-e"],
        "cwd": os.getcwd(),
    }
    with open(os.path.join(here, "tools.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\\n")
    config = {}
    if os.path.exists(os.path.join(here, "tools.json")):
        with open(os.path.join(here, "tools.json"), encoding="utf-8") as f:
            config = json.load(f)
    sys.stdout.write(config.get("stdout", ""))
    sys.stderr.write(config.get("stderr", ""))
    sys.stdout.flush()
    if config.get("touch"):
        with open(config["touch"], "w", encoding="utf-8") as f:
            f.write("{}")
    if "status" in config:
        sys.exit(config["status"])
    if entrypoint == "python3" and config.get("stub"):
        # The image's interpreter flags go; PYTHONPATH brings the stand-in package.
        script = [a for a in rest if not a.startswith("-") or a.startswith("--")]
        env = {**os.environ, "PYTHONPATH": config["stub"]}
        sys.exit(subprocess.run([sys.executable, *script], env=env, check=False).returncode)
    sys.exit(0)
"""

# Stands in for podman, so no test touches a real container: records each call.
FAKE_PODMAN = (
    """
import json
import os
import sys

with open(os.environ["FAKE_PODMAN_LOG"], "a", encoding="utf-8") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
with open(os.environ["FAKE_PODMAN_LOG"] + ".tmpdir", "a", encoding="utf-8") as f:
    f.write(os.environ.get("TMPDIR", "") + "\\n")
"""
    + RUN_TOOL
    + """
if is_tool_run(sys.argv[1:]):
    run_tool("podman", sys.argv[1:])
# FAKE_PODMAN_CONTAINERS maps container IDs to their mount sources, for ps and inspect, and
# FAKE_PODMAN_LABELLED maps container IDs to their ai-review.workdir label, for ps with a label
# filter.
containers = json.loads(os.environ.get("FAKE_PODMAN_CONTAINERS", "{}"))
labelled = json.loads(os.environ.get("FAKE_PODMAN_LABELLED", "{}"))
if sys.argv[1:2] == ["ps"] and any(a.startswith("label=") for a in sys.argv):
    wanted = next(a for a in sys.argv if a.startswith("label="))
    print("\\n".join(k for k, v in labelled.items() if wanted == f"label=ai-review.workdir={v}"))
elif sys.argv[1:2] == ["ps"]:
    print("\\n".join(containers))
elif sys.argv[1:2] == ["inspect"]:
    print("\\n".join(containers.get(sys.argv[-1], [])))
elif sys.argv[1:3] == ["rm", "-f"]:
    sys.exit(int(os.environ.get("FAKE_PODMAN_RM_STATUS", "0")))
sys.exit(int(os.environ.get("FAKE_PODMAN_STATUS", "0")))
"""
)


# Stands in for docker, so no test touches a real container: appends each call's argv and
# environment to FAKE_DOCKER_LOG as one JSON line.
# FAKE_DOCKER_CONTAINERS and FAKE_DOCKER_VOLUMES map names to their ai-review.workdir label, for
# `ps` and `volume ls` with a label filter. A `run` of agentic-ci writes the review output when
# FAKE_WRITE is 1, and a `run` of chown makes the workdir removable again. `info` exits
# FAKE_DOCKER_INFO_STATUS, as when the daemon cannot be reached.
FAKE_DOCKER = (
    """
import json
import os
import sys
"""
    + WRITE_OTEL
    + RUN_TOOL
    + """
args = sys.argv[1:]
log = os.environ.get("FAKE_DOCKER_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": args, "env": dict(os.environ)}) + "\\n")


def status(name):
    sys.exit(int(os.environ.get(name, "0")))


def labelled(var):
    items = json.loads(os.environ.get(var, "{}"))
    wanted = args[args.index("--filter") + 1]
    print("\\n".join(k for k, v in items.items() if wanted == f"label=ai-review.workdir={v}"))


if args[:1] == ["info"]:
    status("FAKE_DOCKER_INFO_STATUS")
elif args[:1] == ["ps"]:
    labelled("FAKE_DOCKER_CONTAINERS")
elif args[:2] == ["volume", "ls"]:
    labelled("FAKE_DOCKER_VOLUMES")
elif args[:2] == ["volume", "rm"] or args[:1] == ["rm"]:
    status("FAKE_DOCKER_RM_STATUS")
elif is_tool_run(args):
    run_tool("docker", args)
elif args[:2] == ["image", "inspect"]:
    sys.exit(0 if os.environ.get("FAKE_DOCKER_IMAGE_PRESENT") == "1" else 1)
elif args[:1] == ["pull"]:
    status("FAKE_DOCKER_PULL_STATUS")
elif args[:1] == ["run"] and "--entrypoint" in args:
    for root, dirs, _files in os.walk(args[-1]):
        for d in dirs:
            os.chmod(os.path.join(root, d), 0o755)
    status("FAKE_DOCKER_CHOWN_STATUS")
elif args[:1] == ["run"] and "agentic-ci" in args:
    agent = args[args.index("agentic-ci") :]
    write_otel(os.environ)
    if os.environ.get("FAKE_WRITE") == "1":
        workdir = agent[agent.index("--workdir") + 1]
        with open(os.path.join(workdir, "out", "ai-review-output.json"), "w") as f:
            f.write("{}")
    status("FAKE_DOCKER_RUN_STATUS")
elif args[:1] == ["run"]:
    status("FAKE_DOCKER_PREPULL_STATUS")
"""
)


class ScriptTestCase(PanelTestCase):
    def setUp(self):
        self.tmp = self.make_tmpdir()
        self.output = os.path.join(self.tmp, "github_output")
        self.workspace = os.path.join(self.tmp, "workspace")
        self.ai_dir = os.path.join(self.workspace, ".ai-review")
        self.head_dir = os.path.join(self.workspace, ".ai-review-head")
        self.repo_dir = os.path.join(self.ai_dir, "repo")
        self.runner_temp = os.path.join(self.tmp, "runner_temp")
        os.makedirs(self.runner_temp)
        self.out_dir = os.path.join(self.ai_dir, "out")
        self.out = os.path.join(self.out_dir, "ai-review-output.json")
        self.bin = os.path.join(self.tmp, "bin")
        self.podman_log = os.path.join(self.tmp, "podman.log")
        self.docker_log = os.path.join(self.tmp, "docker.jsonl")
        # Always shadow podman and docker: the script pulls images, and a real pull would hit the
        # network.
        write_executable(Path(self.bin, "podman"), FAKE_PODMAN)
        write_executable(Path(self.bin, "docker"), FAKE_DOCKER)

    def env_path(self) -> str:
        return f"{self.bin}{os.pathsep}{os.environ['PATH']}"

    def run_script(self, command: str, cwd: str, **env: str):
        defaults = dict(
            GITHUB_OUTPUT=self.output,
            GITHUB_WORKSPACE=self.workspace,
            PATH=self.env_path(),
            FAKE_PODMAN_LOG=self.podman_log,
            FAKE_DOCKER_LOG=self.docker_log,
            RUNNER_TEMP=self.runner_temp,
        )
        full = script_env(**{**defaults, **env})
        return run(cwd, SCRIPT, command, env=full, check=False, text=True)

    def github_output(self) -> dict[str, str]:
        if not os.path.exists(self.output):
            return {}
        lines = Path(self.output).read_text(encoding="utf-8").splitlines()
        return dict(line.split("=", 1) for line in lines)

    def podman_calls(self) -> list[str]:
        if not os.path.exists(self.podman_log):
            return []
        return Path(self.podman_log).read_text(encoding="utf-8").splitlines()

    def docker_records(self) -> list[dict]:
        if not os.path.exists(self.docker_log):
            return []
        lines = Path(self.docker_log).read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def docker_calls(self) -> list[list[str]]:
        return [record["argv"] for record in self.docker_records()]

    def move_repo_into_place(self, repo: str) -> str:
        """Move a throwaway repo to where the action's checkout step puts it."""
        os.makedirs(self.workspace, exist_ok=True)
        os.rename(repo, self.head_dir)
        return self.head_dir


class CheckTestCase(ScriptTestCase):
    """Runs the check step with a same-repo pull request event that has a key."""

    BASE = dict(
        AI_REVIEW_EVENT="pull_request",
        GITHUB_REPOSITORY="o/r",
        AI_REVIEW_HEAD_REPO="o/r",
        AI_REVIEW_ACTOR="alice",
        AI_REVIEW_TRIGGERING_ACTOR="alice",
        OPENAI_API_KEY="sk-job",
    )

    def check(self, **overrides: str):
        env = {**self.BASE, **overrides}
        return self.run_script("check", self.tmp, **env)


class CheckTests(CheckTestCase):
    def test_same_repo_run_with_a_key_proceeds(self):
        proc = self.check()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.github_output(), {"skip": "false"})

    def test_skips_exit_zero_and_say_why(self):
        cases = {
            "fork": dict(AI_REVIEW_HEAD_REPO="fork/r"),
            "deleted fork": dict(AI_REVIEW_HEAD_REPO=""),
            "dependabot actor": dict(AI_REVIEW_ACTOR="dependabot[bot]"),
            "dependabot triggering actor": dict(AI_REVIEW_TRIGGERING_ACTOR="dependabot[bot]"),
            "no key": dict(OPENAI_API_KEY=""),
            "codex without an openai key": dict(AI_REVIEW_HARNESS="codex", OPENAI_API_KEY=""),
            "claude-code without a key": dict(AI_REVIEW_HARNESS="claude-code"),
            "vertex off": dict(AI_REVIEW_HARNESS="claude-code", CLAUDE_CODE_USE_VERTEX="0"),
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                Path(self.output).unlink(missing_ok=True)
                proc = self.check(**overrides)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.github_output(), {"skip": "true"})
                self.assertIn("::notice::", proc.stdout)

    def test_maintainer_on_a_dependabot_branch_still_gets_a_review(self):
        proc = self.check(AI_REVIEW_ACTOR="maintainer", AI_REVIEW_TRIGGERING_ACTOR="maintainer")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.github_output(), {"skip": "false"})

    def test_vertex_proceeds_without_a_key(self):
        # The flag covers application default credentials, the others are
        # the credential variables agentic-ci reads.
        for var in (
            "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "GCLOUD_CREDENTIALS",
            "GCP_SERVICE_ACCOUNT_KEY",
        ):
            with self.subTest(var):
                Path(self.output).unlink(missing_ok=True)
                proc = self.check(AI_REVIEW_HARNESS="claude-code", OPENAI_API_KEY="", **{var: "1"})
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.github_output(), {"skip": "false"})

    def test_bedrock_does_not_count_because_agentic_ci_has_no_bedrock_path(self):
        proc = self.check(AI_REVIEW_HARNESS="claude-code", CLAUDE_CODE_USE_BEDROCK="1")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.github_output(), {"skip": "true"})
        self.assertNotIn("BEDROCK", proc.stdout)

    def test_skip_message_names_the_credential_variables(self):
        proc = self.check(AI_REVIEW_HARNESS="claude-code")
        for name in (
            "ANTHROPIC_API_KEY",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "CLAUDE_CODE_USE_VERTEX",
            "GCLOUD_CREDENTIALS",
            "GCP_SERVICE_ACCOUNT_KEY",
        ):
            self.assertIn(name, proc.stdout)
        proc = self.check(AI_REVIEW_HARNESS="codex", OPENAI_API_KEY="")
        self.assertIn("OPENAI_API_KEY", proc.stdout)

    def test_an_empty_harness_is_codex(self):
        for harness in ({}, {"AI_REVIEW_HARNESS": ""}):
            with self.subTest(harness=harness):
                Path(self.output).unlink(missing_ok=True)
                proc = self.check(
                    OPENAI_API_KEY="", ANTHROPIC_API_KEY="fake-anthropic-key-0000", **harness
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.github_output(), {"skip": "true"})
                self.assertIn(
                    "OPENAI_API_KEY is not set, which the codex harness needs", proc.stdout
                )
                Path(self.output).unlink()
                proc = self.check(**harness)
                self.assertEqual(self.github_output(), {"skip": "false"})

    def test_codex_proceeds_with_an_openai_key(self):
        proc = self.check(AI_REVIEW_HARNESS="codex", OPENAI_API_KEY="sk-oai")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.github_output(), {"skip": "false"})

    def test_vertex_flag_set_to_false_does_not_count(self):
        for value in ("false", "False", "FALSE", ""):
            with self.subTest(value=value):
                Path(self.output).unlink(missing_ok=True)
                proc = self.check(AI_REVIEW_HARNESS="claude-code", CLAUDE_CODE_USE_VERTEX=value)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.github_output(), {"skip": "true"})

    def test_other_events_fail(self):
        for event in ("pull_request_target", "push", "workflow_dispatch", ""):
            with self.subTest(event):
                Path(self.output).unlink(missing_ok=True)
                proc = self.check(AI_REVIEW_EVENT=event)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn("::error::", proc.stdout)
                self.assertEqual(self.github_output(), {})

    def test_a_bot_login_review_py_accepts_passes(self):
        for login in (
            "",
            "my-app[bot]",
            "github-actions[bot]",
            "review-bot",
            "a",
            "A1-b2",
            "x" * 39,
        ):
            with self.subTest(login=login):
                Path(self.output).unlink(missing_ok=True)
                proc = self.check(AI_REVIEW_BOT_LOGIN=login)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.github_output(), {"skip": "false"})

    def test_a_malformed_bot_login_fails_before_any_output(self):
        for login in (
            "@ci-bot",
            "my app[bot]",
            "My-App[bot]",
            "-bot",
            "bot-",
            "a--b",
            "x" * 40,
            "caf\u00e9",
            "app[bot]x",
            "a\nb",
        ):
            with self.subTest(login=login):
                Path(self.output).unlink(missing_ok=True)
                proc = self.check(AI_REVIEW_BOT_LOGIN=login)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("::error::bot_login must be", proc.stdout)
                self.assertEqual(self.github_output(), {})
                # One line: the value cannot start a workflow command of its own.
                self.assertEqual(len(proc.stdout.splitlines()), 1, proc.stdout)

    def test_bot_login_is_checked_even_when_the_run_skips(self):
        proc = self.check(AI_REVIEW_BOT_LOGIN="@ci-bot", OPENAI_API_KEY="")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(self.github_output(), {})

    def test_the_check_accepts_exactly_the_logins_review_py_accepts(self):
        logins = (
            "my-app[bot]",
            "my_app[bot]",
            "-app[bot]",
            "a" * 63 + "[bot]",
            "a" * 64 + "[bot]",
            "MyApp[bot]",
            "octocat",
            "Octo-Cat-1",
            "octo--cat",
            "octocat-",
            "a" * 39,
            "a" * 40,
            "octo.cat",
            "octo_cat",
            "\u00e9",
            "[bot]",
        )
        for login in logins:
            with self.subTest(login=login):
                try:
                    with patch.dict(os.environ, {"AI_REVIEW_BOT_LOGIN": login}):
                        review._github_configured_identity()
                    accepted = True
                except ValueError:
                    accepted = False
                Path(self.output).unlink(missing_ok=True)
                proc = self.check(AI_REVIEW_BOT_LOGIN=login)
                self.assertEqual(proc.returncode == 0, accepted, proc.stdout + proc.stderr)

    def test_the_check_validates_what_action_yml_passes_it(self):
        expression = step_env_value("Check the event and credentials", "AI_REVIEW_BOT_LOGIN")
        post = step_env_value("Post the review", "AI_REVIEW_BOT_LOGIN")
        # The caller's bot_login is what the post step uses when github_token is set.
        cases = (
            ({"github_token": "github_pat_x", "bot_login": "@ci-bot"}, "@ci-bot"),
            ({"github_token": "github_pat_x", "bot_login": "review-bot"}, "review-bot"),
            ({"bot_login": "@ci-bot"}, ""),
            ({"bot_login": "@ci-bot", "app_id": "1"}, ""),
            ({}, ""),
        )
        for inputs, want in cases:
            with self.subTest(inputs=inputs):
                login = evaluate_expression(expression, inputs, {})
                self.assertEqual(login, want)
                if inputs.get("github_token"):
                    self.assertEqual(evaluate_expression(post, inputs, {}), login)
                self.assertNotIn("github_pat", login)

    def test_an_unknown_harness_is_not_skipped_here(self):
        # The check step does not validate the harness: the review step rejects it loudly.
        proc = self.check(AI_REVIEW_HARNESS="bogus")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.github_output(), {"skip": "false"})


class PrepareTestCase(ScriptTestCase):
    """Runs the prepare step against a throwaway PR checkout and a stand-in action tree."""

    def setUp(self):
        super().setUp()
        # A stand-in for the action's own tree, which prepare copies into the workdir.
        self.action_path = os.path.join(self.tmp, "action")
        write(self.action_path, "skills/github-code-review/SKILL.md", "skill\n")
        write(self.action_path, ".claude-plugin/plugin.json", "{}\n")
        write(self.action_path, ".git/HEAD", "ref: refs/heads/main\n")
        write(self.action_path, ".ai-review/repo/inner.txt", "x\n")
        write(self.action_path, ".ai-review-head/inner.txt", "x\n")
        write(self.action_path, "gha-creds-x.json", "{}\n")
        write(self.action_path, "action/review-pr.sh", "#!/bin/sh\n")

    def make_pr(self) -> tuple[str, str, str]:
        """A checkout at the PR head, with the base branch moved on since the fork point."""
        repo, _fork = make_repo(self.tmp, {"a.txt": "one\n"}, branch="feature")
        head = commit(repo, {"feature.txt": "feature\n"})
        git(repo, "checkout", "-q", "main")
        base = commit(repo, {"main_only.txt": "main\n"})
        git(repo, "checkout", "-q", "--detach", head)
        return self.move_repo_into_place(repo), base, head

    def prepare(self, repo: str, base: str, head: str, **env: str):
        env.setdefault("GITHUB_ACTION_PATH", self.action_path)
        return self.run_script(
            "prepare", repo, AI_REVIEW_BASE_SHA=base, AI_REVIEW_HEAD_SHA=head, **env
        )


class PrepareTests(PrepareTestCase):
    def test_diff_starts_at_the_merge_base_not_the_base_tip(self):
        repo, base, head = self.make_pr()
        proc = self.prepare(repo, base, head)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        diff = Path(self.ai_dir, "pr.diff").read_text(encoding="utf-8")
        self.assertIn("+++ b/feature.txt", diff)
        self.assertIn("+feature", diff)
        self.assertNotIn("main_only.txt", diff)

    def test_workdir_layout(self):
        repo, base, head = self.make_pr()
        proc = self.prepare(repo, base, head)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(os.path.isdir(self.out_dir))
        self.assertEqual(os.listdir(self.out_dir), [])
        self.assertTrue(Path(self.ai_dir, "plugin/skills/github-code-review/SKILL.md").is_file())
        self.assertTrue(Path(self.ai_dir, "plugin/.claude-plugin/plugin.json").is_file())
        self.assertTrue(Path(self.repo_dir, "feature.txt").is_file())
        self.assertTrue(Path(self.repo_dir, "a.txt").is_file())

    def test_exported_repo_gets_a_fresh_git_at_the_head_and_keeps_the_files(self):
        # Not the checkout's .git: the container gets one built for it, at the PR head.
        repo, base, head = self.make_pr()
        proc = self.prepare(repo, base, head)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(Path(self.repo_dir, ".git").is_dir())
        self.assertFalse(Path(self.repo_dir, ".git").is_symlink())
        self.assertEqual(git(self.repo_dir, "rev-parse", "HEAD").stdout.decode().strip(), head)
        self.assertNotEqual(
            os.stat(Path(self.repo_dir, ".git")).st_ino, os.stat(Path(repo, ".git")).st_ino
        )
        self.assertEqual(Path(self.repo_dir, "a.txt").read_text(encoding="utf-8"), "one\n")

    def test_export_keeps_files_the_pr_marks_export_ignore(self):
        repo, base, head = self.make_pr()
        head = commit(repo, {".gitattributes": "secret.txt export-ignore\n", "secret.txt": "s\n"})
        proc = self.prepare(repo, base, head)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(Path(self.repo_dir, "secret.txt").read_text(encoding="utf-8"), "s\n")
        self.assertTrue(Path(self.repo_dir, ".gitattributes").is_file())

    def test_diff_shows_files_the_pr_marks_binary(self):
        repo, base, head = self.make_pr()
        head = commit(repo, {".gitattributes": "* -diff\n", "hidden.py": "evil()\n"})
        proc = self.prepare(repo, base, head)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        diff = Path(self.ai_dir, "pr.diff").read_text(encoding="utf-8")
        self.assertIn("+evil()", diff)
        self.assertNotIn("Binary files", diff)

    def test_diff_format_ignores_the_runner_git_config(self):
        repo, base, head = self.make_pr()
        git(repo, "config", "diff.noprefix", "true")
        git(repo, "config", "color.ui", "always")
        proc = self.prepare(repo, base, head)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        diff = Path(self.ai_dir, "pr.diff").read_text(encoding="utf-8")
        self.assertIn("+++ b/feature.txt", diff)
        self.assertNotIn("\x1b[", diff)

    def test_stale_export_is_replaced(self):
        repo, base, head = self.make_pr()
        write(self.repo_dir, "stale.txt", "old\n")
        proc = self.prepare(repo, base, head)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(Path(self.repo_dir, "stale.txt").exists())
        self.assertTrue(Path(self.repo_dir, "feature.txt").is_file())

    def test_plugin_copy_holds_only_the_plugin_and_the_skills(self):
        repo, base, head = self.make_pr()
        proc = self.prepare(repo, base, head)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        plugin = Path(self.ai_dir, "plugin")
        self.assertTrue((plugin / "skills/github-code-review/SKILL.md").is_file())
        self.assertTrue((plugin / ".claude-plugin/plugin.json").is_file())
        self.assertEqual(sorted(p.name for p in plugin.iterdir()), [".claude-plugin", "skills"])
        for stray in ("gha-creds-x.json", ".git", "action", ".ai-review", ".ai-review-head"):
            self.assertFalse((plugin / stray).exists(), stray)

    def test_a_tree_without_the_plugin_or_the_skills_fails_before_touching_the_workdir(self):
        for missing in (".claude-plugin", "skills"):
            with self.subTest(missing):
                repo, base, head = self.make_pr()
                shutil.rmtree(os.path.join(self.action_path, missing))
                proc = self.prepare(repo, base, head)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(f"{missing} is missing", proc.stdout)
                self.assertFalse(Path(self.ai_dir, "pr.diff").exists())
                shutil.rmtree(self.workspace, ignore_errors=True)
                write(self.action_path, "skills/github-code-review/SKILL.md", "skill\n")
                write(self.action_path, ".claude-plugin/plugin.json", "{}\n")

    def test_prepare_leaves_the_checkout_clean(self):
        repo, base, head = self.make_pr()
        self.prepare(repo, base, head)
        status = run(repo, "git", "status", "--porcelain", "--ignored", text=True).stdout
        self.assertEqual(status, "")

    def test_head_mismatch_fails(self):
        repo, base, _head = self.make_pr()
        proc = self.prepare(repo, base, base)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("::error::", proc.stdout)
        self.assertFalse(Path(self.ai_dir, "pr.diff").exists())

    def test_bad_sha_fails(self):
        repo, base, _head = self.make_pr()
        proc = self.prepare(repo, base, "HEAD")
        self.assertNotEqual(proc.returncode, 0)

    def test_stale_output_is_removed(self):
        repo, base, head = self.make_pr()
        write(self.out_dir, "ai-review-output.json", "{}")
        proc = self.prepare(repo, base, head)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(os.listdir(self.out_dir), [])

    def test_instructions_land_verbatim(self):
        repo, base, head = self.make_pr()
        text = 'Focus on:\n\n- "quotes", $HOME and `ticks`\n- trailing newline kept\n'
        proc = self.prepare(repo, base, head, AI_REVIEW_INSTRUCTIONS=text)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(Path(self.ai_dir, "instructions.md").read_text(encoding="utf-8"), text)

    def test_no_instructions_means_no_file(self):
        repo, base, head = self.make_pr()
        write(self.ai_dir, "instructions.md", "stale")
        self.prepare(repo, base, head, AI_REVIEW_INSTRUCTIONS="")
        self.assertFalse(Path(self.ai_dir, "instructions.md").exists())

    def test_org_rules_land_verbatim(self):
        repo, base, head = self.make_pr()
        text = 'tone_instructions: Be brief.\ncustom_checks:\n  - "quotes" and $HOME\n'
        write(self.tmp, "org-rules-src.yaml", text)
        proc = self.prepare(
            repo, base, head, AI_REVIEW_ORG_RULES=os.path.join(self.tmp, "org-rules-src.yaml")
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(Path(self.ai_dir, "org-rules.yaml").read_text(encoding="utf-8"), text)

    def test_org_rules_land_in_deep_mode_too(self):
        repo, base, head = self.make_pr()
        write(self.tmp, "org-rules-src.yaml", "x\n")
        proc = self.prepare(
            repo,
            base,
            head,
            AI_REVIEW_MODE="deep",
            AI_REVIEW_ORG_RULES=os.path.join(self.tmp, "org-rules-src.yaml"),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(Path(self.ai_dir, "org-rules.yaml").read_text(encoding="utf-8"), "x\n")

    def test_a_relative_org_rules_path_fails_the_step(self):
        # The PR checkout lives in the workspace, so a workspace-relative path could only
        # name PR-controlled content: the input must be absolute, outside the workspace.
        repo, base, head = self.make_pr()
        write(self.workspace, "org-rules-src.yaml", "inside\n")
        proc = self.prepare(repo, base, head, AI_REVIEW_ORG_RULES="org-rules-src.yaml")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(
            "org_review_rules must be an absolute path outside the workspace", proc.stdout
        )

        self.assertFalse(Path(self.ai_dir, "org-rules.yaml").exists())

    def test_a_missing_org_rules_file_fails_the_step(self):
        repo, base, head = self.make_pr()
        proc = self.prepare(
            repo, base, head, AI_REVIEW_ORG_RULES=os.path.join(self.tmp, "nope.yaml")
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("org_review_rules is not a regular file", proc.stdout)
        self.assertFalse(Path(self.ai_dir, "org-rules.yaml").exists())

    def test_an_org_rules_file_inside_the_checkout_fails_the_step(self):
        # The PR must not supply its own org rules through the caller's input.
        repo, base, head = self.make_pr()
        write(repo, "org-rules.yaml", "tone_instructions: injected\n")
        proc = self.prepare(
            repo, base, head, AI_REVIEW_ORG_RULES=os.path.join(repo, "org-rules.yaml")
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("org_review_rules must point outside the workspace", proc.stdout)
        self.assertFalse(Path(self.ai_dir, "org-rules.yaml").exists())

    def test_a_symlinked_workspace_still_contains_the_rules_check(self):
        # A workspace behind a symlink must not let a file inside it past the guard.
        repo, base, head = self.make_pr()
        real = os.path.join(self.tmp, "real-workspace")
        os.rename(self.workspace, real)
        os.symlink(real, self.workspace)
        write(real, "org-rules-src.yaml", "inside\n")
        proc = self.prepare(
            repo, base, head, AI_REVIEW_ORG_RULES=os.path.join(self.workspace, "org-rules-src.yaml")
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("org_review_rules must point outside the workspace", proc.stdout)
        self.assertFalse(Path(self.ai_dir, "org-rules.yaml").exists())

    def test_a_symlinked_org_rules_file_fails_the_step(self):
        repo, base, head = self.make_pr()
        write(self.tmp, "org-rules-src.yaml", "x\n")
        os.symlink(
            os.path.join(self.tmp, "org-rules-src.yaml"), os.path.join(self.tmp, "link.yaml")
        )
        proc = self.prepare(
            repo, base, head, AI_REVIEW_ORG_RULES=os.path.join(self.tmp, "link.yaml")
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("org_review_rules is not a regular file", proc.stdout)

    def test_no_org_rules_means_no_file(self):
        repo, base, head = self.make_pr()
        write(self.ai_dir, "org-rules.yaml", "stale")
        proc = self.prepare(repo, base, head, AI_REVIEW_ORG_RULES="")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(Path(self.ai_dir, "org-rules.yaml").exists())

    def test_oversized_org_rules_fail_the_step(self):
        repo, base, head = self.make_pr()
        write(self.tmp, "org-rules-src.yaml", b"x" * 102401)
        proc = self.prepare(
            repo, base, head, AI_REVIEW_ORG_RULES=os.path.join(self.tmp, "org-rules-src.yaml")
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("org_review_rules is", proc.stdout)
        self.assertIn("102400", proc.stdout)
        self.assertFalse(Path(self.ai_dir, "org-rules.yaml").exists())

    def test_org_rules_of_exactly_the_cap_are_accepted(self):
        # The guard is -le, so the cap itself is valid: a regression to -lt, or a wrong
        # MAX_RULES_BYTES, would reject a legitimate at-cap input.
        repo, base, head = self.make_pr()
        write(self.tmp, "org-rules-src.yaml", b"x" * 102400)
        proc = self.prepare(
            repo, base, head, AI_REVIEW_ORG_RULES=os.path.join(self.tmp, "org-rules-src.yaml")
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rules = os.path.join(self.ai_dir, "org-rules.yaml")
        self.assertEqual(os.path.getsize(rules), 102400)

    def test_whitespace_in_the_workspace_path_fails(self):
        repo, base, head = self.make_pr()
        self.workspace = os.path.join(self.tmp, "work space")
        proc = self.prepare(repo, base, head)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("whitespace", proc.stdout)

    def test_no_merge_base_fails_with_a_clear_error(self):
        repo, _base, head = self.make_pr()
        git(repo, "checkout", "-q", "--orphan", "unrelated")
        orphan = commit(repo, {"o.txt": "o\n"})
        git(repo, "checkout", "-q", "--detach", head)
        proc = self.prepare(repo, orphan, head)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("No merge base", proc.stdout)
        self.assertFalse(Path(self.ai_dir, "pr.diff").exists())

    def test_missing_or_relative_workspace_fails(self):
        repo, base, head = self.make_pr()
        for value in ("", "relative/ws"):
            with self.subTest(value):
                self.workspace = value
                proc = self.prepare(repo, base, head)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("::error::", proc.stdout)

    def test_missing_action_path_fails(self):
        repo, base, head = self.make_pr()
        proc = self.prepare(repo, base, head, GITHUB_ACTION_PATH="")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("GITHUB_ACTION_PATH is not set", proc.stdout)


# Stands in for uvx. The agent run (agentic-ci run) records what the script passed to FAKE_LOG,
# writes the OTEL log when FAKE_OTEL is set and, when asked, writes the review output where
# agentic-ci would leave it, under the workdir's out/. Only the agent runs through uvx: the usage
# totals and the MLflow export run in the agentic-ci image (see RUN_TOOL).
FAKE_UVX = (
    """
import json
import os
import sys
"""
    + WRITE_OTEL
    + """
args = sys.argv[1:]
env_keys = [
    "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN", "GH_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_URL", "UV_NO_CONFIG", "TMPDIR",
    "AGENT_ENABLED_PLUGINS", "GITHUB_WORKSPACE", "MLFLOW_TRACKING_URI", "MLFLOW_TRACKING_TOKEN",
    "REVIEW_TELEMETRY_PROJECT", "REVIEW_TELEMETRY_USERNAME", "REVIEW_TELEMETRY_TOKEN",
]
write_otel(os.environ)
record = {
    "argv": args,
    "env": {k: os.environ.get(k) for k in env_keys},
    "cwd": os.getcwd(),
}
with open(os.environ["FAKE_LOG"], "w", encoding="utf-8") as f:
    json.dump(record, f)
# What agentic-ci leaves in its temp directory: a resolved credential file.
if os.environ.get("TMPDIR"):
    with open(os.path.join(os.environ["TMPDIR"], "credentials.json"), "w", encoding="utf-8") as f:
        f.write("{}")
if os.environ.get("FAKE_WRITE") == "1":
    workdir = args[args.index("--workdir") + 1]
    with open(os.path.join(workdir, "out", "ai-review-output.json"), "w", encoding="utf-8") as f:
        f.write("{}")
"""
)


class ReviewTestCase(ScriptTestCase):
    """Runs the review step against a prepared workdir with fake uvx and podman."""

    BASE = "a" * 40
    HEAD = "b" * 40
    IMAGE = f"quay.io/aipcc/agentic-ci/codex-runner:{VERIFIED_AGENTIC_CI_VERSION}"
    VERSION = VERIFIED_AGENTIC_CI_VERSION

    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.tmp, "uvx.json")
        write(self.repo_dir, "src/a.py", "x = 1\n")
        write(self.ai_dir, "pr.diff", "diff\n")
        write(self.ai_dir, "plugin/skills/github-code-review/SKILL.md", "skill\n")
        os.makedirs(self.out_dir)
        write_executable(Path(self.bin, "uvx"), FAKE_UVX)

    def review(self, write_output: bool = True, **env: str):
        defaults = dict(
            FAKE_LOG=self.log,
            FAKE_WRITE="1" if write_output else "0",
            AI_REVIEW_BASE_SHA=self.BASE,
            AI_REVIEW_HEAD_SHA=self.HEAD,
            # The job environment carries the credential, as in a real run.
            OPENAI_API_KEY="sk-test",
            AI_REVIEW_IMAGE=self.IMAGE,
            AI_REVIEW_AGENTIC_CI_VERSION=self.VERSION,
            # These tests pin the podman argv; tests.test_github_action_backends covers openshell.
            AI_REVIEW_BACKEND="podman",
            GITHUB_TOKEN="ghs_secret",
            GH_TOKEN="gh_secret",
            ACTIONS_ID_TOKEN_REQUEST_TOKEN="oidc-token",
            ACTIONS_ID_TOKEN_REQUEST_URL="https://oidc.example",
        )
        defaults.update(env)
        return self.run_script("review", self.ai_dir, **defaults)

    def record(self) -> dict:
        return json.loads(Path(self.log).read_text(encoding="utf-8"))

    def expected_argv(
        self,
        instructions: bool = False,
        org_rules: bool = False,
        model: str | None = None,
        minutes: int = 20,
        harness: str = "codex",
        prompt: str | None = None,
    ) -> list[str]:
        if prompt is not None:
            tail = ["--", "--plugin-dir", "/workspace/plugin"] if harness == "claude-code" else []
        elif harness == "claude-code":
            prompt = (
                "/code-review-skills:github-code-review /workspace/repo /workspace/pr.diff "
                f"{self.BASE} {self.HEAD} /workspace/out/ai-review-output.json"
            )
            tail = ["--", "--plugin-dir", "/workspace/plugin"]
        else:
            prompt = (
                "Invoke the /code-review-skills:github-code-review skill with the arguments: "
                f"/workspace/repo /workspace/pr.diff {self.BASE} {self.HEAD} "
                "/workspace/out/ai-review-output.json"
            )
            tail = []
        if instructions:
            prompt += " /workspace/instructions.md"
        if org_rules:
            prompt += " /workspace/org-rules.yaml"
        argv = [
            "--from",
            f"agentic-ci=={self.VERSION}",
            "agentic-ci",
            "run",
            "--harness",
            harness,
            "--backend",
            "podman",
            "--workdir",
            self.ai_dir,
            "--image",
            self.IMAGE,
            "--timeout",
            str((minutes + 5) * 60),
            "--effort",
            script_constant("AGENT_EFFORT"),
        ]
        if model:
            argv += ["--model", model]
        return argv + [prompt] + tail

    def fake_timeout(self, status: int) -> None:
        """Put a `timeout` on PATH that records the agent run's arguments and exits with `status`.

        A `timeout ... podman pull` call runs the fake podman instead.
        """
        body = (
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            'if args[1] == "podman":\n'
            '    os.execvp("podman", args[1:])\n'
            'open(os.environ["FAKE_TIMEOUT_LOG"], "w").write(" ".join(args[:4]))\n'
            f"sys.exit({status})\n"
        )
        write_executable(Path(self.bin, "timeout"), body)


class ReviewTests(ReviewTestCase):
    def test_agent_runs_under_the_timeout(self):
        log = os.path.join(self.tmp, "timeout.log")
        self.fake_timeout(124)
        proc = self.review(FAKE_TIMEOUT_LOG=log, AI_REVIEW_TIMEOUT_MINUTES="7")
        self.assertEqual(Path(log).read_text(encoding="utf-8"), "-s INT --kill-after=60s 7m")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("did not finish within 7 minutes", proc.stdout)

    def test_a_killed_agent_is_not_reported_as_a_plain_timeout(self):
        self.fake_timeout(137)
        proc = self.review(
            FAKE_TIMEOUT_LOG=os.path.join(self.tmp, "timeout.log"), AI_REVIEW_TIMEOUT_MINUTES="7"
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("The review was killed (exit 137)", proc.stdout)
        self.assertIn("7 minute limit or the container ran out of memory", proc.stdout)
        self.assertNotIn("did not finish", proc.stdout)

    def test_agent_failure_status_passes_through_the_timeout(self):
        self.fake_timeout(3)
        proc = self.review(
            FAKE_TIMEOUT_LOG=os.path.join(self.tmp, "timeout.log"), AI_REVIEW_TIMEOUT_MINUTES="7"
        )
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)

    def test_timeout_must_be_a_positive_integer(self):
        for value in ("0", "-1", "1.5", "soon", "5m"):
            with self.subTest(value):
                proc = self.review(AI_REVIEW_TIMEOUT_MINUTES=value)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("timeout_minutes must be a positive integer", proc.stdout)
                self.assertFalse(os.path.exists(self.log))

    def test_container_timeout_follows_the_minutes(self):
        proc = self.review(AI_REVIEW_TIMEOUT_MINUTES="7")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.record()["argv"], self.expected_argv(minutes=7))

    def test_exact_argv(self):
        proc = self.review()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.record()["argv"], self.expected_argv())

    def test_instructions_file_is_the_last_prompt_word(self):
        write(self.ai_dir, "instructions.md", "Focus on tests\n")
        for harness in ("codex", "claude-code"):
            with self.subTest(harness=harness):
                Path(self.log).unlink(missing_ok=True)
                proc = self.review(AI_REVIEW_HARNESS=harness, ANTHROPIC_API_KEY="sk-ant")
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(
                    self.record()["argv"], self.expected_argv(instructions=True, harness=harness)
                )
                prompt = self.record()["argv"][self.record()["argv"].index("--effort") + 2]
                self.assertTrue(prompt.endswith("/workspace/instructions.md"), prompt)

    def test_org_rules_file_is_the_last_prompt_word(self):
        write(self.ai_dir, "org-rules.yaml", "tone_instructions: Be brief.\n")
        proc = self.review(AI_REVIEW_HARNESS="claude-code", ANTHROPIC_API_KEY="sk-ant")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(
            self.record()["argv"], self.expected_argv(harness="claude-code", org_rules=True)
        )

    def test_org_rules_follow_the_instructions_file(self):
        write(self.ai_dir, "instructions.md", "Focus on tests\n")
        write(self.ai_dir, "org-rules.yaml", "tone_instructions: Be brief.\n")
        proc = self.review(AI_REVIEW_HARNESS="claude-code", ANTHROPIC_API_KEY="sk-ant")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(
            self.record()["argv"],
            self.expected_argv(harness="claude-code", instructions=True, org_rules=True),
        )
        prompt = self.record()["argv"][self.record()["argv"].index("--effort") + 2]
        self.assertTrue(
            prompt.endswith("/workspace/instructions.md /workspace/org-rules.yaml"), prompt
        )

    def test_codex_does_not_get_the_org_rules_word(self):
        write(self.ai_dir, "org-rules.yaml", "tone_instructions: Be brief.\n")
        proc = self.review()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.record()["argv"], self.expected_argv())
        self.assertIn("::warning::org_review_rules is not passed to the codex harness", proc.stdout)

    def test_threads_file_is_the_last_prompt_word_for_claude_code(self):
        write(self.ai_dir, "org-rules.yaml", "tone_instructions: Be brief.\n")
        write(self.ai_dir, "threads.json", '{"version": 1, "threads": []}\n')
        proc = self.review(AI_REVIEW_HARNESS="claude-code", ANTHROPIC_API_KEY="sk-ant")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        prompt = self.record()["argv"][self.record()["argv"].index("--effort") + 2]
        self.assertTrue(
            prompt.endswith("/workspace/org-rules.yaml /workspace/threads.json"), prompt
        )

    def test_codex_and_a_symlinked_threads_file_do_not_get_the_threads_word(self):
        write(self.ai_dir, "threads.json", '{"version": 1, "threads": []}\n')
        proc = self.review()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.record()["argv"], self.expected_argv())
        self.assertIn("::warning::Prior review threads are not passed to the codex", proc.stdout)
        os.remove(os.path.join(self.ai_dir, "threads.json"))
        os.symlink(os.path.join(self.ai_dir, "pr.diff"), os.path.join(self.ai_dir, "threads.json"))
        proc = self.review(AI_REVIEW_HARNESS="claude-code", ANTHROPIC_API_KEY="sk-ant")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.record()["argv"], self.expected_argv(harness="claude-code"))

    def test_model_is_passed_when_set(self):
        self.review(AI_REVIEW_MODEL="some-model")
        self.assertEqual(self.record()["argv"], self.expected_argv(model="some-model"))

    def test_no_model_flag_when_unset(self):
        self.review(AI_REVIEW_MODEL="")
        self.assertNotIn("--model", self.record()["argv"])

    def test_agent_sees_the_key_but_no_write_token(self):
        self.review()
        env = self.record()["env"]
        self.assertEqual(env["OPENAI_API_KEY"], "sk-test")
        for var in (
            "GITHUB_TOKEN",
            "GH_TOKEN",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
            "ACTIONS_ID_TOKEN_REQUEST_URL",
        ):
            self.assertEqual(env[var], "", var)

    def test_the_key_is_not_on_the_command_line(self):
        self.review()
        self.assertNotIn("sk-test", " ".join(self.record()["argv"]))

    def test_uvx_runs_in_the_workdir_with_no_uv_config(self):
        self.review()
        record = self.record()
        self.assertEqual(record["cwd"], self.ai_dir)
        self.assertEqual(record["env"]["UV_NO_CONFIG"], "1")

    def test_fails_when_the_agent_writes_nothing(self):
        proc = self.review(write_output=False)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("::error::", proc.stdout)
        self.assertIn("produced no output", proc.stdout)

    def test_a_codex_run_without_output_points_at_the_image(self):
        for harness in ({}, {"AI_REVIEW_HARNESS": "codex"}):
            with self.subTest(harness=harness):
                proc = self.review(write_output=False, **harness)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                (line,) = [x for x in proc.stdout.splitlines() if x.startswith("::error::")]
                self.assertIn("produced no output", line)
                self.assertIn("must ship github-code-review:", line)
                self.assertNotIn("code-review-panel", line)
                self.assertIn("image input", line)
                self.assertIn("README", line)

    def test_a_claude_code_run_without_output_gets_no_image_hint(self):
        proc = self.review(write_output=False, AI_REVIEW_HARNESS="claude-code")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("produced no output", proc.stdout)
        self.assertNotIn("must ship", proc.stdout)

    def test_an_empty_output_file_fails(self):
        write(self.out_dir, "ai-review-output.json", "")
        proc = self.review(write_output=False)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)

    def test_agent_failure_fails_the_step_even_with_output(self):
        write_executable(Path(self.bin, "uvx"), FAKE_UVX + "\nsys.exit(3)\n")
        proc = self.review()
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertTrue(os.path.exists(self.out))

    def test_fails_without_a_diff(self):
        os.remove(os.path.join(self.ai_dir, "pr.diff"))
        proc = self.review()
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(os.path.exists(self.log))

    def test_fails_without_the_plugin_copy(self):
        shutil.rmtree(os.path.join(self.ai_dir, "plugin"))
        proc = self.review(
            AI_REVIEW_HARNESS="claude-code", ANTHROPIC_API_KEY="fake-anthropic-key-0000"
        )
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(os.path.exists(self.log))

    def test_codex_does_not_need_the_plugin_copy(self):
        # Codex loads the skill from its runner image, not from the action's copy.
        shutil.rmtree(os.path.join(self.ai_dir, "plugin"))
        proc = self.review(AI_REVIEW_HARNESS="codex", OPENAI_API_KEY="sk-oai")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(os.path.exists(self.log))

    def test_invalid_harness_is_rejected(self):
        for value in ("claude", "Claude-Code", "codex ", "opencode", "x;id"):
            with self.subTest(value):
                proc = self.review(AI_REVIEW_HARNESS=value)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("harness must be claude-code or codex", proc.stdout)
                self.assertFalse(os.path.exists(self.log))

    def test_codex_harness_argv_and_credentials(self):
        proc = self.review(AI_REVIEW_HARNESS="codex", OPENAI_API_KEY="sk-oai")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.record()["argv"], self.expected_argv(harness="codex"))
        self.assertEqual(self.record()["env"]["OPENAI_API_KEY"], "sk-oai")
        self.assertNotIn("sk-oai", " ".join(self.record()["argv"]))

    def test_claude_code_harness_argv_and_credentials(self):
        proc = self.review(AI_REVIEW_HARNESS="claude-code", ANTHROPIC_API_KEY="sk-ant")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.record()["argv"], self.expected_argv(harness="claude-code"))
        self.assertEqual(self.record()["env"]["ANTHROPIC_API_KEY"], "sk-ant")
        self.assertNotIn("sk-ant", " ".join(self.record()["argv"]))

    def test_an_empty_harness_is_codex(self):
        for harness in ({}, {"AI_REVIEW_HARNESS": ""}):
            with self.subTest(harness=harness):
                proc = self.review(**harness)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.record()["argv"], self.expected_argv(harness="codex"))

    def test_an_empty_image_picks_the_runner_image_of_the_harness(self):
        # The podman backend cannot run the sandbox images, so it keeps the runner family.
        for harness, image in (
            ("", f"quay.io/aipcc/agentic-ci/codex-runner:{VERIFIED_AGENTIC_CI_VERSION}"),
            ("codex", f"quay.io/aipcc/agentic-ci/codex-runner:{VERIFIED_AGENTIC_CI_VERSION}"),
            (
                "claude-code",
                f"quay.io/aipcc/agentic-ci/claude-runner:{VERIFIED_AGENTIC_CI_VERSION}",
            ),
        ):
            with self.subTest(harness=harness):
                Path(self.podman_log).unlink(missing_ok=True)
                proc = self.review(AI_REVIEW_IMAGE="", AI_REVIEW_HARNESS=harness)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.podman_calls(), [f"pull {image}"])
                argv = self.record()["argv"]
                self.assertEqual(argv[argv.index("--image") + 1], image)
                self.assertNotIn("sandbox", " ".join(argv))

    def test_invalid_image_is_rejected(self):
        for value in ("quay.io/x/y z:latest", "img\tname"):
            with self.subTest(value):
                proc = self.review(AI_REVIEW_IMAGE=value)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("image must", proc.stdout)
                self.assertFalse(os.path.exists(self.log))

    def test_invalid_agentic_ci_version_is_rejected(self):
        for value in ("", "latest", "--index-url", "0.5.15 --x", "0.5.15;id", "v0.5.15", "1.0 "):
            with self.subTest(value):
                proc = self.review(AI_REVIEW_AGENTIC_CI_VERSION=value)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("agentic_ci_version must be", proc.stdout)
                self.assertFalse(os.path.exists(self.log))

    def test_pep440_style_versions_are_accepted(self):
        for value in ("0.5.15", "1.0.0rc1", "2!1.0.post1", "1.0+local.1"):
            with self.subTest(value):
                self.VERSION = value
                proc = self.review()
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.record()["argv"][:2], ["--from", f"agentic-ci=={value}"])

    def test_image_is_pulled_before_the_run_and_nothing_else_calls_podman(self):
        proc = self.review()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.podman_calls(), [f"pull {self.IMAGE}"])

    def test_the_pull_does_not_count_against_the_agent_timeout(self):
        log = os.path.join(self.tmp, "timeout.log")
        self.fake_timeout(124)
        self.review(FAKE_TIMEOUT_LOG=log)
        self.assertEqual(self.podman_calls(), [f"pull {self.IMAGE}"])
        self.assertNotIn("podman", Path(log).read_text(encoding="utf-8"))

    def test_a_failed_pull_fails_before_the_agent_runs(self):
        proc = self.review(FAKE_PODMAN_STATUS="1")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(f"Could not pull the image {self.IMAGE}", proc.stdout)
        self.assertFalse(os.path.exists(self.log))

    def leftover_tmp_dirs(self) -> list[str]:
        return [n for n in os.listdir(self.runner_temp) if n.startswith("ai-review-tmp.")]

    def test_the_agent_runs_with_a_private_tmpdir_under_runner_temp(self):
        proc = self.review()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        tmpdir = self.record()["env"]["TMPDIR"]
        self.assertEqual(os.path.dirname(tmpdir), self.runner_temp)
        self.assertTrue(os.path.basename(tmpdir).startswith("ai-review-tmp."), tmpdir)

    def test_the_pull_does_not_use_the_private_tmpdir(self):
        self.review()
        pulled = Path(self.podman_log + ".tmpdir").read_text(encoding="utf-8").splitlines()
        self.assertEqual(pulled, [os.environ.get("TMPDIR", "")])
        self.assertNotEqual(pulled, [self.record()["env"]["TMPDIR"]])

    def test_the_tmpdir_is_gone_after_the_step(self):
        self.review()
        self.assertFalse(os.path.exists(self.record()["env"]["TMPDIR"]))
        self.assertEqual(self.leftover_tmp_dirs(), [])

    def test_the_tmpdir_is_gone_when_the_agent_fails(self):
        write_executable(Path(self.bin, "uvx"), FAKE_UVX + "\nsys.exit(3)\n")
        proc = self.review()
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        self.assertEqual(self.leftover_tmp_dirs(), [])

    def test_the_tmpdir_is_gone_when_the_agent_times_out(self):
        self.fake_timeout(124)
        proc = self.review(FAKE_TIMEOUT_LOG=os.path.join(self.tmp, "timeout.log"))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(self.leftover_tmp_dirs(), [])

    def test_the_tmpdir_is_gone_when_the_pull_fails(self):
        proc = self.review(FAKE_PODMAN_STATUS="1")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(self.leftover_tmp_dirs(), [])

    def test_missing_runner_temp_is_an_error(self):
        proc = self.review(RUNNER_TEMP="")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("RUNNER_TEMP is not set", proc.stdout)
        self.assertFalse(os.path.exists(self.log))
        self.assertEqual(self.podman_calls(), [])

    def test_a_local_image_is_not_pulled(self):
        proc = self.review(AI_REVIEW_IMAGE="localhost/codex-runner:dev")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.podman_calls(), [])
        self.assertIn("localhost/codex-runner:dev", self.record()["argv"])

    def test_a_registry_image_is_pulled(self):
        self.review(AI_REVIEW_IMAGE="quay.io/localhost/x:1")
        self.assertEqual(self.podman_calls(), ["pull quay.io/localhost/x:1"])

    def test_effort_is_passed_to_agentic_ci(self):
        self.review()
        argv = self.record()["argv"]
        self.assertEqual(argv[argv.index("--effort") + 1], script_constant("AGENT_EFFORT"))

    def test_whitespace_in_the_workspace_path_fails(self):
        self.workspace = os.path.join(self.tmp, "work space")
        proc = self.review()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("whitespace", proc.stdout)


FAKE_REVIEW_PY = """
import json
import os
import sys

keys = ["UV_NO_CONFIG", "UV_PYTHON", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0", "GIT_CONFIG_KEY_1", "GIT_CONFIG_VALUE_1", "GITHUB_TOKEN",
        "AGENT_TOOL", "AGENT_MODEL", "AGENT_REASONING_EFFORT"]
with open(os.environ["FAKE_LOG"], "w", encoding="utf-8") as f:
    json.dump(
        {
            "argv": sys.argv[1:],
            "env": {k: os.environ.get(k) for k in keys},
            "output": open(sys.argv[-1], encoding="utf-8").read(),
        },
        f,
    )
"""


class PostTests(ScriptTestCase):
    def setUp(self):
        super().setUp()
        repo, _base = make_repo(self.tmp, {"a.txt": "one\n", ".gitignore": "ignored.txt\n"})
        self.repo = self.move_repo_into_place(repo)
        self.action_path = os.path.join(self.tmp, "action")
        self.log = os.path.join(self.tmp, "review-py.json")
        write_fake_review_py(self.action_path, FAKE_REVIEW_PY)
        write(self.out_dir, "ai-review-output.json", '{"summary": "ok"}')

    def post(self, **env: str):
        return self.run_script(
            "post",
            self.repo,
            GITHUB_ACTION_PATH=self.action_path,
            FAKE_LOG=self.log,
            GITHUB_TOKEN="ghs_token",
            **env,
        )

    def assert_refused(self, proc) -> None:
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("::error::", proc.stdout)
        self.assertFalse(os.path.exists(self.log), "review.py ran despite the guard")

    def recorded(self) -> dict:
        return json.loads(Path(self.log).read_text(encoding="utf-8"))

    def test_output_is_posted_through_review_py_from_a_copy(self):
        proc = self.post()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        record = self.recorded()
        self.assertEqual(record["argv"][:3], ["post", "--platform", "github"])
        copy = record["argv"][-1]
        self.assertNotEqual(copy, self.out)
        self.assertTrue(copy.startswith(self.runner_temp + os.sep), copy)
        self.assertEqual(record["output"], '{"summary": "ok"}')
        env = record["env"]
        self.assertEqual(env["UV_NO_CONFIG"], "1")
        self.assertEqual(env["UV_PYTHON"], shutil.which("python3"))
        self.assertEqual(env["GITHUB_TOKEN"], "ghs_token")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        overrides = {
            env["GIT_CONFIG_KEY_0"]: env["GIT_CONFIG_VALUE_0"],
            env["GIT_CONFIG_KEY_1"]: env["GIT_CONFIG_VALUE_1"],
        }
        self.assertEqual(overrides, {"core.fsmonitor": "false", "core.hooksPath": "/dev/null"})

    def test_footer_env_reaches_review_py(self):
        proc = self.post(AGENT_MODEL="some-model")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        env = self.recorded()["env"]
        self.assertEqual(env["AGENT_TOOL"], "codex")
        self.assertEqual(env["AGENT_MODEL"], "some-model")
        self.assertEqual(env["AGENT_REASONING_EFFORT"], script_constant("AGENT_EFFORT"))

    def test_the_footer_names_the_harness(self):
        for harness, tool in (("codex", "codex"), ("claude-code", "claude-code"), ("", "codex")):
            with self.subTest(harness=harness):
                proc = self.post(AI_REVIEW_HARNESS=harness)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(self.recorded()["env"]["AGENT_TOOL"], tool)

    def test_an_already_dirty_checkout_still_posts(self):
        write(self.repo, "a.txt", "normalized differently\n")
        write(self.repo, "dropped.txt", "x\n")
        write(self.repo, "ignored.txt", "x\n")
        proc = self.post()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_symlinked_output_is_refused(self):
        target = os.path.join(self.tmp, "elsewhere.json")
        Path(target).write_text('{"summary": "other"}', encoding="utf-8")
        os.remove(self.out)
        os.symlink(target, self.out)
        self.assert_refused(self.post())

    def test_symlinked_out_dir_is_refused(self):
        moved = os.path.join(self.tmp, "moved_out")
        os.rename(self.out_dir, moved)
        os.symlink(moved, self.out_dir)
        self.assert_refused(self.post())

    def test_output_that_is_not_a_regular_file_is_refused(self):
        os.remove(self.out)
        os.mkdir(self.out)
        self.assert_refused(self.post())

    def test_oversized_output_is_refused(self):
        Path(self.out).write_bytes(b"x" * (1024 * 1024 + 1))
        self.assert_refused(self.post())

    def test_output_of_exactly_one_mib_is_posted(self):
        Path(self.out).write_bytes(b"x" * (1024 * 1024))
        proc = self.post()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(self.recorded()["output"]), 1024 * 1024)

    def test_missing_output_is_refused(self):
        os.remove(self.out)
        self.assert_refused(self.post())

    def test_empty_output_is_refused(self):
        Path(self.out).write_text("", encoding="utf-8")
        self.assert_refused(self.post())

    def test_missing_runner_temp_is_refused(self):
        self.assert_refused(self.post(RUNNER_TEMP=""))

    def test_review_py_failure_fails_the_step(self):
        write_fake_review_py(self.action_path, FAKE_REVIEW_PY + "\nsys.exit(1)\n")
        proc = self.post()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertTrue(os.path.exists(self.log))

    def test_non_executable_poster_is_refused(self):
        Path(self.action_path, REVIEW_PY_REL).chmod(0o644)
        self.assert_refused(self.post())

    def test_a_missing_or_linked_lock_is_refused(self):
        lock = Path(self.action_path, REVIEW_PY_REL + ".lock")
        lock.unlink()
        self.assert_refused(self.post())
        lock.symlink_to(Path(self.action_path, REVIEW_PY_REL))
        self.assert_refused(self.post())


class ReviewPyLockTests(unittest.TestCase):
    """review.py resolves its dependencies from its lock in steps that hold a token."""

    def test_every_review_py_call_requires_the_lock(self):
        calls = [
            line
            for line in SCRIPT.read_text(encoding="utf-8").splitlines()
            if "UV_PYTHON=" in line and not line.lstrip().startswith("#")
        ]
        self.assertEqual(len(calls), 4, calls)
        for line in calls:
            with self.subTest(line):
                self.assertIn("UV_NO_CONFIG=1 UV_LOCKED=1", line)

    @unittest.skipUnless(HAVE_UV, "uv is not installed")
    def test_the_lock_matches_review_py(self):
        proc = subprocess.run(
            ["uv", "lock", "--script", str(REPO_ROOT / REVIEW_PY_REL), "--check", "--offline"],
            env={**os.environ, "UV_NO_CONFIG": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class WorkdirGuardTests(ScriptTestCase):
    """A committed .ai-review or .ai-review-head link must not redirect a delete or a mount."""

    ENV = dict(
        AI_REVIEW_EVENT="pull_request",
        GITHUB_REPOSITORY="o/r",
        AI_REVIEW_HEAD_REPO="o/r",
        ANTHROPIC_API_KEY="sk-test",
        AI_REVIEW_BASE_SHA="a" * 40,
        AI_REVIEW_HEAD_SHA="b" * 40,
        AI_REVIEW_IMAGE="quay.io/x/y:latest",
        AI_REVIEW_AGENTIC_CI_VERSION=VERIFIED_AGENTIC_CI_VERSION,
        GITHUB_ACTION_PATH="/nonexistent",
    )

    def setUp(self):
        super().setUp()
        os.makedirs(self.workspace)
        self.target = tempfile.mkdtemp(dir=self.tmp)
        for rel in ("out/x", "plugin/x", "repo/x", "pr.diff", "precious.txt"):
            write(self.target, rel, "x\n")

    def assert_target_untouched(self) -> None:
        for rel in ("out/x", "plugin/x", "repo/x", "pr.diff", "precious.txt"):
            self.assertTrue(os.path.exists(os.path.join(self.target, rel)), rel)

    def test_a_symlink_at_either_path_is_refused_by_every_step(self):
        for link in (self.ai_dir, self.head_dir):
            for command in ("check", "prepare", "review", "post"):
                with self.subTest(link=os.path.basename(link), command=command):
                    os.symlink(self.target, link)
                    self.addCleanup(lambda p=link: os.path.islink(p) and os.remove(p))
                    proc = self.run_script(command, self.tmp, **self.ENV)
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertIn("::error::", proc.stdout)
                    self.assertIn("symlink", proc.stdout)
                    self.assert_target_untouched()
                    os.remove(link)

    def test_a_file_at_the_workdir_path_is_refused_by_every_step(self):
        Path(self.ai_dir).write_text("x\n", encoding="utf-8")
        for command in ("check", "prepare", "review", "post"):
            with self.subTest(command=command):
                proc = self.run_script(command, self.tmp, **self.ENV)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn("::error::", proc.stdout)
                self.assertIn("not a directory", proc.stdout)


class CleanupTests(ScriptTestCase):
    def setUp(self):
        super().setUp()
        self.action_path = os.path.join(self.tmp, "action")
        write(self.ai_dir, "repo/sub/file.txt", "x\n")
        write(self.ai_dir, "out/ai-review-output.json", "{}")
        write(self.head_dir, ".git/HEAD", "x\n")
        write(self.workspace, "keep.txt", "x\n")
        write(self.workspace, ".ai-review-other/file.txt", "x\n")
        write(self.action_path, "action/review-pr.sh", "x\n")

    def cleanup(self, **env: str):
        return self.run_script("cleanup", self.tmp, GITHUB_ACTION_PATH=self.action_path, **env)

    def test_removes_only_the_workdir_and_the_checkout(self):
        proc = self.cleanup()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(self.ai_dir))
        self.assertFalse(os.path.exists(self.head_dir))
        self.assertTrue(os.path.exists(os.path.join(self.workspace, "keep.txt")))
        self.assertTrue(os.path.exists(os.path.join(self.workspace, ".ai-review-other")))
        self.assertTrue(os.path.exists(os.path.join(self.action_path, "action/review-pr.sh")))

    def test_removes_leftover_private_tmpdirs_under_runner_temp_and_nothing_else(self):
        write(self.runner_temp, "ai-review-tmp.AbC123/credentials.json", "{}")
        write(self.runner_temp, "ai-review-tmp.XyZ789/credentials.json", "{}")
        write(self.runner_temp, "other/file.txt", "x\n")
        write(self.runner_temp, "ai-review-postx/file.txt", "x\n")
        proc = self.cleanup()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(sorted(os.listdir(self.runner_temp)), ["ai-review-postx", "other"])

    def test_removes_the_post_steps_copies_of_the_review_output(self):
        write(self.runner_temp, "ai-review-post.Q1/ai-review-output.json", "{}")
        write(self.runner_temp, "ai-review-post.Q1/posted", "")
        write(self.runner_temp, "ai-review-post.R2/ai-review-output.json", "{}")
        write(self.runner_temp, "other/file.txt", "x\n")
        proc = self.cleanup()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(os.listdir(self.runner_temp), ["other"])

    def test_removes_a_cancelled_threads_steps_snapshot_directory(self):
        write(self.runner_temp, "ai-review-threads.Q1/threads.json", "{}")
        write(self.runner_temp, "other/file.txt", "x\n")
        proc = self.cleanup()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(os.listdir(self.runner_temp), ["other"])

    def test_a_symlinked_post_copy_is_not_followed(self):
        target = tempfile.mkdtemp(dir=self.tmp)
        write(target, "precious.txt", "x\n")
        link = os.path.join(self.runner_temp, "ai-review-post.Link01")
        os.symlink(target, link)
        self.assertEqual(self.cleanup().returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(target, "precious.txt")))
        self.assertTrue(os.path.islink(link))

    def test_a_failed_removal_still_removes_the_private_tmpdirs_and_fails_at_the_end(self):
        write(self.ai_dir, "out/locked/file.txt", "x\n")
        write(self.runner_temp, "ai-review-tmp.AbC123/credentials.json", "{}")
        locked = os.path.join(self.ai_dir, "out/locked")
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o755)
        if os.access(locked, os.R_OK):
            self.skipTest("running as root: a mode-000 directory does not block the removal")
        proc = self.cleanup()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("::error::", proc.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.runner_temp, "ai-review-tmp.AbC123")))

    def test_a_symlinked_private_tmpdir_is_not_followed(self):
        target = tempfile.mkdtemp(dir=self.tmp)
        write(target, "precious.txt", "x\n")
        link = os.path.join(self.runner_temp, "ai-review-tmp.Link01")
        os.symlink(target, link)
        self.assertEqual(self.cleanup().returncode, 0)
        self.assertTrue(os.path.exists(os.path.join(target, "precious.txt")))

    def test_cleanup_without_runner_temp_still_removes_the_workdirs(self):
        proc = self.cleanup(RUNNER_TEMP="")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(self.ai_dir))

    def test_missing_workdir_is_fine(self):
        shutil.rmtree(self.ai_dir)
        self.assertEqual(self.cleanup().returncode, 0)

    def test_cleanup_removes_only_containers_that_mount_the_workdir(self):
        containers = {"c1": [self.ai_dir], "c2": ["/elsewhere"], "c3": ["/x", self.ai_dir]}
        proc = self.cleanup(FAKE_PODMAN_CONTAINERS=json.dumps(containers))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        removed = [c for c in self.podman_calls() if c.startswith("rm ")]
        self.assertEqual(removed, ["rm -f c1", "rm -f c3"])

    def test_cleanup_without_containers_only_lists_them(self):
        proc = self.cleanup()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        # One listing by the workdir label (the tool containers), one by name (the agent's).
        self.assertEqual([c.split()[0] for c in self.podman_calls()], ["ps", "ps"])

    def test_a_failed_container_removal_still_removes_the_workdirs_and_fails(self):
        proc = self.cleanup(
            FAKE_PODMAN_CONTAINERS=json.dumps({"c1": [self.ai_dir]}), FAKE_PODMAN_RM_STATUS="1"
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(self.ai_dir))

    def test_cleanup_without_podman_still_removes_the_workdirs(self):
        # Only the tools cleanup needs, so a podman installed on the host stays out of reach.
        tools = os.path.join(self.tmp, "tools")
        os.makedirs(tools)
        for tool in ("bash", "rm"):
            os.symlink(shutil.which(tool), os.path.join(tools, tool))
        proc = self.cleanup(PATH=tools)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(self.ai_dir))

    def test_a_symlink_is_not_followed(self):
        for path in (self.ai_dir, self.head_dir):
            with self.subTest(path=path):
                target = tempfile.mkdtemp(dir=self.tmp)
                write(target, "precious.txt", "x\n")
                shutil.rmtree(path, ignore_errors=True)
                os.symlink(target, path)
                self.assertEqual(self.cleanup().returncode, 0)
                self.assertTrue(os.path.exists(os.path.join(target, "precious.txt")))
                self.assertTrue(os.path.islink(path))
                os.remove(path)

    def test_missing_workspace_fails(self):
        proc = self.cleanup(GITHUB_WORKSPACE="")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
