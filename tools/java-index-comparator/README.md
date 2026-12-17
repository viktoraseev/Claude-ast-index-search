# Automated Java differential repair

Index MCP Server is the reference for a read-only target project. The live
fixture executes ast-index itself; recognizing a saved JSON shape is not a
successful test.

The repair scope is Java, including shared commands exercised on Java sources.
Non-Java-only commands are explicitly out of scope: they neither count as
passing checks nor block completion of the Java audit. Mixed-language output
is normalized to the Java source scope without repairing other parsers.

The intended repair process collects up to 100 confirmed problems, adds compact
regression tests and fixes, validates the original problem batch, commits and
pushes to a feature branch, then rebuilds and starts a full audit again.
Full coverage and zero unresolved problems are required before the work is
ready for an upstream PR.

Live handlers compare class identities, Java qualified names, file navigation,
symbol and outline declaration identities, references, usages, callers,
implementations, and hierarchy. Import statements are anchored by MCP code search;
stats, query, schema, and db-path are checked against the isolated database.
Universal search checks declaration results, file matches and Java content locations;
annotation grep checks all text contexts against MCP. Constructor, record component,
implicit accessor and tracked annotation checks use an independent JDK syntax parser
and execute both outline and indexed symbol lookup. This requires JDK 17+ (or a
newer JDK supporting the target's Java syntax). The parser only reads sources;
its generated files stay in the artifact directory.

MCP Go-to-Symbol omits constructors and implicit record accessors. Navigation
normalization accounts for that narrower scope; separate structure checks detect
missing constructors or accessors. Anonymous-class methods have no Java qualified
name, so their navigation identity uses name, file and line. Hierarchy compares
explicit source parent edges, including external parents, and MCP project children.
Search reference aggregation, base ranking and navigation options have executable
checks. Advanced ranking and other unresolved command contracts remain explicitly
pending. A passing subset never establishes a complete audit.

The inherited Java member-type fixture executes graph dependency pages, reverse
traversal and RWR exploration against compact authored sources. Javac validates
positive imports/qualified names/lexical inheritance and rejects access and
nonstatic-import guards. Hiding and diamond identities are checked directly.
It also checks public member exports through accessible subclasses of hidden
owners, retaining declaring identities and rejecting direct hidden-owner access.
A separate parent-alias fixture checks qualified, static-imported and lexical
parents through hidden enclosing owners in opposite file orders, inherited
calls, shadowing precedence, graph pages/reverse edges and exploration callers.
Javac accepts the positive sources and rejects the access/import guards.
This is independent source/state coverage, not MCP equivalence; compiler-wide
dispatch, local-class shadows and attached roots remain pending in the broader
semantic contracts.

The local-interface fixture compiles small Java sources with javac and checks
declaration, block and sibling-method boundaries, nested types and static
members through graph pages, reverse edges, paths and exploration. It uses a
complete private file inventory and rejects silent applicability skips. This
is independent source/state coverage, not MCP equivalence; declaration-site
receiver binding and compiler-wide local-type/overload dispatch remain pending.

Commands without an equivalent Index MCP operation use separately labelled
independent source/state or internal CLI checks. Synthetic Java fixtures complement
live project checks; they do not replace unresolved target or syntax contracts.

The Java search-format fixture executes literal and ranked search against authored
Java sources in colliding roots. It checks all four sections, source snippets,
reference counts, Unicode escaping, literal OR terms, empty/missing inputs and
zero/limited/full JSON and text pages. These are independent source/state checks,
not MCP equivalence. Intent fallback and exploration formats remain pending.

The Java file-view format fixture executes `file`, `outline`, `imports` and
`api` against small authored Java sources. It checks source identities, import
syntax, snippets, limits, empty/missing inputs and text/JSON rendering without
using native DB rows as expected declarations. This is independent source/state
coverage, not MCP equivalence. Other command formats, diagram-format selection
and attached-root API scope remain pending.

The Java project-format fixture checks map/conventions declarations, aggregate
counts, ordered pages, empty/missing indexes, unreadable sources and JSON/text
rendering. It also exercises `agrep` global-format/`--json` composition, fallback
and exit propagation through a disposable provider. These are independent
source/state and internal CLI contracts, not MCP or external parser equivalence.
Ambiguous Java graph rendering and remaining global-selector failure composition
keep the aggregate format contract pending.

The Java navigation-scope fixture executes class, symbol, implementations,
refs, usages, hierarchy and search on disposable sources in colliding roots.
It checks literal file/module/cwd selector intersections, case, wildcard
characters in paths, indexed and lexical usages, root ownership, pagination
and rendered identities. This is independent source/state coverage, not MCP
equivalence. Caller/call-tree selector composition and module/map/analysis/
graph/conventions/explore scope remain pending in the overall scope matrix.

Replay streams the first 100 failures in capture order plus every unsupported
or error contract. Each check executes the current CLI against a rebuilt index;
all recorded oracle operations and pagination requests are bound to their
original scope. Reference checks are planned only for confirmed project
declarations, rather than lexical keywords and unresolved external names.
Use `case_fixture.py --mcp-name intellij-index` to resolve the server through Codex
and refresh checks that need oracle requests absent from the saved evidence.
Replay retains the original caller expectation and records additive constructor
corrections only when each added caller has matching MCP and JDK source evidence.
When the adapter needs additional queries, `--oracle-evidence` can supply them
from another capture of the same source snapshot and IntelliJ model.
Repeat `--java-dependency-root` with `audit.py`, `case_fixture.py` or `cycle.py` to
attach explicit Java source directories to a separate graph. The graph uses
their signatures, and caller queries report only main-project files. Audit
and replay fingerprint these sources and rebuild the graph when they change.
Pass `--java-lombok-jar` with an explicitly trusted Lombok JAR to retry
unresolved compiler positions that depend on Lombok-generated declarations.
The audit records the JAR fingerprint, and replay requires the matching JAR
to be supplied explicitly.
Repeat `--java-classpath-jar` in classpath order when compiler attribution of
Java source calls requires compiled dependencies. The audit fingerprints the
JARs and replay verifies the same ordered classpath. Repeat
`--java-classpath-extra-jar` in replay to append dependencies for fresh
compiler attribution. Replay records the combined classpath in its own
checkpoint and retains the archived MCP replies for comparison.
When both the IDEA model and classpath are supplied, native graph construction
uses the source folders and compile dependency order of each configured module.
Set `AST_INDEX_MAX_FILE_SIZE` in bytes when the audit needs to index larger
Java files, including generated dependency sources. The setting is part of the
checkpoint identity. Use the same setting to verify completed evidence or to
reuse native indexes from a saved replay.
Set `AST_INDEX_AUDIT_GRAPH_TIMEOUT` to a positive number of seconds to
override the graph build deadline. It defaults to 600 seconds for syntax
resolution and 3600 seconds when the native graph also runs javac with a
configured module classpath. Individual CLI queries keep their own deadlines.
Set `AST_INDEX_AUDIT_JAVAC_HEAP_MIB` to adjust the maximum heap of the
persistent javac worker. The default is 512 MiB. A larger heap can avoid
restarting the worker for source graphs that exceed the default.

The cycle driver automates build, audit, agent work, original-batch replay,
workspace tests, commit and push. It requires a feature branch and a clean
worktree, except for local AGENTS.md instructions. Its coding-agent command is
replaceable. Failed repair tests or builds return to the agent with the original
evidence and failure logs, without committing. After a complete audit it reruns workspace tests and creates or
verifies an upstream PR at the tested commit. Missing contracts prevent that
final step.

The audit's `--problem-limit` counts mismatches. Unsupported checks stay in
the evidence and prevent completion.

When Index MCP uses a separately generated IntelliJ project, pass its opened
directory with `--mcp-idea-model` to `audit.py` or `cycle.py`. Keep
`--project-root` pointed at the original source tree. The audit identifies the
model by its module configuration and translates module-relative paths to source
paths. Live batch replay uses the same model recorded in the audit evidence.

If IntelliJ text search cannot read the external source tree, pass
`--mcp-text-mirror` with a subdirectory of the opened model containing copies of
the Java sources at their original project-relative paths. Keep the mirror
outside the model's Java source roots so semantic searches only index the
originals. For a separate model, prepare the mirror with this command.

```sh
python3 tools/java-index-comparator/prepare_text_mirror.py \
  --project-root SOURCE --mcp-idea-model MODEL
```

The audit automatically uses the prepared `audit-text-mirror` directory.
Use `--mcp-text-mirror` to select a different directory. The audit checks the
inventory and contents against the source snapshot and records the mirror
path for live replay.

Add `--create-model` to prepare a new IntelliJ project directory with Java
source roots inferred from package declarations. Open the generated project
in IntelliJ before starting the audit. For projects that need a dependency
model, configure it in IntelliJ or pass the corresponding dependency roots
and classpath to the audit.

For several folders, use `cycle_projects.py` with one `--project-root` per folder
in the desired repair order. All folders must pass at the same commit before one
PR is opened. A fix for a later folder makes earlier results obsolete and requires
fresh verification. An already-running per-folder cycle is allowed to finish
without launching a duplicate. `--target-output` reuses existing per-folder
artifacts, and `--defer-pr` verifies the whole set without opening a PR.
Use `--target-config` for folders that need their own IntelliJ model, Java
dependency roots, or archives. The JSON file maps project roots to
`mcp_idea_model`, `mcp_text_mirror`, `java_dependency_roots` (an array), `java_lombok_jar`, `java_classpath_jars` (an array),
`oracle_evidence`, and `text_evidence` options. Relative paths resolve from the configuration file's
directory. Folders without an entry use the common CLI options.
The entry point's `--help` lists invocation options. Coordinator artifacts belong
inside this repository's `.artifacts/`, outside every read-only target folder.

A saved green summary is insufficient for a PR. The final gate rechecks the
actual evidence, coverage, source inventory, binary and fixture fingerprints,
plus the audited commit and clean worktree. An obsolete audit requires a fresh
scan; it cannot authorize publication.

Audits resume from durable checkpoints. Artifacts and agent transcripts stay
outside the target project, under a persistent directory excluded from Git.
Only aggregates are printed; target sources and MCP payloads are not printed
or committed. Source or binary changes invalidate evidence.

MCP configuration is discovered through Codex MCP. An explicit MCP URL is
available when the server is running but is absent from that configuration.
Every target must be open in Index MCP Server.

A fresh `audit.py` run or a `cycle.py` round can use `--oracle-evidence /path/to/evidence.sqlite`
to replay complete responses for identical requests from the same source,
IntelliJ model and Index MCP server snapshot. Native checks run again.
Requests absent from the archive and cursor-bearing replies use the live server.
Both commands accept `--text-evidence` to reuse hash-verified text snapshots in
batch mode. Pass both archive options again when resuming `cycle.py`.

The repair cycle invokes `case_fixture.py --evidence` to verify the saved
batch against the current binary. Historical databases from `collect.py`
and `compare.py` can still be inspected with `case_fixture.py --comparison-db`,
which validates stored JSON contracts.
