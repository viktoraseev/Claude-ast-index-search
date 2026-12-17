import com.sun.source.tree.*;
import com.sun.source.util.*;
import java.io.*;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;
import javax.lang.model.element.*;
import javax.lang.model.type.TypeKind;
import javax.tools.*;

/** Project call bindings selected by javac with the supplied binary classpath. */
class JavaGraphBindings {
    static List<Path> paths(DataInputStream in) throws IOException {
        int count = in.readInt();
        var result = new ArrayList<Path>(count);
        for (int i = 0; i < count; i++) {
            int length = in.readInt();
            result.add(Path.of(new String(in.readNBytes(length), StandardCharsets.UTF_8)));
        }
        return result;
    }

    public static void main(String[] args) throws Exception {
        // A cancelled graph build can terminate the CLI while javac is still analyzing a batch.
        ProcessHandle.of(Long.parseLong(args[0])).orElseThrow().onExit()
            .thenRun(() -> Runtime.getRuntime().halt(1));
        var in = new DataInputStream(new BufferedInputStream(System.in));
        var jars = paths(in);
        var roots = paths(in);
        var files = paths(in);
        var ids = new HashMap<URI, Integer>();
        for (int i = 0; i < files.size(); i++) ids.put(files.get(i).toUri(), i);
        int scopeCount = in.readInt();
        var scopes = new LinkedHashMap<List<Path>, List<Path>>();
        var scopeByRoot = new HashMap<Path, List<Path>>();
        for (int i = 0; i < scopeCount; i++) {
            var owners = paths(in);
            var order = paths(in);
            for (var root : owners) scopeByRoot.put(root, order);
        }
        if (scopeCount == 0) {
            var order = new ArrayList<Path>(roots);
            order.addAll(jars);
            scopes.put(order, files);
        } else {
            for (var file : files) {
                for (var path = file.getParent(); path != null; path = path.getParent()) {
                    var order = scopeByRoot.get(path);
                    if (order != null) {
                        scopes.computeIfAbsent(order, k -> new ArrayList<>()).add(file);
                        break;
                    }
                }
            }
        }
        var jarPaths = new HashSet<>(jars);
        for (var group : scopes.entrySet())
            compile(group.getKey(), jarPaths, group.getValue(), ids);
    }

    static void compile(List<Path> order, Set<Path> jars, List<Path> files, Map<URI, Integer> ids)
            throws IOException {
        var compiler = ToolProvider.getSystemJavaCompiler();
        try (var manager = compiler.getStandardFileManager(null, Locale.ROOT, StandardCharsets.UTF_8)) {
            manager.setLocationFromPaths(StandardLocation.CLASS_PATH, order.stream().filter(jars::contains).toList());
            manager.setLocationFromPaths(StandardLocation.SOURCE_PATH, order.stream().filter(p -> !jars.contains(p)).toList());
            var scoped = new OrderedSources(manager, order, ids.keySet());
            for (int i = 0; i < files.size(); i += 48) {
                var batch = files.subList(i, Math.min(i + 48, files.size()));
                var diagnostics = new DiagnosticCollector<JavaFileObject>();
                var task = (JavacTask) compiler.getTask(null, scoped, diagnostics,
                    List.of("-proc:none", "-implicit:none", "-Xprefer:source", "-Xmaxerrs", "20000",
                            "--enable-preview", "--source", Integer.toString(Runtime.version().feature())),
                    null, manager.getJavaFileObjectsFromPaths(batch));
                var units = task.parse();
                task.analyze();
                var errors = new HashMap<URI, NavigableSet<Long>>();
                int count = 0;
                for (var diagnostic : diagnostics.getDiagnostics()) {
                    if (diagnostic.getKind() != Diagnostic.Kind.ERROR) continue;
                    if (++count >= 20000 || diagnostic.getSource() == null || diagnostic.getPosition() < 0) {
                        count = 20000;
                        break;
                    }
                    errors.computeIfAbsent(diagnostic.getSource().toUri(), k -> new TreeSet<>())
                        .add(diagnostic.getPosition());
                }
                if (count < 20000) {
                    var trees = Trees.instance(task);
                    for (var unit : units) {
                        var calls = new Calls(trees, ids, errors, unit);
                        calls.scan(unit, null);
                        calls.external.forEach((site, hits) -> {
                            if (hits.equals(calls.sites.get(site)))
                                System.out.println(ids.get(unit.getSourceFile().toUri()) + "\t" + site
                                    + "\texternal\t0\t0");
                        });
                    }
                }
            }
        }
    }

    /** javac otherwise searches every source root before the first binary dependency. */
    static class OrderedSources extends ForwardingJavaFileManager<StandardJavaFileManager> {
        final Map<Path, Integer> ranks = new HashMap<>();
        final Map<URI, Boolean> visible = new HashMap<>();
        final Set<URI> indexed;
        OrderedSources(StandardJavaFileManager manager, List<Path> order, Set<URI> indexed) {
            super(manager);
            this.indexed = indexed;
            for (int i = 0; i < order.size(); i++) ranks.putIfAbsent(order.get(i), i);
        }

        boolean visible(JavaFileObject source) throws IOException {
            var uri = source.toUri();
            if (!indexed.contains(uri)) return false;
            if (visible.containsKey(uri)) return visible.get(uri);
            var name = inferBinaryName(StandardLocation.SOURCE_PATH, source);
            var compiled = fileManager.getJavaFileForInput(StandardLocation.CLASS_PATH, name, JavaFileObject.Kind.CLASS);
            boolean show = true;
            if (compiled != null && "jar".equals(compiled.toUri().getScheme())) {
                var location = compiled.toUri().getRawSchemeSpecificPart();
                int member = location.indexOf("!/");
                if (member >= 0) {
                    var archive = Path.of(URI.create(location.substring(0, member)));
                    for (var root = Path.of(uri).getParent(); root != null; root = root.getParent()) {
                        if (!ranks.containsKey(root)) continue;
                        show = ranks.get(root) < ranks.getOrDefault(archive, Integer.MAX_VALUE);
                        break;
                    }
                }
            }
            visible.put(uri, show);
            return show;
        }

        @Override public Iterable<JavaFileObject> list(Location loc, String pkg,
                Set<JavaFileObject.Kind> kinds, boolean recurse) throws IOException {
            var entries = super.list(loc, pkg, kinds, recurse);
            if (loc != StandardLocation.SOURCE_PATH) return entries;
            var result = new ArrayList<JavaFileObject>();
            for (var entry : entries)
                if (entry.getKind() != JavaFileObject.Kind.SOURCE || visible(entry)) result.add(entry);
            return result;
        }

        @Override public JavaFileObject getJavaFileForInput(Location loc, String name,
                JavaFileObject.Kind kind) throws IOException {
            var entry = super.getJavaFileForInput(loc, name, kind);
            return loc == StandardLocation.SOURCE_PATH && entry != null && !visible(entry) ? null : entry;
        }
    }

    static class Calls extends TreePathScanner<Void, Void> {
        final Trees trees;
        final Map<URI, Integer> ids;
        final Map<URI, NavigableSet<Long>> errors;
        final CompilationUnitTree unit;
        final SourcePositions positions;
        final Map<String, Integer> sites = new HashMap<>();
        final Map<String, Integer> external = new HashMap<>();

        Calls(Trees trees, Map<URI, Integer> ids, Map<URI, NavigableSet<Long>> errors,
              CompilationUnitTree unit) {
            this.trees = trees;
            this.ids = ids;
            this.errors = errors;
            this.unit = unit;
            this.positions = trees.getSourcePositions();
        }

        boolean valid(CompilationUnitTree input, long first, long last) {
            if (first < 0 || last <= first) return false;
            var diagnostics = errors.get(input.getSourceFile().toUri());
            Long next = diagnostics == null ? null : diagnostics.ceiling(first);
            return next == null || next >= last;
        }

        TreePath declaration(ExecutableElement method, TypeElement owner) {
            var target = trees.getPath(method);
            if (target != null) return target;
            if (owner.getKind() != ElementKind.RECORD || trees.getPath(owner) == null) return null;
            for (var component : owner.getRecordComponents()) {
                if (!method.equals(component.getAccessor())) continue;
                var record = trees.getPath(owner);
                for (var member : ((ClassTree) record.getLeaf()).getMembers()) {
                    if (member instanceof VariableTree field && field.getName().equals(component.getSimpleName()))
                        return new TreePath(record, field);
                }
            }
            return null;
        }

        void record(long caret, String spelling, List<? extends Tree> operands) {
            if (caret < 0 || spelling == null) return;
            var key = unit.getLineMap().getLineNumber(caret) + "\t" + spelling;
            sites.merge(key, 1, Integer::sum);
            var site = getCurrentPath();
            var call = site.getLeaf();
            if (caret < 0 || !valid(unit, positions.getStartPosition(unit, call),
                                    positions.getEndPosition(unit, call))) return;
            if (!(trees.getElement(site) instanceof ExecutableElement method)
                || !(method.getEnclosingElement() instanceof TypeElement owner)
                || owner.asType().getKind() == TypeKind.ERROR
                || method.getReturnType().getKind() == TypeKind.ERROR
                || method.getParameters().stream().anyMatch(p -> p.asType().getKind() == TypeKind.ERROR)) return;
            for (var operand : operands) {
                var type = trees.getTypeMirror(new TreePath(site, operand));
                if (type == null || type.getKind() == TypeKind.ERROR) return;
            }
            var target = declaration(method, owner);
            if (target == null) {
                if (trees.getPath(owner) == null) external.merge(key, 1, Integer::sum);
                return;
            }
            var input = target.getCompilationUnit();
            var fileId = ids.get(input.getSourceFile().toUri());
            if (fileId == null) return;
            var tree = target.getLeaf();
            long first = positions.getStartPosition(input, tree);
            long last = tree instanceof MethodTree decl && decl.getBody() != null
                ? positions.getStartPosition(input, decl.getBody()) : positions.getEndPosition(input, tree);
            if (!valid(input, first, last) || positions.getEndPosition(input, tree) < 0) return;
            var name = method.getKind() == ElementKind.CONSTRUCTOR ? owner.getSimpleName() : method.getSimpleName();
            System.out.println(ids.get(unit.getSourceFile().toUri()) + "\t" + unit.getLineMap().getLineNumber(caret)
                + "\t" + name + "\t" + fileId + "\t" + input.getLineMap().getLineNumber(first)
                + "\t" + input.getLineMap().getLineNumber(last - 1));
        }

        @Override public Void visitMethodInvocation(MethodInvocationTree call, Void unused) {
            var select = call.getMethodSelect();
            long caret = positions.getStartPosition(unit, select);
            var operands = new ArrayList<Tree>(call.getArguments());
            if (select instanceof MemberSelectTree member) {
                caret = positions.getEndPosition(unit, select) - member.getIdentifier().length();
                operands.add(member.getExpression());
            }
            String name = select instanceof MemberSelectTree m ? m.getIdentifier().toString() : select.toString();
            record(caret, name, operands);
            return super.visitMethodInvocation(call, unused);
        }

        static String simpleName(Tree type) {
            if (type instanceof ParameterizedTypeTree p) return simpleName(p.getType());
            if (type instanceof MemberSelectTree m) return m.getIdentifier().toString();
            if (type instanceof IdentifierTree i) return i.getName().toString();
            return null;
        }

        @Override public Void visitNewClass(NewClassTree call, Void unused) {
            Tree type = call.getIdentifier();
            if (type instanceof ParameterizedTypeTree p) type = p.getType();
            String name = simpleName(type);
            if (name != null) {
                long caret = positions.getEndPosition(unit, type) - name.length();
                if (call.getClassBody() == null) record(caret, name, call.getArguments());
                else if (caret >= 0) sites.merge(unit.getLineMap().getLineNumber(caret) + "\t" + name, 1, Integer::sum);
            }
            return super.visitNewClass(call, unused);
        }

        @Override public Void visitMemberReference(MemberReferenceTree ref, Void unused) {
            long caret = positions.getEndPosition(unit, ref) - ref.getName().length();
            if (ref.getMode() == MemberReferenceTree.ReferenceMode.NEW)
                caret = positions.getStartPosition(unit, ref.getQualifierExpression());
            record(caret, ref.getMode() == MemberReferenceTree.ReferenceMode.NEW
                ? simpleName(ref.getQualifierExpression()) : ref.getName().toString(), List.of(ref.getQualifierExpression()));
            return super.visitMemberReference(ref, unused);
        }
    }
}
