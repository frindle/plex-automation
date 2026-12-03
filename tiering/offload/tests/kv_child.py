"""One writer process for test_runner_kv.py: usage kv_child.py DB KEY TAG N. Writes N entries named TAG-i through
the runner's own helper for KEY (flagged, l_gone_since, nzb_miss, local_damaged)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))
from tiering.offload import runner  # noqa: E402
from tiering.offload import state as st  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from kv_writers import write_one  # noqa: E402

db_path, key, tag, n = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
db = st.open_db(db_path)
rn = runner.Runner(runner.Config(db=db_path, apply=True, tierfs_mount="/tfs", manifests="/tmp", stub_roots="/tmp",
                                 alerts="/tmp/kv-alerts.jsonl", window=runner.parse_window("02:00-06:00")),
                   runner.Deps(st, None, None, None, None))
for i in range(n):
    write_one(rn, db, key, f"{tag}-{i}")
