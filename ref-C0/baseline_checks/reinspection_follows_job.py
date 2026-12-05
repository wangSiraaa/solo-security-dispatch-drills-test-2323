"""A job's slip carries the reinspection and take receipts of that same run."""

# A file invocation uses this checkout, just like the module entry point.
if not __package__:
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from drill_dispatch.inspector import query_job

jobs = "drill_dispatch/runtime/prod/jobs"
early = query_job(jobs, "JOB-P1")["slip"]["based_on_receipts"]
late = query_job(jobs, "JOB-P3")["slip"]["based_on_receipts"]
assert late == ["prod-vault-main-take-000004", "prod-reinspect-1-check-000003"]
assert set(early).isdisjoint(late)
print("The later formal slip refers to its own distinct take and reinspection.")
