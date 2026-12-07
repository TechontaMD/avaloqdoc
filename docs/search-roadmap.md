# Search and Retrieval Roadmap

Status: draft for team review. Written 2026-09-22. Revised 2026-09-30 for the operating
environment (section 7): company laptops run Claude 4.6/4.7-class models, and nothing is
guaranteed to come back from them.

This document records how the team will make the mirrored Avaloq documentation searchable
for LLM-assisted development, which options were considered, and in what order the work
will be done. It complements [architecture.md](architecture.md) (how the crawl works) and
[operations.md](operations.md) (how to run it).

## 1. Context

- `avaloqdoc` mirrors docs.avaloq.com into `llms.txt` plus one Markdown file per topic.
- The target scope is the **full site**, roughly 22,700 topics. The 435-page output that
  exists today is a section-filtered test crawl.
- The consumers are 6 to 10 developers, each working on their own laptop with LLM tools
  such as Claude Code or Cursor. A growing use case is **asking the LLM to read the
  documentation and generate code** (Avaloq Script, API calls, configuration).
- There is **no shared infrastructure**. Nothing can run as a server for the team. Anything
  we build must be a file that can be copied to each laptop.
- **Development and operation use different models.** The tool is developed on a separate
  machine with the current top-tier Claude models. It is then downloaded and deployed on
  company laptops, where only **Claude 4.6/4.7-class models** are available. Everything a model
  reads at operate time (index files, search results, MCP tool descriptions, `CLAUDE.md`, the
  operations runbook) is read by the weaker model.
- **Information flows one way.** Code and releases go to the company laptops. Whether failure
  cases, logs or usage data may leave the company is not settled, so no phase may depend on
  them coming back. Section 7 lists what follows from these two points.

### Sizing at full scope

| Quantity | Estimate | Basis |
|---|---|---|
| Topics | ~22,700 | TOC counts measured 2026-09-14 |
| Markdown per page | ~4.8 KB | 435 pages / 2.1 MB measured |
| Total Markdown | ~79 MB, ~25 to 30 M tokens | extrapolated |
| Single `llms.txt` index | ~5 MB | extrapolated from 106 KB / 435 pages |
| *Measured 2026-09-30:* pages in the output | 19,863 | full crawl, less the duplicate glossary root (1,010) and PDF Documentation (1,894) |
| *Measured:* all pages in one file | 79 MB | `llms-full.txt` of the 2026-09-25 build (22,767 pages) |
| *Measured:* index as one file | 5.1 MB, about 2.6 bytes per token | see Phase 1 |
| Full crawl time | ~12 h | 6 h measured at a 0.5 s delay; default is now 1 s plus jitter |

No LLM context window holds this. Any tool must **retrieve** pages before reading them.
Speed is not the problem (ripgrep scans 110 MB in well under a second). **Ranking** is.

## 2. Options considered

### Option A: each developer builds a local RAG index

Every laptop chunks the Markdown, computes embeddings, and stores them in a local vector
database. A stated requirement was that everyone's chunks and vectors must be identical.

Rejected, because identical results cannot be guaranteed when each machine builds its own
index:

- **Chunking has no canonical answer.** Chunk size, the tokenizer used to measure it, overlap,
  boundary rules, and how tables and code are handled all change every chunk. Fixed-size
  chunking is also sequential: one edit early in a page shifts every later boundary.
- **Embeddings are not bit-for-bit reproducible across machines.** Model revision, runtime
  (torch vs ONNX), hardware (Apple Silicon vs Intel, CPU vs GPU), batch size and quantisation
  all introduce small numeric differences that flip close rankings.
- **Approximate nearest-neighbour indexes are themselves non-deterministic.** HNSW depends on
  insertion order and random seeds; IVF depends on k-means initialisation. Identical vectors
  can still yield different neighbours.
- **Per-laptop cost.** Each machine needs a multi-gigabyte model runtime and must re-embed the
  whole corpus after every Avaloq publish (all `Last-Modified` values change).
- **Ten crawls.** If each developer also crawls, that is ten 6-hour crawls per Avaloq release
  against the vendor site, each needing its own login.

The useful lesson: chunking plus embedding is a **build step**, like compiling. Nobody asks ten
developers to compile a dependency and expects identical binaries. The index must be built
once and distributed as a versioned artifact.

### Option B: keep using `llms.txt` only

Works today at 435 pages. At full scope the index alone is ~5 MB and cannot be scanned by an
agent on every question. Splitting it by topic (for example IDE/ICE user guides vs coding
reference) helps the agent pick a domain, but a single domain can still be thousands of pages.
Grep works, ranking is missing.

### Option C: `llms.txt` plus a lexical index (SQLite FTS5), vectors only if needed

Chosen. See section 4 for the reasoning per query type.

## 3. Decision

1. Continue producing `llms.txt` and per-page Markdown, split per top-level TOC section.
2. Add a **page-level BM25 index** in SQLite FTS5, built by the crawl machine and shipped
   with the output. No new dependencies; FTS5 is in Python's standard `sqlite3`.
3. Expose it as a CLI command and an MCP server so agents can call `search` and `read`.
4. **One machine crawls and builds every index.** Everyone else downloads a bundle. This is
   what makes results identical across the team.
5. Add **hybrid vector search** (sqlite-vec in the same file) only when measured evidence
   shows keyword search failing on concept queries. Vectors are also built once and shipped.

Not planned: per-developer index builds, and server-based vector databases (Qdrant, Milvus,
Weaviate, hosted services).

## 4. Why lexical first: query types

Developer questions against Avaloq documentation fall into two groups.

**Identifier queries** are the majority. The developer already holds a piece of code, an
object name, or an error message.

| Query | Why BM25 finds it |
|---|---|
| fields of `abrs_order` | the query term is the document's identifier |
| `sync_rules` syntax | same |
| error `ABS-12345` | rare term, high inverse-document-frequency weight |

**Concept queries** describe an intent in the developer's own words while the documentation
uses Avaloq's naming. There is no shared term for BM25 to match.

| Developer wording | Documentation wording (illustrative) |
|---|---|
| "stop a transaction before it is booked" | validation hook, pre-booking check |
| "notify other systems when client data changes" | outbound message, event notification |
| "resume a batch job that failed halfway" | restart point, job recovery |
| a question in Chinese | English documentation |

Concept queries are where vector search wins. They matter less in an agent setting than in a
chat setting, because an agent iterates: it searches with a rough term, reads one page, learns
the Avaloq name, and searches again. The cases that stay stuck are those where the first query
matches nothing at all, cross-language questions being the clearest example. Phase 3 measures
how often this happens before Phase 4 is approved.

This is the most model-dependent assumption in the roadmap. The agents that iterate are
4.6/4.7-class (section 7): expect more search rounds per question and a higher chance that
the agent stops early and guesses Avaloq Script syntax from PL/SQL habits. The design
compensates in code rather than hoping the model copes: search results carry enough to pick
the right page without reading it (Phase 2), the workflow is spelled out step by step
(Phase 3), and the Phase 4 threshold is fixed before any data exists.

For code generation specifically:

- **Precision beats recall.** A wrong page produces wrong code. Exact-term ranking with
  title and breadcrumb boosting gives control over this.
- **Retrieve whole pages, not chunks.** Reference pages bundle syntax, parameter table and
  example. Chunking splits them and the agent receives half an example. In the hybrid design
  chunks exist only inside the vector index; the agent always reads whole pages.
- **Scope the search.** Code generation should search only the coding-reference sections, not
  user guides or release notes. The breadcrumb path is already on every page.

## 5. Phases

| Phase | Goal | Trigger | Effort | Done when |
|---|---|---|---|---|
| 0 | Full crawl and distribution baseline | now | 12 h crawl + 1 to 2 days | any developer gets the same corpus with one command |
| 1 | Output quality for code generation | Phase 0 done | 1 to 2 days | per-section `llms.txt` within the size cap, fenced code carries language tags |
| 2 | FTS5 page-level search (done 2026-09-30) | Phase 1 done | 2 to 3 days | `search` command with section filter passes the golden query set |
| 3 | MCP server and team rollout | Phase 2 done | 1 to 2 days | accepted on a company laptop with a 4.6/4.7 model; one month of usage recorded locally |
| 4 | Hybrid vector search | conditional, see below | ~1 week | vectors built once and shipped, model hash verified on load |

### Phase 0: full crawl and distribution baseline

- Terms check: done 2026-09-24 for the public terms (README, "Terms-of-use check"; issue #7
  closed 2026-10-01). The Avaloq legal notice permits downloading and reproduction with the
  source stated and requires Avaloq's consent for publication, so the output must never be
  published outside the team.
- Nominate one crawl machine, install the launchd job, run the first full crawl.
- Add a `bundle` command: zip `output/` plus `MANIFEST.json` (crawl stamps per root, section
  filter, tool version).
- Add a `fetch` command or script that downloads the latest bundle from a GitLab release or
  the generic package registry and unpacks it. GitLab storage is not a server anyone has to
  run, so it fits the "no shared infrastructure" constraint.
- Document the crawl-machine vs consumer roles in `operations.md`.

### Phase 1: output quality for code generation

- `llms.py`: emit one `output/<section>/llms.txt` per top-level TOC section, with a top-level
  `llms.txt` that only links to them. The llmstxt.org format allows nested indexes.
- **Size cap per index file** (section 7). A section above the cap is split at the next
  breadcrumb level. A single level is not enough: in the final corpus (19,863 pages) four
  top-level sections hold 2,331 to 4,504 entries each. **The cap is 800 entries** (decided
  2026-09-30, `output.index_max_entries`, changeable on site). The first value, 1,500, rested
  on an estimate that was wrong on two counts (measured 2026-09-30 on the development
  machine; to be re-measured on a company laptop):
  - *Token density.* An entry is about 253 bytes (title 32, link 86, summary 127) and 90 to
    105 tokens, about 2.6 bytes per token, not the 4 assumed. The largest file today (1,319
    entries, 347 KB) is about 130k tokens; a full 1,500-entry file would be about 150k.
  - *The binding limit is the read tool, not the context window.* Claude Code's file read
    rejects a file above 256 KB (4 of the 53 index files) and returns at most 25,000 tokens
    per call, about 200 to 240 entries; the rest needs an offset or a grep.

  | Cap (entries) | Index files | Indexes opened to reach a page (average) |
  |---|---|---|
  | 1,500 | 53 | 2.75 |
  | 1,000 | 90 | 2.99 |
  | 800 | 181 | 3.34 |
  | 500 | 306 | 3.70 |
  | 200 | 731 (up to 6 levels) | 4.23 |

  800 is the largest round value at which no file exceeds 256 KB (largest file: 777 entries,
  204 KB), so no read is refused; going lower buys readability per file at the price of more
  levels, and a weaker model loses more by taking a wrong branch than by searching a long
  file. An index with more than 200 entries tells its reader to search it for a keyword; a
  split index tells its reader to search the indexes below it rather than guess a section.
  Trials with a model below the operating class (Haiku 4.5, four questions) were
  a first check on the development machine. The acceptance is run on a company laptop
  (section 7, principle 4); its script is kept outside this repository. Whether to shorten the one-line summaries, which are half of every entry, is
  decided after that acceptance, because the summary is also what a keyword search hits.
- Disable `llms-full.txt` by default at full scope; a 110 MB file has no consumer.
- **Done 2026-09-30.** `extract.py` tags a fence with the language its source names (the
  `language-x` class on a block's `<code>` child), except inside a pipe table where the tag
  would be glued to the code. Full corpus: 14,367 `<pre>` blocks, 7,605 with a class (mostly
  `sql` and `plsql`); 5,723 fences are tagged, which is every block that can be. The 6,762
  blocks without a class cannot be tagged.
- **Done 2026-09-30.** A table with multi-line code in a cell is written as an HTML skeleton
  with Markdown cells, so the code stays a fenced block: 950 blocks in 344 tables were being
  flattened to one line, now none. Other tables stay pipe tables; no table text was being lost.
- **Done 2026-09-30.** One Flare root: the standalone `/glossary/` root repeated
  `/abs/Glossary/*` and turned every letter into a top-level section. TOC names are folded to
  plain text (no-break and zero-width spaces), so `--section "Lending & Credit"` matches.
- **Done 2026-09-30.** The "PDF Documentation" section is excluded at crawl and at build
  (`flare.exclude_sections`): 1,894 stub pages that only link PDF copies of existing topics.
- **Done 2026-09-30.** Index files hold at most 800 entries (`output.index_max_entries`). An
  index above the cap lists its child sections instead and each child is split the same way,
  so the full corpus (19,863 pages) is 181 files, the largest with 777 entries and 204 KB,
  and the top-level `llms.txt` only links to `output/<section>/llms.txt`. A small output
  stays one file. `llms-full.txt` is off by default.
- Measurement, options considered and reasons for each of the above are in the project's
  review records, which are kept outside this repository.
- Extend the offline tests for all of the above.

### Phase 2: FTS5 page-level search

- New module `avaloqdoc/search.py`; `build` writes `output/index.sqlite`.
- FTS5 table with `title`, `path`, `body` columns. Weight `title` and `path` above `body`;
  filter sections by path prefix. Consider the trigram tokenizer if substring matches on
  identifiers prove necessary.
- Incremental rebuild using the content hash already stored in the manifest.
- CLI: `avaloqdoc search "query" --section "Technology > APIs" --limit 20`.
- **Each result carries title, breadcrumb path and a matching snippet** (FTS5 `snippet()`), so
  the agent can choose the right page without reading candidates one by one. Page selection
  is done by the tool's output, not by model inference.
- **Ranking weights and the tokenizer choice live in `config/avaloq.yaml`**, so ranking can be
  tuned on a company laptop without a code change (section 7).
- **Golden query set**: 20 to 30 real code-generation questions, each annotated with the pages
  that should be returned. Mixed identifier and concept queries, with at least a third concept
  queries because those are where a weaker agent stalls. Lives in `tests/` and runs offline
  against a fixture index. Every later change to ranking or chunking must keep it passing.
  The set is written from the documentation corpus, which is identical on both sides, so it
  does not depend on cases coming back from the company.
- **Evaluation mode**: the same golden file can be run against the real `index.sqlite` on any
  laptop (for example `avaloqdoc search --eval <file>`) and prints top-1 and top-5 hit rates
  per query type. This is the number the Phase 4 decision uses, and it needs no model.
- Add `index.sqlite` to the bundle. *Open: the `bundle` command does not exist yet (issue #5);
  the index is a file in `output/`, so a bundle of `output/` contains it.*
- **Done 2026-09-30** (issue #11), everything above except the bundle. What was built, what
  was decided differently from the list above and why, and the measurements are in the
  review records (outside this repository). In short:
  - `avaloqdoc search`, `avaloqdoc index` (rebuilds the index from the page files where only
    the output is) and `search --eval`. The index is made from `output/pages/`, 111 MB for
    19,863 pages, built in 4 to 7 s; a search takes 0.2 s.
  - Incremental by a hash of the indexed text, not by the manifest's hash: the manifest hashes
    the raw HTML, which misses a change in the conversion and is not there on a laptop that
    has only the output.
  - The golden set has 32 queries (15 identifier, 17 concept). 28 were written from two random
    samples of pages by reviewers who did not know the ranking; 4 are the questions of the
    Phase 1 acceptance, which were not written blind. Measured on the full index with the
    shipped configuration (Porter stemming; title 10, path 5, body 1):

    | Query type | Queries | Top-1 | Top-5 |
    |---|---|---|---|
    | identifier | 15 | 93.3% | 100.0% |
    | concept | 17 | 52.9% | 70.6% |
    | concept, only the 14 written blind | 14 | 42.9% | 64.3% |
    | all | 32 | 71.9% | 84.4% |

    Concept queries by how far the wording is from the page's: small gap 6 of 6 in the top
    five, medium 6 of 7, large 0 of 4.
  - The golden set and the masked fixture made from it are written from the documentation
    and are kept outside this repository; the measurement is `search --eval`.
  - The acceptance on a company laptop is run together with the Phase 1 acceptance.
  - `CLAUDE.md` tells Claude Code how to use the search (issue #20): the same words as the
    acceptance prompt, so an agent in a checkout has them in every session, with or without
    the MCP server of Phase 3.

### Phase 3: MCP server and team rollout

- `avaloqdoc mcp` subcommand exposing two tools: `search(query, section, limit)` and
  `read(path)`.
- Configuration examples for Claude Code and Cursor.
- **Tool descriptions are written for a 4.6/4.7-class reader**: explicit about when to call
  `search`, when to narrow by section, and that `read` takes a path from a search result.
  They are prompts and are reviewed as such.
- **Acceptance happens on a company laptop with the local model**, not on the development
  machine: a fixed list of 5 to 10 golden questions is asked end to end, recording whether
  the agent reached the right page and in how many search rounds. A pass on the development
  machine with a top-tier model does not count.
- One month of team usage. Record every "could not find it" case and classify it as
  identifier or concept failure, noting how many search rounds the agent needed **and which
  model was in use** (the MCP handshake names the client, not the model, so the developer
  notes it). This record is the input to the Phase 4 decision.
- **The record stays on the company side.** It is a local file per laptop, and the Phase 4
  decision is taken there from its counts plus the evaluation-mode numbers. Nothing in this
  phase requires the record to leave the company (section 7).

### Phase 4: hybrid vector search (conditional)

Start only if at least one of these holds after Phase 3:

- Concept queries in the golden set have a **top-5 hit rate under 70%** in evaluation mode
  against the full index. The number is fixed now, before any data exists, so it cannot be
  adjusted to fit the result. *First measurement, 2026-09-30: 70.6% (12 of 17) with the shipped
  weights, 64.7% (11 of 17) with the weights tried first, and 64.3% (9 of 14) if only the
  concept queries written blind are counted: the other three are the Phase 1 acceptance
  questions, which stay close to their page titles and all come first. As the rule is
  written, all 17 count. But 12 of 17 has a 95% interval of about 47% to 87%,
  and the weights were chosen on these same queries: the set is too small to say on which
  side of 70% the search is, whichever queries are counted. About 80 concept queries would
  place the rate within 10 points. The decision point is after Phase 3 in any case. What the
  measurement does show: none of the four large-gap queries reaches the first five under any
  setting tried.*
- Reported failures are mostly concept queries that the agent could not resolve by
  re-querying, especially cross-language questions.

With 4.6/4.7-class agents the second condition is more likely to hold than the original
draft assumed. Vector search helps exactly where a weaker agent is stuck, on a first query
that matches nothing, and it does so without relying on the model.

Design:

- One small ONNX embedding model run through fastembed. Pin the model name and file hash.
  No torch on any laptop.
- Chunk along headings, not fixed length. Chunk ids are content hashes so unchanged text
  keeps its id across rebuilds.
- Same `index.sqlite` gains a `chunks` table and a sqlite-vec vector table, and records in
  its `meta` table the model name, model hash, chunker version and sqlite-vec version. sqlite-vec does
  exact search, which removes the ANN non-determinism described in section 2.
- Query side: run BM25 and vector search, map chunks back to pages, merge with Reciprocal
  Rank Fusion, return pages.
- Vectors are computed only on the crawl machine and shipped in the bundle. `fetch` verifies
  the local query model's hash against `meta` and refuses to run on mismatch.
- Extend the golden set with concept queries and compare hit rates before and after. Enable
  hybrid by default only if the numbers improve.

Estimated bundle growth at full scope: ~180k chunks, ~280 MB of 384-dimensional fp32 vectors
(int8 quantisation divides that by four).

## 6. Working alongside our own Avaloq Scripts codebase

The intended workflow is: the LLM reads our own Avaloq Scripts repository and the Avaloq
documentation, then generates code that fits both. This does not change the decision above.
It strengthens it and adds a few pieces around the agent rather than around the index.

### Why the codebase strengthens the lexical-first decision

- **Code supplies the vocabulary.** The weakness of BM25 was concept queries where the
  developer does not know Avaloq's term. With a codebase in front of it, the agent reads
  existing scripts, sees the identifiers in use, and searches the docs with those exact terms.
  That is the query type BM25 handles best. Concept queries become rarer, which pushes Phase 4
  further out.
- **Agents already navigate code well.** Claude Code and Cursor use grep, glob and file reads
  on the repository natively. Code retrieval is inherently lexical because identifiers matter
  more than meaning; embedding code for retrieval performs worse than grep for code
  generation. There is no case for vectors on the code side.
- **Our own scripts are better examples than the docs.** The docs show generic syntax. The
  repository shows house conventions, naming, error handling and the objects we actually use.
  The agent should read repository patterns first and use the docs for exact semantics and
  parameters.

### Keep the two corpora separate

| | Avaloq docs | Avaloq Scripts repository |
|---|---|---|
| Location | downloaded bundle | git checkout every developer already has |
| Change cadence | monthly, on Avaloq publish | daily |
| Built by | the crawl machine | nobody, it is source |
| Retrieval | FTS5 via MCP | the agent's native grep and file tools |

Do not merge them into one index: different owners, different update cycles, different access
paths.

### What to add

1. **A `CLAUDE.md` or `.cursorrules` in the scripts repository.** It tells the agent the
   workflow: grep the repository for similar scripts first, then call the docs MCP `search`
   scoped to the coding-reference sections for exact syntax and parameters, then generate. It
   also lists house conventions. Highest leverage, about an hour of work. Belongs to Phase 3.
2. **MCP configuration lives in the scripts repository**, pointing at each developer's local
   bundle path. The bundle path is the only per-developer setting.
3. **Optional: a code index in FTS5.** If the scripts repository grows to thousands of files
   and "which scripts use X" needs ranking, add a second FTS5 table for code. It can be built
   locally on each laptop because FTS5 is deterministic; the consistency problem in section 2
   only applies to embeddings.
4. **Candidate for Phase 3: identifier cross-reference.** A script that extracts Avaloq
   identifiers from the repository and resolves each to its docs page, giving the agent a jump
   table from code to reference. It replaces model inference with a lookup, which is worth
   more the weaker the operating model is. Build it if the Phase 3 acceptance run shows more
   than two search rounds per identifier. It runs on the company laptop against the scripts
   repository and its output stays there.

### Policy questions to settle before Phase 3 rollout

- The scripts repository is proprietary code. Whichever LLM tool reads it sends it to that
  vendor's API. Internal data policy must approve this before rollout.
- What, if anything, may leave the company: usage records, failure cases, logs. Until this is
  answered the working assumption is **nothing** (section 7).

None of these questions depends on which index we build.

## 7. Operating environment: models and information flow

Two facts shape how the remaining phases are built (stated 2026-09-30):

- The tool is written with top-tier Claude models on the development machine and operated
  on company laptops with Claude 4.6/4.7-class models.
- Company information may not be shareable back to the development machine.

The pipeline itself (crawl, build, bundle, fetch, FTS5) contains no model call and is not
affected. What is affected is every surface a model reads or acts on at operate time.

### Principles

1. **Deterministic code does the work.** Where the tool can decide something, it does not
   leave it to the model: snippets and breadcrumbs in search results, size-capped index
   files, the identifier cross-reference, hit rates computed by evaluation mode.
2. **Operate-time text is written for the operating model.** MCP tool descriptions, the
   scripts-repository `CLAUDE.md` and this project's `CLAUDE.md` give explicit steps and do
   not rely on inference.
3. **Diagnosis comes from command output, not from model reasoning.** `avaloqdoc verify`
   (#15) and the session issued/expiry line (#16) answer "what is wrong" directly.
   `docs/operations.md` maps every exit code and recurring log message to one action (#18).
   Root-cause work is not attempted on site.
4. **Acceptance is run where the tool is used.** Anything a model consumes is accepted on a
   company laptop with the local model. Results on the development machine are a first check
   only, because they are over-optimistic.
5. **Nothing is assumed to come back.** Every phase can be completed, measured and decided
   on the company side alone.

### What this means in practice

| Need | How it is met without information leaving the company |
|---|---|
| Decide whether to start Phase 4 | evaluation-mode hit rates plus the local usage record, both read on site |
| Tune ranking after a bad result | weights and tokenizer in `config/avaloq.yaml`, changed on site |
| Turn a failure into a regression test | the corpus is identical on both sides, so a question and its expected docs page can be re-created on the development machine from a description, with no company data |
| Diagnose a failed crawl | `verify`, `status`, the runbook table; exit codes already separate "login needed" (2) from "site was down" (1) |
| Fix a defect in the code | made on the development machine and released; on-site changes are limited to configuration |

If data policy later permits sharing, the useful record is small and contains no scripts
code: the query, the docs paths returned, the docs path expected, and the model version. A
query can itself reveal company business, so the developer reviews each record before it is
shared. This is an optional improvement to the feedback loop, not a dependency.

## 8. When to use which

| Situation | Approach | Phase |
|---|---|---|
| Looking up an identifier, syntax element or parameter | FTS5 | 2 |
| Restricting search to the coding reference | FTS5 with section filter | 2 |
| Agent searches and reads on its own before generating code | MCP tools | 3 |
| Only the concept is known, not Avaloq's term for it | hybrid | 4 |
| Everyone must get the same results | bundle distribution, never local builds | all |
| Corpus beyond ~1M chunks, or concurrent writers | server-based vector DB | not applicable |

## 9. Glossary

- **FTS5**: SQLite's built-in full-text search module. Builds an inverted index over text
  columns inside an ordinary `.sqlite` file. Included in Python's `sqlite3` on macOS.
- **BM25**: the standard relevance formula used by FTS5, Lucene and Elasticsearch. Scores a
  document by term frequency (with saturation), term rarity across the corpus, and document
  length normalisation.
- **Chunk**: a slice of a page used as the unit for embedding, needed because embedding
  models have an input length limit and one vector per whole page averages away its meaning.
- **Embedding**: a fixed-length vector representing the meaning of a text, produced by a
  model. Vectors from different models are not comparable.
- **Hybrid search**: running BM25 and vector search together and merging the ranked lists,
  here with Reciprocal Rank Fusion.
- **sqlite-vec**: a SQLite extension that stores vectors and performs exact nearest-neighbour
  search inside the same database file as FTS5.
- **Bundle**: the versioned zip of `output/` plus `index.sqlite` and `MANIFEST.json` that the
  crawl machine publishes and every other laptop downloads.
