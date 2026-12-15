"""Styles for the compact Hub observation card."""

COMPACT_CARD_CSS = """
.session.dmh { position: relative; display: block; padding: 10px 12px; border-radius: 14px;
  background: var(--neko-popup-bg, rgba(255,255,255,.72));
  box-shadow: 0 2px 10px rgba(34,55,81,.08); }
.session.dmh[data-tone="warn"] { box-shadow: inset 2px 0 0 var(--nk-primary-ink, #40c5f1); }
.session.dmh[data-status="stopped"] { border-style: dashed; }
.dmh-main { min-width: 0; }
.dmh-r1 { display: flex; align-items: center; gap: 7px; height: 22px; min-width: 0; }
.dmh-source { width: 20px; height: 20px; flex: none; display: grid; place-items: center;
  border-radius: 50%; background: var(--nk-primary-soft, rgba(64,197,241,.18));
  color: var(--nk-primary-ink, #215f97); font-size: 9px; font-weight: 800; }
.dmh-name { font-size: 12px; font-weight: 650; white-space: nowrap; }
.dmh-chip { height: 20px; display: inline-flex; align-items: center; padding: 0 8px;
  border-radius: 999px; font-size: 11px; font-weight: 650; white-space: nowrap; }
.dmh-chip.running { color: var(--nk-primary-ink, #215f97); background: var(--nk-primary-soft, rgba(64,197,241,.18)); }
.dmh-chip.warn { color: var(--nk-warn, #8f5606); background: var(--nk-warn-soft, rgba(143,86,6,.1)); }
.dmh-chip.danger { color: var(--nk-danger, #b02240); background: var(--nk-danger-soft, rgba(176,34,64,.1)); }
.dmh-chip.done { color: var(--nk-ok, #0f7550); background: var(--nk-ok-soft, rgba(15,117,80,.1)); }
.dmh-chip.muted { color: var(--neko-popup-text-sub, #71717a); background: var(--neko-hud-subtle-bg, #f4f4f5); }
.dmh-risk { height: 20px; display: inline-flex; align-items: center; padding: 0 7px; border-radius: 999px;
  background: var(--nk-danger-soft, rgba(176,34,64,.1)); color: var(--nk-danger, #b02240);
  font-size: 10px; font-weight: 750; white-space: nowrap; }
.dmh-risk.warn { background: var(--nk-warn-soft, rgba(143,86,6,.1)); color: var(--nk-warn, #8f5606); }
.dmh-risk.muted { background: var(--neko-hud-subtle-bg, #f4f4f5); color: var(--neko-popup-text-sub, #71717a); }
.dmh-time { margin-left: auto; font-size: 12px; color: var(--nk-ink-2, #49617f);
  font-variant-numeric: tabular-nums; white-space: nowrap; }
.dmh-fold { width: 22px; height: 22px; flex: none; border: 0; border-radius: 6px;
  background: transparent; color: var(--nk-ink-2, #49617f); cursor: pointer; font-family: inherit; }
.dmh-goal { display: block; width: 100%; margin: 6px 0 0; padding: 0; border: 0;
  background: transparent; color: var(--nk-ink, #223751); text-align: left;
  font-size: 15px; font-weight: 500; line-height: 1.4; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; cursor: pointer; font-family: inherit; }
.dmh-act { display: flex; align-items: center; gap: 5px; margin-top: 4px; height: 18px; min-width: 0; }
.dmh-act-icon { flex: none; color: var(--nk-icon, #3a86c5); font-size: 12px; }
.dmh-act-text { flex: 1; min-width: 0; color: var(--nk-ink-2, #49617f); font-size: 12px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.dmh-sub-toggle { height: 20px; flex: none; padding: 0 7px; border: 0; border-radius: 999px;
  background: var(--nk-primary-soft, rgba(64,197,241,.18)); color: var(--nk-primary-ink, #215f97);
  font-size: 10px; font-weight: 650; white-space: nowrap; cursor: pointer; font-family: inherit; }
.dmh-subs { display: grid; gap: 0; margin: 8px 0 0 9px; padding-left: 10px;
  border-left: 1px solid var(--nk-line, rgba(108,168,214,.6)); }
.dmh-sub { height: 26px; display: flex; align-items: center; gap: 6px; min-width: 0; font-size: 11px; }
.dmh-dot { width: 7px; height: 7px; flex: none; border-radius: 50%; background: var(--nk-ink-3, #536981); }
.dmh-dot.error { background: var(--nk-danger, #b02240); }
.dmh-sub-name { flex: none; color: var(--nk-ink, #223751); font-weight: 550; }
.dmh-sub-act { flex: 1; min-width: 0; color: var(--nk-ink-2, #49617f); white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; }
.dmh-sub-state { flex: none; color: var(--nk-ink-3, #536981); font-size: 10px; }
.dmh-sub-time { flex: none; color: var(--nk-ink-3, #536981); font-size: 10px; }
.dmh-more { height: 22px; display: flex; align-items: center; color: var(--nk-ink-3, #536981); font-size: 10px; }
"""
