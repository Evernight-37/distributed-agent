"""Read displayable execution metadata from receiver results."""

import json
import time

from agent_harness.native_approvals import LIVE_JOB, SAME_JOB
from agent_harness.usage import execution_telemetry


TASK_WAIT_REASON = f"""
    CASE
        WHEN task.state NOT IN ('starting','running') OR task.cancel_requested
            OR project.archived_at IS NOT NULL
            OR job.state NOT IN ('claimed','running') OR job.cancel_requested THEN NULL
        ELSE coalesce((
            SELECT CASE r.state WHEN 'pending' THEN 'machine_approval' ELSE 'approval_delivery' END
            FROM native_approvals r
            WHERE r.job_id=job.id AND r.source_task_id=task.id AND r.project_id=task.project_id
                AND (r.state='pending' OR (r.state='approved' AND r.delivery IN ('waiting','issued')))
                AND r.expires_at>?
                AND EXISTS (SELECT 1 {LIVE_JOB} AND {SAME_JOB})
            ORDER BY r.state='pending' DESC
            LIMIT 1
        ), CASE WHEN (CASE WHEN json_valid(job.result) THEN json_extract(job.result,'$.local_status') END)
                = 'workspace_busy' THEN 'workspace_busy' END)
    END
"""


def run_details(result):
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return {}
    if not isinstance(result, dict):
        return {}
    details = execution_telemetry(result)
    for key in ("requested_model", "effective_model", "reasoning_effort", "effective_reasoning_effort"):
        value = result.get(key)
        if isinstance(value, str) and 0 < len(value) <= 120:
            details[key] = value
    if "effective_reasoning_effort" in result and result["effective_reasoning_effort"] is None:
        details["effective_reasoning_effort"] = None
    return details


def task_run_fields(db, task):
    """Project safe presentation fields for a task the caller can already see."""
    if not task["job"]:
        return {"run_details": {}}
    row = db.execute(
        f"""
        SELECT job.result, {TASK_WAIT_REASON} AS wait_reason
        FROM tasks task
        JOIN pull_jobs job ON job.id=task.job AND job.agent_id=task.agent_id AND job.kind='task'
        JOIN projects project ON project.id=task.project_id
        WHERE task.id=?
        """,
        (time.time(), task["id"]),
    ).fetchone()
    fields = {"run_details": run_details(row["result"]) if row else {}}
    if row and row["wait_reason"]:
        fields["wait_reason"] = row["wait_reason"]
    return fields
