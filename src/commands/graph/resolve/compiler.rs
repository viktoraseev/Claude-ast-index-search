use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{BufRead, BufReader, BufWriter, Write};
use std::path::{Path, PathBuf};
use std::process::Command;

use anyhow::{ensure, Context, Result};
use rusqlite::Connection;
use serde::Deserialize;

use super::{Builder, Confidence, DropReason, Resolution};

#[derive(Default)]
pub(super) struct Site {
    targets: Vec<u32>,
    external_only: bool,
}

impl Site {
    pub(super) fn refine(
        &self,
        builder: &Builder,
        native: Result<Resolution, DropReason>,
    ) -> Result<Resolution, DropReason> {
        if self.external_only {
            let mut native = native?;
            let project_dependency = |id: &u32| builder.syms[*id as usize].kind != "function";
            native.targets.retain(project_dependency);
            native.alternatives.retain(project_dependency);
            return if native.targets.is_empty() {
                Err(DropReason::External)
            } else {
                Ok(native)
            };
        }
        let mut result = native.unwrap_or_else(|_| Resolution::new(Confidence::Scoped, Vec::new()));
        if !result.confidence.is_resolved() {
            result.alternatives.append(&mut result.targets);
            result.confidence = Confidence::Scoped;
        }
        for &target in &self.targets {
            if !result.targets.contains(&target) {
                result.targets.push(target);
                result.confidence = result.confidence.max(Confidence::Scoped);
            }
        }
        result
            .alternatives
            .retain(|id| !result.targets.contains(id));
        Ok(result)
    }
}

pub(super) type Calls = HashMap<u32, HashMap<String, HashMap<i64, Site>>>;

#[derive(Deserialize)]
struct Scope {
    roots: Vec<PathBuf>,
    search_path: Vec<PathBuf>,
}

#[derive(Deserialize)]
struct Model {
    classpath: Vec<PathBuf>,
    source_roots: Vec<PathBuf>,
    #[serde(default)]
    scopes: Vec<Scope>,
}

fn write_paths(out: &mut impl Write, paths: &[PathBuf]) -> Result<()> {
    out.write_all(&u32::try_from(paths.len())?.to_be_bytes())?;
    for path in paths {
        let bytes = path
            .to_str()
            .context("Java model path must be UTF-8")?
            .as_bytes();
        out.write_all(&u32::try_from(bytes.len())?.to_be_bytes())?;
        out.write_all(bytes)?;
    }
    Ok(())
}

pub(super) fn load(builder: &Builder, conn: &Connection, root: &Path) -> Result<Calls> {
    let Some(config) = std::env::var_os("AST_INDEX_JAVA_MODEL") else {
        return Ok(Calls::new());
    };
    let model: Model = serde_json::from_reader(File::open(config)?)?;
    ensure!(
        model
            .classpath
            .iter()
            .all(|p| p.is_absolute() && p.is_file()),
        "Java model classpath entries must be absolute files"
    );
    let root = root.canonicalize()?;
    let roots = model
        .source_roots
        .iter()
        .map(fs::canonicalize)
        .collect::<std::io::Result<Vec<_>>>()?;
    ensure!(
        roots.iter().all(|p| p.starts_with(&root) && p.is_dir()),
        "Java model source roots must be within the primary project"
    );
    let mut selected = Vec::new();
    for (index, file) in builder.files.iter().enumerate() {
        if file.java.is_none()
            || file.vendor
            || (!file.root_path.is_empty() && Path::new(&file.root_path) != root)
        {
            continue;
        }
        let path = root.join(&file.path);
        if roots.iter().any(|r| path.starts_with(r)) && !path.ends_with("module-info.java") {
            selected.push((path, index as u32));
        }
    }
    if selected.is_empty() {
        return Ok(Calls::new());
    }
    selected.sort_unstable();
    let (files, indices): (Vec<_>, Vec<_>) = selected.into_iter().unzip();
    let database = Path::new(
        conn.path()
            .context("Java model requires a file-backed index")?,
    );
    let temp = tempfile::tempdir_in(database.parent().context("missing index directory")?)?;
    let helper = temp.path().join("JavaGraphBindings.java");
    fs::write(&helper, include_bytes!("../JavaGraphBindings.java"))?;
    let input = temp.path().join("files");
    let mut stream = BufWriter::new(File::create(&input)?);
    for paths in [&model.classpath, &roots, &files] {
        write_paths(&mut stream, paths)?;
    }
    stream.write_all(&u32::try_from(model.scopes.len())?.to_be_bytes())?;
    for scope in model.scopes {
        ensure!(
            scope.roots.iter().all(|p| roots.contains(p))
                && scope
                    .search_path
                    .iter()
                    .all(|p| roots.contains(p) || model.classpath.contains(p)),
            "unknown entry in Java compile scope"
        );
        write_paths(&mut stream, &scope.roots)?;
        write_paths(&mut stream, &scope.search_path)?;
    }
    stream.flush()?;
    let output = temp.path().join("calls");
    let status = Command::new("java")
        .args(["-Xmx1500m", "-XX:-UsePerfData"])
        .arg(format!("-Djava.io.tmpdir={}", temp.path().display()))
        .arg(&helper)
        .arg(std::process::id().to_string())
        .current_dir(temp.path())
        .stdin(File::open(input)?)
        .stdout(File::create(&output)?)
        .status()
        .context("start Java graph attribution")?;
    ensure!(status.success(), "Java graph attribution failed ({status})");
    let mut calls = Calls::new();
    for row in BufReader::new(File::open(output)?).lines() {
        let row = row?;
        let parts: Vec<_> = row.split('\t').collect();
        let [caller, line, name, declaration, start, end] = parts.as_slice() else {
            anyhow::bail!("invalid Java graph binding");
        };
        let caller = *indices
            .get(caller.parse::<usize>()?)
            .context("unknown Java caller file")?;
        if *declaration == "external" {
            calls
                .entry(caller)
                .or_default()
                .entry((*name).to_owned())
                .or_default()
                .entry(line.parse()?)
                .or_default()
                .external_only = true;
            continue;
        }
        let file = *indices
            .get(declaration.parse::<usize>()?)
            .context("unknown Java declaration file")?;
        let range = start.parse::<i64>()?..=end.parse::<i64>()?;
        let mut candidates = builder.files[file as usize]
            .symbols
            .iter()
            .copied()
            .filter(|&id| {
                let symbol = &builder.syms[id as usize];
                symbol.kind == "function" && symbol.name == *name && range.contains(&symbol.line)
            });
        if let (Some(target), None) = (candidates.next(), candidates.next()) {
            let targets = calls
                .entry(caller)
                .or_default()
                .entry((*name).to_owned())
                .or_default()
                .entry(line.parse()?)
                .or_default();
            if !targets.targets.contains(&target) {
                targets.targets.push(target);
            }
        }
    }
    Ok(calls)
}
