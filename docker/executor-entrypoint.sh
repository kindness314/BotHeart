#!/bin/sh
set -eu
# Must run before Python creates threads. Delegate only inside this application container.
python - <<'PY'
from pathlib import Path
root = Path('/sys/fs/cgroup')
if (root / 'cgroup.type').read_text().strip() != 'domain':
    raise SystemExit('executor requires a fresh domain cgroup; do not share the QQ/DinD container')
manager = root / 'executor-manager'
manager.mkdir(exist_ok=True)
for pid in (root / 'cgroup.procs').read_text().split():
    try:
        (manager / 'cgroup.procs').write_text(pid)
    except ProcessLookupError:
        pass
(root / 'cgroup.subtree_control').write_text('+cpu +memory +pids')
tasks = root / 'botheart-tasks'
tasks.mkdir(exist_ok=True)
(tasks / 'cgroup.subtree_control').write_text('+cpu +memory +pids')
PY
exec python -m uvicorn botheart.sandbox.executor:app --host 0.0.0.0 --port 8099 --no-access-log --timeout-graceful-shutdown 5
