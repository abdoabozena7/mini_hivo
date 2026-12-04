import { useMemo, useState } from "react";
import type { JsonObject, JsonValue, PlanTaskItem, ServerEventEnvelope, VerificationCheckRecord } from "../../protocol/types";
import { VERIFICATION_STATUSES } from "../../protocol/types";
import { VerificationBadge } from "./TodoPlanView";

export interface TraceToolExecution {
  toolName: string;
  outcome: JsonValue;
  files?: readonly string[];
  task_id?: string | null;
  run_id?: string | null;
  tool_call_id?: string;
  seq?: number;
  validated?: boolean;
}

export interface TraceVerificationCheck extends VerificationCheckRecord {
  run_id?: string | null;
  task_id?: string | null;
  files?: readonly string[];
}

export interface AdvancedTracingViewProps {
  runId: string | null;
  events?: readonly ServerEventEnvelope[];
  // Records without a run_id must already be scoped by the caller to runId.
  toolExecutions?: readonly TraceToolExecution[];
  mutations?: readonly JsonObject[];
  verificationChecks?: readonly TraceVerificationCheck[];
  tasks?: readonly Pick<PlanTaskItem, "task_id" | "title" | "target_files">[];
  stoppingBoundary?: string | JsonObject | null;
  remediation?: string | null;
}

const REDACTED = "[REDACTED]";
const SENSITIVE_FIELD = /^(?:(?:proxy[-_ ])?authorization|(?:x[-_ ])?api[-_ ]?key|(?:access|auth|refresh)[-_ ]?token|client[-_ ]?secret|password|token|backup_blob)$/i;

export function redactClientSecrets(text: string): string {
  return text
    .replace(/(?:\\?["'])?\bauthorization(?:\\?["'])?[^\S\r\n]*:\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\r\n]*)(?:\r?\n[ \t]+[^\r\n]*)*/gi, REDACTED)
    .replace(/\bbearer(?:\s+|[:=]|%20|%09|\\[tnr]|\\u00(?:20|09))+(?:"[^"\r\n]+"|'[^'\r\n]+'|[A-Za-z0-9._~+/=%-]+)/gi, REDACTED)
    .replace(/(?<![A-Za-z0-9])(?:sk-|gsk_|nvapi-|AIza)[A-Za-z0-9._~+/=%-]+/gi, REDACTED);
}

function redactJson(value: JsonValue): JsonValue {
  if (typeof value === "string") return redactClientSecrets(value);
  if (Array.isArray(value)) return value.map(redactJson);
  if (value === null || typeof value !== "object") return value;
  return Object.fromEntries(Object.entries(value).map(([key, item]) => (
    SENSITIVE_FIELD.test(key.trim()) ? [REDACTED, REDACTED] : [redactClientSecrets(key), redactJson(item)]
  )));
}

export function traceText(value: JsonValue): string {
  return typeof value === "string" ? redactClientSecrets(value) : JSON.stringify(redactJson(value), null, 2);
}

export function activityObject(value: JsonValue | undefined): JsonObject | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value : undefined;
}

export function activityString(...values: (JsonValue | undefined)[]): string | undefined {
  return values.find((value): value is string => typeof value === "string" && value.trim() !== "");
}

export function eventsForRun(events: readonly ServerEventEnvelope[], runId: string | null): ServerEventEnvelope[] {
  return runId === null ? [] : events.filter((event) => event.run_id === runId).sort((a, b) => a.seq - b.seq);
}

function listedFiles(...values: (JsonValue | undefined)[]): string[] {
  return [...new Set(values.flatMap((value) => (
    Array.isArray(value) ? value.flatMap((item) => activityString(item, activityObject(item)?.path) ?? [])
      : activityString(value) ?? []
  )))];
}

function relatedRecords(record: JsonObject): JsonObject[] {
  const nested = ["tool_call", "execution", "entry", "mutation", "check", "verification", "diff", "details"]
    .map((key) => activityObject(record[key])).filter((value) => value !== undefined);
  return [...nested, ...checkBatch(record)];
}

function checkBatch(record: JsonObject): JsonObject[] {
  const checks = record.checks ?? record.verifications;
  return Array.isArray(checks) ? checks.map(activityObject).filter((value) => value !== undefined) : [];
}

interface TraceScope { tasks: readonly string[]; files: readonly string[] }

function directScope(record: JsonObject): TraceScope {
  const task = activityString(record.task_id, record.taskId, record.step_id);
  return {
    tasks: task ? [task] : [],
    files: listedFiles(record.target_files, record.files, record.path, record.rel_path, record.file, record.file_path,
      record.check_id === undefined ? undefined : record.artifacts),
  };
}

function combineScopes(...scopes: TraceScope[]): TraceScope {
  return {
    tasks: [...new Set(scopes.flatMap((scope) => scope.tasks))],
    files: [...new Set(scopes.flatMap((scope) => scope.files))],
  };
}

function scopeFor(record: JsonObject): TraceScope {
  const nested = relatedRecords(record);
  return combineScopes(...[record, ...nested, ...nested.flatMap(relatedRecords)].map(directScope));
}

export function toolsFromEvents(events: readonly ServerEventEnvelope[]): TraceToolExecution[] {
  const starts = new Map<string, TraceScope>();
  const executions: TraceToolExecution[] = [];
  for (const event of [...events].sort((a, b) => a.seq - b.seq)) {
    if (event.type !== "tool.started" && event.type !== "tool.completed") continue;
    const payload = event.payload;
    const tool = activityObject(payload.execution) ?? activityObject(payload.tool_call) ?? payload;
    const id = activityString(tool.tool_call_id, tool.call_id, payload.tool_call_id);
    // Tool start can carry the file while its matching completion carries only the outcome.
    const key = id ? JSON.stringify([event.run_id, id]) : undefined;
    const scope = scopeFor(payload);
    if (event.type === "tool.started") {
      if (key) starts.set(key, scope);
      continue;
    }
    const toolName = activityString(tool.toolName, tool.tool_name, tool.name, tool.tool, payload.toolName, payload.tool_name);
    const ok = tool.ok ?? payload.ok;
    const errorCode = activityString(tool.error_code, payload.error_code);
    const result = ok === true ? "Succeeded" : ok === false ? `Failed${errorCode ? ` (${errorCode})` : ""}` : undefined;
    const outcome = tool.outcome ?? tool.status ?? tool.result ?? payload.outcome ?? result;
    const start = key ? starts.get(key) : undefined;
    if (key) starts.delete(key);
    if (!toolName || outcome === undefined || outcome === null) continue;
    const targets = start ? combineScopes(scope, start) : scope;
    executions.push({
      toolName,
      outcome,
      files: targets.files,
      task_id: targets.tasks[0],
      run_id: event.run_id,
      tool_call_id: id,
      seq: event.seq,
      validated: tool.validated === false || payload.validated === false ? false : undefined,
    });
  }
  return executions;
}

function verificationScopes(events: readonly ServerEventEnvelope[]): ReadonlyMap<string, TraceScope> {
  const scopes = new Map<string, TraceScope>();
  for (const { type, payload } of events) {
    if (type !== "verification.updated") continue;
    const inner = activityObject(payload.verification) ?? payload;
    const batch = checkBatch(inner);
    const checks = batch.length ? batch : [activityObject(payload.check) ?? inner];
    for (const check of checks) {
      const id = activityString(check.check_id, payload.check_id);
      if (!id) continue;
      const scope = combineScopes(directScope(payload), scopeFor(check));
      const previous = scopes.get(id);
      scopes.set(id, previous ? combineScopes(previous, scope) : scope);
    }
  }
  return scopes;
}

function journalFromEvents(events: readonly ServerEventEnvelope[]): JsonObject[] {
  return events.flatMap(({ payload }) => {
    const entries = payload.mutation_journal ?? payload.mutations;
    if (Array.isArray(entries)) return entries.map(activityObject).filter((entry) => entry !== undefined);
    const entry = activityObject(payload.mutation);
    return entry ? [entry] : [];
  });
}

function stoppingRecord(events: readonly ServerEventEnvelope[]) {
  let latestStatus: JsonObject | undefined;
  let boundaryEvent: ServerEventEnvelope | undefined;
  let boundary: string | JsonObject | undefined;
  for (const event of events) {
    if (event.type !== "run.status") continue;
    latestStatus = event.payload;
    const recorded = event.payload.stopping_boundary ?? event.payload.stop_boundary;
    const value = activityString(recorded) ?? activityObject(recorded);
    if (value !== undefined) {
      boundary = value;
      boundaryEvent = event;
    }
  }
  const source = boundaryEvent?.payload ?? latestStatus;
  const error = activityObject(source?.error);
  const nextStep = activityString(source?.remediation, source?.next_step, error?.remediation, activityObject(boundary)?.remediation);
  const status = activityString(source?.status, source?.run_status);
  const fallback = status === "failed_provider"
    ? "Check the provider connection and credentials in Models, then retry."
    : status === "waiting_approval" ? "Review the pending request in Approvals before continuing."
    : status === "waiting_clarification" ? "Answer the pending questions in Approvals before continuing."
    : status === "failed" ? "Inspect the failed tool call or verification result before retrying." : undefined;
  return { boundary, boundaryEvent, error: source?.error ?? source?.error_detail, nextStep: nextStep ?? fallback };
}

function TraceValue({ value }: { value: JsonValue }) {
  return <pre className="act-code" dir="auto"><code>{traceText(value)}</code></pre>;
}

interface FilterOption { value: string; label: string }

function TraceFilter({ label, all, options, selection, onChange, testId }: {
  label: string;
  all: string;
  options: readonly FilterOption[];
  selection: string | undefined;
  onChange: (selection: string | undefined) => void;
  testId: string;
}) {
  const index = options.findIndex((option) => option.value === selection);
  return (
    <label className="act-field">
      {label}
      <select className="orch-input" data-testid={testId} value={index < 0 ? "" : index}
        onChange={(event) => onChange(event.currentTarget.value === "" ? undefined : options[Number(event.currentTarget.value)]?.value)}>
        <option value="">{all}</option>
        {options.map((option, i) => <option key={option.value} value={i}>{redactClientSecrets(option.label)}</option>)}
      </select>
    </label>
  );
}

function TraceForRun({ runId, events = [], toolExecutions, mutations, verificationChecks = [], tasks = [], stoppingBoundary, remediation }: AdvancedTracingViewProps & { runId: string }) {
  const [task, setTask] = useState<string>();
  const [file, setFile] = useState<string>();
  const runEvents = useMemo(() => eventsForRun(events, runId), [events, runId]);
  const eventTools = useMemo(() => toolsFromEvents(runEvents), [runEvents]);
  const toolRows = (toolExecutions ?? eventTools).filter((item) => item.run_id === undefined || item.run_id === runId)
    .map((tool) => ({ tool, scope: { tasks: tool.task_id ? [tool.task_id] : [], files: tool.files ?? [] } }));
  const completionScopes = new Map([...eventTools, ...toolRows.map(({ tool }) => tool)].flatMap((tool) => (
    tool.tool_call_id ? [[tool.tool_call_id, { tasks: tool.task_id ? [tool.task_id] : [], files: tool.files ?? [] }] as const] : []
  )));
  const eventRows = runEvents.map((event) => {
    const id = activityString(event.payload.tool_call_id, activityObject(event.payload.tool_call)?.tool_call_id);
    const completion = id && (event.type === "tool.started" || event.type === "tool.completed") ? completionScopes.get(id) : undefined;
    const scope = scopeFor(event.payload);
    return { event, scope: completion ? combineScopes(scope, completion) : scope };
  });
  const mutationRows = (mutations ?? journalFromEvents(runEvents))
    .filter((entry) => entry.run_id === undefined || entry.run_id === runId)
    .map((entry) => ({ entry, scope: scopeFor(entry) }));
  const scopes = verificationScopes(runEvents);
  const checkRows = verificationChecks.filter((check) => check.run_id === undefined || check.run_id === runId).map((check) => {
    const own = scopeFor(activityObject(check.details) ?? {});
    const fromEvent = scopes.get(check.check_id);
    return {
      check,
      scope: {
        tasks: [...(check.task_id ? [check.task_id] : []), ...own.tasks, ...(fromEvent?.tasks ?? [])],
        files: [...(check.files ?? []), ...check.artifacts, ...own.files, ...(fromEvent?.files ?? [])],
      },
    };
  });
  const taskNames = new Map(tasks.map((item) => [item.task_id, item.title]));
  const rowScopes = [...eventRows, ...toolRows, ...mutationRows, ...checkRows].map((row) => row.scope);
  const taskOptions = [...new Set([...taskNames.keys(), ...rowScopes.flatMap((scope) => scope.tasks)])]
    .map((value) => ({ value, label: taskNames.get(value) ?? value }));
  const fileOptions = [...new Set([...tasks.flatMap((item) => item.target_files), ...rowScopes.flatMap((scope) => scope.files)])]
    .sort().map((value) => ({ value, label: value }));
  const selectedTask = taskOptions.some((option) => option.value === task) ? task : undefined;
  const selectedFile = fileOptions.some((option) => option.value === file) ? file : undefined;
  const matches = (scope: { tasks: readonly string[]; files: readonly string[] }) => (
    (selectedTask === undefined || scope.tasks.includes(selectedTask)) &&
    (selectedFile === undefined || scope.files.includes(selectedFile))
  );
  const filtered = selectedTask !== undefined || selectedFile !== undefined;
  const stop = stoppingRecord(runEvents);
  const boundary = stoppingBoundary === undefined ? stop.boundary : stoppingBoundary;
  const nextStep = remediation === undefined ? stop.nextStep : remediation;
  const visibleEvents = eventRows.filter(({ scope }) => matches(scope));
  const visibleTools = toolRows.filter(({ scope }) => matches(scope));
  const visibleMutations = mutationRows.filter(({ scope }) => matches(scope));
  const visibleChecks = checkRows.filter(({ scope }) => matches(scope));

  return (
    <section className="act-view" aria-label="Advanced trace" data-testid="advanced-tracing-view">
      <header className="act-view-head">
        <h3>Run trace</h3>
        <p>Run <code className="act-exact" dir="ltr">{redactClientSecrets(runId)}</code></p>
      </header>
      <section className="act-section" data-testid="stopping-boundary">
        <h4>Stopping boundary</h4>
        {boundary == null ? <p className="act-empty">No stopping boundary was recorded for this run.</p> : (
          <>
            {stoppingBoundary === undefined && stop.boundaryEvent && <p>Recorded at event #{stop.boundaryEvent.seq}</p>}
            <TraceValue value={boundary} />
          </>
        )}
        {stop.error != null && <TraceValue value={stop.error} />}
        {nextStep && <p className="act-notice" data-testid="trace-remediation"><strong>Next step: </strong>{redactClientSecrets(nextStep)}</p>}
      </section>
      <div className="act-filters">
        <TraceFilter label="Task" all="All tasks" options={taskOptions} selection={selectedTask} onChange={setTask} testId="tracing-task-filter" />
        <TraceFilter label="File" all="All files" options={fileOptions} selection={selectedFile} onChange={setFile} testId="tracing-file-filter" />
      </div>
      <section className="act-section" aria-label="Sequenced events">
        <h4>Sequenced events</h4>
        {!visibleEvents.length ? <p className="act-empty">{filtered ? "No events match these filters." : "No events have been recorded."}</p> : (
          <ol className="act-rows">
            {visibleEvents.map(({ event }) => (
              <li key={`${event.seq}:${event.event_id}`} className="act-row" data-testid="trace-event">
                <details>
                  <summary><span className="act-seq">#{event.seq}</span> <code>{redactClientSecrets(event.type)}</code></summary>
                  {event.created_at && <p className="act-muted">{redactClientSecrets(event.created_at)}{event.ephemeral ? " · Ephemeral" : ""}</p>}
                  <TraceValue value={event.payload} />
                </details>
              </li>
            ))}
          </ol>
        )}
      </section>
      <section className="act-section" aria-label="Tool executions">
        <h4>Tool executions</h4>
        {!visibleTools.length ? <p className="act-empty">{filtered ? "No tool executions match these filters." : "No tool executions have been recorded."}</p> : (
          <ul className="act-rows">
            {visibleTools.map(({ tool }, index) => (
              <li key={`${tool.seq ?? ""}:${tool.tool_call_id ?? index}`} className="act-row" data-testid="trace-tool-execution">
                <strong>{redactClientSecrets(tool.toolName)}</strong>{tool.seq !== undefined && <span className="act-seq"> #{tool.seq}</span>}
                <TraceValue value={tool.outcome} />
                {tool.files?.length ? <p className="act-text" dir="ltr">{tool.files.map(redactClientSecrets).join("\n")}</p> : null}
              </li>
            ))}
          </ul>
        )}
      </section>
      <section className="act-section" aria-label="Mutation journal">
        <h4>Mutation journal</h4>
        {!visibleMutations.length ? <p className="act-empty">{filtered ? "No journal entries match these filters." : "No mutation journal entries were supplied for this run."}</p> : (
          <ul className="act-rows">
            {visibleMutations.map(({ entry }, index) => <li key={activityString(entry.mutation_id, entry.journal_id) ?? index} className="act-row" data-testid="trace-mutation"><TraceValue value={entry} /></li>)}
          </ul>
        )}
      </section>
      <section className="act-section" aria-label="Verification results">
        <h4>Verification results</h4>
        {!visibleChecks.length ? <p className="act-empty">{filtered ? "No verification results match these filters." : "No verification results have been recorded."}</p> : (
          <ul className="act-rows">
            {visibleChecks.map(({ check }) => (
              <li key={check.check_id} className="act-row" data-testid="trace-verification">
                <div className="act-status-line"><strong>{redactClientSecrets(check.name)}</strong>
                  {VERIFICATION_STATUSES.some((status) => status === check.status) && <VerificationBadge status={check.status} />}
                </div>
                <p className="act-text">{redactClientSecrets(check.summary)}</p>
                {check.details !== null && <TraceValue value={check.details} />}
                {check.artifacts.length > 0 && <p className="act-text" dir="ltr">{check.artifacts.map(redactClientSecrets).join("\n")}</p>}
              </li>
            ))}
          </ul>
        )}
      </section>
    </section>
  );
}

export function AdvancedTracingView(props: AdvancedTracingViewProps) {
  if (props.runId === null) {
    return <p className="act-empty" data-testid="advanced-tracing-view">Select a run to inspect its trace.</p>;
  }
  return <TraceForRun key={props.runId} {...props} runId={props.runId} />;
}

export default AdvancedTracingView;
