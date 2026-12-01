import json
from worker.jobs.fixture import run
result = run(total_ticks=500, persist_every=1, work_per_tick=10, sleep_per_tick=.02, progress_path='/opt/job_workspace/progress.json')
print('RESULT=' + json.dumps(result, sort_keys=True), flush=True)
