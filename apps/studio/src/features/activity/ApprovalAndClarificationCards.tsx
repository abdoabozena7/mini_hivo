import { useId, useLayoutEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import type { ApprovalRequestRecord, ApprovalTargetType, JsonValue } from "../../protocol/types";

export interface ClarificationQuestion {
  question_id: string;
  prompt: string;
  options: readonly (string | { label: string; value: string })[];
}

export interface PendingClarification {
  clarification_id: string;
  questions?: readonly (ClarificationQuestion | JsonValue)[];
  question?: string;
  prompt?: string;
  options?: ClarificationQuestion["options"];
  status?: string;
  run_id?: string | null;
}

type ActionResult = boolean | void | Promise<boolean | void>;

export interface ApprovalAndClarificationCardsProps {
  approvals?: readonly ApprovalRequestRecord[];
  clarification?: PendingClarification | null;
  clarificationProgress?: { id: string; status: "submitting" | "submitted" };
  onApprove?: (approval: ApprovalRequestRecord) => ActionResult;
  onReject?: (approval: ApprovalRequestRecord) => ActionResult;
  onClarify?: (clarificationId: string, answers: Record<string, string>) => ActionResult;
}

const APPROVAL_LABELS: Record<ApprovalTargetType, string> = {
  plan: "Plan",
  install: "Install",
  delete: "Delete",
  scope_expansion: "Scope expansion",
  overwrite: "Overwrite",
};

function ApprovalCard({ approval, onApprove, onReject }: Pick<ApprovalAndClarificationCardsProps, "onApprove" | "onReject"> & {
  approval: ApprovalRequestRecord;
}) {
  const headingId = useId();
  const targetFiles = approval.target_files ?? [];
  const [status, setStatus] = useState<"idle" | "approving" | "rejecting" | "submitted" | "failed">("idle");
  const locked = status === "approving" || status === "rejecting" || status === "submitted";

  async function decide(decision: "approve" | "reject") {
    const callback = decision === "approve" ? onApprove : onReject;
    if (!callback || locked || approval.status !== "pending") return;
    setStatus(decision === "approve" ? "approving" : "rejecting");
    try {
      setStatus(await callback(approval) === false ? "failed" : "submitted");
    } catch {
      setStatus("failed");
    }
  }

  return (
    <article className="act-row" aria-labelledby={headingId} data-testid={`approval-request-${approval.approval_id}`}>
      <h4 id={headingId}>{APPROVAL_LABELS[approval.target_type]} approval</h4>
      <p className="act-text" dir="auto">{approval.summary}</p>
      <dl className="act-facts">
        <dt>Target files</dt>
        <dd>
          {targetFiles.length ? (
            <ul className="act-chips" aria-label="Target files">
              {targetFiles.map((path, index) => (
                <li className="act-chip" key={index}><code className="act-exact" dir="ltr" data-testid="approval-target-file">{path}</code></li>
              ))}
            </ul>
          ) : "None listed"}
        </dd>
        <dt>Command</dt>
        <dd>{approval.command === null ? "None listed" : <code className="act-exact" dir="ltr" data-testid="approval-command">{approval.command}</code>}</dd>
        <dt>Plan hash</dt>
        <dd>{approval.plan_hash === null ? "Not recorded" : <code className="act-exact" dir="ltr" data-testid="approval-plan-hash">{approval.plan_hash}</code>}</dd>
      </dl>
      <div className="act-actions">
        <button type="button" className="primary-button" data-testid="approve-button" disabled={!onApprove || locked}
          onClick={() => void decide("approve")}>
          {status === "approving" ? "Approving…" : "Approve"}
        </button>
        <button type="button" className="danger-button" data-testid="reject-button" disabled={!onReject || locked}
          onClick={() => void decide("reject")}>
          {status === "rejecting" ? "Rejecting…" : "Reject"}
        </button>
      </div>
      {status === "submitted" && <p role="status">Decision submitted. Waiting for the run to update.</p>}
      {status === "failed" && <p role="alert">The decision could not be submitted. Review the request, then try again.</p>}
    </article>
  );
}

type Selection = { choice: number | "custom" | null; custom: string };
const EMPTY_SELECTION: Selection = { choice: null, custom: "" };

function QuestionFields({ question, selection, onChange, disabled, optionChips }: {
  question: ClarificationQuestion;
  selection: Selection;
  onChange: (selection: Selection) => void;
  disabled: boolean;
  optionChips: boolean;
}) {
  const name = useId();
  const customInput = useRef<HTMLInputElement>(null);
  const hasOptions = question.options.length > 0;
  const custom = selection.choice === "custom" || !hasOptions;
  useLayoutEffect(() => {
    if (custom && hasOptions) customInput.current?.focus();
  }, [custom, hasOptions]);

  const options = [...question.options.map((option, index) => ({ choice: index, label: typeof option === "string" ? option : option.label })),
    { choice: "custom" as const, label: "Other answer" }];
  return (
    <fieldset className="act-question" disabled={disabled} data-testid={`clarification-question-${question.question_id}`}>
      <legend dir="auto">{question.prompt}</legend>
      {hasOptions && (optionChips ? (
        <div className="act-choice-list">
          {options.map(({ choice, label }) => (
            <button type="button" className="pill-button act-choice-chip" key={choice} aria-pressed={selection.choice === choice}
              onClick={() => onChange({ ...selection, choice })} dir="auto">{label}</button>
          ))}
        </div>
      ) : options.map(({ choice, label }) => (
        <label className="act-choice" key={choice}>
          <input type="radio" name={name} checked={selection.choice === choice}
            onChange={() => onChange({ ...selection, choice })} />
          <span dir="auto">{label}</span>
        </label>
      )))}
      {custom && (
        <label className="act-field">
          Your answer
          <input className="orch-input" ref={customInput} type="text" dir="auto" value={selection.custom} required data-testid="clarification-custom-answer"
            onChange={(event) => onChange({ choice: "custom", custom: event.currentTarget.value })} />
        </label>
      )}
    </fieldset>
  );
}

function answerFor(question: ClarificationQuestion, selection: Selection | undefined): string | undefined {
  if (!selection || selection.choice === null) return undefined;
  if (selection.choice === "custom") return selection.custom.trim() || undefined;
  const option = question.options[selection.choice];
  return typeof option === "string" ? option : option?.value;
}

function questionFrom(value: ClarificationQuestion | JsonValue, index: number): ClarificationQuestion | null {
  if (typeof value === "string") return value.trim() ? { question_id: String(index + 1), prompt: value, options: [] } : null;
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const item: Record<string, unknown> = { ...value };
  const prompt = item.prompt ?? item.question;
  if (typeof prompt !== "string" || !prompt.trim()) return null;
  const rawId = item.question_id ?? item.id;
  const question_id = typeof rawId === "string" && rawId.trim() ? rawId : String(index + 1);
  const rawOptions: unknown[] = Array.isArray(item.options) ? item.options : [];
  const options = rawOptions.flatMap((option): ClarificationQuestion["options"] => {
    if (typeof option === "string" && option.trim()) return [option];
    if (!option || typeof option !== "object" || Array.isArray(option)) return [];
    const { label, value, id } = option as Record<string, unknown>;
    const text = value ?? id ?? label;
    return typeof text === "string" && text.trim() ? [{ label: typeof label === "string" ? label : text, value: text }] : [];
  });
  return { question_id, prompt, options };
}

function parseQuestions(clarification: PendingClarification) {
  const prompt = clarification.question ?? clarification.prompt;
  const rawQuestions = clarification.questions ?? (prompt
    ? [{ question_id: "1", prompt, options: clarification.options ?? [] }] : []);
  const questions = rawQuestions.slice(0, 3).map(questionFrom).filter((question) => question !== null);
  const valid = questions.length > 0 && rawQuestions.length <= 3 && questions.length === rawQuestions.length &&
    new Set(questions.map((question) => question.question_id)).size === questions.length;
  return { questions, valid };
}

export function readClarificationQuestions(clarification: PendingClarification) {
  const { questions, valid } = parseQuestions(clarification);
  return valid ? questions : null;
}

function ClarificationCard({ clarification, onClarify, progress }: {
  clarification: PendingClarification;
  onClarify?: ApprovalAndClarificationCardsProps["onClarify"];
  progress?: "submitting" | "submitted";
}) {
  const [selections, setSelections] = useState<ReadonlyMap<string, Selection>>(() => new Map());
  const [localStatus, setStatus] = useState<"idle" | "submitting" | "submitted" | "failed">("idle");
  const status = progress ?? localStatus;
  const { questions, valid } = parseQuestions(clarification);
  const answers = questions.flatMap((question) => {
    const answer = answerFor(question, selections.get(question.question_id));
    return answer ? [[question.question_id, answer] as const] : [];
  });
  const locked = status === "submitting" || status === "submitted";
  const canSubmit = onClarify && valid && answers.length === questions.length && !locked;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!onClarify || !canSubmit) return;
    setStatus("submitting");
    try {
      setStatus(await onClarify(clarification.clarification_id, Object.fromEntries(answers)) === false ? "failed" : "submitted");
    } catch {
      setStatus("failed");
    }
  }

  return (
    <form className="act-form" onSubmit={submit} data-testid="clarification-card">
      {questions.map((question, index) => (
        <QuestionFields key={index} question={question} disabled={locked || !valid} optionChips={questions.length === 1}
          selection={selections.get(question.question_id) ?? EMPTY_SELECTION}
          onChange={(selection) => setSelections((previous) => new Map(previous).set(question.question_id, selection))} />
      ))}
      {!valid && <p role="alert">This request must contain one to three distinct questions. Ask for a new clarification request.</p>}
      <div className="act-actions">
        <button type="submit" className="primary-button" disabled={!canSubmit} data-testid="submit-clarification">
          {status === "submitting" ? "Sending…" : "Send answers"}
        </button>
      </div>
      {status === "submitted" && <p role="status">Answers sent. Waiting for the run to update.</p>}
      {status === "failed" && <p role="alert">The answers could not be sent. Try again.</p>}
    </form>
  );
}

export function ApprovalAndClarificationCards({ approvals = [], clarification, clarificationProgress, onApprove, onReject, onClarify }: ApprovalAndClarificationCardsProps) {
  const pending = approvals.filter((approval) => approval.status === "pending");
  const questionRequest = clarification && (clarification.status === undefined || clarification.status === "pending")
    ? clarification : null;

  return (
    <div className="act-view" data-testid="approval-and-clarification-cards">
      {pending.length > 0 && (
        <section className="act-section" aria-label="Pending approvals">
          <h3>Pending approvals</h3>
          {pending.map((approval) => <ApprovalCard key={approval.approval_id} approval={approval} onApprove={onApprove} onReject={onReject} />)}
        </section>
      )}
      {questionRequest && (
        <section className="act-section" aria-label="Clarification needed">
          <h3>Clarification needed</h3>
          <ClarificationCard key={questionRequest.clarification_id} clarification={questionRequest} onClarify={onClarify}
            progress={clarificationProgress?.id === questionRequest.clarification_id ? clarificationProgress.status : undefined} />
        </section>
      )}
      {!pending.length && !questionRequest && <p className="act-empty">No pending approvals or clarification questions.</p>}
    </div>
  );
}

export default ApprovalAndClarificationCards;
