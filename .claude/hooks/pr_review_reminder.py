"""PostToolUse/Bash|PowerShell hook: after `gh pr create`, tell the agent to run the pr-review skill.

Filters on `tool_input.command` **only**. The PostToolUse payload also carries
`tool_response` — the command's stdout — so a whole-payload `grep` fires on any command
whose *output* mentions the phrase. This repo documents its own hook, so that means
`git log`, `git show` and `grep` during a review session: precisely when the reminder is
most likely to be believed, and precisely when it is wrong. A reminder that cries wolf gets
ignored, which is the failure this hook exists to avoid.

Reading the payload here (rather than in a shell one-liner) also means the message is a
plain Python string: no shell quoting, so an apostrophe in it can no longer kill the hook.
"""

import json
import re
import sys

# Anchored to a command boundary, not a substring: the phrase is quoted in commit messages, grep
# patterns and docs about this hook, and `git commit -F -` puts all of that *in* tool_input.command.
# Observed: the substring form fired on the commit that introduced this file.
#
# The boundary class is deliberately NARROWER than the set of shell metacharacters, and the test for
# admitting a character is not "can it separate commands" but "does this repo write it next to the
# phrase more often than it runs it there". Two failed that test and were reverted:
#   `  — the markdown code-span delimiter, so every grep/sed/commit quoting the documented form fired
#   (  — the permission-pattern delimiter, `Bash(gh pr create:*)`, which the skill tells reviewers to
#        go and grep for; it also matches a plain prose parenthetical
# Both were added to catch command substitution and subshells, shapes this repo never uses to open a
# PR. When changing this regex, sweep the NEGATIVE direction too: a sweep of invocation shapes alone
# cannot see a false-positive regression, which is how the backtick shipped.
#
# `{` IS admitted (local-model-router): the PowerShell tool's documented chaining idiom is
# `git push; if ($?) { gh pr create }`, and that tool is also matched in settings.json.
#
# So: silent on `$(…)`, backticks, `( … )`, `bash -c "…"`, `nohup`/`env` prefixes, a `then`
# or other keyword prefix, `/usr/bin/gh`, `gh.exe`, `xargs`. A false negative costs one missed
# reminder; a false positive costs the hook's credibility, which is the only thing it has.
#
# One false positive survives and is accepted: a command that *quotes* a chained invocation, as in a
# commit message about this hook, still fires — the boundary is really there in the text. In practice
# that means editing or testing this hook, which is where the noise is cheapest.
#
# Rejected tightening: also require a pull-request URL in `tool_response`. Conjoining the two fields
# would kill that residual, but it makes the reminder depend on the payload shape and on `gh`'s output
# format, and it fails to SILENT if either changes — trading a visible false positive for the failure
# nothing downstream notices. (Different proposal from matching *on* `tool_response`, which is the
# original defect described in the docstring.)
INVOCATION = re.compile(r"(?:^|[\n;&|{])\s*(?:\w+=\S*\s+)*gh\s+pr\s+create\b")

REMINDER = (
    "A pull request was just created. Invoke the `pr-review` skill now (Skill tool, "
    "skill: pr-review) before merging it or reporting it as done: it spawns a "
    "clean-context sub-agent to review the diff and writes the findings to docs/. "
    "Rounds repeat until one finds nothing needing a change (see the skill). The author "
    "of a change cannot review it — that's the whole point — so don't skip this and "
    "don't substitute your own re-read of the diff."
)

try:
    # The match belongs inside the guard: a present-but-non-string `command` is exactly the
    # "shape we don't recognise" case, and with no `|| true` in the wrapper an uncaught TypeError
    # would surface on every Bash call in every session.
    fired = INVOCATION.search(json.load(sys.stdin)["tool_input"]["command"])
except Exception:  # empty stdin, non-JSON, or a payload shape we don't recognise
    sys.exit(0)

if fired:
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": REMINDER,
            }
        },
        sys.stdout,
    )
