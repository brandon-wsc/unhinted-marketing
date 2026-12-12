# Design (in-repo)

> **Format:** docs + tokens inventory + Penpot Core file. **Runtime applied** — [`web/src/index.css`](../../web/src/index.css) carries the harness desk tokens.  
> **Primitives:** [`.agents/skills/web-ui-system`](../../.agents/skills/web-ui-system/SKILL.md)

| Doc / file | Job |
|------------|-----|
| [BRIEF.md](./BRIEF.md) | Positioning + shell vs craft voice |
| [TOKENS.md](./TOKENS.md) | Live harness desk tokens + `muted` / `accent` / `secondary` wash rules |
| [`.mcp.json`](../../.mcp.json) | Project-scoped Penpot MCP pointer — setup in [Penpot MCP runbook](#penpot-mcp-local-runbook) |

### Penpot page inventory (2026-08 redesign)

| Page | Contents |
|------|----------|
| Library | Token swatches (light + dark, renamed `token (mode)`), type scale (IBM Plex Sans / Noto Sans HK), component set: buttons (incl. **primary / loading** = spinner + label, 50% opacity), badges, inputs (incl. **field error** = destructive border + soft ring + inline `destructive-foreground` line under the control; required labels carry a red `*`, optional fields say 選填 — no native browser bubbles; **error copy says what to enter** — 要填X / "Enter a X" per field, never a generic "this field is required"), question cards, agent action trail (voice accent), chat bubbles, tabs, icon buttons (akar send / stop), theme switch, **receipts** (`published` / `failed` / `stubbed`) + `ConfirmGate / image-required`, **AnglePickCard** (ADR 0030 bundled recommend: persona + format chips + angles; voice-border) and **InterruptCard** (ADR 0036: Discard | Execute, format locked; **`/ edit`** variant — parked rows are editable: 文案 / 出圖計劃 pencils open the copy / image dialogs; the image dialog gains a **parked** state with generate/upload/add/delete disabled). **Accent = voice hover wash**; secondary is the resting gray wash; muted is solid gray — see [TOKENS.md](./TOKENS.md). |
| Login · Register | Orderly centered auth card; exactly ONE corner craft signal (voice ✳ + “Boss yaps. Agent posts.” / 「腦細要Growth 我哋秒Post」). Required labels marked `*`; org name stays 選填. |
| Setup | On-prem first-run wizard (ADR 0026): `0 welcome` · `1 account` (org name is **選填** — backend falls back to “{display name}'s Company”) · `2 instance` · `3 instance smtp` · `4 llm` · `5 done`, plus **`1 account · validation`** — the inline field-error state (destructive border + ring + message under the field, focus moves to first invalid; top `Alert` is API errors only). |
| Session — split | Desktop 1440: `empty` (landing + recommended questions), **`recommend`** (ADR 0030 `angle_gate` park — bundled AnglePickCard; preview pane empty until draft), `preview` (chat + action trail + interrupt card Discard | 出圖, format locked; preview pane with IG mock, revision/dirty badges, Confirm gate with serious copy); `generating` (same desk, interrupt **出圖** becomes spinner + 「出緊圖…」, Discard disabled); composer card stacks textarea then send/stop icon row (not overlaid on the textarea corner); queue tucks above the card. **Real publish (ADR 0022):** `published` (success receipt + 「喺 Instagram 睇」; edit row hidden; badge 已出) and `failed` (destructive receipt + 「再確認」; session stays unconfirmed) |
| Session — paged | Mobile 390: `record` (history), `chat` (same composer stack + queue tuck), **`recommend`** (AnglePickCard in the thread), `preview` (IG mock + Confirm gate), **`published` / `failed`** (same receipt states as split) |
| Dialogs | Edit copy … UserMenu — desktop dropdown / mobile dialog (theme = light/dark switch, no system mode). Order: identity → 語言 → 外觀 → **帳戶** + **公司設定** (same section) → **平台** (platform only; not 管理後台) → **登出** (destructive). **Remove member** confirm · **Disconnect Instagram** confirm · **Switch to S3** (ink primary) · **Clean local files** (destructive outline) |
| Company settings | Desktop 1440: shell from UserMenu — shipped sidebar **Voice / Products / Members / Approvals / Models / Instagram / Storage**. Frames: Voice; Products Org / Mine; Members; Approvals queue (diff + approve/decline). **Instagram (ADR 0022):** `empty` · `connecting` · `connected` · `expired` · **`needs app`** (BYO Meta app guided card: 3 steps, read-only callback URL + Copy, Standard Access info note, admin CTA) · **`needs app · viewer`** (same card, muted admin note instead of CTA) · **`ready`** (Connect + mode caption — relay disclosure lands here later) · **`manual token`** (Connect + expanded advanced paste-token disclosure). **Storage (ADR 0025):** `local` · `copying` · `ready` · `s3 grace` · `s3`. Editor-only. Spec: [knowledge/UI.md](../knowledge/UI.md). |
| Account | `/account` user-level settings from UserMenu ([ADR 0046](../adr/0046-account-settings-profile.md)) — separate from org-scoped Company settings. Centered `max-w-2xl` column, no sidebar. First panel **Profile**: editable display name (required `*`, inline field error for validation — API errors go to a top `Alert variant="destructive"`, saved to `Alert variant="success"`), read-only email / joined (`bg-secondary` wash, copyable), org list with role badges (same variants as Members). Grows later: password, sessions. |
| Invite accept | Desktop 1440 AuthLayout card: A logged out · B ready · C email mismatch (destructive Alert: explain signed-in email ≠ invite, no invited address, **Sign out** stays on `/invite/:token`) · D invalid · **E already in org (409)**. Title + body **inside** the card; actions **bottom-right** (outline left · primary right). Footer **left-aligned** outside. Public preview: invited email + company name ([ADR 0014](../adr/0014-invite-public-preview.md)). Spec: [knowledge/UI.md](../knowledge/UI.md). |
| Platform | Platform admin (`/system`), not tenant settings. Desktop 1440: record tabs share a **resizable master-detail split** — the detail card mounts only on row selection (default ≤300px / ⅓ container) and its left border seam doubles as the drag bar (ratio persisted per tab); `bg-accent` marks the selected row. **LLM 呼叫 · detail** (meta grid 時間/狀態/耗時/模型/來源 ｜ TTFT/Temperature/估算成本/類型/標記, token stats incl. Cache, Turn / Session cross-links, prompt blocks on `bg-secondary`; the standalone 9-col **· list** board is now just the column inventory — runtime always shows the condensed list). **Node steps · detail** (same split; output pre + LLM-call list). **Research · detail** (same split; condensed turns table 時間/Semantic/rule_pass/Queries/Hits; Turn 明細 card = fact rows incl. turn id, queries list, signal cards with `q:` / url / excerpt; source chip `bg-secondary`). **Session Trace** (summary / messages / revisions + grounding / turns; selected revision `border-voice-border` + `bg-accent`). **Instance** (editor form — bare `bg-background` column `max-w-lg`, zh-HK labels: Instance URL → 邀請電郵發送方式 → SMTP block → **訊號擷取** section (switch + 2×2 interval grid) → **Instagram app** (OAuth 模式 + BYO app id/secret) → 3 read-only CopyField rows on `bg-secondary` wash → sticky SaveBar `bg-background` + `border-t`, Save left-aligned; viewer = same column minus SaveBar + `info` alert + `bg-secondary` read-only fields). Status: ok = `success-soft`, error = `destructive-soft`, cancelled / empty / fallback = voice wash. **Mobile 390:** list full-width; detail is a right sheet over a scrim (narrow only, ~92vw so a sliver of the list peeks behind). |

**Preview while image-parked:** if the open revision has no ready primary image and the session is `awaiting_image_ok`, the right pane stays the Instagram preview. The image slot is a dashed soft square (待出圖 / 「圖未出」). Execute (`POST /resume-image`) puts a spinner and 「出緊圖…」 in that same slot. The header is one status name. The footer hides Apply / 確認出街 and points at Discard | 出圖 in chat. Format lock stays on the chat card; the preview does not repeat it. A parked revise keeps the slot with no spinner. See the UI note on [ADR 0004](../adr/0004-stop-discard-and-image-resume.md). Pending copy lands before Execute ([ADR 0036](../adr/0036-image-direction-new-script.md)).

Tenant KB CRUD is **Company settings**, not `/system`. The platform console is the **System** page above.

**Voice / copy craft:** [VOICE.md](../VOICE.md) — captions, not chrome.

## Change rule

1. Lock intent here (and in Penpot when chrome layout changes).
2. Then patch `web/src/index.css` / fonts / logo to match.
3. Prefer semantic utilities — no parallel palette in JSX.

## Penpot MCP (local runbook)

The Core file is reached through the local `@penpot/mcp` server. [`.mcp.json`](../../.mcp.json) points agents at it (project scope — approve the server on first use).

1. Start it with `npx -y @penpot/mcp@next`. The version must match the Penpot web version — Penpot 2.20.0 pairs with the `@next` dist-tag (`latest` is 2.15.4 and triggers a mismatch warning). Runtime installs under `~/.cache/penpot-mcp/<version>`.
2. Ports: 4400 plugin server, 4401 MCP Streamable HTTP (`/mcp`), 4402 plugin WebSocket.
3. In Penpot, load the plugin from `http://localhost:4400/manifest.json` and connect it. Keep the plugin tab open and the Penpot tab active — the server drops the connection otherwise.
4. Machine-specific or credentialed MCP config stays in the harness's user-scope config, never in this repo.

The old standalone `~/Projects/penpot-mcp` clone is deprecated (MCP now lives in the Penpot monorepo); do not run it on these ports.
