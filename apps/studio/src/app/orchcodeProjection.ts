/** Public entry point of the OrchCode projection; the implementation lives in `./projection/`. */
export { ORCHESTRATOR_NODE_ID } from "./projection/types";
export type { ProjectedOrchCodeSession, ProjectionInput, ProjectionState, StreamingDraft } from "./projection/types";
export { runtimeStatusFromRunStatus } from "./projection/core";
export {
  projectSessionViewToOrchCodeSession, projectStudioStateToOrchCodeSession, selectProjectionInput, selectStreamingDraft,
} from "./projection/session";
