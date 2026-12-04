import { useId, useState } from "react";
import type { FormEvent } from "react";
import type { PlanSnapshot, PlanTaskItem, VerificationStatus } from "../../protocol/types";

export interface PlanEditRequest {
  plan_id: string;
  base_revision: number;
  base_plan_hash: string;
  task_id: string;
  description: string;
  target_files: string[];
}

export interface TodoPlanViewProps {
  plan?: PlanSnapshot | null;
  onEditPlan?: (edit: PlanEditRequest) => void | boolean | Promise<void | boolean>;
}

export const VERIFICATION_LABELS: Record<VerificationStatus, string> = {
  not_run: "Not run",
  running: "Running",
  verified_passed: "Passed",
  already_verified: "Already verified",
  verified_failed: "Failed",
  verification_unavailable: "Unavailable",
};

export function VerificationBadge({ status }: { status: VerificationStatus }) {
  const known = Object.hasOwn(VERIFICATION_LABELS, status);
  return (
    <span className="act-chip" data-testid="verification-status" data-status={known ? status : undefined}>
      {known ? VERIFICATION_LABELS[status] : "Unknown"}
    </span>
  );
}

function TaskRow({ task, titles }: { task: PlanTaskItem; titles: ReadonlyMap<string, string> }) {
  return (
    <li className="act-row" data-testid={`plan-task-${task.task_id}`}>
      <h4 dir="auto">{task.title} <code className="act-muted act-task-id" dir="ltr">{task.task_id}</code></h4>
      <p dir="auto">{task.description}</p>
      <div className="act-status-line">
        <span>Execution: <span className="act-chip" data-testid="task-execution-status">{task.status}</span></span>
        <span>Verification: <VerificationBadge status={task.verification_status} /></span>
      </div>
      {task.verification_detail !== null && (
        <p dir="auto" className="act-text" data-testid="verification-detail">{task.verification_detail}</p>
      )}
      <dl className="act-facts">
        <dt>Depends on</dt>
        <dd>
          {task.depends_on.length ? (
            <ul className="act-chips" aria-label="Dependencies">
              {task.depends_on.map((id) => (
                <li key={id} className="act-chip" title={titles.get(id)} data-testid="task-dependency">
                  <code dir="ltr">{id}</code>
                </li>
              ))}
            </ul>
          ) : "None"}
        </dd>
        <dt>Target files</dt>
        <dd>
          {task.target_files.length ? (
            <ul className="act-chips" aria-label="Target files">
              {task.target_files.map((path) => (
                <li key={path} className="act-chip" data-testid="task-target-file"><code dir="ltr">{path}</code></li>
              ))}
            </ul>
          ) : "None listed"}
        </dd>
        <dt>Acceptance criteria</dt>
        <dd>
          {task.acceptance_criteria.length ? (
            <ul className="act-criteria">
              {task.acceptance_criteria.map((criterion, index) => <li key={index} dir="auto">{criterion}</li>)}
            </ul>
          ) : "None listed"}
        </dd>
      </dl>
    </li>
  );
}

function TaskEditForm({ plan, task, onEditPlan }: {
  plan: PlanSnapshot;
  task: PlanTaskItem;
  onEditPlan: NonNullable<TodoPlanViewProps["onEditPlan"]>;
}) {
  const [description, setDescription] = useState(task.description);
  const [paths, setPaths] = useState(task.target_files.join("\n"));
  const [status, setStatus] = useState<"idle" | "submitting" | "submitted" | "failed">("idle");
  const targetFiles = paths.split(/\r?\n/).filter((path) => path.trim() !== "");
  const hasChanges = description !== task.description ||
    targetFiles.length !== task.target_files.length ||
    targetFiles.some((path, index) => path !== task.target_files[index]);
  const locked = status === "submitting" || status === "submitted";

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!hasChanges || !description.trim() || locked) return;
    setStatus("submitting");
    try {
      const accepted = await onEditPlan({
        plan_id: plan.plan_id,
        base_revision: plan.revision,
        base_plan_hash: plan.plan_hash,
        task_id: task.task_id,
        description,
        target_files: targetFiles,
      });
      setStatus(accepted === false ? "failed" : "submitted");
    } catch {
      setStatus("failed");
    }
  }

  return (
    <form className="act-form" onSubmit={submit} data-testid="plan-edit-form">
      <label>
        Task description
        <textarea className="orch-input" required rows={3} dir="auto" value={description} disabled={locked}
          data-testid="plan-edit-description" onChange={(event) => setDescription(event.currentTarget.value)} />
      </label>
      <label>
        Target files (one path per line)
        <textarea className="orch-input" rows={3} dir="ltr" value={paths} disabled={locked}
          data-testid="plan-edit-target-files" onChange={(event) => setPaths(event.currentTarget.value)} />
      </label>
      <div className="act-actions">
        <button type="submit" className="primary-button" disabled={!hasChanges || !description.trim() || locked}
          data-testid="submit-plan-edit">
          {status === "submitting" ? "Submitting…" : "Submit plan edit"}
        </button>
      </div>
      {status === "submitted" && <p role="status">Edit submitted. Review and approve the new revision when it appears.</p>}
      {status === "failed" && <p role="alert">The edit could not be submitted. Review the current revision, then try again.</p>}
    </form>
  );
}

function PlanEditor({ plan, onEditPlan }: { plan: PlanSnapshot; onEditPlan?: TodoPlanViewProps["onEditPlan"] }) {
  const warningId = useId();
  const [taskId, setTaskId] = useState(plan.tasks[0]?.task_id);
  const task = plan.tasks.find((item) => item.task_id === taskId) ?? plan.tasks[0];
  if (!task) return null;

  return (
    <details className="act-editor" data-testid="plan-editor">
      <summary aria-describedby={warningId} data-testid="edit-plan">Suggest / Edit Plan</summary>
      <p className="act-notice" id={warningId} data-testid="plan-edit-approval-warning">
        Editing the plan or its file scope invalidates the old approval. Review and approve the new revision before it can run.
      </p>
      {onEditPlan && plan.tasks.length > 1 && (
        <label className="act-field">
          Task to edit
          <select className="orch-input" value={task.task_id} onChange={(event) => setTaskId(event.currentTarget.value)}>
            {plan.tasks.map((item) => <option key={item.task_id} value={item.task_id}>{item.title}</option>)}
          </select>
        </label>
      )}
      {onEditPlan ? <TaskEditForm key={task.task_id} plan={plan} task={task} onEditPlan={onEditPlan} /> : (
        <p className="act-empty">Plan editing is not connected for this run. To change scope, stop the run and request a new plan.</p>
      )}
    </details>
  );
}

export function TodoPlanView({ plan, onEditPlan }: TodoPlanViewProps) {
  if (!plan) return <p className="act-empty" data-testid="todo-plan-view">No plan has been recorded for this run.</p>;
  const titles = new Map(plan.tasks.map((task) => [task.task_id, task.title]));

  return (
    <section className="act-view" aria-label="Plan and tasks" data-testid="todo-plan-view">
      <header className="act-view-head">
        <h3 dir="auto" data-testid="plan-goal">{plan.goal}</h3>
        <div className="act-status-line">
          <span data-testid="plan-revision">Revision {plan.revision}</span>
          <span className="act-chip" data-status={plan.approved ? "approved" : "not_run"} data-testid="plan-approved">
            {plan.approved ? "Approved" : "Not approved"}
          </span>
        </div>
        <dl className="act-facts">
          <dt>Plan hash</dt>
          <dd><code className="act-exact" dir="ltr" data-testid="plan-hash">{plan.plan_hash}</code></dd>
        </dl>
      </header>
      <PlanEditor key={JSON.stringify([plan.plan_id, plan.revision, plan.plan_hash])} plan={plan} onEditPlan={onEditPlan} />
      {plan.tasks.length ? (
        <ol className="act-rows" aria-label="Plan tasks">
          {plan.tasks.map((task) => (
            <TaskRow key={task.task_id} task={task} titles={titles} />
          ))}
        </ol>
      ) : <p className="act-empty">No tasks are listed in this plan.</p>}
    </section>
  );
}

export default TodoPlanView;
