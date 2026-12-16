"""Make mcp-atlassian read every page of Jira issue comments."""

from importlib.util import find_spec
from pathlib import Path


ORIGINAL = '''        if comment_limit is None or comment_limit > 0:
            try:
                response = self.jira.issue_get_comments(issue_key)
                if not isinstance(response, dict):
                    msg = f"Unexpected return value type from `jira.issue_get_comments`: {type(response)}"
                    logger.error(msg)
                    raise TypeError(msg)

                comments = response["comments"]

                # Jira returns comments oldest-first; keep the newest comments.
                if comment_limit is not None:
                    comments = comments[-comment_limit:]

                return comments
            except Exception as e:
                logger.warning(f"Error getting comments for {issue_key}: {str(e)}")
                return []
        return []
'''

PAGINATED = '''        if comment_limit is not None and comment_limit <= 0:
            return []
        comments = []
        while True:
            start_at = len(comments)
            response = self.jira.get(
                f"rest/api/2/issue/{issue_key}/comment",
                params={"startAt": start_at, "maxResults": 100},
            )
            if not isinstance(response, dict) or response.get("startAt") != start_at:
                raise ValueError(f"Invalid Jira comment page for {issue_key}")
            page = response.get("comments")
            total = response.get("total")
            if not isinstance(page, list) or type(total) is not int or total < start_at + len(page):
                raise ValueError(f"Invalid Jira comment count for {issue_key}")
            comments.extend(page)
            if len(comments) == total:
                break
            if not page:
                raise ValueError(f"Incomplete Jira comment history for {issue_key}")

        # Keep the latest comments for callers that explicitly requested a limit.
        return comments if comment_limit is None else comments[-comment_limit:]
'''


def main() -> None:
    package = find_spec("mcp_atlassian")
    if package is None or package.origin is None:
        raise SystemExit("mcp-atlassian must be installed before patching Jira comment pagination")

    root = Path(package.origin).parent
    replace_once(root / "jira" / "issues.py", ORIGINAL, PAGINATED)
    tool = root / "servers" / "jira.py"
    replace_once(tool, "from typing import Annotated, Any\n", "from typing import Annotated, Any, Literal\n")
    replace_once(
        tool,
        '''    comment_limit: Annotated[
        int,
        Field(
            description="Maximum number of comments to include (0 or null for no comments)",
            default=10,
            ge=0,
            le=100,
        ),
    ] = 10,
''',
        '''    comment_limit: Annotated[
        Annotated[int, Field(ge=0, le=100)] | Literal["all"],
        Field(description="Maximum number of recent comments, 0 for none, or 'all' for the full history"),
    ] = 10,
''',
    )


def replace_once(path: Path, original: str, replacement: str) -> None:
    source = path.read_text(encoding="utf-8")
    if replacement in source:
        return
    if source.count(original) != 1:
        raise SystemExit(f"The mcp-atlassian Jira comments reader changed in {path.name}. Update the pagination patch.")
    path.write_text(source.replace(original, replacement, 1), encoding="utf-8")


if __name__ == "__main__":
    main()
