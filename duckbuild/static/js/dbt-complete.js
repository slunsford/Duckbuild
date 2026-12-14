// What the last word of a dbt command could be, for the palette's `!` mode: subcommands, their options, and what
// --select and --exclude take, from the environment's names (selection.py). dbtComplete takes the words after `dbt`, the
// last one unfinished or empty, and returns what it could be, each as [word, hint], and whether it's unfinished, so
// Enter finishes it before it runs anything.
(() => {
  const COMMANDS = {
    build: "Build models, seeds, snapshots and tests",
    run: "Run models",
    test: "Test models",
    seed: "Load seeds",
    snapshot: "Run snapshots",
    source: "Check source freshness",
    compile: "Compile models",
    show: "Preview a model’s rows",
    ls: "List what’s selected",
    clone: "Clone models",
    "run-operation": "Run a macro",
    docs: "Generate docs",
    deps: "Install packages",
    parse: "Parse the project",
  };
  const VERBS = { source: ["freshness"], docs: ["generate"] };

  // Each option: what it does, the commands that take it, its short form, and its values: "select" for selectors, a key of
  // the names, a list, or "any" for one that can't be suggested.
  const BUILDS = ["build", "run", "seed", "snapshot"];
  const SELECTS = [...BUILDS, "test", "source", "compile", "show", "ls", "clone"];
  const TYPED = ["build", "test", "compile", "show", "ls"];
  const TYPES = ["model", "test", "seed", "snapshot", "source", "unit_test", "exposure", "metric", "semantic_model", "saved_query"];
  const OPTIONS = {
    "--select": { hint: "Only these", on: SELECTS, short: "-s", takes: "select" },
    "--exclude": { hint: "All but these", on: SELECTS, takes: "select" },
    "--selector": { hint: "A selector from selectors.yml", on: SELECTS, takes: "selectors" },
    "--full-refresh": { hint: "Rebuild incremental models from scratch", on: ["build", "run", "seed", "compile", "clone"], short: "-f" },
    "--resource-type": { hint: "Only these types", on: TYPED, takes: TYPES, many: true },
    "--exclude-resource-type": { hint: "All but these types", on: TYPED, takes: TYPES, many: true },
    "--indirect-selection": { hint: "Which tests come along", on: ["build", "test", "ls"], takes: ["eager", "cautious", "buildable", "empty"] },
    "--store-failures": { hint: "Keep the rows tests fail on", on: ["build", "test"] },
    "--event-time-start": { hint: "Microbatches from this time", on: ["build", "run"], takes: "any" },
    "--event-time-end": { hint: "Microbatches up to this time", on: ["build", "run"], takes: "any" },
    "--inline": { hint: "A query to use instead of a model", on: ["show", "compile"], takes: "any" },
    "--limit": { hint: "How many rows", on: ["show"], takes: "any" },
    "--output": { hint: "How to write it out", on: ["show", "ls"], takes: "any" },
    "--args": { hint: "The macro’s arguments, as YAML", on: ["run-operation"], takes: "any" },
    "--vars": { hint: "Variables, as YAML", on: Object.keys(COMMANDS), takes: "any" },
    "--threads": { hint: "How many models at once", on: [...SELECTS, "run-operation"], takes: "any" },
    "--quiet": { hint: "Log only errors", on: Object.keys(COMMANDS), short: "-q" },
    "--debug": { hint: "Log everything", on: Object.keys(COMMANDS), short: "-d" },
  };
  const optionOf = (word) =>
    OPTIONS[word] ?? Object.values(OPTIONS).find((option) => option.short === word);

  // Selector methods, with their values.
  const STATES = ["modified", "new", "old", "unmodified", "modified.body", "modified.configs", "modified.relation", "modified.macros", "modified.contract"];
  const METHODS = {
    tag: "tags",
    source: "sources",
    state: STATES,
    "config.materialized": "materialized",
    resource_type: TYPES,
    path: "paths",
    fqn: "fqns",
    package: "packages",
    group: "groups",
    exposure: "exposures",
    metric: "metrics",
    test_type: ["generic", "singular", "unit"],
    access: ["public", "protected", "private"],
  };
  const KINDS = { model: "Model", seed: "Seed", snapshot: "Snapshot", test: "Test" };

  // The names with the folders above them: `staging`, `staging.hubspot` and `models/staging`. Worked out once for each.
  const worked = new WeakMap();
  const indexed = (names) => {
    if (worked.has(names)) return worked.get(names);
    const trees = { fqns: new Map(), paths: new Map() };
    const grow = (tree, whole, mark, kind) => {
      const parts = whole.split(mark);
      for (let i = 1; i < parts.length; i++) {
        const folder = parts.slice(0, i).join(mark);
        if (!tree.has(folder)) tree.set(folder, "Folder");
      }
      tree.set(whole, kind);
    };
    const nodes = names.nodes ?? [];
    for (const node of nodes) {
      grow(trees.fqns, node.fqn, ".", KINDS[node.kind]);
      if (node.path) grow(trees.paths, node.path, "/", KINDS[node.kind]);
    }
    const index = { ...names, ...trees, nodes: new Map(nodes.map((node) => [node.name, KINDS[node.kind]])) };
    worked.set(names, index);
    return index;
  };

  // Those that match, best first: from the start of the name, then of a part of it, then anywhere in it.
  const matching = (entries, typed) => {
    const q = typed.toLowerCase();
    const rank = (text) => {
      const t = text.toLowerCase();
      if (t.startsWith(q)) return 0;
      if (t.split(/[./:]|__/).some((part) => part.startsWith(q))) return 1;
      return t.includes(q) ? 2 : 3;
    };
    return entries.map((entry) => [rank(entry[0]), entry]).filter(([r]) => r < 3)
      .sort((a, b) => a[0] - b[0]).map(([, entry]) => entry);
  };
  // What's directly in the folder being typed, as a shell completes a path.
  const inside = (tree, typed, mark) => {
    const folder = typed.slice(0, typed.lastIndexOf(mark) + 1);
    return [...tree].filter(([whole]) =>
      whole.startsWith(folder) && !whole.slice(folder.length).includes(mark)
      && whole.toLowerCase().startsWith(typed.toLowerCase()));
  };
  const valuesOf = (takes, names) => {
    const values = Array.isArray(takes) ? takes : names[takes] ?? [];
    return values instanceof Map ? [...values] : values.map((value) => [value, ""]);
  };

  // One selector: `+` or `@` before it, its name or a method's value, and `+` after it. Commas join several, all of which
  // a node has to match.
  const selector = (word, names) => {
    const [, before, typed] = word.match(/^((?:.*,)?(?:@|\d*\+)?)(.*)$/);
    // Finished, a pattern, or quoted: there's nothing to add.
    if (/\+\d*$|[*?["']/.test(typed)) return { found: [], unfinished: false };
    const [, method, value] = typed.match(/^([a-z_]+(?:\.[a-z_]+)?):(.*)$/) ?? [];
    let found;
    let lead = before;
    let valid;
    if (method) {
      lead += `${method}:`;
      const takes = METHODS[method];
      const mark = { paths: "/", fqns: "." }[takes];
      const all = takes ? valuesOf(takes, names) : [];
      // A source's tables all come with `source:shop`.
      const options = takes === "sources"
        ? [...new Set((names.sources ?? []).map((s) => s.split(".")[0]))].map((s) => [s, "Source"]).concat(all)
        : all;
      found = mark ? inside(names[takes], value, mark) : matching(options, value);
      valid = options.some(([option]) => option === value);
    } else if (typed.includes("/")) {
      found = inside(names.paths, typed, "/");
      valid = names.paths.has(typed);
    } else if (typed.includes(".")) {
      found = inside(names.fqns, typed, ".");
      valid = names.fqns.has(typed);
    } else {
      const folders = [...names.fqns].filter(([, kind]) => kind === "Folder");
      const roots = [...names.paths].filter(([path, kind]) => kind === "Folder" && !path.includes("/"));
      // Only methods with something to choose: no `tag:` in a project without tags.
      const methods = Object.entries(METHODS).filter(([, takes]) => valuesOf(takes, names).length).map(([name]) => [`${name}:`, "Method"]);
      const sources = typed ? (names.sources ?? []).map((name) => [`source:${name}`, "Source"]) : [];
      found = [
        ...matching(typed ? folders : folders.filter(([name]) => !name.includes(".")), typed),
        ...matching([...names.nodes], typed),
        ...roots.filter(([path]) => path.startsWith(typed)).map(([path, kind]) => [`${path}/`, kind]),
        ...methods.filter(([name]) => name.startsWith(typed)),
        ...matching(sources, typed),
      ];
      // A name that starts with what's typed comes before a folder that only has it inside.
      if (typed) found = matching(found, typed);
      valid = names.nodes.has(typed) || names.fqns.has(typed);
    }
    const whole = method ? value : typed;
    found = found.filter(([name]) => name !== whole).map(([name, hint]) => [lead + name, hint]);
    if (valid) {
      found.unshift([`${word}+`, "And what’s downstream"]);
      if (!/(@|\+)$/.test(before)) {
        const at = before.length;
        found.splice(1, 0, [`${word.slice(0, at)}+${word.slice(at)}`, "And what’s upstream"]);
        // Typing on towards a longer path goes through what's in the folder.
        const mark = whole.includes("/") ? "/" : ".";
        const tree = mark === "/" ? names.paths : names.fqns;
        if (!method && tree.get(whole) === "Folder") {
          const within = inside(tree, whole + mark, mark).map(([name, hint]) => [lead + name, hint]);
          found = [...found.slice(0, 2), ...within, ...found.slice(2).filter(([w]) => !within.some(([x]) => x === w))];
        }
      }
    }
    return { found, unfinished: !valid && typed !== "" && found.length > 0 };
  };

  const commands = (typed) => {
    const found = Object.entries(COMMANDS).filter(([name]) => name.startsWith(typed) && name !== typed);
    return { found: found.map(([name, hint]) => [`${name} `, hint]), unfinished: typed !== "" && !COMMANDS[typed] && found.length > 0 };
  };

  const options = (command, words, typed) => {
    const used = words.slice(1, -1).map(optionOf);
    const open = Object.entries(OPTIONS).filter(([, option]) => option.on.includes(command) && !used.includes(option));
    const exact = open.find(([name, option]) => name === typed || option.short === typed);
    // Typed in full, one that takes a value goes on to it and the rest are done.
    if (exact) return exact[1].takes ? { found: [[`${typed} `, exact[1].hint]], unfinished: true } : { found: [], unfinished: false };
    const found = open.filter(([name]) => name.startsWith(typed));
    return {
      found: found.map(([name, option]) => [option.takes ? `${name} ` : name, option.hint]),
      unfinished: typed !== "" && found.length > 0,
    };
  };

  window.dbtComplete = (words, given) => {
    const names = indexed(given);
    const typed = words.at(-1);
    if (words.length === 1) return commands(typed);
    const command = words[0] === "list" ? "ls" : words[0];
    if (!COMMANDS[command]) return { found: [], unfinished: false };
    const joined = typed.match(/^(--[a-z-]+=)(.*)$/);
    if (typed.startsWith("-") && !joined) return options(command, words, typed);

    // The option this is a value of: the last one, unless it has had its only value.
    const at = words.slice(0, -1).findLastIndex((word) => word.startsWith("-"));
    const option = joined ? optionOf(joined[1].slice(0, -1)) : at > 0 ? optionOf(words[at]) : undefined;
    const many = option?.takes === "select" || option?.many;
    const value = joined ? joined[2] : typed;
    const lead = joined ? joined[1] : "";
    const led = ({ found, unfinished }) => ({ found: found.map(([word, hint]) => [lead + word, hint]), unfinished });
    if (option?.takes && (joined || many || at === words.length - 2)) {
      if (option.takes === "select") return led(selector(value, names));
      const all = valuesOf(option.takes, names);
      const valid = all.some(([name]) => name === value);
      const found = matching(all, value).filter(([name]) => name !== value);
      return led({ found, unfinished: value !== "" && !valid && found.length > 0 });
    }
    const verbs = words.length === 2 ? VERBS[command] ?? (command === "run-operation" ? names.macros ?? [] : []) : [];
    if (verbs.length) {
      const found = matching(verbs.map((name) => [name, command === "run-operation" ? "Macro" : ""]), typed).filter(([name]) => name !== typed);
      return { found, unfinished: typed !== "" && !verbs.includes(typed) && found.length > 0 };
    }
    return typed === "" ? options(command, words, "") : { found: [], unfinished: false };
  };
})();
