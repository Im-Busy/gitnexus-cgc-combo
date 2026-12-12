const fs = require("node:fs");
const path = require("node:path").posix;

const input = JSON.parse(fs.readFileSync(0, "utf8"));
const ts = require(input.compiler);
if (ts.version !== "5.9.3") {
  throw new Error("Use TypeScript 5.9.3 for rename previews.");
}

const root = "/combo-source";
const options = {
  module: ts.ModuleKind.ESNext,
  moduleResolution: ts.ModuleResolutionKind.Bundler,
  target: ts.ScriptTarget.ES2022,
  strict: true,
  noEmit: true,
  types: [],
};
const library = path.dirname(ts.getDefaultLibFilePath(options).replaceAll("\\", "/"));
const isLibrary = (file) => file.replaceAll("\\", "/").startsWith(library + "/");
const files = new Map(Object.entries(input.files).map(([name, text]) => [root + "/" + name, text]));
const sourceFile = root + "/" + input.path;

function makeService(sources) {
  const folders = new Set([root]);
  for (const file of sources.keys()) {
    for (let folder = path.dirname(file); !folders.has(folder); folder = path.dirname(folder)) {
      folders.add(folder);
    }
  }
  const read = (file) => sources.get(file) ?? (isLibrary(file) ? ts.sys.readFile(file) : undefined);
  return ts.createLanguageService({
    getScriptFileNames: () => [...sources.keys()],
    getScriptVersion: () => "0",
    getCompilationSettings: () => options,
    getCurrentDirectory: () => root,
    getDefaultLibFileName: ts.getDefaultLibFilePath,
    getScriptSnapshot: (file) => {
      const text = read(file);
      return text === undefined ? undefined : ts.ScriptSnapshot.fromString(text);
    },
    fileExists: (file) => read(file) !== undefined,
    readFile: read,
    directoryExists: (folder) => folders.has(folder) || isLibrary(folder + "/placeholder"),
  });
}

function checkSources(service, sources) {
  for (const file of sources.keys()) {
    const diagnostics = [...service.getSyntacticDiagnostics(file), ...service.getSemanticDiagnostics(file)];
    if (diagnostics.length) {
      throw new Error(`TypeScript diagnostic ${diagnostics[0].code} in ${file.slice(root.length + 1)}.`);
    }
    const source = service.getProgram().getSourceFile(file);
    function checkNode(node) {
      if (ts.isElementAccessExpression(node)) {
        throw new Error("Element access can hide dynamic references. Rename preview is unavailable.");
      }
      ts.forEachChild(node, checkNode);
    }
    checkNode(source);
  }
}

function locations(service, position, sources, name) {
  const entries = service.findRenameLocations(sourceFile, position, false, false, true) ?? [];
  const unique = new Map();
  for (const entry of entries) {
    const { start, length } = entry.textSpan;
    if (entry.prefixText || entry.suffixText || sources.get(entry.fileName)?.slice(start, start + length) !== name) {
      throw new Error("The compiler returned a reference that needs a different kind of edit.");
    }
    unique.set(JSON.stringify([entry.fileName, start]), { file: entry.fileName, start, length });
  }
  return [...unique.values()].sort((a, b) => a.file.localeCompare(b.file) || a.start - b.start);
}

const service = makeService(files);
checkSources(service, files);
const source = service.getProgram().getSourceFile(sourceFile);
const position = source.getPositionOfLineAndCharacter(input.line - 1, input.column - 1);
const info = service.getRenameInfo(sourceFile, position);
if (!info.canRename || info.displayName === input.name || !ts.isIdentifierText(input.name, options.target)) {
  throw new Error("Choose a renamable TypeScript identifier and a different valid name.");
}
const edits = locations(service, position, files, info.displayName);
if (!edits.length || edits.length > 500) {
  throw new Error("Rename preview requires between 1 and 500 verified references.");
}
const modified = new Map(files);
const expected = [];
let currentFile;
let shift;
let newPosition;
for (const edit of edits) {
  if (currentFile !== edit.file) {
    currentFile = edit.file;
    shift = 0;
  }
  const start = edit.start + shift;
  const text = modified.get(edit.file);
  modified.set(edit.file, text.slice(0, start) + input.name + text.slice(start + edit.length));
  expected.push({ file: edit.file, start, length: input.name.length });
  if (edit.file === sourceFile && position >= edit.start && position < edit.start + edit.length) {
    newPosition = start;
  }
  shift += input.name.length - edit.length;
}
const renamed = makeService(modified);
checkSources(renamed, modified);
if (newPosition === undefined || JSON.stringify(locations(renamed, newPosition, modified, input.name)) !== JSON.stringify(expected)) {
  throw new Error("The proposed name changes which references bind to the symbol.");
}
console.log(JSON.stringify(edits.map(({ file, start, length }) => {
  const original = service.getProgram().getSourceFile(file);
  const point = original.getLineAndCharacterOfPosition(start);
  return {
    path: file.slice(root.length + 1), line: point.line + 1, column: point.character + 1,
    offset: start, length, original: info.displayName, replacement: input.name,
  };
})));
