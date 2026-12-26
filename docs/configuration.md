# Configuration

All settings are fields on the frozen, validated `Config` pydantic model in
[`magi/core/config.py`](../src/magi/core/config.py). A deployment sets them in
a **YAML config file**, in **code** via `configure(...)`, or both — every path
validates names *and* types, so a typo fails at startup naming the key. See
[ADR 0004](adr/0004-typed-config-file-and-cli.md).

Only **secrets** come from the environment / `.env`. The effective values
(secrets masked) are printed at startup and by `magi config show`.

```mermaid
flowchart LR
    DEF[Config defaults] --> CFG[effective config]
    FILE[magi.yaml /<br/>$MAGI_HOME/config.yaml] --> CFG
    CODE[configure in code] --> CFG
    ENV[.env<br/>secrets only] --> CFG
    CFG --> APP[whole app reads the singleton]
```

## The config file

Keys are `Config` field names; groups are nested (`channels:`). Anything not
listed keeps its default.

```yaml
# ~/.magi/config.yaml  (or ./magi.yaml for a project-local deployment)
model_provider: llamacpp
llamacpp_base_url: http://127.0.0.1:8888/v1
lead_num_ctx: 128000
session_summary: true
memory_curation: true
channels:
  enabled: [api]
```

- **Lookup**: `./magi.yaml`, else `$MAGI_HOME/config.yaml`. `MAGI_HOME`
  defaults to `~/.magi` and also holds `.env`, skills, and logs.
- **Data root**: relative paths (`memory_dir`, `db_file`, …) resolve against the
  config file's directory, or `MAGI_HOME` when there is no file.
- **Precedence** (lowest → highest): defaults < config file(s) (later `-c`
  wins) < `configure()` in code < CLI flags. Nested groups (`sandbox:`,
  `skills:`, …) merge per key, so an overlay changes only the keys it sets.
- The repo's own deployment is [`magi.yaml`](../magi.yaml); containers layer
  [`docker/magi.docker.yaml`](../docker/magi.docker.yaml) on top (`--docker`).

## The `magi` CLI

```bash
magi setup                          # wizard → ~/.magi/config.yaml + ~/.magi/.env (0600)
magi doctor                         # config valid? backend reachable? extras installed?
magi config path                    # MAGI_HOME and the file in use
magi config show                    # every effective setting, secrets masked
magi config get channels.enabled    # one setting (secrets masked)
magi config set api_port 8001       # validated, atomic; YAML values: true, [a, b]
magi run                            # serve channels.enabled
magi run discord                    # or name the channel
magi run -c magi.yaml -c docker/magi.docker.yaml api   # explicit files, later wins
```

## In code

```python
from magi.core.config import configure

configure(model_provider="llamacpp", session_summary=True)
```

- `configure(**overrides)` validates every override against `Config` — an
  unknown field or a wrong-typed value raises `pydantic.ValidationError`, and a
  failed call changes nothing. It then mutates the shared singleton in place
  (the model is frozen so only this deliberate path can write).
- `derive(config, **overrides)` returns a validated copy without touching the
  singleton; `reset_config()` restores the defaults (tests use both).
- `load_config(path)` / `load_secrets(home)` are what the CLI uses; call them
  from a custom entrypoint to get the same file + `.env` behavior.

## Secrets (`.env` only)

These never belong in code. See [`.env.example`](../.env.example).

| Variable | Used for |
|---|---|
| `DISCORD_BOT_TOKEN` | Discord bot auth |
| `TELEGRAM_BOT_TOKEN` | Telegram bot auth (`telegram` extra) |
| `LITELLM_MASTER_KEY` | LiteLLM proxy auth |
| `LLAMACPP_API_KEY` | Only if `llama-server` runs with `--api-key` |
| `OPENAI_API_KEY` | Remote OpenAI-compatible serving (`model_provider="openai"` / `embeddings_provider="openai"`) |
| `QDRANT_API_KEY` | Qdrant auth (semantic memory / knowledge / item archive) |
| `API_AUTH_TOKEN` | Gates `/v1` with `Authorization: Bearer <token>` |
| `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | S3-backend object storage |
| `SEANIME_TOKEN` | Seanime server password (sent as `X-Seanime-Token`) |
| `TTS_API_KEY`, `STT_API_KEY` | Only if the voice sidecars require auth |

## Settings reference

Defaults shown are the engine defaults; the repo's `magi.yaml` overrides several
(notably `model_provider: llamacpp`, `session_summary: true`, `memory_curation: true`).

### Channels

| Field | Default | Notes |
|---|---|---|
| `channels.enabled` | `[api]` | What `magi run` serves when no channel is named: `api`, `discord`, `telegram`, `admin` (together, in one process), or `desktop` (alone) |
| `telegram_allowed_users` | `[]` | Numeric Telegram user ids allowed to chat; empty = nobody |

### Session search and delegation

| Field | Default | Notes |
|---|---|---|
| `session_search_enabled` | `False` | Index every turn in SQLite FTS5 and give the lead `search_sessions` |
| `session_index_path` | `data/session_index.db` | The index file (relative to the data root) |
| `delegation_enabled` | `False` | Give the lead `delegate_task` (isolated helper agent) |
| `delegate_timeout_seconds` | `120.0` | Hard cap per delegated task |
| `delegate_tool_call_limit` | `8` | Tool calls the helper may make |

### Sandbox (`run_command`)

| Field | Default | Notes |
|---|---|---|
| `sandbox.backend` | `off` | `docker` (hardened throwaway container) \| `local` (no isolation: only known read-only commands skip approval) \| `off` |
| `sandbox.approval` | `dangerous` | `always` (every command) \| `dangerous` (risky ones) \| `deny_dangerous` (risky ones refused) |
| `sandbox.allowed_users` | `[]` | Scoped ids that may run commands (`discord:123`, `telegram:42`, `api:me`); empty = nobody |
| `sandbox.timeout_seconds` | `60` | Per command |
| `sandbox.output_max_chars` | `8000` | Output cap (head + tail kept) |
| `sandbox.approval_ttl_seconds` | `600` | How long an approval id stays valid |
| `sandbox.workspace_dir` | `None` | Per-user workspaces root (`None` = `$MAGI_HOME/workspace`) |
| `sandbox.docker_image` | `python:3.14-slim` | Needs `bash` |
| `sandbox.docker_network` | `False` | Give containers network access |
| `sandbox.docker_memory` / `docker_pids` / `docker_cpus` | `1g` / `256` / `1.0` | Container limits |

### Skills and toolsets

| Field | Default | Notes |
|---|---|---|
| `skills.dirs` | `[]` | Extra SKILL.md directories, searched before `$MAGI_HOME/skills` |
| `skills.disabled` | `[]` | Skill names never offered (file or Python) |
| `skills.agent_write` | `propose` | `off` \| `propose` (evolution queue; needs `evolution_enabled`) \| `direct` (writes `$MAGI_HOME/skills`) |
| `toolsets.disabled` | `[]` | Lead tool groups to drop, e.g. `[http, websearch]` — see `magi skills list` |

### Model backends

| Field | Default | Notes |
|---|---|---|
| `model_provider` | `"litellm"` | `litellm` \| `llamacpp` \| `openai` \| `ollama` |
| `litellm_base_url` | `http://localhost:4000` | LiteLLM proxy gateway |
| `llamacpp_base_url` | `http://localhost:8080/v1` | Direct llama-server `/v1` |
| `openai_base_url` | `https://api.openai.com/v1` | Remote OpenAI-compatible server (`model_provider="openai"`) — OpenAI, OpenRouter, Together, a remote vLLM/llama-server, … |
| `ollama_host` | `http://localhost:11434` | Dormant fallback |
| `lead_model_id` | `qwen3.5-9b-llamacpp` | Lead/router brain id |
| `member_model_id` | `qwen3.5-9b-llamacpp` | Specialist member id |
| `lead_num_ctx` | `128000` | Context budget for assembly — **keep == llama-server `--ctx-size`** |
| `member_num_ctx` | `128000` | Same, for members |
| `model_temperature` | `None` | `None` = defer to backend launch flags |
| `model_extra_body` | `{}` | Extra request-body params (e.g. `chat_template_kwargs`, native sampling) |

> **`num_ctx` is a budget, not a runtime knob** for llama-server: the real window
> is fixed at launch and never transmitted per-request. Keep these equal to
> `--ctx-size`. (It *was* an Ollama runtime option.)

### Agent behavior

| Field | Default | Notes |
|---|---|---|
| `system_prompt` | `prompts/system.md` | Single-agent default brain |
| `tool_call_limit` | `12` | Hard cap on tool calls per run (bounds delegation loops); `None`/`0` = no limit |
| `http_allow_private_hosts` | `False` | SSRF guard for every tool that loads a URL it was given (`http_*`, media, vision, storage) and for inbound attachment URLs: loopback/private hosts are blocked on each redirect hop. `True` opens them all |
| `http_trusted_origins` | `[]` | Single local services those tools may reach anyway, e.g. `["http://127.0.0.1:8188"]` |
| `ctx_warn_ratio` | `0.75` | Warn when assembled context crosses this fraction of the window |

### Mood (pre-reply pass)

| Field | Default | Notes |
|---|---|---|
| `mood_enabled` | `False` | One tiny grammar-constrained call per turn predicts the reply's delivery mood — early `meta` SSE frame + `reply.mood` |
| `mood_vocabulary` | neutral/warm/wry/focused | `name -> description`; the FIRST entry is the fallback; grow it freely (the wire carries plain strings) |
| `mood_vocab_version` | `1` | Bump when the vocabulary changes so clients re-sync |

### Voice sidecars (TTS / STT)

Two OpenAI-compatible local services (host-run, like the chat backend). The chat
API fronts them at `POST /v1/tts` and `POST /v1/stt` — see
[channels.md](channels.md#voice-tts--stt); browser clients never reach the
sidecars directly. The reply's mood picks a style override so the voice tracks
the face.

| Field | Default | Notes |
|---|---|---|
| `tts_enabled` | `False` | Speak replies via `{tts_base_url}/audio/speech` (Kokoro-FastAPI-class) |
| `tts_base_url` | `http://127.0.0.1:8880/v1` | |
| `tts_model` / `tts_voice` / `tts_format` | `tts-1` / `af_heart` / `mp3` | Base speech request |
| `tts_mood_styles` | `{}` | `mood -> payload overrides` merged onto the request (`voice`, `speed`, …); unknown moods use the base voice |
| `stt_enabled` | `False` | Transcribe recorded speech via `{stt_base_url}/audio/transcriptions` (whisper-class) |
| `stt_base_url` | `http://127.0.0.1:8890/v1` | Keep off `:8000` (the chat API) |
| `stt_model` / `stt_language` | `whisper-1` / `None` | `None` language = auto-detect |
| `voice_timeout_seconds` | `60.0` | One cap for both sidecars |

### Persistence

| Field | Default | Notes |
|---|---|---|
| `db_file` | `data/chatbot.db` | SQLite — agno sessions + team state |
| `memory_dir` | `data/memory` | Deliberate-memory files root |

### Short-term session memory

| Field | Default | Notes |
|---|---|---|
| `short_term_max` | `20` | Turns kept in the live window |
| `short_term_turn_max_chars` | `4000` | Per-turn size guard (`<= 0` disables) |
| `session_summary` | `False` | Fold evicted turns into a rolling summary |
| `summarize_every` | `10` | Evicted turns per summary |
| `session_pending_max` | `30` | Cap on the pending buffer (oldest dropped) |
| `session_summary_max_chars` | `4000` | Clamp on the summary blob |

### Long-term memory & curator

| Field | Default | Notes |
|---|---|---|
| `memory_curation` | `False` | Post-turn curator owns the durable profile |
| `long_term_recent_raw` | `5` | Deprecated, no effect (the raw log is migrated into the fact sheet) |
| `long_term_fact_max_chars` | `1000` | Per-fact size clamp (`<= 0` disables) |
| `long_term_facts_max` | `200` | Soft cap on durable facts (least recently touched dropped) |
| `persona_seed` | `""` | Pre-populate the persona adjustments file |
| `persona_learning` | `propose` | Curator-learned persona rules: `propose` (evolution queue; needs `evolution_enabled`, else dropped) \| `direct` (append now) \| `off` |

### Semantic memory search (optional)

Needs the `semantic` extra (`uv sync --extra semantic`) and an embedding backend.

| Field | Default | Notes |
|---|---|---|
| `semantic_memory` | `False` | Retrieve top-k relevant entries instead of whole files |
| `embedding_model_id` | `nomic-embed-text` | Embedding model id |
| `embeddings_provider` | `"litellm"` | Where embeddings are served: `litellm` (proxy) \| `openai` (remote OpenAI-compatible at `openai_base_url`). Lets you serve chat locally and embeddings remotely |
| `qdrant_url` | `http://localhost:6333` | Qdrant endpoint |
| `semantic_top_k` | `5` | Entries retrieved per kind |

### Knowledge layer (RAG)

Global read-only document corpus, separate from memory. See [memory.md](memory.md#memory-vs-knowledge).

| Field | Default | Notes |
|---|---|---|
| `knowledge_enabled` | `False` | Attach the `search_knowledge` tool |
| `knowledge_collection` | `chatbot_knowledge` | Qdrant collection (separate from semantic memory) |
| `knowledge_top_k` | `5` | Chunks retrieved per query |
| `knowledge_chunk_chars` | `1200` | Target chunk size before overlap |
| `knowledge_chunk_overlap` | `150` | Chars repeated between adjacent chunks |

### Object storage (durable byte archive)

The model's "memory for bytes". See [getting-started.md](getting-started.md#object-storage)
and the README. Two backends via `storage_backend`.

| Field | Default | Notes |
|---|---|---|
| `storage_enabled` | `False` | Attach `store_file` / `retrieve_file` / `list_files` |
| `storage_backend` | `"local"` | `local` (filesystem) \| `s3` (S3-compatible) |
| `storage_local_dir` | `data/artifacts` | Where local bytes land |
| `s3_endpoint_url` | `http://localhost:9000` | RustFS/MinIO; `None` = real AWS S3 |
| `s3_region` | `us-east-1` | |
| `s3_bucket` | `chatbot-memory` | |
| `s3_presign_expiry` | `3600` | Lifetime (s) of presigned recall URLs |

> The `s3` backend needs the `s3` extra (`uv sync --extra s3`; boto3 is
> lazy-imported, absent → tools off). The legacy `s3_enabled=True` still works —
> `configure()` maps it to `storage_enabled` + the `s3` backend.

### Item archive (durable original + index)

The "persist original + index" hook shared by the admin-managed **items** —
knowledge documents, durable memory facts, and stored files. On a write it keeps
the item's canonical bytes in the object store (the source of truth, re-indexable)
**and** a searchable vector in a Qdrant collection; on delete it drops both. It
pairs the object-store backend (`storage_backend` + the `s3_*` / `storage_local_dir`
fields above) with Qdrant (`qdrant_url`), but is gated by its **own** flag —
independent of `storage_enabled` and `semantic_memory` — so you can turn durable
item archival on without enabling the model's file tools or semantic recall.

| Field | Default | Notes |
|---|---|---|
| `items_archive_enabled` | `False` | Turn the hook on across all three item kinds |
| `items_collection` | `chatbot_items` | Qdrant collection for the cross-item search index |

What it adds per kind (all no-ops when off, and degrade cleanly when the object
store / Qdrant is unreachable — an item write never breaks a chat or an ingest):

- **Knowledge** — keeps the verbatim source document as a re-indexable blob;
  `KnowledgeStore.reindex_document(doc_id)` re-chunks from it (e.g. after a chunk-size
  change) with no source file on hand; deletes cascade to the blob + doc vector.
- **Memory** — snapshots the curated fact sheet (`long_term_facts.json`) to the object
  store after each curator/admin fact write, as an off-disk source-of-truth copy.
- **Files** — indexes each archived file's name + note so the model gets a
  `search_files` tool (find a kept file by description, then recall it).

> Needs Qdrant reachable (the `semantic` extra for `qdrant-client`) for the vector
> side, and — for the `s3` object-store backend — the `s3` extra. The blob side
> works on the zero-setup `local` backend with neither.

### Anime specialist (Seanime)

| Field | Default | Notes |
|---|---|---|
| `seanime_base_url` | `http://127.0.0.1:43211` | Fixed host (no SSRF guard — the model never picks it) |
| `seanime_use_mcp` | `False` | `True` = build the anime member from Seanime's read-only MCP server (needs `mcp` extra) |
| `seanime_mcp_url` | `http://127.0.0.1:43211/api/v1/mcp` | MCP Streamable-HTTP endpoint |

### Discord & HTTP API

| Field | Default | Notes |
|---|---|---|
| `api_host` | `127.0.0.1` | Any other bind needs `API_AUTH_TOKEN` (plus `ADMIN_AUTH_TOKEN` when the admin surface is served), or startup is refused |
| `api_port` | `8000` | |
| `api_cors_origins` | `[]` | Web origins allowed to call `/v1`. `["*"]` means any origin with a token set, and only loopback origins without one |
| `api_trusted_hosts` | `[]` | Public DNS names a **tokenless** API/admin may be addressed by. IPs, bare machine names and private suffixes (`.local`, `.lan`, …) always work; a token lifts the check |
| `api_allow_unauthenticated` | `False` | Allow a non-loopback bind without tokens. The container overlay sets it because compose publishes on loopback |
| `api_max_body_bytes` | `67108864` | Largest request body the API and admin accept (`413` beyond it) |

### Local Danbooru data (optional, persona tools)

| Field | Default | Notes |
|---|---|---|
| `danbooru_tags_csv` | `artifacts/danbooru_tags.csv` | Offline tag lookups before the live site; missing file is fine |
| `danbooru_wiki_csv` | `artifacts/danbooru_wiki_pages.csv` | Offline wiki lookups |

## Optional extras (`pyproject.toml`)

The base install stays lean; opt into features with extras:

| Extra | Enables | Install |
|---|---|---|
| `semantic` | Qdrant-backed semantic memory search | `uv sync --extra semantic` |
| `s3` | S3-compatible object storage | `uv sync --extra s3` |
| `mcp` | Seanime-over-MCP anime specialist | `uv sync --extra mcp` |

Each is lazy-imported and the relevant feature no-ops when its package is absent.
