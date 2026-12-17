//! Java receiver types must disambiguate same-name methods across classes.
//! Expected targets come from these authored sources, never native DB rows.
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use serde_json::Value;

#[test]
fn lexical_type_qualifiers_survive_inherited_field_lookup() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    for (file, source) in [
        (
            "Leaf.java",
            "class Leaf {\n static int marker() { return 1; }\n}\n",
        ),
        (
            "Value.java",
            "class Value {\n int marker() { return 2; }\n}\n",
        ),
        ("Base.java", "class Base {\n Value Leaf;\n}\n"),
        (
            "Probe.java",
            r#"class Other {}
class Plain {
 int plain() { return Leaf.marker(); }
}
class Unshadowed extends Other {
 int before() {
  Leaf.marker();
  class Leaf { static int marker() { return 3; } }
  return Leaf.marker();
 }
 int outside() { return Leaf.marker(); }
}
class Shadowed extends Base {
 int field() { return Leaf.marker(); }
}
"#,
        ),
    ] {
        fs::write(project.path().join(file), source).unwrap();
    }
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    for (seed, expected) in [
        (
            "Plain.plain",
            vec![("Leaf.java", 1, "Leaf"), ("Leaf.java", 2, "marker")],
        ),
        (
            "Unshadowed.before",
            vec![
                ("Leaf.java", 1, "Leaf"),
                ("Leaf.java", 2, "marker"),
                ("Probe.java", 8, "Leaf"),
                ("Probe.java", 8, "marker"),
            ],
        ),
        (
            "Unshadowed.outside",
            vec![("Leaf.java", 1, "Leaf"), ("Leaf.java", 2, "marker")],
        ),
        (
            "Shadowed.field",
            vec![("Base.java", 2, "Leaf"), ("Value.java", 2, "marker")],
        ),
    ] {
        let output = run(
            project.path(),
            cache.path(),
            &[
                "--format",
                "json",
                "graph",
                "dependencies",
                seed,
                "--include-ambiguous",
                "--limit",
                "100",
            ],
        );
        let doc: Value = serde_json::from_slice(&output.stdout).unwrap();
        let mut observed: Vec<_> = doc["items"]
            .as_array()
            .unwrap()
            .iter()
            .map(|edge| {
                let symbol = &edge["other"];
                (
                    symbol["path"].as_str().unwrap(),
                    symbol["line"].as_u64().unwrap(),
                    symbol["name"].as_str().unwrap(),
                )
            })
            .collect();
        observed.sort();
        assert_eq!(observed, expected, "{seed}");
        assert_eq!(doc["pagination"]["total"], expected.len());
    }
}

#[test]
fn invocation_formals_are_bound_before_same_name_body_local_types() {
    for middle in [
        "void step(String unused) {} void step(Target input) { class Target {} new Marker().leaf(); }",
        "void step(Target input) { class Target {} new Marker().leaf(); } void step(String unused) {}",
        "void step(Target[] input) { class Target {} new Marker().leaf(); }",
        "void step(java.util.List<Target> input) { class Target {} new Marker().leaf(); }",
    ] {
        let argument = if middle.contains("Target[]") {
            "new Target[1]"
        } else if middle.contains("List<Target>") {
            "new java.util.ArrayList<Target>()"
        } else {
            "new Target()"
        };
        let source = format!(
            "class Target {{}} class Marker {{ void leaf() {{}} }}\nclass Caller {{ {middle} }}\nclass Top {{ void good() {{ new Caller().step({argument}); }} }}\n"
        );
        check_direct_callers(&source, "step", &[("good", 3)]);
        let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
        let project = tempfile::tempdir_in(&artifacts).unwrap();
        let cache = tempfile::tempdir_in(&artifacts).unwrap();
        fs::create_dir(project.path().join(".git")).unwrap();
        fs::write(project.path().join("Probe.java"), &source).unwrap();
        run(project.path(), cache.path(), &["rebuild", "--force"]);
        run(project.path(), cache.path(), &["graph", "build"]);
        let output = run(
            project.path(),
            cache.path(),
            &["--format", "json", "call-tree", "leaf", "--depth", "2"],
        );
        let tree: Value = serde_json::from_slice(&output.stdout).unwrap();
        let branches: Vec<_> = tree["items"]
            .as_array()
            .unwrap()
            .iter()
            .map(|item| {
                (
                    item["depth"].as_u64().unwrap(),
                    item["name"].as_str().unwrap(),
                    item["line"].as_u64().unwrap(),
                )
            })
            .collect();
        assert_eq!(branches, [(1, "step", 2), (2, "good", 3)], "{middle}");
    }
}

#[test]
fn record_constructor_overload_keeps_declared_variable_argument_types() {
    let source = r#"import java.math.BigDecimal;
record Code(String value) {}
record Amount(BigDecimal value) {}
enum Mode { FIRST }
record Item(Code code, Amount amount, Mode mode) {
 Item(Code code, BigDecimal amount, Mode mode) { this(code, new Amount(amount), mode); }
}
class Probe {
 void parameter(Mode mode) { new Item(new Code("x"), new BigDecimal("1"), mode); }
 void local() { Mode mode = Mode.FIRST; new Item(new Code("x"), new BigDecimal("1"), mode); }
 Mode mode;
 void field() { new Item(new Code("x"), new BigDecimal("1"), this.mode); }
 Amount amount;
 void canonical(Code code, Mode mode) { new Item(code, amount, mode); }
 void top(Mode mode) { parameter(mode); local(); field(); }
}
"#;
    check_direct_callers(
        source,
        "Item",
        &[("parameter", 9), ("local", 10), ("field", 12)],
    );

    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(project.path().join("Probe.java"), source).unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &["--format", "json", "call-tree", "Item", "--depth", "2"],
    );
    let tree: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(tree["count"], 6);
    let branches: Vec<_> = tree["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|item| {
            (
                item["depth"].as_u64().unwrap(),
                item["name"].as_str().unwrap(),
                item["line"].as_u64().unwrap(),
                item["status"].as_str().unwrap(),
            )
        })
        .collect();
    assert_eq!(
        branches,
        vec![
            (1, "parameter", 9, "shown"),
            (2, "top", 15, "shown"),
            (1, "local", 10, "shown"),
            (2, "top", 15, "shown"),
            (1, "field", 12, "shown"),
            (2, "top", 15, "shown"),
        ]
    );
}

#[test]
fn collector_callbacks_use_stream_entries_before_key_value_projection() {
    check_direct_callers(
        r#"import java.util.*;
import java.util.stream.*;
record Item(int leaf) {}
class Probe {
 void collect(Map<String,Item> items) {
  items.entrySet().stream().collect(Collectors.toMap(entry -> entry.getKey(), entry -> entry.getValue().leaf()));
 }
}
"#,
        "leaf",
        &[("collect", 5)],
    );
}

#[test]
fn stream_extrema_keep_both_comparator_inputs_and_optional_result() {
    check_direct_callers(
        r#"import java.util.*;
import java.util.stream.*;
record Item(int leaf) {}
class Probe {
 void compare(Stream<Item> items) { items.max((left, right) -> left.leaf() - right.leaf()); }
 void result(Stream<Item> items) { items.max(Comparator.comparingInt(Item::leaf)).map(item -> item.leaf()); }
}
"#,
        "leaf",
        &[("compare", 5), ("result", 6)],
    );
}

#[test]
fn callback_parameters_bind_qualified_helpers_and_constructors() {
    check_direct_callers(
        r#"import java.util.function.*;
record Item(int leaf) {}
class Helper {
 Helper(Consumer<Item> callback) {}
 void visit(UnaryOperator<Item> callback) {}
}
class Probe {
 void qualified(Helper helper) { helper.visit(item -> { item.leaf(); return item; }); }
 void constructed() { new Helper(item -> item.leaf()); }
 void external(java.util.concurrent.atomic.AtomicReference<Item> helper) { helper.getAndUpdate(item -> { item.leaf(); return item; }); }
}
"#,
        "leaf",
        &[("qualified", 8), ("constructed", 9), ("external", 10)],
    );
}

#[test]
fn constructor_callback_types_the_input_from_a_project_interface() {
    check_direct_callers(
        r#"record Item(int leaf) {}
interface Callback {
 void accept(Item item);
 default int size() { return 1; }
 static void reset() {}
}
class Helper {
 Helper(String name, Callback callback, int index) {}
}
class Probe {
 void use() { new Helper("value", it -> it.leaf(), 0); }
}
"#,
        "leaf",
        &[("use", 11)],
    );
}

#[test]
fn source_filter_types_a_callback_through_its_own_signature() {
    check_direct_callers(
        r#"record Item(int leaf) {}
interface Condition<T> extends java.util.function.Predicate<T> {
 boolean accepts(T value);
 default boolean test(T value) { return accepts(value); }
}
class ProjectFilter<T> {
 ProjectFilter<T> filter(Condition<T> predicate) { return this; }
 ProjectFilter<T> filter(java.util.function.Predicate<T> predicate) { return this; }
}
class Probe {
 void use(ProjectFilter<Item> filter) {
  filter.filter(item -> item.leaf() > 0);
 }
}
"#,
        "leaf",
        &[("use", 11)],
    );
}

#[test]
fn source_container_map_binds_the_input_of_an_abstract_generic_method() {
    check_direct_callers(
        r#"import java.util.function.Function;
abstract class Choice<T> {
 abstract <R> Choice<R> map(Function<? super T, R> mapper);
 abstract T orElse(T fallback);
}
record Entry(int leaf) {}
class Probe {
 Choice<Entry> entries() { return null; }
 int use() { return entries().map(item -> item.leaf()).orElse(0); }
}
"#,
        "leaf",
        &[("use", 9)],
    );
}

#[test]
fn returned_lambdas_bind_parameters_from_the_declared_functional_interface() {
    check_direct_callers(
        r#"interface Query {
 int evaluate(Item input);
}
record Item(int leaf) {}
class Probe {
 Query build() {
  return /* callback */ (input -> input.leaf());
 }
}
"#,
        "leaf",
        &[("build", 6)],
    );
}

#[test]
fn unqualified_constants_resolve_inside_default_interface_methods() {
    check_direct_callers(
        r#"class Queries {
 static class Query {
  int leaf(int value) { return value; }
 }
}
interface Probe {
 Queries.Query LOOKUP = new Queries.Query();
 default int use(int value) { return LOOKUP.leaf(value); }
}
"#,
        "leaf",
        &[("use", 8)],
    );
}

#[test]
fn interface_constants_keep_the_receiver_type_for_inherited_default_methods() {
    check_direct_callers(
        r#"interface Loader<T> {
 default T get(Object left, Object right) { return null; }
}
class Query<T> implements Loader<T> {}
interface Queries {
 Query<String> KEY = new Query<>();
}
class Probe {
 String use(Object left, Object right) { return Queries.KEY.get(left, right); }
}
"#,
        "get",
        &[("use", 9)],
    );
}

#[test]
fn source_callback_inherits_the_input_of_a_jdk_function() {
    check_direct_callers(
        r#"interface Function<Out, In> extends java.util.function.Function<In, Out> {
 default boolean ready() { return true; }
}
class Choice<T> {
 <R> Choice<R> map(Function<R, ? super T> mapper) { return null; }
}
record Entry(int leaf) {}
class Probe {
 void use(Choice<Entry> choices) { choices.map(item -> item.leaf()); }
}
"#,
        "leaf",
        &[("use", 9)],
    );
}

#[test]
fn source_callback_infers_the_second_input_of_a_biconsumer_bridge() {
    check_direct_callers(
        r#"import java.util.function.BiConsumer;
import java.util.function.Consumer;
record Item(int leaf) {}
interface Callback<A, B> extends BiConsumer<A, B> {
 void handle(A meta, B item);
 default void accept(A meta, B item) { handle(meta, item); }
}
class Helper {
 boolean use(Consumer<Item> one, Callback<String, Item> two) { return false; }
}
class Probe {
 void entry(Helper helper) {
  helper.use(value -> {}, (meta, item) -> item.leaf());
 }
}
"#,
        "leaf",
        &[("entry", 12)],
    );
}

#[test]
fn two_input_foreach_uses_the_declared_callback_or_the_map_slots() {
    check_direct_callers(
        r#"import java.util.Map;
import java.util.function.BiConsumer;
record Builder(int finish) {}
interface Callback<K, V> extends BiConsumer<K, V> {
 void apply(K key, V value);
 default void accept(K key, V value) { apply(key, value); }
}
class Entries<K, V> {
 void forEach(Callback<K, V> consumer) {}
}
class Store<K, V> {
 Entries<K, V> entries() { return null; }
}
class Probe {
 void custom(Store<String, Builder> values) {
  values.entries().forEach((key, builder) -> builder.finish());
 }
 void standard(Map<String, Builder> values) {
  values.forEach((key, builder) -> builder.finish());
 }
}
"#,
        "finish",
        &[("custom", 15), ("standard", 18)],
    );
}

#[test]
fn one_input_foreach_uses_the_inherited_tuple_element() {
    check_direct_callers(
        r#"import java.util.Collection;
import java.util.List;
record Row(int cells) {}
record Pair<A, B>(A get1, B get2) {}
interface Callback<A, B> extends java.util.function.BiConsumer<A, B> {
 void apply(A first, B second);
 default void accept(A first, B second) { apply(first, second); }
}
interface RowCollection<E> extends Collection<E>, Iterable<E> {}
interface Rows<T> extends RowCollection<T>, List<T> {
 Pairs<T, Integer> zipWithIndex();
}
abstract class AbstractRows<E> implements Rows<E> {}
abstract class DefaultRows<E> extends AbstractRows<E> implements java.io.Serializable {}
abstract class Pairs<A, B> extends DefaultRows<Pair<A, B>> {
 void forEach(Callback<A, B> callback) {}
}
class Probe {
 void write(Rows<Row> rows) {
  rows.zipWithIndex().forEach(pair -> pair.get1().cells());
 }
}
"#,
        "cells",
        &[("write", 19)],
    );
}

#[test]
fn compact_record_constructor_resolves_calls_on_a_static_generic_field() {
    check_direct_callers(
        r#"class Cache<T> { boolean contains(String digest, T value) { return false; } }
record Proof(String digest) {}
class Container {
 private static final Cache<Proof> VERIFIED = new Cache<>();
 record Entry(String digest) {
  Entry {
   var proof = new Proof(digest);
   if (VERIFIED.contains(digest, proof)) throw new IllegalArgumentException();
  }
 }
}
"#,
        "contains",
        &[("Entry", 6)],
    );
}

#[test]
fn nested_lambda_preserves_elements_from_a_fixed_arity_factory_overload() {
    check_direct_callers(
        r#"import java.util.function.Function;
import java.util.concurrent.ExecutorService;
class Grant { boolean consume() { return true; } }
interface Values<T> { <R> Values<R> map(Function<? super T, R> mapper); }
class Factory {
 static <T> Values<T> list(T first, T second) { return null; }
 static <T> Values<T> list(T... values) { return null; }
}
class Probe {
 void race(ExecutorService pool, Grant first, Grant second) {
  Factory.list(first, second).map(instance -> pool.submit(() -> instance.consume()));
 }
}
"#,
        "consume",
        &[("race", 10)],
    );
}

#[test]
fn conditional_calls_with_different_vararg_counts_keep_their_shared_target() {
    check_direct_callers(
        r#"import java.util.List;
class Value {
 static Value cons(List<String> labels) { return null; }
 static Value cons(String... labels) { return null; }
}
class Probe {
 Value render(boolean enabled) { return enabled ? Value.cons("active") : Value.cons(); }
}
"#,
        "cons",
        &[("render", 7)],
    );
}

#[test]
fn block_lambda_returns_preserve_the_shared_fluent_result_type() {
    check_direct_callers(
        r#"import java.util.function.Function;
import java.util.function.Predicate;
record Block(boolean completed) {}
interface Items<T> {
 <R> Items<R> map(Function<? super T, R> mapper);
 Items<T> filter(Predicate<? super T> predicate);
}
class Probe {
 void normalize(Items<Block> blocks, boolean keep) {
  blocks.map(block -> {
   if (keep) return block;
   return new Block(false);
  }).filter(block -> block.completed());
 }
}
"#,
        "completed",
        &[("normalize", 9)],
    );
}

#[test]
fn returned_generic_factory_targets_its_lambda_argument() {
    check_direct_callers(
        r#"import java.util.function.UnaryOperator;
class Stage { Stage complete() { return this; } }
class Option<T> { static <U> Option<U> of(U value) { return null; } }
class Probe {
 Option<UnaryOperator<Stage>> fallback() {
  return Option.of(stage -> stage.complete());
 }
}
"#,
        "complete",
        &[("fallback", 5)],
    );
}

#[test]
fn conditional_lambda_uses_the_declared_functional_interface() {
    check_direct_callers(
        r#"record Sensors(String commonLabels) {}
interface Acceptor { void accept(Sensors sensors); }
class Probe {
 void update(boolean primary, Acceptor existing) {
  Acceptor accept = primary ? sensors -> {
   sensors.commonLabels();
  } : existing;
 }
}
"#,
        "commonLabels",
        &[("update", 4)],
    );
}

#[test]
fn nested_map_callback_uses_assignment_and_argument_target_types() {
    check_direct_callers(
        r#"import java.util.function.Function;
class Ad { Ad cloneBuilder() { return this; } }
interface Values<K, V> {
 <W> Values<K, W> mapValues(Function<? super V, ? extends W> callback);
}
class Probe {
 void update(Values<Integer, Integer> ids) {
  Values<Integer, Function<Ad, Ad>> updates = ids.mapValues(id -> ad -> ad.cloneBuilder());
 }
 void save(Values<Integer, Function<Ad, Ad>> updates) {}
 void updateAndSave(Values<Integer, Integer> ids) {
  save(ids.mapValues(id -> ad -> ad.cloneBuilder()));
 }
}
"#,
        "cloneBuilder",
        &[("update", 7), ("updateAndSave", 11)],
    );
}

#[test]
fn nested_href_result_survives_generic_method_reference_factory() {
    check_direct_callers(
        r#"import java.io.Serializable;
class Html {
 static class Href { Href classes(String... values) { return this; } }
}
interface Params {
 record Empty() implements Params { static Empty empty() { return new Empty(); } }
}
class Pain {
 record Request<P extends Params>(P params) {}
 record Method<T, P extends Params>(Class<T> owner) {}
 interface Callback<T, P extends Params, R> extends Serializable { R apply(T target, Request<P> params); }
 interface Getter<T, P extends Params> extends Callback<T, P, String> { String apply(T target, Request<P> params); }
 record Page<T, P extends Params>(Class<T> owner) {
  Html.Href makeHref(Html text, P params) { return null; }
  Html.Href makeHref(P params) { return null; }
 }
 <T, P extends Params> Page<T, P> getPage(Method<T, P> method) { return null; }
 <T, P extends Params> Page<T, P> getPage(Getter<T, P> getter) { return null; }
}
class Probe extends Pain {
 String index(Request<Params.Empty> request) { return ""; }
 void navigation() {
  getPage(Probe::index).makeHref(new Html(), Params.Empty.empty()).classes("nav");
 }
}
"#,
        "classes",
        &[("navigation", 22)],
    );
}

#[test]
fn inherited_default_method_result_uses_the_declaring_interface_slot() {
    check_direct_callers(
        r#"record Item(int leaf) {}
interface Parent<T> {
 default T value() { return null; }
}
interface Child<Noise, Value> extends Parent<Value> {}
class Probe {
 int entry(Child<String, Item> child) { return child.value().leaf(); }
}
"#,
        "leaf",
        &[("entry", 7)],
    );
}

#[test]
fn chained_call_uses_the_return_type_of_the_compatible_overload() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Helper {
 Item value(String key) { return new Item(1); }
 Integer value(Integer key) { return key; }
}
class Probe {
 int entry(Helper helper) { return helper.value("key").leaf(); }
}
"#,
        "leaf",
        &[("entry", 7)],
    );
}

#[test]
fn nested_enum_values_select_the_generic_array_overload() {
    check_direct_callers(
        r#"import java.util.List;
class Factory {
 static <T> List<T> list(T[] values) { return List.of(values); }
 static java.util.Map<String, String> list(java.util.Properties properties) { return null; }
}
class Flight {
 enum Runnable {
  SAMPLE;
  Flight asFlight() { return new Flight(); }
 }
}
class Probe {
 void entry() {
  Factory.list(Flight.Runnable.values()).forEach(type -> type.asFlight());
 }
}
"#,
        "asFlight",
        &[("entry", 13)],
    );
}

#[test]
fn iterator_wildcard_projects_its_upper_bound_to_a_chained_call() {
    check_direct_callers(
        r#"interface Cursor<T> extends java.util.Iterator<T> {}
class Probe {
 interface Row { String json(); }
 interface Result { Cursor<? extends Row> rows(); }
 String entry(Result result) { return result.rows().next().json(); }
}
"#,
        "json",
        &[("entry", 5)],
    );
}

#[test]
fn iterator_wildcard_from_unqualified_method_preserves_element_type() {
    check_direct_callers(
        r#"interface Cursor<T> extends java.util.Iterator<T> {
 default Cursor<List<T>> batches() {
  return new Cursor<List<T>>() {
   public List<T> next() { return null; }
   public boolean hasNext() { return false; }
  };
 }
}
class List<T> {}
interface Probe {
 interface Row { String json(); }
 interface Stats extends Probe {
  Cursor<? extends Row> rows();
  default String entry() { return rows().next().json(); }
 }
}
"#,
        "json",
        &[("entry", 14)],
    );
}

#[test]
fn nested_map_foreach_projects_the_inherited_value_type() {
    check_direct_callers(
        r#"interface Mapping<K, V> extends java.util.Map<K, V> {}
record Stats(int count) { int leaf() { return count; } }
class Probe {
 Mapping<Long, Mapping<Long, Stats>> stats;
 void entry() {
  stats.forEach((outer, nested) -> nested.forEach((inner, value) -> value.leaf()));
 }
}
"#,
        "leaf",
        &[("entry", 5)],
    );
}

#[test]
fn identity_flatmap_preserves_the_element_across_equivalent_collection_parents() {
    check_direct_callers(
        r#"import java.util.Collection;
import java.util.List;
import java.util.function.Function;
interface Values<T> extends Collection<T> {
 <R> Items<R> flatMap(Function<? super T, ? extends Collection<R>> mapper);
 <R> Items<R> map(Function<? super T, R> mapper);
}
interface Items<T> extends Values<T>, List<T> {}
record Item(int value) { int leaf() { return value; } }
class Probe {
 Items<Integer> entry(Values<Items<Item>> groups) {
  return groups.flatMap(group -> group).map(item -> item.leaf());
 }
}
"#,
        "leaf",
        &[("entry", 11)],
    );
}

#[test]
fn filtered_wildcard_collection_retains_its_callback_receiver_bound() {
    check_direct_callers(
        r#"import java.util.function.Function;
import java.util.function.Predicate;
interface Values<T> {
 Values<T> filter(Predicate<? super T> keep);
 <R> Values<R> map(Function<? super T, R> convert);
}
interface Row { int leaf(); }
class Probe {
 Values<Integer> entry(Values<? extends Row> rows) {
  return rows.filter(row -> true).map(row -> row.leaf());
 }
}
"#,
        "leaf",
        &[("entry", 9)],
    );
}

#[test]
fn incompatible_local_overload_keeps_the_inherited_initializer() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Parent {
 Item create(String key) { return new Item(1); }
}
class Probe extends Parent {
 Integer create(Integer key) { return key; }
 int entry() { var item = create("key"); return item.leaf(); }
 int qualified(Probe other) { return other.create("key").leaf(); }
}
"#,
        "leaf",
        &[("entry", 7), ("qualified", 8)],
    );
}

#[test]
fn inherited_initializer_takes_precedence_over_a_static_import() {
    check_direct_callers(
        r#"package example;
import static example.Library.create;
record Item(int leaf) {}
class Library {
 static Integer create(String key) { return 0; }
}
class Parent {
 Item create(String key) { return new Item(1); }
}
class Probe extends Parent {
 Integer create(Integer key) { return key; }
 int entry() { return create("key").leaf(); }
}
"#,
        "leaf",
        &[("entry", 12)],
    );
}

#[test]
fn callback_parameters_use_predicate_inputs() {
    check_direct_callers(
        r#"import java.util.function.*;
record Item(int leaf) {}
class Helper<T> {
 boolean exists(Predicate<? super T> test) { return false; }
 boolean pair(BiPredicate<String, T> test) { return false; }
}
class Derived<Noise, Value> extends Helper<Value> {}
class Probe {
 boolean unary(Helper<Item> helper) { return helper.exists(item -> item.leaf() > 0); }
 boolean binary(Helper<Item> helper) { return helper.pair((name, item) -> item.leaf() > 0); }
 boolean inherited(Derived<String, Item> helper) { return helper.exists(item -> item.leaf() > 0); }
}
"#,
        "leaf",
        &[("unary", 9), ("binary", 10), ("inherited", 11)],
    );
}

#[test]
fn callback_projection_keeps_a_private_type_from_its_declaration_scope() {
    check_direct_callers(
        r#"package example;
import java.util.function.Predicate;
class Filter<T> {
 Filter<T> next() { return this; }
 boolean exists(Predicate<T> test) { return false; }
}
class Probe {
 private record Item(int leaf) {}
 Filter<Item> filter() { return new Filter<>(); }
 boolean use() { return filter().next().exists(item -> item.leaf() > 0); }
}
"#,
        "leaf",
        &[("use", 10)],
    );
}

#[test]
fn class_typed_arguments_preserve_generic_results_for_chained_calls() {
    check_direct_callers(
        r#"class Item {}
interface Mapper<S, D, R> extends java.io.Serializable { R apply(S source, D destination, int index); }
class Batch<K, V> {
 <R> Batch<K, R> map(Class<R> kind, Mapper<V, R, Void> callback) { return null; }
 Batch<K, V> append(Batch<?, V> extra) { return this; }
}
class Probe {
 Class<Item> kind = Item.class;
 Batch<String, Item> convert(Batch<String, String> input, Batch<String, String> extra) {
  return input.map(kind, (value, destination, index) -> null)
      .append(extra.map(kind, (value, destination, index) -> null));
 }
 <Result> Batch<String, Result> genericWitness(
     Batch<String, String> input, Batch<String, String> extra, Class<Result> resultType) {
  return input.map(resultType, (value, destination, index) -> null)
      .append(extra.map(resultType, (value, destination, index) -> null));
 }
}
"#,
        "append",
        &[("convert", 9), ("genericWitness", 13)],
    );
}

#[test]
fn generic_factory_results_keep_types_inferred_from_non_lambda_arguments() {
    check_direct_callers(
        r#"import java.util.function.Predicate;
record Item(int leaf) {}
record Box<T>(T item) {}
class Probe {
 static <T> Box<T> build(T item, Predicate<T> filter) { return new Box<>(item); }
 int use(Item item) { return build(item, value -> true).item().leaf(); }
}
"#,
        "leaf",
        &[("use", 6)],
    );
}

#[test]
fn generic_mapper_results_infer_identity_and_constructor_lambdas() {
    check_direct_callers(
        r#"import java.util.function.Function;
interface Model<T extends Model<T>> {}
record Item(int leaf) implements Model<Item> {}
record Pair<T, U>(T input, U output) {}
interface Mapper<T extends Model<T>> {
 default <U extends Model<U>> Pair<T, U> project(Function<T, U> function) { return null; }
}
class Table<T extends Model<T>> implements Mapper<T> {}
class Probe {
 static class Source extends Table<Item> {}
 int identity() { return new Source().project(item -> item).output().leaf(); }
 int constructed() { return new Source().project(item -> new Item(1)).output().leaf(); }
 static <T> Pair<T, T> choose(Pair<T, T> first, Pair<T, T> second) { return first; }
 int nested() {
  return choose(new Source().project(item -> item),
    new Source().project(item -> new Item(1))).output().leaf();
 }
}
"#,
        "leaf",
        &[("identity", 11), ("constructed", 12), ("nested", 14)],
    );
}

#[test]
fn generic_factory_infers_from_the_projected_type_of_a_field() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Storage<T> { T value; }
record Box<T>(T item) {}
class Factory {
 static <T> Box<T> wrap(T value) { return new Box<>(value); }
}
class Probe {
 int use(Storage<Item> storage) { return Factory.wrap(storage.value).item().leaf(); }
}
"#,
        "leaf",
        &[("use", 8)],
    );
}

#[test]
fn a_lombok_with_method_preserves_its_record_receiver_type() {
    check_direct_callers(
        r#"import lombok.With;
record Model<T>(@With T item) {}
record Item(int leaf) {}
class Probe {
 int use(Model<Item> source) { return source.withItem(new Item(1)).item().leaf(); }
}
"#,
        "leaf",
        &[("use", 5)],
    );
}

#[test]
fn a_forwarded_function_supplies_the_input_of_a_nested_lambda() {
    check_direct_callers(
        r#"import java.util.function.Function;
record Item(int leaf) {}
interface Mapper<T, R> extends Function<T, R> { R apply(T value); }
class Option<T> {
 <R> Option<R> flatMapO(Mapper<? super T, Option<R>> mapper) { return null; }
}
class Probe {
 Option<Integer> use(Option<Item> source) {
  return source.flatMapO(item -> { int value = item.leaf(); return null; });
 }
}
"#,
        "leaf",
        &[("use", 8)],
    );
}

#[test]
fn anonymous_apply_does_not_shadow_a_function_interfaces_inherited_method() {
    check_direct_callers(
        r#"interface Mapper<T, R> extends java.util.function.Function<T, R> {
 default Mapper<T, R> copy() {
  return new Mapper<T, R>() {
   public R apply(T value) { return Mapper.this.apply(value); }
  };
 }
}
record Item(String description) {}
record Selection<T>(T value) {}
interface Choices<E> {
 default <T> Selection<T> select(Mapper<? super E, T> fn) { return null; }
}
class Factory {
 static <T> Product<T> make(Selection<T> value) { return null; }
 static class Product<T> {
  int finish() { return 1; }
 }
}
class Probe {
 int reference(Choices<Item> choices) {
  return Factory.make(choices.select(Item::description)).finish();
 }
 int lambda(Choices<Item> choices) {
  return Factory.make(choices.select(item -> item.description())).finish();
 }
}
"#,
        "finish",
        &[("reference", 20), ("lambda", 23)],
    );
}

#[test]
fn inherited_object_method_reference_infers_a_generic_result() {
    check_direct_callers(
        r#"import java.util.function.Function;
class Item {}
record Selection<T>(T value) {}
interface Choices<E> {
 default <T> Selection<T> select(Function<? super E, T> callback) { return null; }
}
class Factory {
 static <T> Product<T> make(Selection<T> value) { return null; }
 static class Product<T> {
  int finish() { return 1; }
 }
}
class Probe {
 int use(Choices<Item> choices) {
  return Factory.make(choices.select(Item::toString)).finish();
 }
 int platform(Choices<Item> choices) {
  return Factory.make(choices.select(Object::toString)).finish();
 }
 int qualified(Choices<Item> choices) {
  return Factory.make(choices.select(java.lang.Object::toString)).finish();
 }
}
"#,
        "finish",
        &[("use", 14), ("platform", 17), ("qualified", 20)],
    );
}

#[test]
fn an_unindexed_jdk_collection_does_not_introduce_a_project_superinterface() {
    check_direct_callers(
        r#"interface Path {}
class Tables<T> implements Iterable<T> {
 public java.util.Iterator<T> iterator() { return null; }
}
record Selected(int leaf) {}
record Ignored(int other) {}
class Probe {
 Ignored apply(Path path) { return new Ignored(0); }
 <T> Selected apply(Tables<T> tables) { return new Selected(1); }
 int use(Tables<String> tables) { return apply(tables).leaf(); }
}
"#,
        "leaf",
        &[("use", 10)],
    );
}

#[test]
fn a_parameterized_argument_excludes_an_unrelated_nominal_overload() {
    check_direct_callers(
        r#"class Table {}
class Container implements java.util.RandomAccess {}
class Tables<T> extends Container {}
record Selected(int leaf) {}
record Ignored(int other) {}
class Probe {
 Ignored apply(Table table) { return new Ignored(0); }
 <T> Selected apply(Tables<T> tables) { return new Selected(1); }
 int use(Tables<String> tables) { return apply(tables).leaf(); }
}
"#,
        "leaf",
        &[("use", 9)],
    );
}

#[test]
fn generic_factory_accepts_a_reference_to_the_indexed_jdk_object() {
    check_direct_callers_in_files(
        r#"import java.util.function.Function;
record Box<T>(int leaf) {}
class Input {}
class Probe {
 static <T, R> Box<R> map(T value, Function<T,R> fn) { return new Box<>(1); }
 int use() { return map(new Input(), Object::toString).leaf(); }
}
"#,
        "leaf",
        &[("use", 6)],
        &[(
            "jdk/java/lang/Object.java",
            "package java.lang; public class Object { public String toString() { return null; } }",
        )],
    );
}

#[test]
fn generic_factory_infers_the_return_type_of_a_call_inside_a_lambda() {
    check_direct_callers(
        r#"import java.util.function.Function;
record Item(int leaf) {}
record Box<T>(T item) {}
interface Mapper<T, R> extends Function<T, R> { R apply(T value); }
class Probe {
 static Item make(String input) { return new Item(1); }
 static <T, R> Box<R> map(T value, Mapper<? super T, R> fn) { return new Box<>(fn.apply(value)); }
 int use() { return map("input", value -> make(value)).item().leaf(); }
}
"#,
        "leaf",
        &[("use", 8)],
    );
}

#[test]
fn a_source_default_method_leaves_one_abstract_callback() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Input {}
class Headers {}
interface Response<T> { T read(Input input); }
interface Handler extends Response<Void> {
 default Void read(Input input) { return null; }
 void accept(Item item, Headers headers);
}
class Probe {
 void invoke(Handler handler) {}
 void use() { invoke((item, headers) -> { int value = item.leaf(); }); }
}
"#,
        "leaf",
        &[("use", 11)],
    );
}

#[test]
fn bare_inherited_callback_projects_the_implicit_receivers_type() {
    check_direct_callers(
        r#"import java.util.function.Function;
record Item(int leaf) {}
class Fields { Item item; }
interface Mapper<T> {
 default <R> void select(Function<T, R> mapper) {}
}
class Probe implements Mapper<Fields> {
 void use() { select(fields -> fields.item.leaf()); }
}
"#,
        "leaf",
        &[("use", 8)],
    );
}

#[test]
fn generic_factory_infers_a_key_from_a_method_reference() {
    check_direct_callers(
        r#"import java.util.function.Function;
record Item(String key, int leaf) {}
interface Mapper<T, R> extends Function<T, R> { R apply(T value); }
class Result<K, V> {
 V get(K key) { return null; }
}
interface Source<T> {
 default <K> Result<K, T> index(Mapper<? super T, ? extends K> key) { return null; }
}
class Collection<T> implements Source<T> {}
class Probe {
 Collection<Item> read() { return null; }
 int use() {
  var keyed = read().index(Item::key);
  return keyed.get("key").leaf();
 }
}
"#,
        "leaf",
        &[("use", 13)],
    );
}

#[test]
fn lambda_overloads_choose_the_more_specific_source_predicate() {
    check_direct_callers(
        r#"import java.util.function.Predicate;
interface Refined<T> extends Predicate<T> {
 boolean matches(T value);
 default boolean test(T value) { return matches(value); }
}
record Selected(int leaf) {}
record Ignored(int other) {}
class Probe<T> {
 Ignored find(Predicate<? super T> predicate) { return new Ignored(1); }
 Selected find(Refined<? super T> predicate) { return new Selected(1); }
 int use() { return find(value -> true).leaf(); }
}
"#,
        "leaf",
        &[("use", 11)],
    );
}

#[test]
fn generic_factory_results_accept_nested_enum_constants() {
    check_direct_callers(
        r#"class Options { enum Mode { ENABLED } }
record Item(int leaf) {}
record Product<T>(T item) {}
class Factory {
 static <T> Product<T> make(Options.Mode mode, T item) { return new Product<>(item); }
}
class Probe {
 int use(Item item) { return Factory.make(Options.Mode.ENABLED, item).item().leaf(); }
}
"#,
        "leaf",
        &[("use", 8)],
    );
}

#[test]
fn generic_results_keep_the_callers_test_types() {
    check_direct_callers_with_source_path(
        "app/src/test/java/example/Probe.java",
        r#"package example;
class Probe {
 private record Item(int leaf) implements Factory.Model<Item> {}
 int explicit() { return Factory.<Item>make().item().leaf(); }
 int inferred() { return Factory.map(new Item(1), item -> item).item().leaf(); }
 static class Source extends Factory.Base<Item> {}
 int inherited() { return new Source().project(item -> item).item().leaf(); }
 int nested() { return Factory.<Item>wrap(new Source().project(item -> item)).item().leaf(); }
}
"#,
        "leaf",
        &[("explicit", 4), ("inferred", 5), ("inherited", 7), ("nested", 8)],
        &[(
            "app/src/main/java/example/Factory.java",
            r#"package example;
import java.util.function.Function;
class Factory {
 interface Model<T> {}
 interface Wrapped<T> {}
 record Box<T>(T item) {}
 record Projected<T>(T item) implements Wrapped<T> {}
 interface Mapper<T extends Model<T>> {
  default <U extends Model<U>> Projected<U> project(Function<T,U> fn) { return null; }
 }
 static class Base<T extends Model<T>> implements Mapper<T> {}
 static <T extends Model<T>> Box<T> wrap(Wrapped<T> value) { return null; }
 static <T extends Model<T>> Box<T> make() { return null; }
 static <T extends Model<T>, U extends Model<U>> Box<U> map(T item, Function<T,U> fn) {
  return new Box<>(fn.apply(item));
 }
}
"#,
        )],
    );
}

#[test]
fn generic_factory_results_infer_through_an_argument_supertype() {
    check_direct_callers(
        r#"interface Source<T> {}
class SourceBox<T> implements Source<T> {}
record Item(int leaf) {}
record Product<T>(T item) {}
class Factory {
 static <T> Product<T> make(Source<T> source) { return null; }
}
class Probe {
 int use(SourceBox<Item> source) { return Factory.make(source).item().leaf(); }
}
"#,
        "leaf",
        &[("use", 9)],
    );
}

#[test]
fn generic_factory_results_infer_arguments_from_parameterized_bounds() {
    check_direct_callers(
        r#"interface Source<R> {}
interface Model { void leaf(); }
class Item implements Source<Model> {}
class Product<T, R> {
 Product<T, R> label(String value) { return this; }
 R payload() { return null; }
}
class Factory {
 static <T extends Source<R>, R> Product<T, R> make(T source) { return null; }
}
class Probe {
 void use() { Factory.make(new Item()).label("value").payload().leaf(); }
}
"#,
        "leaf",
        &[("use", 12)],
    );
}

#[test]
fn java_calls_survive_a_text_block_closing_delimiter() {
    check_direct_callers(
        r#"record Params(String leaf) {}
class Probe {
 String use(Params params) {
  return """
   value %s
   """.formatted(params.leaf());
 }
 String onlyText() {
  return """
   params.leaf()
   """;
 }
}
"#,
        "leaf",
        &[("use", 3)],
    );
}

#[test]
fn empty_generic_factory_result_excludes_a_primitive_overload() {
    check_direct_callers(
        r#"class Option<T> { static <T> Option<T> empty() { return null; } }
interface Value { void leaf(); }
record Answer(Value value) {}
record Other(String value) {}
class Factory {
 Answer build(Option<Integer> input) { return null; }
 Other build(boolean input) { return null; }
}
class Probe {
 void use(Factory factory) {
  var result = factory.build(Option.empty());
  result.value().leaf();
 }
}
"#,
        "leaf",
        &[("use", 10)],
    );
}

#[test]
fn inherited_list_get_projects_the_element_type() {
    check_direct_callers(
        r#"import java.util.List;
interface Layer<K, T> extends List<T> {}
interface Items<T> extends Layer<String, T> {}
class Item { void abort() {} }
class Probe {
 void caller(Items<Item> items, int position) { items.get(position).abort(); }
}
"#,
        "abort",
        &[("caller", 6)],
    );
}

#[test]
fn enclosing_argument_types_bind_nested_generic_lambda_parameters() {
    check_direct_callers(
        r#"interface Matcher<T> { boolean matches(T value); }
interface Batch<T> { T single(); }
record Item(int leaf) {}
interface Sink { void send(Batch<Item> batch); }
class Probe {
 static <T> T matching(Matcher<T> matcher) { return null; }
 static <T> T verified(T value) { return value; }
 void use(Sink sink) {
  verified(sink).send(matching(batch -> batch.single().leaf() > 0));
 }
}
"#,
        "leaf",
        &[("use", 8)],
    );
}

#[test]
fn bare_inherited_invocations_project_their_implicit_receiver_type() {
    check_direct_callers(
        r#"interface Action { void leaf(); }
class Item implements Action { public void leaf() {} }
class Base<K, T extends Object & Action> { T load(K key, int count) { return null; } }
class Middle<T extends Object & Action> extends Base<String, T> {}
class Probe extends Middle<Item> {
 void use() { load("key", 1).leaf(); }
}
"#,
        "leaf",
        &[("use", 6)],
    );
}

#[test]
fn record_constructor_components_supply_lambda_parameter_types() {
    check_direct_callers(
        r#"class Service { void leaf(String value, int count) {} }
class Context { int count() { return 0; } }
class Probe {
 interface Action<T> { void run(Service service, T value, Context context); }
 record Entry(int key, Action<String> action) {}
 Entry[] entries() {
  return new Entry[] { new Entry(1, (service, value, context) ->
      service.leaf(value, context.count())) };
 }
}
"#,
        "leaf",
        &[("entries", 6)],
    );
}

#[test]
fn generic_projection_keeps_nested_type_identity_across_packages() {
    check_direct_callers_in_files(
        r#"package app;
import model.Root;
class Probe {
 int use(Root root) { return root.config().rules().find(rule -> true).orElseThrow().leaf(); }
}
"#,
        "leaf",
        &[("use", 4)],
        &[
            (
                "library/Containers.java",
                r#"package library;
import java.util.function.Predicate;
public class Containers {
 public interface Option<T> { T orElseThrow(); }
 public interface Search<T> { Option<T> find(Predicate<? super T> predicate); }
 public interface View<T> extends Search<T> {}
}
"#,
            ),
            (
                "model/Root.java",
                r#"package model;
import library.Containers.View;
public record Root(Config config) {
 public record Config(View<Rule<?, ?>> rules) {}
 public interface Rule<A, B> { int leaf(); }
}
"#,
            ),
        ],
    );
}

#[test]
fn identical_generic_inheritance_paths_preserve_chained_return_types() {
    check_direct_callers(
        r#"import java.util.function.Predicate;
import java.util.function.Supplier;
interface Action { int leaf(int start, int end); }
interface Rule extends Action { String key(); }
interface Option<T> { <E extends Throwable> T orElseThrow(Supplier<? extends E> factory) throws E; }
interface Search<T> { Option<T> find(Predicate<? super T> predicate); }
interface Left<T> extends Search<T> {}
interface Right<T> extends Search<T> {}
interface View<T> extends Left<T>, Right<T> {}
record Config(View<Rule> rules) {}
record Root(Config config) {}
class Probe {
 int use(Root root, String key, int start, int end) {
  var rule = root.config().rules().find(candidate -> candidate.key().equals(key))
   .orElseThrow(() -> new IllegalArgumentException(key));
  return rule.leaf(start, end);
 }
}
"#,
        "leaf",
        &[("use", 13)],
    );
}

#[test]
fn same_return_overloads_preserve_a_chained_generic_receiver() {
    check_direct_callers(
        r#"interface Stubber { <T> T when(T mock); }
interface Client { void leaf(); }
class Probe {
 static Stubber failWith(Throwable... errors) { return null; }
 static Stubber failWith(Class<? extends Throwable> error) { return null; }
 static void inspect(Client client) {
  failWith(new IllegalStateException()).when(client).leaf();
 }
}
"#,
        "leaf",
        &[("inspect", 6)],
    );
}

#[test]
fn wildcard_record_accessor_exposes_nonleading_intersection_bound() {
    check_direct_callers(
        r#"interface First {}
interface Required { Status status(); }
interface Status { boolean enabled(); }
interface Other {}
record Box<T extends First & Required, U extends Other>(T value) {}
class Probe {
 static boolean inspect(Box<?, ?> box) { return box.value().status().enabled(); }
 static boolean inspectRaw(Box box) { return box.value().status().enabled(); }
}
"#,
        "enabled",
        &[("inspect", 7)],
    );
}

#[test]
fn constructor_arguments_convert_through_nonleading_intersection_bounds() {
    check_direct_callers(
        r#"interface First {}
interface Required {}
interface Third {}
class Constructed {
 Constructed(Required value) {}
}
class Probe {
 <T extends First & Required & Third> Constructed create(T value) {
  return new Constructed(value);
 }
}
"#,
        "Constructed",
        &[("create", 8)],
    );
}

#[test]
fn anonymous_method_captures_the_enclosing_method_parameter() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Probe {
 Runnable capture(Item item) {
  return new Runnable() {
   public void run() { item.leaf(); }
  };
 }
}
"#,
        "leaf",
        &[("run", 5)],
    );
}

#[test]
fn callback_overloads_and_class_literal_constructor_inputs_are_typed() {
    check_direct_callers(
        r#"import java.util.function.*;
interface Marker {} record Item(int leaf) implements Marker {}
class Helper<T extends Marker> {
 Helper(Class<T> type, Consumer<T> callback) {}
 void visit(T value) {}
 void visit(UnaryOperator<T> callback) {}
}
class Probe {
 void overloaded(Helper<Item> helper) { helper.visit(item -> { item.leaf(); return item; }); }
 void constructed() { new Helper<>(Item.class, item -> item.leaf()); }
}
"#,
        "leaf",
        &[("overloaded", 9), ("constructed", 10)],
    );
}

#[test]
fn stream_lambda_projections_and_contextual_comparators_keep_result_types() {
    check_direct_callers(
        r#"import java.util.*;
import java.util.stream.*;
record Item(int leaf) { int key() { return 1; } static Item wrap(Item item) { return item; } }
class Probe {
 void factory(List<Item> items) {
  var map = items.stream().collect(Collectors.toMap(Item::key, item -> Item.wrap(item)));
  map.values().forEach(item -> item.leaf());
 }
 void mapped(List<Item> items) { items.stream().map(Item::wrap).distinct().map(item -> Item.wrap(item)).forEach(item -> item.leaf()); }
 void comparator(List<Item> items) { items.stream().max(Comparator.comparingInt(item -> item.leaf())); }
}
"#,
        "leaf",
        &[("factory", 5), ("mapped", 9), ("comparator", 10)],
    );
}

#[test]
fn anonymous_methods_capture_enclosing_instance_fields() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Probe {
 Item item;
 Runnable capture() { return new Runnable() {
  public void run() { item.leaf(); }
 }; }
}
"#,
        "leaf",
        &[("run", 5)],
    );
}

#[test]
fn anonymous_inherited_fields_and_project_comparators_preserve_shadowing() {
    check_direct_callers(
        r#"import java.util.stream.Stream;
import java.util.function.ToIntFunction;
class Item { public String toString() { return "item"; } }
class Base { String item; void run() {} }
class Comparator {
 static java.util.Comparator<Item> comparingInt(ToIntFunction<String> extractor) { return (left, right) -> 0; }
}
class Probe {
 Item item;
 Base inherited() { return new Base() { public void run() { item.toString(); } }; }
 void shadowed(Stream<Item> items) { items.max(Comparator.comparingInt(text -> text.toString().length())); }
}
"#,
        "toString",
        &[],
    );
}

fn command(root: &Path, cache: &Path, arguments: &[&str]) -> Command {
    let binary = std::env::var_os("AST_INDEX_TEST_BINARY")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env!("CARGO_BIN_EXE_ast-index")));
    let mut command = Command::new(binary);
    for (key, _) in std::env::vars() {
        if key.starts_with("AST_INDEX_") || key.starts_with("KOTLIN_INDEX_") {
            command.env_remove(key);
        }
    }
    command
        .current_dir(root)
        .env("AST_INDEX_ROOT", root)
        .env("AST_INDEX_CACHE_DIR", cache)
        .env("AST_INDEX_DISABLE_GC", "1")
        .env("AST_INDEX_THREADS", "2")
        .env("NO_COLOR", "1")
        .args(arguments);
    command
}

fn run(root: &Path, cache: &Path, arguments: &[&str]) -> Output {
    let output = command(root, cache, arguments).output().unwrap();
    assert!(
        output.status.success(),
        "Java graph fixture command failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    output
}

#[test]
fn graph_resolution_of_an_unknown_stream_pipeline_is_bounded() {
    use std::process::Stdio;
    use std::time::{Duration, Instant};
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let root = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(root.path().join(".git")).unwrap();
    let pipeline = ".map(item -> item)".repeat(10);
    fs::write(root.path().join("Probe.java"), format!(
        "class Probe {{ void use(java.util.stream.Stream<String> values) {{ values{pipeline}.forEach(item -> item.toString()); }} }}"
    )).unwrap();
    run(root.path(), cache.path(), &["rebuild", "--force"]);
    let stdout = fs::File::create(root.path().join("stdout.log")).unwrap();
    let stderr = fs::File::create(root.path().join("stderr.log")).unwrap();
    let mut child = command(root.path(), cache.path(), &["graph", "build"])
        .stdout(Stdio::from(stdout))
        .stderr(Stdio::from(stderr))
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(15);
    loop {
        if let Some(status) = child.try_wait().unwrap() {
            assert!(status.success());
            break;
        }
        if Instant::now() >= deadline {
            child.kill().unwrap();
            child.wait().unwrap();
            panic!("unknown Java stream pipeline exceeded bounded graph-resolution deadline");
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn check_direct_callers(source: &str, query: &str, callers: &[(&str, usize)]) {
    check_direct_callers_in_files(source, query, callers, &[]);
}

#[test]
fn java_call_tree_keeps_calls_at_the_end_of_a_long_fluent_chain() {
    let chain = "\n   .step(1)".repeat(34);
    let source = format!(
        "class Builder {{\n Builder step(int value) {{ return this; }}\n void target() {{}}\n}}\n\
         class Probe {{\n void caller(Builder builder) {{\n  builder{chain}.target();\n }}\n}}\n"
    );
    check_direct_callers(&source, "target", &[("caller", 6)]);
}

#[test]
fn long_java_chains_keep_an_unqualified_producer_with_arguments() {
    let chain = "\n   .step()".repeat(20);
    let source = format!(
        "record Item(int leaf) {{}}\n\
         class Chain {{\n Chain step() {{ return this; }}\n Item item() {{ return null; }}\n}}\n\
         class Probe {{\n Chain start(int id) {{ return null; }}\n\
         int read() {{ return start(1){chain}.item().leaf(); }}\n}}\n"
    );
    check_direct_callers(&source, "leaf", &[("read", 8)]);
}

#[test]
fn generic_super_results_select_the_matching_overload() {
    check_direct_callers(
        r#"record Item(int leaf) {}
interface Request<T> {}
class Base<T> { Request<T> payload(Object key) { return null; } }
class Endpoint {
 <T> Item select(Request<T> request) { return null; }
 Object select(java.time.Instant request) { return null; }
}
class Probe<T> extends Base<T> {
 int read(Endpoint endpoint, T key) { return endpoint.select(super.payload(key)).leaf(); }
}
"#,
        "leaf",
        &[("read", 9)],
    );
}

#[test]
fn nested_callbacks_keep_the_lexical_receiver_type_variable() {
    check_direct_callers(
        r#"import java.util.function.Function;
interface Data<T> {}
interface Request<T> {}
interface Future<T> {}
interface Mapped<T> extends Future<T> {}
interface Parent<T> { <R> Mapped<R> map(Function<? super T, R> convert); }
interface Lookup<T> extends Parent<T> {}
interface Entry<T> { Data<T> data(); }
class Endpoint<T> {
 <U> Data<U> marker(Request<U> request) { return null; }
 Object marker(String request) { return null; }
}
class Gateway {
 static <T> Endpoint<T> convert(Future<T> value) { return null; }
 static <T> Request<T> payload(T value) { return null; }
}
class Probe<T> {
 Lookup<Entry<T>> values;
 Data<T> extract(Entry<T> entry) { return entry.data(); }
 Object readReference(T value) {
  return Gateway.convert(values.map(this::extract)).marker(Gateway.payload(value));
 }
 Object readLambda(T value) {
  return Gateway.convert(values.map(entry -> extract(entry))).marker(Gateway.payload(value));
 }
}
"#,
        "marker",
        &[("readReference", 20), ("readLambda", 23)],
    );
}

#[test]
fn mismatched_inherited_sam_arity_keeps_the_parent_overload() {
    check_direct_callers(
        r#"import java.util.function.BiFunction;
import java.util.function.Function;
record Item(int leaf) {}
class Result<T> { T get() { return null; } }
interface PairFn<A, B, R> extends BiFunction<A, B, R> {}
class Parent<T> {
 <R> Result<R> map(Function<T, R> function) { return null; }
}
class Child<T> extends Parent<T> {
 <R> Result<R> map(PairFn<T, T, R> function) { return null; }
}
class Probe {
 int read(Child<String> values) {
   return values.map(value -> new Item(1)).get().leaf();
 }
}
"#,
        "leaf",
        &[("read", 13)],
    );
}

#[test]
fn comparator_chaining_preserves_the_explicit_factory_element_type() {
    check_direct_callers(
        r#"import java.util.Comparator;
record Item(String primary, int leaf) {}
class Probe {
 Comparator<Item> declared(Comparator<Item> order) {
   return order.thenComparing(item -> item.leaf());
 }
 Comparator<Item> chained() {
   return Comparator.<Item, String>comparing(item -> item.primary(), Comparator.naturalOrder())
     .reversed().thenComparing(Item::primary)
     .thenComparing(item -> item.leaf(), Comparator.reverseOrder());
 }
}
"#,
        "leaf",
        &[("declared", 4), ("chained", 7)],
    );
}

#[test]
fn a_wildcard_cast_keeps_nominal_overload_evidence() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Box<T> {}
class Other {}
class Probe {
 Item pick(Box<?> value) { return null; }
 String pick(Other value) { return null; }
 <T> int read(Object value) { return pick((Box<? extends T>) value).leaf(); }
}
"#,
        "leaf",
        &[("read", 7)],
    );
}

#[test]
fn annotation_elements_resolve_as_zero_argument_methods() {
    check_direct_callers(
        r#"@interface Check { String value() default ""; }
@interface Config { Check check(); }
class Probe {
 String direct(Check check) { return check.value(); }
 String chained(Config config) { return config.check().value(); }
}
"#,
        "value",
        &[("direct", 4), ("chained", 5)],
    );
}

#[test]
fn unbound_method_reference_infers_the_factory_receiver_type() {
    let source = r#"import java.util.function.Function;
interface Fluent<R, I> {
 default <V> Next<R, V, I> target(String key, Function<I, V> read) { return null; }
}
interface Next<R, V, I> {}
class Outer {
 static class Factory<R, I> implements Fluent<R, I> {
  static <I, R> Factory<R, I> start(String key, Function<I, R> read) { return null; }
 }
}
class Row { Integer count() { return 1; } Boolean flag() { return true; } }
class Probe {
 Next<Integer, Boolean, Row> caller() {
  return Outer.Factory.start("first", Row::count).target("second", Row::flag);
 }
}
"#;
    check_direct_callers(source, "target", &[("caller", 13)]);
    let bounded = source.replace("<I, R> Factory", "<I, R extends Comparable<R>> Factory");
    check_direct_callers(&bounded, "target", &[("caller", 13)]);
    let source_comparable = bounded
        .replace("Integer", "Key")
        .replace("return 1;", "return new Key();")
        + "\nclass Key implements Comparable<Key> { public int compareTo(Key other) { return 0; } }";
    check_direct_callers(&source_comparable, "target", &[("caller", 13)]);
}

#[test]
fn comparator_method_reference_preserves_a_chained_generic_result() {
    check_direct_callers(
        r#"import java.util.Comparator;
import java.util.function.Function;
class Key { String code() { return ""; } }
class Row { Key key() { return new Key(); } Integer number() { return 1; } }
interface Next<V, I> { default void target() {} }
interface Stage<R, I> {
 default <V> Next<V, I> step(String name, Function<I,V> fun, Comparator<V> order) {
  return null;
 }
}
class Factory<R, I> implements Stage<R, I> {
 static <I, R extends Comparable<R>> Factory<R,I> start(Function<I, R> f) { return null; }
}
class Probe {
 void caller() {
  Factory.start(Row::number).step("first", Row::key, Comparator.comparing(Key::code)).target();
 }
}
"#,
        "target",
        &[("caller", 15)],
    );
}

#[test]
fn enum_method_references_use_functional_arity_before_overload_union() {
    check_direct_callers(
        r#"import java.util.function.*;
record Item(int leaf) {
 int leaf(int left, int right) { return left + right; }
 int direct() { return leaf(1, 2); }
}
enum Probe {
 GET(Item::leaf);
 Probe(ToIntFunction<Item> callback) {}
}
"#,
        "leaf",
        &[("direct", 4), ("GET", 7)],
    );
    check_direct_callers(
        r#"import java.util.function.*;
import lombok.Getter;
@Getter class Item {
 private int value;
 int getValue(int left, int right) { return left + right; }
 int direct() { return getValue(1, 2); }
}
enum Probe {
 GET(Item::getValue);
 Probe(ToIntFunction<Item> callback) {}
}
"#,
        "getValue",
        &[("direct", 6)],
    );
    check_direct_callers(
        r#"import java.util.function.*;
import java.util.List;
import lombok.Getter;
@Getter class Item {
 private List<String> value;
 static List<String> getValue(List<Item> items) { return List.of(); }
 List<String> direct(List<Item> items) { return getValue(items); }
}
enum Probe {
 GET(Item::getValue);
 Probe(Function<Item,List<String>> callback) {}
}
"#,
        "getValue",
        &[("direct", 7)],
    );
}

#[test]
fn contextual_method_references_keep_bound_unbound_and_static_overloads() {
    check_direct_callers(
        r#"import java.util.function.*;
class Item {
 int leaf() { return 0; }
 int leaf(int value) { return value; }
 static int leaf(int left, int right) { return left + right; }
}
class Probe {
 ToIntFunction<Item> unbound = Item::leaf;
 IntSupplier bound = new Item()::leaf;
 IntBinaryOperator staticCall = Item::leaf;
}
"#,
        "leaf",
        &[("unbound", 8), ("bound", 9), ("staticCall", 10)],
    );
}

#[test]
fn qualified_nested_type_references_keep_unbound_instance_callers() {
    check_direct_callers(
        r#"import java.util.function.*;
class Outer {
 static class Item { int leaf() { return 1; } }
}
enum Probe {
 GET(Outer.Item::leaf);
 Probe(ToIntFunction<Outer.Item> callback) {}
}
class Use {
 ToIntFunction<Outer.Item> unbound = Outer.Item::leaf;
}
"#,
        "leaf",
        &[("GET", 6), ("unbound", 10)],
    );
}

#[test]
fn qualified_field_references_keep_bound_instance_callers() {
    check_direct_callers(
        r#"import java.util.function.*;
class Outer {
 static class Item { int leaf() { return 1; } }
 static Item Item;
}
class Probe {
 IntSupplier bound = Outer.Item::leaf;
 IntSupplier captured(Outer Outer) { return Outer.Item::leaf; }
}
"#,
        "leaf",
        &[("bound", 7), ("captured", 8)],
    );
}

#[test]
fn fully_qualified_nested_type_references_resolve_the_complete_path() {
    check_direct_callers(
        r#"package fixture;
import java.util.function.*;
class Outer {
 static class Inner { static class Item { int leaf() { return 1; } } }
}
enum Probe {
 GET(fixture.Outer.Inner.Item::leaf);
 Probe(ToIntFunction<fixture.Outer.Inner.Item> callback) {}
}
"#,
        "leaf",
        &[("GET", 7)],
    );
}

#[test]
fn method_reference_edges_select_compatible_overload_lines() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Probe.java"),
        r#"import java.util.function.*;
record Item(int leaf) {
 int leaf(int value) { return value; }
 static int staticLeaf(int left, int right) { return left + right; }
}
enum Probe {
 GET(Item::leaf),
 ONE(Item::leaf, true);
 Probe(ToIntFunction<Item> callback) {}
 Probe(ToIntBiFunction<Item,Integer> callback, boolean other) {}
}
class Use {
 IntSupplier bound = new Item(0)::leaf;
 ToIntFunction<Item> unbound = Item::leaf;
 IntBinaryOperator staticCall = Item::staticLeaf;
 ToIntFunction<Item> returned() { return Item::leaf; }
 Object cast = (ToIntFunction<Item>) Item::leaf;
}
interface Callback<T, R> { R apply(T value); }
abstract class Box<T> {
 abstract <U> Box<U> map(Callback<? super T, U> callback);
}
interface Input { Box<Text> input(); }
class Text {}
class Converter {
 int convert(Text text) { return 1; }
 int convert(Item item) { return 2; }
 Box<Integer> mapped(Input source) { return source.input().map(this::convert); }
}
"#,
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    for (owner, name, line) in [
        ("GET", "leaf", 2),
        ("ONE", "leaf", 3),
        ("bound", "leaf", 2),
        ("unbound", "leaf", 2),
        ("staticCall", "staticLeaf", 4),
        ("returned", "leaf", 2),
        ("cast", "leaf", 2),
        ("mapped", "convert", 26),
    ] {
        let output = run(
            project.path(),
            cache.path(),
            &[
                "--format",
                "json",
                "graph",
                "dependencies",
                owner,
                "--include-ambiguous",
            ],
        );
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        let targets: Vec<_> = report["items"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|item| item["other"]["name"] == name)
            .map(|item| {
                (
                    item["other"]["line"].as_u64().unwrap(),
                    item["confidence"].as_str().unwrap(),
                )
            })
            .collect();
        assert_eq!(targets, [(line, "local")], "{owner}: {report:#}");
    }
}

#[test]
fn a_project_functional_interface_cannot_be_narrowed_as_a_jdk_interface() {
    check_direct_callers(
        r#"interface ToIntFunction<T> { int apply(T item, int left, int right); }
class Item {
 int leaf(int left, int right) { return left + right; }
}
enum Probe {
 GET(Item::leaf);
 Probe(ToIntFunction<Item> callback) {}
}
"#,
        "leaf",
        &[("GET", 6)],
    );
}

fn check_direct_callers_in_files(
    source: &str,
    query: &str,
    callers: &[(&str, usize)],
    extra: &[(&str, &str)],
) {
    check_direct_callers_with_source_path("Probe.java", source, query, callers, extra);
}

fn check_direct_callers_with_source_path(
    source_path: &str,
    source: &str,
    query: &str,
    callers: &[(&str, usize)],
    extra: &[(&str, &str)],
) {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    for (path, content) in std::iter::once((source_path, source)).chain(extra.iter().copied()) {
        let target = project.path().join(path);
        fs::create_dir_all(target.parent().unwrap()).unwrap();
        fs::write(target, content).unwrap();
    }
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &["call-tree", query, "--depth", "1"],
    );
    let mut expected = format!("Call tree for '{query}':\n  {query}\n");
    for (name, line) in callers {
        expected.push_str(&format!("    ← {name} ({source_path}:{line})\n"));
    }
    assert_eq!(String::from_utf8(output.stdout).unwrap(), expected);
}

#[test]
fn constructor_invocations_survive_a_fresh_graph() {
    check_direct_callers(
        "class Item {\n Item(int value) {}\n}\nclass Probe {\n Item create() { return new Item(1); }\n}\n",
        "Item",
        &[("create", 5)],
    );
}

#[test]
fn java_main_source_set_can_call_a_constructor_in_a_test_named_file() {
    check_direct_callers_in_files(
        "package fixture;\nclass Probe {\n ItemSpec<String> make(String value) { return new ItemSpec<>(value); }\n}\n",
        "ItemSpec",
        &[("make", 3)],
        &[(
            "app/src/main/java/fixture/ItemSpec.java",
            "package fixture;\nclass ItemSpec<T> { ItemSpec(T value) {} }\n",
        )],
    );
}

#[test]
fn target_typed_generic_argument_retains_its_constructor_caller() {
    let source = r#"interface Base { void beacon(); }
class Concrete implements Base { public void beacon() {} }
class Item { Item(Concrete value) {} }
class Probe {
 static <T extends Base> T choose() { return null; }
 Item make() { return new Item(choose()); }
 void useBound() { choose().beacon(); }
}
"#;
    check_direct_callers(source, "Item", &[("make", 6)]);
    check_direct_callers(source, "beacon", &[("useBound", 7)]);
}

#[test]
fn constructor_argument_infers_an_invariant_generic_return_from_its_target_type() {
    let source = r#"class Box<T> {}
class Base {}
class Child extends Base {}
class Item {
 Item(Box<Base> value) {}
 Item(String value) {}
}
class Probe {
 static <T> Box<T> box(T value) { return null; }
 Item make(Child child) { return new Item(box(child)); }
 Item makeQualified() { return new Item(Probe.box(new Child())); }
}
"#;
    check_direct_callers(source, "Item", &[("make", 10), ("makeQualified", 11)]);
}

#[test]
fn constructor_reference_in_custom_map_keeps_its_own_arity() {
    check_direct_callers(
        r#"interface Factory<T> { T create(String name, int count); }
class Mapper { <T> T map(Factory<T> factory) { return factory.create("", 1); } }
class Probe {
 static class Item { Item(String name, int count) {} }
 Item make(Mapper mapper) { return mapper.map(Item::new); }
}
"#,
        "Item",
        &[("make", 5)],
    );
}

#[test]
fn raw_class_constructor_accepts_a_parameterized_class_argument() {
    let source = r#"class Item {
 Item(Class type, String label) {}
}
class Probe {
 Item make(Class<?> type, String label) { return new Item(type, label); }
}
"#;
    check_direct_callers(source, "Item", &[("make", 5)]);
}

#[test]
fn imported_outer_type_qualifies_a_nested_static_call() {
    check_direct_callers_in_files(
        "package fixture;\nimport library.Outer;\nclass Probe {\n String use() { return Outer.Nested.leaf(); }\n}\n",
        "leaf",
        &[("use", 4)],
        &[(
            "library/Outer.java",
            "package library;\npublic class Outer { public static class Nested { public static String leaf() { return \"\"; } } }\n",
        )],
    );
    check_direct_callers(
        r#"import outside.External;
class Outer {
 static External Nested;
 static class Nested { static String leaf() { return ""; } }
}
class Probe { String use() { return Outer.Nested.leaf(); } }
"#,
        "leaf",
        &[],
    );
}

#[test]
fn nested_static_call_accepts_a_widened_generic_collection() {
    check_direct_callers(
        r#"import java.util.Collection;
record Id(int value) {}
class Flight {
 static class Filter {
  static Filter byIds(Iterable<Id> ids) { return null; }
 }
}
class Dao {
 void findIncludingArchived(Flight.Filter filter) {}
 void find(Collection<Id> ids) { findIncludingArchived(Flight.Filter.byIds(ids)); }
}
"#,
        "byIds",
        &[("find", 10)],
    );
}

#[test]
fn delegated_constructor_callback_infers_its_parameter() {
    check_direct_callers(
        r#"import java.util.function.Consumer;
record Item(int leaf) {}
class Probe {
 Probe() { this(item -> item.leaf()); }
 Probe(Consumer<Item> action) {}
}
"#,
        "leaf",
        &[("Probe", 4)],
    );
}

#[test]
fn nested_callback_result_infers_filter_map_element() {
    check_direct_callers(
        r#"record Marker(String caption) {}
class Option<T> {}
interface Function<A, B> extends java.util.function.Function<A, B> {
 B apply(A value);
}
interface Collection<E> {
 <B> List<B> filterMap(Function<? super E, Option<B>> visitor);
 <B> List<B> map(Function<? super E, B> visitor);
}
interface List<E> extends Collection<E> {
 List<E> filter(Function<? super E, Boolean> visitor);
}
class Lists {
 static <E> List<E> list(E one) { return null; }
 static <E> List<E> list(E... values) { return null; }
}
class Probe {
 static Option<Marker> marker(String value) { return null; }
 List<String> captions(String input) {
  return Lists.list(input.split(","))
      .filterMap(Probe::marker).filter(value -> true).map(value -> value.caption());
 }
}
"#,
        "caption",
        &[("captions", 19)],
    );
}

#[test]
fn nested_static_factory_types_a_var_receiver() {
    check_direct_callers_in_files(
        "package fixture;\nimport library.Outer;\nclass Probe { int use() { var item = Outer.Item.create(1); return item.leaf(); } }\n",
        "leaf",
        &[("use", 3)],
        &[(
            "library/Outer.java",
            "package library;\npublic class Outer { public record Item(int leaf) { public static Item create(int value) { return new Item(value); } } }\n",
        )],
    );
    check_direct_callers(
        r#"class Outer {
 static outside.External Item;
 static record Item(int leaf) {
  static Item create(int value) { return new Item(value); }
 }
}
class Probe {
 int use() { var item = Outer.Item.create(1); return item.leaf(); }
}
"#,
        "leaf",
        &[],
    );
}

#[test]
fn mockito_class_literal_and_captured_value_retain_their_receiver() {
    check_direct_callers(
        r#"import static org.mockito.Mockito.mock;
import org.mockito.ArgumentCaptor;
class Leaf { void visit() {} }
class Probe {
 void imported() { var value = mock(Leaf.class); value.visit(); }
 void qualified() { var value = org.mockito.Mockito.mock(Leaf.class); value.visit(); }
 void captured(ArgumentCaptor<Leaf> cap) { cap.getValue().visit(); }
}
class Local {
 outside.Other mock(Class<Leaf> type) { return null; }
 void shadowed() { mock(Leaf.class).visit(); }
}
"#,
        "visit",
        &[("imported", 5), ("qualified", 6), ("captured", 7)],
    );
}

#[test]
fn mockito_stubber_and_typed_matcher_select_the_called_overload() {
    let source = r#"import static org.mockito.Mockito.doAnswer;
import static org.mockito.ArgumentMatchers.any;
class Key {}
class Selected { void finish() {} }
class Service {
 Selected send(Object a, Key key, Object b) { return null; }
 String send(Object a, String key, Object b) { return null; }
}
class Probe {
 void stub(Service mock) {
  doAnswer(invocation -> null).when(mock).send(any(), any(Key.class), any()).finish();
 }
}
"#;
    for query in ["send", "finish"] {
        check_direct_callers(source, query, &[("stub", 10)]);
    }
}

#[test]
fn mockito_verify_keeps_the_mock_type_without_using_unrelated_verify_methods() {
    check_direct_callers(
        r#"import org.mockito.Mockito;
import static org.mockito.Mockito.verify;
class Mocked { void leaf() {} }
class Probe {
 void imported(Mocked mock) { verify(mock).leaf(); }
 void qualified(Mocked mock) { Mockito.verify(mock).leaf(); }
}
class LocalVerify {
 outside.Other verify(Mocked mock) { return null; }
 void shadowed(Mocked mock) { verify(mock).leaf(); }
}
"#,
        "leaf",
        &[("imported", 5), ("qualified", 6)],
    );
}

#[test]
fn lambda_rejects_an_overload_with_distinct_abstract_methods() {
    check_direct_callers(
        r#"interface Settings { void first(); void second(); }
interface Initializer<T> { void initialize(T mock, String context); }
class Mocked { void leaf() {} }
class Handle<T> {
    T value() { return null; }
    static <T> Handle<T> make(Class<T> type, Settings settings) { return null; }
    static <T> Handle<T> make(Class<T> type, Initializer<T> initializer) { return null; }
}
class Probe {
    void configured() {
        var handle = Handle.make(Mocked.class, (mock, context) -> {});
        handle.value().leaf();
    }
}
"#,
        "leaf",
        &[("configured", 10)],
    );
}

#[test]
fn mockito_construction_preserves_the_mock_type() {
    check_direct_callers(
        r#"import static org.mockito.Mockito.mockConstruction;
import static org.mockito.Mockito.verify;
class Mocked { void leaf() {} }
class Probe {
 void initializer() {
  try (var mocks = mockConstruction(Mocked.class, (mock, context) -> mock.leaf())) {}
 }
 void constructed() {
  try (var mocks = mockConstruction(Mocked.class)) {
   verify(mocks.constructed().get(0)).leaf();
  }
 }
}
"#,
        "leaf",
        &[("initializer", 5), ("constructed", 8)],
    );
}

#[test]
fn mockito_in_order_verify_keeps_the_mock_type() {
    check_direct_callers(
        r#"import org.mockito.InOrder;
import static org.mockito.Mockito.inOrder;
class Mocked { void leaf() {} }
class Probe {
 void ordered(Mocked mock) { InOrder order = inOrder(mock); order.verify(mock).leaf(); }
 void withMode(InOrder order, Mocked mock) { order.verify(mock, null).leaf(); }
 void unrelated(Other.InOrder order, Mocked mock) { order.verify(mock).leaf(); }
 void inferred(Mocked mock) { var order = inOrder(mock); order.verify(mock).leaf(); }
}
class Other { static class InOrder { Object verify(Mocked mock) { return null; } } }
class Shadowed {
 Other.InOrder inOrder(Mocked mock) { return null; }
 void inferredLocal(Mocked mock) { var order = inOrder(mock); order.verify(mock).leaf(); }
}
"#,
        "leaf",
        &[("ordered", 5), ("withMode", 6), ("inferred", 8)],
    );
}

#[test]
fn a_method_named_like_its_class_is_not_a_constructor() {
    check_direct_callers(
        "class Item {\n void Item() {}\n}\nclass Probe {\n Item create() { return new Item(); }\n java.util.function.Supplier<Item> reference() { return Item::new; }\n}\n",
        "Item",
        &[],
    );
}

#[test]
fn implicit_record_accessor_return_type_binds_chained_calls() {
    check_direct_callers(
        "class Item {\n int leaf() { return 1; }\n}\nrecord Box(Item item) {}\nclass Probe {\n int read(Box box) { return box.item().leaf(); }\n}\n",
        "leaf",
        &[("read", 6)],
    );
}

#[test]
fn local_lambda_initializer_binds_the_declared_functional_input() {
    check_direct_callers(
        r#"record Box(Kind kind) {
 enum Kind { VALUE; int leaf() { return 1; } }
}
interface Operation { int read(Box box); }
class Probe {
 void run() {
  Operation callback = box -> box.kind().leaf();
 }
}
"#,
        "leaf",
        &[("run", 6)],
    );
}

#[test]
fn inherited_iterable_foreach_keeps_the_project_element_type() {
    check_direct_callers(
        r#"class Item { void leaf() {} }
interface Base<T> extends java.util.List<T> {}
interface Batch<T> extends Base<T> {}
class Probe {
 void run(Batch<Item> collection) {
  collection.forEach(item -> item.leaf());
 }
}
"#,
        "leaf",
        &[("run", 5)],
    );
}

#[test]
fn attached_jdk_sources_preserve_inherited_foreach_element_types() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let fixture = tempfile::tempdir_in(&artifacts).unwrap();
    let project = fixture.path().join("project");
    let cache = fixture.path().join("cache");
    let jdk = fixture.path().join("jdk");
    fs::create_dir_all(project.join(".git")).unwrap();
    fs::create_dir_all(jdk.join("java/util")).unwrap();
    fs::write(
        jdk.join("java/util/List.java"),
        "package java.util; public interface List<T> extends SequencedCollection<T> {}\n",
    )
    .unwrap();
    fs::write(
        project.join("Probe.java"),
        "class Item { void leaf() {} }\ninterface Batch<T> extends Intermediate<T>, java.util.List<T> {}\ninterface Intermediate<T> extends java.lang.Iterable<T> {}\nclass Probe { void run(Batch<Item> values) { values.forEach(item -> item.leaf()); } }\n",
    )
    .unwrap();
    run(&project, &cache, &["rebuild", "--force"]);
    run(&project, &cache, &["add-root", jdk.to_str().unwrap()]);
    run(&project, &cache, &["rebuild", "--force"]);
    run(&project, &cache, &["graph", "build"]);
    let output = run(&project, &cache, &["call-tree", "leaf", "--depth", "1"]);
    assert_eq!(String::from_utf8(output.stdout).unwrap(),
        "Call tree for 'leaf':\n  leaf\n    ← run (Probe.java:4)\n");
}

#[test]
fn project_foreach_keeps_its_declared_callback_input() {
    check_direct_callers(
        r#"class Item { void leaf() {} }
interface Batch<T> { void forEach(java.util.function.Consumer<T> callback); }
class Probe {
 void run(Batch<Item> collection) {
  collection.forEach(item -> item.leaf());
 }
}
"#,
        "leaf",
        &[("run", 4)],
    );
}

#[test]
fn lambda_capture_callers_keep_enclosing_method_ownership() {
    check_direct_callers(
        "class Item {\n int leaf() { return 1; }\n}\nclass Probe {\n Runnable use(Item value) { return () -> value.leaf(); }\n}\n",
        "leaf",
        &[("use", 5)],
    );
}

#[test]
fn compact_record_constructors_use_component_arity() {
    check_direct_callers(
        "record Item(int value) {\n Item { if (value < 0) throw new IllegalArgumentException(); }\n}\nclass Probe {\n Item create() { return new Item(1); }\n}\n",
        "Item",
        &[("create", 5)],
    );
}

#[test]
fn record_component_fields_bind_receiver_calls_without_calling_the_accessor() {
    let source = "class Item {\n int leaf() { return 1; }\n}\nrecord Box(Item item) {\n int read() { return item.leaf(); }\n}\n";
    check_direct_callers(source, "leaf", &[("read", 5)]);
    check_direct_callers(source, "item", &[]);
}

#[test]
fn a_qualified_field_read_cannot_call_a_same_name_method() {
    check_direct_callers(
        "class Item {\n static int value;\n static int value() { return 1; }\n}\nclass Probe {\n int read() { return Item.value; }\n}\n",
        "value",
        &[],
    );
}

#[test]
fn lambda_value_reads_cannot_borrow_a_same_name_method() {
    check_direct_callers_in_files(
        "class Probe {\n boolean value() { return true; }\n void use() { java.util.List.of(true).forEach(value -> { if (value) {} }); }\n}\n",
        "value",
        &[],
        &[("Item.java", "class Item { static boolean value; }\n")],
    );
}

#[test]
fn lombok_generated_getter_results_keep_the_declared_field_type() {
    check_direct_callers(
        "import lombok.Getter;\nclass Item {\n int leaf() { return 1; }\n}\n@Getter class Box {\n private Item item;\n}\nclass Probe {\n int read(Box box) { return box.getItem().leaf(); }\n}\n",
        "leaf",
        &[("read", 9)],
    );
}

#[test]
fn unrelated_getter_annotations_and_explicit_overrides_cannot_invent_return_types() {
    check_direct_callers(
        "@interface Getter {}\nclass Item {\n public String toString() { return \"item\"; }\n}\n@Getter abstract class Box implements javax.swing.ComboBoxEditor {\n Item item;\n}\nclass Probe {\n String use(Box box) { return box.getItem().toString(); }\n}\n",
        "toString",
        &[],
    );
    for annotation in ["@Getter", "@lombok.Getter"] {
        check_direct_callers(
            &format!(
                "@interface Getter {{}}\nclass Item {{\n public String toString() {{ return \"item\"; }}\n}}\n{annotation} class Box {{\n Item item;\n Object getItem() {{ return null; }}\n}}\nclass Probe {{\n String use(Box box) {{ return box.getItem().toString(); }}\n}}\n"
            ),
            "toString",
            &[],
        );
    }
}

#[test]
fn implicit_canonical_constructor_does_not_borrow_an_explicit_record_overload() {
    check_direct_callers(
        "record Item(String value) {\n Item(int value) { this(String.valueOf(value)); }\n}\nclass Probe {\n Item canonical() { return new Item(\"x\"); }\n Item overloaded() { return new Item(1); }\n}\n",
        "Item",
        &[("overloaded", 6)],
    );
}

#[test]
fn constructor_delegation_and_references_have_callable_edges() {
    check_direct_callers(
        "class Item {\n Item(int value) {}\n}\nclass Child extends Item {\n Child() { super(1); }\n}\nclass Probe {\n java.util.function.IntFunction<Item> reference() { return Item::new; }\n}\n",
        "Item",
        &[("Child", 5), ("reference", 8)],
    );
}

#[test]
fn constructor_delegation_selects_exact_overload_edges() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Probe.java"),
        r#"import java.io.Serializable;
class Base {
 Base(int value) {}
 Base(String value) {}
 Base() { this(1); }
}
class Derived extends Base {
 Derived() { super("value"); }
}
class Option<T> implements Serializable { static <T> Option<T> empty() { return null; } }
interface Filter<T> {}
class OptionalFilter<T> {
 OptionalFilter(Filter<T> filter) {}
 OptionalFilter(Option<Filter<T>> filter) {}
 OptionalFilter() { this(Option.empty()); }
}
"#,
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &[
            "query",
            "SELECT source.line AS caller, target.line AS callee FROM symbol_edges e \
             JOIN symbols source ON source.id=e.source_id \
             JOIN symbols target ON target.id=e.target_id \
             WHERE ((source.line IN (5, 8) AND target.name='Base') \
                    OR (source.line=15 AND target.name='OptionalFilter')) AND target.kind='function' \
             ORDER BY caller, callee",
        ],
    );
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(
        report["rows"],
        serde_json::json!([
            {"caller": 5, "callee": 3},
            {"caller": 8, "callee": 4},
            {"caller": 15, "callee": 14},
        ])
    );
}

#[test]
fn name_only_call_tree_unions_overloads_without_resolving_the_graph_ambiguity() {
    check_direct_callers(
        "class Probe {\n int leaf(int value) { return value; }\n int leaf(String value) { return value.length(); }\n int use() { return leaf(1); }\n}\n",
        "leaf",
        &[("use", 4)],
    );
}

#[test]
fn inferred_local_and_foreach_receivers_keep_their_declared_project_type() {
    check_direct_callers(
        "class Item {\n int leaf() { return 1; }\n}\nclass Probe {\n Item make() { return new Item(); }\n int inferred() { var item = make(); return item.leaf(); }\n int loop(java.util.List<Item> items) { for (Item item : items) return item.leaf(); return 0; }\n}\n",
        "leaf",
        &[("inferred", 6), ("loop", 7)],
    );
}

#[test]
fn array_suffix_parameters_cannot_borrow_the_element_classes_method() {
    check_direct_callers(
        "class Item {\n public String toString() { return \"item\"; }\n}\nclass Probe {\n String use(Item values[]) { return values.toString(); }\n}\n",
        "toString",
        &[],
    );
}

#[test]
fn default_package_receivers_keep_declaration_identity_after_local_type_shadowing() {
    // A default-package qualified name is still a simple name. Reusing it at
    // the call site would bind the later local class instead of the parameter.
    check_direct_callers(
        r#"class Item {
 int leaf(){return 1;}
}
class Box<T> { T[] values; }
class Probe {
 int nominal(String value){return 0;} int nominal(Item value){
  class Item { int decoy(){return 2;} }
  return value.leaf();
 }
 int array(Item[] values){class Item {} return values[0].leaf();}
 int generic(Box<Item> box){class Item {} return box.values[0].leaf();}
 int shadow(){class Item { int decoy(){return 2;} } Item value=null; return value.leaf();}
 int unindexed(Item[] values){return values.leaf();}
}
"#,
        "leaf",
        &[("nominal", 6), ("array", 10), ("generic", 11)],
    );
}

#[test]
fn generic_array_results_preserve_subtype_arguments_and_return_dimensions() {
    check_direct_callers(
        r#"class Base {}
class Item extends Base {
 int leaf(){return 1;}
}
class Box<T extends Base> {
 T[] values;
 T[] get(){return null;}
 T trailing()[]{return null;}
}
class Relay<U extends Base> extends Box<U> {}
class Probe {
 int field(Relay<Item> b){return b.values[0].leaf();}
 int result(Relay<Item> b){return b.get()[0].leaf();}
 int trailing(Relay<Item> b){return b.trailing()[0].leaf();}
}
"#,
        "leaf",
        &[("field", 12), ("result", 13), ("trailing", 14)],
    );
}

#[test]
fn java_collection_elements_and_stream_lambda_parameters_bind_real_callers() {
    check_direct_callers(
        "import java.util.List;\nclass Item {\n int leaf() { return 1; }\n}\nrecord Box(List<Item> items) {}\nclass Probe {\n int indexed(Box box) { return box.items().get(0).leaf(); }\n void streamed(Box box) { box.items().stream().filter(item -> item.leaf() > 0).forEach(item -> item.leaf()); }\n}\n",
        "leaf",
        &[("indexed", 7), ("streamed", 8)],
    );
}

#[test]
fn a_project_collection_name_cannot_invent_a_library_element_type() {
    check_direct_callers(
        "class Item {\n public String toString() { return \"item\"; }\n}\nclass List<T> {\n Object get(int index) { return null; }\n}\nclass Probe {\n void use(List<Item> items) { items.get(0).toString(); }\n}\n",
        "toString",
        &[],
    );
}

#[test]
fn enum_array_streams_bind_inferred_lambda_receivers() {
    check_direct_callers(
        "import java.util.Arrays;\nenum Item {\n ONE;\n int leaf() { return 1; }\n}\nclass Probe {\n void use() { Arrays.stream(Item.values()).forEach(item -> item.leaf()); }\n}\n",
        "leaf",
        &[("use", 7)],
    );
}

#[test]
fn a_fresh_graph_retains_constructor_calls_from_field_initializers() {
    check_direct_callers(
        "class Item {\n Item() {}\n}\nclass Probe {\n final Item item = new Item();\n}\n",
        "Item",
        &[("item", 5)],
    );
}

#[test]
fn future_results_and_nested_fields_bind_their_source_declared_types() {
    check_direct_callers(
        "import java.util.concurrent.*;\nclass Item {\n int leaf() { return 1; }\n}\nclass Api {\n CompletableFuture<Item> fetch() { return CompletableFuture.completedFuture(new Item()); }\n Item item;\n}\nclass Probe {\n int future(Api api) { return api.fetch().join().leaf(); }\n int field(Api api) { return api.item.leaf(); }\n}\n",
        "leaf",
        &[("future", 10), ("field", 11)],
    );
}

#[test]
fn generic_record_results_bind_the_receiver_type_argument() {
    check_direct_callers(
        "class Item {\n int leaf() { return 1; }\n}\nrecord Pair<L,R>(L left, R right) {}\nclass Probe {\n int use(Pair<String,Item> pair) { return pair.right().leaf(); }\n}\n",
        "leaf",
        &[("use", 6)],
    );
}

#[test]
fn generic_method_result_projects_the_receivers_type_argument() {
    check_direct_callers(
        r#"import java.util.Optional;
record Item(int leaf) {}
class Box<T> {
 Optional<T> value() { return Optional.empty(); }
}
class Probe {
 int use(Box<Item> box) { return box.value().orElseThrow().leaf(); }
}
"#,
        "leaf",
        &[("use", 7)],
    );
}

#[test]
fn generic_record_returns_cannot_borrow_a_class_named_like_the_type_parameter() {
    check_direct_callers(
        "class T {\n public String toString() { return \"t\"; }\n}\nrecord Box<T>(T value) {}\nclass Probe {\n String use(Box<Object> box) { return box.value().toString(); }\n}\n",
        "toString",
        &[],
    );
}

#[test]
fn optional_future_map_and_inferred_loop_elements_keep_their_declared_types() {
    check_direct_callers(
        "import java.util.*;\nimport java.util.concurrent.*;\nclass Item {\n int leaf() { return 1; }\n}\nclass Probe {\n void optional(Optional<Item> value) { value.ifPresent(item -> item.leaf()); }\n void future(CompletableFuture<Item> value) { value.thenAccept(item -> item.leaf()); }\n void map(Map<String,Item> values) { values.values().forEach(item -> item.leaf()); }\n int loop(List<Item> values) { for (var item : values) return item.leaf(); return 0; }\n}\n",
        "leaf",
        &[("optional", 7), ("future", 8), ("map", 9), ("loop", 10)],
    );
}

#[test]
fn atomic_reference_get_returns_the_declared_element() {
    check_direct_callers(
        "import java.util.concurrent.atomic.*;\nclass Item {\n int leaf() { return 1; }\n}\nclass Probe {\n int use(AtomicReference<Item> value) { return value.get().leaf(); }\n}\n",
        "leaf",
        &[("use", 6)],
    );
}

#[test]
fn superclass_and_bounded_type_parameter_calls_keep_the_declared_member() {
    check_direct_callers(
        "class Item {\n int leaf() { return 1; }\n}\nclass Probe extends Item {\n int inherited() { return super.leaf(); }\n <T extends Item> int bounded(T item) { return item.leaf(); }\n}\n",
        "leaf",
        &[("inherited", 5), ("bounded", 6)],
    );
}

#[test]
fn future_callback_result_parameters_are_distinct_from_errors() {
    check_direct_callers(
        "import java.util.concurrent.CompletableFuture;\nclass Item {\n int leaf() { return 1; }\n}\nclass Probe {\n void use(CompletableFuture<Item> value) { value.whenComplete((item, error) -> item.leaf()); }\n void async(CompletableFuture<Item> value) { value.thenAcceptAsync(item -> item.leaf()); }\n}\n",
        "leaf",
        &[("use", 6), ("async", 7)],
    );
    check_direct_callers(
        "import java.util.concurrent.CompletableFuture;\nclass Item {\n public String toString() { return \"item\"; }\n}\nclass Probe {\n void use(CompletableFuture<Item> value) { value.whenComplete((item, error) -> error.toString()); }\n}\n",
        "toString",
        &[],
    );
}

#[test]
fn generic_results_from_class_literals_survive_unresolved_independent_arguments() {
    check_direct_callers(
        r#"import java.lang.reflect.Type;
record Checkpoint(String data) {}
interface Converter {
 <T> T fromPayload(outside.Payload payload, Class<T> valueClass, Type valueType);
}
class Probe {
 String read(Converter converter, outside.Payload payload) {
  var restored = converter.fromPayload(payload, Checkpoint.class, Checkpoint.class);
  return restored.data();
 }
}
"#,
        "data",
        &[("read", 7)],
    );
}

#[test]
fn enhanced_for_merges_wildcard_elements_across_collection_parents() {
    check_direct_callers_in_files(
        r#"package app;
import lib.Items;
class Response<T> {
 int defaults() { return 1; }
 static <T> int merge(Items<? extends Response<T>> responses) {
  int total = 0;
  for (var response : responses) {
   total += response.defaults();
  }
  return total;
 }
}
"#,
        "defaults",
        &[("merge", 5)],
        &[(
            "lib/Items.java",
            r#"package lib;
import java.util.Collection;
import java.util.List;
interface CollectionView<E> extends Collection<E> {}
public interface Items<E> extends CollectionView<E>, List<E> {}
"#,
        )],
    );
}

#[test]
fn bounded_unbound_method_reference_keeps_form_chain_type() {
    check_direct_callers(
        r#"interface Parameters {}
record Param(String value) implements Parameters {
 static Param make(String value) { return new Param(value); }
 static Param empty() { return new Param(""); }
}
interface Handler<T, P extends Parameters, R> { R apply(T target, P params); }
interface PostHandler<T, P extends Parameters> extends Handler<T, P, P> {}
class Form { Form decorate(boolean enabled, String message) { return this; } }
class Post<P extends Parameters> {
 Form form(P params) { return null; }
 Form form(String label, P params) { return null; }
}
class Page {
 static <T, P extends Parameters> Post<P> post(PostHandler<T, P> handler) { return null; }
}
class Probe {
 Param save(Param params) { return params; }
 Form use(Param value) {
  return Page.post(Probe::save).form(value).decorate(true, "active");
 }
 Form explicit(Param value) {
  return Page.<Probe, Param>post(Probe::save).form(value).decorate(true, "active");
 }
}
"#,
        "decorate",
        &[("use", 18), ("explicit", 21)],
    );
}

#[test]
fn enum_name_keeps_the_string_overload_receiver_type() {
    check_direct_callers(
        r#"enum State { ACTIVE }
record Operation(State state) {}
class Text { Text decorate(String... styles) { return this; } }
class Formatter {
 static Text text(String value) { return null; }
 static Object text(long value) { return null; }
}
class Probe {
 Text use(Operation operation) {
  return Formatter.text(operation.state().name()).decorate(
      switch (operation.state()) { case ACTIVE -> "active"; });
 }
}
"#,
        "decorate",
        &[("use", 9)],
    );
}

#[test]
fn nested_future_optional_and_map_entry_results_keep_element_types() {
    check_direct_callers(
        "import java.util.*;\nimport java.util.concurrent.*;\nclass Item {\n int leaf() { return 1; }\n}\nclass Probe {\n void future(CompletableFuture<List<Item>> value) { value.thenAccept(items -> items.forEach(item -> item.leaf())); }\n void optional(List<Item> items) { Optional.ofNullable(items).orElse(List.of()).stream().forEach(item -> item.leaf()); }\n void entries(Map<String,Item> items) { items.entrySet().stream().forEach(entry -> entry.getValue().leaf()); }\n int entry(Map.Entry<String,Item> item) { return item.getValue().leaf(); }\n}\n",
        "leaf",
        &[
            ("future", 7),
            ("optional", 8),
            ("entries", 9),
            ("entry", 10),
        ],
    );
}

#[test]
fn nested_collection_factories_preserve_lambda_element_types() {
    check_direct_callers(
        r#"import java.util.Collection;
import java.util.List;
interface Deferred<T> extends java.util.concurrent.Callable<T> { T call(); }
class Maybe<T> {
 static <T> Maybe<T> ofNullable(T value) { return null; }
 T getOrElse(T fallback) { return fallback; }
 T getOrElse(Deferred<T> fallback) { return fallback.call(); }
}
interface Mapping<T, R> extends java.util.function.Function<T, R> { R apply(T value); }
interface Values<E> extends Collection<E> { <R> List<R> map(Mapping<? super E, R> mapper); }
interface ListValues<E> extends Values<E>, List<E> {}
class CollectionsEx {
 static <E> Values<E> wrap(Collection<E> values) { return null; }
 static <E> ListValues<E> wrap(List<E> values) { return null; }
}
class Probe {
 List<Integer> reference(Result result) {
  return CollectionsEx.wrap(Maybe.ofNullable(result.items()).getOrElse(List::of))
      .map(item -> item.leaf());
 }
 List<Integer> value(Result result) {
  return CollectionsEx.wrap(Maybe.ofNullable(result.items()).getOrElse(List.of()))
      .map(item -> item.leaf());
 }
 record Item(int amount) { int leaf() { return amount; } }
 record Result(List<Item> items) {}
}
"#,
        "leaf",
        &[("reference", 17), ("value", 21)],
    );
}

#[test]
fn qualified_this_binds_calls_to_the_named_enclosing_instance() {
    check_direct_callers(
        r#"class Outer {
 int leaf(int key) { return key; }
 class Inner {
  int use(int key) { return Outer.this.leaf(key); }
 }
}
"#,
        "leaf",
        &[("use", 4)],
    );
}

#[test]
fn nested_same_line_calls_keep_the_results_of_each_overload() {
    let source = r#"class Open { int open() { return 1; } }
class Close { int close() { return 2; } }
record Left(Open payload) {}
record Right(Close payload) {}
class Table {
 Left get(String name, int index) { return null; }
 Right get(int key, int index) { return null; }
}
class Probe {
 int use(Table table) { return table.get("text", 0).payload().open() + table.get(7, 0).payload().close(); }
}
"#;
    check_direct_callers(source, "open", &[("use", 10)]);
    check_direct_callers(source, "close", &[("use", 10)]);
}

#[test]
fn same_line_calls_bind_each_receivers_own_overload_arguments() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Probe.java"),
        r#"class Left {
 int leaf(String value) { return 1; }
 int leaf(int value) { return 2; }
}
class Right {
 int leaf(String value) { return 3; }
 int leaf(int value) { return 4; }
}
class Probe {
 int use(Left left, Right right) { return left.leaf("text") + right.leaf(7); }
}
"#,
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &["--format", "json", "graph", "dependencies", "use"],
    );
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    let mut lines: Vec<_> = report["items"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|item| item["other"]["name"] == "leaf")
        .map(|item| item["other"]["line"].as_u64().unwrap())
        .collect();
    lines.sort_unstable();
    assert_eq!(lines, vec![2, 7]);
}

#[test]
fn same_line_chains_can_bind_when_every_expression_has_the_same_target() {
    check_direct_callers(
        "class Item {\n int leaf() { return 1; }\n}\nclass Box {\n Item first() { return null; }\n Item second() { return null; }\n}\nclass Probe {\n int use(Box box) { return box.first().leaf() + box.second().leaf(); }\n}\n",
        "leaf",
        &[("use", 9)],
    );
}

fn check_receiver(method: &str, expected_file: &str) {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("A.java"),
        "package fixture;\nclass A {\n    int leaf() { return 1; }\n}\n",
    )
    .unwrap();
    fs::write(
        project.path().join("B.java"),
        "package fixture;\nclass B {\n    int leaf() { return 2; }\n    int useA(A receiver) { return receiver.leaf(); }\n    int useB(B receiver) { return receiver.leaf(); }\n    A fieldReceiver;\n    int useField() { return fieldReceiver.leaf(); }\n    int useLocal() { A receiver = new A(); return receiver.leaf(); }\n}\n",
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(
        project.path(),
        cache.path(),
        &["--format", "json", "graph", "build"],
    );
    let output = run(
        project.path(),
        cache.path(),
        &["--format", "json", "graph", "dependencies", method],
    );
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(report["matched"].as_array().unwrap().len(), 1);
    let targets: Vec<_> = report["items"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|item| item["other"]["name"] == "leaf")
        .map(|item| {
            (
                item["other"]["path"].as_str().unwrap().to_owned(),
                item["other"]["line"].as_u64().unwrap(),
            )
        })
        .collect();
    assert_eq!(targets, vec![(expected_file.to_owned(), 3)]);
}

#[test]
fn parameter_receiver_does_not_borrow_the_callers_same_name_method() {
    check_receiver("fixture.B.useA", "A.java");
}

#[test]
fn parameter_receiver_can_select_the_callers_own_class() {
    check_receiver("fixture.B.useB", "B.java");
}

#[test]
fn field_receiver_uses_its_declared_type_instead_of_same_name_methods() {
    check_receiver("fixture.B.useField", "A.java");
}

#[test]
fn local_receiver_uses_its_declared_type_instead_of_same_name_methods() {
    check_receiver("fixture.B.useLocal", "A.java");
}

#[test]
fn bare_call_confidence_keeps_local_and_cross_file_inherited_edges_distinct() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Base.java"),
        "class Base {\n int inherited() { return 1; }\n}\n",
    )
    .unwrap();
    fs::write(
        project.path().join("Probe.java"),
        r#"class Probe extends Base {
 int leaf() { return 1; }
 int leaf(int value) { return value; }
 int left() { return leaf(); }
 int right() { return leaf(); }
 int entry() { return left() + right(); }
 int external() { return inherited(); }
 class Inner {
  int enclosing() { return leaf(); }
 }
}
"#,
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    for (seed, target, path, line, confidence) in [
        ("Probe.left", "leaf", "Probe.java", 2, "local"),
        ("Probe.Inner.enclosing", "leaf", "Probe.java", 2, "local"),
        ("Probe.external", "inherited", "Base.java", 2, "scoped"),
    ] {
        let output = run(
            project.path(),
            cache.path(),
            &["--format", "json", "graph", "dependencies", seed],
        );
        let report: Value = serde_json::from_slice(&output.stdout).unwrap();
        let rows = report["items"].as_array().unwrap();
        assert_eq!(rows.len(), 1, "{seed}");
        assert_eq!(rows[0]["other"]["name"], target);
        assert_eq!(rows[0]["other"]["path"], path);
        assert_eq!(rows[0]["other"]["line"], line);
        assert_eq!(rows[0]["confidence"], confidence, "{seed}");
    }
    for (start, end) in [("Probe.entry", "Probe.leaf"), ("Probe.leaf", "Probe.entry")] {
        for cap in ["0", "1", "3"] {
            let output = run(
                project.path(),
                cache.path(),
                &[
                    "--format",
                    "json",
                    "graph",
                    "path",
                    start,
                    end,
                    "--max-paths",
                    cap,
                ],
            );
            let report: Value = serde_json::from_slice(&output.stdout).unwrap();
            assert_eq!(report["shortest_paths"], 2);
            assert_eq!(report["pagination"]["total"], 2);
            let rows = report["items"].as_array().unwrap();
            assert_eq!(rows.len(), cap.parse::<usize>().unwrap().min(2));
            for row in rows {
                let hops = row.as_array().unwrap();
                assert_eq!(hops.len(), 3);
                assert_eq!(hops[0]["symbol"]["name"], "entry");
                assert_eq!(hops[0]["edge"], "local");
                assert_eq!(hops[1]["edge"], "local");
                assert_eq!(hops[2]["symbol"]["name"], "leaf");
                assert!(hops[2].get("edge").is_none());
            }
        }
    }
}

fn check_imported_receiver(imports: &str, declared: &str) {
    check_imported_receiver_arguments(imports, declared, "");
}

fn check_imported_receiver_arguments(imports: &str, declared: &str, arguments: &str) {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    for package in ["left", "right", "consumer"] {
        fs::create_dir(project.path().join(package)).unwrap();
        fs::write(
            project.path().join(package).join("A.java"),
            format!(
                "package {package};\npublic class A {{\n    public int leaf() {{ return 1; }}\n}}\n"
            ),
        )
        .unwrap();
    }
    fs::write(
        project.path().join("consumer/B.java"),
        format!("package consumer;\n{imports}\nclass B {{\n    int use({declared} receiver) {{ return receiver.leaf({arguments}); }}\n}}\n"),
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &[
            "--format",
            "json",
            "graph",
            "dependencies",
            "consumer.B.use",
        ],
    );
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    let targets: Vec<_> = report["items"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|item| item["other"]["name"] == "leaf")
        .map(|item| item["other"]["path"].as_str().unwrap())
        .collect();
    assert_eq!(targets, ["left/A.java"]);
}

#[test]
fn single_type_import_shadows_other_files_in_the_current_package() {
    check_imported_receiver("import left.A;", "A");
}

#[test]
fn fully_qualified_parameter_does_not_select_a_same_name_class() {
    check_imported_receiver("", "left.A");
}

#[test]
fn comments_are_not_method_arguments_for_overload_selection() {
    check_imported_receiver_arguments("import left.A;", "A", "/* no arguments */");
}

#[test]
fn fresh_java_call_tree_does_not_borrow_an_external_same_named_method() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Probe.java"),
        "package fixture;\nimport java.util.List;\nclass Probe {\n    int size() { return 1; }\n    int external(List<?> receiver) { return receiver.size(); }\n    int size(List<?> receiver) { return receiver.size(); }\n}\n",
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &["call-tree", "size", "--depth", "1"],
    );
    assert_eq!(
        String::from_utf8(output.stdout).unwrap(),
        "Call tree for 'size':\n  size\n"
    );
}

#[test]
fn fresh_java_call_tree_keeps_project_callers_and_filters_before_limits() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Probe.java"),
        "package fixture;\nimport java.util.List;\nclass Probe {\n    int size() { return 1; }\n    int external(List<?> receiver) { return receiver.size(); }\n    int internal() { return size(); }\n}\n",
    )
    .unwrap();
    fs::write(
        project.path().join("Entry.java"),
        "package fixture;\nclass Entry {\n    int use(Probe receiver) { return receiver.size(); }\n}\n",
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &[
            "call-tree",
            "size",
            "--depth",
            "1",
            "--limit",
            "1",
            "--in-file",
            "Probe.java",
        ],
    );
    assert_eq!(
        String::from_utf8(output.stdout).unwrap(),
        "Call tree for 'size':\n  size\n    ← internal (Probe.java:6)\n"
    );
}

#[test]
fn java_call_tree_keeps_syntax_fallback_for_missing_and_stale_graphs() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    let source =
        "class Probe {\n    int leaf() { return 1; }\n    int original() { return leaf(); }\n}\n";
    fs::write(project.path().join("Probe.java"), source).unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);

    for (build, caller) in [(false, "original"), (true, "original")] {
        if build {
            run(project.path(), cache.path(), &["graph", "build"]);
        }
        let status = run(
            project.path(),
            cache.path(),
            &["--format", "json", "graph", "status"],
        );
        let status: Value = serde_json::from_slice(&status.stdout).unwrap();
        assert_eq!(status["graph"]["built"], build);
        let output = run(
            project.path(),
            cache.path(),
            &["call-tree", "leaf", "--depth", "1"],
        );
        assert_eq!(
            String::from_utf8(output.stdout).unwrap(),
            format!("Call tree for 'leaf':\n  leaf\n    ← {caller} (Probe.java:3)\n")
        );
    }

    fs::write(
        project.path().join("Probe.java"),
        source.replace("original", "updatedCaller"),
    )
    .unwrap();
    run(project.path(), cache.path(), &["update"]);
    let status = run(
        project.path(),
        cache.path(),
        &["--format", "json", "graph", "status"],
    );
    let status: Value = serde_json::from_slice(&status.stdout).unwrap();
    assert_eq!(status["graph"]["stale"], true);
    let output = run(
        project.path(),
        cache.path(),
        &["call-tree", "leaf", "--depth", "1"],
    );
    assert_eq!(
        String::from_utf8(output.stdout).unwrap(),
        "Call tree for 'leaf':\n  leaf\n    ← updatedCaller (Probe.java:3)\n"
    );
}

#[test]
fn receiver_qualified_java_call_tree_survives_building_a_graph() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Probe.java"),
        "class Probe {\n int leaf() { return 1; }\n int run(Probe p) { return p.leaf(); }\n}\n",
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    for built in [false, true] {
        if built {
            run(project.path(), cache.path(), &["graph", "build"]);
        }
        let output = run(
            project.path(),
            cache.path(),
            &["call-tree", "p.leaf", "--depth", "1"],
        );
        assert_eq!(
            String::from_utf8(output.stdout).unwrap(),
            "Call tree for 'p.leaf':\n  p.leaf\n    ← run (Probe.java:3)\n",
            "receiver-qualified call tree changed with graph built={built}"
        );
        for (args, expected) in [
            (
                vec!["--depth", "2", "--limit", "1", "--in-file", "Probe.java"],
                "Call tree for 'p.leaf':\n  p.leaf\n    ← run (Probe.java:3)\n",
            ),
            (
                vec!["--in-file", "absent.java"],
                "Call tree for 'p.leaf':\n  p.leaf\n",
            ),
            (vec!["--limit", "0"], "Call tree for 'p.leaf':\n  p.leaf\n"),
        ] {
            let mut command = vec!["call-tree", "p.leaf"];
            command.extend(args);
            let output = run(project.path(), cache.path(), &command);
            assert_eq!(String::from_utf8(output.stdout).unwrap(), expected);
        }
    }
}

#[test]
fn recursive_java_call_through_a_chained_receiver_survives_graph_build() {
    check_direct_callers(
        "record Wrapper(Item item) {}\nclass Item {\n void update(Wrapper wrapper) { wrapper.item().update(wrapper); }\n}\n",
        "update",
        &[("update", 3)],
    );
}

#[test]
fn recursive_java_method_reference_keeps_the_declaring_method_as_a_caller() {
    check_direct_callers(
        "class Item {\n void update() { java.util.function.Consumer<Item> callback = Item::update; }\n}\n",
        "update",
        &[("update", 2)],
    );
}

#[test]
fn recursive_java_call_tree_survives_building_a_graph() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Probe.java"),
        "class Probe {\n int recursive() { return recursive(); }\n int recursive(int n) { return n; }\n int member() { return this.member(); }\n}\n",
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    for built in [false, true] {
        if built {
            run(project.path(), cache.path(), &["graph", "build"]);
        }
        let output = run(
            project.path(),
            cache.path(),
            &["call-tree", "recursive", "--depth", "2"],
        );
        assert_eq!(
            String::from_utf8(output.stdout).unwrap(),
            "Call tree for 'recursive':\n  recursive\n    ← recursive (Probe.java:2) (expanded above)\n",
            "recursive call tree changed with graph built={built}"
        );
        let output = run(
            project.path(),
            cache.path(),
            &["call-tree", "member", "--depth", "2"],
        );
        assert_eq!(
            String::from_utf8(output.stdout).unwrap(),
            "Call tree for 'member':\n  member\n    ← member (Probe.java:4) (expanded above)\n"
        );
        if built {
            // Navigation hides edges between matched seeds; inspect the
            // stored target against authored lines to distinguish overloads.
            let output = run(
                project.path(),
                cache.path(),
                &[
                    "query",
                    "SELECT source.line AS source_line, target.line AS target_line FROM symbol_edges e \
                     JOIN symbols source ON source.id=e.source_id \
                     JOIN symbols target ON target.id=e.target_id \
                     WHERE source.name='recursive' ORDER BY source.line, target.line",
                ],
            );
            let report: Value = serde_json::from_slice(&output.stdout).unwrap();
            assert_eq!(
                report["rows"],
                serde_json::json!([{"source_line": 2, "target_line": 2}])
            );
        }
    }
}

fn check_static_import_binding(import: &str, expected: &[&str]) {
    check_static_import_binding_declarations(import, expected, "");
}

fn check_static_import_binding_declarations(import: &str, expected: &[&str], declarations: &str) {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Decoy.java"),
        "package fixture;\nclass Decoy {\n static Object identity() { return null; }\n}\n",
    )
    .unwrap();
    fs::write(project.path().join("Probe.java"),
        format!("package fixture;\n{import}\nclass Probe {{\n Object library() {{ return identity(); }}\n{declarations}}}\n")).unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &[
            "--format",
            "json",
            "graph",
            "dependencies",
            "fixture.Probe.library",
        ],
    );
    let document: Value = serde_json::from_slice(&output.stdout).unwrap();
    let actual: Vec<_> = document["items"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|row| row["other"]["name"] == "identity")
        .map(|row| row["other"]["path"].as_str().unwrap())
        .collect();
    assert_eq!(actual, expected);
}

#[test]
fn external_single_static_import_does_not_borrow_a_project_function() {
    check_static_import_binding("import static java.util.function.Function.identity;", &[]);
}

#[test]
fn external_wildcard_static_import_does_not_borrow_a_project_function() {
    check_static_import_binding("import static java.util.function.Function.*;", &[]);
}

#[test]
fn project_static_import_keeps_the_real_project_function() {
    check_static_import_binding("import static fixture.Decoy.identity;", &["Decoy.java"]);
}

#[test]
fn project_wildcard_static_import_keeps_the_real_project_function() {
    check_static_import_binding("import static fixture.Decoy.*;", &["Decoy.java"]);
}

#[test]
fn own_member_shadows_an_external_static_import() {
    check_static_import_binding_declarations(
        "import static java.util.function.Function.identity;",
        &["Probe.java"],
        " static Object identity() { return null; }\n",
    );
}

fn check_bare_receiver_scope(same_file: bool, superclass: &str, expected: &[&str]) {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    let decoy = "class Decoy {\n String getName() { return \"project\"; }\n}\n";
    let probe = format!(
        "class Probe extends {superclass} {{\n String library() {{ return getName(); }}\n}}\n"
    );
    fs::write(
        project.path().join("Probe.java"),
        if same_file {
            format!("{decoy}{probe}")
        } else {
            probe
        },
    )
    .unwrap();
    if !same_file {
        fs::write(project.path().join("Decoy.java"), decoy).unwrap();
    }
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &["--format", "json", "graph", "dependencies", "Probe.library"],
    );
    let document: Value = serde_json::from_slice(&output.stdout).unwrap();
    let actual: Vec<_> = document["items"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|row| row["other"]["name"] == "getName")
        .map(|row| row["other"]["path"].as_str().unwrap())
        .collect();
    assert_eq!(actual, expected);
}

#[test]
fn bare_external_inherited_call_does_not_borrow_another_files_method() {
    check_bare_receiver_scope(false, "Thread", &[]);
}

#[test]
fn bare_external_inherited_call_does_not_borrow_a_sibling_class_method() {
    check_bare_receiver_scope(true, "Thread", &[]);
}

#[test]
fn bare_project_inherited_call_keeps_its_real_member() {
    check_bare_receiver_scope(false, "Decoy", &["Decoy.java"]);
}

fn check_bare_scope_source(source: &str, seed: &str, expected_line: u64) {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(project.path().join("Probe.java"), source).unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &["--format", "json", "graph", "dependencies", seed],
    );
    let document: Value = serde_json::from_slice(&output.stdout).unwrap();
    let actual: Vec<_> = document["items"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|row| row["other"]["name"] == "getName")
        .map(|row| {
            (
                row["other"]["path"].as_str().unwrap(),
                row["other"]["line"].as_u64().unwrap(),
            )
        })
        .collect();
    assert_eq!(actual, [("Probe.java", expected_line)]);
    let caller = seed.rsplit('.').next().unwrap();
    let line = source
        .lines()
        .position(|line| line.contains(&format!("{caller}(")))
        .unwrap()
        + 1;
    let output = run(
        project.path(),
        cache.path(),
        &["call-tree", "getName", "--depth", "1"],
    );
    let text = String::from_utf8(output.stdout).unwrap();
    assert!(
        text.lines()
            .any(|row| row == format!("    ← {caller} (Probe.java:{line})")),
        "Java accessor call-tree lost its real caller: {text}"
    );
}

#[test]
fn bare_call_keeps_its_enclosing_classes_member() {
    check_bare_scope_source(
        "class Outer {\n String getName() { return \"outer\"; }\n class Inner {\n  String library() { return getName(); }\n }\n}\n",
        "Outer.Inner.library",
        2,
    );
}

#[test]
fn bare_call_keeps_its_implicit_record_accessor() {
    check_bare_scope_source(
        "record Probe(String getName) {\n String library() { return getName(); }\n}\n",
        "Probe.library",
        1,
    );
}

#[test]
fn bare_call_keeps_its_explicit_record_accessor() {
    check_bare_scope_source(
        "record Probe(String getName) {\n public String getName() { return getName; }\n String library() { return getName(); }\n}\n",
        "Probe.library",
        2,
    );
}

#[test]
fn bare_call_keeps_implicit_record_accessor_beside_parameterized_overload() {
    check_bare_scope_source(
        "record Probe(String getName) {\n String getName(String suffix) { return getName + suffix; }\n String library() { return getName(); }\n}\n",
        "Probe.library",
        1,
    );
}

fn check_expression_receiver(source: &str, expected: &[&str]) {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Decoy.java"),
        "class Decoy {\n String getName() { return \"project\"; }\n}\n",
    )
    .unwrap();
    fs::write(project.path().join("Probe.java"), source).unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &["--format", "json", "graph", "dependencies", "Probe.use"],
    );
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    let actual: Vec<_> = report["items"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|row| row["other"]["name"] == "getName")
        .map(|row| row["other"]["path"].as_str().unwrap())
        .collect();
    assert_eq!(actual, expected);
}

#[test]
fn chained_external_call_does_not_borrow_a_project_method() {
    check_expression_receiver(
        "class Probe {\n String use() { return Thread.currentThread().getName(); }\n}\n",
        &[],
    );
}

#[test]
fn external_bound_method_reference_does_not_borrow_a_project_method() {
    check_expression_receiver(
        "class Probe {\n java.util.function.Supplier<String> use(Thread receiver) { return receiver::getName; }\n}\n",
        &[],
    );
}

#[test]
fn chained_project_factory_keeps_its_real_member() {
    check_expression_receiver(
        "class Probe {\n Decoy make() { return new Decoy(); }\n String use() { return make().getName(); }\n}\n",
        &["Decoy.java"],
    );
}

#[test]
fn chained_project_static_factory_keeps_its_real_member() {
    check_expression_receiver(
        "class Provider {\n static Decoy make() { return new Decoy(); }\n}\nclass Probe {\n String use() { return Provider.make().getName(); }\n}\n",
        &["Decoy.java"],
    );
}

#[test]
fn project_bound_method_reference_keeps_its_real_member() {
    check_expression_receiver(
        "class Probe {\n java.util.function.Supplier<String> use(Decoy receiver) { return receiver::getName; }\n}\n",
        &["Decoy.java"],
    );
}

#[test]
fn project_unbound_method_reference_keeps_its_real_member() {
    check_expression_receiver(
        "class Probe {\n java.util.function.Function<Decoy,String> use() { return Decoy::getName; }\n}\n",
        &["Decoy.java"],
    );
}

#[test]
fn typed_record_receiver_keeps_only_its_accessor_function() {
    check_bare_scope_source(
        "record Rec(String getName) {}\nclass Probe {\n String library(Rec receiver) { return receiver.getName(); }\n}\n",
        "Probe.library",
        1,
    );
}

#[test]
fn enclosing_instance_fields_bind_nested_method_and_constructor_calls() {
    check_direct_callers(
        r#"class Item {
 int leaf() { return 1; }
}
class Probe {
 Item value;
 class Nested {
  Nested() { value.leaf(); }
  int read() { return value.leaf(); }
 }
}
"#,
        "leaf",
        &[("Nested", 7), ("read", 8)],
    );
}

#[test]
fn declared_function_input_binds_a_bare_invocation_lambda() {
    check_direct_callers(
        r#"class Item {
 int leaf() { return 1; }
}
class Probe {
 Item transform(java.util.function.Function<Item,Item> operation) { return null; }
 Item read() { return transform(item -> { item.leaf(); return item; }); }
}
"#,
        "leaf",
        &[("read", 6)],
    );
}

#[test]
fn collectors_map_values_and_merge_inputs_keep_stream_element_types() {
    check_direct_callers(
        r#"import java.util.*;
import java.util.stream.*;
record Item(int key) { int leaf() { return 1; } }
class Probe {
 void collect(List<Item> items) {
  var values = items.stream().collect(Collectors.toMap(Item::key, item -> item));
  values.values().forEach(item -> item.leaf());
 }
 void merge(List<Item> items) {
  items.stream().collect(Collectors.toMap(Item::key, item -> item, (left, right) -> { left.leaf(); return right; }));
 }
}
"#,
        "leaf",
        &[("collect", 5), ("merge", 9)],
    );
}

#[test]
fn generated_getters_substitute_the_receivers_generic_argument() {
    check_direct_callers(
        r#"import lombok.Getter;
record Item(int leaf) {}
@Getter class Box<T> {
 T value;
}
class Probe {
 @Getter Box<Item> box;
 int read() { return getBox().getValue().leaf(); }
}
"#,
        "leaf",
        &[("read", 8)],
    );
}

#[test]
fn generic_factory_argument_disambiguates_var_initializer_result() {
    check_direct_callers(
        r#"record Item(int leaf) {}
record Envelope(Item item) {}
record Box<T>(T value) { static <T> Box<T> of(T value) { return new Box<>(value); } }
class Probe {
 Envelope create(Box<Integer> value) { return new Envelope(new Item(value.value())); }
 String create(int value) { return ""; }
 long create(long value) { return 0L; }
 int combine(int a, int b) { return a + b; }
 int read() {
  var result = create(Box.of(combine(1, 2)));
  return result.item().leaf();
 }
}
"#,
        "leaf",
        &[("read", 9)],
    );
}

#[test]
fn custom_flat_map_uses_its_declared_callback_parameter() {
    check_direct_callers(
        r#"import java.util.function.Function;
record Item(int leaf) {}
class Flow<T> {
 void flatMap(Function<T, Integer> callback) {}
}
class Probe {
 void read(Flow<Item> input) { input.flatMap(item -> item.leaf()); }
}
"#,
        "leaf",
        &[("read", 7)],
    );
}

#[test]
fn conditional_factory_results_keep_the_same_generic_callback_type() {
    check_direct_callers(
        r#"import java.util.function.Function;
record Item(int leaf) {}
class Flow<T> {
 static <T> Flow<T> of(T value) { return new Flow<>(); }
 static <T> Flow<T> empty() { return new Flow<>(); }
 <R> R project(Function<T, R> callback) { return null; }
 void filter(java.util.function.Predicate<? super T> predicate) {}
}
class Probe {
 void read(Flow<Object> input) {
  input.project(raw -> raw instanceof Item item ? Flow.of(item) : Flow.<Item>empty())
      .filter(value -> value.leaf() > 0);
 }
}
"#,
        "leaf",
        &[("read", 10)],
    );
}

#[test]
fn source_functional_interfaces_supply_generic_results_from_abstract_methods() {
    check_direct_callers(
        r#"record Item(int leaf) {}
interface Transform<A, B> { B apply(A value); }
class Option<T> {
 static <T> Option<T> of(T item) { return new Option<>(); }
 static <T> Option<T> empty() { return new Option<>(); }
 void filter(java.util.function.Predicate<? super T> predicate) {}
}
class Flow<T> {
 <R> Flow<R> transform(Transform<? super T, Option<R>> callback) { return null; }
 Option<T> toOption() { return null; }
}
class Probe {
 void read(Flow<Object> input) {
  input.transform(raw -> raw instanceof Item item ? Option.of(item) : Option.<Item>empty())
      .toOption().filter(value -> value.leaf() > 0);
 }
}
"#,
        "leaf",
        &[("read", 13)],
    );
}

#[test]
fn source_functional_interfaces_supply_generic_results_from_method_references() {
    check_direct_callers(
        r#"record Leaf(int value) {}
record Item(Leaf leaf) {}
interface Transform<A, B> { B apply(A value); }
class Flow<T> {
 <R> Flow<R> map(Transform<? super T, R> callback) { return null; }
 boolean contains(java.util.function.Predicate<? super T> test) { return false; }
}
class Probe {
 boolean read(Flow<Item> input) {
  return input.map(Item::leaf).contains(leaf -> leaf.value() > 0);
 }
}
"#,
        "value",
        &[("read", 9)],
    );
}

#[test]
fn parameterized_method_results_preserve_bounded_class_slots() {
    check_direct_callers(
        r#"class Base {}
record Leaf(int value) {}
class Item extends Base { Leaf leaf() { return null; } }
class Flow<T> {
 <R> Flow<R> map(java.util.function.Function<? super T, R> callback) { return null; }
 boolean contains(java.util.function.Predicate<? super T> test) { return false; }
}
class Producer<T extends Base> { Flow<T> load(long id) { return null; } }
class Probe {
 boolean read(Producer<Item> producer, long id) {
  return producer.load(id).map(Item::leaf).contains(leaf -> leaf.value() > 0);
 }
}
"#,
        "value",
        &[("read", 10)],
    );
}

#[test]
fn generic_overloads_preserve_callback_types_through_ancestor_projection() {
    check_direct_callers(
        r#"interface Base<T> {}
interface Narrow<T> extends Base<T> {}
interface Concrete<T> extends Narrow<T> {}
interface Sequence<T> extends Iterable<T> {}
class Hit { void action() {} }
class Wrong {}
class Library {
 <T> Sequence<T> select(Narrow<T> values) { return null; }
 <T> Sequence<Wrong> select(Base<T> values) { return null; }
}
class Probe {
 Concrete<Hit> values() { return null; }
 void caller(Library library) {
  library.select(values()).forEach(value -> value.action());
 }
}
"#,
        "action",
        &[("caller", 13)],
    );
}

#[test]
fn generic_callers_follow_collection_types_through_indexed_and_platform_ancestors() {
    check_direct_callers(
        r#"import java.util.Collection;
import java.util.List;
interface Source<T> extends List<T> {}
interface Items<T> extends Source<T> {}
interface Sequence<T> extends Iterable<T> {}
class Hit { void action() {} }
class Probe {
 Items<Hit> values() { return null; }
 <T> Sequence<T> select(Collection<T> values) { return null; }
 Sequence<Long> select(Long value) { return null; }
 void caller() {
  select(values()).forEach(value -> value.action());
 }
}
"#,
        "action",
        &[("caller", 11)],
    );
}

#[test]
fn sequenced_list_accessors_preserve_the_record_element_type() {
    check_direct_callers(
        r#"import java.util.List;
record Item(int leaf) {}
interface Items extends List<Item> {}
class Probe {
 int first(List<Item> values) { return values.getFirst().leaf(); }
 int last(Items values) { return values.getLast().leaf(); }
}
"#,
        "leaf",
        &[("first", 5), ("last", 6)],
    );
}

#[test]
fn generic_factory_selects_the_scalar_overload_for_a_produced_value() {
    check_direct_callers(
        r#"import java.util.Collection;
import java.util.function.Function;
interface Source {}
interface Item extends Source { int action(); }
interface Sequence<T> {
 static <E> Sequence<E> of(E value) { return null; }
 static <E> Sequence<E> of(E... values) { return null; }
 static <E> Sequence<E> of(Collection<E> values) { return null; }
 <E> Sequence<E> map(Function<? super T, ? extends E> mapper);
}
class Probe {
 Item item() { return null; }
 Sequence<Integer> caller() { return Sequence.of(item()).map(value -> value.action()); }
}
"#,
        "action",
        &[("caller", 13)],
    );
}

#[test]
fn equivalent_iterable_ancestors_preserve_wildcard_callback_receivers() {
    check_direct_callers(
        r#"import java.util.Collection;
import java.util.List;
interface Pair<K, V> { void action(); }
interface Source<T> extends Collection<T> {}
interface Sequence<K, V> extends Source<Pair<K, V>>, List<Pair<K, V>> {}
class Probe {
 void caller(Sequence<?, ?> input) { input.forEach(pair -> pair.action()); }
}
"#,
        "action",
        &[("caller", 7)],
    );
}

#[test]
fn unbound_method_reference_preserves_the_instantiated_receiver_in_its_result() {
    check_direct_callers(
        r#"import java.util.function.Function;
interface Maybe<T> {
 <R> Maybe<R> flatMap(Function<? super T, Maybe<R>> fn);
 <R> Maybe<R> map(Function<? super T, R> fn);
}
class Payload<T> { int action() { return 1; } }
class Source<T> { Maybe<Payload<T>> read() { return null; } }
class Probe {
 Maybe<Integer> caller(Maybe<Source<String>> input) {
  return input.flatMap(Source::read).map(value -> value.action());
 }
}
"#,
        "action",
        &[("caller", 9)],
    );
}

#[test]
fn iterator_factory_overloads_keep_the_callback_element() {
    check_direct_callers(
        r#"import java.util.Collection;
import java.util.Enumeration;
import java.util.Iterator;
import java.util.Optional;
record Item(int leaf) {}
class Flow<T> {
 static <T> Flow<T> from(Iterator<T> values) { return null; }
 static <T> Flow<T> from(Enumeration<T> values) { return null; }
 static <T> Flow<T> from(Collection<T> values) { return null; }
 static <T> Flow<T> from(Optional<T> values) { return null; }
 static <T> Flow<T> from(T[] values) { return null; }
 void filter(java.util.function.Predicate<? super T> test) {}
}
class Probe {
 void read(Iterator<Item> input) { Flow.from(input).filter(item -> item.leaf() > 0); }
}
"#,
        "leaf",
        &[("read", 15)],
    );
}

#[test]
fn enclosing_field_lookup_checks_inherited_shadowing() {
    let source = r#"class Item { int leaf() { return 1; } }
class Other { int shadowedLeaf() { return 2; } }
class EmptyBase {}
class ShadowBase { Other value; }
class Probe {
 Item value;
 class Nested extends EmptyBase {
  int read() { return value.leaf(); }
 }
 class Shadowed extends ShadowBase {
  int shadowed() { return value.shadowedLeaf(); }
 }
}
"#;
    check_direct_callers(source, "leaf", &[("read", 8)]);
    check_direct_callers(source, "shadowedLeaf", &[("shadowed", 11)]);
}

#[test]
fn enclosing_fields_cannot_cross_a_static_or_inherited_shadow_boundary() {
    for declaration in ["static class Nested", "class Nested extends LibraryBase"] {
        check_direct_callers(
            &format!(
                "class Item {{
 int leaf() {{ return 1; }}
}}
class Probe {{
 Item value;
 {declaration} {{
  int read() {{ return value.leaf(); }}
 }}
}}
"
            ),
            "leaf",
            &[],
        );
    }
}

#[test]
fn an_external_same_name_call_does_not_erase_a_resolved_project_call_on_the_same_line() {
    check_direct_callers(
        r#"import java.util.Optional;
class Item {
 boolean isEmpty() { return false; }
}
class Probe {
 boolean read(Optional<Item> value) { return value.isEmpty() || value.get().isEmpty(); }
}
"#,
        "isEmpty",
        &[("read", 6)],
    );
}

#[test]
fn switch_pattern_bindings_keep_the_record_receivers_type() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Probe {
 int read(Object value) { return switch (value) { case Item item -> item.leaf(); default -> 0; }; }
}
"#,
        "leaf",
        &[("read", 3)],
    );
}

#[test]
fn generated_getter_type_arguments_keep_their_declaring_nested_scope() {
    check_direct_callers_in_files(
        r#"class Probe {
 int read(Holder holder) { return holder.getBox().getValue().leaf(); }
}
"#,
        "leaf",
        &[("read", 2)],
        &[(
            "Holder.java",
            r#"import lombok.Getter;
@Getter class Box<T> { T value; }
@Getter class Holder {
 record Item(int leaf) {}
 Box<Item> box;
}
"#,
        )],
    );
}

#[test]
fn generic_collection_factory_beats_its_varargs_overload() {
    check_direct_callers(
        r#"import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
record Item(int leaf) {}
class Sequence<T> {
 static <E> Sequence<E> of(Collection<E> values) { return null; }
 static <E> Sequence<E> of(Sequence<E> values) { return values; }
 @SafeVarargs static <E> Sequence<E> of(E... values) { return null; }
 static Sequence<Integer> of(int value) { return null; }
 Sequence<T> filter(java.util.function.Predicate<? super T> predicate) { return this; }
 T first() { return null; }
}
class Probe {
 int fromMap(Map<String, Item> items) {
  return Sequence.of(items.values()).filter(item -> item.leaf() > 0).first().leaf();
 }
 int fromCollection(Collection<Item> items) {
  return Sequence.of(items).filter(item -> item.leaf() > 0).first().leaf();
 }
 int fromLinked(LinkedHashMap<String, Item> items) {
  return Sequence.of(items.values()).filter(item -> item.leaf() > 0).first().leaf();
 }
 int fromConcurrent(ConcurrentHashMap<String, Item> items) {
  return Sequence.of(items.values()).filter(item -> item.leaf() > 0).first().leaf();
 }
}
"#,
        "leaf",
        &[("fromMap", 15), ("fromCollection", 18), ("fromLinked", 21), ("fromConcurrent", 24)],
    );
}

#[test]
fn generic_callback_parameters_bind_to_sibling_invocation_arguments() {
    check_direct_callers(
        r#"import java.util.function.BiFunction;
record Item(int leaf) {}
class Binder<V> {
 <K, R> R bind(K key, BiFunction<? super K, ? super V, ? extends R> callback) { return null; }
}
class Probe {
 int read(Binder<String> binder, Item item) {
  return binder.bind(item, (key, value) -> key.leaf());
 }
 int typed(Binder<Item> binder, String key) {
  return binder.bind(key, (name, value) -> value.leaf());
 }
 private final Item saved = new Item(0);
 int field(Binder<String> binder) {
  return binder.bind(this.saved, (key, value) -> key.leaf());
 }
 Item load() { return saved; }
 int invocation(Binder<String> binder) {
  return binder.bind(load(), (key, value) -> key.leaf());
 }
}
record Page(Item saved) {
 int component(Binder<String> binder) {
  var result = binder.bind(saved, (key, value) -> key.leaf());
  return result;
 }
}
"#,
        "leaf",
        &[("read", 7), ("typed", 10), ("field", 14), ("invocation", 18), ("component", 23)],
    );
}

#[test]
fn generic_callback_parameters_follow_sibling_method_references() {
    check_direct_callers(
        r#"import java.util.function.Function;
record First() { Second convert() { return new Second(); } }
record Second() { Third finish() { return new Third(1); } }
record Third(int leaf) {}
class Probe {
 static <A,B,C,R> R bind(A value, Function<A,B> first, Function<B,C> second, Function<C,R> result) {
  return result.apply(second.apply(first.apply(value)));
 }
 First load() { return new First(); }
 int read() {
  return bind(load(), First::convert, Second::finish, value -> value.leaf());
 }
}
"#,
        "leaf",
        &[("read", 10)],
    );
}

#[test]
fn generic_callback_parameters_follow_parameterized_source_interface_returns() {
    check_direct_callers(
        r#"import java.util.function.Function;
record Box<T>(T value) {}
record Leaf(int leaf) {}
record First() { Box<Box<Leaf>> convert() { return null; } }
interface Transform<A, B> { Box<Box<B>> apply(A value); }
class Probe {
 static <A,B,R> R bind(A item, Transform<A,B> transform, Function<B,R> result) { return null; }
 int read(First item) {
  return bind(item, First::convert, value -> value.leaf());
 }
}
"#,
        "leaf",
        &[("read", 8)],
    );
}

#[test]
fn generic_method_references_bind_their_own_return_parameters() {
    check_direct_callers(
        r#"import java.util.function.Function;
record Box<T>(T value) {}
record Item(int leaf) {}
interface Transform<A, B> { Box<Box<B>> apply(A value); }
class Converter {
 <T> Box<Box<T>> transform(T value) { return new Box<>(new Box<>(value)); }
 <T> Box<Box<T>> transformBox(Box<T> value) { return new Box<>(value); }
 Box<Box<String>> transformBox(int value) { return null; }
}
class Probe {
 static <A,B,R> R bind(A item, Transform<A,B> transform, Function<B,R> result) { return null; }
 static <A,B,R> R nested(Box<A> item, Transform<Box<A>,B> transform, Function<B,R> result) { return null; }
 int read(Item item, Converter converter) {
  return bind(item, converter::transform, value -> value.leaf());
 }
 int boxed(Box<Item> item, Converter converter) {
  return nested(item, converter::transformBox, value -> value.leaf());
 }
}
"#,
        "leaf",
        &[("read", 13), ("boxed", 16)],
    );
}

#[test]
fn generic_callbacks_infer_through_unindexed_library_ancestors() {
    check_direct_callers(
        r#"import java.util.function.Function;
record Item(int leaf) {}
interface Named<T> extends Function<String, T> {}
interface Nested<T> extends Named<T> {}
class Probe {
 static <T> int bind(Function<String, T> produce, Function<T, Integer> use) { return 0; }
 int read(Nested<Item> produce) {
  return bind(produce, item -> item.leaf());
 }
}
"#,
        "leaf",
        &[("read", 7)],
    );
}

#[test]
fn project_if_present_uses_its_declared_consumer_input() {
    check_direct_callers(
        r#"import java.util.function.Consumer;
record Item(int leaf) {}
class Choice<T> {
 void ifPresent(Consumer<? super T> consumer) {}
 void ifPresentOrElse(Consumer<? super T> consumer, Runnable empty) {}
}
class Probe {
 void single(Choice<Item> choice) { choice.ifPresent(item -> item.leaf()); }
 void paired(Choice<Item> choice) { choice.ifPresentOrElse(item -> item.leaf(), () -> {}); }
}
"#,
        "leaf",
        &[("single", 8), ("paired", 9)],
    );
}

#[test]
fn diamond_receivers_infer_class_arguments_from_constructors() {
    check_direct_callers(
        r#"import java.util.function.Function;
record Item(int leaf) {}
record Holder<T>(T value) {}
class Choice<T> {
 Choice(Holder<T> value) {}
 void select(Function<T, Integer> callback) {}
}
class Probe {
 void read(Holder<Item> value) { new Choice<>(value).select(item -> item.leaf()); }
}
"#,
        "leaf",
        &[("read", 9)],
    );
}

#[test]
fn generic_search_result_flows_through_local_initializer() {
    check_direct_callers(
        r#"import java.util.Collection;
import java.util.function.Predicate;
record Item(int leaf) {}
class Search<T> {
 static <E> Search<E> from(Collection<E> values) { return null; }
 Result<T> find(Predicate<? super T> predicate) { return null; }
}
class Result<T> {
 T get() { return null; }
}
class Probe {
 int read(Collection<Item> items) {
   var item = Search.from(items.stream().toList()).find(value -> true).get();
   return item.leaf();
 }
}
"#,
        "leaf",
        &[("read", 12)],
    );
}

#[test]
fn generic_varargs_results_infer_from_an_array_argument() {
    check_direct_callers(
        r#"import java.util.function.Predicate;
enum Item { ONE; boolean leaf() { return true; } }
class Search<T> {
 static <E> Search<E> of(E... values) { return null; }
 static <E> Search<E> of(E value) { return null; }
 static <E> Search<E> of(java.util.Collection<E> values) { return null; }
 void filter(Predicate<? super T> predicate) {}
}
class Probe {
 void read() { Search.of(Item.values()).filter(item -> item.leaf()); }
}
"#,
        "leaf",
        &[("read", 10)],
    );
}

#[test]
fn generic_array_factory_infers_elements_from_a_nested_static_producer() {
    check_direct_callers(
        r#"import java.util.Collection;
import java.util.function.Consumer;
class Item { void leaf() {} }
class Holder {
 static class Producer { static Item[] elements() { return null; } }
}
class Sequence<T> {
 static <E> Sequence<E> of(E[] values) { return null; }
 static <E> Sequence<E> of(Collection<E> values) { return null; }
 static <E> Sequence<E> of(E value) { return null; }
 void forEach(Consumer<? super T> consumer) {}
}
class Probe {
 void read() { Sequence.of(Holder.Producer.elements()).forEach(value -> value.leaf()); }
}
"#,
        "leaf",
        &[("read", 14)],
    );
}

#[test]
fn diamond_callback_projects_the_parameter_of_a_super_constructor() {
    check_direct_callers(
        r#"import java.util.function.Function;
class Item { String leaf() { return ""; } }
interface Handler<T> {}
class Wrapper<T, R> implements Handler<T> {
 Wrapper(Function<T, R> callback) {}
}
class Parent { Parent(Handler<Item> handler) {} }
class Probe extends Parent {
 Probe() { super(new Wrapper<>(item -> item.leaf())); }
}
"#,
        "leaf",
        &[("Probe", 9)],
    );
}

#[test]
fn generic_overloads_use_invariant_input_slots_to_reject_a_final_class() {
    check_direct_callers(
        r#"import external.Key;
import java.util.function.Function;
class Product { void leaf() {} }
final class Item extends Product {}
class Carrier<K, V> {}
class Factory {
 static <K, V extends Product> V create(Carrier<K, V> carrier, V value, Function<V, V> f) { return value; }
 static <K, V extends Product> V create(Carrier<K, V> carrier, K key, Function<V, V> f) { return null; }
}
class Probe {
 void read(Carrier<Key, Item> carrier, Key key) {
   Factory.create(carrier, key, item -> item).leaf();
 }
 void callback(Carrier<Key, Item> carrier, Key key) {
   Factory.create(carrier, key, item -> { item.leaf(); return item; });
 }
}
"#,
        "leaf",
        &[("read", 11), ("callback", 14)],
    );
}

#[test]
fn explicitly_imported_enum_constant_receivers_create_graph_edges() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::write(
        project.path().join("Mode.java"),
        "package fixture; public enum Mode { ENABLED; public int leaf() { return 1; } }",
    )
    .unwrap();
    fs::write(
        project.path().join("Probe.java"),
        "package consumer; import static fixture.Mode.ENABLED; class Probe { int read() { return ENABLED.leaf(); } }",
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &["--format", "json", "graph", "dependencies", "Probe.read"],
    );
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    let edges = report["items"].as_array().unwrap();
    assert_eq!(edges.len(), 1);
    assert_eq!(edges[0]["other"]["name"], "leaf");
    assert_eq!(edges[0]["other"]["path"], "Mode.java");
    assert_eq!(edges[0]["confidence"], "scoped");
}

#[test]
fn enhanced_for_infers_elements_through_iterable_parents() {
    check_direct_callers(
        r#"import java.util.Iterator;
record Item(int leaf) {}
class Batch<T> implements Iterable<T> {
 public Iterator<T> iterator() { return null; }
}
class Probe {
 int read(Batch<Item> values) {
   for (var item : values) return item.leaf();
   return 0;
 }
}
"#,
        "leaf",
        &[("read", 7)],
    );
}

#[test]
fn iterator_callbacks_keep_the_element_type_through_source_subtypes() {
    check_direct_callers(
        r#"import java.util.*;
record Item(int leaf) {}
interface Items<T> extends Iterator<T> {}
class Unrelated<T> {}
class Probe {
 void direct(List<Item> items) { items.iterator().forEachRemaining(item -> item.leaf()); }
 void inherited(Items<Item> items) { items.forEachRemaining(item -> item.leaf()); }
 void wrong(Unrelated<Item> items) { items.forEachRemaining(item -> item.leaf()); }
 void split(Spliterator<Item> items) { items.forEachRemaining(item -> item.leaf()); }
}
"#,
        "leaf",
        &[("direct", 6), ("inherited", 7), ("split", 9)],
    );
}

#[test]
fn enclosing_constructor_types_a_lambda_in_a_generic_factory() {
    check_direct_callers(
        r#"import java.util.function.UnaryOperator;
record Item(int leaf) {}
class Box<T> {
 static <T> Box<T> of(T value) { return null; }
}
class Wrapper { Wrapper(Box<UnaryOperator<Item>> callback) {} }
record RecordWrapper(Box<UnaryOperator<Item>> callback) {}
class Probe {
 void read() { new Wrapper(Box.of(item -> { item.leaf(); return item; })); }
 void record() { new RecordWrapper(Box.of(item -> { item.leaf(); return item; })); }
}
"#,
        "leaf",
        &[("read", 9), ("record", 10)],
    );
}

#[test]
fn scalar_generic_factory_uses_a_class_literal_argument() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Factory {
 static <T> T load(Class<T> type) { return null; }
 static <T> T verify(T value) { return value; }
}
class Probe {
 int read() {
  var value = Factory.load(Item.class);
  return Factory.verify(value).leaf();
 }
}
"#,
        "leaf",
        &[("read", 7)],
    );
}

#[test]
fn generic_factory_results_keep_boxed_primitive_arguments() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Other {}
class Box<T> {
 static <T> Box<T> of(T value) { return null; }
 static <T> T scalar(T value) { return value; }
 T get() { return null; }
}
class Probe {
 Item make(Long value) { return new Item(0); }
 Other make(String value) { return new Other(); }
 int primitive() { return make(Box.of(1L).get()).leaf(); }
 int boxed(Long value) { return make(Box.of(value).get()).leaf(); }
 int scalar() { return make(Box.scalar(1L)).leaf(); }
}
"#,
        "leaf",
        &[("primitive", 11), ("boxed", 12), ("scalar", 13)],
    );
}

#[test]
fn reflective_constructor_instances_keep_their_declared_type() {
    check_direct_callers(
        r#"import java.lang.reflect.Constructor;
record Item(int leaf) {}
class Probe {
 int direct(Constructor<Item> constructor) throws ReflectiveOperationException {
  var value = constructor.newInstance(1);
  return value.leaf();
 }
 int chained(Class<Item> kind) throws ReflectiveOperationException {
  var value = kind.getDeclaredConstructor(int.class).newInstance(1);
  return value.leaf();
 }
 int captured(Class<? extends Item> kind) throws ReflectiveOperationException {
  var value = kind.getDeclaredConstructor(int.class).newInstance(1);
  return value.leaf();
 }
 int restricted(Class<?> kind) throws ReflectiveOperationException {
  var narrowed = kind.asSubclass(Item.class);
  return narrowed.getDeclaredConstructor(int.class).newInstance(1).leaf();
 }
 int dynamic(String binaryName) throws ReflectiveOperationException {
  var narrowed = Class.forName(binaryName, false, Item.class.getClassLoader()).asSubclass(Item.class);
  return narrowed.getDeclaredConstructor(int.class).newInstance(1).leaf();
 }
}
"#,
        "leaf",
        &[("direct", 4), ("chained", 8), ("captured", 12), ("restricted", 16), ("dynamic", 20)],
    );
}

#[test]
fn applying_jdk_functions_keeps_the_declared_result_type() {
    check_direct_callers(
        r#"import java.util.function.BinaryOperator;
import java.util.function.BiFunction;
import java.util.function.Function;
import java.util.function.UnaryOperator;
record Item(int leaf) {}
class Probe {
 int unary(UnaryOperator<Item> operation, Item item) { return operation.apply(item).leaf(); }
 int binary(BinaryOperator<Item> operation, Item item) { return operation.apply(item, item).leaf(); }
 int single(Function<String, Item> operation) { return operation.apply("key").leaf(); }
 int pair(BiFunction<String, Integer, Item> operation) { return operation.apply("key", 1).leaf(); }
}
"#,
        "leaf",
        &[("unary", 7), ("binary", 8), ("single", 9), ("pair", 10)],
    );
}

#[test]
fn compute_if_absent_keeps_the_declared_map_value_type() {
    check_direct_callers(
        r#"import java.util.Map;
record Item(int leaf) {}
interface Items<K, V> extends Map<K, V> {}
class Probe {
 int direct(Map<String, Item> items) {
  return items.computeIfAbsent("key", key -> new Item(0)).leaf();
 }
 int inherited(Items<String, Item> items) {
  return items.computeIfAbsent("key", key -> new Item(0)).leaf();
 }
}
"#,
        "leaf",
        &[("direct", 5), ("inherited", 8)],
    );
}

#[test]
fn map_for_each_keeps_key_and_value_callback_types_distinct() {
    check_direct_callers(
        r#"import java.util.Map;
record Item(int leaf) {}
class Probe {
 void read(Map<String,Item> items) { items.forEach((key, value) -> value.leaf()); }
 void wrong(Map<Item,String> items) { items.forEach((key, value) -> value.leaf()); }
}
"#,
        "leaf",
        &[("read", 4)],
    );
}

#[test]
fn future_stream_collectors_keep_mapped_value_types_in_map_callbacks() {
    check_direct_callers(
        r#"import java.util.*;
import java.util.concurrent.*;
import java.util.stream.*;
record Item(int leaf) {}
record Input(Item item) {}
class Probe {
 CompletableFuture<List<Input>> load() { return null; }
 void read() {
  load().thenApply(inputs -> {
   var values = inputs.stream().collect(Collectors.toMap(input -> new Item(0), Input::item));
   values.forEach((key, value) -> value.leaf());
   return values;
  });
 }
}
"#,
        "leaf",
        &[("read", 8)],
    );
}

#[test]
fn static_nested_classes_can_use_enclosing_static_field_receivers() {
    check_direct_callers(
        r#"record Item(int leaf) {}
class Outer {
 static Item shared;
 Item instance;
 static class Nested {
  int read() { return shared.leaf(); }
  int invalid() { return instance.leaf(); }
 }
 static class Inherited implements Unindexed {
  int uncertain() { return shared.leaf(); }
 }
}
"#,
        "leaf",
        &[("read", 6)],
    );
}

#[test]
fn super_in_an_enum_constant_body_resolves_to_the_declaring_enum() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Flavor.java"),
        r#"class Parent {
 int score() { return 1; }
}
enum Flavor {
 SPECIAL {
  @Override int score() { return super.score(); }
  class Nested extends Parent {
   int nested() { return super.score(); }
  }
 };
 int score() { return 2; }
}
"#,
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &[
            "query",
            "SELECT source.line AS caller, target.line AS callee FROM symbol_edges e \
             JOIN symbols source ON source.id=e.source_id \
             JOIN symbols target ON target.id=e.target_id \
             WHERE target.name='score' AND source.line IN (6, 8) ORDER BY caller, callee",
        ],
    );
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(
        report["rows"],
        serde_json::json!([{"caller": 6, "callee": 11}, {"caller": 8, "callee": 2}])
    );
}

#[test]
fn generic_class_overloads_use_the_known_superclass_chain() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Probe.java"),
        r#"abstract class Option<T> {}
abstract class Base {}
abstract class Child extends Base implements Unindexed {}
class Probe {
 static int diff(Option<Base> value, Base next) { return 1; }
 static int diff(Base value, Base next) { return 2; }
 int typed(Child value, Child next) { return diff(value, next); }
 int casted(Object value, Object next) { return diff((Child) value, (Child) next); }
}
"#,
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &[
            "query",
            "SELECT source.name AS caller, target.line AS callee FROM symbol_edges e \
             JOIN symbols source ON source.id=e.source_id \
             JOIN symbols target ON target.id=e.target_id \
             WHERE target.name='diff' ORDER BY caller, callee",
        ],
    );
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(
        report["rows"],
        serde_json::json!([{"caller": "casted", "callee": 6}, {"caller": "typed", "callee": 6}])
    );
}

#[test]
fn generic_iterable_subtype_selects_only_the_iterable_overload() {
    let artifacts = Path::new(env!("CARGO_MANIFEST_DIR")).join(".artifacts/tests");
    fs::create_dir_all(&artifacts).unwrap();
    let project = tempfile::tempdir_in(&artifacts).unwrap();
    let cache = tempfile::tempdir_in(&artifacts).unwrap();
    fs::create_dir(project.path().join(".git")).unwrap();
    fs::write(
        project.path().join("Probe.java"),
        r#"import java.util.Iterator;
import java.util.stream.Stream;
interface BaseRows<T> {}
interface Rows<T> extends BaseRows<T>, Iterable<T> {}
class Builder<T> {
 int build(Iterable<T> rows) { return 1; }
 int build(Iterator<T> rows) { return 2; }
 int build(Stream<T> rows) { return 3; }
}
class Probe {
 int insert(Builder<String> b, Rows<String> rows) { return b.build(rows); }
}
"#,
    )
    .unwrap();
    run(project.path(), cache.path(), &["rebuild", "--force"]);
    run(project.path(), cache.path(), &["graph", "build"]);
    let output = run(
        project.path(),
        cache.path(),
        &[
            "query",
            "SELECT target.line AS callee FROM symbol_edges e \
             JOIN symbols source ON source.id=e.source_id \
             JOIN symbols target ON target.id=e.target_id \
             WHERE source.name='insert' AND target.name='build' ORDER BY callee",
        ],
    );
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(report["rows"], serde_json::json!([{"callee": 6}]));
}

#[test]
fn generic_builder_chains_keep_void_as_a_reference_type_argument() {
    check_direct_callers(
        r#"import java.util.function.Supplier;
class Processor<R, S> {
    static <T> Builder<Void, T> get(Class<T> type) { return new Builder<>(); }
    static class Builder<R, S> {
        Builder<R, S> headers(Supplier<String> provider) { return this; }
        Processor<R, S> finish() { return new Processor<>(); }
    }
}
class Probe {
    static class Reply {}
    Processor<Void, Reply> read() {
        return Processor.get(Reply.class).headers(() -> "header").finish();
    }
}
"#,
        "finish",
        &[("read", 11)],
    );
}

#[test]
fn objects_require_non_null_keeps_the_argument_receiver_type() {
    check_direct_callers(
        r#"import java.util.Objects;
record Item(int leaf) {}
class Probe {
 int plain(Item item) { return Objects.requireNonNull(item).leaf(); }
 int message(Item item) { return Objects.requireNonNull(item, "missing").leaf(); }
 int supplier(Item item) { return Objects.requireNonNull(item, () -> "missing").leaf(); }
}
"#,
        "leaf",
        &[("plain", 4), ("message", 5), ("supplier", 6)],
    );
}

#[test]
fn primitive_stream_mappers_keep_the_reference_element_type() {
    check_direct_callers(
        r#"import java.util.List;
record Item(int leaf) {}
class Probe {
 int ints(List<Item> items) { return items.stream().mapToInt(item -> item.leaf()).sum(); }
 long longs(List<Item> items) { return items.stream().mapToLong(item -> item.leaf()).sum(); }
 double doubles(List<Item> items) { return items.stream().mapToDouble(item -> item.leaf()).sum(); }
}
"#,
        "leaf",
        &[("ints", 4), ("longs", 5), ("doubles", 6)],
    );
}

#[test]
fn nested_callback_input_infers_its_generic_argument_from_a_sibling() {
    check_direct_callers(
        r#"import java.util.Optional;
import java.util.function.Function;
record Item(int leaf) {}
class Box<T> {}
class Probe {
 static <T> void update(Box<T> box, Function<Optional<T>, Integer> action) {}
 void read(Box<Item> box) {
  update(box, current -> current.map(item -> item.leaf()).orElse(0));
 }
 void wrong(Box<String> box) {
  update(box, current -> current.map(item -> item.leaf()).orElse(0));
 }
}
"#,
        "leaf",
        &[("read", 7)],
    );
}

#[test]
fn map_collector_static_factory_references_keep_the_returned_record_type() {
    check_direct_callers(
        r#"import java.util.*;
import java.util.stream.*;
record Input(int key) {}
record Item(int leaf) {
 static Item from(Input input) { return new Item(input.key()); }
}
class Probe {
 void read(List<Input> inputs) {
  var values = inputs.stream().collect(Collectors.toMap(Input::key, Item::from));
  values.forEach((key, value) -> value.leaf());
 }
}
"#,
        "leaf",
        &[("read", 8)],
    );
}
