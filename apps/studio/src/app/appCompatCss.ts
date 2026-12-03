export const APP_COMPAT_CSS = `
.app-shell {
  color-scheme: dark;
  --surface: var(--bg-panel);
  --border: var(--line);
  --accent: var(--primary);
  --studio-success: #86d8a5;
  --studio-warning: #f0bf75;
  --studio-danger: #ff9a94;
}
.app-shell .shell-layout { grid-template-columns: var(--sidebar-width) var(--sidebar-gutter) minmax(0, 1fr) var(--activity-width); }
.app-shell .workspace-canvas { grid-template-rows: minmax(56px, auto) var(--canvas-notes,) minmax(0, 1fr) var(--bottom-row,); }
.canvas-toolbar .primary-toolbar { min-width: 0; }
.canvas-toolbar .primary-toolbar span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.canvas-toolbar .primary-toolbar svg, .orch-run-status { flex: 0 0 auto; }
.canvas-toolbar .orch-command-strip { justify-content: flex-end; flex-wrap: wrap; gap: 2px; }
.orch-command-strip > .frame-icon-button { width: 28px; height: 28px; }
.orch-run-status { text-transform: capitalize; }
.orch-run-status[data-status="running"], .orch-run-status[data-status="pausing"] { color: #87ccef; }
.orch-run-status[data-status="waiting_approval"], .orch-run-status[data-status="waiting_clarification"], .orch-run-status[data-status="paused"] { color: var(--studio-warning); }
.orch-run-status[data-status="verified"], .orch-run-status[data-status="already_verified"] { color: var(--studio-success); }
.orch-run-status[data-status^="failed"] { color: var(--studio-danger); }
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
.hivo-slash-item .hivo-slash-reason { color: var(--studio-warning); }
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
.orch-settings-host .smm-backdrop { background: rgba(10, 10, 10, .72); backdrop-filter: blur(8px); }
.orch-settings-host .smm-dialog { width: min(780px, 96vw); border-radius: 20px; box-shadow: var(--shadow); }
.orch-settings-host .smm-badge.smm-tone-ok { color: var(--studio-success); }
.orch-settings-host .smm-badge.smm-tone-warn { color: var(--studio-warning); }
.orch-settings-host .smm-badge.smm-tone-error, .orch-settings-host .smm-error { color: var(--studio-danger); }
.orch-settings-host .toggle-setting input, .orch-dialog .toggle-setting input { width: auto; }
.orch-settings-host .settings-preferences > p { margin: 0; }
.orch-dialog, .workspace-path-dialog.studio-dialog {
  color-scheme: dark; color: var(--text); background: var(--bg-panel); border: 1px solid var(--line); border-radius: 20px;
  width: min(460px, calc(100vw - 36px)); max-height: calc(100vh - 36px); padding: 18px; box-shadow: var(--shadow);
}
.orch-dialog::backdrop, .workspace-path-dialog.studio-dialog::backdrop { background: rgba(10, 10, 10, .72); backdrop-filter: blur(8px); }
.orch-dialog h2, .workspace-path-dialog h2 { margin: 0; }
.orch-dialog p, .workspace-path-dialog p { color: var(--muted); }
.workspace-path-dialog input { margin-top: 5px; }
.workspace-path-dialog .dialog-actions, .orch-dialog .settings-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 12px; }
@media (max-width: 1050px) {
  .app-shell .shell-layout { grid-template-columns: min(var(--sidebar-width), 34vw) var(--sidebar-gutter) minmax(0, 1fr); }
  .shell-layout > aside.activity-drawer { position: fixed; inset: 44px 0 0 auto; width: min(390px, calc(100vw - 72px)); z-index: 35; }
  .canvas-toolbar { flex-wrap: wrap; gap: 2px 6px; }
  .canvas-toolbar .orch-command-strip { margin-inline-start: auto; }
}
@media (max-width: 560px) {
  .app-shell .shell-layout { grid-template-columns: min(var(--sidebar-width), 36vw) var(--sidebar-gutter) minmax(0, 1fr); }
  .canvas-toolbar, .hero-panel, .hero-panel.session-active { padding-inline: 8px; }
  .composer-input-actions .composer-input-left, .composer-input-actions { flex-wrap: wrap; }
  .composer-input-right { margin-inline-start: auto; }
  .app-shell .bottom-drawer { margin-inline: 4px; padding: 8px; }
}
`;

export const ACTIVITY_CSS = `
:where(.activity-drawer, .action-card) {
  --act-bg: var(--oc-surface, var(--surface, Canvas));
  --act-text: var(--oc-text, var(--text, CanvasText));
  --act-muted: var(--oc-text-muted, var(--muted, color-mix(in srgb, var(--act-text) 76%, transparent)));
  --act-line: var(--oc-border, var(--border, color-mix(in srgb, var(--act-text) 24%, transparent)));
  --act-accent: var(--oc-accent, var(--accent, Highlight));
  --act-success: var(--studio-success, var(--act-text));
  --act-warning: var(--studio-warning, var(--act-text));
  --act-danger: var(--studio-danger, var(--act-text));
  --act-wash: var(--oc-accent-soft, color-mix(in srgb, var(--act-accent) 11%, transparent));
}
:where(.activity-drawer, .action-card) :where(h2,h3,h4,p,ol,ul,dl,dd,pre,fieldset) { margin: 0; }
:where(.activity-drawer, .action-card) :where(p,dd,li,legend,code,strong) { overflow-wrap: anywhere; }
:where(.activity-drawer, .action-card) :where(button,select,input,textarea) { font: inherit; color: inherit; }
:where(.activity-drawer, .action-card) :where(button,select,input,textarea,summary,[tabindex]):focus-visible { outline: 2px solid var(--act-accent); outline-offset: 2px; }
:where(.activity-drawer, .action-card) :where(button,select,input,textarea) { accent-color: var(--act-accent); }
:where(.activity-drawer, .action-card) ::selection { background: var(--act-wash); color: var(--act-text); }
.act-drawer-head { display: flex; align-items: center; justify-content: space-between; gap: .75rem; padding: .8rem 1rem .35rem; }
.act-drawer-head h2 { font-size: 1.05rem; font-weight: 650; }
:where(.activity-drawer, .action-card) button { cursor: pointer; border: 1px solid var(--act-line); background: transparent; padding: .38rem .65rem; border-radius: .35rem; }
:where(.activity-drawer, .action-card) button:hover:not(:disabled) { background: var(--act-wash); }
:where(.activity-drawer, .action-card) button:disabled { cursor: default; opacity: .6; }
:where(.activity-drawer, .action-card) .act-close { display: grid; place-items: center; padding: .4rem; border-color: transparent; }
.act-tabs { display: flex; gap: .25rem; flex-wrap: wrap; padding: 0 .75rem; border-block-end: 1px solid var(--act-line); }
.act-tabs button { border: 0; border-block-end: 2px solid transparent; border-radius: .35rem .35rem 0 0; color: var(--act-muted); }
.act-tabs button[aria-selected="true"] { color: var(--act-text); border-block-end-color: var(--act-accent); font-weight: 650; }
.act-panel { flex: 1; min-block-size: 0; padding: 1rem; overflow: auto; overscroll-behavior: contain; scrollbar-color: var(--act-line) transparent; }
.act-view, .act-section, .act-view-head, .act-form { display: grid; align-content: start; gap: .6rem; min-inline-size: 0; }
.act-view { gap: 1.25rem; }
.act-section h3, .act-view-head h3 { font-size: 1rem; }
:where(.activity-drawer, .action-card) h4 { font-size: .875rem; font-weight: 650; }
.act-muted, .act-empty, .act-facts dt { color: var(--act-muted); }
.act-facts { display: grid; grid-template-columns: minmax(0, 7rem) minmax(0, 1fr); align-items: baseline; gap: .35rem .75rem; }
.act-status-line, .act-metrics, .act-actions, .act-chips, .act-filters { display: flex; flex-wrap: wrap; align-items: center; gap: .4rem .7rem; }
.act-metrics div { display: flex; gap: .5rem; align-items: center; }
.act-metrics dd, .act-seq { font-variant-numeric: tabular-nums; }
.act-chips, .act-rows { list-style: none; padding: 0; }
.act-criteria { padding-inline-start: 1.25rem; }
.act-chip { display: inline-block; max-inline-size: 100%; padding: 0 .45rem; border: 1px solid var(--act-line); border-radius: .4rem; font-size: .8rem; }
.act-chip:is([data-status="active"],[data-status="running"]) { background: var(--act-wash); border-color: var(--act-accent); }
.act-chip:is([data-status="approved"],[data-status="already_verified"],[data-status="verified_passed"]) { color: var(--act-success); }
.act-chip:is([data-status="waiting"],[data-status="verification_unavailable"]) { color: var(--act-warning); border-style: dashed; }
.act-chip:is([data-status="failed"],[data-status="verified_failed"]) { color: var(--act-danger); }
.act-row { display: grid; gap: .4rem; padding: .65rem 0; border-block-start: 1px solid var(--act-line); }
.act-task-id { font-size: .76rem; font-weight: 400; }
.act-text, .act-exact, .act-code { white-space: pre-wrap; overflow-wrap: anywhere; }
.act-code { margin-block: .35rem; padding: .5rem .65rem; border-radius: .35rem; background: color-mix(in srgb, var(--act-text) 5%, var(--act-bg)); font-size: .8rem; }
.act-seq { color: var(--act-muted); }
.act-editor { border-block: 1px solid var(--act-line); padding: .55rem 0; }
.act-editor[open] > * + * { margin-block-start: .55rem; }
:where(.activity-drawer, .action-card) summary { cursor: pointer; }
.act-notice { padding: .55rem .65rem; border: 1px solid var(--act-line); border-radius: .35rem; background: var(--act-wash); }
.act-form > label, .act-field { display: grid; gap: .3rem; min-inline-size: 0; }
.act-form :where(textarea,input[type="text"]), .act-field :where(input,select) { box-sizing: border-box; inline-size: 100%; min-inline-size: 0; border: 1px solid var(--act-line); border-radius: .35rem; padding: .4rem .55rem; background: var(--act-bg); caret-color: var(--act-accent); }
.act-form textarea { resize: vertical; }
.act-actions .act-primary { border-color: var(--act-accent); background: var(--act-wash); font-weight: 600; }
.act-question { display: grid; gap: .3rem; min-inline-size: 0; border: 1px solid var(--act-line); border-radius: .35rem; padding: .35rem .65rem .65rem; }
.act-question legend { max-inline-size: 100%; font-weight: 600; }
.act-choice { display: flex; align-items: baseline; gap: .45rem; cursor: pointer; }
.act-choice input { margin-inline: 0; }
.act-filters { align-items: end; }
.act-filters .act-field { flex: 1 1 10rem; }
@media (max-width: 27rem) {
  .act-facts { grid-template-columns: minmax(0, 6rem) minmax(0, 1fr); }
  .act-tabs button { padding-inline: .5rem; }
}
`;
