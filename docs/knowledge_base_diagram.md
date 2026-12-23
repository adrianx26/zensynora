# Knowledge base — module and function map

> **Release information:** [documentation index](README.md). **Updated 2026-12-23.**
> Companion to the [knowledge base guide](knowledge_base_guide.md). Every box
> names the source module and the functions it exposes, so you can jump from
> the picture to the code. Package root: `myclaw/knowledge/`.

**Contents**

1. [Full lifecycle](#1-full-lifecycle)
2. [Assimilation URL depth](#2-assimilation-url-depth)
3. [Module dependency layers](#3-module-dependency-layers)
4. [Module → function reference](#4-module-function-reference)
5. [Where data lives](#5-where-data-lives)
6. [Materialized overview lifecycle](#6-materialized-overview-lifecycle)

---

## 1. Full lifecycle

Solid arrows are data flow. Dotted arrows are control or limits (write budget,
safety policy, scoping). Everything in **④ Index** is derived and can be
rebuilt from **② Retain** — the Markdown files remain the only source of truth.

```mermaid
flowchart TB
    subgraph I["① INTERFACES — how knowledge is reached"]
        direction LR
        I_AG["Agent tools — tools/kb.py<br/>search_knowledge · read_knowledge · write_to_knowledge<br/>list_knowledge · get_knowledge_context · get_related_knowledge<br/>list_knowledge_tags · sync_knowledge_base<br/>knowledge_conflicts · resolve_knowledge_conflict<br/>knowledge_categories · find_duplicate_notes<br/>list_facts · list_scenarios · get_persona<br/>drill_down · distill_knowledge"]
        I_CLI["CLI — cli.py knowledge<br/>search · read · write · list · tags<br/>sync [--force] · embed · distill<br/>assimilate · import"]
        I_API["REST — web/knowledge_*_api.py<br/>note CRUD · search · graph · sync<br/>conflicts · duplicates · merge · evaluate<br/>facts · scenarios · persona · pages · drill<br/>import · assimilation · semantic<br/>tuning · usage · overview · benchmarks · health"]
        I_MCP["MCP — zensynora mcp-server"]
        I_SP["Knowledge Spaces — knowledge_spaces.py<br/>create_space · add_member · check_permission<br/>viewer / editor / admin"]
    end

    subgraph R["② RETAIN — canonical Markdown source"]
        direction TB
        R_VAL["validation.py<br/>normalize_note_input<br/>title max 120 · body max 200 KB · max 6 tags"]
        R_PAR["parser.py<br/>parse_note · parse_frontmatter<br/>parse_observations · parse_relations<br/>Observation · Relation · Note"]
        R_STO["storage.py<br/>write_note · write_notes_batch · read_note<br/>update_note · delete_note · list_notes<br/>search_notes · get_all_tags · get_note_by_tag<br/>validate_permalink · compute_file_checksum"]
        R_MD[("Markdown notes<br/>~/.myclaw/knowledge/BASE/*.md<br/>frontmatter · facts · links · tags")]
        R_TR[(".trash/<br/>previous versions<br/>never erased")]
        R_SYN["sync.py<br/>sync_knowledge · sync_and_report · verify_sync<br/>scan_markdown_files · detect_moves · detect_changes<br/>resolve_forward_references · background_sync"]
        R_BUD["budget.py<br/>background · foreground · acquire · release<br/>PRIO_SYNC before import before embed before distill"]
        R_WCH["watch.py<br/>start_background · classify · maybe_relevant<br/>watchfiles or polling"]
    end

    subgraph G["③ INGEST and ASSIMILATION — bring outside knowledge in"]
        direction TB
        G_RUN["ingest/run.py<br/>assimilate · import_file · run_bounded"]
        G_SRC["ingest/sources.py<br/>fetch_url · fetch_github · walk_folder<br/>local_source · download_document"]
        G_DOC["ingest/documents.py<br/>read_document · read_text_file<br/>split_markdown · markdown_table"]
        G_FMT["ingest/formats.py<br/>extract_elements · enrich_web_document<br/>youtube_transcript · normalize_date"]
        G_REP["ingest/repo.py<br/>analyze_repo · find_imports<br/>repo_diagram · unit_diagram · entry_file"]
        G_IMP["ingest/importers.py<br/>import_conversations · import_claude_projects<br/>import_mcp_memory · import_markdown"]
        G_SAF["ingest/safety.py<br/>redact · clean_url · source_key<br/>check_policy · allowed_roots"]
        G_ENT["ingest/entities.py<br/>extract_entities · entity_note<br/>entity_relations · merge_entities"]
        G_TL["ingest/timeline.py<br/>build_timeline · timeline_facts"]
        G_NTS["ingest/notes.py<br/>plan_document · write_document_notes<br/>sections_diagram · chunk_text"]
        G_ASM["assimilation.py<br/>plan_topic · plan_questions · run<br/>read level 0 · _crawl_direct 1–3<br/>research · evaluate · synthesise<br/>verify_against_source"]
        G_CST[(".assimilation/source-hash.json<br/>selected depth · attempted levels<br/>processed / miss_info · history<br/>crawl_state.py")]
        G_RES["researcher.py<br/>knowledge-gap web research"]
    end

    subgraph X["④ INDEX — derived, rebuildable SQLite"]
        direction LR
        X_DB["db.py · KnowledgeDB<br/>entities · observations · relations<br/>FTS5 BM25 · entity_metadata<br/>overview revision triggers + counters"]
        X_OVC[("overview snapshot<br/>knowledge_overview_cache<br/>revision · JSON · generation time")]
        X_VEC[("note_vectors<br/>chunked embeddings")]
        X_QLT[("quality tables<br/>categories · conflicts<br/>relation_strength")]
        X_DST[("distilled tables<br/>facts L1 · scenarios L2<br/>persona L3 · pages")]
        X_USG[("usage log<br/>knowledge-usage.db")]
        X_FB[("feedback<br/>knowledge-feedback.db")]
    end

    subgraph C["⑤ RECALL — four parallel strategies, one fused result"]
        direction TB
        C_Q["Query<br/>AND/OR/NOT · quoted phrase · pyth* · tag:x · memory://"]
        C_PR["recall.py · parallel_recall<br/>bounded by recall_timeout_seconds, default 1.5 s"]
        C_FTS["Word / BM25<br/>storage.search_notes<br/>advanced_search.search_advanced"]
        C_SEM["Semantic<br/>semantic.search_entities<br/>FastEmbed ONNX · rrf · fuse"]
        C_GRP["Graph<br/>graph.get_related_entities<br/>get_entity_network · get_backlinks<br/>path_reasoning.find_paths"]
        C_TMP["Temporal<br/>_temporal_window · _temporal_search<br/>captured_at else updated_at"]
        C_FUS["Fuse and dedupe<br/>strategy attribution · partial status"]
        C_DEC["decision.py<br/>assess_memory · rank_candidates<br/>rules / local / rules_then_local · 900 ms"]
        C_CTX["Context budget<br/>context_budget.py<br/>about 2000 chars · 500-char snippets · 3 facts"]
        C_ANS["Agent answer"]
    end

    subgraph F["⑥ REFLECT — deterministic distillation L0 to L3"]
        direction LR
        F_L0[("L0 notes")]
        F_L1["L1 facts<br/>distill.list_facts<br/>dedupe · confidence · provenance"]
        F_L2["L2 scenarios<br/>distill.list_scenarios<br/>clusters of related facts"]
        F_L3["L3 persona<br/>distill.get_persona"]
        F_PG["Topic pages<br/>distill.list_pages"]
        F_DD["drill_down<br/>fact to source lines"]
    end

    subgraph Q["⑦ QUALITY and MAINTENANCE — explicit, reviewable"]
        direction TB
        Q_QC["quality.py<br/>normalize_category · list_categories · merge_category<br/>find_conflicts · list_conflicts · resolve_conflict<br/>find_duplicates · merge_notes · merge_identical<br/>backfill_captured_at"]
        Q_AIR["ai_resolve.py<br/>propose · apply<br/>model chooses, never writes"]
        Q_MRV["merge_review.py<br/>review_candidate<br/>read-only pass / hold / reject"]
        Q_MJ["merge_journal.py<br/>apply_merge · rollback_merge<br/>recover_operation · diagnose_operation<br/>.merge-journal/ snapshots"]
        Q_EV["evaluate.py<br/>rule_issues · results · apply_fixes<br/>trash_note · remove_link · remove_tag"]
    end

    subgraph T["⑧ TUNING and RANKING"]
        direction LR
        T_TUN["tuning.py<br/>PARAMS hard and safe limits<br/>kb_tuning_show · kb_tuning_set<br/>decide · undo · ai_suggest"]
        T_DEC["decay.py<br/>note_factor · fact_factor · half_life_for<br/>evergreen · decay_floor · weekly_review"]
        T_REL["relevance.py<br/>vote · feedback · rerank · autotune<br/>thumbs up / down · MRR"]
        T_RLS["relations.py<br/>strength 1-5 · set_strength<br/>strengthen_from_usage · set_type · add_link"]
    end

    subgraph O["⑨ OPERATIONS and OBSERVABILITY"]
        direction LR
        O_HLT["health.py<br/>index_drift · links · conflicts<br/>embeddings · watcher · trash · merge_operations"]
        O_DOC["doctor/checks_knowledge.py"]
        O_USE["usage.py<br/>record · query_log · stats<br/>note_usage · snapshot"]
        O_BEN["benchmarks.py<br/>compute · counts<br/>density · hubs · growth"]
        O_OVR["overview.py<br/>overview · 7/30-day change"]
        O_OC["overview_cache.py<br/>sectioned payload · stale-while-revalidate<br/>3 s debounce · one worker/base"]
        O_SCP["scope.py<br/>kb_user · for_turn · for_tool<br/>internal ids map to default"]
        O_WL["workloads.py<br/>estimate · admit · run · history<br/>UI idle · CPU/RAM · lifecycle DB<br/>Medic recommendations"]
        O_UI["activity.py / Web UI heartbeat<br/>coarse visible/hidden presence<br/>opaque tab id · no page content"]
    end

    I_AG --> R_VAL
    I_CLI --> R_VAL
    I_API --> R_VAL
    I_MCP --> I_AG
    I_SP --> I_API
    I_AG --> C_Q
    I_CLI --> C_Q
    I_API --> C_Q

    R_VAL --> R_PAR --> R_STO --> R_MD
    R_STO --> R_TR
    R_MD --> R_SYN --> X_DB
    R_WCH --> R_SYN
    R_BUD -.-> R_SYN
    R_BUD -.-> R_WCH

    G_RUN --> G_NTS --> R_STO
    G_SRC --> G_DOC --> G_FMT --> G_NTS
    G_REP --> G_NTS
    G_IMP --> G_NTS
    G_SAF -.-> G_SRC
    G_SAF -.-> G_IMP
    G_ENT --> G_NTS
    G_TL --> G_NTS
    G_ASM --> G_RUN
    I_API --> G_ASM
    G_ASM --> G_CST
    G_RES --> G_ASM

    R_MD --> X_DB
    R_MD --> X_VEC
    X_DB --> X_QLT
    X_DB --> X_DST
    X_DB --> X_OVC

    X_DB --> C_FTS
    X_VEC --> C_SEM
    X_DB --> C_GRP
    X_DB --> C_TMP
    C_Q --> C_PR
    C_PR --> C_FTS
    C_PR --> C_SEM
    C_PR --> C_GRP
    C_PR --> C_TMP
    C_FTS --> C_FUS
    C_SEM --> C_FUS
    C_GRP --> C_FUS
    C_TMP --> C_FUS
    C_FUS --> C_DEC --> C_CTX --> C_ANS
    X_DST --> C_CTX

    R_MD --> F_L0
    F_L0 --> F_L1 --> F_L2 --> F_L3
    F_L1 --> F_PG
    F_L2 --> F_PG
    F_L1 --> F_DD
    F_L3 --> X_DST

    X_QLT --> Q_QC
    Q_QC --> Q_AIR --> Q_MRV --> Q_MJ --> R_MD
    Q_QC --> Q_EV --> R_MD

    T_TUN --> C_DEC
    T_DEC --> C_DEC
    T_REL --> C_SEM
    T_RLS --> C_GRP
    X_USG --> T_DEC
    X_FB --> T_REL

    X_DB --> O_HLT
    O_HLT --> O_DOC
    X_USG --> O_USE
    O_USE --> O_BEN --> O_OVR --> O_OC
    X_OVC --> O_OC
    O_SCP --> C_PR
    O_UI --> O_WL
    O_WL -. "admit / defer / log" .-> R_SYN
    O_WL -. "admit / defer / log" .-> F_L1
    O_WL -. "record lifecycle" .-> O_DOC
```

---

## 2. Assimilation URL depth

The Web UI sends one `crawl_depth` for the Assimilation run. A supplied URL or
file is always level 0; depth controls only links discovered from that direct
source. Topic research found through web search is a separate branch. A level
may stop early because it has no undiscovered links or because time/cancellation
ends the run. The manifest records what was attempted, not a resumable frontier.

```mermaid
flowchart TD
    U["User in Assimilation dialog<br/>URL/file + depth 0–3 + duration"]
    UI["KnowledgeImport.tsx<br/>POST /api/knowledge/assimilation<br/>{ request, crawl_depth, duration_seconds | unlimited }"]
    API["knowledge_import_api.py<br/>DeepAssimilateIn<br/>clamp depth to 0–3 · start background job"]
    RUN["assimilation.run<br/>detect direct URL/file"]
    ROOT["Read supplied source<br/>level 0 · write notes<br/>collect discovered URLs"]
    DEPTH{"crawl_depth > 0<br/>and links exist?"}
    CRAWL["assimilation._crawl_direct<br/>breadth-first levels 1…selected depth"]
    SAFE["clean URL + check_url<br/>cleaned URL dedupe / safety"]
    INGEST["ingest each discovered URL<br/>write notes · collect its links"]
    NEXT{"Another level allowed<br/>and discovered links remain?"}
    RESULT["Crawl levels<br/>processed / miss_info<br/>parent / discovered URLs"]
    MANIFEST["crawl_state.save<br/>.assimilation/source.json<br/>depth + levels + status + history"]
    RESEARCH["Plan follow-up questions<br/>separate web-search research"]
    EVAL["Judge coverage<br/>more research if needed"]
    NOTES[("Linked knowledge notes<br/>+ overview")]
    JOBS["Jobs UI<br/>current crawling level<br/>selected vs highest attempted depth"]

    U --> UI --> API --> RUN --> ROOT --> DEPTH
    DEPTH -- "no" --> RESEARCH
    DEPTH -- "yes" --> CRAWL --> SAFE --> INGEST --> RESULT --> MANIFEST
    RESULT --> NEXT
    NEXT -- "yes" --> SAFE
    NEXT -- "no" --> RESEARCH
    RESEARCH --> EVAL --> NOTES
    INGEST --> NOTES
    MANIFEST --> JOBS
    API -. background progress .-> JOBS
```

---

## 3. Module dependency layers

Each layer only imports from the layers below it, which keeps the Markdown
files authoritative and the derived data rebuildable.

```mermaid
flowchart LR
    subgraph L1["Layer 1 — primitives"]
        P1["parser.py"]
        P2["validation.py"]
        P3["db.py"]
        P4["budget.py"]
        P5["workloads.py<br/>admission + history"]
    end
    subgraph L2["Layer 2 — storage"]
        S1["storage.py"]
        S2["sync.py"]
        S3["watch.py"]
    end
    subgraph L3["Layer 3 — derived data"]
        D1["semantic.py"]
        D2["quality.py"]
        D3["distill.py"]
        D4["relations.py"]
    end
    subgraph L4["Layer 4 — retrieval"]
        R1["recall.py"]
        R2["advanced_search.py"]
        R3["graph.py"]
        R4["path_reasoning.py"]
        R5["decision.py"]
        R6["decay.py"]
        R7["relevance.py"]
    end
    subgraph L5["Layer 5 — workflows"]
        W1["ingest/*"]
        W2["assimilation.py"]
        W3["ai_resolve.py"]
        W4["merge_journal.py"]
        W5["evaluate.py"]
        W6["tuning.py"]
    end
    subgraph L6["Layer 6 — surfaces"]
        V1["tools/kb.py"]
        V2["cli.py"]
        V3["web/knowledge_*_api.py"]
        V4["health.py · usage.py · benchmarks.py · overview.py"]
    end

    L1 --> L2 --> L3 --> L4 --> L5 --> L6
```

---

## 4. Module → function reference

| Module | Key functions |
|---|---|
| `parser.py` | `parse_note`, `parse_frontmatter`, `parse_observations`, `parse_relations`, `extract_body` |
| `validation.py` | `normalize_note_input` |
| `storage.py` | `write_note`, `write_notes_batch`, `read_note`, `update_note`, `delete_note`, `list_notes`, `search_notes`, `get_all_tags`, `get_note_by_tag`, `validate_permalink` |
| `sync.py` | `sync_knowledge`, `sync_and_report`, `verify_sync`, `scan_markdown_files`, `detect_moves`, `detect_changes`, `resolve_forward_references`, `background_sync` |
| `watch.py` | `start_background`, `stop_background`, `classify`, `maybe_relevant`, `status` |
| `budget.py` | `background`, `foreground`, `acquire`, `release`, `checkpoint`, `retry_locked` |
| `workloads.py` | `estimate`, `admit`, `run`, `startup_delay`, `status`, `history`, `recommendations`, `tune_from_resources` |
| `recall.py` | `parallel_recall`, `_temporal_window`, `_temporal_search`, `_streams` |
| `advanced_search.py` | `search_advanced`, `SearchFilters`, `SearchResult`, `compute_embedding` |
| `semantic.py` | `search_entities`, `embed_notes`, `backfill_embeddings`, `rrf`, `fuse`, `vector_rank`, `embedding_status`, `start_background` |
| `graph.py` | `get_related_entities`, `get_entity_network`, `find_path`, `get_central_entities`, `build_context`, `get_backlinks`, `search_by_metadata` |
| `path_reasoning.py` | `find_paths`, `shortest_path` |
| `decision.py` | `assess_memory`, `rank_candidates`, `status`, `warm` |
| `decay.py` | `note_factor`, `fact_factor`, `half_life_for`, `last_used`, `digest`, `weekly_review` |
| `relevance.py` | `vote`, `feedback`, `rerank`, `autotune` |
| `relations.py` | `set_strength`, `strengthen_from_usage`, `set_type`, `add_link`, `apply`, `list_links` |
| `quality.py` | `normalize_category`, `merge_category`, `find_conflicts`, `resolve_conflict`, `find_duplicates`, `merge_notes`, `merge_identical`, `backfill_captured_at` |
| `distill.py` | `distill`, `list_facts`, `list_scenarios`, `get_persona`, `list_pages`, `drill_down`, `consolidation_proposals`, `status` |
| `ai_resolve.py` | `propose`, `apply` |
| `merge_review.py` | `review_candidate` |
| `merge_journal.py` | `apply_merge`, `rollback_merge`, `recover_operation`, `diagnose_operation`, `list_operations` |
| `evaluate.py` | `rule_issues`, `results`, `apply_fixes`, `start` |
| `tuning.py` | `kb_tuning_show`, `kb_tuning_set`, `decide`, `undo`, `ai_suggest`, `is_safe` |
| `ingest/` | `assimilate`, `import_file`, `read_document`, `analyze_repo`, `import_conversations`, `write_document_notes`, `redact`, `build_timeline` |
| `assimilation.py` | `plan_topic`, `plan_questions`, `_read_direct`, `_crawl_direct`, `search_pages`, `synthesise`, `evaluate`, `verify_against_source`, `run` |
| `crawl_state.py` | `save`, `load`, `list_manifests`, `crawl_id` |
| `web/knowledge_import_api.py` | `import_upload` (one or many files), `deep_assimilation`, `_max_running` (`knowledge.assimilation_max_jobs`), `_new_job`, `_start` |
| `researcher.py` | knowledge-gap research loop |
| `health.py` | `health`, `index_drift`, `links`, `conflicts`, `embeddings`, `watcher`, `trash`, `merge_operations` |
| `usage.py` | `record`, `query_log`, `stats`, `note_usage`, `snapshot`, `begin_turn`, `end_turn` |
| `benchmarks.py` | `compute`, `counts`, `clear_cache` |
| `overview.py` | `overview` |
| `overview_cache.py` | `ensure_schema`, `get_overview`, `schedule_refresh`, `refresh_now` |
| `scope.py` | `kb_user`, `for_turn`, `for_tool`, `migrate_internal_scopes` |
| `extract.py` | `save_items`, `existing_titles`, `parse_json_array` |

---

## 5. Where data lives

| What | Path | Rebuildable |
|---|---|---|
| Notes of the shared base | `~/.myclaw/knowledge/default/*.md` | — (source of truth) |
| Other bases | `~/.myclaw/knowledge/<base>/` | — (source of truth) |
| Deleted and overwritten notes | `~/.myclaw/knowledge/<base>/.trash/` | no (kept forever) |
| Merge snapshots and journal | `~/.myclaw/knowledge/<base>/.merge-journal/` | no (kept until purged) |
| Workload lifecycle and resource history | `~/.myclaw/knowledge-workloads.db` | yes (31-day operational evidence) |
| Search index (FTS, facts, links, dates) | `~/.myclaw/knowledge_<base>.db` | yes |
| Overview revision, counters and JSON snapshot | same index DB: `knowledge_overview_*` tables | yes |
| Embeddings | `note_vectors` in the same index DB | yes |
| Distilled facts, scenarios, persona, pages | distilled tables in the same index DB | yes |
| Usage log | `~/.myclaw/knowledge-usage.db` | no (your data) |
| Relevance feedback | `~/.myclaw/knowledge-feedback.db` | no (your data) |
| Knowledge spaces and roles | `~/.myclaw/knowledge_spaces.db` | no |
| Ingest run log | `~/.myclaw/logs/knowledge_ingest.jsonl` | no |
| Assimilation crawl manifests | `~/.myclaw/knowledge/<base>/.assimilation/` | no (attempt history; not a resumable frontier) |
| Embedding model cache | `~/.myclaw/models` | yes (re-downloadable) |

---

## 6. Materialized overview lifecycle

The page never waits for topology generation. A persisted snapshot is returned
immediately, while exact database revisions tell the background worker when a
new generation is needed.

```mermaid
sequenceDiagram
    participant W as Web UI
    participant API as /api/knowledge/overview
    participant C as knowledge_overview_cache
    participant DB as Knowledge index
    participant J as One refresh worker/base

    W->>API: summary + known_revision
    API->>C: read state/cache counters
    alt known revision is still fresh
        C-->>API: exact match
        API-->>W: 204 No Content (reuse session copy)
    else cached snapshot exists but changed
        C-->>API: old revision payload
        API-->>W: snapshot + cache_status=stale
        API->>J: enqueue with 3 s debounce
    else no snapshot exists
        C-->>API: cheap counters only
        API-->>W: cold summary
        API->>J: enqueue
    end
    J->>DB: compute overview at revision R
    Note over DB,J: scans, groups and usage stay off the request path
    J->>C: persist JSON(snapshot revision R)
    opt index changed during generation
        DB-->>J: current revision > R
        J->>J: coalesce one more pass
    end
    W->>API: poll while stale/refreshing
    API-->>W: fresh summary
    W->>API: request analytics section
    API-->>W: cached growth/groups/attention only
```
