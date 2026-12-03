import type { AgentRuntimeSession, CommandRequest, SafetySettings } from "@hivo/protocol";
import { executeApprovedCommand } from "./tauri";

type CommandSafetySettings = Pick<
  SafetySettings,
  | "blockDangerousCommands"
  | "redactSecrets"
  | "allowNetworkCommands"
  | "autoRunMediumCommands"
  | "autoRunBackgroundCommands"
  | "autoRunNetworkCommands"
>;

type RuntimeCommandExecutionInput = {
  session: AgentRuntimeSession;
  request: CommandRequest;
  autoRun: boolean;
  safetySettings: CommandSafetySettings;
  sessionToken?: string;
};

const TERMINAL_REQUEST_STATUSES: ReadonlySet<CommandRequest["status"]> = new Set([
  "executed", "failed", "blocked", "denied", "rejected",
]);

export function canAutoRunRuntimeCommand(
  session: AgentRuntimeSession,
  request: CommandRequest,
  safetySettings: SafetySettings,
) {
  const autonomyEnabled = session.accessProfile === "bounded_autonomy" || session.accessProfile === "auto_review" || session.accessProfile === "full_access";
  const hasUnappliedPatch = session.patchProposals.some((patch) => patch.status === "proposed" || patch.status === "approved");
  const riskAllowed =
    request.risk === "safe"
      ? safetySettings.autoRunSafeCommands
      : request.risk === "medium"
        ? safetySettings.autoRunMediumCommands
        : !safetySettings.blockDangerousCommands;
  const backgroundAllowed = !request.provenance?.background && !request.provenance?.backgroundDetected
    || safetySettings.autoRunBackgroundCommands;
  const networkAllowed = !request.provenance?.networkDetected || safetySettings.autoRunNetworkCommands;
  return autonomyEnabled
    && riskAllowed
    && backgroundAllowed
    && networkAllowed
    && !hasUnappliedPatch
    && !TERMINAL_REQUEST_STATUSES.has(request.status);
}

export async function executeRuntimeCommandRequest(input: RuntimeCommandExecutionInput) {
  return executeApprovedCommand(
    input.session.id,
    input.request.id,
    input.request.command,
    input.autoRun,
    input.safetySettings,
    input.sessionToken
  );
}
