//! Turning name-based references into symbol-to-symbol edges: which
//! definition owns each reference, and which definition its name denotes.

use std::cell::RefCell;
use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet, VecDeque};
use std::path::Path;
use std::time::Instant;

use anyhow::{Context, Result};
use rayon::prelude::*;
use regex::Regex;
use rusqlite::Connection;
use serde::Serialize;

use super::java::{
    ExpressionCall, FunctionalResult, InvocationArgument, JavaReceiver, JavaSource,
    ReceiverTypeSite, TypeAccess, TypeReference,
};
use super::metrics::compute_metrics;
use super::rust::{crate_name, module_location, parse_uses, FileUses, ModuleScope};
use super::schema::{column_candidates, link_models, underscore, ModelClass, SchemaLinkSummary};
use super::{
    is_container_kind, is_node_kind, is_path_suffix, is_schema_kind, language_family, short_name,
    Confidence, AMBIGUITY_CAP, DEPENDENTS_DEPTH,
};
use crate::commands::is_test_path;
use crate::db::{self, SymbolEdgeRow};

mod compiler;

/// Inheritance chains deeper than this are cut; real hierarchies are shallow
/// and a cap keeps a malformed cyclic `inheritance` table from looping.
const MAX_ANCESTOR_DEPTH: usize = 8;

// Resolving each fluent step consumes depth in both declaration and value
// resolution. Leave room for the syntax walk and its initial receiver binding.
const JAVA_RECEIVER_RESOLUTION_DEPTH: usize = 112;

type JavaValueCache = HashMap<(u32, JavaReceiver, usize), Option<(u32, JavaReceiver)>>;
type JavaInvocationSites = HashSet<(u32, i64, Option<usize>, String)>;

struct JavaResultBindings {
    types: HashMap<String, (u32, String)>,
    explicit: bool,
}

#[derive(Clone, Copy)]
enum JavaAncestor<'a> {
    Indexed(u32),
    External(&'a str),
}

thread_local! {
    // Cleared for each reference; repeated unsuccessful chain projections
    // otherwise expand exponentially even with a recursion depth bound.
    static JAVA_VALUE_CACHE: RefCell<JavaValueCache> = RefCell::new(HashMap::new());
    static JAVA_ACTIVE_INVOCATIONS: RefCell<JavaInvocationSites> = RefCell::new(HashSet::new());
    static JAVA_ACTIVE_CALLBACKS: RefCell<JavaInvocationSites> = RefCell::new(HashSet::new());
}

fn strip_source_extension(path: &str) -> &str {
    let file_start = path.rfind('/').map(|index| index + 1).unwrap_or(0);
    match path[file_start..].rfind('.') {
        Some(dot) if dot > 0 => &path[..file_start + dot],
        _ => path,
    }
}

fn normalize_relative(dir: &str, spec: &str) -> String {
    let mut parts: Vec<&str> = if dir.is_empty() {
        Vec::new()
    } else {
        dir.split('/').collect()
    };
    for segment in spec.split('/') {
        match segment {
            "" | "." => {}
            ".." => {
                parts.pop();
            }
            other => parts.push(other),
        }
    }
    parts.join("/")
}

#[derive(Clone, Debug)]
struct ImportTarget {
    path: String,
    /// `true` for load-path or alias style specifiers (`require "a/b"`,
    /// `from "shared/components/Button"`) that match by path suffix.
    bare: bool,
    /// `/path`, precomputed for suffix matching of bare specifiers.
    slashed: String,
}

impl ImportTarget {
    fn new(path: &str, bare: bool) -> ImportTarget {
        ImportTarget {
            path: path.to_string(),
            bare,
            slashed: format!("/{path}"),
        }
    }

    fn parse(importing_path: &str, spec: &str) -> Option<ImportTarget> {
        let spec = spec.trim().trim_matches(|c| c == '\'' || c == '"');
        if spec.is_empty() || spec.chars().any(char::is_whitespace) {
            return None;
        }
        if spec.starts_with('.') {
            let dir = importing_path
                .rsplit_once('/')
                .map(|(dir, _)| dir)
                .unwrap_or("");
            let resolved = normalize_relative(dir, spec);
            (!resolved.is_empty())
                .then(|| ImportTarget::new(strip_source_extension(&resolved), false))
        } else {
            let spec = spec
                .strip_prefix("@/")
                .or_else(|| spec.strip_prefix("~/"))
                .unwrap_or(spec)
                .trim_start_matches('/');
            (!spec.is_empty()).then(|| ImportTarget::new(strip_source_extension(spec), true))
        }
    }

    /// A directory import also matches files below it, which covers the
    /// `index.js` re-export pattern without reading the index file.
    fn matches(&self, candidate_stem: &str) -> bool {
        let path = self.path.as_str();
        if candidate_stem == path {
            return true;
        }
        let below = |stem: &str| {
            stem.len() > path.len() && stem.starts_with(path) && stem.as_bytes()[path.len()] == b'/'
        };
        if below(candidate_stem) {
            return true;
        }
        if !self.bare {
            return false;
        }
        let needle = self.slashed.as_str();
        candidate_stem.ends_with(needle)
            || candidate_stem
                .match_indices(needle)
                .any(|(at, _)| candidate_stem.as_bytes().get(at + needle.len()) == Some(&b'/'))
    }

    fn is_exact(&self, candidate_stem: &str) -> bool {
        let path = self.path.as_str();
        let exact = |stem: &str| stem == path || stem.strip_suffix("/index") == Some(path);
        if exact(candidate_stem) {
            return true;
        }
        self.bare
            && (candidate_stem.ends_with(self.slashed.as_str())
                || candidate_stem
                    .strip_suffix("/index")
                    .is_some_and(|stem| stem.ends_with(self.slashed.as_str())))
    }
}

/// Import bindings of one JavaScript / TypeScript module, read from source.
#[derive(Default)]
struct ModuleImports {
    /// local name -> (exported name, index into `FileNode::imports`)
    bindings: HashMap<String, (String, usize)>,
    /// `import * as ns` -> index into `FileNode::imports`
    namespaces: HashMap<String, usize>,
}

fn js_import_regex() -> &'static Regex {
    static CELL: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
    CELL.get_or_init(|| {
        Regex::new(r#"(?m)^[ \t]*import\s+(?:type\s+)?([^;'"]*?)\s*from\s*['"]([^'"\n]+)['"]"#)
            .expect("import regex must compile")
    })
}

fn js_require_regex() -> &'static Regex {
    static CELL: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
    CELL.get_or_init(|| {
        Regex::new(
            r#"\b(?:const|let|var)\s+(\{[^}]*\}|[A-Za-z_$][\w$]*)\s*=\s*require\(\s*['"]([^'"\n]+)['"]\s*\)"#,
        )
        .expect("require regex must compile")
    })
}

fn is_js_identifier(text: &str) -> bool {
    let mut chars = text.chars();
    chars
        .next()
        .is_some_and(|c| c.is_alphabetic() || c == '_' || c == '$')
        && chars.all(|c| c.is_alphanumeric() || c == '_' || c == '$')
}

/// Record the bindings of one import clause (`Default, { a, b as c }`,
/// `* as ns`, or a CommonJS destructuring pattern with `alias` = `:`).
fn add_import_clause(clause: &str, target: usize, alias: &str, imports: &mut ModuleImports) {
    let clause = clause.trim();
    let (outside, named) = match (clause.find('{'), clause.rfind('}')) {
        (Some(open), Some(close)) if close > open => (
            format!("{}{}", &clause[..open], &clause[close + 1..]),
            Some(&clause[open + 1..close]),
        ),
        _ => (clause.to_string(), None),
    };
    if let Some(named) = named {
        for item in named.split(',') {
            let item = item.trim();
            let item = item.strip_prefix("type ").unwrap_or(item).trim();
            let (exported, local) = match item.split_once(alias) {
                Some((exported, local)) => (exported.trim(), local.trim()),
                None => (item, item),
            };
            if !is_js_identifier(local) {
                continue;
            }
            let exported = if exported == "default" || !is_js_identifier(exported) {
                local
            } else {
                exported
            };
            imports
                .bindings
                .insert(local.to_string(), (exported.to_string(), target));
        }
    }
    for part in outside.split(',') {
        let part = part.trim();
        if let Some(rest) = part.strip_prefix('*') {
            if let Some(namespace) = rest.trim().strip_prefix("as") {
                let namespace = namespace.trim();
                if is_js_identifier(namespace) {
                    imports.namespaces.insert(namespace.to_string(), target);
                }
            }
        } else if is_js_identifier(part) {
            imports
                .bindings
                .insert(part.to_string(), (part.to_string(), target));
        }
    }
}

fn parse_module_imports(
    path: &str,
    content: &str,
    targets: &mut Vec<ImportTarget>,
) -> ModuleImports {
    let mut imports = ModuleImports::default();
    let mut add = |clause: &str, spec: &str, alias: &str, imports: &mut ModuleImports| {
        if let Some(target) = ImportTarget::parse(path, spec) {
            targets.push(target);
            add_import_clause(clause, targets.len() - 1, alias, imports);
        }
    };
    for captures in js_import_regex().captures_iter(content) {
        add(&captures[1], &captures[2], " as ", &mut imports);
    }
    if content.contains("require(") {
        for captures in js_require_regex().captures_iter(content) {
            add(&captures[1], &captures[2], ":", &mut imports);
        }
    }
    imports
}

/// What `graph build` reads from a file's source besides the index: the
/// import bindings of a JavaScript / TypeScript module, the `use`
/// declarations of a Rust file.
enum ParsedSource {
    Js(ModuleImports, Vec<ImportTarget>),
    Rust(FileUses),
    Java(JavaSource),
}

// ---------------------------------------------------------------------------
// Reference usage classification (from the stored line text)
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Usage<'a> {
    /// Plain `Name` or `name(`.
    Bare,
    /// Every occurrence is a namespace qualifier (`Name::Other`): the
    /// dependency is on `Other`, which has its own reference row.
    Namespace,
    /// A hash key, keyword argument or object key (`name: value`).
    Label,
    /// The whole of a string literal (`'Name'`).
    StringLiteral,
    /// Inside prose: a string that is not a constant path, or a comment.
    Prose,
    /// A Ruby symbol (`:name`), e.g. a callback or a stubbed method name.
    Symbol,
    /// The name is not in the stored (truncated) line text, so the way it
    /// is used is unknown.
    Unseen,
    /// `A::B::Name` (`absolute` for a leading `::`).
    Qualified { absolute: bool, path: &'a str },
    /// `self.name` / `this.name`.
    SelfReceiver,
    /// `Type.name` / `A::Type.name`.
    TypeReceiver(&'a str),
    /// `value.name` (token `value`), `call().name` or `.name` on a
    /// continuation line (empty token).
    UnknownReceiver(&'a str),
}

fn is_ident_char(character: char) -> bool {
    character.is_alphanumeric() || character == '_'
}

/// Longest suffix of `text` made only of characters accepted by `allowed`.
fn trailing_run(text: &str, allowed: impl Fn(char) -> bool) -> &str {
    let mut start = text.len();
    for (index, character) in text.char_indices().rev() {
        if !allowed(character) {
            break;
        }
        start = index;
    }
    &text[start..]
}

/// Where a byte offset of a source line falls: code, a string literal
/// (with the offset of its opening quote), or a trailing comment.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Lexical {
    Code,
    String { open: usize, quote: char },
    Comment,
}

/// Scan `line[..offset]` tracking quotes, escapes, `#{}` / `${}`
/// interpolation and trailing comments. Heuristic by design: the stored
/// context is one (possibly truncated) line, not a token stream.
fn lexical_state(line: &str, offset: usize, ruby: bool) -> Lexical {
    let mut state: Vec<Lexical> = vec![Lexical::Code];
    let mut chars = line[..offset].char_indices().peekable();
    while let Some((index, character)) = chars.next() {
        let current = *state.last().unwrap_or(&Lexical::Code);
        match current {
            Lexical::Comment => return Lexical::Comment,
            Lexical::Code => match character {
                '\'' | '"' | '`' => state.push(Lexical::String {
                    open: index,
                    quote: character,
                }),
                '#' if ruby && chars.peek().map(|(_, c)| *c) != Some('{') => {
                    return Lexical::Comment;
                }
                '/' if !ruby && chars.peek().map(|(_, c)| *c) == Some('/') => {
                    return Lexical::Comment;
                }
                '}' if state.len() > 1 => {
                    state.pop();
                }
                _ => {}
            },
            Lexical::String { quote, .. } => match character {
                '\\' => {
                    chars.next();
                }
                c if c == quote => {
                    state.pop();
                }
                '#' | '$' if quote != '\'' && chars.peek().map(|(_, c)| *c) == Some('{') => {
                    chars.next();
                    state.push(Lexical::Code);
                }
                _ => {}
            },
        }
    }
    *state.last().unwrap_or(&Lexical::Code)
}

fn is_constant_path(text: &str) -> bool {
    let text = text.trim_start_matches("::");
    !text.is_empty()
        && text.split("::").all(|segment| {
            segment.chars().next().is_some_and(char::is_uppercase)
                && segment.chars().all(|c| c.is_alphanumeric() || c == '_')
        })
}

fn classify_usage<'a>(context: Option<&'a str>, name: &str, ruby: bool) -> Usage<'a> {
    let Some(context) = context else {
        return Usage::Bare;
    };
    // The reference extractor records a lowercase name when it is called:
    // `name(` in every language, and in Ruby also `recv.name` and a bare
    // `name` that is not a local. A call with parentheses on the line is the
    // likeliest producer of the row; `:name` and `name:` never are.
    let call_only = name.chars().next().is_some_and(char::is_lowercase)
        && !name.ends_with('?')
        && !name.ends_with('!');
    let terminated = name.ends_with('?') || name.ends_with('!');
    let occurrences: Vec<usize> = context
        .match_indices(name)
        .map(|(position, _)| position)
        .filter(|&position| {
            let previous = context[..position].chars().next_back();
            let next = context[position + name.len()..].chars().next();
            !previous.is_some_and(|c| is_ident_char(c) || c == '@' || c == '$')
                && (terminated || !next.is_some_and(is_ident_char))
        })
        .collect();
    if occurrences.is_empty() {
        return Usage::Unseen;
    }
    let called: Vec<usize> = occurrences
        .iter()
        .copied()
        .filter(|&position| {
            context[position + name.len()..]
                .trim_start()
                .starts_with('(')
        })
        .collect();
    let candidates = if call_only && !called.is_empty() {
        called
    } else {
        occurrences
    };
    let mut saw_namespace = false;
    let mut saw_label = false;
    let mut saw_prose = false;
    for position in candidates {
        let before = &context[..position];
        let after = &context[position + name.len()..];
        match lexical_state(context, position, ruby) {
            Lexical::Comment => {
                saw_prose = true;
                continue;
            }
            Lexical::String { open, quote } => {
                let content_start = open + quote.len_utf8();
                let content_end = after
                    .find(quote)
                    .map(|index| position + name.len() + index)
                    .unwrap_or(context.len());
                if !is_constant_path(&context[content_start..content_end]) {
                    saw_prose = true;
                    continue;
                }
                if after.starts_with("::") {
                    saw_namespace = true;
                    continue;
                }
                if content_start == position {
                    return Usage::StringLiteral;
                }
            }
            Lexical::Code => {}
        }
        if after.starts_with("::") {
            saw_namespace = true;
            continue;
        }
        let next = after.chars().next();
        if next == Some(':') && !before.trim_end().ends_with("case") {
            saw_label = true;
            continue;
        }
        if ruby && before.ends_with(':') && !before.ends_with("::") {
            // `map(&:total)` and the methods `delegate` forwards are called
            // on another object, not on the surrounding class.
            if before.ends_with("&:") || is_delegated_name(context, before) {
                return Usage::UnknownReceiver("");
            }
            return Usage::Symbol;
        }
        return classify_prefix(before);
    }
    if saw_namespace {
        Usage::Namespace
    } else if saw_label {
        Usage::Label
    } else if saw_prose {
        Usage::Prose
    } else {
        Usage::Bare
    }
}

/// A method name `delegate` forwards (`delegate :name, to: :owner` — `name`,
/// not the `owner` target, which is a method of the class itself).
fn is_delegated_name(context: &str, before: &str) -> bool {
    context.trim_start().starts_with("delegate ")
        && !before.trim_end_matches(':').trim_end().ends_with("to:")
}

fn classify_prefix(before: &str) -> Usage<'_> {
    if before.ends_with("::") {
        let chain = trailing_run(before, |c| is_ident_char(c) || c == ':');
        let path = chain.trim_start_matches("::").trim_end_matches("::");
        // Rust `Self::name` names an item of the enclosing `impl` block.
        if path == "Self" {
            return Usage::SelfReceiver;
        }
        return Usage::Qualified {
            absolute: chain.starts_with("::"),
            path,
        };
    }
    let trimmed = before.trim_end();
    let Some(receiver) = trimmed.strip_suffix('.') else {
        return Usage::Bare;
    };
    // `..` / `...` are ranges and spreads, not member access.
    if receiver.ends_with('.') {
        return Usage::Bare;
    }
    let receiver = receiver
        .strip_suffix('&')
        .or_else(|| receiver.strip_suffix('?'))
        .unwrap_or(receiver);
    let token = trailing_run(receiver, |c| {
        is_ident_char(c) || c == ':' || c == '@' || c == '$'
    });
    match token {
        "self" | "this" | "super" => Usage::SelfReceiver,
        _ => {
            let bare = token.trim_start_matches("::");
            if bare.chars().next().is_some_and(char::is_uppercase) {
                Usage::TypeReceiver(token)
            } else {
                Usage::UnknownReceiver(token)
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Graph builder
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum DropReason {
    /// The reference sits outside every definition (file-level code).
    NoOwner,
    /// No definition with that name exists in the same language, or a
    /// JavaScript name that the module imports from a package or never
    /// imports at all.
    External,
    /// The reference is the definition's own declaration line.
    Declaration,
    /// Only used as a namespace qualifier; the qualified name carries the edge.
    Namespace,
    /// Used as a hash / object key or keyword argument, not as a reference.
    Label,
    /// Only mentioned in a comment or in the prose of a string.
    Prose,
    /// `A::B::Name` where no indexed definition has that qualified name.
    QualifiedUnresolved,
    /// `Type.name` where neither `Type` nor its ancestors define `name`, or a
    /// member call on a value of unknown type in a module-scoped language.
    ReceiverUnresolved,
    /// More than [`AMBIGUITY_CAP`] candidates.
    TooAmbiguous,
    /// Recursion or a reference resolving to its own owner.
    SelfReference,
}

impl DropReason {
    fn as_str(self) -> &'static str {
        match self {
            DropReason::NoOwner => "no_owner",
            DropReason::External => "external",
            DropReason::Declaration => "declaration",
            DropReason::Namespace => "namespace",
            DropReason::Label => "label",
            DropReason::Prose => "prose",
            DropReason::QualifiedUnresolved => "qualified_unresolved",
            DropReason::ReceiverUnresolved => "receiver_unresolved",
            DropReason::TooAmbiguous => "too_ambiguous",
            DropReason::SelfReference => "self_reference",
        }
    }
}

struct FileNode {
    path: String,
    root_path: String,
    stem: String,
    family: &'static str,
    /// An installed package ([`db::is_third_party_path`]): neither the source
    /// nor the target of an edge, because resolving a project name against
    /// every copy under `node_modules` only multiplies ambiguity.
    vendor: bool,
    /// Under a test directory or named like a test (see [`is_test_path`]).
    test: bool,
    has_ranges: bool,
    symbols: Vec<u32>,
    imports: Vec<ImportTarget>,
    /// Import bindings read from source; `Some` means the language scopes
    /// names to the module, so a name that is neither defined in the file nor
    /// imported cannot denote another file's definition.
    module: Option<ModuleImports>,
    java: Option<JavaSource>,
    /// Rust only: the crate ([`RustIndex::crates`]) and the module path the
    /// file is (`commands::graph` for `src/commands/graph/mod.rs`). Its
    /// top-level definitions live in that namespace.
    rust_crate: Option<u32>,
    namespace: String,
}

/// Rust crates and the `use` scope of every module, read from source.
#[derive(Default)]
struct RustIndex {
    /// Crate key ([`super::rust::ModuleLocation::crate_key`], per root) -> id.
    crates: HashMap<String, u32>,
    /// Library name other crates write (`ast_index`) -> crate id.
    by_name: HashMap<String, u32>,
    /// `(crate, module path)` of every module: each file's, the modules its
    /// path goes through, and inline `mod` blocks.
    modules: HashSet<(u32, String)>,
    scopes: HashMap<(u32, String), ModuleScope>,
}

/// Rust paths that never name a definition of the project.
fn is_external_rust_root(segment: &str) -> bool {
    matches!(segment, "std" | "core" | "alloc")
}

fn join_path(base: &str, rest: &[&str]) -> String {
    let mut path = base.to_string();
    for segment in rest {
        if !path.is_empty() {
            path.push_str("::");
        }
        path.push_str(segment);
    }
    path
}

struct SymNode {
    id: i64,
    file: u32,
    name: String,
    kind: String,
    line: i64,
    /// Java syntax and indexed declarations both preserve source order.
    java_callable_ordinal: usize,
    java_site: Option<usize>,
    /// `end_line`, or the start line when the parser reports no range.
    end: i64,
    has_range: bool,
    container: Option<u32>,
    /// Namespace path (`Outer::Inner::name`) used for scoped resolution.
    qual: String,
    /// Nested in a block that is not a namespace (`describe "..."`,
    /// `let(:x)`), so no other file can reference it.
    file_private: bool,
}

#[derive(Clone, Debug)]
struct Resolution {
    confidence: Confidence,
    targets: Vec<u32>,
    /// A creation can resolve its class while retaining uncertain overloads.
    /// Keep these separate so the class edge does not inherit their ambiguity.
    alternatives: Vec<u32>,
}

impl Resolution {
    fn new(confidence: Confidence, targets: Vec<u32>) -> Resolution {
        Resolution {
            confidence,
            targets,
            alternatives: Vec::new(),
        }
    }
}

struct Builder {
    compiler_calls: compiler::Calls,
    files: Vec<FileNode>,
    file_index: HashMap<i64, u32>,
    syms: Vec<SymNode>,
    by_short: HashMap<String, Vec<u32>>,
    /// Namespace path (`Outer::Inner::name`) -> definitions with that path.
    by_qual: HashMap<String, Vec<u32>>,
    /// Namespace path of a class -> its resolved ancestors. Keyed by path
    /// rather than by definition because Ruby classes are reopened across
    /// files and every reopening shares the same ancestors.
    parents: HashMap<String, Vec<u32>>,
    /// Java local types and attached roots can share a namespace path.
    java_parents: HashMap<u32, Vec<u32>>,
    /// Namespace path of a class -> its superclass as written and, when the
    /// graph resolved it, the superclass's namespace path.
    superclasses: HashMap<String, (String, Option<String>)>,
    /// Namespace path of a Rails model -> the `db/schema.rb` tables it reads.
    model_tables: HashMap<String, Vec<u32>>,
    /// Table definition -> its columns by column name.
    table_columns: HashMap<u32, HashMap<String, u32>>,
    schema: Option<SchemaLinkSummary>,
    rust: RustIndex,
    /// Per importing file: whether one of its imports points at a file,
    /// keyed by that file. Every reference to a common name asks this for
    /// the same candidate files again, and each answer is a scan of the
    /// file's import specifiers.
    import_memo: Vec<std::sync::Mutex<HashMap<u32, bool>>>,
}

fn absolute_file_path(root: &Path, root_path: &str, path: &str) -> std::path::PathBuf {
    if root_path.is_empty() {
        root.join(path)
    } else {
        Path::new(root_path).join(path)
    }
}

impl Builder {
    fn load(conn: &Connection, root: &Path) -> Result<Builder> {
        let file_rows = db::load_graph_files(conn)?;
        let parsed: Vec<Option<ParsedSource>> = file_rows
            .par_iter()
            .map(|row| -> Result<Option<ParsedSource>> {
                let family = language_family(&row.path);
                if (!matches!(family, "js" | "rust") && !row.path.ends_with(".java"))
                    || db::is_third_party_path(&row.path)
                {
                    return Ok(None);
                }
                if row.path.ends_with(".java") {
                    let path = absolute_file_path(root, &row.root_path, &row.path);
                    let content = std::fs::read_to_string(&path).with_context(|| {
                        format!("Failed to read Java graph source {}", path.display())
                    })?;
                    let java = JavaSource::parse(&content).with_context(|| {
                        format!("Failed to parse Java graph source {}", path.display())
                    })?;
                    return Ok(Some(ParsedSource::Java(java)));
                }
                let Ok(content) =
                    std::fs::read_to_string(absolute_file_path(root, &row.root_path, &row.path))
                else {
                    return Ok(None);
                };
                if family == "rust" {
                    return Ok(parse_uses(&content).map(ParsedSource::Rust));
                }
                let mut imports = Vec::new();
                let module = parse_module_imports(&row.path, &content, &mut imports);
                Ok(Some(ParsedSource::Js(module, imports)))
            })
            .collect::<Result<Vec<_>>>()?;
        let mut files = Vec::with_capacity(file_rows.len());
        let mut file_index = HashMap::with_capacity(file_rows.len());
        let mut rust = RustIndex::default();
        let mut rust_uses: Vec<(u32, FileUses)> = Vec::new();
        for (row, parsed) in file_rows.into_iter().zip(parsed) {
            let index = files.len() as u32;
            file_index.insert(row.id, index);
            let family = language_family(&row.path);
            let vendor = db::is_third_party_path(&row.path);
            let (module, imports, java) = match parsed {
                Some(ParsedSource::Js(module, imports)) => (Some(module), imports, None),
                Some(ParsedSource::Rust(uses)) => {
                    rust_uses.push((index, uses));
                    (None, Vec::new(), None)
                }
                Some(ParsedSource::Java(java)) => (None, Vec::new(), Some(java)),
                None => (None, Vec::new(), None),
            };
            let (rust_crate, namespace) = if family == "rust" && !vendor {
                let location = module_location(&row.path);
                let key = format!("{}\0{}", row.root_path, location.crate_key);
                let next = rust.crates.len() as u32;
                let id = *rust.crates.entry(key).or_insert(next);
                if id == next {
                    if let Some(name) = location.package.as_deref().and_then(|package| {
                        crate_name(&absolute_file_path(root, &row.root_path, ""), package)
                    }) {
                        rust.by_name.entry(name).or_insert(id);
                    }
                }
                let mut prefix = String::new();
                rust.modules.insert((id, String::new()));
                for segment in location.module.split("::").filter(|s| !s.is_empty()) {
                    prefix = join_path(&prefix, &[segment]);
                    rust.modules.insert((id, prefix.clone()));
                }
                (Some(id), location.module)
            } else if let Some(java) = &java {
                (None, java.package.clone())
            } else {
                (None, String::new())
            };
            files.push(FileNode {
                stem: strip_source_extension(&row.path).to_string(),
                family,
                vendor,
                test: is_test_path(&row.path),
                path: row.path,
                root_path: row.root_path,
                has_ranges: false,
                symbols: Vec::new(),
                imports,
                module,
                java,
                rust_crate,
                namespace,
            });
        }

        let symbol_rows = db::load_graph_symbols(conn)?;
        let mut syms = Vec::with_capacity(symbol_rows.len());
        let mut java_symbol_ordinals: HashMap<(u32, String, i64, String), usize> = HashMap::new();
        for row in symbol_rows {
            let Some(&file) = file_index.get(&row.file_id) else {
                continue;
            };
            let index = syms.len() as u32;
            let file_node = &mut files[file as usize];
            file_node.symbols.push(index);
            if row.end_line.is_some() {
                file_node.has_ranges = true;
            }
            if row.kind == "import" && file_node.module.is_none() {
                if let Some(target) = ImportTarget::parse(&file_node.path, &row.name) {
                    file_node.imports.push(target);
                }
            }
            let java_callable_ordinal = if file_node.java.is_some() {
                let next = java_symbol_ordinals
                    .entry((file, row.name.clone(), row.line, row.kind.clone()))
                    .or_default();
                let ordinal = *next;
                *next += 1;
                ordinal
            } else {
                0
            };
            let java_site = file_node.java.as_ref().and_then(|java| {
                java.symbol_site(&row.name, row.line, &row.kind, java_callable_ordinal)
            });
            syms.push(SymNode {
                id: row.id,
                file,
                end: row.end_line.unwrap_or(row.line).max(row.line),
                has_range: row.end_line.is_some(),
                name: row.name,
                kind: row.kind,
                line: row.line,
                java_callable_ordinal,
                java_site,
                container: None,
                qual: if file_node.java.is_some() {
                    row.qualified_name.unwrap_or_default().replace('.', "::")
                } else {
                    String::new()
                },
                file_private: false,
            });
        }

        let import_memo = files.iter().map(|_| Default::default()).collect();
        let mut builder = Builder {
            compiler_calls: HashMap::new(),
            import_memo,
            files,
            file_index,
            syms,
            by_short: HashMap::new(),
            by_qual: HashMap::new(),
            parents: HashMap::new(),
            java_parents: HashMap::new(),
            superclasses: HashMap::new(),
            model_tables: HashMap::new(),
            table_columns: HashMap::new(),
            schema: None,
            rust,
        };
        builder.assign_containers();
        builder.assign_rust_scopes(rust_uses);
        builder.index_short_names();
        builder.resolve_parents(conn)?;
        builder.link_schema();
        builder.compiler_calls = compiler::load(&builder, conn, root)?;
        Ok(builder)
    }

    /// Sweep each file's symbols outer-first and attach every symbol to the
    /// narrowest class-like range enclosing it, then derive namespace paths.
    fn assign_containers(&mut self) {
        for file_index in 0..self.files.len() {
            let file = &self.files[file_index];
            if file.vendor {
                continue;
            }
            let ruby = file.family == "ruby";
            let namespace = file.namespace.clone();
            let java_sites: HashMap<_, _> = file
                .symbols
                .iter()
                .copied()
                .filter_map(|s| self.syms[s as usize].java_site.map(|site| (site, s)))
                .collect();
            let mut order = file.symbols.clone();
            order.sort_by_key(|&s| {
                let sym = &self.syms[s as usize];
                (sym.line, Reverse(sym.end), sym.id)
            });
            let mut stack: Vec<u32> = Vec::new();
            for s in order {
                let java_qual = file.java.as_ref().and_then(|_| {
                    let qual = &self.syms[s as usize].qual;
                    (!qual.is_empty()).then(|| qual.clone())
                });
                let (line, end) = {
                    let sym = &self.syms[s as usize];
                    (sym.line, sym.end)
                };
                let syntax_container = file
                    .java
                    .as_ref()
                    .and_then(|java| java.member_container(&self.syms[s as usize].name, line));
                while stack
                    .last()
                    .is_some_and(|&top| self.syms[top as usize].end < line)
                {
                    stack.pop();
                }
                let range_container = stack.iter().rev().copied().find(|&c| {
                    self.syms[c as usize].end >= end
                        && syntax_container.is_none_or(|(qual, owner_line)| {
                            self.syms[c as usize].qual == *qual
                                && self.syms[c as usize].line == *owner_line
                        })
                        && java_qual.as_deref().is_none_or(|qual| {
                            qual.rsplit_once("::")
                                .is_some_and(|(parent, _)| parent == self.syms[c as usize].qual)
                        })
                });
                let container = match file
                    .java
                    .as_ref()
                    .and_then(|java| java.site_container(self.syms[s as usize].java_site?))
                {
                    Some(site) => site.and_then(|site| java_sites.get(&site).copied()),
                    None => range_container,
                };
                let qual = {
                    let sym = &self.syms[s as usize];
                    let reopened = is_container_kind(&sym.kind)
                        .then(|| reopened_type(&sym.name))
                        .flatten();
                    let short = reopened
                        .or_else(|| short_name(&sym.name))
                        .unwrap_or(&sym.name);
                    // Singleton methods keep their `self.` marker so `Type.call`
                    // and an instance-level `call` stay distinct definitions.
                    let singleton;
                    let own = if sym.name.starts_with("self.") && !short.is_empty() {
                        singleton = format!("self.{short}");
                        singleton.as_str()
                    } else {
                        short
                    };
                    // Ruby parsers qualify `class A::B` and `A::B = value`
                    // with their enclosing scopes already.
                    let qualified_by_parser = (is_container_kind(&sym.kind) && reopened.is_none())
                        || (sym.kind == "constant" && ruby);
                    if let Some(qual) = java_qual {
                        // Line ranges cannot distinguish adjacent Java types or
                        // members. The parser's syntax owner can.
                        qual
                    } else if qualified_by_parser && sym.name.contains("::") {
                        sym.name.trim_start_matches("::").to_string()
                    } else if let Some(c) = container {
                        format!("{}::{}", self.syms[c as usize].qual, own)
                    } else {
                        join_path(&namespace, &[own])
                    }
                };
                let file_private = container.is_some_and(|c| {
                    let outer = &self.syms[c as usize];
                    outer.file_private
                        || (short_name(&outer.name).is_none()
                            && reopened_type(&outer.name).is_none())
                });
                let sym = &mut self.syms[s as usize];
                sym.container = container;
                sym.qual = qual;
                sym.file_private = file_private;
                if is_container_kind(&sym.kind) && sym.has_range {
                    stack.push(s);
                }
            }
        }
    }

    /// File a Rust file's `use` declarations under the module they sit in —
    /// the file's own, or the inline `mod` block around them — and record
    /// inline modules as modules.
    fn assign_rust_scopes(&mut self, uses: Vec<(u32, FileUses)>) {
        for file in &self.files {
            let Some(krate) = file.rust_crate else {
                continue;
            };
            for &s in &file.symbols {
                let sym = &self.syms[s as usize];
                if sym.kind == "package" {
                    self.rust.modules.insert((krate, sym.qual.clone()));
                }
            }
        }
        for (file, file_uses) in uses {
            let node = &self.files[file as usize];
            let Some(krate) = node.rust_crate else {
                continue;
            };
            let module_at = |line: i64| -> String {
                node.symbols
                    .iter()
                    .map(|&s| &self.syms[s as usize])
                    .filter(|sym| sym.kind == "package" && sym.line < line && sym.end >= line)
                    .min_by_key(|sym| sym.end - sym.line)
                    .map(|sym| sym.qual.clone())
                    .unwrap_or_else(|| node.namespace.clone())
            };
            for binding in file_uses.bindings {
                self.rust
                    .scopes
                    .entry((krate, module_at(binding.line)))
                    .or_default()
                    .bindings
                    .entry(binding.local)
                    .or_insert(binding.path);
            }
            for (line, glob) in file_uses.globs {
                self.rust
                    .scopes
                    .entry((krate, module_at(line)))
                    .or_default()
                    .globs
                    .push(glob);
            }
        }
    }

    /// Schema tables and columns are left out: a column is only reachable
    /// through the model that reads its table (see [`Builder::link_schema`]),
    /// never by name alone.
    fn index_short_names(&mut self) {
        for (index, sym) in self.syms.iter().enumerate() {
            if self.files[sym.file as usize].vendor
                || !is_node_kind(&sym.kind)
                || is_schema_kind(&sym.kind)
            {
                continue;
            }
            if let Some(short) = short_name(&sym.name) {
                self.by_short
                    .entry(short.to_string())
                    .or_default()
                    .push(index as u32);
                self.by_qual
                    .entry(sym.qual.clone())
                    .or_default()
                    .push(index as u32);
            }
        }
    }

    /// Resolve `inheritance` rows and Ruby `include` / `extend` / `prepend`
    /// lines into class -> ancestor links used for inherited lookups.
    fn resolve_parents(&mut self, conn: &Connection) -> Result<()> {
        let id_index: HashMap<i64, u32> = self
            .syms
            .iter()
            .enumerate()
            .map(|(index, sym)| (sym.id, index as u32))
            .collect();
        // (class, parent name, namespace the name is written in, superclass?)
        let mut links: Vec<(u32, String, String, bool)> = Vec::new();
        let mut java_children = HashSet::new();
        for (child_id, parent_name) in db::load_inheritance_rows(conn)? {
            let Some(&child) = id_index.get(&child_id) else {
                continue;
            };
            // `class A::B < C` resolves `C` where the `class` keyword sits,
            // not inside `A::B` itself.
            let child_sym = &self.syms[child as usize];
            let namespace = child_sym
                .container
                .map(|c| self.syms[c as usize].qual.clone())
                .unwrap_or_else(|| self.files[child_sym.file as usize].namespace.clone());
            if let Some(parents) = self.files[child_sym.file as usize]
                .java
                .as_ref()
                .and_then(|java| java.parent_types_at(child_sym.java_site))
            {
                if java_children.insert(child) {
                    links.extend(
                        parents
                            .iter()
                            .map(|path| (child, path.clone(), namespace.clone(), true)),
                    );
                }
            } else {
                links.push((child, parent_name, namespace, true));
            }
        }
        for sym in &self.syms {
            if sym.kind != "annotation" {
                continue;
            }
            let Some(container) = sym.container else {
                continue;
            };
            for keyword in ["include ", "extend ", "prepend "] {
                if let Some(rest) = sym.name.strip_prefix(keyword) {
                    let namespace = self.syms[container as usize].qual.clone();
                    links.push((container, rest.to_string(), namespace, false));
                }
            }
        }
        let mut java_links = Vec::new();
        for (child, parent_name, namespace, superclass) in links {
            let path = parent_name
                .trim()
                .split(|c: char| c == '[' || c == '(' || c == '<' || c.is_whitespace() || c == ',')
                .next()
                .unwrap_or("");
            let is_constant_path = !path.is_empty()
                && path
                    .trim_start_matches("::")
                    .split("::")
                    .all(|segment| segment.chars().next().is_some_and(char::is_uppercase));
            if !is_constant_path
                && !(self.files[self.syms[child as usize].file as usize]
                    .java
                    .is_some()
                    && !path.is_empty())
            {
                continue;
            }
            if self.files[self.syms[child as usize].file as usize]
                .java
                .is_some()
            {
                java_links.push((child, path.to_string(), namespace));
                continue;
            }
            let types = self.resolve_type(child, &namespace, path, Some(child));
            if superclass && self.family_of(child) == "ruby" {
                let resolved = match types.as_slice() {
                    [parent] => Some(self.syms[*parent as usize].qual.clone()),
                    _ => None,
                };
                self.superclasses
                    .entry(self.syms[child as usize].qual.clone())
                    .or_insert((path.to_string(), resolved));
            }
            if let [parent] = types.as_slice() {
                let child_qual = self.syms[child as usize].qual.clone();
                if self.syms[*parent as usize].qual != child_qual {
                    let entry = self.parents.entry(child_qual).or_default();
                    if !entry.contains(parent) {
                        entry.push(*parent);
                    }
                }
            }
        }
        self.resolve_java_parents(&java_links)
    }

    /// Resolve parent aliases against complete rounds of the inheritance graph.
    /// Recompute successful bindings too: newly inherited members can shadow a
    /// same-package fallback or make a previously unique name ambiguous.
    fn resolve_java_parents(&mut self, links: &[(u32, String, String)]) -> Result<()> {
        let children: HashSet<_> = links.iter().map(|(child, _, _)| *child).collect();
        // Each dependency level needs at most one round plus a stability check.
        // Keep only two edge maps, without recursive expansion or depth caps.
        for _ in 0..=links.len() {
            let mut next: HashMap<u32, Vec<u32>> = HashMap::new();
            for (child, path, namespace) in links {
                let types = self.resolve_type(*child, namespace, path, Some(*child));
                if let [parent] = types.as_slice() {
                    if parent != child {
                        next.entry(*child).or_default().push(*parent);
                    }
                }
            }
            for parents in next.values_mut() {
                parents.sort_unstable();
                parents.dedup();
            }
            if children
                .iter()
                .all(|child| self.java_parents.get(child) == next.get(child))
            {
                return Ok(());
            }
            for child in &children {
                self.java_parents.remove(child);
            }
            self.java_parents.extend(next);
        }
        anyhow::bail!("Java inherited parent aliases did not converge within the dependency budget")
    }

    fn parents_of(&self, class: u32) -> Option<&Vec<u32>> {
        if self.files[self.syms[class as usize].file as usize]
            .java
            .is_some()
        {
            self.java_parents.get(&class)
        } else {
            self.parents.get(&self.syms[class as usize].qual)
        }
    }

    /// Match Rails models to the tables of `db/schema.rb` (see
    /// [`super::schema`]) and index each table's columns by name.
    fn link_schema(&mut self) {
        let mut tables: HashMap<String, Vec<u32>> = HashMap::new();
        let mut table_at: HashMap<(u32, &str), u32> = HashMap::new();
        let mut classes: HashMap<String, ModelClass> = HashMap::new();
        for (index, sym) in self.syms.iter().enumerate() {
            let file = &self.files[sym.file as usize];
            if file.vendor || file.family != "ruby" {
                continue;
            }
            let index = index as u32;
            match sym.kind.as_str() {
                "table" => {
                    tables.entry(sym.name.clone()).or_default().push(index);
                    table_at.insert((sym.file, sym.name.as_str()), index);
                }
                "class" if !sym.file_private => {
                    let test = is_test_path(&file.path);
                    let class = classes.entry(sym.qual.clone()).or_insert(ModelClass {
                        test_only: true,
                        ..ModelClass::default()
                    });
                    class.test_only &= test;
                }
                _ => {}
            }
        }
        if tables.is_empty() {
            return;
        }
        for (qual, (written, resolved)) in &self.superclasses {
            if let Some(class) = classes.get_mut(qual) {
                class.superclass_written = Some(written.clone());
                class.superclass = resolved.clone();
            }
        }
        let mut column_entries: Vec<(u32, String, u32)> = Vec::new();
        let mut prefixes: HashMap<String, String> = HashMap::new();
        for (index, sym) in self.syms.iter().enumerate() {
            match sym.kind.as_str() {
                "annotation" => {
                    if let Some(module) = sym.name.strip_prefix("isolate_namespace ") {
                        let module = module.trim().trim_start_matches("::");
                        let engine: Vec<String> = module.split("::").map(underscore).collect();
                        prefixes
                            .entry(module.to_string())
                            .or_insert(format!("{}_", engine.join("_")));
                        continue;
                    }
                    if let Some(prefix) = sym
                        .name
                        .strip_prefix("table_name_prefix \"")
                        .and_then(|rest| rest.strip_suffix('"'))
                    {
                        if let Some(container) = sym.container {
                            prefixes.insert(
                                self.syms[container as usize].qual.clone(),
                                prefix.to_string(),
                            );
                        }
                        continue;
                    }
                    let Some(class) = sym
                        .container
                        .and_then(|c| classes.get_mut(&self.syms[c as usize].qual))
                    else {
                        continue;
                    };
                    if sym.name == "abstract_class" {
                        class.abstract_class = true;
                    } else if let Some(table) = sym
                        .name
                        .strip_prefix("table_name \"")
                        .and_then(|rest| rest.strip_suffix('"'))
                    {
                        class.explicit_table = Some(table.to_string());
                    }
                }
                "column" => {
                    let Some((table, column)) = sym.name.split_once('.') else {
                        continue;
                    };
                    let Some(&table) = table_at.get(&(sym.file, table)) else {
                        continue;
                    };
                    column_entries.push((table, column.to_string(), index as u32));
                }
                _ => {}
            }
        }
        let columns = column_entries.len() as u64;
        for (table, column, index) in column_entries {
            self.table_columns
                .entry(table)
                .or_default()
                .insert(column, index);
        }
        let names: std::collections::HashSet<String> = tables.keys().cloned().collect();
        let (links, summary) = link_models(&classes, &names, &prefixes, columns);
        for (qual, table) in links {
            if let Some(defs) = tables.get(&table) {
                self.model_tables.insert(qual, defs.clone());
            }
        }
        self.schema = Some(summary);
    }

    fn family_of(&self, sym: u32) -> &'static str {
        self.files[self.syms[sym as usize].file as usize].family
    }

    fn stem_of(&self, sym: u32) -> &str {
        &self.files[self.syms[sym as usize].file as usize].stem
    }

    /// Definitions named `name` in the same language family as `file`.
    /// Definitions nested in test DSL blocks (`let(:x)` inside
    /// `describe "..."`) are private to their file and never cross it.
    fn candidates(&self, name: &str, family: &str, file: u32) -> Vec<u32> {
        self.by_short
            .get(name)
            .map(|all| {
                all.iter()
                    .copied()
                    .filter(|&c| {
                        let sym = &self.syms[c as usize];
                        self.family_of(c) == family
                            && (sym.file == file || !sym.file_private)
                            && self.visible_from(file, c)
                    })
                    .collect()
            })
            .unwrap_or_default()
    }

    /// Production code never depends on a definition under a test tree: a
    /// spec support file that reopens `ApplicationWorker` to stub
    /// `perform_async` is not what `Worker.perform_async` calls.
    fn visible_from(&self, file: u32, candidate: u32) -> bool {
        self.files[file as usize].test
            || !self.files[self.syms[candidate as usize].file as usize].test
    }

    /// Namespace a reference inside `scope` is looked up from: the class or
    /// module around it, else the file's own module (Rust), else the top.
    fn namespace_of(&self, scope: u32) -> &str {
        let sym = &self.syms[scope as usize];
        if is_container_kind(&sym.kind) {
            return &sym.qual;
        }
        match sym.container {
            Some(container) => &self.syms[container as usize].qual,
            None => &self.files[sym.file as usize].namespace,
        }
    }

    /// Nearest class-like symbol at or around `scope`.
    fn class_scope(&self, scope: u32) -> Option<u32> {
        let sym = &self.syms[scope as usize];
        if is_container_kind(&sym.kind) {
            Some(scope)
        } else {
            sym.container
        }
    }

    /// Ruby-style constant lookup: try `rel` under every enclosing namespace
    /// from the innermost outwards, then at the top level.
    fn lexical_match(
        &self,
        from: u32,
        namespace: &str,
        absolute: bool,
        rel: &str,
        accept: impl Fn(u32) -> bool,
    ) -> Vec<u32> {
        let exact = |prefix: &str| -> Vec<u32> {
            let key = if prefix.is_empty() {
                rel.to_string()
            } else {
                format!("{prefix}::{rel}")
            };
            self.by_qual
                .get(&key)
                .map(|found| {
                    found
                        .iter()
                        .copied()
                        .filter(|&c| self.visible_from(from, c) && accept(c))
                        .collect()
                })
                .unwrap_or_default()
        };
        if absolute {
            return exact("");
        }
        let mut prefix = namespace;
        loop {
            let found = exact(prefix);
            if !found.is_empty() || prefix.is_empty() {
                return found;
            }
            prefix = prefix.rsplit_once("::").map(|(head, _)| head).unwrap_or("");
        }
    }

    fn suffix_match(&self, rel: &str, cands: &[u32]) -> Vec<u32> {
        cands
            .iter()
            .copied()
            .filter(|&c| is_path_suffix(&self.syms[c as usize].qual, rel))
            .collect()
    }

    /// Candidates whose file an import of `file` points at.
    fn imported(&self, file: u32, cands: &[u32]) -> Vec<u32> {
        let imports = &self.files[file as usize].imports;
        if imports.is_empty() {
            return Vec::new();
        }
        let mut memo = self.import_memo[file as usize]
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        cands
            .iter()
            .copied()
            .filter(|&c| {
                let target_file = self.syms[c as usize].file;
                *memo.entry(target_file).or_insert_with(|| {
                    let stem = &self.files[target_file as usize].stem;
                    imports.iter().any(|target| target.matches(stem))
                })
            })
            .collect()
    }

    /// Definitions of `exported` in the module one import points at, with the
    /// file the specifier names exactly (or its `index`) preferred over files
    /// merely below an imported directory.
    fn in_import_target(
        &self,
        file: u32,
        target: usize,
        exported: &str,
        container_only: bool,
    ) -> Vec<u32> {
        let node = &self.files[file as usize];
        let target = &node.imports[target];
        let found: Vec<u32> = self
            .candidates(exported, node.family, file)
            .into_iter()
            .filter(|&c| {
                (!container_only || is_container_kind(&self.syms[c as usize].kind))
                    && target.matches(self.stem_of(c))
            })
            .collect();
        if found.len() > 1 {
            let exact: Vec<u32> = found
                .iter()
                .copied()
                .filter(|&c| target.is_exact(self.stem_of(c)))
                .collect();
            if !exact.is_empty() {
                let top: Vec<u32> = exact
                    .iter()
                    .copied()
                    .filter(|&c| self.syms[c as usize].container.is_none())
                    .collect();
                return if top.is_empty() { exact } else { top };
            }
        }
        found
    }

    /// Resolve a constant path used from `scope` to class-like definitions.
    fn resolve_type(
        &self,
        scope: u32,
        namespace: &str,
        path: &str,
        exclude: Option<u32>,
    ) -> Vec<u32> {
        if self.files[self.syms[scope as usize].file as usize]
            .java
            .is_some()
        {
            return self.resolve_java_type(scope, namespace, &path.replace('.', "::"), exclude);
        }
        let absolute = path.starts_with("::");
        let rel = path.trim_start_matches("::");
        let name = rel.rsplit("::").next().unwrap_or(rel);
        let file = self.syms[scope as usize].file;
        let node = &self.files[file as usize];
        let cands: Vec<u32> = self
            .candidates(name, node.family, file)
            .into_iter()
            .filter(|&c| is_container_kind(&self.syms[c as usize].kind) && Some(c) != exclude)
            .collect();
        if let Some(module) = &node.module {
            let local: Vec<u32> = cands
                .iter()
                .copied()
                .filter(|&c| self.syms[c as usize].file == file)
                .collect();
            if !local.is_empty() {
                return local;
            }
            return match module.bindings.get(name) {
                Some((exported, target)) => self.in_import_target(file, *target, exported, true),
                None => Vec::new(),
            };
        }
        if cands.is_empty() {
            return cands;
        }
        let family = node.family;
        let ruby = family == "ruby";
        let found = self.lexical_match(file, namespace, absolute, rel, |c| {
            let kind = self.syms[c as usize].kind.as_str();
            (is_container_kind(kind) || (ruby && kind == "constant"))
                && self.family_of(c) == family
                && Some(c) != exclude
        });
        if !found.is_empty() || absolute {
            // Ruby constant lookup stops at the nearest scope defining the
            // name: `Billing::Import = injector` hides a top-level `module
            // Import` from code inside `Billing`, and is itself no class.
            let types: Vec<u32> = found
                .into_iter()
                .filter(|&c| is_container_kind(&self.syms[c as usize].kind))
                .collect();
            return self.collapse_reopened(types);
        }
        let found = self.suffix_match(rel, &cands);
        if !found.is_empty() {
            return self.collapse_reopened(found);
        }
        let local: Vec<u32> = cands
            .iter()
            .copied()
            .filter(|&c| self.syms[c as usize].file == file)
            .collect();
        if !local.is_empty() {
            return local;
        }
        let imported = self.imported(file, &cands);
        if !imported.is_empty() {
            return imported;
        }
        if cands.len() == 1 {
            return cands;
        }
        Vec::new()
    }

    /// Ruby reopens classes and modules: every `module Billing` wrapper in
    /// every file is the same constant. Keep one canonical definition per
    /// namespace path — the file Zeitwerk would autoload it from, outside
    /// test trees, a class over a module, the widest range.
    fn collapse_reopened(&self, found: Vec<u32>) -> Vec<u32> {
        if found.len() < 2 || self.family_of(found[0]) != "ruby" {
            return found;
        }
        let mut best: HashMap<&str, u32> = HashMap::new();
        let mut order: Vec<&str> = Vec::new();
        for &candidate in &found {
            let qual = self.syms[candidate as usize].qual.as_str();
            match best.get(qual) {
                None => {
                    best.insert(qual, candidate);
                    order.push(qual);
                }
                Some(&current) => {
                    if self.canonical_key(candidate) > self.canonical_key(current) {
                        best.insert(qual, candidate);
                    }
                }
            }
        }
        order.into_iter().map(|qual| best[qual]).collect()
    }

    fn canonical_key(
        &self,
        candidate: u32,
    ) -> (bool, bool, bool, i64, Reverse<usize>, Reverse<i64>) {
        let sym = &self.syms[candidate as usize];
        let file = &self.files[sym.file as usize];
        let autoload = autoload_path(&sym.qual);
        let autoloaded = file.stem == autoload
            || (file.stem.ends_with(autoload.as_str())
                && file.stem.as_bytes()[file.stem.len() - autoload.len() - 1] == b'/');
        (
            autoloaded,
            !is_test_path(&file.path),
            sym.kind == "class",
            sym.end - sym.line,
            Reverse(file.path.len()),
            Reverse(sym.id),
        )
    }

    /// Pick among several matches of one level: the one sharing the longest
    /// namespace prefix with the source wins; a tie stays ambiguous.
    fn pick(&self, source: u32, found: Vec<u32>, level: Confidence) -> Option<Resolution> {
        let found = self.collapse_reopened(found);
        match found.len() {
            0 => None,
            1 => Some(Resolution::new(level, found)),
            _ => {
                let namespace = self.namespace_of(source);
                let score = |c: u32| common_namespace_depth(namespace, &self.syms[c as usize].qual);
                let best = found.iter().map(|&c| score(c)).max().unwrap_or(0);
                let winners: Vec<u32> = found
                    .iter()
                    .copied()
                    .filter(|&c| score(c) == best)
                    .collect();
                if best > 0 && winners.len() == 1 {
                    Some(Resolution::new(level, winners))
                } else {
                    Some(Resolution::new(Confidence::Ambiguous, found))
                }
            }
        }
    }

    fn resolve_local(&self, file: u32, source: u32, cands: &[u32]) -> Option<Resolution> {
        let same: Vec<u32> = cands
            .iter()
            .copied()
            .filter(|&c| self.syms[c as usize].file == file)
            .collect();
        match same.len() {
            0 => None,
            1 => Some(Resolution::new(Confidence::Local, same)),
            _ => {
                let mut scope = Some(source);
                while let Some(current) = scope {
                    let hits: Vec<u32> = same
                        .iter()
                        .copied()
                        .filter(|&c| self.syms[c as usize].container == Some(current))
                        .collect();
                    if hits.len() == 1 {
                        return Some(Resolution::new(Confidence::Local, hits));
                    }
                    if hits.len() > 1 {
                        let singleton = self.in_singleton_context(source);
                        let flavoured: Vec<u32> = hits
                            .iter()
                            .copied()
                            .filter(|&c| {
                                self.syms[c as usize].name.starts_with("self.") == singleton
                            })
                            .collect();
                        if flavoured.len() == 1 {
                            return Some(Resolution::new(Confidence::Local, flavoured));
                        }
                        break;
                    }
                    scope = self.syms[current as usize].container;
                }
                let top: Vec<u32> = same
                    .iter()
                    .copied()
                    .filter(|&c| self.syms[c as usize].container.is_none())
                    .collect();
                if top.len() == 1 {
                    return Some(Resolution::new(Confidence::Local, top));
                }
                Some(Resolution::new(Confidence::Ambiguous, same))
            }
        }
    }

    /// Definitions inherited by `class`: the class itself (reopened in other
    /// files) and then its ancestors, nearest first. `singleton` says which
    /// flavour of method the call site reaches first (`Type.name` and calls
    /// inside `def self.x` reach singleton methods); the other flavour is
    /// only tried when the whole chain has none of the preferred one.
    fn resolve_in_hierarchy(
        &self,
        class: u32,
        source: u32,
        name: &str,
        singleton: bool,
    ) -> Option<Resolution> {
        let preferred = if singleton {
            format!("self.{name}")
        } else {
            name.to_string()
        };
        let fallback = if singleton {
            name.to_string()
        } else {
            format!("self.{name}")
        };
        self.walk_hierarchy(class, source, &preferred)
            .or_else(|| self.walk_hierarchy(class, source, &fallback))
    }

    fn walk_hierarchy(&self, class: u32, source: u32, member: &str) -> Option<Resolution> {
        self.walk_hierarchy_matching(class, source, member, false, |_| true)
    }

    fn walk_hierarchy_matching(
        &self,
        class: u32,
        source: u32,
        member: &str,
        include_source: bool,
        accepts: impl Fn(u32) -> bool,
    ) -> Option<Resolution> {
        let family = self.family_of(source);
        let file = self.syms[source as usize].file;
        let mut queue = VecDeque::from([(class, 0usize)]);
        let mut seen: HashSet<u32> = HashSet::from([class]);
        while let Some((current, depth)) = queue.pop_front() {
            let key = format!("{}::{}", self.syms[current as usize].qual, member);
            let java_class = self.files[self.syms[current as usize].file as usize]
                .java
                .is_some();
            let hits: Vec<u32> = self
                .by_qual
                .get(&key)
                .map(|found| {
                    found
                        .iter()
                        .copied()
                        .filter(|&c| {
                            self.family_of(c) == family
                                && (include_source || c != source)
                                && self.visible_from(file, c)
                                && (!java_class || self.syms[c as usize].container == Some(current))
                                && accepts(c)
                        })
                        .collect()
                })
                .unwrap_or_default();
            if !hits.is_empty() {
                return self.pick(source, hits, Confidence::Scoped);
            }
            if depth >= MAX_ANCESTOR_DEPTH {
                continue;
            }
            if let Some(parents) = self.parents_of(current) {
                for &parent in parents {
                    if seen.insert(parent) {
                        queue.push_back((parent, depth + 1));
                    }
                }
            }
        }
        None
    }

    /// Whether code inside `source` runs at class level (`def self.x`, or a
    /// class body line), where a bare call reaches singleton methods.
    fn in_singleton_context(&self, source: u32) -> bool {
        let sym = &self.syms[source as usize];
        sym.name.starts_with("self.") || is_container_kind(&sym.kind)
    }

    /// Methods of the enclosing class and its ancestors first; a Rails
    /// model's columns only when no code in the chain defines the name.
    fn resolve_in_class_scope(&self, source: u32, name: &str) -> Option<Resolution> {
        let singleton = self.in_singleton_context(source);
        let class = self.class_scope(source)?;
        self.resolve_in_hierarchy(class, source, name, singleton)
            .or_else(|| self.resolve_column(class, source, name))
    }

    /// A column of the table the model `class` reads, for a reader or an
    /// attribute method (`status`, `status?`, `saved_change_to_status?`)
    /// called on an instance. Code in `def self.x` runs on the class, where
    /// column readers do not exist.
    fn resolve_column(&self, class: u32, source: u32, name: &str) -> Option<Resolution> {
        if self.syms[source as usize].name.starts_with("self.") {
            return None;
        }
        let tables = self.model_tables.get(&self.syms[class as usize].qual)?;
        for column in column_candidates(name) {
            let hits: Vec<u32> = tables
                .iter()
                .filter_map(|table| self.table_columns.get(table)?.get(column).copied())
                .collect();
            match hits.len() {
                0 => continue,
                1 => return Some(Resolution::new(Confidence::Scoped, hits)),
                _ => return Some(Resolution::new(Confidence::Ambiguous, hits)),
            }
        }
        None
    }

    /// Last resort by name alone. `weak` references (a receiver of unknown
    /// type, a string literal, a Ruby constant no lexical scope defines) can
    /// never be `unique`: the one in-repo definition may well not be what
    /// they denote.
    fn resolve_by_name(
        &self,
        file: u32,
        source: u32,
        cands: &[u32],
        weak: bool,
    ) -> Result<Resolution, DropReason> {
        if cands.is_empty() {
            return Err(DropReason::External);
        }
        let imported = self.imported(file, cands);
        if let Some(found) = self.pick(source, imported, Confidence::Import) {
            return Ok(found);
        }
        if cands.len() == 1 && !weak {
            return Ok(Resolution::new(Confidence::Unique, cands.to_vec()));
        }
        if cands.len() <= AMBIGUITY_CAP {
            return Ok(Resolution::new(Confidence::Ambiguous, cands.to_vec()));
        }
        Err(DropReason::TooAmbiguous)
    }

    fn resolve_on_type(
        &self,
        source: u32,
        name: &str,
        type_path: &str,
        cands: &[u32],
    ) -> Result<Resolution, DropReason> {
        let types = self.resolve_type(source, self.namespace_of(source), type_path, None);
        if let [class] = types.as_slice() {
            return self
                .resolve_in_hierarchy(*class, source, name, true)
                .ok_or(DropReason::ReceiverUnresolved);
        }
        if self.files[self.syms[source as usize].file as usize]
            .module
            .is_some()
        {
            return Err(DropReason::ReceiverUnresolved);
        }
        let rel = type_path.trim_start_matches("::");
        let hits: Vec<u32> = cands
            .iter()
            .copied()
            .filter(|&c| {
                self.syms[c as usize]
                    .container
                    .is_some_and(|k| is_path_suffix(&self.syms[k as usize].qual, rel))
            })
            .collect();
        self.pick(source, hits, Confidence::Scoped)
            .ok_or(DropReason::ReceiverUnresolved)
    }

    fn java_primitive(path: &str) -> bool {
        matches!(
            path,
            "byte" | "short" | "char" | "int" | "long" | "float" | "double" | "boolean"
        )
    }

    fn java_primitive_widens(from: &str, to: &str) -> bool {
        from == to
            || matches!(
                (from, to),
                ("byte", "short" | "int" | "long" | "float" | "double")
                    | ("short" | "char", "int" | "long" | "float" | "double")
                    | ("int", "long" | "float" | "double")
                    | ("long", "float" | "double")
                    | ("float", "double")
            )
    }

    /// Recognize library types only after excluding project/import shadows.
    fn java_lang_type(&self, context: u32, path: &str) -> Option<String> {
        self.java_lang_type_at(context, path, None)
    }

    fn java_lang_type_at(
        &self,
        context: u32,
        path: &str,
        position: Option<usize>,
    ) -> Option<String> {
        const TYPES: &[&str] = &[
            "Object",
            "String",
            "Number",
            "Boolean",
            "Byte",
            "Short",
            "Character",
            "Integer",
            "Long",
            "Float",
            "Double",
            "Void",
            "Cloneable",
            "Iterable",
            "Class",
            "Comparable",
        ];
        if !self
            .java_invocation_classes(context, path, position)
            .is_empty()
        {
            return None;
        }
        if path == "java::io::Serializable" {
            return Some(path.to_owned());
        }
        if path == "Serializable" {
            let java = self.files[self.syms[context as usize].file as usize]
                .java
                .as_ref()?;
            return java
                .imports
                .iter()
                .any(|import| import == "java::io::Serializable")
                .then(|| "java::io::Serializable".to_owned());
        }
        let short = path.strip_prefix("java::lang::").unwrap_or(path);
        if !TYPES.contains(&short) {
            return None;
        }
        if path.starts_with("java::lang::") {
            return Some(path.to_owned());
        }
        let java = self.files[self.syms[context as usize].file as usize]
            .java
            .as_ref()?;
        // None of TYPES is declared in java.io or java.util. An indexed
        // declaration with the same name was already checked above.
        if java.imports.iter().any(|import| {
            (import.ends_with(&format!("::{short}")) && import != &format!("java::lang::{short}"))
            || (import.ends_with("::*")
                && !matches!(import.as_str(), "java::lang::*" | "java::io::*" | "java::util::*"))
        }) || java
            .static_imports
            .iter()
            .any(|import| import.ends_with(&format!("::{short}")) || import.ends_with("::*"))
        {
            return None;
        }
        Some(format!("java::lang::{short}"))
    }

    fn java_boxed_type(primitive: &str) -> Option<&'static str> {
        Some(match primitive {
            "boolean" => "java::lang::Boolean",
            "byte" => "java::lang::Byte",
            "short" => "java::lang::Short",
            "char" => "java::lang::Character",
            "int" => "java::lang::Integer",
            "long" => "java::lang::Long",
            "float" => "java::lang::Float",
            "double" => "java::lang::Double",
            _ => return None,
        })
    }

    fn java_lang_self_comparable(ty: &str) -> bool {
        matches!(ty,
            "java::lang::String" | "java::lang::Boolean" | "java::lang::Byte"
            | "java::lang::Short" | "java::lang::Character" | "java::lang::Integer"
            | "java::lang::Long" | "java::lang::Float" | "java::lang::Double")
    }

    /// Three-valued conversion evidence: absent library ancestry remains unknown.
    fn java_invocation_conversion(
        &self,
        input_owner: u32,
        input: &str,
        parameter_owner: u32,
        parameter: &str,
        loose: bool,
        depth: usize,
    ) -> Option<bool> {
        self.java_invocation_conversion_at(
            (input_owner, input, None),
            (parameter_owner, parameter, None),
            loose,
            depth,
        )
    }

    /// Bind formal types at the declaration, outside any body-local shadows.
    fn java_invocation_conversion_at(
        &self,
        input: (u32, &str, Option<usize>),
        parameter: (u32, &str, Option<usize>),
        loose: bool,
        depth: usize,
    ) -> Option<bool> {
        let (input_owner, input, input_position) = input;
        let (parameter_owner, parameter, parameter_position) = parameter;
        if depth >= 32 {
            return None;
        }
        let parameter_identity =
            self.java_invocation_identity_at(parameter_owner, parameter, 0, parameter_position);
        if input != "null"
            && input != "?"
            && self
                .java_invocation_identity_at(input_owner, input, 0, input_position)
                .as_deref()
                .zip(parameter_identity.as_deref())
                .is_some_and(|(input, parameter)| input == parameter)
        {
            return Some(true);
        }
        if input == "null" {
            return Some(!Self::java_primitive(parameter));
        }
        let input_array = input.strip_suffix("[]");
        let parameter_array = parameter.strip_suffix("[]");
        if let (Some(input), Some(parameter)) = (input_array, parameter_array) {
            if Self::java_primitive(input) || Self::java_primitive(parameter) {
                return Some(input == parameter);
            }
            return self.java_invocation_conversion_at(
                (input_owner, input, input_position),
                (parameter_owner, parameter, parameter_position),
                false,
                depth + 1,
            );
        }
        if input_array.is_some() {
            if !self
                .java_invocation_classes(parameter_owner, parameter, parameter_position)
                .is_empty()
            {
                return Some(false);
            }
            return self
                .java_lang_type_at(parameter_owner, parameter, parameter_position)
                .map(|parameter| {
                    matches!(
                        parameter.as_str(),
                        "java::lang::Object" | "java::lang::Cloneable" | "java::io::Serializable"
                    )
                });
        }
        if parameter_array.is_some() {
            return Some(false);
        }
        let input_raw = input.split('<').next().unwrap_or(input);
        let parameter_raw = parameter.split('<').next().unwrap_or(parameter);
        // Iterator declares no superinterfaces. Its exact nominal type
        // cannot widen to another declaration except Object.
        if input_raw.rsplit("::").next() == Some("Iterator")
            && Self::java_signature_variable(parameter_raw).is_none()
            && self
                .java_invocation_identity_at(input_owner, input_raw, 0, input_position)
                .as_deref()
                == Some("java::util::Iterator")
            && self
                .java_invocation_identity_at(parameter_owner, parameter_raw, 0, parameter_position)
                .is_some_and(|identity| {
                    !matches!(identity.as_str(), "java::util::Iterator" | "java::lang::Object")
                })
        {
            return Some(false);
        }
        if input.contains('<') || parameter.contains('<') {
            if input.contains('<')
                && (Self::java_primitive(parameter)
                    || self.java_lang_type_at(parameter_owner, parameter, parameter_position)
                        .as_deref().is_some_and(Self::java_lang_self_comparable))
            {
                return Some(false);
            }
            let split = |ty: &str| ty.split('<').next().unwrap_or(ty).to_owned();
            let input_raw = split(input);
            let parameter_raw = split(parameter);
            if self
                .java_lang_type_at(parameter_owner, parameter, parameter_position)
                .as_deref()
                == Some("java::lang::Object")
            {
                return Some(true);
            }
            let input_container = self.java_known_container(input_owner, &input_raw);
            let parameter_container = self.java_known_container(parameter_owner, &parameter_raw);
            if matches!(
                parameter_container.as_deref(),
                Some("List" | "Set" | "Collection" | "Iterable" | "Iterator" | "Spliterator" | "Map")
            )
                && self.java_lang_type_at(input_owner, &input_raw, input_position)
                    .as_deref().is_some_and(Self::java_lang_self_comparable)
            {
                return Some(false);
            }
            let widens_container = matches!(
                (input_container.as_deref(), parameter_container.as_deref()),
                (Some("List" | "Set"), Some("Collection" | "Iterable"))
                    | (Some("Collection"), Some("Iterable"))
            );
            if !widens_container
                && input_container.is_some()
                && self
                    .java_lang_type_at(parameter_owner, &parameter_raw, parameter_position)
                    .is_some_and(|parameter_jdk| {
                        self.java_lang_type_at(input_owner, &input_raw, input_position)
                            .as_deref() != Some(parameter_jdk.as_str())
                    })
            {
                return Some(false);
            }
            // A parameterized subclass needs type-argument substitution before
            // comparing the formal's invariant arguments.
            let inputs = self.java_invocation_classes(input_owner, &input_raw, input_position);
            let parameters =
                self.java_invocation_classes(parameter_owner, &parameter_raw, parameter_position);
            // Iterable has no superinterfaces. A fully known input hierarchy
            // ending at Iterable or Object cannot also widen to Iterator or Stream.
            if let [input_class] = inputs.as_slice() {
                if parameters.is_empty()
                    && self.java_invocation_identity_at(
                        parameter_owner, &parameter_raw, 0, parameter_position,
                    ).is_some_and(|path| matches!(path.as_str(),
                        "java::util::Iterator" | "java::util::stream::Stream"))
                    && self.java_hierarchy_is_known_with_root(*input_class, Some("java::lang::Iterable"))
                {
                    return Some(false);
                }
            }
            if inputs.len() == 1 && parameters.is_empty() {
                if let Some(ancestor) = self.java_invocation_identity_at(
                    parameter_owner, &parameter_raw, 0, parameter_position,
                ).filter(|path| matches!(path.as_str(),
                    "java::util::List" | "java::util::Set" | "java::util::Collection" | "java::lang::Iterable"))
                {
                    if let Some((owner, projection)) = Self::java_receiver_from_signature(input, 0)
                        .and_then(|receiver| self.java_ancestor_receiver(input_owner, &receiver,
                            JavaAncestor::External(&ancestor), 0, &mut HashSet::new()))
                    {
                        let (owner, projected) = self.java_receiver_invocation_type(owner, &projection)?;
                        return self.java_invocation_conversion_at(
                            (owner, &projected, None), (parameter_owner, parameter, parameter_position),
                            loose, depth + 1,
                        );
                    }
                    if self.java_hierarchy_is_known(inputs[0]) {
                        return Some(false);
                    }
                }
            }
            if parameters.len() == 1
                && self
                    .java_lang_type_at(input_owner, &input_raw, input_position)
                    .as_deref()
                    == Some("java::lang::Object")
            {
                return Some(false);
            }
            let ([input_class], [parameter_class]) = (inputs.as_slice(), parameters.as_slice())
            else {
                // A parentless project class cannot implement a library container.
                if let [input_class] = inputs.as_slice() {
                    let symbol = &self.syms[*input_class as usize];
                    if symbol.kind == "class"
                        && self.files[symbol.file as usize]
                            .java
                            .as_ref()
                            .and_then(|java| java.parent_types_at(symbol.java_site))
                            .is_some_and(|parents| parents.is_empty())
                        && self
                            .java_known_container(parameter_owner, &parameter_raw)
                            .is_some()
                    {
                        return Some(false);
                    }
                }
                if inputs.is_empty()
                    && parameters.len() == 1
                    && self.java_known_container(input_owner, &input_raw).is_some()
                {
                    return Some(false);
                }
                if widens_container || self
                    .java_invocation_identity_at(input_owner, &input_raw, 0, input_position)
                    .zip(self.java_invocation_identity_at(
                        parameter_owner,
                        &parameter_raw,
                        0,
                        parameter_position,
                    ))
                    .is_some_and(|(input, parameter)| input == parameter)
                {
                    let Some(parameters) = Self::java_invariant_arguments(parameter) else {
                        return Some(true);
                    };
                    let inputs = Self::java_invariant_arguments(input)?;
                    if inputs.len() != parameters.len() {
                        return None;
                    }
                    let mut certain = true;
                    for (input, parameter) in inputs.into_iter().zip(parameters) {
                        if parameter == "?" {
                            continue;
                        }
                        let identity = self
                            .java_invocation_identity_at(
                                input_owner,
                                input,
                                depth + 1,
                                input_position,
                            )
                            .zip(self.java_invocation_identity_at(
                                parameter_owner,
                                parameter,
                                depth + 1,
                                parameter_position,
                            ));
                        match identity {
                            Some((input, parameter)) if input == parameter => {}
                            _ => certain = false,
                        }
                    }
                    return certain.then_some(true);
                }
                return None;
            };
            if input_class != parameter_class {
                if !parameter.contains('<') {
                    return self.java_invocation_conversion_at(
                        (input_owner, &input_raw, input_position),
                        (parameter_owner, parameter, parameter_position),
                        loose,
                        depth + 1,
                    );
                }
                if self.syms[*parameter_class as usize].kind == "class"
                    && self.java_class_widens(*input_class, *parameter_class) == Some(false)
                {
                    return Some(false);
                }
                let receiver = Self::java_receiver_from_signature(input, 0)?;
                let ancestry = self.java_ancestor_receiver(
                    input_owner,
                    &receiver,
                    JavaAncestor::Indexed(*parameter_class),
                    0,
                    &mut HashSet::new(),
                );
                if let Some((owner, projection)) = ancestry {
                    let (owner, projected) = self.java_receiver_invocation_type(owner, &projection)?;
                    return self.java_invocation_conversion_at(
                        (owner, &projected, None),
                        (parameter_owner, parameter, parameter_position),
                        loose,
                        depth + 1,
                    );
                }
                return (!self.java_subclass_of(*input_class, *parameter_class)
                    && self.java_hierarchy_is_known(*input_class)).then_some(false);
            }
            let Some(parameters) = Self::java_invariant_arguments(parameter) else {
                // Assigning a parameterized value to its raw declaring type.
                return Some(true);
            };
            let inputs = Self::java_invariant_arguments(input)?;
            if inputs.len() != parameters.len() {
                return None;
            }
            let mut certain = true;
            for (input, parameter) in inputs.into_iter().zip(parameters) {
                if parameter == "?" {
                    continue;
                }
                // Invariance requires identity, rather than argument widening.
                match (
                    self.java_invocation_conversion_at(
                        (input_owner, input, input_position),
                        (parameter_owner, parameter, parameter_position),
                        false,
                        depth + 1,
                    ),
                    self.java_invocation_conversion_at(
                        (parameter_owner, parameter, parameter_position),
                        (input_owner, input, input_position),
                        false,
                        depth + 1,
                    ),
                ) {
                    (Some(false), _) | (_, Some(false)) => return Some(false),
                    (Some(true), Some(true)) => {}
                    _ => certain = false,
                }
            }
            return certain.then_some(true);
        }
        let input_primitive = Self::java_primitive(input);
        let parameter_primitive = Self::java_primitive(parameter);
        if input_primitive && parameter_primitive {
            return Some(Self::java_primitive_widens(input, parameter));
        }
        if input_primitive || parameter_primitive {
            if !loose {
                return Some(false);
            }
            if input_primitive {
                return self.java_invocation_conversion_at(
                    (input_owner, Self::java_boxed_type(input)?, input_position),
                    (parameter_owner, parameter, parameter_position),
                    false,
                    depth + 1,
                );
            }
            let input = self.java_lang_type_at(input_owner, input, input_position)?;
            let primitive = [
                "boolean", "byte", "short", "char", "int", "long", "float", "double",
            ]
            .into_iter()
            .find(|ty| Self::java_boxed_type(ty) == Some(input.as_str()));
            return Some(
                primitive
                    .is_some_and(|primitive| Self::java_primitive_widens(primitive, parameter)),
            );
        }
        let input_jdk = self.java_lang_type_at(input_owner, input, input_position);
        let parameter_jdk = self.java_lang_type_at(parameter_owner, parameter, parameter_position);
        if parameter_jdk.as_deref() == Some("java::lang::Object")
            || parameter_identity.as_deref() == Some("java::lang::Object")
        {
            return Some(true);
        }
        if let (Some(input), Some(parameter)) = (&input_jdk, &parameter_jdk) {
            return Some(
                input == parameter
                    || parameter == "java::lang::Comparable"
                        && Self::java_lang_self_comparable(input)
                    || parameter == "java::lang::Number"
                        && matches!(
                            input.as_str(),
                            "java::lang::Byte"
                                | "java::lang::Short"
                                | "java::lang::Integer"
                                | "java::lang::Long"
                                | "java::lang::Float"
                                | "java::lang::Double"
                        )
                    || parameter == "java::io::Serializable"
                        && !matches!(
                            input.as_str(),
                            "java::lang::Object" | "java::lang::Cloneable"
                        ),
            );
        }
        let inputs = self.java_invocation_classes(input_owner, input, input_position);
        let parameters =
            self.java_invocation_classes(parameter_owner, parameter, parameter_position);
        if let [parameter_class] = parameters.as_slice() {
            let symbol = &self.syms[*parameter_class as usize];
            let final_class = self.files[symbol.file as usize]
                .java
                .as_ref()
                .and_then(|java| java.type_declaration_at(&symbol.qual, symbol.line, symbol.java_site))
                .is_some_and(|declaration| declaration.final_class);
            if final_class
                && self.java_invocation_identity_at(input_owner, input, 0, input_position)
                    .zip(parameter_identity.as_deref())
                    .is_some_and(|(input, parameter)| {
                        !input.starts_with('@') && input.contains("::") && input != parameter
                    })
            {
                return Some(false);
            }
        }
        let ([input_class], [parameter_class]) = (inputs.as_slice(), parameters.as_slice()) else {
            if let [input_class] = inputs.as_slice() {
                if parameters.is_empty()
                    && self.java_known_container(parameter_owner, parameter).is_some()
                    && self.java_hierarchy_is_known(*input_class)
                {
                    return Some(false);
                }
            }
            // A project declaration cannot be a subtype of a final JDK scalar.
            // Keep interfaces and extensible library classes unresolved.
            if inputs.len() == 1
                && parameter_jdk.as_deref().is_some_and(|ty| {
                    matches!(
                        ty,
                        "java::lang::String"
                            | "java::lang::Boolean"
                            | "java::lang::Byte"
                            | "java::lang::Short"
                            | "java::lang::Character"
                            | "java::lang::Integer"
                            | "java::lang::Long"
                            | "java::lang::Float"
                            | "java::lang::Double"
                    )
                })
            {
                return Some(false);
            }
            // Final library scalars cannot extend/implement a project declaration.
            if input_jdk
                .as_deref()
                .is_some_and(|ty| !matches!(ty, "java::lang::Object" | "java::lang::Number"))
                && parameters.len() == 1
            {
                return Some(false);
            }
            if inputs.is_empty()
                && parameters.len() == 1
                && !self.syms[parameters[0] as usize].qual.starts_with("java::")
                && self.java_invocation_identity_at(input_owner, input, 0, input_position)
                    .is_some_and(|path| matches!(
                        path.as_str(), "java::util::List" | "java::util::Set" | "java::util::Map"
                    ))
            {
                return Some(false);
            }
            return None;
        };
        if self.syms[*parameter_class as usize].kind == "class" {
            if let Some(widens) = self.java_class_widens(*input_class, *parameter_class) {
                return Some(widens);
            }
        }
        let mut queue = VecDeque::from([*input_class]);
        let mut visited = HashSet::new();
        let mut complete = true;
        while let Some(class) = queue.pop_front() {
            if class == *parameter_class {
                return Some(true);
            }
            if !visited.insert(class) {
                continue;
            }
            if visited.len() > 1024 {
                return None;
            }
            let symbol = &self.syms[class as usize];
            let declared = self.files[symbol.file as usize]
                .java
                .as_ref()?
                .parent_types_at(symbol.java_site)?;
            for parent in declared {
                let parents = self.resolve_java_type(class, self.namespace_of(class), parent, None);
                // Standard collections cannot introduce an ancestor from a
                // project or third-party package when their sources are absent.
                complete &= parents.len() == 1
                    || self.java_lang_type(class, parent).is_some()
                    || parents.is_empty()
                        && !self.syms[*parameter_class as usize].qual.starts_with("java::")
                        && self.java_known_container(class, parent).is_some();
                queue.extend(parents);
            }
        }
        complete.then_some(false)
    }

    /// An unresolved implemented interface cannot introduce a superclass.
    fn java_class_widens(&self, mut class: u32, target: u32) -> Option<bool> {
        for _ in 0..32 {
            if class == target {
                return Some(true);
            }
            let symbol = &self.syms[class as usize];
            let java = self.files[symbol.file as usize].java.as_ref()?;
            let Some((path, position)) = java.class_superclass(symbol.java_site)? else {
                return Some(false);
            };
            let parents = self.java_invocation_classes(class, path, Some(*position));
            let [parent] = parents.as_slice() else {
                return None;
            };
            class = *parent;
        }
        None
    }

    /// Split concrete generic arguments without splitting nested containers.
    fn java_invariant_arguments(ty: &str) -> Option<Vec<&str>> {
        let (_, arguments) = ty.split_once('<')?;
        let arguments = arguments.strip_suffix('>')?;
        let mut depth = 0usize;
        let mut start = 0;
        let mut result = Vec::new();
        for (position, character) in arguments.char_indices() {
            match character {
                '<' => depth += 1,
                '>' => depth = depth.checked_sub(1)?,
                ',' if depth == 0 => {
                    result.push(&arguments[start..position]);
                    start = position + 1;
                }
                _ => {}
            }
        }
        if depth != 0 || arguments.is_empty() {
            return None;
        }
        result.push(&arguments[start..]);
        Some(result)
    }

    /// Resolve nominal signature types at their declaration position.
    fn java_invocation_classes(&self, context: u32, ty: &str, position: Option<usize>) -> Vec<u32> {
        self.resolve_java_type_reference(
            context,
            self.namespace_of(context),
            ty,
            None,
            position.map(TypeReference::Position),
        )
    }

    /// Canonical identity proves equality without inventing library ancestry.
    fn java_invocation_identity(&self, context: u32, ty: &str, depth: usize) -> Option<String> {
        self.java_invocation_identity_at(context, ty, depth, None)
    }

    fn java_invocation_identity_at(
        &self,
        context: u32,
        ty: &str,
        depth: usize,
        position: Option<usize>,
    ) -> Option<String> {
        if depth >= 32 || ty == "?" || ty == "null" {
            return None;
        }
        if let Some((declaration, name)) = Self::java_signature_variable(ty) {
            let symbol = self.syms.get(declaration as usize)?;
            let java = self.files[symbol.file as usize].java.as_ref()?;
            java.parameter_index(&symbol.name, symbol.line, symbol.java_site, name)?;
            return Some(ty.to_owned());
        }
        if let Some(element) = ty.strip_suffix("[]") {
            return Some(format!(
                "{}[]",
                self.java_invocation_identity_at(context, element, depth + 1, position)?
            ));
        }
        if let Some(arguments) = Self::java_invariant_arguments(ty) {
            let raw = ty.split('<').next()?;
            let arguments: Option<Vec<_>> = arguments
                .into_iter()
                .map(|argument| {
                    // A wildcard is part of a parameterized type's identity.
                    // A bare "?" still cannot identify an invocation argument.
                    if argument == "?" {
                        Some("?".to_owned())
                    } else {
                        self.java_invocation_identity_at(context, argument, depth + 1, position)
                    }
                })
                .collect();
            return Some(format!(
                "{}<{}>",
                self.java_invocation_identity_at(context, raw, depth + 1, position)?,
                arguments?.join(",")
            ));
        }
        if Self::java_primitive(ty) {
            return Some(ty.to_owned());
        }
        let classes = self.java_invocation_classes(context, ty, position);
        if let [class] = classes.as_slice() {
            return Some(self.syms[*class as usize].qual.clone());
        }
        if !classes.is_empty() {
            return None;
        }
        if let Some(path) = self.java_lang_type_at(context, ty, position) {
            return Some(path);
        }
        let java = self.files[self.syms[context as usize].file as usize]
            .java
            .as_ref()?;
        let (head, suffix) = ty
            .split_once("::")
            .map_or((ty, ""), |(head, suffix)| (head, suffix));
        let imports: Vec<_> = java
            .imports
            .iter()
            .filter(|path| path.rsplit("::").next() == Some(head))
            .collect();
        if let [path] = imports.as_slice() {
            return Some(if suffix.is_empty() {
                (*path).clone()
            } else {
                format!("{path}::{suffix}")
            });
        }
        if !imports.is_empty() {
            return None;
        }
        if ty.contains("::") && head.chars().next().is_some_and(char::is_lowercase) {
            return Some(ty.to_owned());
        }
        // A wildcard cannot establish identity: an unindexed same-package
        // declaration takes precedence even when there is only one wildcard.
        None
    }

    fn java_receiver_invocation_type(
        &self,
        source: u32,
        receiver: &JavaReceiver,
    ) -> Option<(u32, String)> {
        self.java_receiver_invocation_type_with_arrays(source, receiver, false)
    }

    fn java_receiver_invocation_type_with_arrays(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        include_arrays: bool,
    ) -> Option<(u32, String)> {
        let (owner, value) = self.java_declared_receiver(source, receiver, 0)?;
        // Nominal projections omit arrays. Some invocation arguments
        // have a known array type without relying on overload selection.
        if !include_arrays && matches!(&value, JavaReceiver::Array(_) | JavaReceiver::ArrayOf(_))
            || matches!(&value, JavaReceiver::Type(path) if Self::java_primitive(path)
                || self.java_lang_type(owner, path).as_deref() == Some("java::lang::Object"))
        {
            return None;
        }
        fn spelling(
            resolver: &Builder,
            owner: u32,
            value: &JavaReceiver,
            depth: usize,
        ) -> Option<String> {
            if depth >= 16 {
                return None;
            }
            let (path, arguments) = match value {
                JavaReceiver::Type(path) => return Some(path.clone()),
                JavaReceiver::BoundVariable { declaration, name } => {
                    return Some(format!("@{declaration}:{name}"));
                }
                JavaReceiver::BoundType {
                    class,
                    arguments: None,
                } => return Some(resolver.syms[*class as usize].qual.clone()),
                JavaReceiver::BoundType {
                    class,
                    arguments: Some(arguments),
                } => (resolver.syms[*class as usize].qual.as_str(), arguments),
                JavaReceiver::Parameterized { path, arguments } => (path.as_str(), arguments),
                JavaReceiver::Array(Some(element)) => return Some(format!("{element}[]")),
                JavaReceiver::ArrayOf(element) => {
                    return Some(format!("{}[]", spelling(resolver, owner, element, depth + 1)?));
                }
                _ => return None,
            };
            let arguments: Option<Vec<_>> = arguments
                .iter()
                .map(|value| {
                    let (context, value) = resolver.java_declared_receiver(
                        owner, value.as_ref()?, depth + 1,
                    )?;
                    let ty = spelling(resolver, context, &value, depth + 1)?;
                    resolver
                        .java_invocation_identity(context, &ty, 0)
                        .or_else(|| (context == owner).then_some(ty))
                })
                .collect();
            Some(format!("{path}<{}>", arguments?.join(",")))
        }
        Some((owner, spelling(self, owner, &value, 0)?))
    }

    /// Resolve explicit field metadata in its declaring source namespace.
    fn java_invocation_argument(
        &self,
        source: u32,
        argument: &InvocationArgument,
    ) -> Option<(u32, String)> {
        match argument {
            InvocationArgument::Type(ty) => Some((source, ty.clone())),
            InvocationArgument::Field(field @ JavaReceiver::Field { receiver, name }) => {
                if let Some(projected) = self.java_receiver_invocation_type(source, field) {
                    return Some(projected);
                }
                let targets = self.java_field_targets(source, receiver, name, 0);
                let [target] = targets.as_slice() else {
                    return None;
                };
                let symbol = &self.syms[*target as usize];
                self.files[symbol.file as usize]
                    .java
                    .as_ref()?
                    .member_invocation_type(&symbol.name, symbol.line, symbol.java_site)
                    .map(|ty| (*target, ty.to_owned()))
            }
            InvocationArgument::Field(_) => None,
            InvocationArgument::Value(receiver) => {
                let enum_values = match receiver {
                    JavaReceiver::Invocation {
                        receiver: Some(owner),
                        name,
                        arguments: 0,
                        ..
                    } if name == "values" => {
                        let classes = self.java_receiver_classes(source, owner, 0);
                        matches!(classes.as_slice(), [class] if self.syms[*class as usize].kind == "enum")
                    }
                    _ => false,
                };
                let inferred_value = matches!(
                    receiver,
                    JavaReceiver::Callback { .. }
                        | JavaReceiver::FunctionalInput { .. }
                );
                self.java_receiver_invocation_type_with_arrays(
                    source, receiver, enum_values || inferred_value,
                )
            }
            InvocationArgument::Lambda { .. }
            | InvocationArgument::MethodReference(_)
            | InvocationArgument::Intersection(_) => None,
        }
    }

    fn java_array_invocation_component(
        &self,
        source: u32,
        input: &InvocationArgument,
    ) -> Option<(u32, String)> {
        let (context, ty) = match input {
            InvocationArgument::Value(receiver) | InvocationArgument::Field(receiver) => {
                self.java_receiver_invocation_type_with_arrays(source, receiver, true)
            }
            _ => self.java_invocation_argument(source, input),
        }?;
        Some((context, ty.strip_suffix("[]")?.to_owned()))
    }

    fn java_invocation_formals(
        &self,
        target: u32,
        count: usize,
        phase: u8,
    ) -> Option<Vec<Option<String>>> {
        let symbol = &self.syms[target as usize];
        let (parameters, variadic) = self.files[symbol.file as usize]
            .java
            .as_ref()?
            .invocation_signature_at(&symbol.name, symbol.line, symbol.java_callable_ordinal)?;
        if phase < 2 {
            return (count == parameters.len()).then(|| parameters.to_vec());
        }
        if !variadic || parameters.is_empty() || count < parameters.len() - 1 {
            return None;
        }
        let fixed = parameters.len() - 1;
        // Include the trailing element for specificity even for zero varargs.
        Some(
            (0..count.max(parameters.len()))
                .map(|index| {
                    if index < fixed {
                        parameters[index].clone()
                    } else {
                        parameters[fixed]
                            .as_deref()
                            .and_then(|ty| ty.strip_suffix("[]"))
                            .map(str::to_owned)
                    }
                })
                .collect(),
        )
    }

    // Missing type arguments can leave a provable nominal result type.
    fn java_argument_result_erasure(
        &self,
        source: u32,
        argument: &InvocationArgument,
    ) -> Option<(u32, String)> {
        if let InvocationArgument::Value(receiver) | InvocationArgument::Field(receiver) = argument {
            if let Some((owner, value)) = self.java_declared_receiver(source, receiver, 0) {
                match value {
                    JavaReceiver::Parameterized { path, .. } => return Some((owner, path)),
                    JavaReceiver::BoundType { class, arguments: Some(_) } => {
                        return Some((class, self.syms[class as usize].qual.clone()));
                    }
                    _ => {}
                }
            }
        }
        let InvocationArgument::Value(JavaReceiver::Invocation {
            receiver,
            name,
            line,
            arguments,
            ..
        }) = argument
        else {
            return None;
        };
        // An empty factory needs a target to infer its element type, but its
        // collection erasure is independent of that target.
        if name == "of" && *arguments == 0 {
            if let Some(receiver) = receiver.as_deref() {
                for class in ["java::util::List", "java::util::Set", "java::util::Map"] {
                    if self.java_is_factory(source, receiver, class) {
                        return Some((source, class.to_owned()));
                    }
                }
            }
        }
        let targets =
            self.java_invocation_targets(source, receiver.as_deref(), name, *line, *arguments, 0);
        let [target] = targets.as_slice() else {
            return None;
        };
        let symbol = &self.syms[*target as usize];
        let template = self.files[symbol.file as usize]
            .java
            .as_ref()?
            .method_result_template(&symbol.name, symbol.line, symbol.java_site)?;
        let JavaReceiver::Parameterized { path, .. } = template else {
            return None;
        };
        self.java_has_method_variable(*target, template)
            .then(|| (*target, path.clone()))
    }

    fn java_scalar_witnesses(&self, target: u32, variable: &str) -> Vec<usize> {
        let symbol = &self.syms[target as usize];
        let Some(java) = self.files[symbol.file as usize].java.as_ref() else {
            return Vec::new();
        };
        let Some((formals, false)) =
            java.invocation_signature_at(&symbol.name, symbol.line, symbol.java_callable_ordinal)
        else {
            return Vec::new();
        };
        (0..formals.len()).filter(|&index| {
            matches!(java.reference_parameter(&symbol.name, symbol.line, symbol.java_site, index),
                     Some(JavaReceiver::Parameter(parameter)) if parameter == variable)
        }).collect()
    }

    fn java_known_container(&self, owner: u32, path: &str) -> Option<String> {
        self.java_collection_kind(
            owner,
            &JavaReceiver::Parameterized {
                path: path.to_owned(),
                arguments: Vec::new(),
            },
            0,
        )
    }

    fn java_has_method_variable(&self, target: u32, template: &JavaReceiver) -> bool {
        let symbol = &self.syms[target as usize];
        self.files[symbol.file as usize]
            .java
            .as_ref()
            .is_some_and(|java| {
                Self::java_type_variable_matches(template, &|parameter| {
                    java.parameter_index(&symbol.name, symbol.line, symbol.java_site, parameter)
                        .is_some()
                })
            })
    }

    fn java_type_variable_matches(
        template: &JavaReceiver,
        predicate: &impl Fn(&str) -> bool,
    ) -> bool {
        match template {
            JavaReceiver::Parameter(parameter) => predicate(parameter),
            JavaReceiver::ArrayOf(element) | JavaReceiver::UpperBound(element) => {
                Self::java_type_variable_matches(element, predicate)
            }
            JavaReceiver::Parameterized { arguments, .. }
            | JavaReceiver::BoundType { arguments: Some(arguments), .. } => arguments
                .iter()
                .flatten()
                .any(|argument| Self::java_type_variable_matches(argument, predicate)),
            _ => false,
        }
    }

    fn java_callback_sibling_input(
        &self,
        source: u32,
        target: u32,
        call_line: i64,
        call_name: &str,
        callback: usize,
        template: &JavaReceiver,
        receiver: Option<&JavaReceiver>,
    ) -> Option<(u32, JavaReceiver)> {
        let owner = &self.syms[source as usize];
        let caller = self.files[owner.file as usize].java.as_ref()?;
        let actuals = caller.invocation_arguments(
            &owner.name, owner.line, owner.java_site, call_line, call_name,
        )?;
        if actuals.iter().flatten().any(|arg| matches!(arg, InvocationArgument::MethodReference(_))) {
            let site = (source, call_line, None, call_name.to_owned());
            if !JAVA_ACTIVE_CALLBACKS.with(|active| active.borrow_mut().insert(site.clone())) {
                return None;
            }
            let result = self.java_inferred_result_slots(
                source, target, (call_line, call_name, None),
                template, None, receiver,
            );
            JAVA_ACTIVE_CALLBACKS.with(|active| active.borrow_mut().remove(&site));
            if let Some(value) = result {
                return Some((source, self.java_bind_result_identity(target, source, value, 0)));
            }
        }
        let symbol = &self.syms[target as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let (formals, variadic) =
            java.invocation_signature_at(&symbol.name, symbol.line, symbol.java_callable_ordinal)?;
        if variadic || formals.len() != actuals.len() {
            return None;
        }
        let witnesses = caller.invocation_witnesses(
            &owner.name, owner.line, owner.java_site, call_line, call_name,
        )?;
        if !witnesses.is_empty() {
            let variables = java.method_type_parameters(&symbol.name, symbol.line, symbol.java_site);
            if variables.len() != witnesses.len() {
                return None;
            }
            let mut bindings = HashMap::new();
            for (parameter, witness) in variables.iter().zip(witnesses) {
                if Self::java_type_variable_matches(template, &|name| name == parameter) {
                    let identity = self.java_invocation_identity(source, witness, 0)?;
                    if !self.java_result_bound_accepts(target, parameter, (source, &identity)) {
                        return None;
                    }
                    bindings.insert(parameter.clone(), (source, identity));
                }
            }
            return self.java_bound_callback_input(target, template, &bindings);
        }
        let mut bindings = JavaResultBindings {
            types: HashMap::new(),
            explicit: false,
        };
        for (index, actual) in actuals.iter().enumerate() {
            if index == callback {
                continue;
            }
            let formal = java.reference_parameter(&symbol.name, symbol.line, symbol.java_site, index)?;
            if !Self::java_type_variable_matches(formal, &|name| {
                Self::java_type_variable_matches(template, &|slot| slot == name)
            }) {
                continue;
            }
            let actual = actual.as_ref()?;
            // A sibling invocation may supply a type. Exclude callback bodies
            // as direct witnesses and guard against revisiting the same site.
            let declared = match actual {
                InvocationArgument::Type(_) => true,
                InvocationArgument::Value(JavaReceiver::Invocation { .. }) => true,
                InvocationArgument::Field(JavaReceiver::Field { receiver, .. }) => matches!(
                    receiver.as_ref(),
                    JavaReceiver::This | JavaReceiver::Super | JavaReceiver::Type(_)
                ),
                _ => false,
            };
            if !declared {
                return None;
            }
            let site = (source, call_line, None, call_name.to_owned());
            if !JAVA_ACTIVE_CALLBACKS.with(|active| active.borrow_mut().insert(site.clone())) {
                return None;
            }
            let actual_type = self.java_invocation_argument(source, actual);
            JAVA_ACTIVE_CALLBACKS.with(|active| active.borrow_mut().remove(&site));
            let (owner, ty) = actual_type?;
            let ty = Self::java_boxed_type(&ty).unwrap_or(&ty);
            let identity = self.java_invocation_identity(owner, ty, 0)?;
            self.java_match_result_slot(target, formal, (owner, &identity), &mut bindings, false, 0)?;
        }
        self.java_bound_callback_input(target, template, &bindings.types)
    }

    fn java_bound_callback_input(
        &self,
        target: u32,
        template: &JavaReceiver,
        bindings: &HashMap<String, (u32, String)>,
    ) -> Option<(u32, JavaReceiver)> {
        if let JavaReceiver::Parameter(parameter) = template {
            let (scope, spelling) = bindings.get(parameter)?;
            return Some((*scope, Self::java_receiver_from_signature(spelling, 0)?));
        }
        if Self::java_type_variable_matches(template, &|slot| !bindings.contains_key(slot)) {
            return None;
        }
        let value = self.java_substitute_result_slots(target, template, bindings, 0)?;
        Some((target, value))
    }

    /// Bind invariant slots recursively. Unknown/raw inputs and conflicting
    /// witnesses cannot supply a result type merely from its declared bound.
    fn java_match_result_slot(
        &self,
        target: u32,
        template: &JavaReceiver,
        input: (u32, &str),
        bindings: &mut JavaResultBindings,
        invariant: bool,
        depth: usize,
    ) -> Option<()> {
        if depth >= 16 {
            return None;
        }
        let symbol = &self.syms[target as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let (input_owner, input) = input;
        match template {
            JavaReceiver::UpperBound(bound) => self.java_match_result_slot(
                target,
                bound,
                (input_owner, input),
                bindings,
                false,
                depth + 1,
            ),
            JavaReceiver::ArrayOf(element) => self.java_match_result_slot(
                target,
                element,
                (input_owner, input.strip_suffix("[]")?),
                bindings,
                invariant,
                depth + 1,
            ),
            JavaReceiver::Parameter(parameter) => {
                let method_parameter = java
                    .parameter_index(&symbol.name, symbol.line, symbol.java_site, parameter)
                    .is_some();
                if method_parameter
                    && !self.java_result_bound_accepts_with_bindings(
                        target, parameter, (input_owner, input), &bindings.types,
                    )
                {
                    return None;
                }
                if let Some((previous_owner, previous)) = bindings.types.get(parameter) {
                    return (previous == input
                        || (!method_parameter || bindings.explicit)
                            && !invariant
                            && self.java_invocation_conversion_at(
                                (input_owner, input, None),
                                (*previous_owner, previous, None),
                                false,
                                0,
                            ) == Some(true))
                    .then_some(());
                }
                if !method_parameter {
                    return None;
                }
                bindings
                    .types
                    .insert(parameter.clone(), (input_owner, input.to_owned()));
                Some(())
            }
            JavaReceiver::Parameterized { path, arguments } => {
                let formal = self.java_invocation_identity(target, path, 0)?;
                if formal != input.split('<').next()? {
                    if invariant {
                        return None;
                    }
                    let classes = self.java_invocation_classes(target, &formal, None);
                    let ancestor = match classes.as_slice() {
                        [class] => JavaAncestor::Indexed(*class),
                        [] if formal.starts_with("java::") => JavaAncestor::External(&formal),
                        _ => return None,
                    };
                    let value = Self::java_receiver_from_signature(input, 0)?;
                    let (owner, projected) = self.java_ancestor_receiver(
                        input_owner,
                        &value,
                        ancestor,
                        0,
                        &mut HashSet::new(),
                    )?;
                    let (owner, spelling) =
                        self.java_receiver_invocation_type(owner, &projected)?;
                    let identity = self.java_invocation_identity(owner, &spelling, 0)?;
                    return self.java_match_result_slot(
                        target,
                        template,
                        (input_owner, &identity),
                        bindings,
                        true,
                        depth + 1,
                    );
                }
                let values = Self::java_invariant_arguments(input)?;
                if values.len() != arguments.len() {
                    return None;
                }
                for (formal, value) in arguments.iter().zip(values) {
                    self.java_match_result_slot(
                        target,
                        formal.as_ref()?,
                        (input_owner, value),
                        bindings,
                        true,
                        depth + 1,
                    )?;
                }
                Some(())
            }
            JavaReceiver::Type(path) => {
                (self.java_invocation_identity(target, path, 0)? == input).then_some(())
            }
            JavaReceiver::BoundType { class, arguments } => {
                let path = &self.syms[*class as usize].qual;
                let Some(arguments) = arguments else {
                    return (path == input).then_some(());
                };
                let template = JavaReceiver::Parameterized {
                    path: path.clone(),
                    arguments: arguments.clone(),
                };
                self.java_match_result_slot(target, &template, (input_owner, input), bindings, invariant, depth)
            }
            _ => None,
        }
    }

    fn java_result_bound_accepts(&self, target: u32, parameter: &str, input: (u32, &str)) -> bool {
        self.java_result_bound_accepts_with_bindings(target, parameter, input, &HashMap::new())
    }

    fn java_result_bound_accepts_with_bindings(
        &self,
        target: u32,
        parameter: &str,
        input: (u32, &str),
        bindings: &HashMap<String, (u32, String)>,
    ) -> bool {
        if Self::java_primitive(input.1) {
            return false;
        }
        let symbol = &self.syms[target as usize];
        let Some(java) = self.files[symbol.file as usize].java.as_ref() else {
            return false;
        };
        java.type_bounds(&symbol.name, symbol.line, symbol.java_site, parameter)
            .first().is_none_or(|bound| {
                if let Some(JavaReceiver::Parameter(variable)) = &bound.template {
                    if let Some((scope, ty)) = bindings.get(variable) {
                        return input.1 == ty
                            || self.java_invocation_conversion_at(
                                (input.0, input.1, None), (*scope, ty, None), false, 0,
                            ) == Some(true);
                    }
                    return java.parameter_index(&symbol.name, symbol.line, symbol.java_site, variable)
                        .is_some()
                        && java.type_bounds(&symbol.name, symbol.line, symbol.java_site, variable)
                            .is_empty();
                }
                if let Some(JavaReceiver::Parameterized { arguments, .. }) = &bound.template {
                    if matches!(arguments.as_slice(), [Some(JavaReceiver::Parameter(name))] if name == parameter)
                        && self.java_lang_type_at(target, &bound.path, Some(bound.position)).as_deref()
                            == Some("java::lang::Comparable")
                    {
                        return self.java_self_comparable(input);
                    }
                }
                self.java_invocation_conversion_at(
                    (input.0, input.1, None),
                    (target, &bound.path, Some(bound.position)),
                    false,
                    0,
                ) == Some(true)
            })
    }

    /// Prove an invariant Comparable<T> bound for T itself. Raw Comparable
    /// and Comparable of an unrelated type do not satisfy this proof.
    fn java_self_comparable(&self, (context, input): (u32, &str)) -> bool {
        if self.java_lang_type(context, input)
            .is_some_and(|ty| Self::java_lang_self_comparable(&ty))
        {
            return true;
        }
        let classes = self.java_invocation_classes(context, input, None);
        let [class] = classes.as_slice() else { return false; };
        let symbol = &self.syms[*class as usize];
        let Some(java) = self.files[symbol.file as usize].java.as_ref() else { return false; };
        let Some(receiver) = Self::java_receiver_from_signature(input, 0) else { return false; };
        java.parent_receivers(symbol.java_site).iter().any(|(parent, site)| {
            if self.java_lang_type_at(*class, &site.path, Some(site.position)).as_deref()
                != Some("java::lang::Comparable")
            {
                return false;
            }
            let JavaReceiver::Parameterized { arguments, .. } = parent else { return false; };
            let [Some(argument)] = arguments.as_slice() else { return false; };
            self.java_class_projection(context, &receiver, *class, *class, argument, 0)
                .and_then(|(owner, value)| self.java_receiver_invocation_type(owner, &value))
                .and_then(|(owner, ty)| self.java_invocation_identity(owner, &ty, 0))
                .as_deref() == Some(input)
        })
    }

    fn java_receiver_from_signature(ty: &str, depth: usize) -> Option<JavaReceiver> {
        if depth >= 16 {
            return None;
        }
        if let Some(element) = ty.strip_suffix("[]") {
            return Some(JavaReceiver::ArrayOf(Box::new(
                Self::java_receiver_from_signature(element, depth + 1)?,
            )));
        }
        if let Some(values) = Self::java_invariant_arguments(ty) {
            let arguments = values
                .into_iter()
                .map(|value| Self::java_receiver_from_signature(value, depth + 1).map(Some))
                .collect::<Option<_>>()?;
            return Some(JavaReceiver::Parameterized {
                path: ty.split('<').next()?.to_owned(),
                arguments,
            });
        }
        Some(if let Some((declaration, name)) = Self::java_signature_variable(ty) {
            JavaReceiver::BoundVariable {
                declaration,
                name: name.to_owned(),
            }
        } else {
            JavaReceiver::Type(ty.to_owned())
        })
    }

    // An internal signature spelling carries the graph-local declaration
    // through inference without confusing a type variable with a source type.
    fn java_signature_variable(ty: &str) -> Option<(u32, &str)> {
        let (declaration, name) = ty.strip_prefix('@')?.split_once(':')?;
        if name.contains(['<', '>', '[', ']', ',', ':']) {
            return None;
        }
        Some((declaration.parse().ok()?, name))
    }

    fn java_substitute_result_slots(
        &self,
        target: u32,
        template: &JavaReceiver,
        bindings: &HashMap<String, (u32, String)>,
        depth: usize,
    ) -> Option<JavaReceiver> {
        if depth >= 16 {
            return None;
        }
        match template {
            JavaReceiver::Parameter(parameter) => {
                if let Some((owner, ty)) = bindings.get(parameter) {
                    let receiver = Self::java_receiver_from_signature(ty, depth + 1)?;
                    return Some(self.java_bind_result_identity(
                        *owner, target, receiver, depth + 1,
                    ));
                }
                let symbol = &self.syms[target as usize];
                let bound = self.files[symbol.file as usize].java.as_ref()?.type_bound(
                    &symbol.name,
                    symbol.line,
                    symbol.java_site,
                    parameter,
                )?;
                Self::java_receiver_from_signature(
                    &self.java_invocation_identity(target, bound, 0)?,
                    depth + 1,
                )
            }
            JavaReceiver::ArrayOf(element) => Some(JavaReceiver::ArrayOf(Box::new(
                self.java_substitute_result_slots(target, element, bindings, depth + 1)?,
            ))),
            JavaReceiver::Parameterized { path, arguments } => Some(JavaReceiver::Parameterized {
                path: self.java_invocation_identity(target, path, 0)?,
                arguments: arguments
                    .iter()
                    .map(|argument| {
                        self.java_substitute_result_slots(
                            target,
                            argument.as_ref()?,
                            bindings,
                            depth + 1,
                        )
                        .map(Some)
                    })
                    .collect::<Option<_>>()?,
            }),
            JavaReceiver::BoundType { class, arguments } => {
                let arguments = match arguments {
                    Some(arguments) => Some(arguments.iter().map(|argument| {
                        self.java_substitute_result_slots(
                            target, argument.as_ref()?, bindings, depth + 1,
                        ).map(Some)
                    }).collect::<Option<_>>()?),
                    None => None,
                };
                Some(JavaReceiver::BoundType { class: *class, arguments })
            }
            JavaReceiver::Type(path) => Some(JavaReceiver::Type(
                self.java_invocation_identity(target, path, 0)?,
            )),
            _ => None,
        }
    }

    /// Retain the class identity when a result carries a type that only the
    /// call site can see, such as a test type passed to a production factory.
    fn java_bind_result_identity(
        &self,
        owner: u32,
        target: u32,
        receiver: JavaReceiver,
        depth: usize,
    ) -> JavaReceiver {
        if owner == target || depth >= 16 {
            return receiver;
        }
        let (path, arguments) = match receiver {
            JavaReceiver::Type(path) => (path, None),
            JavaReceiver::Parameterized { path, arguments } => (path, Some(arguments)),
            JavaReceiver::ArrayOf(element) => {
                return JavaReceiver::ArrayOf(Box::new(
                    self.java_bind_result_identity(owner, target, *element, depth + 1),
                ));
            }
            _ => return receiver,
        };
        let arguments = arguments.map(|arguments| {
            arguments
                .into_iter()
                .map(|argument| {
                    argument.map(|argument| {
                        self.java_bind_result_identity(owner, target, argument, depth + 1)
                    })
                })
                .collect()
        });
        let classes = self.java_invocation_classes(owner, &path, None);
        if let [class] = classes.as_slice() {
            if self.java_invocation_classes(target, &path, None).as_slice() != [*class] {
                return JavaReceiver::BoundType {
                    class: *class,
                    arguments,
                };
            }
        }
        match arguments {
            Some(arguments) => JavaReceiver::Parameterized { path, arguments },
            None => JavaReceiver::Type(path),
        }
    }

    fn java_infer_parameterized_bounds(
        &self,
        target: u32,
        result: &JavaReceiver,
        bindings: &mut JavaResultBindings,
    ) -> Option<()> {
        let symbol = &self.syms[target as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let parameters = java.method_type_parameters(&symbol.name, symbol.line, symbol.java_site);
        while Self::java_type_variable_matches(result, &|name| !bindings.types.contains_key(name)) {
            let previous = bindings.types.len();
            for parameter in parameters {
                let Some((input_owner, input)) = bindings.types.get(parameter).cloned() else {
                    continue;
                };
                let value = Self::java_receiver_from_signature(&input, 0)?;
                for bound in java.type_bounds(&symbol.name, symbol.line, symbol.java_site, parameter) {
                    let Some(template) = bound.template.as_ref() else {
                        continue;
                    };
                    if !Self::java_type_variable_matches(template, &|name| {
                        !bindings.types.contains_key(name)
                    }) {
                        continue;
                    }
                    if let JavaReceiver::Parameter(variable) = template {
                        if parameters.contains(variable) {
                            self.java_match_result_slot(
                                target, template, (input_owner, &input), bindings, true, 0,
                            )?;
                        }
                        continue;
                    }
                    let classes = self.resolve_java_type_reference(
                        target,
                        self.namespace_of(target),
                        &bound.path,
                        None,
                        Some(TypeReference::Position(bound.position)),
                    );
                    let [class] = classes.as_slice() else {
                        continue;
                    };
                    let Some((owner, parent)) = self.java_ancestor_receiver(
                        input_owner, &value, JavaAncestor::Indexed(*class), 0, &mut HashSet::new(),
                    ) else {
                        continue;
                    };
                    let Some((owner, spelling)) = self.java_receiver_invocation_type(owner, &parent) else {
                        continue;
                    };
                    let (owner, identity) = self.java_invocation_identity(owner, &spelling, 0)
                        .map(|identity| (owner, identity))
                        .or_else(|| {
                            // The projection can still contain nested types from the caller.
                            self.java_invocation_identity(input_owner, &spelling, 0)
                                .map(|identity| (input_owner, identity))
                        })?;
                    self.java_match_result_slot(
                        target, template, (owner, &identity), bindings, true, 0,
                    )?;
                }
            }
            if previous == bindings.types.len() {
                break;
            }
        }
        for parameter in parameters {
            let Some((owner, input)) = bindings.types.get(parameter) else {
                continue;
            };
            for bound in java.type_bounds(&symbol.name, symbol.line, symbol.java_site, parameter) {
                let Some(JavaReceiver::Parameter(variable)) = &bound.template else {
                    continue;
                };
                let (scope, ty) = bindings.types.get(variable)?;
                if input != ty && self.java_invocation_conversion_at(
                    (*owner, input, None), (*scope, ty, None), false, 0,
                ) != Some(true) {
                    return None;
                }
            }
        }
        Some(())
    }

    /// Infer array/container results for a unique fixed-arity invocation.
    /// A known target type can fix invariant return slots before checking inputs.
    fn java_receiver_type_bindings(
        &self,
        source: u32,
        target: u32,
        receiver: Option<&JavaReceiver>,
    ) -> Option<HashMap<String, (u32, String)>> {
        let symbol = &self.syms[target as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let mut bindings = HashMap::new();
        if let Some(class) = self.class_scope(target) {
            let class_symbol = &self.syms[class as usize];
            let class_java = self.files[class_symbol.file as usize].java.as_ref()?;
            for parameter in class_java.method_type_parameters(
                &class_symbol.name, class_symbol.line, class_symbol.java_site,
            ) {
                if java.parameter_index(&symbol.name, symbol.line, symbol.java_site, parameter).is_some() {
                    continue;
                }
                let projection = self.java_member_projection(
                    source, receiver.unwrap_or(&JavaReceiver::This), target,
                    &JavaReceiver::Parameter(parameter.clone()), 0,
                );
                if let Some(identity) = projection.and_then(|(owner, value)| {
                    if let JavaReceiver::Type(path) = &value {
                        if self.java_lang_type(owner, path).as_deref() == Some("java::lang::Object") {
                            return Some((owner, "java::lang::Object".to_owned()));
                        }
                    }
                    let owner = match value {
                        JavaReceiver::BoundType { class, arguments: None } => class,
                        _ => owner,
                    };
                    let (owner, ty) = self.java_receiver_invocation_type(owner, &value)?;
                    Some((owner, self.java_invocation_identity(owner, &ty, 0)?))
                }) {
                    bindings.insert(parameter.clone(), identity);
                }
            }
        }
        Some(bindings)
    }

    fn java_inferred_result_slots(
        &self,
        source: u32,
        target: u32,
        call: (i64, &str, Option<usize>),
        template: &JavaReceiver,
        expected: Option<&str>,
        receiver: Option<&JavaReceiver>,
    ) -> Option<JavaReceiver> {
        let (line, name, position) = call;
        let symbol = &self.syms[target as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let (formals, variadic) =
            java.invocation_signature_at(&symbol.name, symbol.line, symbol.java_callable_ordinal)?;
        let owner = &self.syms[source as usize];
        let call_java = self.files[owner.file as usize].java.as_ref()?;
        let (witnesses, inputs) = if let Some(position) = position {
            (
                call_java.invocation_witnesses_at(position)?,
                call_java.invocation_arguments_at(position)?,
            )
        } else {
            (
                call_java.invocation_witnesses(&owner.name, owner.line, owner.java_site, line, name)?,
                call_java.invocation_arguments(&owner.name, owner.line, owner.java_site, line, name)?,
            )
        };
        let omitted_varargs = variadic && inputs.len() + 1 == formals.len();
        if formals.len() != inputs.len()
            && !omitted_varargs
            && !(variadic && inputs.len() > formals.len())
        {
            return None;
        }
        let mut bindings = JavaResultBindings {
            types: self.java_receiver_type_bindings(source, target, receiver)?,
            explicit: !witnesses.is_empty(),
        };
        if let Some(expected) = expected {
            if bindings.explicit {
                return None;
            }
            self.java_match_result_slot(
                target, template, (source, expected), &mut bindings, true, 0,
            )?;
            // A binding inferred from an invariant return slot is fixed.
            // Only accept this proof when it fixes every method variable.
            if !java
                .method_type_parameters(&symbol.name, symbol.line, symbol.java_site)
                .iter()
                .all(|parameter| bindings.types.contains_key(parameter))
            {
                return None;
            }
            bindings.explicit = true;
        }
        if !witnesses.is_empty() {
            let variables =
                java.method_type_parameters(&symbol.name, symbol.line, symbol.java_site);
            if variables.len() != witnesses.len() {
                return None;
            }
            for (parameter, witness) in variables.iter().zip(witnesses) {
                let identity = self.java_invocation_identity(source, witness, 0)?;
                if !self.java_result_bound_accepts_with_bindings(
                    target, parameter, (source, &identity), &bindings.types,
                ) {
                    return None;
                }
                bindings.types.insert(parameter.clone(), (source, identity));
            }
        }
        let mut callbacks = Vec::new();
        for (index, input) in inputs.iter().enumerate() {
            let trailing_vararg = variadic && index + 1 >= formals.len();
            let formal_index = if trailing_vararg { formals.len() - 1 } else { index };
            let formal = java.reference_parameter(
                &symbol.name, symbol.line, symbol.java_site, formal_index,
            )?;
            // A fixed formal cannot constrain result slots. Applicability
            // already checks it, including widening from a different type.
            if !trailing_vararg && matches!(formal, JavaReceiver::Type(_)) {
                continue;
            }
            let input = input.as_ref()?;
            if trailing_vararg && inputs.len() == formals.len() {
                // A reference array can supply the trailing varargs array directly.
                // Its component type is the witness for the declared element type.
                if let Some((context, element)) = self.java_array_invocation_component(source, input) {
                    if matches!(formal, JavaReceiver::Parameter(_)) && Self::java_primitive(&element) {
                        return None;
                    }
                    let identity = self.java_invocation_identity(context, &element, 0)?;
                    self.java_match_result_slot(
                        target, formal, (context, &identity), &mut bindings, false, 0,
                    )?;
                    continue;
                }
            }
            if let InvocationArgument::MethodReference(reference) = input {
                let callback =
                    java.callback_parameter(&symbol.name, symbol.line, symbol.java_site, index)?;
                callbacks.push((callback, Some(reference), None));
                continue;
            }
            if let InvocationArgument::Lambda { arity, result } = input {
                let callback =
                    java.callback_parameter(&symbol.name, symbol.line, symbol.java_site, index)?;
                let inherited = self.java_forwarded_function_callback(target, callback);
                let signature = inherited.as_ref().unwrap_or(callback);
                match self.java_functional_arity(target, signature) {
                    Some(expected) if expected == *arity => {}
                    Some(_) => return None,
                    None => {
                        self.java_source_callback_input(target, signature, 0, *arity, 0)?;
                    }
                }
                callbacks.push((callback, result.as_ref(), Some(*arity)));
                continue;
            }
            let (context, ty) = if matches!(formal, JavaReceiver::ArrayOf(_)) {
                let (owner, component) = self.java_array_invocation_component(source, input)?;
                (owner, format!("{component}[]"))
            } else if let InvocationArgument::Value(value @ JavaReceiver::Invocation { .. }) = input {
                self.java_receiver_invocation_type_with_arrays(source, value, true)?
            } else {
                self.java_invocation_argument(source, input)?
            };
            let ty = if matches!(formal, JavaReceiver::Parameter(_)) {
                Self::java_boxed_type(&ty).unwrap_or(&ty)
            } else {
                &ty
            };
            let identity = self.java_invocation_identity(context, ty, 0)?;
            self.java_match_result_slot(
                target, formal, (context, &identity), &mut bindings, false, 0,
            )?;
        }
        for &(formal, result, arity) in &callbacks {
            let Some(result) = result else {
                continue;
            };
            let inherited = self.java_forwarded_function_callback(target, formal);
            let formal = inherited.as_ref().unwrap_or(formal);
            let reference_result = match result {
                FunctionalResult::MethodReference { name, line } => {
                    self.java_method_reference_result(source, name, *line, target, formal, &mut bindings)
                }
                _ => None,
            };
            let JavaReceiver::Parameterized { path, arguments } = formal else {
                continue;
            };
            let name = path.rsplit("::").next()?;
            let projected;
            let slot = if matches!(
                name,
                "Function" | "BiFunction" | "UnaryOperator" | "BinaryOperator" | "Supplier"
            ) && self.java_functional_arity(target, formal).is_some()
            {
                let Some(Some(slot)) = arguments.last() else {
                    continue;
                };
                slot
            } else {
                let Some((method, result, _)) =
                    self.java_source_callback_template(target, formal, None, arity, 0)
                else {
                    continue;
                };
                let context = self.java_callback_factory_slots(target, formal.clone(), true);
                let Some((_, slot)) = self.java_member_projection(target, &context, method, result, 0) else {
                    continue;
                };
                projected = self.java_callback_factory_slots(target, slot, false);
                &projected
            };
            if !self.java_has_method_variable(target, slot) {
                continue;
            }
            let identity = (|| match result {
                FunctionalResult::Parameter(index) => {
                    let input = Self::java_functional_input(formal, *index)?;
                    if let JavaReceiver::Parameter(parameter) = input {
                        return bindings.types.get(parameter).cloned();
                    }
                    let value =
                        self.java_substitute_result_slots(target, input, &bindings.types, 0)?;
                    let (owner, ty) = self.java_receiver_invocation_type(target, &value)?;
                    Some((owner, self.java_invocation_identity(owner, &ty, 0)?))
                }
                FunctionalResult::Typed(ty) => {
                    let ty = Self::java_boxed_type(ty).unwrap_or(ty);
                    Some((source, self.java_invocation_identity(source, ty, 0)?))
                }
                FunctionalResult::Expression(expression) => {
                    let (owner, ty) = self.java_receiver_invocation_type(source, expression)?;
                    Some((owner, self.java_invocation_identity(owner, &ty, 0)?))
                }
                FunctionalResult::MethodReference { .. } => reference_result,
            })();
            if let Some((owner, identity)) = identity {
                self.java_match_result_slot(
                    target, slot, (owner, &identity), &mut bindings, false, 0,
                )?;
            }
        }
        self.java_infer_parameterized_bounds(target, template, &mut bindings)?;
        if !callbacks.is_empty()
            && Self::java_type_variable_matches(template, &|parameter| {
                !bindings.types.contains_key(parameter)
            })
        {
            return None;
        }
        self.java_substitute_result_slots(target, template, &bindings.types, 0)
    }

    /// A source interface can redeclare Function.apply without changing its
    /// input or result slots. Only forward the slots when the declaration
    /// proves that the callable signature is the same.
    fn java_forwarded_function_callback(
        &self,
        source: u32,
        callback: &JavaReceiver,
    ) -> Option<JavaReceiver> {
        let JavaReceiver::Parameterized { path, arguments } = callback else {
            return None;
        };
        let classes = self.java_invocation_classes(source, path, None);
        let [class] = classes.as_slice() else {
            return None;
        };
        let interface = &self.syms[*class as usize];
        if interface.kind != "interface" || arguments.len() != 2 {
            return None;
        }
        let file = &self.files[interface.file as usize];
        let java = file.java.as_ref()?;
        let [(JavaReceiver::Parameterized { path, arguments: parent_arguments }, _)] =
            java.parent_receivers(interface.java_site)
        else {
            return None;
        };
        let parent = "java::util::function::Function";
        if !self.java_is_factory(*class, &JavaReceiver::Type(path.clone()), parent) {
            return None;
        }
        let [input, output] =
            java.method_type_parameters(&interface.name, interface.line, interface.java_site)
        else {
            return None;
        };
        if parent_arguments.as_slice() != [
            Some(JavaReceiver::Parameter(input.clone())),
            Some(JavaReceiver::Parameter(output.clone())),
        ] {
            return None;
        }
        let mut apply = file
            .symbols
            .iter()
            .map(|&member| &self.syms[member as usize])
            .filter(|member| {
                // The named container can also include methods in anonymous class bodies.
                member.container == Some(*class)
                    && java.direct_interface_method(member.java_site)
                    && !java.is_static_method(&member.name, member.line, member.java_site)
                    && (member.name == "apply" || java.bodyless_method(member.java_site))
            });
        if let Some(method) = apply.next() {
            if apply.next().is_some()
                || method.name != "apply"
                || !java.bodyless_method(method.java_site)
                || !java.method_type_parameters(&method.name, method.line, method.java_site).is_empty()
                || !java.invocation_signature_at(&method.name, method.line, method.java_callable_ordinal)
                    .is_some_and(|(parameters, variadic)| parameters.len() == 1 && !variadic)
                || !matches!(java.reference_parameter(&method.name, method.line, method.java_site, 0),
                    Some(JavaReceiver::Parameter(parameter)) if parameter == input)
                || java.return_parameter(&method.name, method.line, method.java_site) != Some(output.as_str())
            {
                return None;
            }
        }
        Some(JavaReceiver::Parameterized {
            path: parent.to_owned(),
            arguments: arguments.clone(),
        })
    }

    fn java_method_reference_result(
        &self,
        source: u32,
        name: &str,
        line: i64,
        factory: u32,
        callback: &JavaReceiver,
        bindings: &mut JavaResultBindings,
    ) -> Option<(u32, String)> {
        let owner = &self.syms[source as usize];
        let java = self.files[owner.file as usize].java.as_ref()?;
        let [reference] =
            java.expression_variants(&owner.name, owner.line, owner.java_site, line, name)
        else {
            return None;
        };
        if reference.arguments.is_some() {
            return None;
        }
        let library_arity = self.java_functional_arity(factory, callback);
        let inputs = library_arity.or_else(|| {
            self.java_source_callback_template(factory, callback, Some(0), None, 0)
                .or_else(|| self.java_source_callback_template(factory, callback, None, None, 0))
                .map(|(_, _, arity)| arity)
        })?;
        let resolution = match self.resolve_java_expression_call(owner.file, source, name, line)? {
            Ok(resolution) => resolution,
            Err(DropReason::ReceiverUnresolved) if name == "toString" && inputs == 1 => {
                return self.java_inherited_to_string_reference(
                    source, factory, line, reference, callback, bindings,
                );
            }
            Err(_) => return None,
        };
        let callback_input = |index| {
            if library_arity.is_some() {
                Some((factory, Self::java_functional_input(callback, index)?.clone()))
            } else {
                let context = self.java_callback_factory_slots(factory, callback.clone(), true);
                self.java_source_callback_input(factory, &context, index, inputs, 0)
                    .map(|(owner, input)| {
                        (owner, self.java_callback_factory_slots(factory, input, false))
                    })
            }
        };
        let qualifier_is_type =
            self.java_qualifier_path(source, &reference.receiver, 0).is_some_and(|path| {
                reference.qualifier_type.as_deref() == Some(path.as_str())
            });
        let mut targets = resolution.targets;
        if targets.len() > 1 && !qualifier_is_type {
            let arguments = (0..inputs)
                .map(|index| {
                    let (owner, template) = callback_input(index)?;
                    let value =
                        self.java_substitute_result_slots(owner, &template, &bindings.types, 0)?;
                    let (owner, spelling) = self.java_receiver_invocation_type(owner, &value)?;
                    let identity = self.java_invocation_identity(owner, &spelling, 0)?;
                    Some(Some(InvocationArgument::Type(identity)))
                })
                .collect::<Option<Vec<_>>>()?;
            targets.retain(|&target| {
                (0..3).any(|phase| {
                    self.java_invocation_applicability(source, target, name, line, &arguments, phase)
                        != Some(false)
                })
            });
            self.java_narrow_targets_for_arguments(source, name, line, &mut targets, &arguments);
        } else if !resolution.confidence.is_resolved() {
            return None;
        }
        let [target] = targets.as_slice() else {
            return None;
        };
        let symbol = &self.syms[*target as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let is_static = java.is_static_method(&symbol.name, symbol.line, symbol.java_site);
        let unbound = qualifier_is_type && !is_static;
        if !java.accepts_arguments_at(
            &symbol.name, symbol.line, symbol.java_callable_ordinal,
            inputs.checked_sub(usize::from(unbound))?,
        ) {
            return None;
        }
        let mut inferred_inputs = JavaResultBindings {
            types: bindings.types.clone(),
            explicit: bindings.explicit,
        };
        let mut unbound_receiver = None;
        let mut method_bindings = JavaResultBindings {
            types: HashMap::new(),
            explicit: false,
        };
        for index in 0..inputs {
            let (input_scope, input) = callback_input(index)?;
            let input = &input;
            let (parameter_owner, parameter) = if unbound && index == 0 {
                let classes = self.java_receiver_classes(source, &reference.receiver, 0);
                let [class] = classes.as_slice() else {
                    return None;
                };
                (source, Some(self.syms[*class as usize].qual.as_str()))
            } else {
                let (parameters, variadic) =
                    java.invocation_signature_at(&symbol.name, symbol.line, symbol.java_callable_ordinal)?;
                if variadic {
                    return None;
                }
                (*target, parameters.get(index - usize::from(unbound))?.as_deref())
            };
            let (context, input) = if let JavaReceiver::Parameter(variable) = input {
                if let Some(bound) = inferred_inputs.types.get(variable) {
                    bound.clone()
                } else if !bindings.explicit
                    && self.java_has_method_variable(factory, input)
                {
                    // A resolved method reference supplies a compatible type
                    // for an otherwise unconstrained callback input.
                    let ty = self.java_invocation_identity(parameter_owner, parameter?, 0)?;
                    if !self.java_result_bound_accepts(factory, variable, (parameter_owner, &ty)) {
                        return None;
                    }
                    inferred_inputs
                        .types
                        .insert(variable.clone(), (parameter_owner, ty.clone()));
                    (parameter_owner, ty)
                } else {
                    return None;
                }
            } else {
                if !inferred_inputs.explicit
                    && self.java_has_method_variable(factory, input)
                    && Self::java_type_variable_matches(input, &|name| {
                        !inferred_inputs.types.contains_key(name)
                    })
                {
                    // Parameterized reference inputs constrain nested type
                    // variables invariantly, even with a fixed SAM result.
                    let identity = self.java_invocation_identity(parameter_owner, parameter?, 0)?;
                    self.java_match_result_slot(
                        factory,
                        input,
                        (parameter_owner, &identity),
                        &mut inferred_inputs,
                        true,
                        0,
                    )?;
                }
                let value = self.java_substitute_result_slots(
                    input_scope, input, &inferred_inputs.types, 0,
                )?;
                self.java_receiver_invocation_type(input_scope, &value)?
            };
            let mut projected_parameter = None;
            if unbound && index == 0 {
                unbound_receiver = Some((context, Self::java_receiver_from_signature(&input, 0)?));
            }
            if !(unbound && index == 0) {
                let argument = index - usize::from(unbound);
                if let Some(template) = java.reference_parameter(
                    &symbol.name, symbol.line, symbol.java_site, argument,
                ) {
                    if self.java_has_method_variable(*target, template) {
                        let ty = Self::java_boxed_type(&input).unwrap_or(&input);
                        let identity = self.java_invocation_identity(context, ty, 0)?;
                        self.java_match_result_slot(
                            *target, template, (context, &identity), &mut method_bindings, false, 0,
                        )?;
                        continue;
                    }
                    if !unbound && !is_static
                        && Self::java_type_variable_matches(template, &|_| true)
                    {
                        projected_parameter = self.java_member_projection(
                            source, &reference.receiver, *target, template, 0,
                        ).and_then(|(owner, value)| {
                            self.java_receiver_invocation_type(owner, &value)
                        });
                    }
                }
            }
            let (parameter_owner, parameter) = projected_parameter.as_ref()
                .map(|(owner, spelling)| (*owner, Some(spelling.as_str())))
                .unwrap_or((parameter_owner, parameter));
            if self.java_invocation_conversion_at(
                (context, &input, None), (parameter_owner, parameter?, None), true, 0,
            ) != Some(true) {
                return None;
            }
        }
        let result = (|| {
            if let Some(template) = java.method_result_template(
                &symbol.name, symbol.line, symbol.java_site,
            ).filter(|template| self.java_has_method_variable(*target, template)) {
                self.java_infer_parameterized_bounds(*target, template, &mut method_bindings)?;
                if Self::java_type_variable_matches(template, &|variable| {
                    !method_bindings.types.contains_key(variable)
                }) {
                    return None;
                }
                let value = self.java_substitute_result_slots(
                    *target, template, &method_bindings.types, 0,
                )?;
                let (owner, ty) = self.java_receiver_invocation_type(*target, &value)?;
                return Some((owner, self.java_invocation_identity(owner, &ty, 0)?));
            }
            if let Some(result) = java.return_receiver(&symbol.name, symbol.line, symbol.java_site) {
                if !matches!(result, JavaReceiver::Type(_)) {
                    if self.java_has_method_variable(*target, result) {
                        return None;
                    }
                    // The callback's first argument supplies the actual
                    // instance type of an unbound method reference.
                    let (context, receiver) = unbound_receiver.as_ref()
                        .map_or((source, &reference.receiver), |(context, receiver)| (*context, receiver));
                    let (owner, projected) =
                        self.java_member_projection(context, receiver, *target, result, 0)?;
                    let (owner, ty) = self.java_receiver_invocation_type(owner, &projected)?;
                    return Some((owner, self.java_invocation_identity(owner, &ty, 0)?));
                }
            }
            let ty = java.return_type(&symbol.name, symbol.line, symbol.java_site)?;
            if ty == "void" {
                return None;
            }
            let ty = Self::java_boxed_type(ty).unwrap_or(ty);
            Some((*target, self.java_invocation_identity(*target, ty, 0)?))
        })()?;
        bindings.types = inferred_inputs.types;
        Some(result)
    }

    /// An unindexed Object.toString still supplies a String result when the
    /// source hierarchy proves that no declared method can compete.
    fn java_inherited_to_string_reference(
        &self,
        source: u32,
        factory: u32,
        line: i64,
        reference: &ExpressionCall,
        callback: &JavaReceiver,
        bindings: &mut JavaResultBindings,
    ) -> Option<(u32, String)> {
        let path = self.java_qualifier_path(source, &reference.receiver, 0)?;
        if reference.qualifier_type.as_deref() != Some(path.as_str()) {
            return None;
        }
        let classes = self.resolve_java_type_at(
            source, self.namespace_of(source), &path, None, Some(line),
        );
        let receiver = match classes.as_slice() {
            [] if self.java_lang_type(source, &path).as_deref() == Some("java::lang::Object") => {
                "java::lang::Object"
            }
            [class] if self.syms[*class as usize].kind == "class"
                && self.java_hierarchy_is_known(*class)
                && self.java_value_members_matching(
                    source, (source, &reference.receiver, 0), &classes, "toString", None, |_| true,
                ).is_empty() => self.syms[*class as usize].qual.as_str(),
            _ => return None,
        };
        let input = Self::java_functional_input(callback, 0)?;
        let (owner, ty) = if let JavaReceiver::Parameter(variable) = input {
            if let Some(bound) = bindings.types.get(variable) {
                bound.clone()
            } else if !bindings.explicit
                && self.java_has_method_variable(factory, input)
                && self.java_result_bound_accepts(factory, variable, (source, receiver))
            {
                bindings.types.insert(variable.clone(), (source, receiver.to_owned()));
                return Some((source, "java::lang::String".to_owned()));
            } else {
                return None;
            }
        } else {
            let value = self.java_substitute_result_slots(factory, input, &bindings.types, 0)?;
            self.java_receiver_invocation_type(factory, &value)?
        };
        (self.java_invocation_conversion_at(
            (owner, &ty, None), (source, receiver, None), true, 0,
        ) == Some(true)).then(|| (source, "java::lang::String".to_owned()))
    }

    /// Substitute class parameters only through that exact declaring receiver.
    fn java_formal_template(
        &self,
        source: u32,
        target: u32,
        name: &str,
        line: i64,
        receiver: &JavaReceiver,
        depth: usize,
    ) -> Option<String> {
        if depth >= 16 {
            return None;
        }
        match receiver {
            JavaReceiver::Type(path) => self.java_invocation_identity(target, path, 0),
            JavaReceiver::Parameterized { path, arguments } => {
                let arguments: Option<Vec<_>> = arguments
                    .iter()
                    .map(|argument| {
                        self.java_formal_template(
                            source,
                            target,
                            name,
                            line,
                            argument.as_ref()?,
                            depth + 1,
                        )
                    })
                    .collect();
                Some(format!(
                    "{}<{}>",
                    self.java_invocation_identity(target, path, 0)?,
                    arguments?.join(",")
                ))
            }
            JavaReceiver::Parameter(parameter) => {
                let (owner, value) =
                    self.java_formal_class_argument(source, target, name, line, parameter)?;
                let (owner, ty) = self.java_receiver_invocation_type(owner, &value)?;
                self.java_invocation_identity(owner, &ty, 0)
            }
            _ => None,
        }
    }

    fn java_formal_class_argument(
        &self,
        source: u32,
        target: u32,
        name: &str,
        line: i64,
        parameter: &str,
    ) -> Option<(u32, JavaReceiver)> {
        let symbol = &self.syms[target as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        if java
            .parameter_index(&symbol.name, symbol.line, symbol.java_site, parameter)
            .is_some()
        {
            return None;
        }
        let class = self.class_scope(target)?;
        let declaration = &self.syms[class as usize];
        java.parameter_index(
            &declaration.name,
            declaration.line,
            declaration.java_site,
            parameter,
        )?;
        let owner = &self.syms[source as usize];
        let call = self.files[owner.file as usize]
            .java
            .as_ref()?
            .expression_call(&owner.name, owner.line, owner.java_site, line, name)?
            .as_ref()?;
        self.java_member_projection(
            source,
            &call.receiver,
            target,
            &JavaReceiver::Parameter(parameter.to_owned()),
            0,
        )
    }

    fn java_contextual_formals(
        &self,
        source: u32,
        target: u32,
        name: &str,
        line: i64,
        count: usize,
        phase: u8,
    ) -> Option<Vec<Option<String>>> {
        let mut parameters = self.java_invocation_formals(target, count, phase)?;
        let symbol = &self.syms[target as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        for (index, parameter) in parameters.iter_mut().enumerate() {
            if parameter.is_none() {
                *parameter = java
                    .reference_parameter(&symbol.name, symbol.line, symbol.java_site, index)
                    .and_then(|template| {
                        self.java_formal_template(source, target, name, line, template, 0)
                    });
            }
        }
        Some(parameters)
    }

    fn java_inferred_invocation_formal(
        &self,
        source: u32,
        target: u32,
        name: &str,
        line: i64,
        template: &JavaReceiver,
        input: (u32, &str),
        invariant: bool,
    ) -> Option<String> {
        let candidate = match template {
            JavaReceiver::Parameterized { .. } | JavaReceiver::ArrayOf(_) => true,
            JavaReceiver::Parameter(parameter) if !invariant => {
                let symbol = &self.syms[target as usize];
                self.files[symbol.file as usize].java.as_ref()
                    .is_some_and(|java| java.type_bounds(&symbol.name, symbol.line, symbol.java_site, parameter).is_empty())
            }
            _ => false,
        };
        if !candidate
            || !self.java_has_method_variable(target, template)
        {
            return None;
        }
        let owner = &self.syms[source as usize];
        let caller = self.files[owner.file as usize].java.as_ref()?;
        if !caller
            .invocation_witnesses(&owner.name, owner.line, owner.java_site, line, name)?
            .is_empty()
        {
            return None;
        }
        let identity = self.java_invocation_identity(input.0, input.1, 0)?;
        let mut bindings = JavaResultBindings { types: HashMap::new(), explicit: false };
        self.java_match_result_slot(
            target, template, (input.0, &identity), &mut bindings, invariant, 0,
        )?;
        let formal = self.java_substitute_result_slots(target, template, &bindings.types, 0)?;
        self.java_receiver_invocation_type_with_arrays(target, &formal, true).map(|(_, spelling)| spelling)
    }

    fn java_invocation_applicability(
        &self,
        source: u32,
        target: u32,
        name: &str,
        line: i64,
        arguments: &[Option<InvocationArgument>],
        phase: u8,
    ) -> Option<bool> {
        let symbol = &self.syms[target as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let (signature, variadic) =
            java.invocation_signature_at(&symbol.name, symbol.line, symbol.java_callable_ordinal)?;
        let Some(parameters) =
            self.java_contextual_formals(source, target, name, line, arguments.len(), phase)
        else {
            return Some(false);
        };
        let mut certain = true;
        let mut invariant_bindings = JavaResultBindings {
            types: HashMap::new(),
            explicit: false,
        };
        for (index, (input, parameter)) in arguments.iter().zip(parameters.iter()).enumerate() {
            let reference = java.reference_parameter(&symbol.name, symbol.line, symbol.java_site, index);
            if matches!(input, Some(InvocationArgument::MethodReference(_))) {
                if let Some(JavaReceiver::Parameter(variable)) = reference {
                    if let Some((
                        owner,
                        JavaReceiver::Parameterized { path, .. } | JavaReceiver::Type(path),
                    )) =
                        self.java_formal_class_argument(source, target, name, line, variable)
                    {
                        // These JDK interfaces have no single abstract method.
                        if self.java_invocation_identity(owner, &path, 0).is_some_and(|path| {
                            matches!(path.as_str(), "java::util::List" | "java::util::Collection")
                        }) {
                            return Some(false);
                        }
                    }
                }
                if let Some(JavaReceiver::Type(path) | JavaReceiver::Parameterized { path, .. }) = reference {
                    let classes = self.java_invocation_classes(target, path, symbol.java_site);
                    if let [class] = classes.as_slice() {
                        if self.syms[*class as usize].kind != "interface" {
                            return Some(false);
                        }
                    }
                }
            }
            if !(variadic && phase < 2 && index + 1 == signature.len())
                && match reference {
                    Some(JavaReceiver::Parameterized { .. }) => true,
                    Some(JavaReceiver::Type(path)) => {
                        self.java_known_container(target, path).is_some()
                    }
                    _ => false,
                }
                && match input {
                    Some(InvocationArgument::Type(ty)) => ty.ends_with("[]"),
                    Some(InvocationArgument::Value(receiver) | InvocationArgument::Field(receiver)) => {
                        self.java_array_element_receiver(source, receiver, 0).is_some()
                    }
                    _ => false,
                }
            {
                return Some(false);
            }
            if parameter.is_none()
                && (!variadic || phase < 2)
                && matches!(reference, Some(JavaReceiver::ArrayOf(_)))
                && input.as_ref().and_then(|input| self.java_invocation_argument(source, input))
                    .is_some_and(|(_, ty)| ty != "null" && ty != "?" && !ty.ends_with("[]"))
            {
                return Some(false);
            }
            if phase < 2 && variadic && index + 1 == signature.len() {
                if let Some((_, ty)) = input
                    .as_ref()
                    .and_then(|input| self.java_invocation_argument(source, input))
                {
                    if ty != "null" && !ty.ends_with("[]") {
                        return Some(false);
                    }
                }
            }
            if !variadic && signature.len() == 1 && parameter.is_none() {
                let conversion = reference
                    .filter(|template| {
                        matches!(template, JavaReceiver::Parameterized { .. } | JavaReceiver::Parameter(_) | JavaReceiver::ArrayOf(_))
                            && self.java_has_method_variable(target, template)
                    })
                    .and_then(|template| {
                        let input = input.as_ref()?;
                        let (input_owner, ty) = if matches!(template, JavaReceiver::ArrayOf(_)) {
                            let (owner, component) = self.java_array_invocation_component(source, input)?;
                            (owner, format!("{component}[]"))
                        } else {
                            self.java_invocation_argument(source, input)?
                        };
                        if let JavaReceiver::Parameterized { path, .. } = template {
                            if self.java_invocation_conversion_at(
                                (input_owner, &ty, None),
                                (target, path, symbol.java_site),
                                phase > 0,
                                0,
                            ) == Some(false)
                            {
                                return Some(false);
                            }
                        }
                        // The invocation may upcast the outer type. Arguments
                        // within that projected type still match invariantly.
                        self.java_inferred_invocation_formal(
                            source, target, name, line, template, (input_owner, &ty), false,
                        ).map(|_| true)
                    });
                match conversion {
                    Some(false) => return Some(false),
                    Some(true) => continue,
                    None => {}
                }
            }
            // An invariant type argument can fix a method variable used by a later argument.
            if !variadic && signature.len() > 1 && parameter.is_none() {
                if let Some((owner, ty)) = input.as_ref().and_then(|input| {
                    self.java_invocation_argument(source, input)
                }) {
                    let conversion = match reference {
                        Some(JavaReceiver::Parameter(parameter)) => invariant_bindings.types
                            .get(parameter)
                            .and_then(|(context, bound)| self.java_invocation_conversion_at(
                                (owner, &ty, None), (*context, bound, None), phase > 0, 0,
                            ))
                            .or_else(|| {
                                // An unbounded variable appearing only as a
                                // scalar formal can accept the common reference
                                // supertype of its arguments in fixed arity.
                                let unconstrained = java.parameter_index(
                                    &symbol.name, symbol.line, symbol.java_site, parameter,
                                ).is_some()
                                    && java.type_bounds(
                                        &symbol.name, symbol.line, symbol.java_site, parameter,
                                    ).is_empty()
                                    && (0..signature.len()).all(|index| {
                                        java.reference_parameter(
                                            &symbol.name, symbol.line, symbol.java_site, index,
                                        ).is_none_or(|formal| {
                                            matches!(formal, JavaReceiver::Parameter(name) if name == parameter)
                                                || !Self::java_type_variable_matches(formal, &|name| name == parameter)
                                        })
                                    });
                                (unconstrained && ty != "?")
                                    .then_some(phase > 0 || !Self::java_primitive(&ty))
                            }),
                        Some(template @ JavaReceiver::Parameterized { path, .. }) => {
                            let erased = self.java_invocation_conversion_at(
                                (owner, &ty, None), (target, path, symbol.java_site), phase > 0, 0,
                            );
                            if erased == Some(false) {
                                return Some(false);
                            }
                            self.java_invocation_identity(owner, &ty, 0).and_then(|identity| {
                                let mut bindings = JavaResultBindings {
                                    types: invariant_bindings.types.clone(), explicit: false,
                                };
                                self.java_match_result_slot(
                                    target, template, (owner, &identity), &mut bindings, false, 0,
                                )?;
                                invariant_bindings = bindings;
                                Some(true)
                            })
                        }
                        _ => None,
                    };
                    match conversion {
                        Some(false) => return Some(false),
                        Some(true) => continue,
                        None => {}
                    }
                }
            }
            if let Some(InvocationArgument::Lambda { arity, .. }) = input {
                let java = self.files[symbol.file as usize].java.as_ref()?;
                if let Some(template) =
                    java.reference_parameter(&symbol.name, symbol.line, symbol.java_site, index)
                {
                    if let Some(inputs) = self.java_functional_arity(target, template) {
                        if inputs != *arity {
                            return Some(false);
                        }
                        continue;
                    }
                    if let Some((_, _, inputs)) = java
                        .callback_parameter(&symbol.name, symbol.line, symbol.java_site, index)
                        .and_then(|callback| {
                            self.java_source_callback_template(target, callback, Some(0), None, 0)
                        })
                    {
                        if inputs != *arity {
                            return Some(false);
                        }
                        continue;
                    }
                    if let JavaReceiver::Parameter(parameter) = template {
                        if let Some(class) = self.class_scope(target) {
                            let class = &self.syms[class as usize];
                            if java
                                .type_bound(&class.name, class.line, class.java_site, parameter)
                                .is_some_and(|bound| {
                                    self.resolve_java_type(
                                        target,
                                        self.namespace_of(target),
                                        bound,
                                        None,
                                    )
                                    .iter()
                                    .any(|class| self.syms[*class as usize].kind == "class")
                                })
                            {
                                return Some(false);
                            }
                        }
                    }
                }
                let Some(parameter) = parameter.as_deref() else {
                    certain = false;
                    continue;
                };
                let raw = parameter.split('<').next().unwrap_or(parameter);
                let receiver = JavaReceiver::Type(raw.to_owned());
                if let Some(inputs) = self.java_functional_arity(target, &receiver) {
                    if inputs != *arity {
                        return Some(false);
                    }
                    continue;
                }
                let classes = self.resolve_java_type(target, self.namespace_of(target), raw, None);
                if classes
                    .iter()
                    .any(|class| self.syms[*class as usize].kind == "class")
                    || matches!(classes.as_slice(), [class] if self.java_has_distinct_abstract_methods(*class))
                    || self.java_known_container(target, raw).is_some()
                    || self.java_lang_type(target, raw).is_some()
                {
                    return Some(false);
                }
                certain = false;
                continue;
            }
            let conversion =
                input
                    .as_ref()
                    .zip(parameter.as_deref())
                    .and_then(|(input, parameter)| {
                        if let InvocationArgument::Intersection(bounds) = input {
                            let mut uncertain = false;
                            for (bound, position) in bounds {
                                match self.java_invocation_conversion_at(
                                    (source, bound, Some(*position)),
                                    (target, parameter, symbol.java_site),
                                    phase > 0,
                                    0,
                                ) {
                                    Some(true) => return Some(true),
                                    Some(false) => {}
                                    None => uncertain = true,
                                }
                            }
                            return (!uncertain).then_some(false);
                        }
                        let Some((input_owner, input_type)) =
                            self.java_invocation_argument(source, input)
                        else {
                            let (owner, erasure) = self.java_argument_result_erasure(source, input)?;
                            if Self::java_primitive(parameter) {
                                return Some(false);
                            }
                            let formal = parameter.split('<').next().unwrap_or(parameter);
                            // Erasure can exclude unrelated formals, but it does
                            // not prove that the type arguments are compatible.
                            return (self.java_invocation_conversion_at(
                                (owner, &erasure, self.syms[owner as usize].java_site),
                                (target, formal, symbol.java_site),
                                false,
                                0,
                            ) == Some(false))
                            .then_some(false);
                        };
                        let standalone = self.java_invocation_conversion_at(
                            (input_owner, &input_type, None),
                            (target, parameter, symbol.java_site),
                            phase > 0,
                            0,
                        );
                        if standalone != Some(false) {
                            return standalone;
                        }
                        let InvocationArgument::Value(JavaReceiver::Invocation {
                            name,
                            line,
                            receiver,
                            arguments,
                            position,
                            ..
                        }) = input
                        else {
                            return standalone;
                        };
                        let candidates = self.java_invocation_targets(
                            source,
                            receiver.as_deref(),
                            name,
                            *line,
                            *arguments,
                            0,
                        );
                        let [method_id] = candidates.as_slice() else {
                            return standalone;
                        };
                        let method = &self.syms[*method_id as usize];
                        let contextual = (|| {
                            let template = self.files[method.file as usize]
                                .java
                                .as_ref()?
                                .method_result_template(
                                    &method.name,
                                    method.line,
                                    method.java_site,
                                )?;
                            if !matches!(template, JavaReceiver::Parameterized { .. })
                                || !self.java_has_method_variable(*method_id, template)
                            {
                                return None;
                            }
                            let expected = self.java_invocation_identity_at(
                                target,
                                parameter,
                                0,
                                symbol.java_site,
                            )?;
                            self.java_inferred_result_slots(
                                source,
                                *method_id,
                                (*line, name, *position),
                                template,
                                Some(&expected),
                                receiver.as_deref(),
                            )
                        })();
                        if contextual.is_some() {
                            Some(true)
                        } else {
                            standalone
                        }
                    });
            let conversion = conversion.or_else(|| {
                let java = self.files[symbol.file as usize].java.as_ref()?;
                let formal =
                    java.reference_parameter(&symbol.name, symbol.line, symbol.java_site, index)?;
                if let JavaReceiver::Parameterized { path, .. } = formal {
                    // Unbound class parameters can hide a formal's full type.
                    // Its declared erasure still rules out unrelated arguments.
                    let (owner, erasure) = self.java_argument_result_erasure(source, input.as_ref()?)?;
                    return (self.java_invocation_conversion_at(
                        (owner, &erasure, self.syms[owner as usize].java_site),
                        (target, path, symbol.java_site),
                        false,
                        0,
                    ) == Some(false))
                    .then_some(false);
                }
                let JavaReceiver::Parameter(parameter) = formal else {
                    return None;
                };
                let (context, formal) =
                    self.java_formal_class_argument(source, target, name, line, parameter)?;
                let formals = self.java_receiver_classes(context, &formal, 0);
                let [formal] = formals.as_slice() else {
                    return None;
                };
                if self.syms[*formal as usize].kind != "class" {
                    return None;
                }
                let inputs = match input.as_ref()? {
                    InvocationArgument::Type(ty) => {
                        self.java_invocation_classes(source, ty.split('<').next()?, None)
                    }
                    InvocationArgument::Value(
                        value @ (JavaReceiver::Declared { .. } | JavaReceiver::Parameterized { .. }),
                    ) => self.java_receiver_classes(source, value, 0),
                    _ => return None,
                };
                let [input] = inputs.as_slice() else {
                    return None;
                };
                // Incompatible nominal classes rule out every generic specialization.
                (self.java_class_widens(*input, *formal) == Some(false)).then_some(false)
            });
            match conversion {
                Some(false) => return Some(false),
                Some(true) => {}
                None => certain = false,
            }
        }
        certain.then_some(true)
    }

    fn java_invocation_compatible(&self, source: u32, target: u32, name: &str, line: i64) -> bool {
        let owner = &self.syms[source as usize];
        let Some(arguments) = self.files[owner.file as usize]
            .java
            .as_ref()
            .and_then(|java| {
                java.invocation_arguments(&owner.name, owner.line, owner.java_site, line, name)
            })
        else {
            return true;
        };
        (0..3).any(|phase| {
            self.java_invocation_applicability(source, target, name, line, arguments, phase)
                != Some(false)
        })
    }

    /// Strict invocation precedes boxing, which precedes expanded varargs.
    /// Unknown applicability participates in earlier phases and cannot be hidden.
    fn java_narrow_invocation_targets(
        &self,
        source: u32,
        name: &str,
        line: i64,
        targets: &mut Vec<u32>,
    ) {
        if targets.len() < 2 {
            return;
        }
        let owner = &self.syms[source as usize];
        let Some(arguments) = self.files[owner.file as usize]
            .java
            .as_ref()
            .and_then(|java| {
                java.invocation_arguments(&owner.name, owner.line, owner.java_site, line, name)
            })
        else {
            return;
        };
        self.java_narrow_targets_for_arguments(source, name, line, targets, arguments);
    }

    fn java_narrow_targets_for_arguments(
        &self,
        source: u32,
        name: &str,
        line: i64,
        targets: &mut Vec<u32>,
        arguments: &[Option<InvocationArgument>],
    ) {
        if targets.len() < 2 {
            return;
        }
        if let [Some(input)] = arguments {
            self.java_prefer_unbounded_array_overload(source, name, line, input, targets);
        }
        let Some(phase) = (0..3).find(|&phase| {
            targets.iter().any(|&target| {
                self.java_invocation_applicability(source, target, name, line, arguments, phase)
                    != Some(false)
            })
        }) else {
            return;
        };
        // Without a proven applicable candidate, an earlier unknown phase
        // cannot justify discarding a later, known applicable declaration.
        if !targets.iter().any(|&target| {
            self.java_invocation_applicability(source, target, name, line, arguments, phase)
                == Some(true)
        }) {
            return;
        }
        targets.retain(|&target| {
            self.java_invocation_applicability(source, target, name, line, arguments, phase)
                != Some(false)
        });
        // An identity conversion for every argument is at least as specific
        // as any applicable reference supertype, even when its ancestry is absent.
        let exact: Vec<_> = targets
            .iter()
            .copied()
            .filter(|&target| {
                let Some(parameters) = self.java_contextual_formals(
                    source,
                    target,
                    name,
                    line,
                    arguments.len(),
                    phase,
                ) else {
                    return false;
                };
                parameters.len() == arguments.len()
                    && arguments.iter().zip(parameters).all(|(input, parameter)| {
                        let Some((owner, input)) = input
                            .as_ref()
                            .and_then(|input| self.java_invocation_argument(source, input))
                        else {
                            return false;
                        };
                        let symbol = &self.syms[target as usize];
                        if let Some(parameter) = parameter {
                            return self.java_invocation_identity(owner, &input, 0).zip(
                                self.java_invocation_identity_at(target, &parameter, 0, symbol.java_site),
                            ).is_some_and(|(input, parameter)| input == parameter);
                        }
                        if arguments.len() != 1 {
                            return false;
                        }
                        // Matching an invariant slot proves identity with the instantiated formal.
                        let Some(java) = self.files[symbol.file as usize].java.as_ref() else {
                            return false;
                        };
                        matches!(
                            java.invocation_signature_at(&symbol.name, symbol.line, symbol.java_callable_ordinal),
                            Some(([_], false))
                        ) && java.reference_parameter(&symbol.name, symbol.line, symbol.java_site, 0)
                            .is_some_and(|template| self.java_inferred_invocation_formal(
                                source, target, name, line, template, (owner, &input), true,
                            ).is_some())
                    })
            })
            .collect();
        if !exact.is_empty() {
            *targets = exact;
        }
        let more_specific = |left: u32, right: u32| {
            if self.java_invocation_applicability(source, left, name, line, arguments, phase)
                != Some(true)
                || self.java_invocation_applicability(source, right, name, line, arguments, phase)
                    != Some(true)
            {
                return false;
            }
            let (Some(left_parameters), Some(right_parameters)) = (
                self.java_contextual_formals(source, left, name, line, arguments.len(), phase),
                self.java_contextual_formals(source, right, name, line, arguments.len(), phase),
            ) else {
                return false;
            };
            if left_parameters.len() != right_parameters.len() {
                return false;
            }
            let mut strict = false;
            for (index, (left_parameter, right_parameter)) in
                left_parameters.iter().zip(&right_parameters).enumerate()
            {
                if matches!(arguments.get(index), Some(Some(InvocationArgument::Lambda { .. })))
                    && self.java_direct_functional_subtype(left, right, index)
                {
                    strict = true;
                    continue;
                }
                let instantiate = |target: u32, parameter: &Option<String>| {
                    if let Some(parameter) = parameter {
                        return Some(parameter.clone());
                    }
                    if arguments.len() != 1 {
                        return None;
                    }
                    let (owner, input) = self.java_invocation_argument(source, arguments.get(index)?.as_ref()?)?;
                    let symbol = &self.syms[target as usize];
                    let template = self.files[symbol.file as usize].java.as_ref()?
                        .reference_parameter(&symbol.name, symbol.line, symbol.java_site, index)?;
                    self.java_inferred_invocation_formal(source, target, name, line, template, (owner, &input), false)
                };
                let (Some(lp), Some(rp)) = (instantiate(left, left_parameter), instantiate(right, right_parameter)) else {
                    return false;
                };
                let left = (left, lp.as_str(), self.syms[left as usize].java_site);
                let right = (right, rp.as_str(), self.syms[right as usize].java_site);
                if self.java_invocation_conversion_at(left, right, false, 0) != Some(true) {
                    return false;
                }
                strict |= self.java_invocation_conversion_at(right, left, false, 0) == Some(false);
            }
            strict
        };
        let candidates = targets.clone();
        targets.retain(|&target| !candidates.iter().any(|&other| more_specific(other, target)));
    }

    /// With a reference array, an unbounded T[] formal is more specific
    /// than an unbounded T formal in the same fixed-arity overload set.
    fn java_prefer_unbounded_array_overload(
        &self,
        source: u32,
        name: &str,
        line: i64,
        input: &InvocationArgument,
        targets: &mut Vec<u32>,
    ) {
        let shape = |candidate: u32| {
            let symbol = &self.syms[candidate as usize];
            let java = self.files[symbol.file as usize].java.as_ref()?;
            let key = (&symbol.name, symbol.line, symbol.java_site);
            let (formals, variadic) =
                java.invocation_signature_at(key.0, key.1, symbol.java_callable_ordinal)?;
            let [variable] = java.method_type_parameters(key.0, key.1, key.2) else {
                return None;
            };
            if formals.len() != 1 || java.type_bound(key.0, key.1, key.2, variable).is_some() {
                return None;
            }
            let array = match java.reference_parameter(key.0, key.1, key.2, 0)? {
                JavaReceiver::Parameter(parameter) if parameter == variable => variadic,
                JavaReceiver::ArrayOf(element)
                    if !variadic && matches!(element.as_ref(), JavaReceiver::Parameter(parameter) if parameter == variable) =>
                {
                    true
                }
                _ => return None,
            };
            Some((self.class_scope(candidate)?, array))
        };
        let array_owners: Vec<_> = targets.iter().filter_map(|&candidate| {
            let (owner, array) = shape(candidate)?;
            array.then_some(owner)
        }).collect();
        if array_owners.is_empty()
            || !targets.iter().any(|&candidate| {
                shape(candidate).is_some_and(|(owner, array)| !array && array_owners.contains(&owner))
            })
        {
            return;
        }
        let caller = &self.syms[source as usize];
        let Some(witnesses) = self.files[caller.file as usize].java.as_ref().and_then(|java| {
            java.invocation_witnesses(&caller.name, caller.line, caller.java_site, line, name)
        }) else {
            return;
        };
        if !witnesses.is_empty()
            || !self.java_array_invocation_component(source, input)
                .is_some_and(|(_, element)| !Self::java_primitive(&element))
        {
            return;
        }
        targets.retain(|&candidate| {
            !shape(candidate).is_some_and(|(owner, array)| !array && array_owners.contains(&owner))
        });
    }

    /// Recognize a source SAM whose parent forwards every generic slot unchanged.
    /// The overloads must use the same argument spelling in the same class.
    fn java_direct_functional_subtype(&self, left_scope: u32, right_scope: u32, index: usize) -> bool {
        let spelling = |target: u32| {
            let symbol = &self.syms[target as usize];
            let java = self.files[symbol.file as usize].java.as_ref()?;
            if !java.method_type_parameters(&symbol.name, symbol.line, symbol.java_site).is_empty() {
                return None;
            }
            java.callback_parameter_spelling(&symbol.name, symbol.line, symbol.java_site, index)
        };
        let (Some(left), Some(right)) = (spelling(left_scope), spelling(right_scope)) else {
            return false;
        };
        let (Some((left, left_arguments)), Some((right, right_arguments))) =
            (left.split_once('<'), right.split_once('<'))
        else {
            return false;
        };
        if left_arguments != right_arguments
            || self.class_scope(left_scope) != self.class_scope(right_scope)
        {
            return false;
        }
        let classes = self.java_invocation_classes(left_scope, left, None);
        let [class] = classes.as_slice() else {
            return false;
        };
        let interface = &self.syms[*class as usize];
        let Some(java) = self.files[interface.file as usize].java.as_ref() else {
            return false;
        };
        let [(JavaReceiver::Parameterized { path, arguments }, _)] =
            java.parent_receivers(interface.java_site)
        else {
            return false;
        };
        let parent = self.java_invocation_identity(*class, path, 0);
        let expected = self.java_invocation_identity(right_scope, right, 0);
        let parameters = java.method_type_parameters(
            &interface.name, interface.line, interface.java_site,
        );
        parent.is_some()
            && parent == expected
            && arguments.len() == parameters.len()
            && arguments.iter().zip(parameters).all(|(argument, parameter)| {
                matches!(argument, Some(JavaReceiver::Parameter(name)) if name == parameter)
            })
    }

    /// Explicit Java binding types narrow a receiver to its declaration
    /// scope before name-based fallback. Unknown/ambiguous types are not
    /// guessed from the one method that happens to exist elsewhere.
    fn resolve_java_parameter_call(
        &self,
        file: u32,
        source: u32,
        name: &str,
        line: i64,
    ) -> Option<Result<Resolution, DropReason>> {
        let java = self.files[file as usize].java.as_ref()?;
        let owner = &self.syms[source as usize];
        let call = java.parameter_call(&owner.name, owner.line, owner.java_site, line, name)?;
        if java
            .expression_call(&owner.name, owner.line, owner.java_site, line, name)
            .is_some_and(|call| {
                call.as_ref()
                    .is_none_or(|call| call.receiver_site.is_some())
            })
        {
            return self.resolve_java_expression_call(file, source, name, line);
        }
        let Some(call) = call else {
            if java
                .expression_call(&owner.name, owner.line, owner.java_site, line, name)
                .is_some()
            {
                return self.resolve_java_expression_call(file, source, name, line);
            }
            return Some(Err(DropReason::ReceiverUnresolved));
        };
        let resolve = |classes: Vec<u32>| -> Result<Resolution, DropReason> {
            let [class] = classes.as_slice() else {
                return Err(DropReason::ReceiverUnresolved);
            };
            let resolution = self
                .resolve_in_hierarchy(*class, source, name, false)
                .ok_or(DropReason::ReceiverUnresolved)?;
            let mut targets: Vec<u32> = resolution
                .targets
                .into_iter()
                .filter(|&candidate| {
                    let symbol = &self.syms[candidate as usize];
                    symbol.kind == "function"
                        && self.files[symbol.file as usize]
                            .java
                            .as_ref()
                            .is_some_and(|syntax| {
                                syntax.accepts_arguments_at(
                                    &symbol.name,
                                    symbol.line,
                                    symbol.java_callable_ordinal,
                                    call.arguments,
                                ) && self.java_invocation_compatible(source, candidate, name, line)
                            })
                })
                .collect();
            self.java_narrow_invocation_targets(source, name, line, &mut targets);
            match targets.len() {
                0 => Err(DropReason::ReceiverUnresolved),
                1 => Ok(Resolution::new(Confidence::Scoped, targets)),
                _ => Ok(Resolution::new(Confidence::Ambiguous, targets)),
            }
        };
        Some(resolve(self.resolve_java_type(
            source,
            self.namespace_of(source),
            &call.receiver,
            None,
        )))
    }

    fn java_nest_host(&self, mut symbol: u32) -> u32 {
        while let Some(container) = self.syms[symbol as usize].container {
            symbol = container;
        }
        symbol
    }

    fn java_subclass_of(&self, source: u32, ancestor: u32) -> bool {
        let mut enclosing = self.class_scope(source);
        while let Some(class) = enclosing {
            let mut queue = VecDeque::from([class]);
            let mut visited = HashSet::new();
            while let Some(candidate) = queue.pop_front() {
                if candidate == ancestor {
                    return true;
                }
                if visited.insert(candidate) {
                    if let Some(parents) = self.parents_of(candidate) {
                        queue.extend(parents.iter().copied());
                    }
                }
            }
            enclosing = self.syms[class as usize].container;
        }
        false
    }

    /// Member access is independent of the declaring owner's accessibility
    /// when the name is inherited through an accessible qualifying type.
    fn java_member_type_accessible(&self, source: u32, candidate: u32, at_import: bool) -> bool {
        let source_file = self.syms[source as usize].file;
        let Some(source_java) = self.files[source_file as usize].java.as_ref() else {
            return true;
        };
        let symbol = &self.syms[candidate as usize];
        let Some(java) = self.files[symbol.file as usize].java.as_ref() else {
            return true;
        };
        let Some(declaration) =
            java.type_declaration_at(&symbol.qual, symbol.line, symbol.java_site)
        else {
            return false;
        };
        if declaration.local_scope.is_some() {
            let owner = &self.syms[source as usize];
            if at_import
                || symbol.file != source_file
                || !java.type_in_scope(declaration, &owner.name, owner.line, owner.java_site, None)
            {
                return false;
            }
        }
        match declaration.access {
            TypeAccess::Public => true,
            TypeAccess::Package => source_java.package == java.package,
            TypeAccess::Private => {
                !at_import && self.java_nest_host(source) == self.java_nest_host(candidate)
            }
            TypeAccess::Protected => {
                source_java.package == java.package
                    || !at_import
                        && symbol
                            .container
                            .is_some_and(|owner| self.java_subclass_of(source, owner))
            }
        }
    }

    /// Direct names require every enclosing owner to be accessible. Private
    /// access belongs to the top-level nest, not the whole file.
    fn java_type_accessible(&self, source: u32, mut candidate: u32, at_import: bool) -> bool {
        loop {
            if !self.java_member_type_accessible(source, candidate, at_import) {
                return false;
            }
            match self.syms[candidate as usize].container {
                Some(container) => candidate = container,
                None => return true,
            }
        }
    }

    fn java_static_type(&self, candidate: u32) -> bool {
        let symbol = &self.syms[candidate as usize];
        self.files[symbol.file as usize]
            .java
            .as_ref()
            .and_then(|java| java.type_declaration_at(&symbol.qual, symbol.line, symbol.java_site))
            .is_some_and(|declaration| declaration.static_member)
    }

    /// Find member types before access filtering: a declaration hides inherited
    /// names even when the declaration is inaccessible to the calling source.
    fn java_member_types(&self, owner: u32, name: &str) -> Vec<u32> {
        let mut pending = vec![owner];
        let mut visited = HashSet::new();
        let mut dependents: HashMap<u32, Vec<u32>> = HashMap::new();
        let mut members: HashMap<u32, HashSet<u32>> = HashMap::new();
        let mut changes = VecDeque::new();
        while let Some(class) = pending.pop() {
            if !visited.insert(class) {
                continue;
            }
            let symbol = &self.syms[class as usize];
            let declared: HashSet<_> = self
                .by_qual
                .get(&join_path(&symbol.qual, &[name]))
                .into_iter()
                .flatten()
                .copied()
                .filter(|&candidate| {
                    let member = &self.syms[candidate as usize];
                    member.container == Some(class)
                        && is_container_kind(&member.kind)
                        && !self.files[member.file as usize]
                            .java
                            .as_ref()
                            .and_then(|java| {
                                java.type_declaration_at(
                                    &member.qual,
                                    member.line,
                                    member.java_site,
                                )
                            })
                            .is_some_and(|declaration| declaration.local)
                })
                .collect();
            if !declared.is_empty() {
                changes.extend(declared.iter().map(|&candidate| (class, candidate)));
                members.insert(class, declared);
                continue;
            }
            if let Some(parents) = self.parents_of(class) {
                for &parent in parents {
                    dependents.entry(parent).or_default().push(class);
                    pending.push(parent);
                }
            }
        }
        // Propagate each identity once per class. This preserves diamond and
        // package-path semantics without a depth cutoff, recursion or repeated
        // enumeration of exponentially many inheritance paths. Cycles converge.
        while let Some((parent, candidate)) = changes.pop_front() {
            let member = &self.syms[candidate as usize];
            let Some(java) = self.files[member.file as usize].java.as_ref() else {
                continue;
            };
            let Some(declaration) =
                java.type_declaration_at(&member.qual, member.line, member.java_site)
            else {
                continue;
            };
            for &child in dependents.get(&parent).into_iter().flatten() {
                let inherited_here = match declaration.access {
                    TypeAccess::Private => false,
                    TypeAccess::Package => self.files[self.syms[child as usize].file as usize]
                        .java
                        .as_ref()
                        .is_some_and(|child_java| child_java.package == java.package),
                    TypeAccess::Public | TypeAccess::Protected => true,
                };
                if inherited_here && members.entry(child).or_default().insert(candidate) {
                    changes.push_back((child, candidate));
                }
            }
        }
        let mut result: Vec<_> = members
            .remove(&owner)
            .unwrap_or_default()
            .into_iter()
            .collect();
        result.sort_unstable();
        result
    }

    /// Bind a qualified type path through inherited members, preserving the
    /// declaring identity rather than inventing a subclass-qualified symbol.
    fn java_qualified_types(
        &self,
        source: u32,
        qualified: &str,
        exclude: Option<u32>,
        at_import: bool,
        allow_local: bool,
        reference: Option<TypeReference<'_>>,
    ) -> Option<Vec<u32>> {
        let file = self.syms[source as usize].file;
        let mut prefix = qualified;
        let mut tail: Vec<&str> = Vec::new();
        loop {
            let mut declared: Vec<_> = self
                .by_qual
                .get(prefix)
                .into_iter()
                .flatten()
                .copied()
                .filter(|&candidate| {
                    let member = &self.syms[candidate as usize];
                    let local_visible = self.files[member.file as usize]
                        .java
                        .as_ref()
                        .and_then(|java| {
                            java.type_declaration_at(&member.qual, member.line, member.java_site)
                                .map(|declaration| (java, declaration))
                        })
                        .is_none_or(|(java, declaration)| {
                            (!declaration.local || allow_local && !at_import)
                                && (declaration.local_scope.is_none()
                                    || member.file == file
                                        && !at_import
                                        && java.type_in_scope(
                                            declaration,
                                            &self.syms[source as usize].name,
                                            self.syms[source as usize].line,
                                            self.syms[source as usize].java_site,
                                            reference,
                                        ))
                        });
                    local_visible
                        && is_container_kind(&self.syms[candidate as usize].kind)
                        && self.family_of(candidate) == "jvm"
                        && self.visible_from(file, candidate)
                })
                .collect();
            if !declared.is_empty() {
                // A visible block-local type hides same-named member types.
                // Descendants share their local owner's scope, so narrow the
                // owner before selecting any qualified member below it.
                let local_scope = |candidate: u32| {
                    let symbol = &self.syms[candidate as usize];
                    self.files[symbol.file as usize]
                        .java
                        .as_ref()
                        .and_then(|java| {
                            java.type_declaration_at(&symbol.qual, symbol.line, symbol.java_site)
                        })
                        .and_then(|declaration| declaration.local_scope.as_ref())
                };
                if let Some(length) = reference.and_then(|_| {
                    declared
                        .iter()
                        .filter_map(|&candidate| local_scope(candidate).map(|scope| scope.len()))
                        .min()
                }) {
                    declared.retain(|&candidate| {
                        local_scope(candidate).is_some_and(|scope| scope.len() == length)
                    });
                }
                // Declarations in this compilation unit retain their identity
                // when an attached project contains the same qualified name.
                if !at_import
                    && declared
                        .iter()
                        .any(|&candidate| self.syms[candidate as usize].file == file)
                {
                    declared.retain(|&candidate| self.syms[candidate as usize].file == file);
                }
                // Independent attached Java source roots may contain the same
                // canonical type. Prefer this compilation's root before using
                // declarations from a different registered project.
                let same_root = |candidate: u32| {
                    self.files[self.syms[candidate as usize].file as usize].root_path
                        == self.files[file as usize].root_path
                };
                if declared.iter().any(|&candidate| same_root(candidate)) {
                    declared.retain(|&candidate| same_root(candidate));
                }
                let mut classes = declared;
                classes
                    .retain(|&candidate| self.java_type_accessible(source, candidate, at_import));
                if classes.is_empty() {
                    return Some(classes);
                }
                for name in tail.iter().rev() {
                    classes = classes
                        .into_iter()
                        .flat_map(|owner| self.java_member_types(owner, name))
                        .collect();
                    if classes.is_empty() {
                        return None;
                    }
                    classes.retain(|&candidate| {
                        self.java_member_type_accessible(source, candidate, at_import)
                    });
                    if classes.is_empty() {
                        return Some(classes);
                    }
                }
                classes.retain(|&candidate| Some(candidate) != exclude);
                classes.sort_unstable();
                classes.dedup();
                return Some(classes);
            }
            let (parent, name) = prefix.rsplit_once("::")?;
            tail.push(name);
            prefix = parent;
        }
    }

    /// Java syntax name binding, shared by type references and receiver calls.
    /// An explicit external import binds even when no indexed declaration exists.
    fn resolve_java_type(
        &self,
        source: u32,
        namespace: &str,
        declared: &str,
        exclude: Option<u32>,
    ) -> Vec<u32> {
        self.resolve_java_type_at(source, namespace, declared, exclude, None)
    }

    fn resolve_java_type_at(
        &self,
        source: u32,
        namespace: &str,
        declared: &str,
        exclude: Option<u32>,
        line: Option<i64>,
    ) -> Vec<u32> {
        let head = declared.split("::").next().unwrap_or(declared);
        let owner = &self.syms[source as usize];
        if let Some(positions) = line
            .and_then(|line| {
                self.files[owner.file as usize]
                    .java
                    .as_ref()?
                    .type_positions_at(line, head, owner.java_site?)
            })
            .filter(|positions| !positions.is_empty())
        {
            // A line can contain separate lexical type sites. Bind each site
            // before unioning the row; testing every site against one local
            // scope would incorrectly fall back to a package declaration.
            let mut types: Vec<_> = positions
                .into_iter()
                .flat_map(|position| {
                    self.resolve_java_type_reference(
                        source,
                        namespace,
                        declared,
                        exclude,
                        Some(TypeReference::Position(position)),
                    )
                })
                .collect();
            types.sort_unstable();
            types.dedup();
            return types;
        }
        self.resolve_java_type_reference(
            source,
            namespace,
            declared,
            exclude,
            line.map(|line| TypeReference::Occurrences(line, head)),
        )
    }

    fn resolve_java_type_reference(
        &self,
        source: u32,
        namespace: &str,
        declared: &str,
        exclude: Option<u32>,
        reference: Option<TypeReference<'_>>,
    ) -> Vec<u32> {
        let file = self.syms[source as usize].file;
        let Some(java) = self.files[file as usize].java.as_ref() else {
            return Vec::new();
        };
        let lookup = |qualified: &str| -> Vec<u32> {
            self.java_qualified_types(source, qualified, exclude, false, false, None)
                .unwrap_or_default()
        };
        let import_lookup = |qualified: &str| -> Vec<u32> {
            self.java_qualified_types(source, qualified, exclude, true, false, None)
                .unwrap_or_default()
        };
        let (head, tail) = declared.split_once("::").unwrap_or((declared, ""));
        // A rejected type import must not regain an edge through lexical
        // inheritance. An unknown static import can instead name a method or
        // field, so absence alone cannot invalidate a lexical type.
        for (imports, static_only) in [(&java.imports, false), (&java.static_imports, true)] {
            for binding in imports {
                if binding.rsplit("::").next() != Some(head) {
                    continue;
                }
                if !lookup(binding).is_empty()
                    && !import_lookup(binding).iter().any(|&class| {
                        if static_only {
                            self.java_static_type(class)
                        } else {
                            self.syms[class as usize].qual == *binding
                        }
                    })
                {
                    return Vec::new();
                }
            }
        }
        // Enclosing/nested types shadow imports. Do not broaden named-package
        // lookup into inaccessible classes in the default package.
        let mut namespace = namespace;
        while namespace != java.package {
            if let Some(mut classes) = self.java_qualified_types(
                source,
                &join_path(namespace, &[head]),
                None,
                false,
                true,
                reference,
            ) {
                // Resolve the lexical head first. A local Leaf without Nested
                // must not borrow Nested from the hidden enclosing Leaf.
                if !tail.is_empty() {
                    for name in tail.split("::") {
                        classes = classes
                            .into_iter()
                            .flat_map(|owner| self.java_member_types(owner, name))
                            .filter(|&candidate| {
                                self.java_member_type_accessible(source, candidate, false)
                            })
                            .collect();
                    }
                }
                classes.retain(|&candidate| Some(candidate) != exclude);
                classes.sort_unstable();
                classes.dedup();
                return classes;
            }
            let Some((parent, _)) = namespace.rsplit_once("::") else {
                break;
            };
            namespace = parent;
        }
        let mut imported = Vec::new();
        let mut explicit_import = false;
        for binding in &java.imports {
            if binding.rsplit("::").next() == Some(head) {
                explicit_import = true;
                let qualified = if tail.is_empty() {
                    binding.clone()
                } else {
                    join_path(binding, &[tail])
                };
                // A single-type import requires a canonical name, unlike
                // a static import, which can name an inherited member alias.
                if import_lookup(binding)
                    .iter()
                    .any(|&class| self.syms[class as usize].qual == *binding)
                {
                    imported.extend(lookup(&qualified));
                }
            }
        }
        for binding in &java.static_imports {
            if binding.rsplit("::").next() == Some(head) {
                explicit_import = true;
                // An explicit external/invalid static import still reserves
                // its simple name; never fall back to a same-package class.
                for class in import_lookup(binding)
                    .into_iter()
                    .filter(|&class| self.java_static_type(class))
                {
                    if tail.is_empty() {
                        imported.push(class);
                    } else {
                        imported.extend(lookup(&join_path(binding, &[tail])));
                    }
                }
            }
        }
        imported.sort_unstable();
        imported.dedup();
        // An external explicit import still binds the name. Its absence
        // from this index does not make a same-package class the receiver.
        if explicit_import {
            return imported;
        }
        let classes = lookup(&join_path(&java.package, &[declared]));
        if !classes.is_empty() {
            return classes;
        }
        if declared.contains("::") {
            let classes = lookup(declared);
            if !classes.is_empty() {
                return classes;
            }
        }
        let mut on_demand = lookup(&join_path("java::lang", &[declared]));
        for binding in &java.imports {
            if let Some(package) = binding.strip_suffix("::*") {
                let binding = join_path(package, &[head]);
                if !import_lookup(&binding).is_empty() {
                    on_demand.extend(lookup(&join_path(package, &[declared])));
                }
            }
        }
        for binding in &java.static_imports {
            if let Some(owner) = binding.strip_suffix("::*") {
                let binding = join_path(owner, &[head]);
                for class in import_lookup(&binding)
                    .into_iter()
                    .filter(|&class| self.java_static_type(class))
                {
                    if tail.is_empty() {
                        on_demand.push(class);
                    } else {
                        on_demand.extend(lookup(&join_path(&binding, &[tail])));
                    }
                }
            }
        }
        on_demand.sort_unstable();
        on_demand.dedup();
        on_demand
    }

    fn resolve_java_static_call(
        &self,
        file: u32,
        source: u32,
        name: &str,
        line: i64,
    ) -> Option<Result<Resolution, DropReason>> {
        let java = self.files[file as usize].java.as_ref()?;
        let owner = &self.syms[source as usize];
        let arguments =
            java.bare_arguments(&owner.name, owner.line, owner.java_site, line, name)?;
        let explicit: Vec<&str> = java
            .static_imports
            .iter()
            .filter_map(|path| path.strip_suffix(&format!("::{name}")))
            .collect();
        let imported: Vec<&str> = if explicit.is_empty() {
            java.static_imports
                .iter()
                .filter_map(|path| path.strip_suffix("::*"))
                .collect()
        } else {
            explicit
        };
        if imported.is_empty() {
            return None;
        }
        let Some(arguments) = arguments else {
            return Some(Err(DropReason::ReceiverUnresolved));
        };
        let accepts = |target: u32| {
            let symbol = &self.syms[target as usize];
            symbol.kind == "function"
                && self.visible_from(file, target)
                && self.files[symbol.file as usize]
                    .java
                    .as_ref()
                    .is_some_and(|java| {
                        java.accepts_arguments_at(
                            &symbol.name,
                            symbol.line,
                            symbol.java_callable_ordinal,
                            arguments,
                        ) && self.java_invocation_compatible(source, target, name, line)
                    })
        };
        // Enclosing/inherited members take precedence over static imports.
        if let Some(Ok(local)) = self.resolve_java_bare_call(file, source, name, line) {
            return Some(Ok(local));
        }
        let mut targets = Vec::new();
        for path in imported {
            for class in self.resolve_java_type(source, self.namespace_of(source), path, None) {
                if let Some(found) = self.resolve_in_hierarchy(class, source, name, true) {
                    targets.extend(found.targets.into_iter().filter(|&target| accepts(target)));
                }
            }
        }
        targets.sort_unstable();
        targets.dedup();
        self.java_narrow_invocation_targets(source, name, line, &mut targets);
        // An explicit library import still binds when its class is absent
        // from the native source index. Do not borrow an unrelated method.
        Some(match targets.len() {
            0 => Err(DropReason::ReceiverUnresolved),
            1 => Ok(Resolution::new(Confidence::Import, targets)),
            _ => Ok(Resolution::new(Confidence::Ambiguous, targets)),
        })
    }

    fn resolve_java_bare_call(
        &self,
        file: u32,
        source: u32,
        name: &str,
        line: i64,
    ) -> Option<Result<Resolution, DropReason>> {
        let java = self.files[file as usize].java.as_ref()?;
        let owner = &self.syms[source as usize];
        let Some(arguments) =
            java.bare_arguments(&owner.name, owner.line, owner.java_site, line, name)?
        else {
            return Some(Err(DropReason::ReceiverUnresolved));
        };
        let mut scope = self.class_scope(source);
        while let Some(class) = scope {
            let accepts = |target| {
                let symbol = &self.syms[target as usize];
                symbol.kind == "function"
                    && self.files[symbol.file as usize]
                        .java
                        .as_ref()
                        .is_some_and(|java| {
                            java.accepts_arguments_at(
                                &symbol.name,
                                symbol.line,
                                symbol.java_callable_ordinal,
                                arguments,
                            ) && self.java_invocation_compatible(source, target, name, line)
                        })
            };
            if let Some(found) = self.walk_hierarchy_matching(class, source, name, false, accepts) {
                let mut targets = found.targets;
                self.java_narrow_invocation_targets(source, name, line, &mut targets);
                return Some(match targets.len() {
                    0 => Err(DropReason::ReceiverUnresolved),
                    1 => {
                        // Scope and arity establish the target before assigning
                        // confidence. A same-file definition remains local;
                        // inherited definitions in other files are scoped.
                        let confidence = if self.syms[targets[0] as usize].file == file {
                            Confidence::Local
                        } else {
                            Confidence::Scoped
                        };
                        Ok(Resolution::new(confidence, targets))
                    }
                    _ => Ok(Resolution::new(Confidence::Ambiguous, targets)),
                });
            }
            scope = self.syms[class as usize].container;
        }
        // Java has no globally callable functions. Ordinary type imports or
        // a unique name elsewhere do not bind an implicit receiver method.
        Some(Err(DropReason::ReceiverUnresolved))
    }

    fn java_receiver_members(
        &self,
        source: u32,
        classes: &[u32],
        name: &str,
        arguments: Option<usize>,
    ) -> Vec<u32> {
        self.java_receiver_members_matching(
            source,
            classes,
            name,
            arguments,
            arguments.is_some(),
            |_| true,
        )
    }

    fn java_receiver_members_matching(
        &self,
        source: u32,
        classes: &[u32],
        name: &str,
        arguments: Option<usize>,
        include_source: bool,
        accepts: impl Fn(u32) -> bool,
    ) -> Vec<u32> {
        let [class] = classes else {
            return Vec::new();
        };
        self.walk_hierarchy_matching(*class, source, name, include_source, |target| {
            let symbol = &self.syms[target as usize];
            symbol.kind == "function"
                && !self.files[symbol.file as usize]
                    .java
                    .as_ref()
                    .is_some_and(|java| java.anonymous_class_method(symbol.java_site))
                && arguments.is_none_or(|count| {
                    self.files[symbol.file as usize]
                        .java
                        .as_ref()
                        .is_some_and(|java| {
                            java.accepts_arguments_at(
                                &symbol.name,
                                symbol.line,
                                symbol.java_callable_ordinal,
                                count,
                            )
                        })
                })
                && accepts(target)
        })
        .map(|found| found.targets)
        .unwrap_or_default()
    }

    fn java_receiver_intersection(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        depth: usize,
    ) -> bool {
        matches!(receiver, JavaReceiver::Intersection(_))
            || self
                .java_value_receiver(source, receiver, depth + 1)
                .is_some_and(|(owner, value)| {
                    self.java_receiver_intersection(owner, &value, depth + 1)
                })
    }

    fn java_value_members_matching(
        &self,
        source: u32,
        receiver: (u32, &JavaReceiver, usize),
        classes: &[u32],
        name: &str,
        arguments: Option<usize>,
        accepts: impl Fn(u32) -> bool,
    ) -> Vec<u32> {
        let (context, value, depth) = receiver;
        if classes.len() <= 1 || !self.java_receiver_intersection(context, value, depth) {
            return self.java_receiver_members_matching(
                source,
                classes,
                name,
                arguments,
                true,
                accepts,
            );
        }
        let mut targets = classes
            .iter()
            .flat_map(|class| {
                self.java_receiver_members_matching(
                    source,
                    std::slice::from_ref(class),
                    name,
                    arguments,
                    true,
                    &accepts,
                )
            })
            .collect::<Vec<_>>();
        targets.sort_unstable();
        targets.dedup();
        targets
    }

    /// Constructors belong to their declaring class and may instantiate their
    /// own overload. Ordinary inherited-member lookup excludes that self edge.
    fn java_constructors(&self, source: u32, class: u32, arguments: Option<usize>) -> Vec<u32> {
        let owner = &self.syms[class as usize];
        let key = format!("{}::{}", owner.qual, owner.name);
        self.by_qual
            .get(&key)
            .into_iter()
            .flatten()
            .copied()
            .filter(|&target| {
                let symbol = &self.syms[target as usize];
                symbol.kind == "function"
                    && symbol.container == Some(class)
                    && self.visible_from(self.syms[source as usize].file, target)
                    && self.files[symbol.file as usize]
                        .java
                        .as_ref()
                        .is_some_and(|java| {
                            java.is_constructor(&symbol.name, symbol.line, symbol.java_site)
                                && arguments.is_none_or(|count| {
                                    java.accepts_arguments_at(
                                        &symbol.name,
                                        symbol.line,
                                        symbol.java_callable_ordinal,
                                        count,
                                    )
                                })
                        })
            })
            .collect()
    }

    /// Recover class type arguments from a selected constructor's argument types.
    fn java_diamond_arguments(
        &self, source: u32, class: u32, position: usize, line: i64,
    ) -> Option<Vec<Option<JavaReceiver>>> {
        let declaration = &self.syms[class as usize];
        let java = self.files[declaration.file as usize].java.as_ref()?;
        let parameters = java.method_type_parameters(
            &declaration.name, declaration.line, declaration.java_site,
        );
        if parameters.is_empty() {
            return None;
        }
        let caller = self.files[self.syms[source as usize].file as usize].java.as_ref()?;
        let inputs = caller.invocation_arguments_at(position)?;
        let mut constructors = self.java_constructors(source, class, Some(inputs.len()));
        constructors.retain(|&target| (0..3).any(|phase| {
            self.java_invocation_applicability(source, target, &declaration.name, line, inputs, phase)
                != Some(false)
        }));
        self.java_narrow_targets_for_arguments(source, &declaration.name, line, &mut constructors, inputs);
        let [constructor] = constructors.as_slice() else {
            return None;
        };
        let symbol = &self.syms[*constructor as usize];
        if !java.method_type_parameters(&symbol.name, symbol.line, symbol.java_site).is_empty() {
            return None;
        }
        let (_, false) = java.invocation_signature_at(
            &symbol.name, symbol.line, symbol.java_callable_ordinal,
        )? else {
            return None;
        };
        let mut bindings = JavaResultBindings { types: HashMap::new(), explicit: false };
        for (index, input) in inputs.iter().enumerate() {
            let formal = java.reference_parameter(&symbol.name, symbol.line, symbol.java_site, index)?;
            if !Self::java_type_variable_matches(formal, &|_| true) {
                continue;
            }
            let (owner, ty) = self.java_invocation_argument(source, input.as_ref()?)?;
            let ty = Self::java_boxed_type(&ty).unwrap_or(&ty);
            let identity = self.java_invocation_identity(owner, ty, 0)?;
            self.java_match_result_slot(class, formal, (owner, &identity), &mut bindings, false, 0)?;
        }
        parameters.iter().map(|name| {
            let (owner, identity) = bindings.types.get(name)?;
            let value = Self::java_receiver_from_signature(identity, 0)?;
            Some(Some(self.java_bind_result_identity(*owner, source, value, 0)))
        }).collect()
    }

    /// Prove an explicit record overload when the old literal-only guard
    /// cannot classify an argument, retaining the implicit canonical competitor.
    fn java_record_overload_proven(&self, source: u32, target: u32, name: &str, line: i64) -> bool {
        let owner = &self.syms[source as usize];
        let Some(inputs) = self.files[owner.file as usize]
            .java
            .as_ref()
            .and_then(|java| {
                java.invocation_arguments(&owner.name, owner.line, owner.java_site, line, name)
            })
        else {
            return false;
        };
        self.java_record_overload_for_arguments(source, target, name, line, inputs)
    }

    fn java_record_overload_for_arguments(
        &self,
        source: u32,
        target: u32,
        name: &str,
        line: i64,
        inputs: &[Option<InvocationArgument>],
    ) -> bool {
        let symbol = &self.syms[target as usize];
        let Some(java) = &self.files[symbol.file as usize].java else {
            return false;
        };
        let Some(canonical) = java.canonical_parameters(symbol.java_site) else {
            return false;
        };
        if canonical.len() != inputs.len() {
            return false;
        }
        (0..3).any(|phase| {
            self.java_invocation_applicability(source, target, name, line, inputs, phase)
                == Some(true)
                && inputs.iter().zip(canonical).any(|(input, parameter)| {
                    input.as_ref().and_then(|input| {
                        let (context, ty) = self.java_invocation_argument(source, input)?;
                        self.java_invocation_conversion_at(
                            (context, &ty, None),
                            (target, parameter, symbol.java_site),
                            phase > 0,
                            0,
                        )
                    }) == Some(false)
                })
        })
    }

    fn java_receiver_classes(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        depth: usize,
    ) -> Vec<u32> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return Vec::new();
        }
        if let Some((owner, value)) = self.java_value_receiver(source, receiver, depth + 1) {
            return self.java_receiver_classes(owner, &value, depth + 1);
        }
        match receiver {
            JavaReceiver::BoundType { class, .. } => vec![*class],
            JavaReceiver::UpperBound(bound) => self.java_receiver_classes(source, bound, depth + 1),
            JavaReceiver::BoundVariable { declaration, name } => self
                .java_type_parameter_receiver(*declaration, name)
                .map(|(owner, bound)| self.java_receiver_classes(owner, &bound, depth + 1))
                .unwrap_or_default(),
            JavaReceiver::Intersection(classes) => classes.clone(),
            JavaReceiver::MethodResultBound(path) => {
                self.resolve_java_type(source, self.namespace_of(source), path, None)
            }
            JavaReceiver::Declared { .. } => Vec::new(),
            JavaReceiver::Unknown
            | JavaReceiver::Identity
            | JavaReceiver::Parameter(_)
            | JavaReceiver::EnclosingThis { .. }
            | JavaReceiver::FunctionalInput { .. }
            | JavaReceiver::CallbackResult { .. }
            | JavaReceiver::Callback { .. }
            | JavaReceiver::CapturedField { .. }
            | JavaReceiver::Diamond { .. }
            | JavaReceiver::LexicalName { .. }
            | JavaReceiver::CollectedMap { .. }
            | JavaReceiver::StreamFactory { .. }
            | JavaReceiver::Conditional { .. }
            | JavaReceiver::MethodProjection { .. } => Vec::new(),
            JavaReceiver::Array(_) | JavaReceiver::ArrayOf(_) => Vec::new(),
            JavaReceiver::Field { receiver, name } => {
                let targets = self.java_field_targets(source, receiver, name, depth + 1);
                let [target] = targets.as_slice() else {
                    if !targets.is_empty() {
                        return Vec::new();
                    }
                    if let Some(path) = self.java_qualifier_path(source, receiver, depth + 1) {
                        return self.resolve_java_type(
                            source,
                            self.namespace_of(source),
                            &format!("{path}::{name}"),
                            None,
                        );
                    }
                    return Vec::new();
                };
                let symbol = &self.syms[*target as usize];
                self.files[symbol.file as usize]
                    .java
                    .as_ref()
                    .and_then(|java| {
                        java.member_receiver(&symbol.name, symbol.line, symbol.java_site)
                    })
                    .map(|receiver| self.java_receiver_classes(*target, receiver, depth + 1))
                    .unwrap_or_default()
            }
            JavaReceiver::Parameterized { path, .. } => {
                self.resolve_java_type(source, self.namespace_of(source), path, None)
            }
            JavaReceiver::Element {
                receiver,
                operation,
            } => {
                if operation == "array-index" {
                    return self.java_array_element_classes(source, receiver, depth + 1);
                }
                let kind = self.java_collection_kind(source, receiver, depth + 1);
                if operation == "iterable-element"
                    && matches!(
                        receiver.as_ref(),
                        JavaReceiver::Array(_) | JavaReceiver::ArrayOf(_)
                    )
                {
                    return self.java_array_element_classes(source, receiver, depth + 1);
                }
                if (operation == "forEachRemaining"
                    && matches!(kind.as_deref(), Some("Iterator" | "Spliterator")))
                    || (matches!(operation.as_str(), "forEach" | "iterable-element")
                    && matches!(
                        kind.as_deref(),
                        Some("List" | "Set" | "Collection" | "Iterable" | "Stream")
                    ))
                    || (kind.as_deref() == Some("Optional")
                        && matches!(operation.as_str(), "stream-element" | "optional-element"))
                    || (kind.as_deref() == Some("CompletableFuture")
                        && operation == "future-element")
                    || (kind.as_deref() == Some("Stream") && operation == "stream-element")
                {
                    self.java_element_classes(source, receiver, depth + 1)
                } else {
                    Vec::new()
                }
            }
            JavaReceiver::Type(path) => {
                self.resolve_java_type(source, self.namespace_of(source), path, None)
            }
            JavaReceiver::This => self.class_scope(source).into_iter().collect(),
            JavaReceiver::Super => self
                .class_scope(source)
                .and_then(|class| self.parents_of(class))
                .cloned()
                .unwrap_or_default(),
            JavaReceiver::Invocation {
                receiver,
                name,
                line,
                arguments,
                ..
            } => {
                let targets = if let Some(receiver) = receiver {
                    let Some((owner, value)) =
                        self.java_declared_receiver(source, receiver, depth + 1)
                    else {
                        return Vec::new();
                    };
                    let classes = self.java_receiver_classes(owner, &value, depth + 1);
                    self.java_value_members_matching(
                        source, (owner, &value, depth), &classes, name, Some(*arguments), |_| true,
                    )
                } else {
                    self.java_invocation_targets(source, None, name, *line, *arguments, depth + 1)
                };
                let mut common = None;
                for target in targets {
                    let symbol = &self.syms[target as usize];
                    let Some(java) = self.files[symbol.file as usize].java.as_ref() else {
                        return Vec::new();
                    };
                    let classes = if let Some(parameter) =
                        java.return_parameter(&symbol.name, symbol.line, symbol.java_site)
                    {
                        if java
                            .parameter_index(&symbol.name, symbol.line, symbol.java_site, parameter)
                            .is_some()
                        {
                            // A failed scalar inference is authoritative. Its
                            // erased bound cannot revive an invalid call.
                            if !self.java_scalar_witnesses(target, parameter).is_empty() {
                                return Vec::new();
                            }
                            java.type_bound(&symbol.name, symbol.line, symbol.java_site, parameter)
                                .map(|bound| {
                                    self.resolve_java_type(
                                        target,
                                        self.namespace_of(target),
                                        bound,
                                        None,
                                    )
                                })
                                .unwrap_or_default()
                        } else if let Some(class) = self.class_scope(target) {
                            let owner = &self.syms[class as usize];
                            let bound = receiver
                                .as_deref()
                                .and_then(|receiver| {
                                    java.parameter_index(
                                        &owner.name,
                                        owner.line,
                                        owner.java_site,
                                        parameter,
                                    )
                                    .map(|index| {
                                        self.java_argument_classes(
                                            source,
                                            receiver,
                                            index,
                                            depth + 1,
                                        )
                                    })
                                })
                                .unwrap_or_default();
                            if !bound.is_empty() {
                                bound
                            } else {
                                java.type_bound(&owner.name, owner.line, owner.java_site, parameter)
                                    .map(|bound| {
                                        self.resolve_java_type(
                                            target,
                                            self.namespace_of(target),
                                            bound,
                                            None,
                                        )
                                    })
                                    .unwrap_or_default()
                            }
                        } else {
                            Vec::new()
                        }
                    } else if let Some(receiver) =
                        java.return_receiver(&symbol.name, symbol.line, symbol.java_site)
                    {
                        self.java_receiver_classes(target, receiver, depth + 1)
                    } else if let Some(path) =
                        java.return_type(&symbol.name, symbol.line, symbol.java_site)
                    {
                        self.resolve_java_type(target, self.namespace_of(target), path, None)
                    } else {
                        return Vec::new();
                    };
                    if classes.len() != 1
                        || common.as_ref().is_some_and(|previous| *previous != classes)
                    {
                        return Vec::new();
                    }
                    common = Some(classes);
                }
                common.unwrap_or_default()
            }
        }
    }

    /// A qualified type is possible only while every prefix has type syntax
    /// and no value binding takes precedence.
    fn java_qualifier_path(&self, source: u32, receiver: &JavaReceiver, depth: usize) -> Option<String> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return None;
        }
        match receiver {
            JavaReceiver::Type(path) => Some(path.clone()),
            JavaReceiver::LexicalName { name, boundary } => self
                .java_field_targets(source, &JavaReceiver::Type(boundary.clone()), name, depth + 1)
                .is_empty()
                .then(|| name.clone()),
            JavaReceiver::Field { receiver, name } => {
                let prefix = self.java_qualifier_path(source, receiver, depth + 1)?;
                self.java_field_targets(
                    source,
                    &JavaReceiver::Type(prefix.clone()),
                    name,
                    depth + 1,
                )
                .is_empty()
                .then(|| format!("{prefix}::{name}"))
            }
            _ => None,
        }
    }

    fn java_collection_kind(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        depth: usize,
    ) -> Option<String> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return None;
        }
        if let Some((owner, value)) = self.java_value_receiver(source, receiver, depth + 1) {
            return self.java_collection_kind(owner, &value, depth + 1);
        }
        match receiver {
            JavaReceiver::Field { receiver, name } => {
                let targets = self.java_field_targets(source, receiver, name, depth + 1);
                let [target] = targets.as_slice() else {
                    return None;
                };
                let symbol = &self.syms[*target as usize];
                self.files[symbol.file as usize]
                    .java
                    .as_ref()
                    .and_then(|java| {
                        java.member_receiver(&symbol.name, symbol.line, symbol.java_site)
                    })
                    .and_then(|receiver| self.java_collection_kind(*target, receiver, depth + 1))
            }
            JavaReceiver::Parameterized { path, .. } => {
                if !self
                    .resolve_java_type(source, self.namespace_of(source), path, None)
                    .is_empty()
                {
                    return None;
                }
                let java = self.files[self.syms[source as usize].file as usize]
                    .java
                    .as_ref()?;
                let qualified = if path == "Map::Entry" {
                    let probe = JavaReceiver::Parameterized {
                        path: "Map".to_owned(),
                        arguments: Vec::new(),
                    };
                    if self
                        .java_collection_kind(source, &probe, depth + 1)
                        .as_deref()
                        != Some("Map")
                    {
                        return None;
                    }
                    "java::util::Map::Entry".to_owned()
                } else if path.contains("::") {
                    path.clone()
                } else if let Some(import) = java
                    .imports
                    .iter()
                    .find(|import| import.rsplit("::").next() == Some(path.as_str()))
                {
                    import.clone()
                } else {
                    let package = match path.as_str() {
                        "List" | "Collection" | "Set" | "Iterator" | "Spliterator" | "Map" | "Optional" => {
                            "java::util"
                        }
                        "HashMap" | "LinkedHashMap" | "Comparator" => "java::util",
                        "CompletableFuture" | "Future" | "ConcurrentHashMap" => "java::util::concurrent",
                        "AtomicReference" => "java::util::concurrent::atomic",
                        "Supplier" | "Function" | "Consumer" | "UnaryOperator" | "BiFunction"
                        | "BiConsumer" | "BinaryOperator" => "java::util::function",
                        "Stream" => "java::util::stream",
                        "Constructor" => "java::lang::reflect",
                        "Iterable" | "Class" => "java::lang",
                        _ => return None,
                    };
                    if java
                        .imports
                        .iter()
                        .filter(|import| import.ends_with("::*"))
                        .any(|import| {
                            !matches!(
                                import.as_str(),
                                "java::util::*"
                                    | "java::util::concurrent::*"
                                    | "java::util::concurrent::atomic::*"
                                    | "java::util::function::*"
                                    | "java::util::stream::*"
                                    | "java::lang::reflect::*"
                                    | "java::lang::*"
                            )
                        })
                    {
                        return None;
                    }
                    if package != "java::lang"
                        && !java
                            .imports
                            .iter()
                            .any(|import| import == &format!("{package}::*"))
                    {
                        return None;
                    }
                    format!("{package}::{path}")
                };
                matches!(
                    qualified.as_str(),
                    "java::util::List"
                        | "java::util::Collection"
                        | "java::util::Set"
                        | "java::lang::Iterable"
                        | "java::lang::Class"
                        | "java::lang::reflect::Constructor"
                        | "java::util::Iterator"
                        | "java::util::Spliterator"
                        | "java::util::Map"
                        | "java::util::HashMap"
                        | "java::util::LinkedHashMap"
                        | "java::util::concurrent::ConcurrentHashMap"
                        | "java::util::Optional"
                        | "java::util::Comparator"
                        | "java::util::stream::Stream"
                        | "java::util::concurrent::CompletableFuture"
                        | "java::util::concurrent::Future"
                        | "java::util::concurrent::atomic::AtomicReference"
                        | "java::util::Map::Entry"
                        | "java::util::function::Supplier"
                        | "java::util::function::Function"
                        | "java::util::function::Consumer"
                        | "java::util::function::UnaryOperator"
                        | "java::util::function::BiFunction"
                        | "java::util::function::BiConsumer"
                        | "java::util::function::BinaryOperator"
                )
                .then(|| qualified.rsplit("::").next().unwrap_or_default().to_owned())
            }
            JavaReceiver::Invocation {
                receiver,
                name,
                arguments,
                first_argument,
                ..
            } => {
                if name == "stream"
                    && *arguments == 1
                    && receiver
                        .as_deref()
                        .is_some_and(|receiver| self.java_is_arrays(source, receiver))
                    && first_argument.is_some()
                {
                    return Some("Stream".to_owned());
                }
                if let Some(receiver) = receiver {
                    let kind = self.java_collection_kind(source, receiver, depth + 1);
                    if name == "stream"
                        && *arguments == 0
                        && matches!(kind.as_deref(), Some("List" | "Set" | "Collection"))
                    {
                        return Some("Stream".to_owned());
                    }
                    if matches!(kind.as_deref(), Some("List" | "Set" | "Collection"))
                        && name == "iterator"
                        && *arguments == 0
                    {
                        return Some("Iterator".to_owned());
                    }
                    if kind.as_deref() == Some("Stream") && *arguments == 0 {
                        if matches!(name.as_str(), "findFirst" | "findAny") {
                            return Some("Optional".to_owned());
                        }
                        if name == "toList" {
                            return Some("List".to_owned());
                        }
                    }
                    if Self::java_map_container(kind.as_deref())
                        && *arguments == 0
                        && matches!(name.as_str(), "values" | "keySet")
                    {
                        return Some("Collection".to_owned());
                    }
                    if kind.as_deref() == Some("Stream")
                        && matches!(
                            name.as_str(),
                            "filter" | "peek" | "sorted" | "limit" | "skip" | "distinct"
                        )
                    {
                        return kind;
                    }
                }
                None
            }
            _ => None,
        }
    }

    fn java_map_container(kind: Option<&str>) -> bool {
        matches!(kind, Some("Map" | "HashMap" | "LinkedHashMap" | "ConcurrentHashMap"))
    }

    fn java_inherited_collection_element(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        operation: &str,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return None;
        }
        let (context, value) = self.java_declared_receiver(source, receiver, depth + 1)?;
        let classes = self.java_receiver_classes(context, &value, depth + 1);
        let [class] = classes.as_slice() else {
            return None;
        };
        let (kinds, arity, slot): (&[&str], _, _) = match operation {
            "get" => (&["List"], 1, 0),
            "getFirst" | "getLast" => (&["List"], 0, 0),
            "next" => (&["Iterator"], 0, 0),
            "forEachRemaining" => (&["Iterator", "Spliterator"], 1, 0),
            "map-key" | "map-value" => (
                &["Map", "HashMap", "LinkedHashMap", "ConcurrentHashMap"],
                1,
                usize::from(operation == "map-value"),
            ),
            "computeIfAbsent" => (&["Map", "HashMap", "LinkedHashMap", "ConcurrentHashMap"], 2, 1),
            _ => (&["List", "Set", "Collection", "Iterable"], 1, 0),
        };
        // An authored member may have a different signature or result type.
        let member = if matches!(operation, "map-key" | "map-value") {
            "forEach"
        } else {
            operation
        };
        if self
            .java_receiver_members_matching(source, &classes, member, Some(arity), true, |_| true)
            .into_iter()
            .any(|target| {
                if operation != "forEach" {
                    return true;
                }
                let symbol = &self.syms[target as usize];
                let callback = self.files[symbol.file as usize].java.as_ref().and_then(|java| {
                    java.callback_parameter(&symbol.name, symbol.line, symbol.java_site, 0)
                });
                let Some(callback) = callback else {
                    return true;
                };
                let forwarded = self.java_forwarded_function_callback(target, callback);
                let callback = forwarded.as_ref().unwrap_or(callback);
                let inputs = self.java_functional_arity(target, callback).or_else(|| {
                    self.java_source_callback_template(target, callback, Some(0), None, depth + 1)
                        .map(|(_, _, inputs)| inputs)
                });
                // A proven different SAM arity cannot shadow Iterable.forEach.
                inputs.is_none_or(|inputs| inputs == 1)
            })
        {
            return None;
        }
        let mut pending = vec![(*class, context, value)];
        let mut visited = HashMap::new();
        let mut element: Option<(u32, JavaReceiver)> = None;
        while let Some((class, context, value)) = pending.pop() {
            if let Some(previous) = visited.get(&class) {
                if !Self::java_same_projection(previous, &(context, value)) {
                    return None;
                }
                continue;
            }
            if visited.len() >= 128 {
                return None;
            }
            let symbol = &self.syms[class as usize];
            let java = self.files[symbol.file as usize].java.as_ref()?;
            for (template, site) in java.parent_receivers(symbol.java_site) {
                let parents = self.resolve_java_type_reference(
                    class,
                    self.namespace_of(class),
                    &site.path,
                    Some(class),
                    Some(TypeReference::Position(site.position)),
                );
                let parent = match parents.as_slice() {
                    [parent] if self.parents_of(class).is_some_and(|known| known.contains(parent)) => {
                        Some(*parent)
                    }
                    _ => None,
                };
                let indexed_library_parent = parent.is_some_and(|parent| {
                    let symbol = &self.syms[parent as usize];
                    let file = &self.files[symbol.file as usize];
                    !file.root_path.is_empty()
                        && matches!(
                            symbol.qual.as_str(),
                            "java::util::List" | "java::util::Set" | "java::util::Collection"
                                | "java::lang::Iterable" | "java::util::Iterator" | "java::util::Spliterator"
                                | "java::util::Map" | "java::util::HashMap" | "java::util::LinkedHashMap"
                                | "java::util::concurrent::ConcurrentHashMap"
                        )
                        && symbol.qual.rsplit("::").next().is_some_and(|kind| kinds.contains(&kind))
                        && Path::new(&file.path).ends_with(format!("{}.java", symbol.qual.replace("::", "/")))
                });
                if indexed_library_parent
                    || self.java_collection_kind(class, template, depth + 1).as_deref()
                        .is_some_and(|kind| kinds.contains(&kind))
                {
                    let JavaReceiver::Parameterized { arguments, .. } = template else {
                        return None;
                    };
                    let input = arguments.get(slot)?.as_ref()?;
                    let (owner, projected) =
                        self.java_class_projection(context, &value, class, class, input, depth + 1)?;
                    let projected = (owner, self.java_qualified_receiver(owner, &projected, depth + 1));
                    if let Some(previous) = &element {
                        if !Self::java_same_projection(previous, &projected) {
                            return None;
                        }
                    }
                    element = Some(projected);
                    continue;
                }
                let Some(parent) = parent else {
                    continue;
                };
                let (owner, projected) = self.java_class_projection(
                    context, &value, class, class, template, depth + 1,
                )?;
                let arguments = match projected {
                    JavaReceiver::Parameterized { arguments, .. } => Some(
                        arguments
                            .into_iter()
                            .map(|argument| {
                                argument.map(|input| {
                                    self.java_bind_receiver_site(owner, &input, site, depth + 1)
                                })
                            })
                            .collect(),
                    ),
                    JavaReceiver::Type(_) => None,
                    _ => continue,
                };
                pending.push((
                    parent,
                    owner,
                    JavaReceiver::BoundType {
                        class: parent,
                        arguments,
                    },
                ));
            }
            visited.insert(class, (context, value));
        }
        element
    }

    fn java_invocation_targets(
        &self,
        source: u32,
        receiver: Option<&JavaReceiver>,
        name: &str,
        line: i64,
        arguments: usize,
        depth: usize,
    ) -> Vec<u32> {
        // A bare producer at the start of a fluent chain shares the receiver's
        // resolution budget with the explicit invocations above it.
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return Vec::new();
        }
        if let Some(receiver) = receiver {
            let classes = self.java_receiver_classes(source, receiver, depth + 1);
            let mut targets = self.java_value_members_matching(
                source,
                (source, receiver, depth),
                &classes,
                name,
                Some(arguments),
                |target| self.java_invocation_compatible(source, target, name, line),
            );
            self.java_narrow_invocation_targets(source, name, line, &mut targets);
            targets
        } else {
            let file = self.syms[source as usize].file;
            self.resolve_java_static_call(file, source, name, line)
                .or_else(|| self.resolve_java_bare_call(file, source, name, line))
                .and_then(Result::ok)
                .map(|found| found.targets)
                .unwrap_or_default()
        }
    }

    fn java_element_classes(&self, source: u32, receiver: &JavaReceiver, depth: usize) -> Vec<u32> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return Vec::new();
        }
        if let Some((owner, value)) = self.java_value_receiver(source, receiver, depth + 1) {
            return self.java_element_classes(owner, &value, depth + 1);
        }
        match receiver {
            JavaReceiver::Field { receiver, name } => {
                let targets = self.java_field_targets(source, receiver, name, depth + 1);
                let [target] = targets.as_slice() else {
                    return Vec::new();
                };
                let symbol = &self.syms[*target as usize];
                self.files[symbol.file as usize]
                    .java
                    .as_ref()
                    .and_then(|java| {
                        java.member_receiver(&symbol.name, symbol.line, symbol.java_site)
                    })
                    .map(|receiver| self.java_element_classes(*target, receiver, depth + 1))
                    .unwrap_or_default()
            }
            JavaReceiver::Parameterized { arguments, .. } => {
                let Some(kind) = self.java_collection_kind(source, receiver, depth + 1) else {
                    return Vec::new();
                };
                let index = usize::from(matches!(kind.as_str(), "Map" | "Function" | "Entry"));
                arguments
                    .get(index)
                    .and_then(Option::as_ref)
                    .map(|argument| self.java_receiver_classes(source, argument, depth + 1))
                    .unwrap_or_default()
            }
            JavaReceiver::Invocation {
                receiver,
                name,
                arguments,
                first_argument,
                ..
            } => {
                if name == "stream"
                    && *arguments == 1
                    && receiver
                        .as_deref()
                        .is_some_and(|receiver| self.java_is_arrays(source, receiver))
                {
                    return first_argument
                        .as_deref()
                        .map(|argument| {
                            self.java_array_element_classes(source, argument, depth + 1)
                        })
                        .unwrap_or_default();
                }
                if let Some(receiver) = receiver {
                    if self
                        .java_collection_kind(source, receiver, depth + 1)
                        .as_deref()
                        == Some("Map")
                        && name == "values"
                        && *arguments == 0
                    {
                        return self.java_element_classes(source, receiver, depth + 1);
                    }
                    if self
                        .java_collection_kind(source, receiver, depth + 1)
                        .is_some()
                        && matches!(
                            name.as_str(),
                            "stream"
                                | "filter"
                                | "peek"
                                | "sorted"
                                | "limit"
                                | "skip"
                                | "distinct"
                                | "findFirst"
                                | "findAny"
                                | "toList"
                                | "iterator"
                        )
                    {
                        return self.java_element_classes(source, receiver, depth + 1);
                    }
                }
                Vec::new()
            }
            _ => Vec::new(),
        }
    }

    fn java_is_arrays(&self, source: u32, receiver: &JavaReceiver) -> bool {
        self.java_is_factory(source, receiver, "java::util::Arrays")
    }

    /// Comparator.comparing(Type::key) uses the unbound receiver as its
    /// element type when the selected key method and its bound are known.
    fn java_comparing_element(
        &self,
        source: u32,
        line: i64,
        position: usize,
        arguments: usize,
    ) -> Option<JavaReceiver> {
        let caller = &self.syms[source as usize];
        let java = self.files[caller.file as usize].java.as_ref()?;
        if let Some([element, _]) = java.invocation_witnesses(
            &caller.name, caller.line, caller.java_site, line, "comparing",
        ) {
            return Self::java_receiver_from_signature(element, 0);
        }
        if arguments != 1 {
            return None;
        }
        let [Some(InvocationArgument::MethodReference(FunctionalResult::MethodReference {
            name,
            line,
        }))] = java.invocation_arguments_at(position)?
        else {
            return None;
        };
        let [reference] =
            java.expression_variants(&caller.name, caller.line, caller.java_site, *line, name)
        else {
            return None;
        };
        if reference.arguments.is_some()
            || self.java_qualifier_path(source, &reference.receiver, 0).as_deref()
                != reference.qualifier_type.as_deref()
            || reference.qualifier_type.is_none()
        {
            return None;
        }
        let resolution = self
            .resolve_java_expression_call(caller.file, source, name, *line)?
            .ok()?;
        let [target] = resolution.targets.as_slice() else {
            return None;
        };
        if !resolution.confidence.is_resolved() {
            return None;
        }
        let key = &self.syms[*target as usize];
        let declaration = self.files[key.file as usize].java.as_ref()?;
        if declaration.is_static_method(&key.name, key.line, key.java_site)
            || !declaration.accepts_arguments_at(&key.name, key.line, key.java_callable_ordinal, 0)
        {
            return None;
        }
        let result = declaration.return_type(&key.name, key.line, key.java_site)?;
        let result =
            self.java_invocation_identity(*target, Self::java_boxed_type(result).unwrap_or(result), 0)?;
        if !self.java_self_comparable((*target, &result)) {
            return None;
        }
        let classes = self.java_receiver_classes(source, &reference.receiver, 0);
        let [class] = classes.as_slice() else {
            return None;
        };
        let (context, element) = self.java_declared_receiver(source, &reference.receiver, 0)?;
        Some(self.java_bind_result_identity(context, *class, element, 0))
    }

    fn java_is_factory(&self, source: u32, receiver: &JavaReceiver, qualified: &str) -> bool {
        let Some((source, receiver)) = self.java_declared_receiver(source, receiver, 0) else {
            return false;
        };
        let JavaReceiver::Type(path) = &receiver else {
            return false;
        };
        if !self
            .resolve_java_type(source, self.namespace_of(source), path, None)
            .is_empty()
        {
            return false;
        }
        let short = qualified.rsplit("::").next().unwrap_or_default();
        let wildcard = format!(
            "{}::*",
            qualified.rsplit_once("::").map_or("", |(head, _)| head)
        );
        path == qualified
            || (path == short
                && self.files[self.syms[source as usize].file as usize]
                    .java
                    .as_ref()
                    .is_some_and(|java| {
                        java.imports.iter().any(|import| import == qualified)
                            || (java.imports.iter().any(|import| import == &wildcard)
                                && !java.imports.iter().any(|import| {
                                    import.rsplit("::").next() == Some(short)
                                        || (import.ends_with("::*")
                                            && !import.starts_with("java::"))
                                }))
                    }))
    }

    fn java_is_mockito_verify(
        &self,
        source: u32,
        receiver: Option<&JavaReceiver>,
        depth: usize,
    ) -> bool {
        self.java_is_mockito_static(source, receiver, "verify")
            || receiver.is_some_and(|receiver| {
                self.java_value_receiver(source, receiver, depth + 1)
                    .and_then(|(owner, value)| self.java_declared_receiver(owner, &value, depth + 1))
                    .and_then(|(owner, value)| match value {
                        JavaReceiver::Type(path) => self.java_invocation_identity(owner, &path, 0),
                        JavaReceiver::BoundType { class, arguments: None } => {
                            Some(self.syms[class as usize].qual.clone())
                        }
                        _ => None,
                    })
                    .as_deref() == Some("org::mockito::InOrder")
            })
    }

    fn java_is_mockito_static(
        &self,
        source: u32,
        receiver: Option<&JavaReceiver>,
        name: &str,
    ) -> bool {
        self.java_is_external_static(source, receiver, "org::mockito::Mockito", name)
    }

    fn java_is_external_static(
        &self,
        source: u32,
        receiver: Option<&JavaReceiver>,
        class: &str,
        name: &str,
    ) -> bool {
        if let Some(receiver) = receiver {
            return self.java_is_factory(source, receiver, class)
                || (self.java_qualifier_path(source, receiver, 0).as_deref() == Some(class)
                    && self
                        .resolve_java_type(source, self.namespace_of(source), class, None)
                        .is_empty());
        }
        let file = self.syms[source as usize].file;
        let Some(java) = &self.files[file as usize].java else {
            return false;
        };
        let suffix = format!("::{name}");
        let import = format!("{class}{suffix}");
        let mut imports = java
            .static_imports
            .iter()
            .filter(|name| name.ends_with(&suffix));
        imports.next() == Some(&import)
            && imports.next().is_none()
            && self.resolve_in_class_scope(source, name).is_none()
            && self
                .resolve_java_type(source, self.namespace_of(source), class, None)
                .is_empty()
    }

    fn java_hierarchy_is_known(&self, class: u32) -> bool {
        self.java_hierarchy_is_known_with_root(class, None)
    }

    fn java_hierarchy_is_known_with_root(&self, class: u32, external_root: Option<&str>) -> bool {
        let mut pending = vec![class];
        let mut visited = HashSet::new();
        while let Some(class) = pending.pop() {
            if !visited.insert(class) {
                continue;
            }
            if visited.len() > 1024 {
                return false;
            }
            let symbol = &self.syms[class as usize];
            let Some(parents) = self.files[symbol.file as usize]
                .java
                .as_ref()
                .and_then(|java| java.parent_types_at(symbol.java_site))
            else {
                return false;
            };
            for parent in parents {
                match self
                    .resolve_java_type(class, self.namespace_of(class), parent, None)
                    .as_slice()
                {
                    [parent] => pending.push(*parent),
                    [] if self.java_lang_type(class, parent).is_some_and(|path| {
                        path == "java::lang::Object" || external_root == Some(path.as_str())
                    }) => {}
                    _ => return false,
                }
            }
        }
        true
    }

    fn java_field_targets(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        name: &str,
        depth: usize,
    ) -> Vec<u32> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return Vec::new();
        }
        let classes = self.java_receiver_classes(source, receiver, depth + 1);
        let [class] = classes.as_slice() else {
            return Vec::new();
        };
        self.resolve_in_hierarchy(*class, source, name, false)
            .map(|found| {
                found
                    .targets
                    .into_iter()
                    .filter(|&target| {
                        matches!(
                            self.syms[target as usize].kind.as_str(),
                            "property" | "constant"
                        )
                    })
                    .collect()
            })
            .unwrap_or_default()
    }

    fn java_imported_enum_receiver(&self, source: u32, name: &str) -> Option<u32> {
        let file = self.syms[source as usize].file;
        let java = self.files[file as usize].java.as_ref()?;
        let mut owners = java.static_imports.iter().filter_map(|path| {
            let (owner, member) = path.rsplit_once("::")?;
            (member == name).then_some(owner)
        });
        let imported = owners.next()?;
        if owners.any(|owner| owner != imported) {
            return None;
        }
        let classes = self.resolve_java_type(source, self.namespace_of(source), imported, None);
        let [class] = classes.as_slice() else {
            return None;
        };
        if self.syms[*class as usize].kind != "enum" {
            return None;
        }
        let receiver = JavaReceiver::BoundType { class: *class, arguments: None };
        let fields = self.java_field_targets(source, &receiver, name, 0);
        let [field] = fields.as_slice() else {
            return None;
        };
        let symbol = &self.syms[*field as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let ty = java.member_receiver(&symbol.name, symbol.line, symbol.java_site)?;
        (symbol.kind == "constant"
            && self.class_scope(*field) == Some(*class)
            && self.java_receiver_classes(*field, ty, 0).as_slice() == [*class])
            .then_some(*class)
    }

    fn java_argument_classes(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        index: usize,
        depth: usize,
    ) -> Vec<u32> {
        self.java_argument_receiver(source, receiver, index, depth + 1)
            .map(|(owner, argument)| self.java_receiver_classes(owner, &argument, depth + 1))
            .unwrap_or_default()
    }

    fn java_receiver_site_owner(&self, source: u32, site: &ReceiverTypeSite) -> Option<u32> {
        let file = self.syms[source as usize].file;
        let mut owners = self
            .by_short
            .get(&site.owner)?
            .iter()
            .copied()
            .filter(|&candidate| {
                let symbol = &self.syms[candidate as usize];
                symbol.file == file
                    && symbol.line == site.owner_line
                    && symbol.java_site == Some(site.owner_site)
                    && match site.owner_ordinal {
                        Some(ordinal) => {
                            symbol.kind == "function" && symbol.java_callable_ordinal == ordinal
                        }
                        None => is_container_kind(&symbol.kind),
                    }
            });
        let owner = owners.next()?;
        owners.next().is_none().then_some(owner)
    }

    /// Bind every nominal component before projecting a chained result. Generic
    /// arguments belong to the variable's declaration, even inside captures.
    fn java_bind_receiver_site(
        &self,
        owner: u32,
        receiver: &JavaReceiver,
        site: &ReceiverTypeSite,
        depth: usize,
    ) -> JavaReceiver {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return JavaReceiver::Unknown;
        }
        let (path, arguments) = match receiver {
            JavaReceiver::UpperBound(bound) => {
                return JavaReceiver::UpperBound(Box::new(self.java_bind_receiver_site(
                    owner, bound, site, depth + 1,
                )));
            }
            JavaReceiver::Parameter(name) => {
                let declaration = &self.syms[owner as usize];
                let Some(java) = self.files[declaration.file as usize].java.as_ref() else {
                    return receiver.clone();
                };
                if java
                    .parameter_index(&declaration.name, declaration.line, declaration.java_site, name)
                    .is_some()
                {
                    return JavaReceiver::BoundVariable {
                        declaration: owner,
                        name: name.clone(),
                    };
                }
                return receiver.clone();
            }
            JavaReceiver::ArrayOf(element) => {
                return JavaReceiver::ArrayOf(Box::new(self.java_bind_receiver_site(
                    owner,
                    element,
                    site,
                    depth + 1,
                )));
            }
            JavaReceiver::Type(path) if Self::java_primitive(path) => return receiver.clone(),
            JavaReceiver::Type(path) => (path, None),
            JavaReceiver::Parameterized { path, arguments } => (path, Some(arguments)),
            _ => return receiver.clone(),
        };
        let classes = self.resolve_java_type_reference(
            owner,
            self.namespace_of(owner),
            path,
            None,
            Some(TypeReference::Position(site.position)),
        );
        let arguments = arguments.map(|arguments| {
            arguments
                .iter()
                .map(|argument| {
                    argument.as_ref().map(|argument| {
                        self.java_bind_receiver_site(owner, argument, site, depth + 1)
                    })
                })
                .collect()
        });
        if let [class] = classes.as_slice() {
            // Qualified nonlocal names retain the existing generic machinery.
            // Local and default-package names need the resolved identity: a
            // later lexical declaration can shadow even their canonical name.
            let symbol = &self.syms[*class as usize];
            let local = self.files[symbol.file as usize]
                .java
                .as_ref()
                .and_then(|java| {
                    java.type_declaration_at(&symbol.qual, symbol.line, symbol.java_site)
                })
                .is_some_and(|declaration| declaration.local_scope.is_some());
            return if local || !symbol.qual.contains("::") {
                JavaReceiver::BoundType {
                    class: *class,
                    arguments,
                }
            } else if let Some(arguments) = arguments {
                JavaReceiver::Parameterized {
                    path: symbol.qual.clone(),
                    arguments,
                }
            } else {
                JavaReceiver::Type(symbol.qual.clone())
            };
        }
        if !classes.is_empty() {
            return JavaReceiver::Unknown;
        }
        if let Some(arguments) = arguments {
            // External containers have no native declaration. Resolve the import
            // spelling now so a later local type cannot change JDK projection.
            let Some(java) = self.files[self.syms[owner as usize].file as usize]
                .java
                .as_ref()
            else {
                return JavaReceiver::Unknown;
            };
            let qualified = if path.contains("::") {
                Some(path.clone())
            } else if let Some(import) = java
                .imports
                .iter()
                .find(|import| import.rsplit("::").next() == Some(path))
            {
                Some(import.clone())
            } else {
                // Retain the existing conservative guard for unindexed imports:
                // an unknown wildcard could also provide this container name.
                if java
                    .imports
                    .iter()
                    .filter_map(|import| import.strip_suffix("::*"))
                    .any(|package| {
                        !matches!(
                            package,
                            "java::util"
                                | "java::util::concurrent"
                                | "java::util::concurrent::atomic"
                                | "java::util::function"
                                | "java::util::stream"
                                | "java::lang"
                        )
                    })
                {
                    return JavaReceiver::Unknown;
                }
                let mut candidates: Vec<_> = java
                    .imports
                    .iter()
                    .filter_map(|import| import.strip_suffix("::*"))
                    .chain(std::iter::once("java::lang"))
                    .map(|package| format!("{package}::{path}"))
                    .filter(|qualified| {
                        self.java_collection_kind(
                            owner,
                            &JavaReceiver::Parameterized {
                                path: qualified.clone(),
                                arguments: Vec::new(),
                            },
                            depth + 1,
                        )
                        .is_some()
                    })
                    .collect();
                candidates.sort();
                candidates.dedup();
                (candidates.len() == 1).then(|| candidates.remove(0))
            };
            return qualified
                .map(|path| JavaReceiver::Parameterized { path, arguments })
                .unwrap_or(JavaReceiver::Unknown);
        }
        // An absent library declaration still has an explicit import identity.
        // Do not re-enter lexical lookup here: a later local type can share the
        // spelling, and a wildcard alone cannot prove an external identity.
        let Some(java) = self.files[self.syms[owner as usize].file as usize]
            .java
            .as_ref()
        else {
            return JavaReceiver::Unknown;
        };
        let (head, suffix) = path.split_once("::").unwrap_or((path, ""));
        let imports: Vec<_> = java
            .imports
            .iter()
            .filter(|import| import.rsplit("::").next() == Some(head))
            .collect();
        let external = if let [import] = imports.as_slice() {
            Some(if suffix.is_empty() {
                (*import).clone()
            } else {
                format!("{import}::{suffix}")
            })
        } else if !imports.is_empty() {
            None
        } else if path.contains("::") && head.chars().next().is_some_and(char::is_lowercase) {
            Some(path.clone())
        } else {
            self.java_lang_type(owner, path)
        };
        external
            .map(JavaReceiver::Type)
            .unwrap_or(JavaReceiver::Unknown)
    }

    /// Retain nested generic arguments and their declaring namespace across
    /// member results. Erasing an outer container loses callback element types.
    fn java_value_receiver(
        &self,
        source: u32,
        value: &JavaReceiver,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return None;
        }
        let key = (source, value.clone(), depth);
        if let Some(found) = JAVA_VALUE_CACHE.with(|cache| cache.borrow().get(&key).cloned()) {
            return found;
        }
        let result = self.java_value_receiver_uncached(source, value, depth);
        JAVA_VALUE_CACHE.with(|cache| cache.borrow_mut().insert(key, result.clone()));
        result
    }

    /// Preserve the shared nominal result when overloads disagree on type arguments.
    fn java_common_return_class(&self, targets: &[u32]) -> Option<JavaReceiver> {
        let mut common = None;
        for &target in targets {
            let symbol = &self.syms[target as usize];
            let java = self.files[symbol.file as usize].java.as_ref()?;
            let path = match java.return_receiver(&symbol.name, symbol.line, symbol.java_site) {
                Some(JavaReceiver::Type(path) | JavaReceiver::Parameterized { path, .. }) => path,
                Some(_) => return None,
                None => java.return_type(&symbol.name, symbol.line, symbol.java_site)?,
            };
            let classes = self.resolve_java_type(target, self.namespace_of(target), path, None);
            let [class] = classes.as_slice() else {
                return None;
            };
            if common.replace(*class).is_some_and(|previous| previous != *class) {
                return None;
            }
        }
        common.map(|class| JavaReceiver::BoundType {
            class,
            arguments: None,
        })
    }

    fn java_enclosing_argument_type(
        &self,
        source: u32,
        invocation: &JavaReceiver,
        index: usize,
        constructor: bool,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        let JavaReceiver::Invocation {
            receiver,
            name,
            line,
            arguments,
            ..
        } = invocation else {
            return None;
        };
        let targets = if constructor {
            let receiver = receiver.as_deref()?;
            let classes = self.java_receiver_classes(source, receiver, depth + 1);
            let [class] = classes.as_slice() else { return None; };
            let mut targets = self.java_constructors(source, *class, Some(*arguments));
            if targets.is_empty() {
                let symbol = &self.syms[*class as usize];
                let formal = self.files[symbol.file as usize]
                    .java
                    .as_ref()?
                    .canonical_component_receiver(symbol.java_site, *arguments, index)?;
                return self.java_class_projection(
                    source, receiver, *class, *class, formal, depth + 1,
                );
            }
            if matches!(receiver, JavaReceiver::This | JavaReceiver::Super) {
                targets.retain(|&target| self.java_invocation_compatible(source, target, name, *line));
                self.java_narrow_invocation_targets(source, name, *line, &mut targets);
            }
            targets
        } else {
            self.java_invocation_targets(
                source, receiver.as_deref(), name, *line, *arguments, depth + 1,
            )
        };
        let [target] = targets.as_slice() else {
            return None;
        };
        let symbol = &self.syms[*target as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let (formals, variadic) = java.invocation_signature_at(
            &symbol.name,
            symbol.line,
            symbol.java_callable_ordinal,
        )?;
        if variadic || formals.len() != *arguments {
            return None;
        }
        let formal = java.reference_parameter(&symbol.name, symbol.line, symbol.java_site, index)?;
        if Self::java_type_variable_matches(formal, &|_| true) {
            self.java_member_projection(
                source,
                receiver.as_deref().unwrap_or(&JavaReceiver::This),
                *target,
                formal,
                depth + 1,
            )
        } else {
            Some((
                *target,
                self.java_qualified_receiver(*target, formal, depth + 1),
            ))
        }
    }

    fn java_contextual_diamond_receiver(
        &self,
        class: u32,
        scope: u32,
        expected: &JavaReceiver,
        depth: usize,
    ) -> Option<JavaReceiver> {
        let classes = self.java_receiver_classes(scope, expected, depth + 1);
        let [ancestor] = classes.as_slice() else {
            return None;
        };
        if *ancestor == class {
            return Some(self.java_qualified_receiver(scope, expected, depth + 1));
        }
        let (scope, expected) = self.java_declared_receiver(scope, expected, depth + 1)?;
        let arguments = match expected {
            JavaReceiver::Parameterized { arguments, .. }
            | JavaReceiver::BoundType { arguments: Some(arguments), .. } => arguments,
            _ => return None,
        };
        let symbol = &self.syms[class as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let slots = java.method_type_parameters(&symbol.name, symbol.line, symbol.java_site);
        // Follow the same inheritance path as receiver projection while keeping
        // the diamond's slots distinct from type parameters on its ancestors.
        let symbolic = JavaReceiver::BoundType {
            class,
            arguments: Some(slots.iter().map(|name| Some(JavaReceiver::BoundVariable {
                declaration: class, name: name.to_string(),
            })).collect()),
        };
        let (_, projected) = self.java_ancestor_receiver(
            class, &symbolic, JavaAncestor::Indexed(*ancestor), depth + 1, &mut HashSet::new(),
        )?;
        let JavaReceiver::BoundType { arguments: Some(projected), .. } = projected else {
            return None;
        };
        if projected.len() != arguments.len() {
            return None;
        }
        let mut inferred = vec![None; slots.len()];
        for (symbolic, actual) in projected.iter().zip(arguments) {
            let Some(JavaReceiver::BoundVariable { declaration, name }) = symbolic else {
                return None;
            };
            if *declaration != class {
                return None;
            }
            let index = slots.iter().position(|slot| slot == name)?;
            let actual = self.java_qualified_receiver(scope, &actual?, depth + 1);
            if inferred[index].as_ref().is_some_and(|earlier| earlier != &actual) {
                return None;
            }
            inferred[index] = Some(actual);
        }
        Some(JavaReceiver::BoundType { class, arguments: Some(inferred) })
    }

    fn java_value_receiver_uncached(
        &self,
        source: u32,
        value: &JavaReceiver,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        match value {
            JavaReceiver::Diamond { path, position, line } => {
                let classes = self.java_invocation_classes(source, path, Some(*position));
                let [class] = classes.as_slice() else {
                    return Some((source, JavaReceiver::Parameterized {
                        path: path.clone(),
                        arguments: Vec::new(),
                    }));
                };
                let site = (source, *line, Some(*position), path.clone());
                if !JAVA_ACTIVE_INVOCATIONS.with(|active| active.borrow_mut().insert(site.clone())) {
                    return None;
                }
                let arguments = self.java_diamond_arguments(source, *class, *position, *line);
                JAVA_ACTIVE_INVOCATIONS.with(|active| active.borrow_mut().remove(&site));
                Some((source, JavaReceiver::BoundType { class: *class, arguments }))
            }
            JavaReceiver::Conditional {
                consequence,
                alternative,
            } => {
                let bind = |branch| {
                    let (owner, receiver) = self.java_declared_receiver(source, branch, depth + 1)?;
                    Some((owner, self.java_qualified_receiver(owner, &receiver, depth + 1)))
                };
                let consequence = bind(consequence)?;
                let alternative = bind(alternative)?;
                // Preserve exact shared types. Distinct branches can require
                // Java's least-upper-bound or a contextual target type.
                Self::java_same_projection(&consequence, &alternative).then_some(consequence)
            }
            JavaReceiver::EnclosingThis {
                qualifier,
                declaration,
            } => {
                let class = self.files[self.syms[source as usize].file as usize]
                    .symbols
                    .iter()
                    .copied()
                    .find(|&class| {
                        let symbol = &self.syms[class as usize];
                        is_container_kind(&symbol.kind)
                            && symbol.java_site == Some(*declaration)
                            && (symbol.qual == *qualifier
                                || symbol
                                    .qual
                                    .strip_suffix(qualifier)
                                    .is_some_and(|prefix| prefix.ends_with("::")))
                    })?;
                Some((
                    class,
                    JavaReceiver::BoundType {
                        class,
                        arguments: None,
                    },
                ))
            }
            JavaReceiver::Declared { receiver, site } => {
                let owner = self.java_receiver_site_owner(source, site)?;
                Some((
                    owner,
                    self.java_bind_receiver_site(owner, receiver, site, depth + 1),
                ))
            }
            JavaReceiver::StreamFactory {
                qualifier,
                elements,
                invocation,
            } => {
                if !self.java_is_factory(source, qualifier, "java::util::stream::Stream") {
                    return self.java_value_receiver(source, invocation, depth + 1);
                }
                if elements.is_empty() {
                    return None;
                }
                let concat = matches!(invocation.as_ref(), JavaReceiver::Invocation { name, .. } if name == "concat");
                let mut common = None;
                for element in elements {
                    let (mut owner, mut value) =
                        self.java_declared_receiver(source, element, depth + 1)?;
                    if concat {
                        if self.java_collection_kind(owner, &value, depth + 1).as_deref() != Some("Stream") {
                            return None;
                        }
                        (owner, value) = self.java_argument_receiver(owner, &value, 0, depth + 1)?;
                    } else if elements.len() == 1 {
                        if let Some((_, element)) =
                            self.java_array_element_receiver(owner, &value, depth + 1)
                        {
                            value = element;
                        }
                    }
                    let (owner, ty) = self.java_receiver_invocation_type(owner, &value)?;
                    let ty = self.java_invocation_identity(owner, &ty, 0)?;
                    if common.as_ref().is_some_and(|previous| *previous != ty) {
                        return None;
                    }
                    common = Some(ty);
                }
                Some((
                    source,
                    JavaReceiver::Parameterized {
                        path: "java::util::stream::Stream".to_owned(),
                        arguments: vec![Some(Self::java_receiver_from_signature(&common?, 0)?)],
                    },
                ))
            }
            JavaReceiver::MethodProjection {
                input,
                receiver,
                qualifier,
                name,
                line,
            } => {
                if qualifier.is_none() {
                    // A value-qualified reference consumes its argument, not
                    // an unbound receiver. Keep the bound source expression so
                    // its method's declared future/container result survives.
                    let invocation = JavaReceiver::Invocation {
                        receiver: Some(receiver.clone()),
                        name: name.clone(),
                        line: *line,
                        position: None,
                        arguments: 1,
                        first_argument: Some(input.clone()),
                    };
                    return self.java_value_receiver(source, &invocation, depth + 1);
                }
                let qualifier = qualifier.as_deref()?;
                let classes =
                    self.resolve_java_type(source, self.namespace_of(source), qualifier, None);
                let static_targets: Vec<_> = self
                    .java_receiver_members(source, &classes, name, Some(1))
                    .into_iter()
                    .filter(|target| {
                        let symbol = &self.syms[*target as usize];
                        self.files[symbol.file as usize]
                            .java
                            .as_ref()
                            .is_some_and(|java| {
                                java.is_static_method(&symbol.name, symbol.line, symbol.java_site)
                            })
                    })
                    .collect();
                let receiver = if let [_] = static_targets.as_slice() {
                    JavaReceiver::Invocation {
                        receiver: Some(Box::new(JavaReceiver::Type(qualifier.to_owned()))),
                        name: name.clone(),
                        line: *line,
                        position: None,
                        arguments: 1,
                        first_argument: Some(input.clone()),
                    }
                } else if static_targets.is_empty() {
                    let input_classes = self.java_receiver_classes(source, input, depth + 1);
                    if classes.is_empty() || input_classes != classes {
                        return None;
                    }
                    JavaReceiver::Invocation {
                        receiver: Some(input.clone()),
                        name: name.clone(),
                        line: *line,
                        position: None,
                        arguments: 0,
                        first_argument: None,
                    }
                } else {
                    return None;
                };
                self.java_value_receiver(source, &receiver, depth + 1)
            }
            JavaReceiver::CollectedMap {
                stream,
                collector,
                key,
                value,
            } => {
                if self
                    .java_collection_kind(source, stream, depth + 1)
                    .as_deref()
                    != Some("Stream")
                {
                    return None;
                }
                let (collector_owner, collector) =
                    self.java_declared_receiver(source, collector, depth + 1)?;
                let JavaReceiver::Type(path) = &collector else {
                    return None;
                };
                if !self
                    .resolve_java_type(
                        collector_owner,
                        self.namespace_of(collector_owner),
                        path,
                        None,
                    )
                    .is_empty()
                {
                    return None;
                }
                let java = self.files[self.syms[collector_owner as usize].file as usize]
                    .java
                    .as_ref()?;
                let imported = java
                    .imports
                    .iter()
                    .find(|import| import.rsplit("::").next() == Some("Collectors"));
                let wildcard = java
                    .imports
                    .iter()
                    .any(|import| import == "java::util::stream::*")
                    && !java
                        .imports
                        .iter()
                        .any(|import| import.ends_with("::*") && !import.starts_with("java::"));
                if path != "java::util::stream::Collectors"
                    && !(path == "Collectors"
                        && imported.map_or(wildcard, |import| {
                            import == "java::util::stream::Collectors"
                        }))
                {
                    return None;
                }
                let projection = |projection: &JavaReceiver| {
                    self.java_declared_receiver(source, projection, depth + 1)
                        .map(|(owner, receiver)| {
                            self.java_qualified_receiver(owner, &receiver, depth + 1)
                        })
                };
                Some((
                    source,
                    JavaReceiver::Parameterized {
                        path: "java::util::Map".to_owned(),
                        arguments: vec![projection(key), projection(value)],
                    },
                ))
            }
            JavaReceiver::FunctionalInput {
                interface,
                index,
                arity,
            } => {
                let resolved;
                let (source, interface) = if matches!(interface.as_ref(), JavaReceiver::CallbackResult { .. }) {
                    resolved = self.java_value_receiver(source, interface, depth + 1)?;
                    (resolved.0, &resolved.1)
                } else {
                    (source, interface.as_ref())
                };
                match self.java_functional_arity(source, interface) {
                Some(inputs) if inputs == *arity => Some((
                    source,
                    Self::java_functional_input(interface, *index)?.clone(),
                )),
                Some(_) => None,
                None => {
                    self.java_source_callback_input(source, interface, *index, *arity, depth + 1)
                }
                }
            }
            JavaReceiver::CallbackResult { invocation, parameter, expected, enclosing_argument } => {
                let JavaReceiver::Invocation { receiver, name, line, arguments, .. } = invocation.as_ref() else {
                    return None;
                };
                let targets = self.java_invocation_targets(
                    source, receiver.as_deref(), name, *line, *arguments, depth + 1,
                );
                let [target] = targets.as_slice() else {
                    return None;
                };
                let symbol = &self.syms[*target as usize];
                let java = self.files[symbol.file as usize].java.as_ref()?;
                let formal = java.callback_parameter(&symbol.name, symbol.line, symbol.java_site, *parameter)?;
                let forwarded = self.java_forwarded_function_callback(*target, formal);
                let formal = forwarded.as_ref().unwrap_or(formal);
                let output = match formal {
                    JavaReceiver::Parameterized { path, arguments }
                        if matches!(path.rsplit("::").next()?, "Function" | "BiFunction" | "Supplier")
                            && self.java_functional_arity(*target, formal).is_some() =>
                    {
                        arguments.last()?.as_ref()?.clone()
                    }
                    _ => {
                        let (method, output, _) = self.java_source_callback_template(
                            *target, formal, None, None, depth + 1,
                        )?;
                        self.java_member_projection(*target, formal, method, output, depth + 1)?.1
                    }
                };
                if self.java_has_method_variable(*target, &output) {
                    let (scope, expected) = match expected.as_deref() {
                        Some(expected) => (source, expected.clone()),
                        None => {
                            let (outer, index, constructor) = enclosing_argument.as_ref()?;
                            self.java_enclosing_argument_type(source, outer, *index, *constructor, depth + 1)?
                        }
                    };
                    let (scope, expected) = self.java_receiver_invocation_type(scope, &expected)?;
                    let identity = self.java_invocation_identity(scope, &expected, 0)?;
                    let template = java.method_result_template(&symbol.name, symbol.line, symbol.java_site)?;
                    let mut bindings = JavaResultBindings {
                        types: self.java_receiver_type_bindings(source, *target, receiver.as_deref())?,
                        explicit: true,
                    };
                    self.java_match_result_slot(
                        *target, template, (scope, &identity), &mut bindings, true, 0,
                    )?;
                    let output = self.java_substitute_result_slots(*target, &output, &bindings.types, 0)?;
                    return Some((*target, self.java_bind_result_identity(*target, *target, output, 0)));
                }
                self.java_member_projection(
                    source, receiver.as_deref().unwrap_or(&JavaReceiver::This), *target, &output, depth + 1,
                )
            }
            JavaReceiver::Callback {
                receiver,
                constructor,
                name,
                line,
                arguments,
                parameter,
                input,
                inputs,
                class_literals,
                expected_result,
                enclosing_argument,
                context,
                library_input,
            } => {
                if name == "mockConstruction"
                    && matches!(*arguments, 2 | 3)
                    && *parameter + 1 == *arguments
                    && *inputs == 2
                    && *input == 0
                    && self.java_is_mockito_static(source, receiver.as_deref(), name)
                {
                    if let Some(Some(ty)) = class_literals.first() {
                        return Some((source, JavaReceiver::Type(ty.clone())));
                    }
                }
                if *arguments == 1
                    && *parameter == 0
                    && *input == 0
                    && matches!(
                        name.as_str(),
                        "comparing" | "comparingInt" | "comparingLong" | "comparingDouble"
                    )
                    && receiver.as_deref().is_some_and(|receiver| {
                        self.java_is_factory(source, receiver, "java::util::Comparator")
                    })
                {
                    let context = context.as_deref()?;
                    if matches!(
                        self.java_collection_kind(source, context, depth + 1)
                            .as_deref(),
                        Some("Stream" | "List" | "Collection")
                    ) {
                        return self.java_element_receiver(source, context, depth + 1);
                    }
                    return None;
                }
                if *arguments == 1
                    && *parameter == 0
                    && *input == 0
                    && matches!(name.as_str(), "getAndUpdate" | "updateAndGet")
                {
                    if let Some(receiver) = receiver.as_deref() {
                        if self
                            .java_collection_kind(source, receiver, depth + 1)
                            .as_deref()
                            == Some("AtomicReference")
                        {
                            return self.java_element_receiver(source, receiver, depth + 1);
                        }
                    }
                }
                let constructor_receiver = (|| {
                    if !constructor {
                        return None;
                    }
                    let JavaReceiver::Parameterized { arguments, .. } = receiver.as_deref()? else {
                        return None;
                    };
                    if !arguments.is_empty() {
                        return None;
                    }
                    let classes = self.java_receiver_classes(source, receiver.as_deref()?, depth + 1);
                    let [class] = classes.as_slice() else { return None; };
                    let (invocation, index, outer_constructor) = enclosing_argument.as_ref()?;
                    let (scope, expected) = self.java_enclosing_argument_type(
                        source, invocation, *index, *outer_constructor, depth + 1,
                    )?;
                    self.java_contextual_diamond_receiver(*class, scope, &expected, depth + 1)
                })();
                let receiver = constructor_receiver.as_ref().or(receiver.as_deref());
                let candidates = if *constructor {
                    let receiver = receiver.as_deref()?;
                    let classes = self.java_receiver_classes(source, receiver, depth + 1);
                    let [class] = classes.as_slice() else {
                        return None;
                    };
                    let mut candidates = self.java_constructors(source, *class, Some(*arguments));
                    if candidates.is_empty() {
                        let symbol = &self.syms[*class as usize];
                        let template = self.files[symbol.file as usize]
                            .java
                            .as_ref()?
                            .canonical_component_receiver(
                                symbol.java_site,
                                *arguments,
                                *parameter,
                            )?;
                        let (scope, interface) = self.java_class_projection(
                            source, receiver, *class, *class, template, depth + 1,
                        )?;
                        return self.java_declared_receiver(
                            scope,
                            &JavaReceiver::FunctionalInput {
                                interface: Box::new(interface),
                                index: *input,
                                arity: *inputs,
                            },
                            depth + 1,
                        );
                    }
                    candidates.retain(|&target| {
                        self.java_invocation_compatible(source, target, name, *line)
                    });
                    self.java_narrow_invocation_targets(source, name, *line, &mut candidates);
                    candidates
                } else {
                    self.java_invocation_targets(
                        source,
                        receiver.as_deref(),
                        name,
                        *line,
                        *arguments,
                        depth + 1,
                    )
                };
                if candidates.is_empty() {
                    if (*parameter, *arguments, *input, *inputs) == (0, 1, 0, 1)
                        && matches!(name.as_str(), "mapToInt" | "mapToLong" | "mapToDouble")
                    {
                        let receiver = receiver.as_deref()?;
                        if self.java_collection_kind(source, receiver, depth + 1).as_deref()
                            == Some("Stream")
                        {
                            return self.java_element_receiver(source, receiver, depth + 1);
                        }
                    }
                    if *parameter == 0
                        && *input < *inputs
                        && matches!(
                            (name.as_str(), *arguments, *inputs),
                            ("thenComparing", 1, 1 | 2)
                                | ("thenComparing", 2, 1)
                                | ("thenComparingInt" | "thenComparingLong" | "thenComparingDouble", 1, 1)
                        )
                    {
                        if let Some(receiver) = receiver.as_deref().filter(|receiver| {
                            self.java_collection_kind(source, receiver, depth + 1).as_deref()
                                == Some("Comparator")
                        }) {
                            return self.java_argument_receiver(source, receiver, 0, depth + 1);
                        }
                    }
                    return self.java_value_receiver(source, library_input.as_deref()?, depth + 1);
                }
                let candidate_count = candidates.len();
                let targets: Vec<_> = candidates
                    .into_iter()
                    .filter_map(|target| {
                        let symbol = &self.syms[target as usize];
                        let callback = self.files[symbol.file as usize]
                            .java
                            .as_ref()?
                            .callback_parameter(
                                &symbol.name,
                                symbol.line,
                                symbol.java_site,
                                *parameter,
                            )?;
                        let contextual = (|| {
                            let JavaReceiver::Parameter(parameter) = callback else { return None; };
                            if candidate_count != 1 || !self.java_has_method_variable(target, callback) {
                                return None;
                            }
                            let template = self.files[symbol.file as usize].java.as_ref()?
                                .method_result_template(&symbol.name, symbol.line, symbol.java_site)?;
                            if !matches!(template, JavaReceiver::Parameterized { .. }) {
                                return None;
                            }
                            let (scope, expected) = match expected_result.as_deref() {
                                Some(expected) => (source, expected.clone()),
                                None => {
                                    let (invocation, index, constructor) = enclosing_argument.as_ref()?;
                                    self.java_enclosing_argument_type(
                                        source, invocation, *index, *constructor, depth + 1,
                                    )?
                                }
                            };
                            let (scope, expected) = self.java_receiver_invocation_type(scope, &expected)?;
                            let identity = self.java_invocation_identity(scope, &expected, 0)?;
                            let mut bindings = JavaResultBindings { types: HashMap::new(), explicit: true };
                            self.java_match_result_slot(
                                target, template, (scope, &identity), &mut bindings, true, 0,
                            )?;
                            let (scope, spelling) = bindings.types.remove(parameter)?;
                            Some((scope, Self::java_receiver_from_signature(&spelling, 0)?))
                        })();
                        let (scope, callback) = contextual.as_ref()
                            .map_or((target, callback), |(scope, value)| (*scope, value));
                        let inherited = self.java_forwarded_function_callback(scope, callback);
                        let callback = inherited.as_ref().unwrap_or(callback);
                        let binding = match self.java_functional_arity(scope, callback) {
                            Some(arity) if arity == *inputs => (
                                scope,
                                Self::java_functional_input(callback, *input)?.clone(),
                            ),
                            Some(_) => return None,
                            None => self.java_source_callback_input(
                                scope,
                                callback,
                                *input,
                                *inputs,
                                depth + 1,
                            )?,
                        };
                        Some((target, binding))
                    })
                    .collect();
                if targets.is_empty()
                    && !constructor
                    && name == "forEach"
                    && (*parameter, *arguments, *input, *inputs) == (0, 1, 0, 1)
                {
                    return self.java_inherited_collection_element(
                        source, receiver.as_deref()?, name, depth + 1,
                    );
                }
                if targets.len() > 1 && targets.len() == candidate_count {
                    let (first, (_, binding)) = targets.first()?;
                    let JavaReceiver::Parameter(parameter) = binding else {
                        return None;
                    };
                    let class = self.class_scope(*first)?;
                    // Overloads can remain ambiguous without making their
                    // lambda input ambiguous. Require the same class slot
                    // for every candidate and exclude method-local slots.
                    let same_slot = targets.iter().all(|(target, (scope, value))| {
                        let symbol = &self.syms[*target as usize];
                        scope == target
                            && value == binding
                            && self.class_scope(*target) == Some(class)
                            && self.files[symbol.file as usize]
                                .java
                                .as_ref()
                                .is_some_and(|java| {
                                    java.parameter_index(
                                        &symbol.name,
                                        symbol.line,
                                        symbol.java_site,
                                        parameter,
                                    )
                                    .is_none()
                                        && (receiver.is_some()
                                            || !java.is_static_method(
                                                &symbol.name, symbol.line, symbol.java_site,
                                            ))
                                })
                    });
                    return same_slot
                        .then(|| {
                            self.java_member_projection(
                                source,
                                receiver.as_deref().unwrap_or(&JavaReceiver::This),
                                *first,
                                binding,
                                depth + 1,
                            )
                        })
                        .flatten();
                }
                let [(target, result)] = targets.as_slice() else {
                    return None;
                };
                if result.0 != *target {
                    return Some(result.clone());
                }
                let symbol = &self.syms[*target as usize];
                let callback_parameter = *parameter;
                if matches!(result.1, JavaReceiver::Parameterized { .. })
                    && self.java_has_method_variable(*target, &result.1)
                {
                    if let Some(value) = self.java_callback_sibling_input(
                        source, *target, *line, name, callback_parameter, &result.1,
                        receiver,
                    ) {
                        return Some(value);
                    }
                }
                if let JavaReceiver::Parameter(parameter) = &result.1 {
                    let java = self.files[symbol.file as usize].java.as_ref()?;
                    let method_parameter = java
                        .parameter_index(&symbol.name, symbol.line, symbol.java_site, parameter)
                        .is_some();
                    if !method_parameter {
                        let receiver = receiver.as_deref().or_else(|| {
                            (!java.is_static_method(&symbol.name, symbol.line, symbol.java_site))
                                .then_some(&JavaReceiver::This)
                        });
                        if let Some(value) = receiver.and_then(|receiver| {
                            self.java_member_projection(
                                source,
                                receiver,
                                *target,
                                &result.1,
                                depth + 1,
                            )
                        }) {
                            return Some(value);
                        }
                    }
                    if method_parameter && *arguments == 1
                        && java.return_parameter(&symbol.name, symbol.line, symbol.java_site)
                            == Some(parameter.as_str())
                        && java.type_bounds(&symbol.name, symbol.line, symbol.java_site, parameter).is_empty()
                    {
                        if let Some((invocation, index, constructor)) = enclosing_argument {
                            if let Some(value) = self.java_enclosing_argument_type(
                                source, invocation, *index, *constructor, depth + 1,
                            ) {
                                return Some(value);
                            }
                        }
                    }
                    let mut inferred = None;
                    for (index, literal) in class_literals.iter().enumerate() {
                        let Some(literal) = literal else {
                            continue;
                        };
                        let Some(formal) = java.reference_parameter(
                            &symbol.name,
                            symbol.line,
                            symbol.java_site,
                            index,
                        ) else {
                            continue;
                        };
                        if self
                            .java_collection_kind(*target, formal, depth + 1)
                            .as_deref()
                            != Some("Class")
                        {
                            continue;
                        }
                        let Some((_, JavaReceiver::Parameter(variable))) =
                            self.java_argument_receiver(*target, formal, 0, depth + 1)
                        else {
                            continue;
                        };
                        if variable != *parameter {
                            continue;
                        }
                        let classes = self.resolve_java_type(
                            source,
                            self.namespace_of(source),
                            literal,
                            None,
                        );
                        let [class] = classes.as_slice() else {
                            return None;
                        };
                        if inferred.is_some_and(|previous| previous != *class) {
                            return None;
                        }
                        inferred = Some(*class);
                    }
                    if inferred.is_none() {
                        if method_parameter {
                            if let Some(value) = self.java_callback_sibling_input(
                                source, *target, *line, name, callback_parameter, &result.1,
                                receiver.as_deref(),
                            ) {
                                return Some(value);
                            }
                        }
                        let bound = java
                            .type_bound(&symbol.name, symbol.line, symbol.java_site, parameter)
                            .or_else(|| {
                                let class = self.class_scope(*target)?;
                                let owner = &self.syms[class as usize];
                                java.type_bound(&owner.name, owner.line, owner.java_site, parameter)
                            });
                        return bound.map(|path| (*target, JavaReceiver::Type(path.to_owned())));
                    }
                    return inferred.map(|class| {
                        (
                            class,
                            JavaReceiver::Type(self.syms[class as usize].qual.clone()),
                        )
                    });
                }
                Some(result.clone())
            }
            JavaReceiver::LexicalName { name, boundary } => {
                if let Some(class) = self.java_imported_enum_receiver(source, name) {
                    if self.java_field_targets(
                        source,
                        &JavaReceiver::Type(boundary.clone()),
                        name,
                        depth + 1,
                    ).is_empty() {
                        return Some((class, JavaReceiver::BoundType { class, arguments: None }));
                    }
                }
                let receiver = JavaReceiver::CapturedField {
                    value: Box::new(JavaReceiver::Type(name.clone())),
                    name: name.clone(),
                    boundary: boundary.clone(),
                    require_known_hierarchy: false,
                };
                self.java_value_receiver(source, &receiver, depth + 1)
            }
            JavaReceiver::CapturedField {
                value,
                name,
                boundary,
                require_known_hierarchy,
            } => {
                let boundary = JavaReceiver::Type(boundary.clone());
                let targets = if *require_known_hierarchy {
                    let classes = self.java_receiver_classes(source, &boundary, depth + 1);
                    let [class] = classes.as_slice() else {
                        return None;
                    };
                    if !self.java_hierarchy_is_known(*class) {
                        return None;
                    }
                    self.walk_hierarchy_matching(*class, source, name, false, |target| {
                        matches!(
                            self.syms[target as usize].kind.as_str(),
                            "property" | "constant"
                        )
                    })
                    .map(|found| found.targets)
                    .unwrap_or_default()
                } else {
                    self.java_field_targets(source, &boundary, name, depth + 1)
                };
                if targets.is_empty() {
                    Some((source, value.as_ref().clone()))
                } else {
                    let [target] = targets.as_slice() else {
                        return None;
                    };
                    let symbol = &self.syms[*target as usize];
                    let template = self.files[symbol.file as usize]
                        .java
                        .as_ref()?
                        .member_receiver(&symbol.name, symbol.line, symbol.java_site)?;
                    self.java_member_projection(source, &boundary, *target, template, depth + 1)
                }
            }
            JavaReceiver::Field { receiver, name } => {
                let targets = self.java_field_targets(source, receiver, name, depth + 1);
                let [target] = targets.as_slice() else {
                    return None;
                };
                let symbol = &self.syms[*target as usize];
                let template = self.files[symbol.file as usize]
                    .java
                    .as_ref()?
                    .member_receiver(&symbol.name, symbol.line, symbol.java_site)?;
                self.java_member_projection(source, receiver, *target, template, depth + 1)
            }
            JavaReceiver::Element {
                receiver,
                operation,
            } => {
                if matches!(operation.as_str(), "array-index" | "iterable-element") {
                    if let Some(element) =
                        self.java_array_element_receiver(source, receiver, depth + 1)
                    {
                        return Some(element);
                    }
                    if operation == "array-index" {
                        return None;
                    }
                }
                let Some(kind) = self.java_collection_kind(source, receiver, depth + 1) else {
                    return if matches!(
                        operation.as_str(),
                        "forEach" | "forEachRemaining" | "iterable-element" | "map-key" | "map-value"
                    ) {
                        self.java_inherited_collection_element(source, receiver, operation, depth + 1)
                    } else {
                        None
                    };
                };
                let applicable = match operation.as_str() {
                    "collector-value" => kind == "Map",
                    "map-key" | "map-value" => Self::java_map_container(Some(&kind)),
                    "future-element" => kind == "CompletableFuture",
                    "optional-element" => kind == "Optional",
                    "stream-element" => matches!(kind.as_str(), "Stream" | "Optional"),
                    "forEachRemaining" => matches!(kind.as_str(), "Iterator" | "Spliterator"),
                    "forEach" | "iterable-element" => matches!(
                        kind.as_str(),
                        "List" | "Collection" | "Set" | "Iterable" | "Stream"
                    ),
                    _ => false,
                };
                if !applicable {
                    return None;
                }
                if matches!(operation.as_str(), "map-key" | "map-value") {
                    return self.java_argument_receiver(
                        source,
                        receiver,
                        usize::from(operation == "map-value"),
                        depth + 1,
                    );
                }
                self.java_element_receiver(source, receiver, depth + 1)
            }
            JavaReceiver::Invocation {
                receiver,
                name,
                line,
                position,
                arguments,
                first_argument,
            } => {
                if name == "requireNonNull"
                    && matches!(*arguments, 1 | 2)
                    && receiver.as_deref().is_some_and(|receiver| {
                        self.java_is_factory(source, receiver, "java::util::Objects")
                    })
                {
                    return self.java_value_receiver(source, first_argument.as_deref()?, depth + 1);
                }
                let bound = receiver
                    .as_deref()
                    .and_then(|receiver| self.java_declared_receiver(source, receiver, depth + 1));
                let qualifier = if bound.is_none() {
                    receiver.as_deref().and_then(|receiver| {
                        let path = self.java_qualifier_path(source, receiver, depth + 1)?;
                        let classes = self.resolve_java_type_at(
                            source, self.namespace_of(source), &path, None, Some(*line),
                        );
                        let [class] = classes.as_slice() else {
                            return None;
                        };
                        Some(JavaReceiver::BoundType { class: *class, arguments: None })
                    })
                } else {
                    None
                };
                let bound = bound.or_else(|| qualifier.clone().map(|value| (source, value)));
                if name == "comparing"
                    && matches!(*arguments, 1 | 2)
                    && receiver.as_deref().is_some_and(|receiver| {
                        self.java_is_factory(source, receiver, "java::util::Comparator")
                    })
                {
                    return Some((
                        source,
                        JavaReceiver::Parameterized {
                            path: "java::util::Comparator".to_owned(),
                            arguments: vec![Some(self.java_comparing_element(
                                source, *line, (*position)?, *arguments,
                            )?)],
                        },
                    ));
                }
                if let Some((context, receiver)) = &bound {
                    let context = *context;
                    if name == "split"
                        && matches!(*arguments, 1 | 2)
                        && matches!(receiver, JavaReceiver::Type(path)
                            if self.java_lang_type(context, path).as_deref() == Some("java::lang::String"))
                    {
                        return Some((
                            context,
                            JavaReceiver::ArrayOf(Box::new(JavaReceiver::Type(
                                "java::lang::String".to_owned(),
                            ))),
                        ));
                    }
                    if name == "forName"
                        && matches!(*arguments, 1..=3)
                        && matches!(receiver, JavaReceiver::Type(path)
                            if self.java_lang_type(context, path).as_deref() == Some("java::lang::Class"))
                    {
                        return Some((
                            context,
                            JavaReceiver::Parameterized {
                                path: "java::lang::Class".to_owned(),
                                arguments: vec![None],
                            },
                        ));
                    }
                    let kind = self.java_collection_kind(context, receiver, depth + 1);
                    if kind.as_deref() == Some("Class") && name == "asSubclass" && *arguments == 1 {
                        let requested = first_argument.as_deref()?;
                        if self.java_collection_kind(source, requested, depth + 1).as_deref()
                            == Some("Class")
                        {
                            let (owner, bound) =
                                self.java_argument_receiver(source, requested, 0, depth + 1)?;
                            let bound = match bound {
                                JavaReceiver::UpperBound(_) => bound,
                                value => JavaReceiver::UpperBound(Box::new(value)),
                            };
                            return Some((
                                owner,
                                JavaReceiver::Parameterized {
                                    path: "java::lang::Class".to_owned(),
                                    arguments: vec![Some(bound)],
                                },
                            ));
                        }
                    }
                    if kind.as_deref() == Some("Class")
                        && matches!(name.as_str(), "getConstructor" | "getDeclaredConstructor")
                    {
                        let (owner, instance) =
                            self.java_argument_receiver(context, receiver, 0, depth + 1)?;
                        return Some((
                            owner,
                            JavaReceiver::Parameterized {
                                path: "java::lang::reflect::Constructor".to_owned(),
                                arguments: vec![Some(instance)],
                            },
                        ));
                    }
                    if kind.as_deref() == Some("Constructor") && name == "newInstance" {
                        let (owner, instance) =
                            self.java_argument_receiver(context, receiver, 0, depth + 1)?;
                        return Some((owner, match instance {
                            JavaReceiver::UpperBound(bound) => *bound,
                            value => value,
                        }));
                    }
                    if name == "map"
                        && *arguments == 1
                        && matches!(kind.as_deref(), Some("Stream" | "Optional"))
                    {
                        if first_argument.as_deref() == Some(&JavaReceiver::Identity) {
                            return Some((context, receiver.clone()));
                        }
                        let (owner, value) = self.java_declared_receiver(
                            source,
                            first_argument.as_deref()?,
                            depth + 1,
                        )?;
                        let value = self.java_qualified_receiver(owner, &value, depth + 1);
                        return Some((
                            owner,
                            JavaReceiver::Parameterized {
                                path: if kind.as_deref() == Some("Stream") {
                                    "java::util::stream::Stream"
                                } else {
                                    "java::util::Optional"
                                }
                                .to_owned(),
                                arguments: vec![Some(value)],
                            },
                        ));
                    }
                    let projected = if name == "stream"
                        && *arguments == 0
                        && matches!(kind.as_deref(), Some("List" | "Collection" | "Set"))
                    {
                        Some("java::util::stream::Stream")
                    } else if kind.as_deref() == Some("Stream") {
                        match name.as_str() {
                            "filter" | "peek" | "sorted" | "limit" | "skip" | "distinct" => {
                                Some("java::util::stream::Stream")
                            }
                            "findFirst" | "findAny" if *arguments == 0 => {
                                Some("java::util::Optional")
                            }
                            "max" | "min" if *arguments == 1 => Some("java::util::Optional"),
                            "toList" if *arguments == 0 => Some("java::util::List"),
                            _ => None,
                        }
                    } else if kind.as_deref() == Some("Comparator")
                        && matches!(
                            (name.as_str(), *arguments),
                            ("reversed", 0)
                                | ("thenComparing", 1 | 2)
                                | ("thenComparingInt" | "thenComparingLong" | "thenComparingDouble", 1)
                        )
                    {
                        Some("java::util::Comparator")
                    } else if name == "iterator"
                        && *arguments == 0
                        && matches!(kind.as_deref(), Some("List" | "Collection" | "Set"))
                    {
                        Some("java::util::Iterator")
                    } else {
                        None
                    };
                    if let Some(path) = projected {
                        let (owner, element) =
                            self.java_element_receiver(context, receiver, depth + 1)?;
                        return Some((
                            owner,
                            JavaReceiver::Parameterized {
                                path: path.to_owned(),
                                arguments: vec![Some(element)],
                            },
                        ));
                    }
                    if name == "values" && *arguments == 0 {
                        let classes = self.java_receiver_classes(context, receiver, depth + 1);
                        if let [class] = classes.as_slice() {
                            if self.syms[*class as usize].kind == "enum" {
                                return Some((
                                    *class,
                                    JavaReceiver::Array(Some(
                                        self.syms[*class as usize].qual.clone(),
                                    )),
                                ));
                            }
                        }
                    }
                    if name == "stream" && *arguments == 1 && self.java_is_arrays(context, receiver)
                    {
                        let (owner, argument) = self.java_declared_receiver(
                            source,
                            first_argument.as_deref()?,
                            depth + 1,
                        )?;
                        let (owner, element) =
                            self.java_array_element_receiver(owner, &argument, depth + 1)?;
                        return Some((
                            owner,
                            JavaReceiver::Parameterized {
                                path: "java::util::stream::Stream".to_owned(),
                                arguments: vec![Some(element)],
                            },
                        ));
                    }
                    if name == "apply" {
                        let output = match (kind.as_deref(), *arguments) {
                            (Some("UnaryOperator"), 1) | (Some("BinaryOperator"), 2) => Some(0),
                            (Some("Function"), 1) => Some(1),
                            (Some("BiFunction"), 2) => Some(2),
                            _ => None,
                        };
                        if let Some(output) = output {
                            return self.java_argument_receiver(context, receiver, output, depth + 1);
                        }
                    }
                    if (name == "get"
                        && ((*arguments == 1 && Self::java_map_container(kind.as_deref()))
                            || matches!(
                            (kind.as_deref(), *arguments),
                            (Some("List"), 1)
                                | (
                                    Some(
                                        "Optional"
                                            | "Supplier"
                                            | "Future"
                                            | "CompletableFuture"
                                            | "AtomicReference"
                                    ),
                                    0
                                )
                        )))
                        || (matches!(name.as_str(), "getFirst" | "getLast")
                            && kind.as_deref() == Some("List")
                            && *arguments == 0)
                        || (name == "join"
                            && kind.as_deref() == Some("CompletableFuture")
                            && *arguments == 0)
                        || (name == "computeIfAbsent"
                            && Self::java_map_container(kind.as_deref())
                            && *arguments == 2)
                        || (matches!(name.as_str(), "getKey" | "getValue")
                            && kind.as_deref() == Some("Entry")
                            && *arguments == 0)
                        || (matches!(name.as_str(), "orElse" | "orElseGet" | "orElseThrow")
                            && kind.as_deref() == Some("Optional"))
                    {
                        let index = if name == "getKey" {
                            0
                        } else {
                            usize::from(Self::java_map_container(kind.as_deref()) || matches!(
                                kind.as_deref(),
                                Some("Entry")
                            ))
                        };
                        return self.java_argument_receiver(context, receiver, index, depth + 1);
                    }
                    if name == "next" && *arguments == 0 && kind.as_deref() == Some("Iterator") {
                        let (owner, element) =
                            self.java_argument_receiver(context, receiver, 0, depth + 1)?;
                        return Some((owner, match element {
                            JavaReceiver::UpperBound(bound) => *bound,
                            value => value,
                        }));
                    }
                    if Self::java_map_container(kind.as_deref())
                        && *arguments == 0
                        && matches!(name.as_str(), "values" | "keySet" | "entrySet")
                    {
                        let (owner, element) = if name == "entrySet" {
                            let (owner, map) =
                                self.java_declared_receiver(context, receiver, depth + 1)?;
                            let JavaReceiver::Parameterized { arguments, .. } = map else {
                                return None;
                            };
                            (
                                owner,
                                JavaReceiver::Parameterized {
                                    path: "java::util::Map::Entry".to_owned(),
                                    arguments,
                                },
                            )
                        } else {
                            self.java_argument_receiver(
                                context,
                                receiver,
                                usize::from(name == "values"),
                                depth + 1,
                            )?
                        };
                        return Some((
                            owner,
                            JavaReceiver::Parameterized {
                                path: "java::util::Collection".to_owned(),
                                arguments: vec![Some(element)],
                            },
                        ));
                    }
                    if matches!(name.as_str(), "of" | "ofNullable") && *arguments == 1 {
                        if let JavaReceiver::Type(path) = receiver {
                            let probe = JavaReceiver::Parameterized {
                                path: path.clone(),
                                arguments: Vec::new(),
                            };
                            if self
                                .java_collection_kind(context, &probe, depth + 1)
                                .as_deref()
                                == Some("Optional")
                            {
                                return Some((
                                    source,
                                    JavaReceiver::Parameterized {
                                        path: "java::util::Optional".to_owned(),
                                        arguments: vec![first_argument.as_deref().cloned()],
                                    },
                                ));
                            }
                        }
                    }
                }
                let targets = if let Some((context, receiver)) = &bound {
                    let classes = self.java_receiver_classes(*context, receiver, depth + 1);
                    let accepts_qualifier = |target: u32| {
                        let symbol = &self.syms[target as usize];
                        qualifier.is_none() || self.files[symbol.file as usize].java.as_ref()
                            .is_some_and(|java| java.is_static_method(&symbol.name, symbol.line, symbol.java_site))
                    };
                    let mut targets = self.java_value_members_matching(
                        source, (*context, receiver, depth), &classes, name, Some(*arguments), accepts_qualifier,
                    );
                    if targets.is_empty() && *arguments == 1 && name.starts_with("with") {
                        if let [class] = classes.as_slice() {
                            let symbol = &self.syms[*class as usize];
                            if self.files[symbol.file as usize]
                                .java
                                .as_ref()
                                .is_some_and(|java| java.generated_record_with(symbol.java_site, name))
                            {
                                return Some((*context, receiver.clone()));
                            }
                        }
                    }
                    if targets.is_empty() && *arguments == 0 {
                        if let [class] = classes.as_slice() {
                            let symbol = &self.syms[*class as usize];
                            if let Some((field_line, getter)) = self.files[symbol.file as usize]
                                .java
                                .as_ref()
                                .and_then(|java| {
                                    java.generated_getter_receiver(&symbol.name, symbol.line, name)
                                })
                            {
                                let field_context = self.files[symbol.file as usize]
                                    .symbols
                                    .iter()
                                    .copied()
                                    .find(|&candidate| {
                                        let field = &self.syms[candidate as usize];
                                        field.line == *field_line
                                            && matches!(
                                                field.kind.as_str(),
                                                "property" | "constant"
                                            )
                                            && self.class_scope(candidate) == Some(*class)
                                    })?;
                                if let JavaReceiver::Parameter(parameter) = getter {
                                    let java = self.files[symbol.file as usize].java.as_ref()?;
                                    let index = java.parameter_index(
                                        &symbol.name,
                                        symbol.line,
                                        symbol.java_site,
                                        parameter,
                                    )?;
                                    return self.java_argument_receiver(
                                        *context,
                                        receiver,
                                        index,
                                        depth + 1,
                                    );
                                }
                                return Some((field_context, getter.clone()));
                            }
                        }
                    }
                    if !targets.is_empty() {
                        // Inferring an argument can project a receiver through
                        // this same invocation. Leave its nested result
                        // ambiguous until the outer applicability check ends.
                        let site = (source, *line, *position, name.clone());
                        if JAVA_ACTIVE_INVOCATIONS
                            .with(|active| active.borrow_mut().insert(site.clone()))
                        {
                            let inputs = position.and_then(|position| {
                                self.files[self.syms[source as usize].file as usize]
                                    .java
                                    .as_ref()?
                                    .invocation_arguments_at(position)
                            });
                            let compatible = |target| accepts_qualifier(target) && match inputs {
                                Some(inputs) => (0..3).any(|phase| {
                                    self.java_invocation_applicability(
                                        source, target, name, *line, inputs, phase,
                                    ) != Some(false)
                                }),
                                None => {
                                    self.java_invocation_compatible(source, target, name, *line)
                                }
                            };
                            targets.retain(|&target| compatible(target));
                            if targets.is_empty() {
                                targets = self.java_value_members_matching(
                                    source,
                                    (*context, receiver, depth),
                                    &classes,
                                    name,
                                    Some(*arguments),
                                    compatible,
                                );
                            }
                            if let Some(inputs) = inputs {
                                self.java_narrow_targets_for_arguments(
                                    source,
                                    name,
                                    *line,
                                    &mut targets,
                                    inputs,
                                );
                            } else {
                                self.java_narrow_invocation_targets(
                                    source,
                                    name,
                                    *line,
                                    &mut targets,
                                );
                            }
                            JAVA_ACTIVE_INVOCATIONS
                                .with(|active| active.borrow_mut().remove(&site));
                        }
                    }
                    targets
                } else if receiver.is_none() {
                    let targets = self.java_invocation_targets(
                        source,
                        None,
                        name,
                        *line,
                        *arguments,
                        depth + 1,
                    );
                    if targets.is_empty() && *arguments == 0 {
                        let explicit = JavaReceiver::Invocation {
                            receiver: Some(Box::new(JavaReceiver::This)),
                            name: name.clone(),
                            line: *line,
                            position: *position,
                            arguments: *arguments,
                            first_argument: first_argument.clone(),
                        };
                        return self.java_value_receiver(source, &explicit, depth + 1);
                    }
                    targets
                } else {
                    // A nested static qualifier uses the same syntax as a
                    // field chain. Reuse the exact call's field-shadow and
                    // static-member checks before propagating its result.
                    let owner = &self.syms[source as usize];
                    self.files[owner.file as usize]
                        .java
                        .as_ref()
                        .and_then(|java| {
                            java.expression_call(
                                &owner.name,
                                owner.line,
                                owner.java_site,
                                *line,
                                name,
                            )
                        })
                        .and_then(Option::as_ref)
                        .filter(|call| {
                            call.qualifier_type.is_some()
                                && call.arguments == Some(*arguments)
                                && receiver.as_deref() == Some(&call.receiver)
                        })
                        .and_then(|_| {
                            self.resolve_java_expression_call(owner.file, source, name, *line)
                        })
                        .and_then(Result::ok)
                        .map(|resolution| resolution.targets)
                        .unwrap_or_default()
                };
                if targets.is_empty() && name == "apply" && *arguments == 1 && qualifier.is_none() {
                    if let Some((context, receiver)) = &bound {
                        if let Some((owner, function)) = self.java_ancestor_receiver(
                            *context,
                            receiver,
                            JavaAncestor::External("java::util::function::Function"),
                            depth + 1,
                            &mut HashSet::new(),
                        ) {
                            return self.java_argument_receiver(owner, &function, 1, depth + 1);
                        }
                    }
                }
                if targets.is_empty() && name == "toString" && *arguments == 1 {
                    if let Some(path) = receiver.as_deref().and_then(|value|
                        self.java_qualifier_path(source, value, depth + 1)
                    ) {
                        if matches!(self.java_lang_type_at(source, &path, *position).as_deref(),
                            Some("java::lang::Integer" | "java::lang::Long" | "java::lang::Short"
                                | "java::lang::Byte" | "java::lang::Float" | "java::lang::Double"
                                | "java::lang::Boolean" | "java::lang::Character"))
                        {
                            return Some((source, JavaReceiver::Type("java::lang::String".to_owned())));
                        }
                    }
                }
                if targets.is_empty() && name == "name" && *arguments == 0 && qualifier.is_none() {
                    if let Some((owner, value)) = &bound {
                        let types = self.java_receiver_classes(*owner, value, depth + 1);
                        if let [class] = types.as_slice() {
                            if self.syms[*class as usize].kind == "enum" {
                                return Some((*owner, JavaReceiver::Type("java::lang::String".to_owned())));
                            }
                        }
                    }
                }
                let class_factory = targets.is_empty() && match (name.as_str(), *arguments) {
                    ("mock", 1 | 2) => self.java_is_mockito_static(source, receiver.as_deref(), name),
                    ("any", 1) => self.java_is_external_static(
                        source, receiver.as_deref(), "org::mockito::ArgumentMatchers", name,
                    ) || self.java_is_mockito_static(source, receiver.as_deref(), name),
                    _ => false,
                };
                if class_factory {
                    let argument = first_argument.as_deref()?;
                    if self.java_collection_kind(source, argument, depth + 1).as_deref()
                        == Some("Class")
                    {
                        return self.java_argument_receiver(source, argument, 0, depth + 1);
                    }
                }
                if targets.is_empty()
                    && *arguments == 1
                    && name == "doAnswer"
                    && self.java_is_mockito_static(source, receiver.as_deref(), name)
                {
                    return Some((
                        source,
                        JavaReceiver::Type("org::mockito::stubbing::Stubber".to_owned()),
                    ));
                }
                if targets.is_empty()
                    && *arguments == 1
                    && name == "when"
                    && bound.as_ref().is_some_and(|(owner, value)| {
                        self.java_is_factory(*owner, value, "org::mockito::stubbing::Stubber")
                    })
                {
                    return Some((source, first_argument.as_deref()?.clone()));
                }
                if targets.is_empty() && *arguments == 0 && name == "getValue" {
                    if let Some((owner, value @ JavaReceiver::Parameterized { path, .. })) = &bound {
                        if self.java_is_factory(
                            *owner,
                            &JavaReceiver::Type(path.clone()),
                            "org::mockito::ArgumentCaptor",
                        ) {
                            return self.java_argument_receiver(*owner, value, 0, depth + 1);
                        }
                    }
                }
                if targets.is_empty()
                    && name == "verify"
                    && matches!(*arguments, 1 | 2)
                    && self.java_is_mockito_verify(source, receiver.as_deref(), depth)
                {
                    return Some((source, first_argument.as_deref()?.clone()));
                }
                if targets.is_empty()
                    && name == "inOrder"
                    && *arguments > 0
                    && self.java_is_mockito_static(source, receiver.as_deref(), name)
                {
                    return Some((source, JavaReceiver::Type("org::mockito::InOrder".to_owned())));
                }
                if targets.is_empty()
                    && name == "mockConstruction"
                    && matches!(*arguments, 1..=3)
                    && self.java_is_mockito_static(source, receiver.as_deref(), name)
                {
                    let JavaReceiver::Parameterized { path, arguments } = first_argument.as_deref()? else {
                        return None;
                    };
                    if path == "java::lang::Class" {
                        return Some((source, JavaReceiver::Parameterized {
                            path: "org::mockito::MockedConstruction".to_owned(),
                            arguments: arguments.clone(),
                        }));
                    }
                }
                if targets.is_empty() && name == "constructed" && *arguments == 0 {
                    if let Some((owner, JavaReceiver::Parameterized { path, arguments })) = &bound {
                        if self.java_invocation_identity(*owner, path, 0).as_deref()
                            == Some("org::mockito::MockedConstruction")
                        {
                            return Some((*owner, JavaReceiver::Parameterized {
                                path: "java::util::List".to_owned(),
                                arguments: arguments.clone(),
                            }));
                        }
                    }
                }
                if targets.is_empty() && name == "get" && *arguments == 1 {
                    let java = self.files[self.syms[source as usize].file as usize]
                        .java
                        .as_ref()?;
                    let [Some(index)] = java.invocation_arguments_at((*position)?)? else {
                        return None;
                    };
                    let (owner, ty) = self.java_invocation_argument(source, index)?;
                    if self.java_invocation_conversion_at(
                        (owner, &ty, None),
                        (source, "int", *position),
                        true,
                        0,
                    ) == Some(true)
                    {
                        return self.java_inherited_collection_element(
                            source,
                            receiver.as_deref()?,
                            "get",
                            depth + 1,
                        );
                    }
                }
                if targets.is_empty() && name == "computeIfAbsent" && *arguments == 2 {
                    return self.java_inherited_collection_element(
                        source, receiver.as_deref()?, name, depth + 1,
                    );
                }
                if targets.is_empty()
                    && *arguments == 0
                    && matches!(name.as_str(), "getFirst" | "getLast" | "next")
                {
                    let (owner, element) = self.java_inherited_collection_element(
                        source, receiver.as_deref()?, name, depth + 1,
                    )?;
                    return Some((owner, match element {
                        JavaReceiver::UpperBound(bound) if name == "next" => *bound,
                        value => value,
                    }));
                }
                let [target] = targets.as_slice() else {
                    return self
                        .java_common_return_class(&targets)
                        .map(|value| (source, value));
                };
                let symbol = &self.syms[*target as usize];
                let java = self.files[symbol.file as usize].java.as_ref()?;
                if let Some(template) = java
                    .method_result_template(&symbol.name, symbol.line, symbol.java_site)
                    .filter(|template| {
                        matches!(
                            template,
                            JavaReceiver::ArrayOf(_) | JavaReceiver::Parameterized { .. }
                        ) && self.java_has_method_variable(*target, template)
                    })
                {
                    // Failure is authoritative: fallback through erased return
                    // metadata would turn an invalid bound into a caller.
                    let result = self
                        .java_inferred_result_slots(
                            source,
                            *target,
                            (*line, name, *position),
                            template,
                            None,
                            receiver.as_deref(),
                        )
                        .unwrap_or(JavaReceiver::Unknown);
                    return Some((
                        source,
                        self.java_bind_result_identity(*target, source, result, 0),
                    ));
                }
                let implicit_receiver = (source, JavaReceiver::This);
                let projection_receiver = bound
                    .as_ref()
                    .or_else(|| receiver.is_none().then_some(&implicit_receiver));
                if let Some(parameter) =
                    java.return_parameter(&symbol.name, symbol.line, symbol.java_site)
                {
                    if java
                        .parameter_index(&symbol.name, symbol.line, symbol.java_site, parameter)
                        .is_none()
                    {
                        let class = self.class_scope(*target)?;
                        let owner = &self.syms[class as usize];
                        if let Some((context, receiver)) = projection_receiver {
                            let template = JavaReceiver::Parameter(parameter.to_owned());
                            if let Some(value) = self.java_member_projection(
                                *context,
                                receiver,
                                *target,
                                &template,
                                depth + 1,
                            ) {
                                return Some(value);
                            }
                        }
                        return java
                            .type_bound(&owner.name, owner.line, owner.java_site, parameter)
                            .map(|path| (*target, JavaReceiver::Type(path.to_owned())));
                    }
                    let owner = &self.syms[source as usize];
                    let call_java = self.files[owner.file as usize].java.as_ref()?;
                    let parameterized_witness = (0..*arguments).any(|index| {
                        java.reference_parameter(&symbol.name, symbol.line, symbol.java_site, index)
                            .is_some_and(|formal| {
                                matches!(formal, JavaReceiver::Parameterized { .. })
                                    && Self::java_type_variable_matches(formal, &|name| name == parameter)
                            })
                    });
                    if parameterized_witness || position
                        .and_then(|position| call_java.invocation_arguments_at(position))
                        .is_some_and(|inputs| inputs.iter().flatten().any(|input| {
                            matches!(input, InvocationArgument::Lambda { .. }
                                | InvocationArgument::MethodReference(_))
                        }))
                    {
                        let template = JavaReceiver::Parameter(parameter.to_owned());
                        if let Some(result) = self.java_inferred_result_slots(
                            source, *target, (*line, name, *position), &template, None, receiver.as_deref(),
                        ) {
                            return Some((
                                source,
                                self.java_bind_result_identity(*target, source, result, 0),
                            ));
                        }
                    }
                    // A scalar method variable is inferred at the invocation,
                    // rather than erased to its declaration bound. Conflicting
                    // witnesses expose only a verified declaration bound;
                    // this does not infer a more specific common superclass
                    // or a target-dependent type.
                    if let (Some((formals, false)), Some(inputs)) = (
                        java.invocation_signature_at(
                            &symbol.name,
                            symbol.line,
                            symbol.java_callable_ordinal,
                        ),
                        call_java.invocation_arguments(
                            &owner.name,
                            owner.line,
                            owner.java_site,
                            *line,
                            name,
                        ),
                    ) {
                        let witnesses = self.java_scalar_witnesses(*target, parameter);
                        if formals.len() == inputs.len() && !witnesses.is_empty() {
                            let mut inferred = None;
                            let mut identity = None;
                            let mut common_bound = false;
                            for index in witnesses {
                                let input = inputs[index].as_ref()?;
                                let (context, ty) = self.java_invocation_argument(source, input)?;
                                let ty = Self::java_boxed_type(&ty).unwrap_or(&ty);
                                if ty.ends_with("[]") {
                                    return None;
                                }
                                let key = self.java_invocation_identity(context, ty, 0)?;
                                let bound = java.type_bound(
                                    &symbol.name,
                                    symbol.line,
                                    symbol.java_site,
                                    parameter,
                                );
                                if let Some(bound) = bound {
                                    if self.java_invocation_conversion_at(
                                        (context, ty, self.syms[context as usize].java_site),
                                        (*target, bound, symbol.java_site),
                                        false,
                                        0,
                                    ) != Some(true)
                                    {
                                        return None;
                                    }
                                }
                                if common_bound {
                                    continue;
                                }
                                if identity.as_ref().is_some_and(|previous| previous != &key) {
                                    // Both witnesses satisfy this bound. Keep
                                    // only its guaranteed members, without
                                    // inventing a more specific common type.
                                    inferred = bound.map(|bound| {
                                        (*target, JavaReceiver::Type(bound.to_owned()))
                                    });
                                    common_bound = true;
                                    if inferred.is_none() {
                                        return None;
                                    }
                                    // Validate every remaining witness before
                                    // returning the conservative bound below.
                                    continue;
                                }
                                identity = Some(key);
                                inferred = Some((context, JavaReceiver::Type(ty.to_owned())));
                            }
                            return inferred;
                        }
                    }
                    return java
                        .type_bound(&symbol.name, symbol.line, symbol.java_site, parameter)
                        .map(|path| (*target, JavaReceiver::MethodResultBound(path.to_owned())));
                }
                if let (Some((context, receiver)), Some(template)) = (
                    projection_receiver,
                    java.return_receiver(&symbol.name, symbol.line, symbol.java_site),
                ) {
                    if matches!(template, JavaReceiver::ArrayOf(_))
                        || Self::java_type_variable_matches(template, &|_| true)
                    {
                        return self.java_member_projection(
                            *context,
                            receiver,
                            *target,
                            template,
                            depth + 1,
                        );
                    }
                }
                java.return_receiver(&symbol.name, symbol.line, symbol.java_site)
                    .cloned()
                    .or_else(|| {
                        java.return_type(&symbol.name, symbol.line, symbol.java_site)
                            .map(|path| JavaReceiver::Type(path.to_owned()))
                    })
                    .map(|receiver| (*target, receiver))
            }
            _ => None,
        }
    }

    fn java_declared_receiver(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return None;
        }
        if let Some((owner, value)) = self.java_value_receiver(source, receiver, depth + 1) {
            self.java_declared_receiver(owner, &value, depth + 1)
        } else if matches!(
            receiver,
            JavaReceiver::Type(_)
                | JavaReceiver::MethodResultBound(_)
                | JavaReceiver::Parameterized { .. }
                | JavaReceiver::Array(_)
                | JavaReceiver::ArrayOf(_)
                | JavaReceiver::This
                | JavaReceiver::Super
                | JavaReceiver::BoundType { .. }
                | JavaReceiver::BoundVariable { .. }
                | JavaReceiver::Intersection(_)
        ) {
            Some((source, receiver.clone()))
        } else {
            None
        }
    }

    /// Substitute member type parameters at the declaring class's exact syntax site.
    /// Nested arguments retain their own declaration context after substitution.
    fn java_member_projection(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        target: u32,
        template: &JavaReceiver,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return None;
        }
        let class = self.class_scope(target)?;
        let (context, value) =
            self.java_ancestor_receiver(
                source, receiver, JavaAncestor::Indexed(class), depth + 1, &mut HashSet::new(),
            )?;
        self.java_class_projection(context, &value, class, target, template, depth + 1)
    }

    /// Carry class arguments along proven parent identities, never by ordinal
    /// position in a subclass's unrelated parameter list.
    fn java_jdk_collection_preserves_element(path: &str, parent: &str) -> bool {
        matches!(
            (path, parent),
            ("java::util::List" | "java::util::Set", "java::util::Collection")
                | (
                    "java::util::List" | "java::util::Set" | "java::util::Collection",
                    "java::lang::Iterable"
                )
        )
    }

    fn java_ancestor_receiver(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        ancestor: JavaAncestor<'_>,
        depth: usize,
        visiting: &mut HashSet<u32>,
    ) -> Option<(u32, JavaReceiver)> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return None;
        }
        if matches!(receiver, JavaReceiver::Super) {
            // `super` retains the current class's substituted superclass;
            // start from its lexical instance to keep the class type variables.
            return self.java_ancestor_receiver(
                source,
                &JavaReceiver::This,
                ancestor,
                depth + 1,
                visiting,
            );
        }
        let (context, value) = self.java_declared_receiver(source, receiver, depth + 1)?;
        let classes = self.java_receiver_classes(context, &value, depth + 1);
        if classes.is_empty() {
            if let (
                JavaAncestor::External(parent),
                JavaReceiver::Parameterized { path, arguments },
            ) = (ancestor, &value)
            {
                let path = self.java_invocation_identity(context, path, 0)?;
                if Self::java_jdk_collection_preserves_element(&path, parent) && arguments.len() == 1 {
                    return Some((
                        context,
                        JavaReceiver::Parameterized {
                            path: parent.to_owned(),
                            arguments: arguments.clone(),
                        },
                    ));
                }
            }
        }
        let [class] = classes.as_slice() else {
            return None;
        };
        let class = *class;
        if matches!(ancestor, JavaAncestor::Indexed(ancestor) if class == ancestor) {
            return Some((context, value));
        }
        if !visiting.insert(class) {
            return None;
        }
        let symbol = &self.syms[class as usize];
        let java = self.files[symbol.file as usize].java.as_ref()?;
        let mut found = None;
        for (template, site) in java.parent_receivers(symbol.java_site) {
            let parents = self.resolve_java_type_reference(
                class,
                self.namespace_of(class),
                &site.path,
                Some(class),
                Some(TypeReference::Position(site.position)),
            );
            let parent = match parents.as_slice() {
                [parent] if self.parents_of(class).is_some_and(|known| known.contains(parent)) => {
                    JavaAncestor::Indexed(*parent)
                }
                [] => match ancestor {
                    JavaAncestor::External(path)
                        if self.java_invocation_identity_at(class, &site.path, 0, Some(site.position))
                            .is_some_and(|parent| {
                                parent == path || Self::java_jdk_collection_preserves_element(&parent, path)
                            }) =>
                    {
                        JavaAncestor::External(path)
                    }
                    _ => continue,
                },
                _ => continue,
            };
            let (owner, projected) =
                self.java_class_projection(context, &value, class, class, template, depth + 1)?;
            let arguments = match projected {
                JavaReceiver::Parameterized { arguments, .. } => Some(
                    arguments
                        .into_iter()
                        .map(|argument| {
                            argument.map(|argument| {
                                self.java_bind_receiver_site(owner, &argument, site, depth + 1)
                            })
                        })
                        .collect(),
                ),
                JavaReceiver::Type(_) => None,
                _ => continue,
            };
            let candidate = match parent {
                JavaAncestor::Indexed(parent) => {
                    let value = JavaReceiver::BoundType { class: parent, arguments };
                    self.java_ancestor_receiver(owner, &value, ancestor, depth + 1, visiting)
                }
                JavaAncestor::External(path) => arguments.map(|arguments| (
                    owner,
                    JavaReceiver::Parameterized { path: path.to_owned(), arguments },
                )),
            };
            if let Some(candidate) = candidate {
                if found
                    .as_ref()
                    .is_some_and(|previous| !Self::java_same_projection(previous, &candidate))
                {
                    visiting.remove(&class);
                    return None;
                }
                found = Some(candidate);
            }
        }
        visiting.remove(&class);
        found
    }

    fn java_same_projection(
        left: &(u32, JavaReceiver),
        right: &(u32, JavaReceiver),
    ) -> bool {
        // Bound declarations and arguments retain their identities across lexical scopes.
        left == right || left.1 == right.1 && Self::java_projection_is_bound(&left.1)
    }

    fn java_projection_is_bound(value: &JavaReceiver) -> bool {
        match value {
            JavaReceiver::BoundType { arguments, .. } => arguments
                .as_deref()
                .unwrap_or_default()
                .iter()
                .flatten()
                .all(|argument| matches!(argument, JavaReceiver::Unknown)
                    || Self::java_projection_is_bound(argument)),
            JavaReceiver::Parameterized { path, arguments } if path.starts_with("java::") => {
                arguments.iter().flatten().all(Self::java_projection_is_bound)
            }
            JavaReceiver::Type(path) => path.starts_with("java::") || Self::java_primitive(path),
            JavaReceiver::ArrayOf(element) | JavaReceiver::UpperBound(element) => {
                Self::java_projection_is_bound(element)
            }
            JavaReceiver::BoundVariable { .. } => true,
            _ => false,
        }
    }

    fn java_type_parameter_receiver(
        &self,
        declaration: u32,
        parameter: &str,
    ) -> Option<(u32, JavaReceiver)> {
        let owner = &self.syms[declaration as usize];
        let java = self.files[owner.file as usize].java.as_ref()?;
        let bounds = java.type_bounds(&owner.name, owner.line, owner.java_site, parameter);
        let first = bounds.first()?;
        if bounds.len() > 1 {
            let classes = bounds
                .iter()
                .filter_map(|bound| {
                    let classes = self.resolve_java_type_reference(
                        declaration,
                        self.namespace_of(declaration),
                        &bound.path,
                        None,
                        Some(TypeReference::Position(bound.position)),
                    );
                    match classes.as_slice() {
                        [class] => Some(*class),
                        _ => None,
                    }
                })
                .collect::<Vec<_>>();
            if !classes.is_empty() {
                return Some((declaration, JavaReceiver::Intersection(classes)));
            }
        }
        Some((declaration, JavaReceiver::Type(first.path.clone())))
    }

    fn java_class_projection(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        class: u32,
        target: u32,
        template: &JavaReceiver,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return None;
        }
        let owner = &self.syms[class as usize];
        let java = self.files[owner.file as usize].java.as_ref()?;
        let count = java.type_parameter_count(&owner.name, owner.line, owner.java_site);
        let (_, value) = self.java_declared_receiver(source, receiver, depth + 1)?;
        let arguments = match &value {
            JavaReceiver::Parameterized { arguments, .. }
            | JavaReceiver::BoundType {
                arguments: Some(arguments),
                ..
            } => Some(arguments),
            _ => None,
        };
        if arguments.is_some_and(|arguments| arguments.len() != count) {
            return None;
        }
        match template {
            JavaReceiver::UpperBound(bound) => {
                let (owner, bound) =
                    self.java_class_projection(source, receiver, class, target, bound, depth + 1)?;
                Some((owner, JavaReceiver::UpperBound(Box::new(bound))))
            }
            JavaReceiver::ArrayOf(element) => {
                let (context, value) = self.java_class_projection(
                    source,
                    receiver,
                    class,
                    target,
                    element,
                    depth + 1,
                )?;
                Some((context, JavaReceiver::ArrayOf(Box::new(value))))
            }
            JavaReceiver::Parameter(parameter) => {
                let member = &self.syms[target as usize];
                if member.kind == "function"
                    && java
                        .parameter_index(&member.name, member.line, member.java_site, parameter)
                        .is_some()
                {
                    return java
                        .type_bound(&member.name, member.line, member.java_site, parameter)
                        .map(|bound| (target, JavaReceiver::Type(bound.to_owned())));
                }
                let index =
                    java.parameter_index(&owner.name, owner.line, owner.java_site, parameter)?;
                if let Some((context, value)) =
                    self.java_argument_receiver(source, receiver, index, depth + 1)
                {
                    return Some((
                        context,
                        self.java_qualified_receiver(context, &value, depth + 1),
                    ));
                }
                if matches!(value, JavaReceiver::This) {
                    return Some((
                        class,
                        JavaReceiver::BoundVariable {
                            declaration: class,
                            name: parameter.clone(),
                        },
                    ));
                }
                if arguments.is_some() {
                    self.java_type_parameter_receiver(class, parameter)
                } else {
                    java.type_bound(&owner.name, owner.line, owner.java_site, parameter)
                        .map(|path| (target, JavaReceiver::Type(path.to_owned())))
                }
            }
            JavaReceiver::Parameterized { path, arguments } => {
                // A raw generic owner erases a parameterized field to its raw
                // type. Its element cannot borrow a class parameter's bound.
                if count > 0
                    && matches!(
                        value,
                        JavaReceiver::Type(_)
                            | JavaReceiver::BoundType {
                                arguments: None,
                                ..
                            }
                    )
                {
                    return Some((target, JavaReceiver::Type(path.clone())));
                }
                let arguments = arguments
                    .iter()
                    .map(|argument| {
                        let (context, value) = self.java_class_projection(
                            source,
                            receiver,
                            class,
                            target,
                            argument.as_ref()?,
                            depth + 1,
                        )?;
                        Some(self.java_qualified_receiver(context, &value, depth + 1))
                    })
                    .collect();
                Some((
                    target,
                    JavaReceiver::Parameterized {
                        path: path.clone(),
                        arguments,
                    },
                ))
            }
            _ => Some((target, template.clone())),
        }
    }

    fn java_qualified_receiver(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        depth: usize,
    ) -> JavaReceiver {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return JavaReceiver::Unknown;
        }
        match receiver {
            JavaReceiver::ArrayOf(element) => JavaReceiver::ArrayOf(Box::new(
                self.java_qualified_receiver(source, element, depth + 1),
            )),
            JavaReceiver::UpperBound(bound) => JavaReceiver::UpperBound(Box::new(
                self.java_qualified_receiver(source, bound, depth + 1),
            )),
            JavaReceiver::Type(path) => {
                let classes = self.resolve_java_type(source, self.namespace_of(source), path, None);
                if let [class] = classes.as_slice() {
                    // A generic projection can carry this type into a different
                    // lexical scope. Keep its resolved declaration identity.
                    JavaReceiver::BoundType {
                        class: *class,
                        arguments: None,
                    }
                } else if classes.is_empty() {
                    self.java_lang_type_at(source, path, None)
                        .map_or_else(|| receiver.clone(), JavaReceiver::Type)
                } else {
                    receiver.clone()
                }
            }
            JavaReceiver::Parameterized { path, arguments } => {
                let arguments = arguments
                    .iter()
                    .map(|argument| {
                        argument.as_ref().map(|argument| {
                            self.java_qualified_receiver(source, argument, depth + 1)
                        })
                    })
                    .collect();
                let classes = self.resolve_java_type(source, self.namespace_of(source), path, None);
                if let [class] = classes.as_slice() {
                    JavaReceiver::BoundType {
                        class: *class,
                        arguments: Some(arguments),
                    }
                } else {
                    JavaReceiver::Parameterized {
                        path: path.clone(),
                        arguments,
                    }
                }
            }
            _ => receiver.clone(),
        }
    }

    fn java_argument_receiver(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        index: usize,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        let (owner, value) = self.java_declared_receiver(source, receiver, depth + 1)?;
        let arguments = match value {
            JavaReceiver::Parameterized { arguments, .. }
            | JavaReceiver::BoundType {
                arguments: Some(arguments),
                ..
            } => arguments,
            _ => return None,
        };
        Some((owner, arguments.get(index)?.clone()?))
    }

    fn java_element_receiver(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return None;
        }
        let kind = self.java_collection_kind(source, receiver, depth + 1)?;
        if let Some(value) = self.java_argument_receiver(
            source,
            receiver,
            usize::from(matches!(kind.as_str(), "Map" | "Function" | "Entry")),
            depth + 1,
        ) {
            return Some(value);
        }
        if let JavaReceiver::Invocation {
            receiver: Some(receiver),
            name,
            ..
        } = receiver
        {
            if matches!(
                name.as_str(),
                "stream"
                    | "filter"
                    | "peek"
                    | "sorted"
                    | "limit"
                    | "skip"
                    | "distinct"
                    | "findFirst"
                    | "findAny"
                    | "toList"
                    | "iterator"
            ) {
                return self.java_element_receiver(source, receiver, depth + 1);
            }
        }
        None
    }

    fn java_array_element_classes(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        depth: usize,
    ) -> Vec<u32> {
        if depth >= JAVA_RECEIVER_RESOLUTION_DEPTH {
            return Vec::new();
        }
        if let Some((owner, element)) =
            self.java_array_element_receiver(source, receiver, depth + 1)
        {
            return self.java_receiver_classes(owner, &element, depth + 1);
        }
        match receiver {
            JavaReceiver::Array(Some(element)) => {
                self.resolve_java_type(source, self.namespace_of(source), element, None)
            }
            JavaReceiver::Invocation {
                receiver,
                name,
                line,
                arguments,
                ..
            } => {
                if name == "values" && *arguments == 0 {
                    let classes = receiver
                        .as_deref()
                        .map(|receiver| self.java_receiver_classes(source, receiver, depth + 1))
                        .unwrap_or_else(|| self.class_scope(source).into_iter().collect());
                    if let [class] = classes.as_slice() {
                        if self.syms[*class as usize].kind == "enum" {
                            return classes;
                        }
                    }
                }
                let targets = self.java_invocation_targets(
                    source,
                    receiver.as_deref(),
                    name,
                    *line,
                    *arguments,
                    depth + 1,
                );
                let [target] = targets.as_slice() else {
                    return Vec::new();
                };
                let symbol = &self.syms[*target as usize];
                self.files[symbol.file as usize]
                    .java
                    .as_ref()
                    .and_then(|java| {
                        java.return_receiver(&symbol.name, symbol.line, symbol.java_site)
                    })
                    .map(|returned| self.java_array_element_classes(*target, returned, depth + 1))
                    .unwrap_or_default()
            }
            _ => Vec::new(),
        }
    }

    fn java_array_element_receiver(
        &self,
        source: u32,
        receiver: &JavaReceiver,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        let (owner, value) = self.java_declared_receiver(source, receiver, depth + 1)?;
        match value {
            JavaReceiver::ArrayOf(element) => Some((owner, *element)),
            JavaReceiver::Array(Some(element)) => Some((owner, JavaReceiver::Type(element))),
            _ => None,
        }
    }

    /// A lexical name stays a type candidate until an inherited field is proven.
    fn java_value_receiver_at(&self, file: u32, source: u32, line: i64, name: &str) -> bool {
        self.files[file as usize].java.as_ref().is_some_and(|java| {
            java.value_receiver(line, name)
                || java
                    .lexical_receiver_boundaries(line, name)
                    .iter()
                    .any(|boundary| {
                        !self
                            .java_field_targets(
                                source,
                                &JavaReceiver::Type(boundary.clone()),
                                name,
                                0,
                            )
                            .is_empty()
                    })
        })
    }

    fn resolve_java_expression_call(
        &self,
        file: u32,
        source: u32,
        name: &str,
        line: i64,
    ) -> Option<Result<Resolution, DropReason>> {
        let java = self.files[file as usize].java.as_ref()?;
        let owner = &self.syms[source as usize];
        let call = java.expression_call(&owner.name, owner.line, owner.java_site, line, name)?;
        let calls = match call {
            Some(call) => std::slice::from_ref(call),
            None => java.expression_variants(&owner.name, owner.line, owner.java_site, line, name),
        };
        let calls: Vec<_> = calls
            .iter()
            .filter(|call| Some(call.owner_site) == owner.java_site)
            .collect();
        let mut common = None;
        let mut distinct_sites = Vec::new();
        let mut exact_sites = true;
        let mut differing_targets = false;
        for call in &calls {
            let declared_classes = call.receiver_site.as_ref().map(|site| {
                // Captures retain the declaring callable/type, rather than the
                // nested callable where the receiver is used. Source-order
                // ordinals distinguish overloads sharing a declaration line.
                let Some(owner) = self.java_receiver_site_owner(source, site) else {
                    return Vec::new();
                };
                // The site binds nominal components, but an array receiver
                // must retain its dimensions before member lookup.
                let receiver = self.java_bind_receiver_site(owner, &call.receiver, site, 0);
                self.java_receiver_classes(owner, &receiver, 0)
            });
            let type_classes = call.qualifier_type.as_deref().map(|path| {
                // Qualified types share the syntax of field accesses. Bind
                // values first at the root and along each prefix.
                let mut receiver = &call.receiver;
                while let JavaReceiver::Field {
                    receiver: prefix, ..
                } = receiver
                {
                    receiver = prefix;
                }
                match receiver {
                    JavaReceiver::Type(_) => {}
                    JavaReceiver::LexicalName { name, boundary }
                        if self
                            .java_field_targets(
                                source,
                                &JavaReceiver::Type(boundary.clone()),
                                name,
                                0,
                            )
                            .is_empty() => {}
                    _ => return Vec::new(),
                }
                let mut prefix = String::new();
                for part in path.split("::") {
                    if !prefix.is_empty() {
                        if !self
                            .java_field_targets(
                                source,
                                &JavaReceiver::Type(prefix.clone()),
                                part,
                                0,
                            )
                            .is_empty()
                        {
                            return Vec::new();
                        }
                        prefix.push_str("::");
                    }
                    prefix.push_str(part);
                }
                self.resolve_java_type_at(
                    source,
                    self.namespace_of(source),
                    path,
                    None,
                    call.arguments.map(|_| line),
                )
            });
            let type_classes = declared_classes.or(type_classes).or_else(|| {
                if call.arguments.is_none() {
                    return None;
                }
                let path = match &call.receiver {
                    JavaReceiver::Type(path) => path,
                    JavaReceiver::LexicalName { name, boundary }
                        if self
                            .java_field_targets(
                                source,
                                &JavaReceiver::Type(boundary.clone()),
                                name,
                                0,
                            )
                            .is_empty() =>
                    {
                        name
                    }
                    _ => return None,
                };
                // Only syntax-confirmed type qualifiers use the call site.
                // A variable's declared type belongs to its declaration site.
                java.type_reference(line, path)
                    .and_then(Option::as_ref)
                    .map(|_| {
                        self.resolve_java_type_at(
                            source,
                            self.namespace_of(source),
                            path,
                            None,
                            Some(line),
                        )
                    })
            });
            let qualifier_is_type = call.receiver_site.is_none()
                && type_classes
                    .as_ref()
                    .is_some_and(|classes| !classes.is_empty());
            let classes = if call.receiver_site.is_some() {
                type_classes.unwrap_or_default()
            } else {
                type_classes
                    .filter(|classes| !classes.is_empty())
                    .unwrap_or_else(|| self.java_receiver_classes(source, &call.receiver, 0))
            };
            let arguments = call.argument_types.as_deref();
            let mut targets = self.java_value_members_matching(
                source,
                (source, &call.receiver, 0),
                &classes,
                name,
                call.arguments,
                |target| {
                    if call.arguments.is_none() {
                        return true;
                    }
                    if qualifier_is_type && call.qualifier_type.is_some() {
                        let symbol = &self.syms[target as usize];
                        let is_static =
                            self.files[symbol.file as usize]
                                .java
                                .as_ref()
                                .is_some_and(|java| {
                                    java.is_static_method(
                                        &symbol.name,
                                        symbol.line,
                                        symbol.java_site,
                                    )
                                });
                        if !is_static {
                            return false;
                        }
                    }
                    arguments.is_none_or(|arguments| {
                        (0..3).any(|phase| {
                            self.java_invocation_applicability(
                                source, target, name, line, arguments, phase,
                            ) != Some(false)
                        })
                    })
                },
            );
            if let Some(arguments) = arguments {
                self.java_narrow_targets_for_arguments(source, name, line, &mut targets, arguments);
            }
            if let Some(context) = &call.reference_context {
                if let Some(inputs) = self
                    .java_callback_context_valid(source, context)
                    .then(|| self.java_functional_arity(source, context))
                    .flatten()
                {
                    targets.retain(|&target| {
                        let symbol = &self.syms[target as usize];
                        let Some(java) = &self.files[symbol.file as usize].java else {
                            return false;
                        };
                        let unbound = qualifier_is_type
                            && !java.is_static_method(&symbol.name, symbol.line, symbol.java_site);
                        inputs
                            .checked_sub(usize::from(unbound))
                            .is_some_and(|arguments| {
                                java.accepts_arguments_at(
                                    &symbol.name,
                                    symbol.line,
                                    symbol.java_callable_ordinal,
                                    arguments,
                                ) && (0..arguments).all(|index| {
                                    let Some(input) = Self::java_functional_input(
                                        context,
                                        index + usize::from(unbound),
                                    ) else {
                                        return true;
                                    };
                                    let Some(parameter) = java.reference_parameter(
                                        &symbol.name,
                                        symbol.line,
                                        symbol.java_site,
                                        index,
                                    ) else {
                                        return true;
                                    };
                                    self.java_reference_input_compatible(
                                        source, input, target, parameter,
                                    )
                                })
                            })
                    });
                    let exact: Vec<_> = targets
                        .iter()
                        .copied()
                        .filter(|&target| {
                            let symbol = &self.syms[target as usize];
                            let Some(java) = &self.files[symbol.file as usize].java else {
                                return false;
                            };
                            // Unbound instance references also consume a receiver;
                            // leave that separate conversion to existing binding.
                            if qualifier_is_type
                                && !java.is_static_method(
                                    &symbol.name,
                                    symbol.line,
                                    symbol.java_site,
                                )
                            {
                                return false;
                            }
                            let Some(parameters) = self.java_invocation_formals(target, inputs, 0)
                            else {
                                return false;
                            };
                            parameters.iter().enumerate().all(|(index, parameter)| {
                                Self::java_functional_input(context, index)
                                    .zip(parameter.as_deref())
                                    .and_then(|(input, parameter)| {
                                        let (owner, input) =
                                            self.java_receiver_invocation_type(source, input)?;
                                        self.java_invocation_identity(owner, &input, 0).zip(
                                            self.java_invocation_identity(target, parameter, 0),
                                        )
                                    })
                                    .is_some_and(|(input, parameter)| input == parameter)
                            })
                        })
                        .collect();
                    if !exact.is_empty() {
                        targets = exact;
                    }
                }
            }
            targets.sort_unstable();
            // Each variant carries its own arguments. Only merge call sites
            // whose individual receiver and overload resolution is unique.
            exact_sites &= (call.arguments.is_none() || arguments.is_some()) && targets.len() <= 1;
            distinct_sites.extend(targets.iter().copied());
            // An unindexed library call cannot erase a separate resolved call.
            if targets.is_empty() {
                continue;
            }
            if common.as_ref().is_some_and(|previous| *previous != targets) {
                differing_targets = true;
                if !exact_sites {
                    return Some(Err(DropReason::ReceiverUnresolved));
                }
            }
            common = Some(targets);
        }
        if differing_targets && !exact_sites {
            return Some(Err(DropReason::ReceiverUnresolved));
        }
        let targets = if exact_sites {
            distinct_sites.sort_unstable();
            distinct_sites.dedup();
            distinct_sites
        } else {
            common.unwrap_or_default()
        };
        if targets.len() > 1 && exact_sites {
            return Some(Ok(Resolution::new(Confidence::Scoped, targets)));
        }
        Some(match targets.len() {
            0 => Err(DropReason::ReceiverUnresolved),
            1 => {
                let confidence = if calls
                    .iter()
                    .any(|call| call.receiver_site.is_some() && call.arguments.is_some())
                {
                    Confidence::Scoped
                } else if self.syms[targets[0] as usize].file == file {
                    Confidence::Local
                } else {
                    Confidence::Scoped
                };
                Ok(Resolution::new(confidence, targets))
            }
            _ => Ok(Resolution::new(Confidence::Ambiguous, targets)),
        })
    }

    /// Check negative assignability only when a source class has no parents.
    /// Unknown library ancestry, generic bounds and boxing stay unresolved.
    fn java_reference_input_compatible(
        &self,
        source: u32,
        input: &JavaReceiver,
        target: u32,
        parameter: &JavaReceiver,
    ) -> bool {
        if let (Some((input_owner, input)), Some((parameter_owner, parameter))) = (
            self.java_receiver_invocation_type(source, input),
            self.java_receiver_invocation_type(target, parameter),
        ) {
            if let Some(compatible) = self.java_invocation_conversion(
                input_owner,
                &input,
                parameter_owner,
                &parameter,
                true,
                0,
            ) {
                return compatible;
            }
        }
        let input_classes = self.java_receiver_classes(source, input, 0);
        let [input_class] = input_classes.as_slice() else {
            return true;
        };
        let input_symbol = &self.syms[*input_class as usize];
        let no_parents = input_symbol.kind == "class"
            && self.files[input_symbol.file as usize]
                .java
                .as_ref()
                .and_then(|java| java.parent_types_at(input_symbol.java_site))
                .is_some_and(|parents| parents.is_empty());
        if !no_parents {
            return true;
        }
        let parameter_classes = self.java_receiver_classes(target, parameter, 0);
        if !parameter_classes.is_empty() {
            return parameter_classes.contains(input_class)
                || parameter_classes
                    .iter()
                    .any(|&class| self.syms[class as usize].qual == "java::lang::Object");
        }
        // A parentless project class cannot be a JDK collection. This avoids
        // attaching an instance getter reference to a static List overload.
        self.java_collection_kind(target, parameter, 0).is_none()
    }

    fn java_source_callback_input(
        &self,
        source: u32,
        callback: &JavaReceiver,
        input: usize,
        inputs: usize,
        depth: usize,
    ) -> Option<(u32, JavaReceiver)> {
        let (target, template, _) =
            self.java_source_callback_template(source, callback, Some(input), Some(inputs), depth)?;
        self.java_member_projection(source, callback, target, template, depth + 1)
    }

    /// Keep a factory's method variables distinct from like-named variables
    /// on the SAM's declaring interface while projecting inherited members.
    fn java_callback_factory_slots(
        &self,
        factory: u32,
        mut value: JavaReceiver,
        bind: bool,
    ) -> JavaReceiver {
        let is_method_variable = bind && self.java_has_method_variable(factory, &value);
        match &mut value {
            JavaReceiver::Parameter(name) if is_method_variable => {
                return JavaReceiver::BoundVariable { declaration: factory, name: name.clone() };
            }
            JavaReceiver::BoundVariable { declaration, name } if !bind && *declaration == factory => {
                return JavaReceiver::Parameter(name.clone());
            }
            JavaReceiver::Parameterized { arguments, .. }
            | JavaReceiver::BoundType { arguments: Some(arguments), .. } => {
                for argument in arguments.iter_mut() {
                    *argument = argument.take().map(|value| {
                        self.java_callback_factory_slots(factory, value, bind)
                    });
                }
            }
            JavaReceiver::ArrayOf(element) | JavaReceiver::UpperBound(element) => {
                let value = std::mem::replace(&mut **element, JavaReceiver::Unknown);
                **element = self.java_callback_factory_slots(factory, value, bind);
            }
            _ => {}
        }
        value
    }

    fn java_has_distinct_abstract_methods(&self, class: u32) -> bool {
        let interface = &self.syms[class as usize];
        let file = &self.files[interface.file as usize];
        let Some(java) = file.java.as_ref().filter(|_| interface.kind == "interface") else {
            return false;
        };
        // Distinct declared names cannot describe the same abstract method.
        // Object methods do not count toward the single abstract method.
        let mut names = file.symbols.iter().map(|&member| &self.syms[member as usize])
            .filter(|member| {
                member.container == Some(class)
                    && java.direct_interface_method(member.java_site)
                    && java.bodyless_method(member.java_site)
                    && !matches!(member.name.as_str(), "equals" | "hashCode" | "toString")
            })
            .map(|member| member.name.as_str());
        names.next().is_some_and(|first| names.any(|name| name != first))
    }

    fn java_source_callback_template(
        &self,
        source: u32,
        callback: &JavaReceiver,
        input: Option<usize>,
        inputs: Option<usize>,
        depth: usize,
    ) -> Option<(u32, &JavaReceiver, usize)> {
        if depth > 32 {
            return None;
        }
        let classes = self.java_receiver_classes(source, callback, depth + 1);
        let [class] = classes.as_slice() else {
            return None;
        };
        let interface = &self.syms[*class as usize];
        let file = &self.files[interface.file as usize];
        let java = file.java.as_ref()?;
        if interface.kind != "interface" {
            return None;
        }
        let members = file.symbols.iter().copied().filter(|&member| {
            let symbol = &self.syms[member as usize];
            symbol.kind == "function"
                && symbol.container == Some(*class)
                && java.direct_interface_method(symbol.java_site)
        });
        let parents = java.parent_types_at(interface.java_site)?;
        let declarations = java.parent_receivers(interface.java_site);
        if !parents
            .iter()
            .map(String::as_str)
            .eq(declarations.iter().map(|(_, site)| site.path.as_str()))
        {
            return None;
        }
        // These JDK interfaces contribute no abstract method to the SAM.
        let mut inherited = declarations.iter().filter(|(_, site)| {
            !matches!(
                self.java_invocation_identity_at(*class, &site.path, 0, Some(site.position))
                    .as_deref(),
                Some("java::io::Serializable" | "java::lang::Cloneable")
            )
        });
        if let Some((template, site)) = inherited.next() {
            if inherited.next().is_some() {
                return None;
            }
            let parent = JavaReceiver::Type(site.path.clone());
            let function_arity = [
                ("java::util::function::Function", 1),
                ("java::util::function::BiFunction", 2),
            ]
            .into_iter()
            .find_map(|(path, arity)| self.java_is_factory(*class, &parent, path).then_some(arity));
            if let Some(arity) = function_arity.filter(|&arity| {
                inputs.is_none_or(|inputs| inputs == arity)
                    && !members.clone().any(|member| {
                        let symbol = &self.syms[member as usize];
                        !java.is_static_method(&symbol.name, symbol.line, symbol.java_site)
                            && (symbol.name == "apply" || java.bodyless_method(symbol.java_site))
                    })
            }) {
                let parameter = match input {
                    Some(input) => Self::java_functional_input(template, input)?,
                    None => {
                        let JavaReceiver::Parameterized { arguments, .. } = template else {
                            return None;
                        };
                        arguments.last()?.as_ref()?
                    }
                };
                return Some((*class, parameter, arity));
            }
            if members.clone().all(|member| {
                let symbol = &self.syms[member as usize];
                java.is_static_method(&symbol.name, symbol.line, symbol.java_site)
            }) {
                return self.java_source_callback_template(*class, template, input, inputs, depth + 1);
            }
            let library_method =
                if self.java_is_factory(*class, &parent, "java::util::function::Predicate") {
                    Some(("test", "boolean", 1))
                } else if self.java_is_factory(*class, &parent, "java::util::function::BiConsumer")
                {
                    Some(("accept", "void", 2))
                } else {
                    None
                };
            let overrides_inherited_method = if let Some((method, result, arity)) = library_method {
                members.clone().any(|member| {
                    let symbol = &self.syms[member as usize];
                    symbol.name == method
                        && !java.bodyless_method(symbol.java_site)
                        && !java.is_static_method(&symbol.name, symbol.line, symbol.java_site)
                        && java.return_type(&symbol.name, symbol.line, symbol.java_site)
                            == Some(result)
                        && java
                            .invocation_signature_at(
                                &symbol.name,
                                symbol.line,
                                symbol.java_callable_ordinal,
                            )
                            .is_some_and(|(parameters, variadic)| {
                                parameters.len() == arity && !variadic
                            })
                        && (0..arity).all(|index| {
                            Self::java_functional_input(template, index).is_some_and(|input| {
                                java.reference_parameter(
                                    &symbol.name,
                                    symbol.line,
                                    symbol.java_site,
                                    index,
                                ) == Some(input)
                            })
                        })
                })
            } else {
                self.java_source_methods_cover_parent(*class, template, site, members.clone())
            };
            if !overrides_inherited_method {
                return None;
            }
        }
        let mut methods =
            members.filter(|&member| java.bodyless_method(self.syms[member as usize].java_site));
        let method = methods.next()?;
        let symbol = &self.syms[method as usize];
        if methods.next().is_some()
            || matches!(symbol.name.as_str(), "equals" | "hashCode" | "toString")
            || !java
                .method_type_parameters(&symbol.name, symbol.line, symbol.java_site)
                .is_empty()
        {
            return None;
        }
        let (parameters, _) =
            java.invocation_signature_at(&symbol.name, symbol.line, symbol.java_callable_ordinal)?;
        if inputs.is_some_and(|inputs| parameters.len() != inputs) {
            return None;
        }
        let template = match input {
            Some(input) => java.reference_parameter(&symbol.name, symbol.line, symbol.java_site, input)?,
            None => java.return_receiver(&symbol.name, symbol.line, symbol.java_site)?,
        };
        Some((method, template, parameters.len()))
    }

    fn java_source_methods_cover_parent(
        &self,
        child: u32,
        parent_type: &JavaReceiver,
        site: &ReceiverTypeSite,
        members: impl Iterator<Item = u32> + Clone,
    ) -> bool {
        let parents = self.resolve_java_type_reference(
            child,
            self.namespace_of(child),
            &site.path,
            None,
            Some(TypeReference::Position(site.position)),
        );
        let [parent] = parents.as_slice() else {
            return false;
        };
        let owner = &self.syms[*parent as usize];
        let file = &self.files[owner.file as usize];
        let child_java = self.files[self.syms[child as usize].file as usize]
            .java
            .as_ref();
        let (Some(java), Some(child_java)) = (file.java.as_ref(), child_java) else {
            return false;
        };
        if owner.kind != "interface"
            || !java
                .parent_types_at(owner.java_site)
                .is_some_and(|parents| parents.iter().all(|path| {
                    matches!(
                        self.java_invocation_identity(*parent, path, 0).as_deref(),
                        Some("java::io::Serializable" | "java::lang::Cloneable")
                    )
                }))
        {
            return false;
        }
        file.symbols
            .iter()
            .copied()
            .filter(|&method| {
                let method = &self.syms[method as usize];
                method.container == Some(*parent) && java.bodyless_method(method.java_site)
            })
            .all(|method| {
                let base = &self.syms[method as usize];
                let Some((parameters, variadic)) =
                    java.invocation_signature_at(&base.name, base.line, base.java_callable_ordinal)
                else {
                    return false;
                };
                members.clone().any(|candidate| {
                    let default = &self.syms[candidate as usize];
                    default.name == base.name
                        && !child_java.is_static_method(&default.name, default.line, default.java_site)
                        && child_java
                            .invocation_signature_at(
                                &default.name,
                                default.line,
                                default.java_callable_ordinal,
                            )
                            .is_some_and(|(actual, actual_variadic)| {
                                actual_variadic == variadic
                                    && actual.len() == parameters.len()
                                    && actual.iter().zip(parameters).enumerate().all(|(index, (actual, expected))| {
                                        if let Some((parent_parameter, child_parameter)) = java
                                            .reference_parameter(&base.name, base.line, base.java_site, index)
                                            .zip(child_java.reference_parameter(
                                                &default.name, default.line, default.java_site, index,
                                            ))
                                        {
                                            if let (
                                                JavaReceiver::Parameter(name),
                                                JavaReceiver::Parameterized { arguments, .. },
                                            ) = (parent_parameter, parent_type)
                                            {
                                                if java.parameter_index(
                                                    &owner.name, owner.line, owner.java_site, name,
                                                ).and_then(|index| arguments.get(index))
                                                    .and_then(Option::as_ref) == Some(child_parameter)
                                                {
                                                    return true;
                                                }
                                            }
                                            if self.java_class_projection(
                                                child, parent_type, *parent, method, parent_parameter, 0,
                                            ).is_some_and(|(_, projected)| &projected == child_parameter) {
                                                return true;
                                            }
                                        }
                                        actual
                                            .as_deref()
                                            .and_then(|ty| {
                                                self.java_invocation_identity(candidate, ty, 0)
                                            })
                                            .zip(expected.as_deref().and_then(|ty| {
                                                self.java_invocation_identity(method, ty, 0)
                                            }))
                                            .is_some_and(|(actual, expected)| actual == expected)
                                    })
                            })
                })
            })
    }

    fn java_functional_input(context: &JavaReceiver, index: usize) -> Option<&JavaReceiver> {
        let JavaReceiver::Parameterized { path, arguments } = context else {
            return None;
        };
        let name = path.rsplit("::").next()?;
        let generic_index = match name {
            "BinaryOperator" => 0,
            "Function" | "Consumer" | "Predicate" | "UnaryOperator" | "ToIntFunction"
            | "ToLongFunction" | "ToDoubleFunction" | "BiFunction" | "BiConsumer"
            | "BiPredicate" | "ToIntBiFunction" | "ToLongBiFunction" | "ToDoubleBiFunction" => {
                index
            }
            "ObjIntConsumer" | "ObjLongConsumer" | "ObjDoubleConsumer" if index == 0 => 0,
            // Primitive-specialized functions carry only a generic result type.
            _ => return None,
        };
        arguments.get(generic_index)?.as_ref()
    }

    fn java_functional_arity(&self, source: u32, context: &JavaReceiver) -> Option<usize> {
        let path = match context {
            JavaReceiver::Type(path) | JavaReceiver::Parameterized { path, .. } => path,
            _ => return None,
        };
        let name = path.rsplit("::").next()?;
        let inputs = match name {
            "Supplier" | "IntSupplier" | "LongSupplier" | "DoubleSupplier" | "BooleanSupplier" => 0,
            "Function"
            | "Consumer"
            | "Predicate"
            | "UnaryOperator"
            | "ToIntFunction"
            | "ToLongFunction"
            | "ToDoubleFunction"
            | "IntFunction"
            | "LongFunction"
            | "DoubleFunction"
            | "IntConsumer"
            | "LongConsumer"
            | "DoubleConsumer"
            | "IntPredicate"
            | "LongPredicate"
            | "DoublePredicate"
            | "IntUnaryOperator"
            | "LongUnaryOperator"
            | "DoubleUnaryOperator" => 1,
            "BiFunction"
            | "BiConsumer"
            | "BiPredicate"
            | "BinaryOperator"
            | "ToIntBiFunction"
            | "ToLongBiFunction"
            | "ToDoubleBiFunction"
            | "IntBinaryOperator"
            | "LongBinaryOperator"
            | "DoubleBinaryOperator"
            | "ObjIntConsumer"
            | "ObjLongConsumer"
            | "ObjDoubleConsumer" => 2,
            _ => return None,
        };
        self.java_is_factory(
            source,
            &JavaReceiver::Type(path.clone()),
            &format!("java::util::function::{name}"),
        )
        .then_some(inputs)
    }

    /// Java library callback signatures require a matching receiver.
    fn java_callback_context_valid(&self, source: u32, context: &JavaReceiver) -> bool {
        let (receiver, operation) = match Self::java_functional_input(context, 0) {
            Some(JavaReceiver::Element { receiver, operation }) => (receiver, operation),
            Some(input @ JavaReceiver::Callback { .. }) => {
                return self.java_declared_receiver(source, input, 0).is_some();
            }
            _ => return true,
        };
        let kind = self.java_collection_kind(source, receiver, 0);
        match operation.as_str() {
            "forEach" => matches!(
                kind.as_deref(),
                Some("List" | "Collection" | "Set" | "Iterable" | "Stream")
            ),
            "stream-element" => matches!(kind.as_deref(), Some("Stream" | "Optional")),
            "future-element" => kind.as_deref() == Some("CompletableFuture"),
            _ => false,
        }
    }

    /// Constructor references consume SAM inputs without an instance receiver.
    fn java_constructor_reference_inputs(
        &self,
        source: u32,
        context: &JavaReceiver,
    ) -> Option<Vec<Option<InvocationArgument>>> {
        if !self.java_callback_context_valid(source, context) {
            return None;
        }
        let count = self.java_functional_arity(source, context)?;
        let path = match context {
            JavaReceiver::Type(path) | JavaReceiver::Parameterized { path, .. } => path,
            _ => return None,
        };
        let primitive = match path.rsplit("::").next()? {
            "IntFunction" | "IntConsumer" | "IntPredicate" | "IntUnaryOperator"
            | "IntBinaryOperator" => Some("int"),
            "LongFunction" | "LongConsumer" | "LongPredicate" | "LongUnaryOperator"
            | "LongBinaryOperator" => Some("long"),
            "DoubleFunction"
            | "DoubleConsumer"
            | "DoublePredicate"
            | "DoubleUnaryOperator"
            | "DoubleBinaryOperator" => Some("double"),
            _ => None,
        };
        Some(
            (0..count)
                .map(|index| {
                    primitive
                        .map(|ty| InvocationArgument::Type(ty.to_owned()))
                        .or_else(|| {
                            Self::java_functional_input(context, index)
                                .cloned()
                                .map(InvocationArgument::Value)
                        })
                })
                .collect(),
        )
    }

    fn resolve_reference(
        &self,
        file: u32,
        source: u32,
        name: &str,
        line: i64,
        context: Option<&str>,
    ) -> Result<Resolution, DropReason> {
        let node = &self.files[file as usize];
        let owner = &self.syms[source as usize];
        if let Some(variants) = node
            .java
            .as_ref()
            .and_then(|java| {
                java.constructor_variants(&owner.name, owner.line, owner.java_site, line, name)
            })
            .filter(|variants| {
                variants.len() > 1
                    || variants
                        .iter()
                        .any(|variant| variant.reference_context.is_some())
            })
        {
            let mut resolved = Resolution::new(Confidence::Scoped, Vec::new());
            for variant in variants {
                let reference_inputs = variant
                    .reference_context
                    .as_ref()
                    .and_then(|context| self.java_constructor_reference_inputs(source, context));
                let inputs = variant.inputs.as_ref().or(reference_inputs.as_ref());
                let reference_types = reference_inputs.as_ref().map(|inputs| {
                    inputs
                        .iter()
                        .map(|input| {
                            input.as_ref().and_then(|input| {
                                self.java_invocation_argument(source, input)
                                    .map(|(_, ty)| ty)
                            })
                        })
                        .collect::<Vec<_>>()
                });
                let classes = self.resolve_java_type_at(
                    source,
                    self.namespace_of(source),
                    &variant.call.receiver,
                    None,
                    Some(line),
                );
                let [class] = classes.as_slice() else {
                    continue;
                };
                resolved.targets.push(*class);
                let mut constructors = self.java_constructors(
                    source,
                    *class,
                    inputs.map(Vec::len).or(variant.call.arguments),
                );
                constructors.retain(|&target| {
                    let symbol = &self.syms[target as usize];
                    let java = self.files[symbol.file as usize].java.as_ref().unwrap();
                    (java.accepts_creation_types(
                        (&symbol.name, symbol.line, symbol.java_callable_ordinal),
                        variant
                            .creation_types
                            .as_deref()
                            .or(reference_types.as_deref()),
                    ) || inputs.is_some_and(|inputs| {
                        self.java_record_overload_for_arguments(source, target, name, line, inputs)
                    })) && inputs.is_none_or(|inputs| {
                        (0..3).any(|phase| {
                            self.java_invocation_applicability(
                                source, target, name, line, inputs, phase,
                            ) != Some(false)
                        })
                    })
                });
                if let Some(inputs) = inputs {
                    self.java_narrow_targets_for_arguments(
                        source,
                        name,
                        line,
                        &mut constructors,
                        inputs,
                    );
                }
                if constructors.len() == 1 {
                    resolved.targets.extend(constructors);
                } else {
                    resolved.alternatives.extend(constructors);
                }
            }
            resolved.targets.sort_unstable();
            resolved.targets.dedup();
            resolved.alternatives.sort_unstable();
            resolved.alternatives.dedup();
            resolved
                .alternatives
                .retain(|target| !resolved.targets.contains(target));
            return if resolved.targets.is_empty() {
                Err(DropReason::ReceiverUnresolved)
            } else {
                Ok(resolved)
            };
        }
        if let Some(Some(call)) = node
            .java
            .as_ref()
            .and_then(|java| {
                let owner = &self.syms[source as usize];
                java.constructor_call(&owner.name, owner.line, owner.java_site, line, name)
            })
            .filter(|call| {
                matches!(
                    call.as_ref().map(|call| call.receiver.as_str()),
                    Some("this" | "super")
                )
            })
        {
            let classes: Vec<_> = self
                .class_scope(source)
                .into_iter()
                .flat_map(|class| {
                    if call.receiver == "this" {
                        vec![class]
                    } else {
                        self.parents_of(class).cloned().unwrap_or_default()
                    }
                })
                .collect();
            let mut targets: Vec<_> = classes
                .iter()
                .flat_map(|class| self.java_constructors(source, *class, call.arguments))
                .filter(|&target| {
                    target != source && self.java_invocation_compatible(source, target, name, line)
                })
                .collect();
            self.java_narrow_invocation_targets(source, name, line, &mut targets);
            return match targets.len() {
                0 => Err(DropReason::ReceiverUnresolved),
                1 => Ok(Resolution::new(Confidence::Scoped, targets)),
                _ => Ok(Resolution::new(Confidence::Ambiguous, targets)),
            };
        }
        if let Some(Some(call)) = node.java.as_ref().and_then(|java| {
            let owner = &self.syms[source as usize];
            java.constructor_call(&owner.name, owner.line, owner.java_site, line, name)
        }) {
            let classes = self.resolve_java_type_at(
                source,
                self.namespace_of(source),
                &call.receiver,
                None,
                Some(line),
            );
            if let [class] = classes.as_slice() {
                let mut types = classes.clone();
                let mut constructors: Vec<_> = self
                    .java_constructors(source, *class, call.arguments)
                    .into_iter()
                    .filter(|&target| {
                        let symbol = &self.syms[target as usize];
                        let owner = &self.syms[source as usize];
                        self.files[symbol.file as usize]
                            .java
                            .as_ref()
                            .is_some_and(|java| {
                                node.java.as_ref().is_some_and(|call_java| {
                                    if !java.is_constructor(&symbol.name, symbol.line, symbol.java_site) { return false; }
                                    let compatible = java.constructor_parameters(&symbol.name, symbol.line, symbol.java_callable_ordinal)
                                        .zip(call_java.creation_arguments(&owner.name, owner.line, owner.java_site, line, name))
                                        .is_none_or(|(parameters, arguments)| parameters.iter().zip(arguments).all(|(parameter, argument)| {
                                            let Some(argument) = argument else { return true; };
                                            if argument == "java::lang::String" {
                                                if matches!(parameter.as_str(), "int" | "long" | "boolean" | "float" | "double" | "short" | "byte" | "char") {
                                                    return false;
                                                }
                                                if parameter == "String" {
                                                    return self.resolve_java_type(target, self.namespace_of(target), parameter, None).is_empty()
                                                        && !java.imports.iter().any(|import| import.ends_with("::String") && import != "java::lang::String");
                                                }
                                            }
                                            if matches!(argument.as_str(), "int" | "long" | "boolean")
                                                && matches!(parameter.as_str(), "String" | "java::lang::String") {
                                                return false;
                                            }
                                            true
                                        }));
                                    compatible && (java.accepts_creation(
                                        (&symbol.name, symbol.line, symbol.java_callable_ordinal),
                                        call_java,
                                        &owner.name,
                                        owner.line,
                                        owner.java_site,
                                        line,
                                    ) || self.java_record_overload_proven(source, target, name, line))
                                })
                            })
                    })
                    .filter(|&target| self.java_invocation_compatible(source, target, name, line))
                    .collect();
                self.java_narrow_invocation_targets(source, name, line, &mut constructors);
                let alternatives = if constructors.len() > 1 {
                    constructors
                } else {
                    types.extend(constructors);
                    Vec::new()
                };
                types.sort_unstable();
                types.dedup();
                // A creation uses both its class and its selected constructor.
                // These are two deterministic dependencies, not overload ambiguity.
                if !types.is_empty() {
                    let mut resolution = Resolution::new(Confidence::Scoped, types);
                    resolution.alternatives = alternatives;
                    return Ok(resolution);
                }
            }
        }
        if let Some(binding) = node
            .java
            .as_ref()
            .filter(|_| !self.java_value_receiver_at(file, source, line, name))
            .and_then(|java| java.type_reference(line, name))
        {
            let Some(path) = binding else {
                return Err(DropReason::QualifiedUnresolved);
            };
            let types = self.resolve_java_type_at(
                source,
                self.namespace_of(source),
                path,
                None,
                Some(line),
            );
            return match types.len() {
                0 => Err(DropReason::QualifiedUnresolved),
                1 => Ok(Resolution::new(Confidence::Scoped, types)),
                _ => Ok(Resolution::new(Confidence::Ambiguous, types)),
            };
        }
        if let Some(resolution) = self.resolve_java_parameter_call(file, source, name, line) {
            return resolution;
        }
        if let Some(resolution) = self.resolve_java_static_call(file, source, name, line) {
            return resolution;
        }
        let owner = &self.syms[source as usize];
        if owner.kind == "function" && owner.name == name {
            if let Some(arguments) = node.java.as_ref().and_then(|java| {
                java.recursive_arguments(&owner.name, owner.line, owner.java_site, line)
            }) {
                // A declaration and its recursive call may share a line.
                // Syntax and arity must establish the call before the generic
                // declaration/self-reference filters can discard its row.
                let mut targets: Vec<u32> = self
                    .by_qual
                    .get(&owner.qual)
                    .into_iter()
                    .flatten()
                    .copied()
                    .filter(|&candidate| {
                        let symbol = &self.syms[candidate as usize];
                        symbol.kind == "function"
                            && self.visible_from(file, candidate)
                            && self.files[symbol.file as usize]
                                .java
                                .as_ref()
                                .is_some_and(|java| {
                                    java.accepts_arguments_at(
                                        &symbol.name,
                                        symbol.line,
                                        symbol.java_callable_ordinal,
                                        arguments,
                                    ) && self
                                        .java_invocation_compatible(source, candidate, name, line)
                                })
                    })
                    .collect();
                self.java_narrow_invocation_targets(source, name, line, &mut targets);
                return match targets.len() {
                    0 => Err(DropReason::ReceiverUnresolved),
                    1 => Ok(Resolution::new(Confidence::Scoped, targets)),
                    _ => Ok(Resolution::new(Confidence::Ambiguous, targets)),
                };
            }
        }
        if let Some(resolution) = self.resolve_java_bare_call(file, source, name, line) {
            return resolution;
        }
        if let Some(resolution) = self.resolve_java_expression_call(file, source, name, line) {
            return resolution;
        }
        // Java's parsed call sites take precedence over the line heuristic.
        // A stored line can start with a text block's closing delimiter.
        let ruby = node.family == "ruby";
        let usage = classify_usage(context, name, ruby);
        match usage {
            Usage::Namespace => return Err(DropReason::Namespace),
            Usage::Label => return Err(DropReason::Label),
            Usage::Prose => return Err(DropReason::Prose),
            _ => {}
        }
        let mut cands = self.candidates(name, node.family, file);
        if node.java.is_some() {
            // Callable dependencies require invocation/reference syntax.
            // A component field read must not invent a call to its getter.
            cands.retain(|&candidate| self.syms[candidate as usize].kind != "function");
            if self.java_value_receiver_at(file, source, line, name) {
                cands.retain(|&candidate| !is_container_kind(&self.syms[candidate as usize].kind));
            }
        }
        if cands.iter().any(|&c| {
            let sym = &self.syms[c as usize];
            sym.file == file && sym.line == line
        }) {
            return Err(DropReason::Declaration);
        }
        if let Some(module) = &node.module {
            return self.resolve_in_module(file, source, name, usage, &cands, module);
        }
        if cands.is_empty() {
            // Column readers exist only at runtime: no code definition shares
            // the name, yet the model's table declares it.
            let on_instance = matches!(
                usage,
                Usage::Bare | Usage::Unseen | Usage::SelfReceiver | Usage::Symbol
            );
            return self
                .class_scope(source)
                .filter(|_| ruby && on_instance)
                .and_then(|class| self.resolve_column(class, source, name))
                .ok_or(DropReason::External);
        }
        let constant = name.chars().next().is_some_and(char::is_uppercase);
        match usage {
            Usage::Namespace | Usage::Label | Usage::Prose => unreachable!("handled above"),
            // A symbol names a method of the surrounding class (callbacks,
            // `send`, stubs); only the class and its ancestors can define it.
            Usage::Symbol => self
                .resolve_local(file, source, &cands)
                .or_else(|| self.resolve_in_class_scope(source, name))
                .ok_or(DropReason::External),
            Usage::Qualified { absolute, path } => {
                if let Some(outcome) = self.resolve_rust_path(file, source, path, name) {
                    return outcome;
                }
                let rel = if path.is_empty() {
                    name.to_string()
                } else {
                    format!("{path}::{name}")
                };
                let namespace = self.namespace_of(source);
                let family = node.family;
                let mut found = self.lexical_match(file, namespace, absolute, &rel, |c| {
                    self.family_of(c) == family
                });
                if found.is_empty() && !absolute {
                    found = self.suffix_match(&rel, &cands);
                }
                // The qualifier names a namespace no candidate lives in:
                // `Vec::new` is not the project's own `new`.
                self.pick(source, found, Confidence::Scoped)
                    .ok_or(DropReason::QualifiedUnresolved)
            }
            Usage::SelfReceiver => {
                if let Some(resolution) = self.resolve_local(file, source, &cands) {
                    return Ok(resolution);
                }
                if let Some(resolution) = self.resolve_in_class_scope(source, name) {
                    return Ok(resolution);
                }
                self.resolve_by_name(file, source, &cands, true)
            }
            Usage::TypeReceiver(type_path) => self.resolve_on_type(source, name, type_path, &cands),
            Usage::UnknownReceiver(_) => self.resolve_by_name(file, source, &cands, true),
            Usage::Bare | Usage::StringLiteral | Usage::Unseen => {
                let literal = usage == Usage::StringLiteral;
                if !literal {
                    if let Some(resolution) = self.resolve_local(file, source, &cands) {
                        return Ok(resolution);
                    }
                    if let Some(outcome) = self.resolve_rust_use(file, source, name) {
                        return outcome;
                    }
                }
                if ruby && constant {
                    // A class name in a string (`'Job'`, `class_name: 'Job'`)
                    // is how Rails names polymorphic and association types;
                    // a string that happens to spell a module is just data.
                    let family = node.family;
                    let namespace = self.namespace_of(source);
                    let found = self.lexical_match(file, namespace, false, name, |c| {
                        self.family_of(c) == family
                            && (!literal || self.syms[c as usize].kind == "class")
                    });
                    if let Some(resolution) = self.pick(source, found, Confidence::Scoped) {
                        return Ok(resolution);
                    }
                }
                if let Some(resolution) = self.resolve_in_class_scope(source, name) {
                    return Ok(resolution);
                }
                // A Ruby constant is only visible through lexical scope or
                // ancestry; one no enclosing namespace defines belongs to a
                // gem (`Rails`, `JSON`), not to an unrelated `Other::Rails`.
                if ruby && constant {
                    return Err(DropReason::External);
                }
                // A Ruby call on implicit `self` that neither the class nor its
                // resolved ancestors define comes from a gem or framework
                // (`merge`, `select`, `register`), whatever the project happens
                // to define under the same name elsewhere.
                let weak = literal || ruby || usage == Usage::Unseen;
                self.resolve_by_name(file, source, &cands, weak)
            }
        }
    }

    /// The Rust module code in `source` runs in: the inline `mod` block around
    /// it, else its file's module.
    fn rust_module_of(&self, source: u32) -> &str {
        let mut scope = Some(source);
        while let Some(current) = scope {
            let sym = &self.syms[current as usize];
            if sym.kind == "package" {
                return &sym.qual;
            }
            scope = sym.container;
        }
        &self.files[self.syms[source as usize].file as usize].namespace
    }

    /// Whether crate `krate` has a module or a definition at `path`.
    fn rust_defines(&self, krate: u32, path: &str) -> bool {
        self.rust.modules.contains(&(krate, path.to_string()))
            || self.by_qual.get(path).is_some_and(|found| {
                found.iter().any(|&c| {
                    self.files[self.syms[c as usize].file as usize].rust_crate == Some(krate)
                })
            })
    }

    /// The absolute `(crate, path)` a Rust path written in `module` of
    /// `krate` names: `crate::`, `self::` and `super::` walk the module tree,
    /// a first segment bound by a `use` of that module stands for its target,
    /// then come a child module or item of `module`, another crate of the
    /// project by its library name and the modules `module` globs. `None` for
    /// a path that leaves the project (`std::`, a dependency) or that cannot be
    /// followed.
    fn rust_absolute(
        &self,
        krate: u32,
        module: &str,
        segments: &[&str],
        depth: usize,
    ) -> Option<(u32, String)> {
        let (&first, rest) = segments.split_first()?;
        if depth > 4 {
            return None;
        }
        match first {
            "crate" => return Some((krate, join_path("", rest))),
            "self" => return Some((krate, join_path(module, rest))),
            "super" => {
                let mut base = module;
                let mut rest = segments;
                while let Some((&"super", tail)) = rest.split_first() {
                    if base.is_empty() {
                        return None;
                    }
                    base = base.rsplit_once("::").map_or("", |(head, _)| head);
                    rest = tail;
                }
                return Some((krate, join_path(base, rest)));
            }
            _ => {}
        }
        let scope = self.rust.scopes.get(&(krate, module.to_string()));
        if let Some(target) = scope.and_then(|scope| scope.bindings.get(first)) {
            let target: Vec<&str> = target.iter().map(String::as_str).collect();
            let (target_crate, base) = self.rust_absolute(krate, module, &target, depth + 1)?;
            return Some((target_crate, join_path(&base, rest)));
        }
        let local = join_path(module, &[first]);
        if self.rust_defines(krate, &local) {
            return Some((krate, join_path(&local, rest)));
        }
        if let Some(&other) = self.rust.by_name.get(first) {
            return Some((other, join_path("", rest)));
        }
        for glob in scope.map(|scope| scope.globs.as_slice()).unwrap_or(&[]) {
            let glob: Vec<&str> = glob.iter().map(String::as_str).collect();
            if let Some((glob_crate, base)) = self.rust_absolute(krate, module, &glob, depth + 1) {
                let candidate = join_path(&base, &[first]);
                if self.rust_defines(glob_crate, &candidate) {
                    return Some((glob_crate, join_path(&candidate, rest)));
                }
            }
        }
        None
    }

    /// Rust definitions at `path` of `krate` visible from `file`, following
    /// the `use` bindings and globs of the parent module when it only
    /// re-exports the name (`pub use test_paths::is_test_path;`).
    fn rust_lookup(&self, file: u32, krate: u32, path: &str, depth: usize) -> Vec<u32> {
        let hits: Vec<u32> = self
            .by_qual
            .get(path)
            .map(|found| {
                found
                    .iter()
                    .copied()
                    .filter(|&c| {
                        self.files[self.syms[c as usize].file as usize].rust_crate == Some(krate)
                            && self.visible_from(file, c)
                    })
                    .collect()
            })
            .unwrap_or_default();
        if !hits.is_empty() || depth > 4 {
            return hits;
        }
        let (parent, last) = path.rsplit_once("::").unwrap_or(("", path));
        let Some(scope) = self.rust.scopes.get(&(krate, parent.to_string())) else {
            return Vec::new();
        };
        if let Some(target) = scope.bindings.get(last) {
            let target: Vec<&str> = target.iter().map(String::as_str).collect();
            return match self.rust_absolute(krate, parent, &target, 0) {
                Some((target_crate, target)) => {
                    self.rust_lookup(file, target_crate, &target, depth + 1)
                }
                None => Vec::new(),
            };
        }
        for glob in &scope.globs {
            let glob: Vec<&str> = glob.iter().map(String::as_str).collect();
            if let Some((glob_crate, base)) = self.rust_absolute(krate, parent, &glob, 0) {
                let found =
                    self.rust_lookup(file, glob_crate, &join_path(&base, &[last]), depth + 1);
                if !found.is_empty() {
                    return found;
                }
            }
        }
        Vec::new()
    }

    /// A Rust path `path::name` resolved the way the compiler does it.
    /// `None` leaves the reference to the name-based rules: the path may name
    /// something the index does not hold (an enum variant, a macro) or hold
    /// under another namespace (an `impl` in another module than its type).
    fn resolve_rust_path(
        &self,
        file: u32,
        source: u32,
        path: &str,
        name: &str,
    ) -> Option<Result<Resolution, DropReason>> {
        let krate = self.files[file as usize].rust_crate?;
        let module = self.rust_module_of(source);
        let mut segments: Vec<&str> = path.split("::").filter(|s| !s.is_empty()).collect();
        segments.push(name);
        match self.rust_absolute(krate, module, &segments, 0) {
            Some((target_crate, absolute)) => {
                let hits = self.rust_lookup(file, target_crate, &absolute, 0);
                self.pick(source, hits, Confidence::Scoped).map(Ok)
            }
            // `std::mem::take`, or `HashMap::new` under `use std::collections::HashMap`:
            // no definition of the project, whatever shares the last name.
            None if is_external_rust_root(segments[0])
                || self
                    .rust
                    .scopes
                    .get(&(krate, module.to_string()))
                    .is_some_and(|scope| scope.bindings.contains_key(segments[0])) =>
            {
                Some(Err(DropReason::QualifiedUnresolved))
            }
            None => None,
        }
    }

    /// A bare Rust name that a `use` of the module around `source` binds,
    /// directly or through a glob. A name bound to a path outside the project
    /// is no reference to the project's definition of that name.
    fn resolve_rust_use(
        &self,
        file: u32,
        source: u32,
        name: &str,
    ) -> Option<Result<Resolution, DropReason>> {
        let krate = self.files[file as usize].rust_crate?;
        let module = self.rust_module_of(source);
        let scope = self.rust.scopes.get(&(krate, module.to_string()))?;
        if let Some(target) = scope.bindings.get(name) {
            let target: Vec<&str> = target.iter().map(String::as_str).collect();
            return match self.rust_absolute(krate, module, &target, 0) {
                Some((target_crate, absolute)) => {
                    let hits = self.rust_lookup(file, target_crate, &absolute, 0);
                    self.pick(source, hits, Confidence::Import).map(Ok)
                }
                None => Some(Err(DropReason::External)),
            };
        }
        for glob in &scope.globs {
            let glob: Vec<&str> = glob.iter().map(String::as_str).collect();
            if let Some((glob_crate, base)) = self.rust_absolute(krate, module, &glob, 0) {
                let hits = self.rust_lookup(file, glob_crate, &join_path(&base, &[name]), 0);
                if let Some(resolution) = self.pick(source, hits, Confidence::Import) {
                    return Some(Ok(resolution));
                }
            }
        }
        None
    }

    /// Module-scoped languages (JavaScript / TypeScript): a name is either
    /// defined in the file or bound by one of its imports; nothing else can
    /// make it point at another file.
    fn resolve_in_module(
        &self,
        file: u32,
        source: u32,
        name: &str,
        usage: Usage<'_>,
        cands: &[u32],
        module: &ModuleImports,
    ) -> Result<Resolution, DropReason> {
        let through_namespace = |namespace: &str| -> Option<Result<Resolution, DropReason>> {
            let target = *module.namespaces.get(namespace)?;
            let found = self.in_import_target(file, target, name, false);
            Some(
                self.pick(source, found, Confidence::Import)
                    .ok_or(DropReason::External),
            )
        };
        match usage {
            Usage::Bare | Usage::Qualified { .. } | Usage::Unseen => {
                if let Some(resolution) = self.resolve_local(file, source, cands) {
                    return Ok(resolution);
                }
                let Some((exported, target)) = module.bindings.get(name) else {
                    return Err(DropReason::External);
                };
                let found = self.in_import_target(file, *target, exported, false);
                self.pick(source, found, Confidence::Import)
                    .ok_or(DropReason::External)
            }
            Usage::SelfReceiver => {
                if let Some(resolution) = self.resolve_local(file, source, cands) {
                    return Ok(resolution);
                }
                self.resolve_in_class_scope(source, name)
                    .ok_or(DropReason::ReceiverUnresolved)
            }
            Usage::TypeReceiver(type_path) => {
                if let Some(result) = through_namespace(type_path) {
                    return result;
                }
                self.resolve_on_type(source, name, type_path, cands)
            }
            Usage::UnknownReceiver(token) => {
                through_namespace(token).unwrap_or(Err(DropReason::ReceiverUnresolved))
            }
            Usage::StringLiteral | Usage::Symbol => Err(DropReason::External),
            Usage::Namespace | Usage::Label | Usage::Prose => {
                unreachable!("handled by the caller")
            }
        }
    }

    /// Same rule as [`db::find_owning_symbol`] — narrowest enclosing range,
    /// later start on ties, last-declared fallback only for files without any
    /// range, import and annotation lines skipped in favour of the definition
    /// around them.
    fn owner(&self, file: &FileNode, line: i64) -> Option<u32> {
        let mut best: Option<(i64, i64, u32)> = None;
        for &s in &file.symbols {
            let sym = &self.syms[s as usize];
            if sym.line > line {
                break;
            }
            if sym.end < line || !is_node_kind(&sym.kind) {
                continue;
            }
            let span = sym.end - sym.line;
            let better = match best {
                None => true,
                Some((best_span, best_line, _)) => {
                    span < best_span || (span == best_span && sym.line > best_line)
                }
            };
            if better {
                best = Some((span, sym.line, s));
            }
        }
        if let Some((_, _, owner)) = best {
            return Some(owner);
        }
        if file.has_ranges {
            return None;
        }
        file.symbols.iter().rev().copied().find(|&s| {
            let sym = &self.syms[s as usize];
            sym.line <= line && is_node_kind(&sym.kind)
        })
    }

    /// Bind Java call sites by syntax identity, including same-line overloads.
    fn reference_owners(&self, file: &FileNode, name: &str, line: i64) -> Vec<u32> {
        if let Some(owners) = file
            .java
            .as_ref()
            .and_then(|java| java.invocation_owners(line, name))
        {
            return owners
                .iter()
                .filter_map(|owner| {
                    let mut candidates = file.symbols.iter().copied().filter(|&candidate| {
                        let symbol = &self.syms[candidate as usize];
                        symbol.kind == owner.kind
                            && symbol.name == owner.name
                            && symbol.line == owner.line
                            && symbol.java_callable_ordinal == owner.ordinal
                    });
                    let first = candidates.next();
                    // Never fall back to a different line-range owner if syntax and
                    // indexed declarations cannot establish the same identity.
                    if candidates.next().is_none() {
                        first
                    } else {
                        None
                    }
                })
                .collect();
        }
        let owner = match file
            .java
            .as_ref()
            .and_then(|java| java.type_reference_owner(line, name))
        {
            Some(Some((qualified, owner_line))) => {
                let mut owners = file.symbols.iter().copied().filter(|&candidate| {
                    let symbol = &self.syms[candidate as usize];
                    symbol.qual == *qualified && symbol.line == *owner_line
                });
                let first = owners.next();
                if owners.next().is_none() {
                    first
                } else {
                    None
                }
            }
            Some(None) => None,
            None => self.owner(file, line),
        };
        owner.into_iter().collect()
    }
}

/// The type a block reopens: a Rust `impl Type` / `impl Trait for Type`, a
/// Swift `Type+Extension`, an Objective-C `Type+Category`. Its members live in
/// that type's namespace, and the block name is no namespace of its own — nor,
/// despite the space in `impl Type`, a file-private DSL block.
fn reopened_type(name: &str) -> Option<&str> {
    let target = match name.strip_prefix("impl ") {
        Some(rest) => rest.rsplit_once(" for ").map_or(rest, |(_, target)| target),
        None => name
            .strip_suffix("+Extension")
            .or_else(|| name.strip_suffix("+Category"))?,
    };
    let path = target.split('<').next().unwrap_or(target);
    let last = path.rsplit("::").next().unwrap_or(path);
    let ident = last
        .rsplit(|c: char| c.is_whitespace() || c == '&' || c == '*')
        .next()
        .unwrap_or(last);
    let valid = ident
        .chars()
        .next()
        .is_some_and(|c| c.is_alphabetic() || c == '_')
        && ident.chars().all(|c| c.is_alphanumeric() || c == '_');
    valid.then_some(ident)
}

/// File stem Zeitwerk expects for a constant path: `Billing::HTTPClient` ->
/// `billing/http_client`.
fn autoload_path(qual: &str) -> String {
    let mut out = String::with_capacity(qual.len() + 8);
    for (index, segment) in qual.split("::").enumerate() {
        if index > 0 {
            out.push('/');
        }
        let chars: Vec<char> = segment.chars().collect();
        for (position, &character) in chars.iter().enumerate() {
            if character.is_uppercase() && position > 0 {
                let previous = chars[position - 1];
                let next_lower = chars.get(position + 1).is_some_and(|c| c.is_lowercase());
                if previous.is_lowercase()
                    || previous.is_ascii_digit()
                    || (previous.is_uppercase() && next_lower)
                {
                    out.push('_');
                }
            }
            out.extend(character.to_lowercase());
        }
    }
    out
}

/// Number of leading `::` segments two namespace paths share.
fn common_namespace_depth(left: &str, right: &str) -> usize {
    left.split("::")
        .zip(right.split("::"))
        .take_while(|(a, b)| a == b && !a.is_empty())
        .count()
}

#[derive(Clone, Copy)]
struct EdgeAcc {
    confidence: Confidence,
    candidates: u32,
    refs: u32,
    line: i64,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct ConfidenceCount {
    pub confidence: String,
    pub edges: u64,
    pub references: u64,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct DropCount {
    pub reason: String,
    pub references: u64,
}

/// What `graph build` did, persisted as JSON in the metadata table.
#[derive(Clone, Debug, Default, Serialize)]
pub struct GraphBuildSummary {
    pub nodes: u64,
    pub edges: u64,
    pub resolved_edges: u64,
    pub references_seen: u64,
    pub references_linked: u64,
    pub by_confidence: Vec<ConfidenceCount>,
    pub dropped: Vec<DropCount>,
    pub ambiguity_cap: usize,
    pub dependents_depth: usize,
    pub elapsed_ms: u128,
    /// Rails `db/schema.rb` tables matched to models; absent without tables.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub schema: Option<SchemaSummary>,
}

/// Schema linking plus how much of the graph it resolved.
#[derive(Clone, Debug, Default, Serialize, serde::Deserialize)]
pub struct SchemaSummary {
    #[serde(flatten)]
    pub link: SchemaLinkSummary,
    pub column_edges: u64,
    pub column_references: u64,
}

/// References of one file: `(name, line, context)` rows.
type FileRefs = (i64, Vec<(String, i64, Option<String>)>);

/// References held in memory at once while files resolve in parallel.
const RESOLVE_GROUP_REFS: usize = 200_000;

fn files_with_java_constructor_aliases(builder: &Builder) -> BTreeSet<i64> {
    builder
        .file_index
        .iter()
        .filter_map(|(&id, &index)| {
            let file = &builder.files[index as usize];
            file.java
                .as_ref()
                .filter(|java| !file.vendor && java.constructor_aliases().next().is_some())
                .map(|_| id)
        })
        .collect()
}

/// What resolving one file's references contributes to the graph.
#[derive(Default)]
struct FileResolution {
    edges: HashMap<(u32, u32), EdgeAcc>,
    refs_by_level: HashMap<Confidence, u64>,
    dropped: HashMap<DropReason, u64>,
    references_seen: u64,
    column_references: u64,
}

fn resolve_file(
    builder: &Builder,
    file_id: i64,
    mut batch: Vec<(String, i64, Option<String>)>,
) -> FileResolution {
    let mut out = FileResolution::default();
    let Some(&file) = builder.file_index.get(&file_id) else {
        return out;
    };
    let file_node = &builder.files[file as usize];
    if file_node.vendor {
        return out;
    }
    if let Some(java) = &file_node.java {
        batch.extend(
            java.constructor_aliases()
                .map(|(name, line)| (name.to_owned(), line, None)),
        );
    }
    batch.sort_by(|a, b| (a.1, &a.0).cmp(&(b.1, &b.0)));
    batch.dedup_by(|a, b| a.0 == b.0 && a.1 == b.1);
    for (name, line, context) in batch {
        out.references_seen += 1;
        let sources = builder.reference_owners(file_node, &name, line);
        if sources.is_empty() {
            *out.dropped.entry(DropReason::NoOwner).or_default() += 1;
            continue;
        }
        // One stored name/line row may represent calls in distinct declarations.
        out.references_seen += sources.len().saturating_sub(1) as u64;
        let compiled = (sources.len() == 1)
            .then(|| builder.compiler_calls.get(&file)?.get(name.as_str())?.get(&line))
            .flatten();
        for source in sources {
            JAVA_VALUE_CACHE.with(|cache| cache.borrow_mut().clear());
            let outcome = builder
                .resolve_reference(file, source, &name, line, context.as_deref())
                .and_then(|mut resolution| {
                    let owner = &builder.syms[source as usize];
                    if let Some(java) = &file_node.java {
                        let invocation = java
                            .expression_call(&owner.name, owner.line, owner.java_site, line, &name)
                            .is_some()
                            || java
                                .bare_arguments(
                                    &owner.name,
                                    owner.line,
                                    owner.java_site,
                                    line,
                                    &name,
                                )
                                .is_some()
                            || java
                                .constructor_call(
                                    &owner.name,
                                    owner.line,
                                    owner.java_site,
                                    line,
                                    &name,
                                )
                                .is_some();
                        if !invocation {
                            resolution
                                .targets
                                .retain(|&target| builder.syms[target as usize].kind != "function");
                            resolution.alternatives.clear();
                        }
                    }
                    let recursive_java_reference = owner.kind == "function"
                        && owner.name == name
                        && file_node.java.as_ref().is_some_and(|java| {
                            java.recursive_arguments(&owner.name, owner.line, owner.java_site, line)
                                .is_some()
                                || (resolution.confidence.is_resolved()
                                    && !java
                                        .expression_variants(
                                            &owner.name,
                                            owner.line,
                                            owner.java_site,
                                            line,
                                            &name,
                                        )
                                        .is_empty())
                                || java
                                    .constructor_call(
                                        &owner.name,
                                        owner.line,
                                        owner.java_site,
                                        line,
                                        &name,
                                    )
                                    .and_then(|call| call.as_ref())
                                    .is_some_and(|call| {
                                        !matches!(call.receiver.as_str(), "this" | "super")
                                    })
                        });
                    resolution
                        .targets
                        .retain(|&t| t != source || recursive_java_reference);
                    resolution
                        .alternatives
                        .retain(|&t| t != source || recursive_java_reference);
                    if resolution.alternatives.len() > AMBIGUITY_CAP {
                        // Bound uncertain overloads without losing the resolved
                        // class dependency carried by this same occurrence.
                        resolution.alternatives.clear();
                    }
                    if resolution.targets.is_empty() {
                        Err(DropReason::SelfReference)
                    } else if !resolution.confidence.is_resolved()
                        && resolution.targets.len() > AMBIGUITY_CAP
                    {
                        Err(DropReason::TooAmbiguous)
                    } else {
                        Ok(resolution)
                    }
                });
            JAVA_VALUE_CACHE.with(|cache| cache.borrow_mut().clear());
            let outcome = match compiled {
                Some(binding) => binding.refine(builder, outcome),
                None => outcome,
            };
            match outcome {
                Err(reason) => *out.dropped.entry(reason).or_default() += 1,
                Ok(resolution) => {
                    *out.refs_by_level.entry(resolution.confidence).or_default() += 1;
                    if resolution.confidence.is_resolved()
                        && builder.syms[resolution.targets[0] as usize].kind == "column"
                    {
                        out.column_references += 1;
                    }
                    for (confidence, targets) in [
                        (resolution.confidence, resolution.targets),
                        (Confidence::Ambiguous, resolution.alternatives),
                    ] {
                        let candidates = if confidence.is_resolved() {
                            1
                        } else {
                            targets.len() as u32
                        };
                        for target in targets {
                            let entry = out.edges.entry((source, target)).or_insert(EdgeAcc {
                                confidence,
                                candidates,
                                refs: 0,
                                line,
                            });
                            if confidence < entry.confidence {
                                entry.confidence = confidence;
                                entry.candidates = candidates;
                            }
                            entry.refs += 1;
                            entry.line = entry.line.min(line);
                        }
                    }
                }
            }
        }
    }
    // The memo only serves the file that is resolving.
    builder.import_memo[file as usize]
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .clear();
    out
}

/// Resolve Java neighbours without publishing a graph or borrowing stale edges.
/// Stream one file at a time and retain only the bounded, scoped seed pages.
pub(crate) fn transient_java_dependents(
    conn: &Connection,
    root: &Path,
    seeds: &[db::SearchResult],
    limit: usize,
    keep: impl Fn(&db::GraphSymbolInfo) -> bool,
) -> Result<Vec<Vec<db::SearchResult>>> {
    let mut targets: HashMap<i64, Vec<usize>> = HashMap::new();
    for (index, seed) in seeds
        .iter()
        .enumerate()
        .filter(|(_, seed)| seed.path.ends_with(".java"))
    {
        for id in db::find_java_seed_ids(
            conn,
            seed.root_path.as_deref(),
            &seed.path,
            seed.line,
            &seed.name,
            &seed.kind,
            seed.qualified_name.as_deref(),
        )? {
            targets.entry(id).or_default().push(index);
        }
    }
    let mut pages: Vec<BTreeMap<(u8, i64), db::SearchResult>> = vec![BTreeMap::new(); seeds.len()];
    if targets.is_empty() || limit == 0 {
        return Ok(pages
            .into_iter()
            .map(|page| page.into_values().collect())
            .collect());
    }
    let builder = Builder::load(conn, root)?;
    let mut consume = |file_id, batch| -> Result<()> {
        let resolved = resolve_file(&builder, file_id, batch);
        let mut incoming = Vec::new();
        for ((source, target), edge) in resolved.edges {
            let source_id = builder.syms[source as usize].id;
            let target_id = builder.syms[target as usize].id;
            if source_id != target_id
                && edge.confidence <= Confidence::Unique
                && targets.contains_key(&target_id)
            {
                incoming.push((source_id, target_id, edge.confidence.code()));
            }
        }
        let ids: Vec<i64> = incoming.iter().map(|(source, _, _)| *source).collect();
        let infos = db::load_graph_symbol_infos(conn, &ids)?;
        for (source, target, confidence) in incoming {
            let Some(info) = infos.get(&source).filter(|info| keep(info)) else {
                continue;
            };
            for &index in &targets[&target] {
                let page = &mut pages[index];
                page.insert(
                    (confidence, source),
                    db::SearchResult {
                        name: info.name.clone(),
                        qualified_name: info.qualified_name.clone(),
                        kind: info.kind.clone(),
                        line: info.line,
                        end_line: info.end_line,
                        signature: None,
                        path: info.path.clone(),
                        root_path: info.root_path.clone(),
                    },
                );
                if page.len() > limit {
                    page.pop_last();
                }
            }
        }
        Ok(())
    };
    let mut file = None;
    let mut batch = Vec::new();
    let mut alias_files = files_with_java_constructor_aliases(&builder);
    db::for_each_graph_ref(conn, |file_id, name, line, context| {
        if file != Some(file_id) {
            alias_files.remove(&file_id);
            if let Some(previous) = file {
                consume(previous, std::mem::take(&mut batch))?;
            }
            file = Some(file_id);
        }
        if builder
            .file_index
            .get(&file_id)
            .is_some_and(|&index| builder.files[index as usize].java.is_some())
        {
            batch.push((name.to_owned(), line, context.map(str::to_owned)));
        }
        Ok(())
    })?;
    if let Some(file) = file {
        consume(file, batch)?;
    }
    for file in alias_files {
        consume(file, Vec::new())?;
    }
    Ok(pages
        .into_iter()
        .map(|page| page.into_values().collect())
        .collect())
}

/// Build (or rebuild) the stored symbol graph from the current index.
pub fn build_symbol_graph(
    conn: &mut Connection,
    root: &Path,
    verbose: bool,
) -> Result<GraphBuildSummary> {
    let started = Instant::now();
    let fingerprint = db::index_fingerprint(conn)?;
    let builder = Builder::load(conn, root)?;
    if verbose {
        eprintln!(
            "graph: loaded {} files, {} symbols, {} names in {:?}",
            builder.files.len(),
            builder.syms.len(),
            builder.by_short.len(),
            started.elapsed()
        );
    }

    let mut edges: HashMap<(u32, u32), EdgeAcc> = HashMap::new();
    let mut refs_by_level: HashMap<Confidence, u64> = HashMap::new();
    let mut dropped: HashMap<DropReason, u64> = HashMap::new();
    let mut references_seen = 0u64;
    let mut column_references = 0u64;

    // Files resolve independently, so each is resolved on its own thread and
    // the results are folded in file order. Folding an edge keeps the lowest
    // confidence with the candidate count of the first reference that
    // reached it, exactly as one pass over the references in order does.
    let mut merge = |resolved: FileResolution| {
        references_seen += resolved.references_seen;
        column_references += resolved.column_references;
        for (level, count) in resolved.refs_by_level {
            *refs_by_level.entry(level).or_default() += count;
        }
        for (reason, count) in resolved.dropped {
            *dropped.entry(reason).or_default() += count;
        }
        for (key, acc) in resolved.edges {
            match edges.entry(key) {
                std::collections::hash_map::Entry::Vacant(slot) => {
                    slot.insert(acc);
                }
                std::collections::hash_map::Entry::Occupied(mut slot) => {
                    let entry = slot.get_mut();
                    if acc.confidence < entry.confidence {
                        entry.confidence = acc.confidence;
                        entry.candidates = acc.candidates;
                    }
                    entry.refs += acc.refs;
                    entry.line = entry.line.min(acc.line);
                }
            }
        }
    };
    let resolve_group = |group: Vec<FileRefs>| -> Vec<FileResolution> {
        group
            .into_par_iter()
            .map(|(file_id, batch)| resolve_file(&builder, file_id, batch))
            .collect()
    };

    let mut group: Vec<FileRefs> = Vec::new();
    let mut group_refs = 0usize;
    let mut alias_files = files_with_java_constructor_aliases(&builder);
    db::for_each_graph_ref(conn, |file_id, name, line, context| {
        if group.last().map(|(id, _)| *id) != Some(file_id) {
            alias_files.remove(&file_id);
            if group_refs >= RESOLVE_GROUP_REFS {
                for resolved in resolve_group(std::mem::take(&mut group)) {
                    merge(resolved);
                }
                group_refs = 0;
            }
            group.push((file_id, Vec::new()));
        }
        if let Some((_, batch)) = group.last_mut() {
            batch.push((name.to_string(), line, context.map(str::to_string)));
        }
        group_refs += 1;
        Ok(())
    })?;
    for resolved in resolve_group(group) {
        merge(resolved);
    }
    // Java constructor aliases are synthesized even when the refs table
    // has no rows for the declaring file.
    for file in alias_files {
        merge(resolve_file(&builder, file, Vec::new()));
    }

    if verbose {
        eprintln!(
            "graph: resolved {} edges from {} references in {:?}",
            edges.len(),
            references_seen,
            started.elapsed()
        );
    }

    let mut rows: Vec<SymbolEdgeRow> = edges
        .iter()
        .map(|(&(source, target), acc)| SymbolEdgeRow {
            source_id: builder.syms[source as usize].id,
            target_id: builder.syms[target as usize].id,
            confidence: acc.confidence.code(),
            candidates: acc.candidates,
            ref_count: acc.refs,
            line: acc.line,
        })
        .collect();
    rows.sort_by_key(|row| (row.source_id, row.target_id));

    let file_of: HashMap<i64, u32> = builder.syms.iter().map(|sym| (sym.id, sym.file)).collect();
    let metrics = compute_metrics(&rows, &file_of, DEPENDENTS_DEPTH);
    if verbose {
        eprintln!(
            "graph: computed metrics for {} nodes in {:?}",
            metrics.len(),
            started.elapsed()
        );
    }

    let column_ids: HashSet<i64> = builder
        .syms
        .iter()
        .filter(|sym| sym.kind == "column")
        .map(|sym| sym.id)
        .collect();
    let mut edges_by_level: HashMap<Confidence, u64> = HashMap::new();
    for row in &rows {
        *edges_by_level
            .entry(Confidence::from_code(row.confidence))
            .or_default() += 1;
    }
    let mut summary = GraphBuildSummary {
        nodes: metrics.len() as u64,
        edges: rows.len() as u64,
        resolved_edges: rows
            .iter()
            .filter(|row| Confidence::from_code(row.confidence).is_resolved())
            .count() as u64,
        references_seen,
        references_linked: refs_by_level.values().sum(),
        by_confidence: Confidence::ALL
            .iter()
            .map(|level| ConfidenceCount {
                confidence: level.as_str().to_string(),
                edges: edges_by_level.get(level).copied().unwrap_or(0),
                references: refs_by_level.get(level).copied().unwrap_or(0),
            })
            .collect(),
        dropped: {
            let mut entries: Vec<(DropReason, u64)> = dropped.into_iter().collect();
            entries.sort();
            entries
                .into_iter()
                .map(|(reason, count)| DropCount {
                    reason: reason.as_str().to_string(),
                    references: count,
                })
                .collect()
        },
        ambiguity_cap: AMBIGUITY_CAP,
        dependents_depth: DEPENDENTS_DEPTH,
        elapsed_ms: 0,
        schema: builder.schema.clone().map(|link| SchemaSummary {
            link,
            column_edges: rows
                .iter()
                .filter(|row| {
                    Confidence::from_code(row.confidence).is_resolved()
                        && column_ids.contains(&row.target_id)
                })
                .count() as u64,
            column_references,
        }),
    };
    summary.elapsed_ms = started.elapsed().as_millis();
    let summary_json = serde_json::to_string(&summary)?;
    db::store_symbol_graph(conn, &rows, &metrics, &fingerprint, &summary_json)?;
    summary.elapsed_ms = started.elapsed().as_millis();
    if verbose {
        eprintln!("graph: stored in {:?}", started.elapsed());
    }
    Ok(summary)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn java_nested_callback_wildcard_preserves_fluent_receiver() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        std::fs::create_dir_all(&base).unwrap();
        let root = tempfile::tempdir_in(base).unwrap();
        std::fs::write(root.path().join("Probe.java"), r#"package view;
import java.io.*;
import java.util.*;
import java.util.function.Function;
class Maybe<T> {
    <U> Maybe<U> flatMap(Function<? super T, ? extends Maybe<? extends U>> f) { return null; }
    <U> Maybe<U> map(Function<? super T, ? extends U> f) { return null; }
}
class Query {
    static Maybe<Query> parse(String value) { return null; }
    Query remove() { return this; }
    Query append() { return this; }
}
class Other {
    Other append() { return this; }
}
class Probe {
    Maybe<Query> run(Maybe<String> value) {
        return value.flatMap(Query::parse).map(query -> query.remove().append());
    }
}
"#).unwrap();
        let mut conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        crate::indexer::index_directory(&mut conn, root.path(), false, false).unwrap();
        build_symbol_graph(&mut conn, root.path(), false).unwrap();
        let mut targets = conn.prepare(
            "SELECT target.qualified_name FROM symbol_edges edge
             JOIN symbols caller ON caller.id = edge.source_id
             JOIN symbols target ON target.id = edge.target_id
             WHERE caller.name = 'run' AND target.name = 'append'",
        ).unwrap();
        let targets = targets.query_map([], |row| row.get::<_, String>(0)).unwrap()
            .collect::<rusqlite::Result<Vec<_>>>().unwrap();
        assert_eq!(targets, ["view.Query.append"]);
    }

    #[test]
    fn java_stream_concat_preserves_parameterized_element_type() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        std::fs::create_dir_all(&base).unwrap();
        let root = tempfile::tempdir_in(base).unwrap();
        std::fs::write(root.path().join("Probe.java"), r#"
import java.util.stream.Stream;
record Pair<T>(T value) {}
class Item { int signal() { return 1; } }
class Probe {
    Stream<Integer> run(Item item, Stream<Pair<Item>> other) {
        return Stream.concat(Stream.of(new Pair<Item>(item)), other)
            .map(pair -> pair.value().signal());
    }
}
"#).unwrap();
        let mut conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        crate::indexer::index_directory(&mut conn, root.path(), false, false).unwrap();
        build_symbol_graph(&mut conn, root.path(), false).unwrap();
        let count: i64 = conn.query_row(
            "SELECT count(*) FROM symbol_edges edge
             JOIN symbols caller ON caller.id = edge.source_id
             JOIN symbols target ON target.id = edge.target_id
             WHERE caller.name = 'run' AND target.qualified_name = 'Item.signal'",
            [],
            |row| row.get(0),
        ).unwrap();
        assert_eq!(count, 1);
    }

    #[test]
    fn java_string_concatenation_selects_fluent_overload() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        std::fs::create_dir_all(&base).unwrap();
        let root = tempfile::tempdir_in(base).unwrap();
        std::fs::write(root.path().join("Probe.java"), r#"
class Span { Span danger() { return this; } }
class Text { Span span() { return new Span(); } }
class Other {}
class Html {
    static Text text(String value) { return new Text(); }
    static Other text(java.time.Instant value) { return new Other(); }
}
class Probe {
    int amount() { return 1; }
    Span render() { return Html.text(amount() + " USD " + amount()).span().danger(); }
    Span renderInteger() { return Html.text(Integer.toString(amount())).span().danger(); }
}
"#).unwrap();
        let mut conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        crate::indexer::index_directory(&mut conn, root.path(), false, false).unwrap();
        build_symbol_graph(&mut conn, root.path(), false).unwrap();
        let callers: i64 = conn.query_row(
            "SELECT count(*) FROM symbol_edges edge
             JOIN symbols caller ON caller.id = edge.source_id
             JOIN symbols target ON target.id = edge.target_id
             WHERE caller.name IN ('render', 'renderInteger') AND target.qualified_name = 'Span.danger'",
            [],
            |row| row.get(0),
        ).unwrap();
        assert_eq!(callers, 2);
    }

    #[test]
    fn java_nested_static_class_finds_enclosing_static_field_after_inherited_members() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        std::fs::create_dir_all(&base).unwrap();
        let root = tempfile::tempdir_in(base).unwrap();
        std::fs::write(root.path().join("Probe.java"), r#"
class Codec { int decode(String value) { return 1; } }
class Other { int decode(String value) { return 2; } }
class Base {}
class Shadow { static final Other CODEC = new Other(); }
class Probe {
    private static final Codec CODEC = new Codec();
    static class Nested extends Base {
        int enclosing() { return CODEC.decode(""); }
    }
    static class NestedShadow extends Shadow {
        int inherited() { return CODEC.decode(""); }
    }
}
"#).unwrap();
        let mut conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        crate::indexer::index_directory(&mut conn, root.path(), false, false).unwrap();
        build_symbol_graph(&mut conn, root.path(), false).unwrap();
        let mut statement = conn.prepare(
            "SELECT caller.name, target.qualified_name FROM symbol_edges edge
             JOIN symbols caller ON caller.id = edge.source_id
             JOIN symbols target ON target.id = edge.target_id
             WHERE target.name = 'decode' ORDER BY caller.name",
        ).unwrap();
        let edges = statement.query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)))
            .unwrap().collect::<rusqlite::Result<Vec<_>>>().unwrap();
        assert_eq!(edges, [
            ("enclosing".to_owned(), "Codec.decode".to_owned()),
            ("inherited".to_owned(), "Other.decode".to_owned()),
        ]);
    }

    #[test]
    fn java_overloads_preserve_shared_generic_return_class() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        std::fs::create_dir_all(&base).unwrap();
        let root = tempfile::tempdir_in(base).unwrap();
        std::fs::write(
            root.path().join("Probe.java"),
            r#"import java.util.concurrent.Callable;
class Retry<T> {
    static <T> Retry<T> retry(Callable<T> action) { return null; }
    static Retry<Void> retry(Runnable action) { return null; }
    Retry<T> withAttempts(int count) { return this; }
    T doRetry() { return null; }
}
class Probe {
    void throwsOnly() {
        Retry.retry(() -> { throw new IllegalStateException(); }).withAttempts(3).doRetry();
    }
    String returnsValue() {
        return Retry.retry(() -> "").withAttempts(3).doRetry();
    }
}
"#,
        )
        .unwrap();
        let mut conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        crate::indexer::index_directory(&mut conn, root.path(), false, false).unwrap();
        build_symbol_graph(&mut conn, root.path(), false).unwrap();
        let mut statement = conn.prepare(
            "SELECT caller.name FROM symbol_edges edge
             JOIN symbols caller ON caller.id = edge.source_id
             JOIN symbols target ON target.id = edge.target_id
             WHERE target.qualified_name = 'Retry.doRetry'
             ORDER BY caller.name",
        ).unwrap();
        let callers = statement.query_map([], |row| row.get::<_, String>(0)).unwrap()
            .collect::<rusqlite::Result<Vec<_>>>().unwrap();
        assert_eq!(callers, ["returnsValue", "throwsOnly"]);
    }

    #[test]
    fn java_expanded_varargs_infer_fluent_receiver_type() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        std::fs::create_dir_all(&base).unwrap();
        let root = tempfile::tempdir_in(base).unwrap();
        std::fs::write(
            root.path().join("Probe.java"),
            r#"class Attr {}
class Item {}
class Attrs<T> {
    static <T> Attrs<T> of(T... values) { return null; }
    Attrs<T> copy() { return this; }
}
class Probe {
    static Item el(String tag, Attrs<Attr> attributes, Item... children) { return null; }
    static Item el(String tag, Item... children) { return null; }
    static Item el(String tag, String text) { return null; }
    Item expanded(Attr a, Attr b) { return el("input", Attrs.of(a, b).copy()); }
    Item single(Attr a) { return el("input", Attrs.of(a).copy()); }
    Item array(Attr[] a) { return el("input", Attrs.of(a).copy()); }
    static Item el(String tag, Attrs<Attr> attributes, Attrs<Item> children) { return null; }
    Item sameLine(Item child) { return el("input", Attrs.of(), Attrs.of(child)); }
}
"#,
        )
        .unwrap();
        let mut conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        crate::indexer::index_directory(&mut conn, root.path(), false, false).unwrap();
        build_symbol_graph(&mut conn, root.path(), false).unwrap();
        let mut statement = conn
            .prepare(
                "SELECT caller.name, target.line FROM symbol_edges edge
                 JOIN symbols caller ON caller.id = edge.source_id
                 JOIN symbols target ON target.id = edge.target_id
                 WHERE target.qualified_name = 'Probe.el' ORDER BY caller.name, target.line",
            )
            .unwrap();
        let edges = statement
            .query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?)))
            .unwrap()
            .collect::<rusqlite::Result<Vec<_>>>()
            .unwrap();
        assert_eq!(
            edges,
            [
                ("array".into(), 8),
                ("expanded".into(), 8),
                ("sameLine".into(), 14),
                ("single".into(), 8),
            ]
        );
    }

    #[test]
    fn java_inferred_array_argument_selects_overload_inside_callback() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        std::fs::create_dir_all(&base).unwrap();
        let root = tempfile::tempdir_in(base).unwrap();
        let source = r#"import java.util.concurrent.ConcurrentHashMap;
import java.util.function.Predicate;
class Option<T> {
    static <T> Option<T> ofNullable(T value) { return null; }
    Option<T> filter(Predicate<? super T> predicate) { return this; }
}
class Digests {
    static String digest(String text) { return text; }
    static String digest(byte[] bytes) { return ""; }
}
class Probe {
    record Ref(String key, String digest) {}
    Option<byte[]> find(ConcurrentHashMap<String, byte[]> values, Ref ref) {
        return Option.ofNullable(values.get(ref.key()))
            .filter(value -> Digests.digest(value).equals(ref.digest()));
    }
}
"#;
        std::fs::write(root.path().join("Probe.java"), source).unwrap();
        let mut conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        crate::indexer::index_directory(&mut conn, root.path(), false, false).unwrap();
        build_symbol_graph(&mut conn, root.path(), false).unwrap();
        let line = source.lines().position(|line| line.contains("digest(byte[]")).unwrap() as i64 + 1;
        let mut statement = conn.prepare(
            "SELECT target.line FROM symbol_edges edge
             JOIN symbols caller ON caller.id = edge.source_id
             JOIN symbols target ON target.id = edge.target_id
             WHERE caller.name = 'find' AND target.qualified_name = 'Digests.digest'",
        ).unwrap();
        let targets = statement.query_map([], |row| row.get::<_, i64>(0)).unwrap()
            .collect::<rusqlite::Result<Vec<_>>>().unwrap();
        assert_eq!(targets, [line]);
    }

    #[test]
    fn java_class_literal_infers_linked_method_bound() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        std::fs::create_dir_all(&base).unwrap();
        let root = tempfile::tempdir_in(base).unwrap();
        std::fs::write(root.path().join("Probe.java"), r#"
class Captor<T> {
    static <U, S extends U> Captor<U> forClass(Class<S> value) { return null; }
    T getValue() { return null; }
}
class Report { void submit() {} }
class Probe {
    void run() {
        var captor = Captor.forClass(Report.class);
        captor.getValue().submit();
    }
}
"#).unwrap();
        let mut conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        crate::indexer::index_directory(&mut conn, root.path(), false, false).unwrap();
        build_symbol_graph(&mut conn, root.path(), false).unwrap();
        let callers: i64 = conn.query_row(
            "SELECT count(*) FROM symbol_edges edge
             JOIN symbols caller ON caller.id = edge.source_id
             JOIN symbols target ON target.id = edge.target_id
             WHERE caller.name = 'run' AND target.qualified_name = 'Report.submit'",
            [],
            |row| row.get(0),
        ).unwrap();
        assert_eq!(callers, 1);
    }

    #[test]
    fn java_generic_result_uses_receiver_bound() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        std::fs::create_dir_all(&base).unwrap();
        let root = tempfile::tempdir_in(base).unwrap();
        std::fs::write(
            root.path().join("Factory.java"),
            r#"package library;
interface Policy<R> {}
class PolicyListeners<S, R> {}
abstract class FailurePolicy<S, R> extends PolicyListeners<S, R> implements Policy<R> {}
abstract class DelayablePolicy<S, R> extends FailurePolicy<S, R> {}
public class Factory {
    public interface Supplier<T> { T get(); }
    public interface Contextual<T> { T get(Object context); }
    public static class RetryPolicy<R> extends DelayablePolicy<RetryPolicy<R>, R> {}
    public static class Executor<R> extends PolicyListeners<Executor<R>, R> {
        public <T extends R> T get(Supplier<T> supplier) { return supplier.get(); }
        public <T extends R> T get(Contextual<T> supplier) { return supplier.get(null); }
    }
    public static <R, P extends Policy<R>> Executor<R> with(P policy, P... rest) { return null; }
    public static <R, P extends Policy<R>> Executor<R> with(P[] policies) { return null; }
    public static <R> Executor<R> with(java.util.List<? extends Policy<R>> policies) { return null; }
}
"#,
        )
        .unwrap();
        std::fs::write(
            root.path().join("Probe.java"),
            r#"import library.Factory;
import library.Factory.Executor;
import library.Factory.RetryPolicy;
import library.Factory.Supplier;
class Probe {
    record Result(int value) {}
    int run(Executor<Result> executor, Supplier<Result> supplier) {
        return executor.get(supplier).value();
    }
    int fromFactory(RetryPolicy<Result> policy, Supplier<Result> supplier) {
        var result = Factory.with(policy).get(supplier);
        return result.value();
    }
    int fromObjectPolicy(RetryPolicy<Object> policy, Supplier<Result> supplier) {
        var result = Factory.with(policy).get(supplier);
        return result.value();
    }
}
"#,
        )
        .unwrap();
        let mut conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        crate::indexer::index_directory(&mut conn, root.path(), false, false).unwrap();
        build_symbol_graph(&mut conn, root.path(), false).unwrap();
        let callers: i64 = conn.query_row(
            "SELECT count(*) FROM symbol_edges edge
             JOIN symbols caller ON caller.id = edge.source_id
             JOIN symbols target ON target.id = edge.target_id
             WHERE caller.name IN ('run', 'fromFactory', 'fromObjectPolicy') AND target.name = 'value'",
            [],
            |row| row.get(0),
        ).unwrap();
        assert_eq!(callers, 3);
    }

    #[test]
    fn java_scalar_generic_result_uses_invocation_witness() {
        let base = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        std::fs::create_dir_all(&base).unwrap();
        let root = tempfile::tempdir_in(base).unwrap();
        std::fs::write(
            root.path().join("Probe.java"),
            r#"package view;
class Leaf { int beacon() { return 1; } }
class Probe {
 <T> T identity(T input) { return input; }
 int inferred(Leaf input) {
  return identity(input).beacon();
 }
}
class Foreign {}
class Invalid {
 <T extends Leaf> T bounded(T input) { return input; }
 int rejected(Foreign input) { return bounded(input).beacon(); }
}
"#,
        )
        .unwrap();
        let mut conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        crate::indexer::index_directory(&mut conn, root.path(), false, false).unwrap();
        let builder = Builder::load(&conn, root.path()).unwrap();
        let source = builder
            .syms
            .iter()
            .position(|symbol| symbol.name == "inferred")
            .unwrap() as u32;
        let owner = &builder.syms[source as usize];
        let java = builder.files[owner.file as usize].java.as_ref().unwrap();
        let targets = builder.java_invocation_targets(source, None, "identity", 6, 1, 0);
        assert_eq!(targets.len(), 1, "generic invocation target");
        let target = &builder.syms[targets[0] as usize];
        assert_eq!(
            java.return_parameter(&target.name, target.line, target.java_site),
            Some("T")
        );
        assert!(
            matches!(java.reference_parameter(&target.name, target.line, target.java_site, 0),
                         Some(JavaReceiver::Parameter(variable)) if variable == "T"),
            "formal method variable metadata"
        );
        assert!(
            java.invocation_arguments(&owner.name, owner.line, owner.java_site, 6, "identity")
                .is_some(),
            "invocation arguments"
        );
        let argument = java
            .invocation_arguments(&owner.name, owner.line, owner.java_site, 6, "identity")
            .unwrap()[0]
            .as_ref()
            .unwrap();
        let (argument_owner, argument_type) = builder
            .java_invocation_argument(source, argument)
            .expect("typed argument");
        assert!(
            builder
                .java_invocation_identity(argument_owner, &argument_type, 0)
                .is_some(),
            "argument identity: {argument_type}"
        );
        let call = java
            .expression_call(&owner.name, owner.line, owner.java_site, 6, "beacon")
            .unwrap()
            .as_ref()
            .unwrap();
        assert!(
            !builder
                .java_receiver_classes(source, &call.receiver, 0)
                .is_empty(),
            "inferred result receiver"
        );
        let source = builder
            .syms
            .iter()
            .position(|symbol| symbol.name == "rejected")
            .unwrap() as u32;
        let owner = &builder.syms[source as usize];
        let call = java
            .expression_call(&owner.name, owner.line, owner.java_site, 12, "beacon")
            .unwrap()
            .as_ref()
            .unwrap();
        assert!(
            builder
                .java_receiver_classes(source, &call.receiver, 0)
                .is_empty(),
            "invalid scalar inference must not fall back to its erased bound"
        );
    }

    #[test]
    fn classify_usage_reads_qualifiers_and_receivers() {
        let ruby = |line: &'static str, name: &str| classify_usage(Some(line), name, true);
        assert_eq!(
            ruby("::Billing::Models::Invoice.find(1)", "Invoice"),
            Usage::Qualified {
                absolute: true,
                path: "Billing::Models"
            }
        );
        assert_eq!(
            ruby("Billing::Invoice.find(1)", "Billing"),
            Usage::Namespace
        );
        assert_eq!(
            ruby("Billing::CreateService.call(params)", "call"),
            Usage::TypeReceiver("Billing::CreateService")
        );
        assert_eq!(
            ruby("user.update_profile(attrs)", "update_profile"),
            Usage::UnknownReceiver("user")
        );
        assert_eq!(ruby("self.refresh(now)", "refresh"), Usage::SelfReceiver);
        assert_eq!(
            ruby("  .where(active: true)", "where"),
            Usage::UnknownReceiver("")
        );
        assert_eq!(ruby("render(Invoice)", "Invoice"), Usage::Bare);
        assert_eq!(
            classify_usage(Some("[...items].map(f)"), "items", false),
            Usage::Bare
        );
    }

    #[test]
    fn classify_usage_separates_code_from_data() {
        let ruby = |line: &'static str, name: &str| classify_usage(Some(line), name, true);
        assert_eq!(
            ruby("required(:company).filled(type?: Company)", "type?"),
            Usage::Label
        );
        assert_eq!(
            ruby("item_type: 'Invoice',", "Invoice"),
            Usage::StringLiteral
        );
        assert_eq!(
            ruby("it 'creates the invoice (twice)' do", "invoice"),
            Usage::Prose
        );
        assert_eq!(
            ruby("total = sum(x) # see Invoice", "Invoice"),
            Usage::Prose
        );
        assert_eq!(
            ruby("log(\"#{Invoice.count} rows\")", "Invoice"),
            Usage::Bare
        );
        assert_eq!(
            ruby("type: 'Billing::Invoice'", "Billing"),
            Usage::Namespace
        );
        assert_eq!(
            ruby("allow(File).to receive(:exist?).and_return(true)", "exist?"),
            Usage::Symbol
        );
        assert_eq!(
            ruby("scope.except(:select).select('id')", "select"),
            Usage::UnknownReceiver("")
        );
        assert_eq!(ruby("  Invoice", "Payment"), Usage::Unseen);
        assert_eq!(
            ruby("before_save :normalize, if: :paid?", "paid?"),
            Usage::Symbol
        );
        assert_eq!(
            ruby("rows.map(&:total).sum", "total"),
            Usage::UnknownReceiver("")
        );
        assert_eq!(
            ruby("delegate :name, :email, to: :owner", "email"),
            Usage::UnknownReceiver("")
        );
        assert_eq!(
            ruby("delegate :name, :email, to: :owner", "owner"),
            Usage::Symbol
        );
        assert_eq!(
            classify_usage(Some("case KIND_INVOICE:"), "KIND_INVOICE", false),
            Usage::Bare
        );
    }

    #[test]
    fn js_imports_bind_local_names_to_modules() {
        let source = "import React, { useState } from 'react';\n\
                      import {\n  Button,\n  Icon as Glyph,\n} from 'shared/components';\n\
                      import type { Invoice } from './types';\n\
                      import * as api from '../api';\n\
                      const { fetchAll } = require('./legacy');\n";
        let mut targets = Vec::new();
        let imports = parse_module_imports("src/billing/List.tsx", source, &mut targets);
        let (exported, target) = &imports.bindings["Glyph"];
        assert_eq!(exported, "Icon");
        assert!(targets[*target].matches("frontend/shared/components/Icon/Icon"));
        let (_, invoice) = &imports.bindings["Invoice"];
        assert!(targets[*invoice].matches("src/billing/types"));
        assert!(targets[imports.namespaces["api"]].matches("src/api"));
        assert!(imports.bindings.contains_key("React"));
        assert!(imports.bindings.contains_key("fetchAll"));
    }

    #[test]
    fn autoload_path_follows_zeitwerk_inflection() {
        assert_eq!(autoload_path("Billing::HTTPClient"), "billing/http_client");
        assert_eq!(
            autoload_path("AjsJoin::CreateService"),
            "ajs_join/create_service"
        );
        assert_eq!(autoload_path("Api::V3::Jobs"), "api/v3/jobs");
    }

    #[test]
    fn import_targets_resolve_relative_and_directory_specifiers() {
        let target =
            ImportTarget::parse("src/features/list/List.tsx", "./components/Item").unwrap();
        assert!(target.matches("src/features/list/components/Item"));
        assert!(target.matches("src/features/list/components/Item/index"));
        assert!(!target.matches("src/features/list/components/ItemRow"));
        let up = ImportTarget::parse("spec/services/a_spec.rb", "../../app/services/base").unwrap();
        assert!(up.matches("app/services/base"));
        let bare = ImportTarget::parse("lib/tasks/x.rb", "billing/invoice").unwrap();
        assert!(bare.matches("lib/billing/invoice"));
        assert!(!bare.matches("lib/xbilling/invoice"));
    }

    #[test]
    fn reopened_type_names_the_type_a_block_extends() {
        assert_eq!(reopened_type("impl Point"), Some("Point"));
        assert_eq!(
            reopened_type("impl std::fmt::Display for geo::Point<T>"),
            Some("Point")
        );
        assert_eq!(
            reopened_type("impl Iterator for &'a mut Walker"),
            Some("Walker")
        );
        assert_eq!(reopened_type("Greeter+Extension"), Some("Greeter"));
        assert_eq!(reopened_type("NSString+Category"), Some("NSString"));
        assert_eq!(reopened_type("impl [u8]"), None);
        assert_eq!(reopened_type("Point"), None);
        assert_eq!(reopened_type("describe \"impl Point\""), None);
    }

    #[test]
    fn rust_impl_members_live_in_their_type_namespace() {
        let conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        for (id, path) in [(1, "src/point.rs"), (2, "src/main.rs")] {
            conn.execute(
                "INSERT INTO files (id, path, root_path, mtime, size) VALUES (?1, ?2, '', 0, 0)",
                rusqlite::params![id, path],
            )
            .unwrap();
        }
        let symbols: [(i64, &str, &str, i64, i64); 5] = [
            (1, "Point", "class", 1, 3),
            (1, "impl Point", "class", 5, 13),
            (1, "new", "function", 6, 8),
            (1, "norm", "function", 10, 12),
            (2, "main", "function", 1, 3),
        ];
        for (file, name, kind, line, end_line) in symbols {
            conn.execute(
                "INSERT INTO symbols (file_id, name, kind, line, end_line) VALUES (?1, ?2, ?3, ?4, ?5)",
                rusqlite::params![file, name, kind, line, end_line],
            )
            .unwrap();
        }
        let builder = Builder::load(&conn, Path::new("/nonexistent")).unwrap();
        let find = |name: &str| {
            builder
                .syms
                .iter()
                .position(|sym| sym.name == name)
                .unwrap() as u32
        };
        let new = find("new");
        assert_eq!(builder.syms[new as usize].qual, "point::Point::new");
        assert!(!builder.syms[new as usize].file_private);
        assert_eq!(builder.syms[find("main") as usize].qual, "main");

        let main = find("main");
        let main_file = builder.syms[main as usize].file;
        let resolution = builder
            .resolve_reference(
                main_file,
                main,
                "new",
                2,
                Some("    let p = Point::new(1);"),
            )
            .unwrap();
        assert_eq!(resolution.confidence, Confidence::Scoped);
        assert_eq!(resolution.targets, vec![new]);

        let norm = find("norm");
        let point_file = builder.syms[norm as usize].file;
        let resolution = builder
            .resolve_reference(point_file, norm, "new", 11, Some("        Self::new(0)"))
            .unwrap();
        assert_eq!(resolution.targets, vec![new]);
    }

    #[test]
    fn path_helpers_respect_segment_boundaries() {
        assert!(is_path_suffix("A::B::C", "B::C"));
        assert!(!is_path_suffix("A::XB::C", "B::C"));
        assert_eq!(common_namespace_depth("A::B::C", "A::B::D"), 2);
        assert_eq!(common_namespace_depth("", "A"), 0);
    }

    fn owner_fixture() -> Connection {
        let conn = Connection::open_in_memory().unwrap();
        db::init_db(&conn).unwrap();
        // File 4 shares file 1's relative path under an attached root.
        let files = [
            (1, "app/ranged.rb", ""),
            (2, "lib/rangeless.kt", ""),
            (3, "app/ties.rb", ""),
            (4, "app/ranged.rb", "/elsewhere/shared"),
        ];
        for (id, path, root_path) in files {
            conn.execute(
                "INSERT INTO files (id, path, root_path, mtime, size) VALUES (?1, ?2, ?3, 0, 0)",
                rusqlite::params![id, path, root_path],
            )
            .unwrap();
        }
        let symbols: [(i64, &str, &str, i64, Option<i64>); 17] = [
            (1, "json", "import", 0, Some(0)),
            (1, "Outer", "class", 1, Some(30)),
            (1, "first", "function", 3, Some(9)),
            (1, "include(name: 1)", "annotation", 5, Some(7)),
            (1, "Inner", "class", 11, Some(25)),
            (1, "include Helpers", "annotation", 12, Some(12)),
            (1, "second", "function", 13, Some(18)),
            (1, "LIMIT", "constant", 20, Some(20)),
            (2, "Widget", "class", 1, None),
            (2, "render", "function", 5, None),
            (2, "Printable", "annotation", 11, None),
            (2, "paint", "function", 12, None),
            (3, "Twins", "class", 1, Some(12)),
            (3, "left", "function", 3, Some(6)),
            (3, "right", "function", 3, Some(6)),
            (4, "Shadow", "class", 1, Some(35)),
            (4, "shadowed", "function", 10, Some(12)),
        ];
        for (file, name, kind, line, end_line) in symbols {
            conn.execute(
                "INSERT INTO symbols (file_id, name, kind, line, end_line) VALUES (?1, ?2, ?3, ?4, ?5)",
                rusqlite::params![file, name, kind, line, end_line],
            )
            .unwrap();
        }
        conn
    }

    #[test]
    fn owner_matches_find_owning_symbol_line_for_line() {
        let conn = owner_fixture();
        let builder = Builder::load(&conn, Path::new("/nonexistent")).unwrap();
        for row in db::load_graph_files(&conn).unwrap() {
            let file = &builder.files[builder.file_index[&row.id] as usize];
            for line in 0..=35 {
                let ours = builder
                    .owner(file, line)
                    .map(|s| builder.syms[s as usize].name.clone());
                let expected =
                    db::find_owning_symbol(&conn, Some(row.root_path.as_str()), &row.path, line)
                        .unwrap()
                        .map(|symbol| symbol.name);
                if file.path == "app/ties.rb" && (3..=6).contains(&line) {
                    // Equal ranges: SQLite breaks the tie arbitrarily, the
                    // builder deterministically takes the first definition.
                    assert!(matches!(ours.as_deref(), Some("left" | "right")));
                    continue;
                }
                assert_eq!(ours, expected, "{}{}:{line}", row.root_path, file.path);
            }
        }
    }

    #[test]
    fn owner_skips_import_and_annotation_lines_for_the_enclosing_definition() {
        let conn = owner_fixture();
        let builder = Builder::load(&conn, Path::new("/nonexistent")).unwrap();
        let file = |path: &str| {
            builder
                .files
                .iter()
                .find(|file| file.path == path && file.symbols.len() > 2)
                .unwrap()
        };
        let owner = |path: &str, line: i64| {
            builder
                .owner(file(path), line)
                .map(|s| builder.syms[s as usize].name.as_str())
        };
        assert_eq!(owner("app/ranged.rb", 0), None);
        assert_eq!(owner("app/ranged.rb", 6), Some("first"));
        assert_eq!(owner("app/ranged.rb", 12), Some("Inner"));
        assert_eq!(owner("lib/rangeless.kt", 11), Some("render"));
    }
}
