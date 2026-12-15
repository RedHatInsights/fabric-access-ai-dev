"""Preserve Unicode line separators as hard breaks inside Jira table cells."""

from importlib.util import find_spec
from pathlib import Path


def main() -> None:
    package = find_spec("mcp_atlassian")
    if package is None or package.origin is None:
        raise SystemExit("mcp-atlassian must be installed before patching its Jira converter")

    converter = Path(package.origin).parent / "models" / "jira" / "adf.py"
    source = converter.read_text(encoding="utf-8")
    original = "                        content = _parse_inline_formatting(cell_text, jira_base_url)\n"
    replacement = r'''                        content = []
                        for index, line in enumerate(cell_text.split("\u2028")):
                            if index:
                                content.append({"type": "hardBreak"})
                            content.extend(_parse_inline_formatting(line, jira_base_url))
'''
    if replacement in source:
        return
    if source.count(original) != 1:
        raise SystemExit("The mcp-atlassian Jira table parser changed. Update the local hard-break patch.")
    converter.write_text(source.replace(original, replacement, 1), encoding="utf-8")


if __name__ == "__main__":
    main()
