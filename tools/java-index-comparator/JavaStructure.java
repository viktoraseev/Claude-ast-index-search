import com.sun.source.tree.*;
import com.sun.source.doctree.DocCommentTree;
import com.sun.source.doctree.ReferenceTree;
import com.sun.source.util.*;
import javax.lang.model.element.*;
import javax.lang.model.type.ArrayType;
import javax.lang.model.type.DeclaredType;
import javax.lang.model.type.IntersectionType;
import javax.lang.model.type.TypeKind;
import javax.lang.model.type.TypeMirror;
import javax.lang.model.type.TypeVariable;
import javax.lang.model.type.WildcardType;
import javax.tools.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.*;
import java.util.regex.*;

/** Parse Java syntax with the JDK, independently of ast-index and its database. */
public class JavaStructure {
    static final Pattern DOC_MEMBER = Pattern.compile("#\\s*(\\p{javaJavaIdentifierStart}\\p{javaJavaIdentifierPart}*)");
    static String quote(String text) {
        StringBuilder out = new StringBuilder("\"");
        for (char c : text.toCharArray()) {
            switch (c) {
                case '"' -> out.append("\\\"");
                case '\\' -> out.append("\\\\");
                case '\n' -> out.append("\\n");
                case '\r' -> out.append("\\r");
                case '\t' -> out.append("\\t");
                default -> { if (c < 32) out.append(String.format("\\u%04x", (int)c)); else out.append(c); }
            }
        }
        return out.append('"').toString();
    }

    static String importIdentifier(Tree tree) {
        // Tree.toString() pretty-prints non-ASCII names as Unicode escapes;
        // identifier names retain the actual Java spelling and source anchor.
        if (tree instanceof IdentifierTree identifier) return identifier.getName().toString();
        if (tree instanceof MemberSelectTree member)
            return importIdentifier(member.getExpression()) + "." + member.getIdentifier();
        throw new IllegalStateException("Unexpected import identifier tree");
    }

    static String parse(Path file) throws Exception {
        return parse(file, null);
    }

    static String parse(Path file, String identityName) throws Exception {
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        if (compiler == null) throw new IllegalStateException("A JDK is required");
        String source = Files.readString(file);
        DiagnosticCollector<JavaFileObject> diagnostics = new DiagnosticCollector<>();
        try (StandardJavaFileManager manager = compiler.getStandardFileManager(diagnostics, null, null)) {
            JavacTask task = (JavacTask) compiler.getTask(null, manager, diagnostics,
                List.of("-proc:none", "--enable-preview", "--source", Integer.toString(Runtime.version().feature())),
                null, manager.getJavaFileObjects(file));
            CompilationUnitTree unit = task.parse().iterator().next();
            if (diagnostics.getDiagnostics().stream().anyMatch(d -> d.getKind() == Diagnostic.Kind.ERROR))
                return "{\"error\":\"JDK cannot parse this source version\"}";
            DocTrees docs = DocTrees.instance(task);
            DocSourcePositions positions = docs.getSourcePositions();
            List<String> entries = new ArrayList<>();
            new TreePathScanner<Void, Void>() {
                int start(Tree tree) { return (int) positions.getStartPosition(unit, tree); }
                int end(Tree tree) { return (int) positions.getEndPosition(unit, tree); }
                int namePosition(Tree tree, String name, String suffix) {
                    int begin = start(tree), finish = end(tree);
                    if (begin < 0 || finish < begin) throw new IllegalStateException("Missing source range");
                    if (tree instanceof VariableTree variable && variable.getInitializer() != null
                        && start(variable.getInitializer()) > begin)
                        finish = start(variable.getInitializer());
                    if (tree instanceof MethodTree method) {
                        if (method.getBody() != null) finish = start(method.getBody()) + 1;
                        if (!method.getParameters().isEmpty() && start(method.getParameters().get(0)) > begin)
                            finish = Math.min(finish, start(method.getParameters().get(0)));
                    }
                    Matcher matcher = Pattern.compile("(?<![\\w$])" + Pattern.quote(name) + "(?![\\w$])" + suffix)
                        .matcher(source.substring(begin, finish));
                    int found = -1;
                    while (matcher.find()) found = begin + matcher.start();
                    if (found < 0) throw new IllegalStateException("Missing declaration anchor");
                    return found;
                }
                void emit(String kind, String name, int position) {
                    emit(kind, name, position, position);
                }
                void emit(String kind, String name, int position, int finish) {
                    emit(kind, name, position, finish, "");
                }
                void emit(String kind, String name, int position, int finish, String extra) {
                    String qualified = qualifiedName(kind, name);
                    boolean api = !List.of("import", "usage", "annotation", "component", "documentation_reference").contains(kind)
                        && publicApi(getCurrentPath(), kind.equals("accessor"));
                    entries.add("{\"kind\":" + quote(kind) + ",\"name\":" + quote(name)
                        + ",\"line\":" + unit.getLineMap().getLineNumber(position)
                        + ",\"column\":" + (position - source.lastIndexOf('\n', position - 1))
                        + ",\"end_line\":" + unit.getLineMap().getLineNumber(Math.max(position, finish - 1))
                        + (qualified == null ? "" : ",\"qualified_name\":" + quote(qualified))
                        + ",\"public_api\":" + api + extra + "}");
                }
                boolean publicApi(TreePath path, boolean accessor) {
                    Tree declaration = path.getLeaf();
                    if (accessor && declaration instanceof ClassTree)
                        return publicApi(path, false);
                    ModifiersTree modifiers;
                    if (declaration instanceof ClassTree type) {
                        if (type.getSimpleName().length() == 0) return false;
                        modifiers = type.getModifiers();
                    } else if (declaration instanceof MethodTree method) modifiers = method.getModifiers();
                    else if (declaration instanceof VariableTree variable) modifiers = variable.getModifiers();
                    else return false;
                    TreePath parent = path.getParentPath();
                    if (parent == null) return false;
                    Tree owner = parent.getLeaf();
                    boolean implicit = owner instanceof ClassTree type
                        && (type.getKind() == Tree.Kind.INTERFACE || type.getKind() == Tree.Kind.ANNOTATION_TYPE
                            || (type.getKind() == Tree.Kind.ENUM && declaration instanceof VariableTree variable
                                && variable.getInitializer() instanceof NewClassTree
                                && source.substring(start(variable), end(variable)).stripLeading()
                                    .startsWith(variable.getName().toString())));
                    var flags = modifiers.getFlags();
                    if (flags.contains(javax.lang.model.element.Modifier.PRIVATE)
                        || flags.contains(javax.lang.model.element.Modifier.PROTECTED)
                        || (!flags.contains(javax.lang.model.element.Modifier.PUBLIC) && !implicit)) return false;
                    return owner instanceof CompilationUnitTree || (owner instanceof ClassTree && publicApi(parent, false));
                }
                String qualifiedName(String kind, String name) {
                    if (List.of("import", "usage", "annotation", "documentation_reference").contains(kind)) return null;
                    List<String> owners = new ArrayList<>();
                    TreePath current = getCurrentPath();
                    for (TreePath path = current; path != null; path = path.getParentPath()) {
                        Tree tree = path.getLeaf();
                        if (tree instanceof ClassTree type) {
                            if (type.getSimpleName().length() == 0) return null;
                            owners.add(type.getSimpleName().toString());
                        } else if (path != current && (tree instanceof MethodTree || tree instanceof BlockTree)) {
                            return null; // Local and anonymous declarations have no Java qualified name.
                        }
                    }
                    Collections.reverse(owners);
                    if (!List.of("class", "interface", "enum").contains(kind)) owners.add(name);
                    String prefix = unit.getPackageName() == null ? "" : unit.getPackageName() + ".";
                    return prefix + String.join(".", owners);
                }
                String superConstructorType(ClassTree owner) {
                    Tree parent = owner.getExtendsClause();
                    while (parent != null) {
                        if (parent instanceof ParameterizedTypeTree type) parent = type.getType();
                        else if (parent instanceof AnnotatedTypeTree type) parent = type.getUnderlyingType();
                        else break;
                    }
                    String name = parent instanceof IdentifierTree identifier ? identifier.getName().toString()
                        : parent instanceof MemberSelectTree member ? member.getIdentifier().toString() : null;
                    if (name == null) return "";
                    boolean enclosingInheritance = false;
                    boolean foundOwner = false;
                    for (TreePath path = getCurrentPath(); path != null; path = path.getParentPath()) {
                        if (path.getLeaf() == owner) foundOwner = true;
                        else if (foundOwner && path.getLeaf() instanceof ClassTree enclosing
                            && (enclosing.getExtendsClause() != null || !enclosing.getImplementsClause().isEmpty()
                                || enclosing.getSimpleName().isEmpty())) {
                            enclosingInheritance = true;
                            break;
                        }
                    }
                    int position = end(parent) - name.length();
                    return ",\"constructor_type\":" + quote(name)
                        + ",\"parent_simple\":" + (parent instanceof IdentifierTree)
                        + ",\"parent_enclosing_inheritance\":" + (!foundOwner || enclosingInheritance)
                        + ",\"parent_line\":" + unit.getLineMap().getLineNumber(position)
                        + ",\"parent_column\":" + (position - source.lastIndexOf('\n', position - 1));
                }
                List<VariableTree> recordComponents(ClassTree owner) {
                    return owner.getMembers().stream()
                        .filter(member -> member instanceof VariableTree field
                            && !field.getModifiers().getFlags()
                                .contains(javax.lang.model.element.Modifier.STATIC))
                        .map(member -> (VariableTree) member)
                        .toList();
                }
                void emitDocumentationReferences() {
                    DocCommentTree comment = docs.getDocCommentTree(getCurrentPath());
                    if (comment == null) return;
                    new DocTreeScanner<Void, Void>() {
                        @Override public Void visitReference(ReferenceTree tree, Void unused) {
                            int begin = (int) positions.getStartPosition(unit, comment, tree);
                            int finish = (int) positions.getEndPosition(unit, comment, tree);
                            if (begin < 0 || finish <= begin) return null;
                            Matcher member = DOC_MEMBER.matcher(source).region(begin, finish);
                            if (member.find()) {
                                int position = member.start(1);
                                emit("documentation_reference", member.group(1), position);
                            }
                            return null;
                        }
                    }.scan(comment, null);
                }
                @Override public Void visitMethod(MethodTree tree, Void unused) {
                    emitDocumentationReferences();
                    if (tree.getName().contentEquals("<init>")) {
                        ClassTree owner = (ClassTree) getCurrentPath().getParentPath().getLeaf();
                        String name = owner.getSimpleName().toString();
                        int position = namePosition(tree, name, "\\s*[({]");
                        List<? extends VariableTree> parameters = tree.getParameters();
                        VariableTree last = parameters.isEmpty() ? null : parameters.get(parameters.size() - 1);
                        boolean variadic = last != null && last.toString().endsWith("... " + last.getName());
                        boolean canonical = false;
                        if (owner.getKind() == Tree.Kind.RECORD) {
                            var components = recordComponents(owner);
                            canonical = parameters.size() == components.size();
                            for (int index = 0; canonical && index < parameters.size(); index++) {
                                var parameter = parameters.get(index);
                                var component = components.get(index);
                                canonical = parameter.getName().contentEquals(component.getName())
                                    && parameter.getType().toString().equals(component.getType().toString());
                            }
                        }
                        emit("constructor", name, position, end(tree), ",\"arity\":" + parameters.size()
                            + ",\"variadic\":" + variadic + ",\"canonical\":" + canonical
                            + ",\"constructor_owner_start\":" + start(owner)
                            + ",\"constructor_owner_kind\":" + quote(owner.getKind().name()));
                        // javac's parse-only tree omits the implicit super().
                        // IntelliJ anchors that reference at the constructor name.
                        boolean delegates = tree.getBody() != null && tree.getBody().getStatements().stream()
                            .anyMatch(statement -> statement instanceof ExpressionStatementTree expression
                                && expression.getExpression() instanceof MethodInvocationTree invocation
                                && (invocation.getMethodSelect() instanceof IdentifierTree identifier
                                    && List.of("this", "super").contains(identifier.getName().toString())
                                    || invocation.getMethodSelect() instanceof MemberSelectTree member
                                    && member.getIdentifier().contentEquals("super")));
                        if (!delegates && owner.getKind() == Tree.Kind.CLASS)
                            emit("usage", "super", position, position,
                                ",\"usage_kind\":\"constructor_call\",\"implicit\":true" + superConstructorType(owner));
                    } else {
                        String name = tree.getName().toString();
                        boolean overrides = tree.getModifiers().getAnnotations().stream()
                            .anyMatch(annotation -> List.of("Override", "java.lang.Override")
                                .contains(annotation.getAnnotationType().toString()));
                        String identity = "";
                        if (name.equals(identityName) && tree.getBody() != null) {
                            identity = ",\"method_identity\":" + quote(List.of(
                                tree.getModifiers().getFlags(), tree.getTypeParameters(), tree.getReturnType(),
                                String.valueOf(tree.getReceiverParameter()), tree.getParameters(),
                                tree.getThrows(), tree.getBody()).stream()
                                .map(value -> quote(value.toString()))
                                .collect(java.util.stream.Collectors.joining(",")));
                        }
                        emit("method", name, namePosition(tree, name, "\\s*\\("), end(tree),
                            ",\"overrides\":" + overrides + identity);
                    }
                    return super.visitMethod(tree, unused);
                }
                @Override public Void visitCompilationUnit(CompilationUnitTree tree, Void unused) {
                    scan(tree.getPackageAnnotations(), unused);
                    scan(tree.getImports(), unused);
                    scan(tree.getTypeDecls(), unused);
                    return null;
                }
                @Override public Void visitImport(ImportTree tree, Void unused) {
                    String full = importIdentifier(tree.getQualifiedIdentifier());
                    if (!full.endsWith(".*")) {
                        String name = full.substring(full.lastIndexOf('.') + 1);
                        emit("import", name, namePosition(tree, name, ""), end(tree));
                    }
                    return null;
                }
                @Override public Void visitIdentifier(IdentifierTree tree, Void unused) {
                    String name = tree.getName().toString();
                    int begin = start(tree), finish = end(tree);
                    // javac synthesizes the enum type at constant constructor
                    // sites. A lexical reference must have an actual source token.
                    if (!name.equals("this") && !name.equals("super") && begin >= 0 && finish >= begin
                        && source.substring(begin, finish).equals(name)) emitUsage(tree, name, begin);
                    return super.visitIdentifier(tree, unused);
                }
                @Override public Void visitMemberSelect(MemberSelectTree tree, Void unused) {
                    String name = tree.getIdentifier().toString();
                    if (!name.equals("class") && !name.equals("this") && !name.equals("super"))
                        emitUsage(tree, name, end(tree) - name.length());
                    return super.visitMemberSelect(tree, unused);
                }
                @Override public Void visitMemberReference(MemberReferenceTree tree, Void unused) {
                    if (tree.getMode() != MemberReferenceTree.ReferenceMode.NEW) {
                        String name = tree.getName().toString();
                        emitUsage(tree, name, end(tree) - name.length());
                    }
                    return super.visitMemberReference(tree, unused);
                }
                void emitUsage(Tree tree, String name, int position) {
                    TreePath parent = getCurrentPath().getParentPath();
                    Tree reference = tree;
                    while (parent != null && parent.getLeaf() instanceof ParameterizedTypeTree type
                        && type.getType() == reference) {
                        reference = parent.getLeaf();
                        parent = parent.getParentPath();
                    }
                    String syntax = tree instanceof MemberReferenceTree ? "method_reference"
                        : parent != null && parent.getLeaf() instanceof NewClassTree creation
                          && creation.getIdentifier() == reference ? "constructor_call"
                        : parent != null && parent.getLeaf() instanceof MemberReferenceTree member
                          && member.getMode() == MemberReferenceTree.ReferenceMode.NEW
                          && member.getQualifierExpression() == reference ? "constructor_reference"
                        : parent != null && parent.getLeaf() instanceof MethodInvocationTree call
                          && call.getMethodSelect() == tree ? "call" : "value";
                    String extra = ",\"usage_kind\":" + quote(syntax);
                    if (syntax.equals("constructor_call") && parent.getLeaf() instanceof NewClassTree creation) {
                        extra += ",\"arguments\":" + creation.getArguments().size();
                    }
                    if (syntax.equals("call") && parent.getLeaf() instanceof MethodInvocationTree call) {
                        extra += ",\"arguments\":" + call.getArguments().size();
                    }
                    Tree memberReference = tree instanceof MemberReferenceTree ? tree
                        : syntax.equals("constructor_reference") ? parent.getLeaf() : null;
                    if (memberReference != null) {
                        int begin = start(memberReference);
                        extra += ",\"reference_line\":" + unit.getLineMap().getLineNumber(begin)
                            + ",\"reference_column\":" + (begin - source.lastIndexOf('\n', begin - 1));
                    }
                    emit("usage", name, position, position, extra);
                }
                @Override public Void visitMethodInvocation(MethodInvocationTree tree, Void unused) {
                    Tree select = tree.getMethodSelect();
                    String name = select instanceof IdentifierTree identifier ? identifier.getName().toString()
                        : select instanceof MemberSelectTree member && member.getIdentifier().contentEquals("super")
                            ? "super" : "";
                    if (List.of("this", "super").contains(name)) {
                        int position = select instanceof IdentifierTree ? start(select) : end(select) - name.length();
                        String extra = "";
                        if (name.equals("super")) {
                            for (TreePath path = getCurrentPath(); path != null; path = path.getParentPath()) {
                                if (path.getLeaf() instanceof ClassTree owner) {
                                    extra = superConstructorType(owner);
                                    break;
                                }
                            }
                        }
                        emit("usage", name, position, position, ",\"usage_kind\":\"constructor_call\""
                            + ",\"arguments\":" + tree.getArguments().size() + extra);
                    }
                    return super.visitMethodInvocation(tree, unused);
                }
                @Override public Void visitVariable(VariableTree tree, Void unused) {
                    emitDocumentationReferences();
                    if (getCurrentPath().getParentPath().getLeaf() instanceof ClassTree owner
                        && (owner.getKind() != Tree.Kind.RECORD || tree.getModifiers().getFlags().contains(javax.lang.model.element.Modifier.STATIC))) {
                        String name = tree.getName().toString();
                        // javac gives enum constants a synthetic type without
                        // an end position, anchored at the identifier. With
                        // arguments, NewClassTree starts at '(', not the name;
                        // annotations may start VariableTree earlier still.
                        boolean constant = owner.getKind() == Tree.Kind.ENUM && tree.getInitializer() instanceof NewClassTree
                            && end(tree.getType()) < 0;
                        emit(constant ? "constant" : "property", name,
                            constant ? start(tree.getType()) : namePosition(tree, name, ""), end(tree));
                        if (constant) {
                            // javac's enum creation type is synthetic: the real
                            // constructor reference is anchored at the constant.
                            emit("usage", owner.getSimpleName().toString(), start(tree.getType()),
                                start(tree.getType()), ",\"usage_kind\":\"constructor_call\",\"implicit\":true"
                                    + ",\"arguments\":" + ((NewClassTree) tree.getInitializer()).getArguments().size());
                        }
                    }
                    return super.visitVariable(tree, unused);
                }
                @Override public Void visitClass(ClassTree tree, Void unused) {
                    emitDocumentationReferences();
                    String typeName = tree.getSimpleName().toString();
                    if (!typeName.isEmpty()) {
                        // Java comments are whitespace between declaration tokens.
                        Matcher anchor = Pattern.compile("(?:class|interface|enum|record)"
                            + "(?:\\s|/\\*.*?\\*/|//[^\\r\\n]*(?:\\r\\n|\\r|\\n))+("
                            + Pattern.quote(typeName) + ")(?![\\w$])", Pattern.DOTALL)
                            .matcher(source.substring(start(tree), end(tree)));
                        if (!anchor.find()) throw new IllegalStateException("Missing type anchor");
                        String kind = switch (tree.getKind()) {
                            case INTERFACE, ANNOTATION_TYPE -> "interface";
                            case ENUM -> "enum";
                            default -> "class";
                        };
                        int position = start(tree) + anchor.start(1);
                        String extra = ",\"type_kind\":" + quote(tree.getKind().name())
                            + ",\"type_start\":" + start(tree)
                            + ",\"top_level\":" + (getCurrentPath().getParentPath().getLeaf() == unit);
                        if (tree.getKind() == Tree.Kind.RECORD)
                            extra += ",\"record_arity\":" + recordComponents(tree).size()
                                + ",\"record_owner_start\":" + start(tree);
                        emit(kind, typeName, position, end(tree), extra);
                        if (tree.getKind() == Tree.Kind.CLASS && tree.getExtendsClause() != null
                            && tree.getMembers().stream().noneMatch(member -> member instanceof MethodTree method
                                && method.getName().contentEquals("<init>"))) {
                            emit("usage", "super", position, position,
                                ",\"usage_kind\":\"constructor_call\",\"implicit\":true" + superConstructorType(tree));
                        }
                    }
                    List<Tree> parents = new ArrayList<>(tree.getImplementsClause());
                    if (tree.getExtendsClause() != null) parents.add(tree.getExtendsClause());
                    for (Tree parent : parents) {
                        String text = parent.toString();
                        StringBuilder erased = new StringBuilder();
                        int depth = 0;
                        for (char c : text.toCharArray()) {
                            if (c == '<') depth++; else if (c == '>') depth--;
                            else if (depth == 0 && !Character.isWhitespace(c)) erased.append(c);
                        }
                        entries.add("{\"kind\":\"parent\",\"owner\":" + quote(tree.getSimpleName().toString())
                            + ",\"name\":" + quote(erased.toString()) + "}");
                    }
                    if (tree.getKind() == Tree.Kind.RECORD) {
                        // Records cannot declare instance fields outside their header.
                        for (Tree member : tree.getMembers()) {
                            if (!(member instanceof VariableTree field)
                                || field.getModifiers().getFlags().contains(javax.lang.model.element.Modifier.STATIC)) continue;
                            String component = field.getName().toString();
                            int position = namePosition(field, component, "");
                            emit("component", component, position);
                            boolean explicit = tree.getMembers().stream().anyMatch(m -> m instanceof MethodTree method
                                && method.getName().contentEquals(component) && method.getParameters().isEmpty());
                            if (!explicit) emit("accessor", component, position);
                        }
                    }
                    return super.visitClass(tree, unused);
                }
                @Override public Void visitAnnotation(AnnotationTree tree, Void unused) {
                    String name = tree.getAnnotationType().toString();
                    String simple = name.substring(name.lastIndexOf('.') + 1);
                    String extra = "";
                    TreePath parent = getCurrentPath().getParentPath();
                    if (List.of("Inject", "Autowired").contains(simple)
                        && parent != null && parent.getLeaf() instanceof ModifiersTree) {
                        Tree owner = parent.getParentPath().getLeaf();
                        List<Tree> types = new ArrayList<>();
                        if (owner instanceof VariableTree variable) types.add(variable.getType());
                        if (owner instanceof MethodTree method)
                            for (VariableTree parameter : method.getParameters()) types.add(parameter.getType());
                        List<String> targets = new ArrayList<>();
                        for (Tree type : types) {
                            if (type == null || start(type) < 0 || end(type) < start(type)) continue;
                            new TreeScanner<Void, Void>() {
                                void target(String name, int position) {
                                    targets.add("{\"name\":" + quote(name) + ",\"line\":"
                                        + unit.getLineMap().getLineNumber(position) + "}");
                                }
                                @Override public Void visitIdentifier(IdentifierTree identifier, Void unused) {
                                    target(identifier.getName().toString(), start(identifier));
                                    return null;
                                }
                                @Override public Void visitMemberSelect(MemberSelectTree member, Void unused) {
                                    String name = member.getIdentifier().toString();
                                    target(name, end(member) - name.length());
                                    return super.visitMemberSelect(member, unused);
                                }
                                @Override public Void visitPrimitiveType(PrimitiveTypeTree primitive, Void unused) {
                                    target(primitive.toString(), start(primitive));
                                    return null;
                                }
                                @Override public Void visitAnnotation(AnnotationTree annotation, Void unused) {
                                    return null; // Type-use annotation names/arguments are not injected types.
                                }
                            }.scan(type, null);
                        }
                        extra = ",\"injection_targets\":[" + String.join(",", targets) + "]";
                    }
                    if (List.of("Provides", "Binds").contains(simple)
                        && parent != null && parent.getLeaf() instanceof ModifiersTree
                        && parent.getParentPath().getLeaf() instanceof MethodTree method
                        && method.getReturnType() != null) {
                        Tree type = method.getReturnType();
                        while (true) {
                            if (type instanceof ParameterizedTypeTree parameterized) type = parameterized.getType();
                            else if (type instanceof AnnotatedTypeTree annotated) type = annotated.getUnderlyingType();
                            else if (type instanceof ArrayTypeTree array) type = array.getType();
                            else break;
                        }
                        extra += ",\"method_name\":" + quote(method.getName().toString())
                            + ",\"method_position\":" + start(method)
                            + ",\"return_type\":" + quote(type.toString());
                    }
                    emit("annotation", "@" + simple, start(tree), start(tree), extra);
                    String junitMethodSource = "org.junit.jupiter.params.provider.MethodSource";
                    String annotationName = tree.getAnnotationType().toString();
                    if (annotationName.equals(junitMethodSource) || annotationName.equals("MethodSource")
                        && unit.getImports().stream().anyMatch(declaration ->
                            !declaration.isStatic()
                            && importIdentifier(declaration.getQualifiedIdentifier()).equals(junitMethodSource))) {
                        for (ExpressionTree argument : tree.getArguments()) {
                            ExpressionTree value = argument instanceof AssignmentTree assignment
                                ? assignment.getExpression() : argument;
                            List<? extends ExpressionTree> values = value instanceof NewArrayTree array
                                && array.getInitializers() != null ? array.getInitializers() : List.of(value);
                            for (ExpressionTree expression : values) {
                                if (expression instanceof LiteralTree literal && literal.getValue() instanceof String method) {
                                    emit("junit_method_source", method, start(literal), end(literal));
                                }
                            }
                        }
                    }
                    return super.visitAnnotation(tree, unused);
                }
            }.scan(unit, null);
            List<String> imports = new ArrayList<>();
            List<String> staticImports = new ArrayList<>();
            for (ImportTree declaration : unit.getImports()) {
                String identifier = quote(importIdentifier(declaration.getQualifiedIdentifier()));
                imports.add(identifier);
                if (declaration.isStatic()) staticImports.add(identifier);
            }
            String packageName = unit.getPackageName() == null ? "" : unit.getPackageName().toString();
            return "{\"entries\":[" + String.join(",", entries)
                + "],\"package\":" + quote(packageName)
                + ",\"imports\":[" + String.join(",", imports) + "]"
                + ",\"static_imports\":[" + String.join(",", staticImports) + "]}";
        }
    }

    public static void main(String[] args) throws Exception {
        if (args.length == 3 && args[0].equals("--method-identity")) {
            System.out.println(parse(Path.of(args[1]), args[2]));
            return;
        }
        if (args.length == 1 && args[0].equals("--source-worker")) {
            runSourceWorker();
            return;
        }
        if ((args.length >= 4 && args.length <= 7)
                && (args[0].equals("--source-methods") || args[0].equals("--source-constructors"))) {
            System.out.println(sourceCalls(Path.of(args[1]), Set.of(args[2].split(",")), args[3],
                args[0].equals("--source-constructors"), args.length >= 5 && !args[4].isEmpty() ? args[4] : null,
                args.length >= 6 ? args[5] : "", args.length == 7 ? args[6] : ""));
            return;
        }
        if (args.length == 6 && args[0].equals("--this-constructor")) {
            System.out.println(thisConstructor(Path.of(args[1]), Long.parseLong(args[2]),
                Long.parseLong(args[3]), args[4], args[5]));
            return;
        }
        if (args.length == 4 && args[0].equals("--jdk-invocation")) {
            try {
                System.out.println(jdkInvocation(Path.of(args[1]), Long.parseLong(args[2]), Long.parseLong(args[3])));
            } catch (Exception error) {
                System.out.println("null");
            }
            return;
        }
        try (BufferedReader input = new BufferedReader(new InputStreamReader(System.in))) {
            for (String path; (path = input.readLine()) != null;) {
                try { System.out.println(parse(Path.of(path))); }
                catch (Exception error) { System.out.println("{\"error\":\"Independent Java structure parse failed\"}"); }
                System.out.flush();
            }
        }
    }

    static void runSourceWorker() throws IOException {
        var decoder = Base64.getDecoder();
        try (var input = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8))) {
            for (String line; (line = input.readLine()) != null;) {
                var args = Arrays.stream(line.split("\t", -1))
                    .map(value -> new String(decoder.decode(value), StandardCharsets.UTF_8))
                    .toArray(String[]::new);
                System.out.println(sourceCalls(Path.of(args[1]), Set.of(args[2].split(",")), args[3],
                    args[0].equals("--source-constructors"), null, "", args[4]));
            }
        }
    }

    /** Resolve explicit constructor delegation to a declaration in the same source file. */
    static String thisConstructor(Path file, long line, long column, String sourcePath,
                                  String classPath) throws IOException {
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        DiagnosticCollector<JavaFileObject> diagnostics = new DiagnosticCollector<>();
        try (StandardJavaFileManager manager = compiler.getStandardFileManager(diagnostics, null, null)) {
            manager.setLocation(StandardLocation.CLASS_PATH, List.of());
            manager.setLocation(StandardLocation.SOURCE_PATH, List.of());
            List<String> options = new ArrayList<>(List.of("-proc:none", "-Xmaxerrs", "10000", "--enable-preview",
                "--source", Integer.toString(Runtime.version().feature())));
            if (!sourcePath.isEmpty()) options.addAll(List.of("-sourcepath", sourcePath));
            if (!classPath.isEmpty()) options.addAll(List.of("-classpath", classPath));
            JavacTask task = (JavacTask) compiler.getTask(null, manager, diagnostics,
                options, null, manager.getJavaFileObjects(file));
            CompilationUnitTree unit = task.parse().iterator().next();
            task.analyze();
            var errors = diagnostics.getDiagnostics().stream().filter(d -> d.getKind() == Diagnostic.Kind.ERROR).toList();
            if (errors.size() >= 10000 || errors.stream().anyMatch(d -> d.getSource() == null || d.getPosition() < 0))
                return "null";
            String source = unit.getSourceFile().getCharContent(true).toString();
            Trees trees = Trees.instance(task);
            SourcePositions positions = trees.getSourcePositions();
            List<String> matches = new ArrayList<>();
            new TreePathScanner<Void, Void>() {
                boolean errorsIn(long start, long end) {
                    return start < 0 || end <= start || errors.stream().anyMatch(d ->
                        d.getSource().toUri().equals(unit.getSourceFile().toUri())
                        && start <= d.getPosition() && d.getPosition() < end);
                }

                boolean unresolved(TypeMirror type) {
                    return unresolved(type, new HashSet<>());
                }

                boolean unresolved(TypeMirror type, Set<Element> variables) {
                    if (type == null || type.getKind() == TypeKind.ERROR) return true;
                    if (type instanceof DeclaredType declared)
                        return unresolved(declared.getEnclosingType(), variables)
                            || declared.getTypeArguments().stream().anyMatch(arg -> unresolved(arg, variables));
                    if (type instanceof ArrayType array) return unresolved(array.getComponentType(), variables);
                    if (type instanceof WildcardType wildcard)
                        return wildcard.getExtendsBound() != null && unresolved(wildcard.getExtendsBound(), variables)
                            || wildcard.getSuperBound() != null && unresolved(wildcard.getSuperBound(), variables);
                    if (type instanceof TypeVariable variable && variables.add(variable.asElement()))
                        return unresolved(variable.getUpperBound(), variables);
                    if (type instanceof IntersectionType intersection)
                        return intersection.getBounds().stream().anyMatch(bound -> unresolved(bound, variables));
                    return false;
                }

                boolean constructorSignaturesResolved(TreePath ownerPath, ClassTree owner, long ownerStart) {
                    long headerEnd = Long.MAX_VALUE;
                    for (Tree member : owner.getMembers()) {
                        long start = positions.getStartPosition(unit, member);
                        if (start <= ownerStart) continue;
                        headerEnd = Math.min(headerEnd, start);
                        if (!(member instanceof MethodTree declaration) || declaration.getReturnType() != null) continue;
                        if (declaration.getBody() == null
                            || errorsIn(start, positions.getStartPosition(unit, declaration.getBody()))
                            || !(trees.getElement(new TreePath(ownerPath, declaration)) instanceof ExecutableElement method)
                            || method.getParameters().stream().anyMatch(parameter -> unresolved(parameter.asType())))
                            return false;
                    }
                    return headerEnd != Long.MAX_VALUE && !errorsIn(ownerStart, headerEnd);
                }

                @Override public Void visitMethodInvocation(MethodInvocationTree call, Void unused) {
                    if (!(call.getMethodSelect() instanceof IdentifierTree select)
                        || !select.getName().contentEquals("this")) return super.visitMethodInvocation(call, unused);
                    long caret = positions.getStartPosition(unit, select);
                    if (caret >= 0 && unit.getLineMap().getLineNumber(caret) == line
                        && sourceColumn(source, caret) == column) {
                        var element = trees.getElement(getCurrentPath());
                        var target = element == null ? null : trees.getPath(element);
                        if (target != null && target.getCompilationUnit() == unit
                            && target.getLeaf() instanceof MethodTree constructor
                            && constructor.getReturnType() == null
                            && target.getParentPath().getLeaf() instanceof ClassTree owner) {
                            long start = positions.getStartPosition(unit, constructor);
                            long end = positions.getEndPosition(unit, constructor);
                            long ownerStart = positions.getStartPosition(unit, owner);
                            long ownerEnd = positions.getEndPosition(unit, owner);
                            TreePath caller = getCurrentPath();
                            while (caller != null && !(caller.getLeaf() instanceof MethodTree))
                                caller = caller.getParentPath();
                            boolean unknownArgument = call.getArguments().stream().anyMatch(argument ->
                                unresolved(trees.getTypeMirror(new TreePath(getCurrentPath(), argument))));
                            if (start >= 0 && end > start && ownerStart >= 0 && ownerEnd > end
                                && caller != null && caller.getParentPath().getLeaf() == owner
                                && !errorsIn(positions.getStartPosition(unit, caller.getLeaf()), positions.getEndPosition(unit, call))
                                && !unknownArgument && constructorSignaturesResolved(target.getParentPath(), owner, ownerStart)) {
                                var locations = unit.getLineMap();
                                matches.add("{\"start\":" + start + ",\"end\":" + end
                                    + ",\"first\":[" + locations.getLineNumber(start) + ","
                                    + sourceColumn(source, start) + "],\"last\":["
                                    + locations.getLineNumber(end - 1) + ","
                                    + sourceColumn(source, end - 1) + "]}");
                            }
                        }
                    }
                    return super.visitMethodInvocation(call, unused);
                }
            }.scan(unit, null);
            return matches.size() == 1 ? matches.get(0) : "null";
        }
    }

    static long sourceColumn(String source, long position) {
        return position - source.lastIndexOf('\n', (int) position - 1);
    }

    /** Attribute requested Java call sites in one compilation of the caller. */
    static String sourceCalls(Path file, Set<String> sites, String sourcePath, boolean constructors,
                              String lombok, String processorSources, String classPath) throws IOException {
        final int maxErrors = 20000;
        var compiler = ToolProvider.getSystemJavaCompiler();
        var diagnostics = new DiagnosticCollector<JavaFileObject>();
        try (var manager = compiler.getStandardFileManager(diagnostics, null, null)) {
            manager.setLocationFromPaths(StandardLocation.CLASS_PATH, List.of());
            manager.setLocationFromPaths(StandardLocation.SOURCE_PATH, List.of());
            var options = new ArrayList<>(List.of("-Xmaxerrs", Integer.toString(maxErrors), "--enable-preview",
                "--source", Integer.toString(Runtime.version().feature())));
            if (lombok == null) {
                options.add("-proc:none");
            } else {
                options.addAll(List.of("-proc:full", "-processorpath", lombok,
                    "-processor", "lombok.launch.AnnotationProcessorHider$AnnotationProcessor"));
                classPath = classPath.isEmpty() ? lombok : lombok + java.io.File.pathSeparator + classPath;
            }
            if (!classPath.isEmpty()) options.addAll(List.of("-classpath", classPath));
            if (!sourcePath.isEmpty()) options.addAll(List.of("-sourcepath", sourcePath));
            var archives = new HashSet<Path>();
            if (!classPath.isEmpty()) {
                for (String entry : classPath.split(Pattern.quote(File.pathSeparator))) {
                    var archive = Path.of(entry);
                    if (entry.endsWith(".jar") && Files.isRegularFile(archive)) {
                        archives.add(archive.toRealPath());
                    }
                }
            }
            var compiledSources = new ArrayList<Path>(List.of(file));
            if (!processorSources.isEmpty()) {
                for (String source : processorSources.split(java.util.regex.Pattern.quote(java.io.File.pathSeparator)))
                    compiledSources.add(Path.of(source));
            }
            var task = (JavacTask) compiler.getTask(null, manager, diagnostics,
                options, null, manager.getJavaFileObjectsFromPaths(compiledSources));
            var unit = task.parse().iterator().next();
            task.analyze();
            var trees = Trees.instance(task);
            var positions = trees.getSourcePositions();
            var source = unit.getSourceFile().getCharContent(true).toString();
            var errors = diagnostics.getDiagnostics().stream()
                .filter(d -> d.getKind() == Diagnostic.Kind.ERROR).toList();
            if (errors.size() >= maxErrors || errors.stream().anyMatch(d -> d.getSource() == null || d.getPosition() < 0))
                return "null";
            List<String> matches = new ArrayList<>();
            new TreePathScanner<Void, Void>() {
                boolean erroneousSpan(CompilationUnitTree input, long first, long last) {
                    return first < 0 || last <= first || errors.stream().anyMatch(d ->
                        d.getSource().toUri().equals(input.getSourceFile().toUri())
                        && first <= d.getPosition() && d.getPosition() < last);
                }

                boolean unresolved(TreePath path) {
                    var type = trees.getTypeMirror(path);
                    return type == null || type.getKind() == TypeKind.ERROR || uncertainOuterField(path);
                }

                boolean uncertainOuterField(TreePath path) {
                    if (!(path.getLeaf() instanceof IdentifierTree)
                        || !(trees.getElement(path) instanceof VariableElement field)
                        || field.getKind() != ElementKind.FIELD) return false;
                    List<TypeElement> intervening = new ArrayList<>();
                    for (TreePath scope = path.getParentPath(); scope != null; scope = scope.getParentPath()) {
                        if (!(scope.getLeaf() instanceof ClassTree)
                            || !(trees.getElement(scope) instanceof TypeElement type)) continue;
                        if (type.equals(field.getEnclosingElement())) {
                            // An unresolved supertype of a nested class can
                            // supply an inherited field that shadows this one.
                            return intervening.stream().anyMatch(typeBetween -> !completeHierarchy(typeBetween));
                        }
                        intervening.add(type);
                    }
                    return false;
                }

                boolean completeHierarchy(TypeElement type) {
                    Deque<TypeElement> pending = new ArrayDeque<>();
                    Set<TypeElement> visited = new HashSet<>();
                    pending.add(type);
                    while (!pending.isEmpty()) {
                        var current = pending.remove();
                        if (!visited.add(current)) continue;
                        if (visited.size() > 1024) return false;
                        List<TypeMirror> parents = new ArrayList<>(current.getInterfaces());
                        parents.add(current.getSuperclass());
                        for (var parent : parents) {
                            if (parent.getKind() == TypeKind.NONE) continue;
                            if (parent.getKind() == TypeKind.ERROR
                                || !(task.getTypes().asElement(parent) instanceof TypeElement declaration)) return false;
                            pending.add(declaration);
                        }
                    }
                    return true;
                }

                void record(Tree call, long caret, List<TreePath> operands) {
                    if (caret < 0) return;
                    long line = unit.getLineMap().getLineNumber(caret);
                    long column = sourceColumn(source, caret);
                    if (!sites.contains(line + ":" + column)
                        || erroneousSpan(unit, positions.getStartPosition(unit, call), positions.getEndPosition(unit, call))) return;
                    // Resolving the selected executable first can finish lazy
                    // attribution of receivers changed by annotation processing.
                    var selected = trees.getElement(getCurrentPath());
                    if (operands.stream().anyMatch(this::unresolved)
                        || !(selected instanceof ExecutableElement method)
                        || method.getKind() != (constructors ? ElementKind.CONSTRUCTOR : ElementKind.METHOD)
                        || !(method.getEnclosingElement() instanceof TypeElement owner)
                        || owner.asType().getKind() == TypeKind.ERROR
                        || method.getReturnType().getKind() == TypeKind.ERROR
                        || method.getParameters().stream().anyMatch(p -> p.asType().getKind() == TypeKind.ERROR)) return;
                    var target = trees.getPath(method);
                    if (!constructors && target == null && owner.getKind() == ElementKind.RECORD
                        && trees.getPath(owner) instanceof TreePath record
                        && record.getLeaf() instanceof ClassTree declaration) {
                        for (var component : owner.getRecordComponents()) {
                            if (!method.equals(component.getAccessor())) continue;
                            for (var member : declaration.getMembers()) {
                                if (member instanceof VariableTree field
                                    && field.getName().contentEquals(component.getSimpleName())) {
                                    target = new TreePath(record, field);
                                    break;
                                }
                            }
                        }
                    }
                    if (constructors && (target == null || !(target.getLeaf() instanceof MethodTree declaration)
                        || declaration.getBody() == null)) return;
                    if (target == null) {
                        var module = task.getElements().getModuleOf(owner);
                        if (module != null && !module.isUnnamed()) {
                            String moduleName = module.getQualifiedName().toString();
                            try {
                                if (moduleName.startsWith("java.")
                                    && manager.getLocationForModule(StandardLocation.SYSTEM_MODULES, moduleName) != null)
                                    matches.add("{\"line\":" + line + ",\"column\":" + column
                                        + ",\"name\":" + quote(method.getSimpleName().toString())
                                        + ",\"platform_module\":" + quote(moduleName) + "}");
                            } catch (IOException error) {
                                // An unavailable platform module does not establish a binding.
                            }
                        } else if (!archives.isEmpty()) {
                            try {
                                String binary = task.getElements().getBinaryName(owner).toString();
                                var compiled = manager.getJavaFileForInput(
                                    StandardLocation.CLASS_PATH, binary, JavaFileObject.Kind.CLASS);
                                if (compiled != null && "jar".equals(compiled.toUri().getScheme())) {
                                    String location = compiled.toUri().getRawSchemeSpecificPart();
                                    int member = location.indexOf("!/");
                                    if (member >= 0) {
                                        var archive = Path.of(java.net.URI.create(location.substring(0, member))).toRealPath();
                                        if (archives.contains(archive)) {
                                            matches.add("{\"line\":" + line + ",\"column\":" + column
                                                + ",\"name\":" + quote(method.getSimpleName().toString())
                                                + ",\"classpath_archive\":" + quote(archive.toUri().toString())
                                                + ",\"binary_owner\":" + quote(binary) + "}");
                                        }
                                    }
                                }
                            } catch (IOException | IllegalArgumentException error) {
                                // An unavailable or unconfigured archive cannot prove an external binding.
                            }
                        }
                        return;
                    }
                    var input = target.getCompilationUnit();
                    long start = positions.getStartPosition(input, target.getLeaf());
                    long end = positions.getEndPosition(input, target.getLeaf());
                    long signatureEnd = target.getLeaf() instanceof MethodTree declaration && declaration.getBody() != null
                        ? positions.getStartPosition(input, declaration.getBody()) : end;
                    if (erroneousSpan(input, start, signatureEnd)) return;
                    var targetSource = input.getSourceFile();
                    String content;
                    try {
                        content = targetSource.getCharContent(true).toString();
                    } catch (IOException error) {
                        return;
                    }
                    matches.add("{\"line\":" + line + ",\"column\":" + column
                        + ",\"name\":" + quote((constructors ? owner.getSimpleName() : method.getSimpleName()).toString())
                        + ",\"file\":" + quote(targetSource.toUri().toString())
                        + ",\"first\":[" + input.getLineMap().getLineNumber(start) + ","
                        + sourceColumn(content, start) + "],\"last\":["
                        + input.getLineMap().getLineNumber(end - 1) + ","
                        + sourceColumn(content, end - 1) + "]}");
                }

                @Override public Void visitMethodInvocation(MethodInvocationTree call, Void unused) {
                    if (constructors) return super.visitMethodInvocation(call, unused);
                    Tree select = call.getMethodSelect();
                    long caret = positions.getStartPosition(unit, select);
                    List<TreePath> operands = new ArrayList<>();
                    for (var argument : call.getArguments()) operands.add(new TreePath(getCurrentPath(), argument));
                    if (select instanceof MemberSelectTree member) {
                        caret = positions.getEndPosition(unit, member) - member.getIdentifier().length();
                        operands.add(new TreePath(new TreePath(getCurrentPath(), select), member.getExpression()));
                    }
                    record(call, caret, operands);
                    return super.visitMethodInvocation(call, unused);
                }

                @Override public Void visitMemberReference(MemberReferenceTree call, Void unused) {
                    if (!constructors && call.getMode() == MemberReferenceTree.ReferenceMode.INVOKE)
                        record(call, positions.getEndPosition(unit, call) - call.getName().length(),
                            List.of(new TreePath(getCurrentPath(), call.getQualifierExpression())));
                    return super.visitMemberReference(call, unused);
                }

                @Override public Void visitNewClass(NewClassTree call, Void unused) {
                    if (constructors && call.getClassBody() == null) {
                        Tree type = call.getIdentifier();
                        while (type instanceof ParameterizedTypeTree parameterized) type = parameterized.getType();
                        long caret = type instanceof MemberSelectTree member
                            ? positions.getEndPosition(unit, type) - member.getIdentifier().length()
                            : positions.getStartPosition(unit, type);
                        List<TreePath> operands = new ArrayList<>();
                        for (var argument : call.getArguments()) operands.add(new TreePath(getCurrentPath(), argument));
                        operands.add(new TreePath(getCurrentPath(), call.getIdentifier()));
                        record(call, caret, operands);
                    }
                    return super.visitNewClass(call, unused);
                }
            }.scan(unit, null);
            return "[" + String.join(",", matches) + "]";
        }
    }

    /** Positional proof from the platform classpath, without loading project dependencies. */
    static String jdkInvocation(Path file, long line, long column) throws Exception {
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        if (compiler == null) return "null";
        DiagnosticCollector<JavaFileObject> diagnostics = new DiagnosticCollector<>();
        try (StandardJavaFileManager manager = compiler.getStandardFileManager(diagnostics, null, null)) {
            manager.setLocationFromPaths(StandardLocation.CLASS_PATH, List.of());
            manager.setLocationFromPaths(StandardLocation.SOURCE_PATH, List.of());
            JavacTask task = (JavacTask) compiler.getTask(null, manager, diagnostics,
                List.of("-proc:none", "--enable-preview", "--source", Integer.toString(Runtime.version().feature())),
                null, manager.getJavaFileObjects(file));
            CompilationUnitTree unit = task.parse().iterator().next();
            task.analyze();
            Trees trees = Trees.instance(task);
            SourcePositions positions = trees.getSourcePositions();
            List<String> matches = new ArrayList<>();
            new TreePathScanner<Void, Void>() {
                @Override public Void visitMethodInvocation(MethodInvocationTree call, Void unused) {
                    Tree select = call.getMethodSelect();
                    long caret = select instanceof MemberSelectTree member
                        ? positions.getEndPosition(unit, member) - member.getIdentifier().length()
                        : positions.getStartPosition(unit, select);
                    if (caret >= 0 && unit.getLineMap().getLineNumber(caret) == line
                        && unit.getLineMap().getColumnNumber(caret) == column) {
                        var target = trees.getElement(getCurrentPath());
                        if (target != null && target.getKind() == javax.lang.model.element.ElementKind.METHOD
                            && target.getEnclosingElement() instanceof javax.lang.model.element.TypeElement owner) {
                            var module = task.getElements().getModuleOf(owner);
                            long start = positions.getStartPosition(unit, call);
                            long end = positions.getEndPosition(unit, call);
                            boolean error = diagnostics.getDiagnostics().stream().anyMatch(d ->
                                d.getKind() == Diagnostic.Kind.ERROR && d.getSource() != null
                                && d.getSource().toUri().equals(unit.getSourceFile().toUri())
                                && d.getPosition() >= start && d.getPosition() < end);
                            if (start >= 0 && end > start && !error && module != null && !module.isUnnamed()
                                && module.getQualifiedName().toString().startsWith("java.")) {
                                matches.add("{\"owner\":" + quote(owner.getQualifiedName().toString())
                                    + ",\"method\":" + quote(target.getSimpleName().toString())
                                    + ",\"module\":" + quote(module.getQualifiedName().toString()) + "}");
                            }
                        }
                    }
                    return super.visitMethodInvocation(call, unused);
                }
            }.scan(unit, null);
            return matches.size() == 1 ? matches.get(0) : "null";
        }
    }
}
