"""Count what is written by hand to offer an act at the agents' door and
at the command line. Fixed on 14/12/2026, before any of it changed, so
the trial ("describe an act once, use it at every door") is judged by a
measure it did not choose afterwards.

Blank lines and comment-only lines are left out; docstrings and help text
are counted, because someone writes them. Reads are not counted: only
what exists to offer an act.

    uv run python scripts/count_act_lines.py [--host <path to the host>]...

Four figures, never added together silently:
- application: Python in this repository that offers an act;
- contracts: the act descriptions (src/glasshouse/acts/*.toml);
- reusable: the files of the shared host named with --host;
- generated: the Morpholog client, which nobody writes.
"""

from __future__ import annotations

import ast
import sys
from itertools import pairwise
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "src" / "glasshouse"

# What offers an act today. A name that is gone counts nothing; anything
# new the trial adds must be listed in ADDED, whole.
COUNTED = {
    "agents.py": [
        "_Given",
        "_tools",
        "ProposalOutcome",
        "WouldBe",
        "_capture",
        "_mandated",
        "offset_instant",
        "_outcome",
        "explain_trade",
        "propose_trade",
        "trade_under_mandate",
        "explain_trade_under_mandate",
        "propose_mandate",
        "approve_mandate",
        "suspend_mandate",
        "record_agent_model",
        "approve_agent_model",
        "place_instruction",
        "cancel_instruction",
        "lapse_overdue_instructions",
        "approve_instruction",
        "reject_instruction",
    ],
    "cli.py": [
        "_already_recorded",
        "_facts",
        "_offer_act",
        "_committed_or_exit",
        "_readable",
        "_iso_date",
        "set_limit_command",
        "declare_agent_command",
        "propose_mandate_command",
        "approve_mandate_command",
        "suspend_mandate_command",
        "record_agent_model_command",
        "approve_agent_model_command",
        "roll_business_date_command",
        "record_fill_command",
        "answer_breach_command",
        "lapse_instructions_command",
    ],
    "api/fills.py": ["fill_request"],
    "api/instructions.py": ["place_request"],
}
ADDED = ["acts/__init__.py"]


def written(lines: list[str]) -> int:
    return sum(1 for line in lines if line.strip() and not line.strip().startswith("#"))


def named(path: Path, names: list[str]) -> dict[str, int]:
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    found = {}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef | ast.ClassDef) and node.name in names:
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            found[node.name] = written(lines[first - 1 : node.end_lineno])
    return found


def whole(paths: list[Path]) -> int:
    return sum(written(path.read_text(encoding="utf-8").splitlines()) for path in paths)


def main(arguments: list[str]) -> None:
    hosts = [Path(a) for flag, a in pairwise(arguments) if flag == "--host"]
    application = 0
    for name, names in COUNTED.items():
        found = named(ROOT / name, names)
        application += sum(found.values())
        print(f"  {name}: {sum(found.values())} in {len(found)} of {len(names)}")
    application += whole([ROOT / name for name in ADDED])
    print(f"application {application}")
    print(f"contracts   {whole(sorted((ROOT / 'acts').glob('*.toml')))}")
    print(f"reusable    {whole(hosts)}")
    print(f"generated   {whole(sorted((ROOT / 'commit' / 'morpholog_client').glob('*.py')))}")


if __name__ == "__main__":
    main(sys.argv[1:])
