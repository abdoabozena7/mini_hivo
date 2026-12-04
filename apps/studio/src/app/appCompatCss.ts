export const APP_COMPAT_CSS = `
.app-shell .shell-layout { grid-template-columns: var(--sidebar-width) var(--sidebar-gutter) minmax(0, 1fr) var(--activity-width); }
.app-shell .workspace-canvas { grid-template-rows: minmax(56px, auto) var(--canvas-notes,) minmax(0, 1fr) var(--bottom-row,); }
.toolbar-context { flex-wrap: wrap; }
.canvas-toolbar .primary-toolbar { min-width: 0; max-width: 100%; }
.canvas-toolbar .primary-toolbar span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.canvas-toolbar .primary-toolbar svg, .orch-run-status { flex: 0 0 auto; }
.orch-command-strip { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 6px 12px; min-width: 0; margin-inline-start: auto; }
.toolbar-group.toolbar-cluster { position: relative; flex-wrap: wrap; gap: 2px; padding: 2px; border: 1px solid var(--line); border-radius: 14px; background: var(--bg-soft); }
.toolbar-divider { position: absolute; inset-block: 6px; inset-inline-start: -8px; border-inline-start: 1px solid var(--line); }
.toolbar-cluster .toolbar-command { width: 28px; height: 28px; }
.toolbar-cluster .toolbar-command:disabled { opacity: .46; }
.toolbar-recovery .toolbar-command:not(:disabled) { color: var(--primary); }
.toolbar-cluster .toolbar-command:hover:not(:disabled), .toolbar-cluster .toolbar-command.active-toggle { background: var(--primary-soft); }
.orch-run-status { text-transform: capitalize; }
.orch-run-status:is([data-status="running"], [data-status="pausing"]) { color: var(--primary); }
.orch-run-status:is([data-status="waiting_approval"], [data-status="waiting_clarification"], [data-status="paused"]) { color: var(--warning-text); }
.orch-run-status:is([data-status="verified"], [data-status="already_verified"]) { color: var(--success-text); }
.orch-run-status[data-status^="failed"] { color: var(--danger-text); }
.orch-run-status::before { background: currentColor; }
.compact-note.orch-notice { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin: 8px 16px 0; }
.orch-notice > span { overflow-wrap: anywhere; }
.orch-notice button { flex-shrink: 0; }
.thread-feed[hidden] { display: none; }
.inline-activity-row > div:last-child { display: grid; gap: 2px; min-width: 0; }
.orch-welcome-draft .hero-copy { justify-items: center; text-align: center; }
.orch-welcome-draft .composer-shell { z-index: 1; }
.hivo-mode-select { width: auto; }
.orch-run-controls { display: inline-flex; gap: 2px; }
.orch-run-controls .composer-chip { padding-inline: 5px; }
.orch-slash-label { display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }
.orch-slash-label small { margin-inline-start: auto; }
.orch-slash-label span, .orch-slash-label small { color: var(--muted); }
.hivo-slash-item .hivo-slash-desc { grid-column: 2; }
.hivo-slash-item.is-disabled { opacity: 1; }
.hivo-slash-item.is-disabled .hivo-slash-cmd, .hivo-slash-item.is-disabled strong { color: var(--muted); }
.hivo-slash-item .hivo-slash-reason { color: var(--warning-text); }
.orch-slash-empty { padding: 8px; color: var(--muted); }
.app-shell .bottom-drawer { max-height: min(45vh, 430px); overflow: auto; }
.bottom-drawer .fdd-root { block-size: min(32vh, 310px); }
.bottom-drawer .fdd-files { min-height: 100%; height: auto; }
.bottom-drawer .fdd-preview { min-height: 184px; }
.orch-git-diff { margin-top: 8px; }
.orch-git-diff summary { cursor: pointer; color: var(--muted); }
.orch-git-diff pre, .terminal-drawer pre { max-height: 240px; }
.activity-drawer .act-tabs { padding-inline: 0; }
.activity-drawer .act-panel { padding: 10px 0; overflow: visible; }
.activity-drawer .act-panel > section + section { margin-top: 12px; }
.orch-settings-host .settings-preferences > p { margin: 0; }
.settings-preferences .settings-actions > .smm-field { flex: 1 1 13rem; margin-block-end: 0; }
.settings-preferences .settings-actions > .primary-button { align-self: end; }
.orch-dialog, .workspace-path-dialog.studio-dialog {
  color-scheme: dark; color: var(--text); background: var(--bg-panel); border: 1px solid var(--line); border-radius: var(--radius-modal);
  width: min(460px, calc(100vw - 36px)); max-height: calc(100vh - 36px); padding: 18px; box-shadow: var(--shadow);
}
.orch-dialog::backdrop, .workspace-path-dialog.studio-dialog::backdrop { background: var(--overlay); }
.orch-dialog h2, .workspace-path-dialog h2 { margin: 0; }
.orch-dialog p, .workspace-path-dialog p { color: var(--muted); }
.workspace-path-dialog input { margin-top: 5px; }
.workspace-path-dialog .dialog-actions, .orch-dialog .settings-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 12px; }
@media (max-width: 1050px) {
  .app-shell .shell-layout { grid-template-columns: min(var(--sidebar-width), 34vw) var(--sidebar-gutter) minmax(0, 1fr); }
  .shell-layout > aside.activity-drawer { position: fixed; inset: 44px 0 0 auto; width: min(390px, calc(100vw - 72px)); z-index: 35; }
  .canvas-toolbar { gap: 6px 12px; }
  .orch-command-strip { justify-content: flex-start; margin-inline-start: 0; }
}
@media (max-width: 560px) {
  .app-shell .shell-layout { grid-template-columns: min(var(--sidebar-width), 36vw) var(--sidebar-gutter) minmax(0, 1fr); }
  .canvas-toolbar, .hero-panel, .hero-panel.session-active { padding-inline: 8px; }
  .orch-command-strip { gap: 4px; }
  .toolbar-divider { display: none; }
  .composer-input-actions .composer-input-left, .composer-input-actions { flex-wrap: wrap; }
  .composer-input-right { margin-inline-start: auto; }
  .app-shell .bottom-drawer { margin-inline: 4px; padding: 8px; }
}
`;

export const ACTIVITY_CSS = `
.act-drawer {
  position: fixed; inset-block: 0; inset-inline-end: 0; z-index: 30; inline-size: min(33rem, 100vw);
  display: flex; flex-direction: column; min-inline-size: 0; box-sizing: border-box;
  background: var(--bg-panel); color: var(--text); border-inline-start: 1px solid var(--line);
  box-shadow: var(--shadow); font: .875rem/1.5 var(--font-primary);
}
:where(.act-drawer, .activity-drawer, .action-card) :where(h2,h3,h4,p,ol,ul,dl,dd,pre,fieldset) { margin: 0; }
:where(.act-drawer, .activity-drawer, .action-card) :where(p,dd,li,legend,code,strong) { overflow-wrap: anywhere; }
:where(.act-drawer, .activity-drawer, .action-card) :where([tabindex]):focus-visible { outline: 2px solid var(--primary); outline-offset: -2px; }
.act-drawer-head { display: flex; align-items: center; justify-content: space-between; gap: .75rem; padding: .8rem 1rem .35rem; }
.act-drawer-head h2 { font-size: 1.05rem; font-weight: 650; }
.act-tabs { display: flex; gap: .25rem; flex-wrap: wrap; padding: 0 .75rem .4rem; border-block-end: 1px solid var(--line); }
.act-panel { flex: 1; min-block-size: 0; padding: 1rem; overflow: auto; overscroll-behavior: contain; scrollbar-color: var(--line) transparent; }
.act-view, .act-section, .act-view-head, .act-form { display: grid; align-content: start; gap: .6rem; min-inline-size: 0; }
.act-view { gap: 1.25rem; }
.act-section h3, .act-view-head h3 { font-size: 1rem; }
:where(.act-drawer, .activity-drawer, .action-card) h4 { font-size: .875rem; font-weight: 650; }
.act-muted, .act-empty, .act-facts dt { color: var(--muted); }
.act-facts { display: grid; grid-template-columns: minmax(0, 7rem) minmax(0, 1fr); align-items: baseline; gap: .35rem .75rem; }
.act-status-line, .act-metrics, .act-actions, .act-chips, .act-filters { display: flex; flex-wrap: wrap; align-items: center; gap: .4rem .7rem; }
.act-metrics div { display: flex; gap: .5rem; align-items: center; }
.act-metrics dd, .act-seq { font-variant-numeric: tabular-nums; }
.act-chips, .act-rows { list-style: none; padding: 0; }
.act-criteria { padding-inline-start: 1.25rem; }
.act-chip { display: inline-block; max-inline-size: 100%; padding: 0 .45rem; border: 1px solid var(--line); border-radius: var(--radius-button); font-size: .8rem; }
.act-chip:is([data-status="active"],[data-status="running"]) { background: var(--primary-soft); border-color: var(--line-strong); }
.act-chip:is([data-status="approved"],[data-status="already_verified"],[data-status="verified_passed"]) { color: var(--success-text); }
.act-chip:is([data-status="waiting"],[data-status="verification_unavailable"]) { color: var(--warning-text); border-style: dashed; }
.act-chip:is([data-status="failed"],[data-status="verified_failed"]), .act-view [role="alert"] { color: var(--danger-text); }
.act-row { display: grid; gap: .4rem; padding: .65rem 0; border-block-start: 1px solid var(--line); }
.act-task-id { font-size: .76rem; font-weight: 400; }
.act-text, .act-exact, .act-code { white-space: pre-wrap; overflow-wrap: anywhere; }
.act-exact, .act-code { font-family: var(--font-mono); }
.act-code { margin-block: .35rem; padding: .5rem .65rem; border-radius: var(--radius-field); background: var(--bg); font-size: .8rem; }
.act-seq { color: var(--muted); }
.act-editor { border-block: 1px solid var(--line); padding: .55rem 0; }
.act-editor[open] > * + * { margin-block-start: .55rem; }
:where(.act-drawer, .activity-drawer, .action-card) summary { cursor: pointer; }
.act-notice { padding: .55rem .65rem; border: 1px solid var(--line-strong); border-radius: var(--radius-field); background: var(--primary-soft); }
.act-form > label, .act-field { display: grid; gap: .3rem; min-inline-size: 0; }
.act-form textarea { min-height: 0; resize: vertical; }
.act-question { display: grid; gap: .5rem; min-inline-size: 0; border: 1px solid var(--line); border-radius: var(--radius-field); padding: .45rem .65rem .65rem; }
.act-question legend { max-inline-size: 100%; font-weight: 600; }
.act-choice-list { display: flex; flex-wrap: wrap; gap: .4rem; }
.act-choice { display: flex; align-items: center; gap: .45rem; cursor: pointer; }
.act-choice input { margin-inline: 0; }
.act-filters { align-items: end; }
.act-filters .act-field { flex: 1 1 10rem; }
@media (max-width: 27rem) {
  .act-facts { grid-template-columns: minmax(0, 6rem) minmax(0, 1fr); }
  .act-tabs button { padding-inline: .5rem; }
}
`;
