---
name: docenty-bot-knowledge-ingest
description: "Use when a user wants to add a document — PDF, images, scanned/photographed pages, spreadsheet — to their Docenty chatbot's knowledge. Claude parses it locally into structured Markdown and ingests it; the server does no OCR."
---

# Docenty Bot Knowledge Ingest — Claude Playbook

This playbook covers the full workflow for ingesting a document (PDF, image, spreadsheet, scanned page, etc.) into a Docenty chatbot's knowledge base. Claude prepares structured Markdown from source content it can actually access; the Docenty endpoint stores that Markdown for retrieval. Host file access and image-byte extraction vary. Never claim an unread attachment was parsed or invent its contents.

---

## Prerequisites

- MCP tools available: `list_my_bots`, `ingest_markdown`, `upload_media_content`, `test_answer`.
- User has Owner or Manager role on the target bot. The server enforces this — a 403 means the user lacks write access.

---

## Step 1 — Identify the target bot

Call `list_my_bots` to retrieve the user's accessible bots (name, `bot_uid`, role). Confirm which bot the user wants to add the document to, and verify the user has a write role (`Owner` or `Manager`).

```
list_my_bots()
# → [{bot_uid: "b1", name: "환불봇", role: "Manager"}, ...]
```

If the user does not specify a bot, ask them to select one from the list.

---

## Step 2 — Parse the source into structured Markdown

Read the source file with Claude's multimodal ability. Apply these rules:

- **PDF / scanned pages**: OCR each page. Preserve reading order. If a page is a photograph or scan of text, transcribe it accurately.
- **Tables**: Convert to Markdown tables (`| col | col |`). Preserve all cell values, including units and footnotes.
- **Headings / sections**: Map heading hierarchy to `#` / `##` / `###`. Use the document's own headings; do not invent section names.
- **Lists**: Preserve bullet/numbered lists exactly.
- **Figures with text**: Transcribe any text in the figure. Add a short `[그림: <description>]` caption below.
- **Figures without text (photos, charts)**: Write a 1–2 sentence description in Korean or English (match the document language): `[그림: 제품 정면 사진, 흰색 바탕에 로고 중앙 배치]`.
- **Spreadsheets**: Convert each sheet to a Markdown table. If a sheet is too wide (> 10 cols), split into multiple tables by logical group.
- **Remove**: headers/footers with page numbers, watermarks, repeated boilerplate that adds no information.

Produce **one single, clean Markdown document** — this is the canonical searchable text that will be chunked and vectorized.

### Worked example — PDF product manual

Input: 12-page PDF (scanned), Korean, contains a spec table, a wiring diagram, a warranty section.

Output Markdown (excerpt):

```markdown
# 제품 설치 매뉴얼 — 모델 XR-200

## 사양

| 항목 | 값 |
|---|---|
| 정격 전압 | AC 220V / 60Hz |
| 소비 전력 | 1,800W |
| 무게 | 4.2kg |
| 크기 (W×D×H) | 310×220×180mm |

## 배선 다이어그램

[그림: 4단자 배선 다이어그램. L(갈), N(파), 접지(녹/황), 출력(적). 단자 간격 5mm.]

## 설치 순서

1. 벽면에 브라켓을 수평으로 고정한다 (M6 볼트 4개, 토크 8N·m).
2. 본체를 브라켓 상단 후크에 걸고 하단 나사를 조인다.
3. 전원선을 단자대에 순서대로 연결한다 (배선 다이어그램 참조).
4. 전원을 인가한 뒤 LED 점등을 확인한다.

## 보증

제품 구입일로부터 **1년** 보증. 단, 사용자 과실·외부 충격·침수는 보증 제외.
```

---

## Step 3 — Upload original images (if the document has figures that should appear in answers)

For each figure/photo that the user wants surfaced in chatbot answers (not just described as text), upload the original image file.

1. Obtain the actual image bytes through the host's available file capabilities. If the host cannot provide bytes, explain that limitation; do not invent base64 or read unrelated local paths.
2. After the host has confirmed that the user's instruction covers this upload, call `prepare_mutation(action="upload_media_content", arguments={...})` with the exact upload arguments (excluding `confirmation_token`). Give its single-use token to `upload_media_content(bot_uid, file_name="diagram.png", content_type="image/png", content_base64=..., confirmation_token=...)`. The tool accepts PNG/JPEG/WebP/GIF up to 5 MiB and performs the signed PUT using the backend's required `application/octet-stream` transport type.
3. Retain the returned `file_ref` and `upload_receipt` together. The receipt is valid for 15 minutes and only for the issuing bot and filenames. Treat it as an opaque upload capability; do not print it in the user-facing explanation.
4. Reference the filename in Markdown: `![배선 다이어그램](diagram.png)`. Hand the reference and receipt to ingestion. Upload alone does not mean the image was attached to a knowledge item or will appear in an answer.

The current helper uploads one image per call. A receipt binds that call's filenames; do not combine references from separate receipts into one ingestion request. Use separate source ingestions when needed until batch upload is supported.

If the user does not want images in answers (text-only bot), skip this step.

---

## Step 4 — Confirm the intended content and target

Present the user with:

- **Source title** (the label that will appear in the knowledge source list).
- **First ~30 lines** of the generated Markdown.
- **Attachment list** (filenames uploaded, if any).
- **Action**: State whether this adds a source or replaces the exact existing source UID and title. Ask for confirmation only if the user's authorization does not already cover that action.

Use the user’s existing instruction as authorization when it clearly covers this target and content. Ask only when the target, replacement, or intended content remains unclear; do not repeatedly request permission for an already authorized ingestion. In either case the host must keep the approval boundary outside autonomous model control, then prepare the exact ingestion arguments with `prepare_mutation`.

If the user requests edits to the Markdown (corrections, additions, section removal), apply them and show the preview again.

---

## Step 5 — Ingest

Call `ingest_markdown` with the approved content:

```
ingest_markdown(
    bot_uid="b1",
    source_title="XR-200 설치 매뉴얼",
    markdown="# 제품 설치 매뉴얼 ...",      # full Markdown string
    file_refs=[{"fileName": "diagram.png", "fileType": "image/png"}],
    source_uid=None,                        # omit for new; give the existing uid to replace
    upload_receipt=receipt,                  # exact receipt from this upload; omit without files
    confirmation_token=confirmation_token,  # one-use token bound to every argument above
)
```

Obtain `confirmation_token` immediately before this call with
`prepare_mutation(action="ingest_markdown", arguments={...})`. The `arguments` object must match every
ingestion argument above except `confirmation_token`; changed content or targets require a new preparation.

To replace an existing source, first find it with `list_knowledge_sources` and use its exact
`source_uid`. Reusing only `source_title` creates a new source; a matching title is not a replacement key.
Replacement preserves previous versions for `list_knowledge_versions` / `rollback_knowledge_version`.

### Visibility (customer / staff)

Every source has a visibility scope. `scope="customer"` (default for new sources) is used in answers to
customers. `scope="internal"` is staff-only: it is never used in customer answers. Upload internal criteria,
prices, staff procedures and anything a customer must not see with `scope="internal"`. When replacing a
source (`source_uid`), omitting `scope` keeps its current scope.

Check the current scope in `list_knowledge_sources` (`docMeta.scope`; missing = customer) and change it with
`set_source_scope(bot_uid, source_uid, scope, confirmation_token)` (prepare with
`prepare_mutation(action="set_source_scope", ...)`). Owner/Manager only. Sources managed by the A/S library
return 409 and must be changed in the console's A/S library.

`scope="internal"` uploads are checked before anything is sent: if the server does not report scope
support (no `docMeta` in `list_knowledge_sources`, or the bot has no sources yet), nothing is uploaded
and an error says so — a server without scope support would store the document as customer.
After upload, `ingest_markdown` also checks the scope in the stored item it returns. If it differs
(repair-guide/HQ-rule kinds can't be customer), the document is already saved: check
`list_knowledge_sources` and fix it with `set_source_scope` or delete it in the console. If an upload
with `scope` fails mid-way (e.g. indexing error), the document may already be saved with an unverified
scope — check `list_knowledge_sources` before retrying. In operator (BE) mode, uploads with `scope`
and `set_source_scope` are refused; use the user-token (FE) mode. Re-uploading an A/S-library source (`source_uid`) also returns 409.

The current BE route returns the stored item after attempting indexing. Do not expect a `task_uid`
from this route. An error may mean storage succeeded but indexing failed; inspect source/version
state before retrying so a failed request does not create an unintended duplicate.

---

## Step 6 — Verify

Confirm the source and active version with `list_knowledge_sources`, then prepare the exact question with
`prepare_mutation(action="test_answer", arguments={...})` and call `test_answer`
with a question that the newly added document should answer:

```
test_answer(bot_uid="b1", question="XR-200 정격 전압이 몇 볼트예요?")
# → {answer: "AC 220V / 60Hz입니다.", matched_skill: ..., response_time_ms: ...}
```

Check retrieved `sources` and the separately ordered `citation_sources` before reporting grounded success. Citation indices refer to `citation_sources`, not the retrieval array. If the answer is wrong or empty, inspect the active source, current chunk content and reported errors. Do not assert indexing is still running without an actual pending task. Do not repeat a write just because answer verification failed.

---

## Tenant and security rules

- Only ingest into bots that appear in `list_my_bots` for the user. **Never supply `ws_uid` or `acnt_uid` manually** — the server derives these from the `bot_uid` (IDOR-safe).
- Do not ingest confidential or credential content (private keys, passwords, personal data beyond what the user intends for the chatbot).
- If the user asks to ingest into a bot they do not own or manage, explain that they need Owner or Manager role and stop.
- `source_uid` replacement is destructive for that source's existing chunks. Confirm with the user before replacing an existing source.
