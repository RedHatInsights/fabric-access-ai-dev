#!/bin/sh
set -eu

# The local runtime proxy owns vendor credentials. Use its internal Git and
# executor listeners from the private workspace created for this dispatch.
git config --global 'url.http://runtime-proxy:8447/github.com/.insteadOf' 'https://github.com/'
if [ "${LOCAL_GITLAB_ENABLED:-}" = true ]; then
    git config --global 'url.http://runtime-proxy:8447/gitlab.cee.redhat.com/.insteadOf' 'https://gitlab.cee.redhat.com/'
fi

# Use the copy of the mounted catalog in the approved workspace.
catalog_file="$REHOR_SCRIPT_DIR/$BOT_CONFIG_PATH/shared-agents.yaml"
export AGENTS_CONFIG_PATH="$catalog_file"
workflow_dir="$REHOR_SCRIPT_DIR/$BOT_CONFIG_PATH/agent/workflows/project-coordinator"
PYTHONPATH="$workflow_dir${PYTHONPATH:+:$PYTHONPATH}" python3 - "$catalog_file" <<'PYTHON'
import os
import sys
from pathlib import Path

import yaml

from fabric_agent_catalog import CatalogError, load_catalog

try:
    catalog = load_catalog()
except CatalogError as error:
    raise SystemExit(f"Cannot load the shared agent catalog: {error}") from None
catalog["agents"]["rbac-project-coordinator"]["trigger"]["jira"]["labels"] = [os.environ["BOT_LABEL"]]
Path(sys.argv[1]).write_text(yaml.safe_dump(catalog, sort_keys=False), encoding="utf-8")
PYTHON
exec /usr/local/bin/node coordinator/dist/cli.js --once
