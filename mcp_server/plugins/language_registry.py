"""Registry of all supported languages with their configurations.

Note: Tree-sitter parsing is now handled by the treesitter-chunker package.
This registry only maintains language codes, names, and file extensions.
"""

from itertools import product

LANGUAGE_CONFIGS = {
    # System Programming Languages
    "c": {
        "code": "c",
        "name": "C",
        "extensions": [".c", ".h"],
    },
    "cpp": {
        "code": "cpp",
        "name": "C++",
        "extensions": [
            ".cpp",
            ".cc",
            ".cxx",
            ".c++",
            ".hpp",
            ".h",
            ".hh",
            ".h++",
            ".hxx",
        ],
    },
    "rust": {
        "code": "rust",
        "name": "Rust",
        "extensions": [".rs"],
    },
    "go": {
        "code": "go",
        "name": "Go",
        "extensions": [".go"],
    },
    # Scripting Languages
    "python": {
        "code": "python",
        "name": "Python",
        "extensions": [".py", ".pyw"],
    },
    "javascript": {
        "code": "javascript",
        "name": "JavaScript",
        "extensions": [".js", ".jsx", ".mjs", ".cjs"],
    },
    "typescript": {
        "code": "typescript",
        "name": "TypeScript",
        "extensions": [".ts", ".tsx"],
    },
    "ruby": {
        "code": "ruby",
        "name": "Ruby",
        "extensions": [".rb", ".rake"],
    },
    "php": {
        "code": "php",
        "name": "PHP",
        "extensions": [".php", ".php3", ".php4", ".php5", ".phtml"],
    },
    "perl": {
        "code": "perl",
        "name": "Perl",
        "extensions": [".pl", ".pm", ".t"],
    },
    "lua": {
        "code": "lua",
        "name": "Lua",
        "extensions": [".lua"],
    },
    "bash": {
        "code": "bash",
        "name": "Bash",
        "extensions": [".sh", ".bash", ".zsh", ".fish"],
    },
    # JVM Languages
    "java": {
        "code": "java",
        "name": "Java",
        "extensions": [".java"],
    },
    "kotlin": {
        "code": "kotlin",
        "name": "Kotlin",
        "extensions": [".kt", ".kts"],
    },
    "scala": {
        "code": "scala",
        "name": "Scala",
        "extensions": [".scala", ".sc"],
    },
    # .NET Languages
    "c_sharp": {
        "code": "c_sharp",
        # tree-sitter-language-pack 1.20 names this grammar "csharp"; the public
        # language code (and the chunker language, which feeds chunk ids) stays
        # "c_sharp" (Consiliency/Code-Index-MCP#115).
        "grammar": "csharp",
        "name": "C#",
        "extensions": [".cs"],
    },
    # Functional Languages
    "haskell": {
        "code": "haskell",
        "name": "Haskell",
        "extensions": [".hs", ".lhs"],
    },
    "ocaml": {
        "code": "ocaml",
        "name": "OCaml",
        "extensions": [".ml", ".mli"],
    },
    "elixir": {
        "code": "elixir",
        "name": "Elixir",
        "extensions": [".ex", ".exs"],
    },
    "erlang": {
        "code": "erlang",
        "name": "Erlang",
        "extensions": [".erl", ".hrl"],
    },
    "elm": {
        "code": "elm",
        "name": "Elm",
        "extensions": [".elm"],
    },
    # Web Technologies
    "html": {
        "code": "html",
        "name": "HTML",
        "extensions": [".html", ".htm", ".xhtml"],
    },
    "css": {
        "code": "css",
        "name": "CSS",
        "extensions": [".css"],
    },
    "scss": {
        "code": "scss",
        "name": "SCSS",
        "extensions": [".scss"],
    },
    # Data Formats
    "json": {
        "code": "json",
        "name": "JSON",
        "extensions": [".json", ".jsonc"],
    },
    "yaml": {
        "code": "yaml",
        "name": "YAML",
        "extensions": [".yaml", ".yml"],
    },
    "toml": {
        "code": "toml",
        "name": "TOML",
        "extensions": [".toml"],
    },
    "xml": {
        "code": "xml",
        "name": "XML",
        "extensions": [".xml", ".xsd", ".xsl"],
    },
    # Config Languages
    "dockerfile": {
        "code": "dockerfile",
        "name": "Dockerfile",
        "extensions": ["Dockerfile", ".dockerfile"],
    },
    "make": {
        "code": "make",
        "name": "Makefile",
        "extensions": ["Makefile", ".mk", "makefile", "GNUmakefile"],
    },
    "cmake": {
        "code": "cmake",
        "name": "CMake",
        "extensions": [".cmake", "CMakeLists.txt"],
    },
    # Query Languages
    "sql": {
        "code": "sql",
        "name": "SQL",
        "extensions": [".sql"],
    },
    "graphql": {
        "code": "graphql",
        "name": "GraphQL",
        "extensions": [".graphql", ".gql"],
    },
    # Mobile Development
    "swift": {
        "code": "swift",
        "name": "Swift",
        "extensions": [".swift"],
    },
    "objc": {
        "code": "objc",
        "name": "Objective-C",
        "extensions": [".m", ".mm", ".h"],
    },
    "dart": {
        "code": "dart",
        "name": "Dart",
        "extensions": [".dart"],
    },
    # Scientific Computing
    "r": {
        "code": "r",
        "name": "R",
        "extensions": [".r", ".R"],
    },
    "julia": {
        "code": "julia",
        "name": "Julia",
        "extensions": [".jl"],
    },
    "matlab": {
        "code": "matlab",
        "name": "MATLAB",
        "extensions": [".m"],
    },
    "fortran": {
        "code": "fortran",
        "name": "Fortran",
        "extensions": [".f", ".f90", ".f95", ".f03", ".f08"],
    },
    # Documentation
    "markdown": {
        "code": "markdown",
        "name": "Markdown",
        "extensions": [".md", ".markdown"],
    },
    "plaintext": {
        "code": "plaintext",
        "name": "Plain Text",
        "extensions": [
            ".txt",
            ".text",
            ".log",
            ".readme",
            ".env",
            ".key",
            ".pem",
            ".crt",
            ".cer",
            ".pfx",
            ".p12",
            ".pub",
            ".pri",
            ".license",
            ".version",
            ".gitignore",
            ".dockerignore",
            ".npmignore",
        ],
    },
    "rst": {
        "code": "rst",
        "name": "reStructuredText",
        "extensions": [".rst"],
    },
    "latex": {
        "code": "latex",
        "name": "LaTeX",
        "extensions": [".tex", ".ltx"],
    },
    # Other Languages
    "vim": {
        "code": "vim",
        "name": "Vim Script",
        "extensions": [".vim", ".vimrc"],
    },
    "regex": {
        "code": "regex",
        "name": "Regular Expression",
        "extensions": [".regex"],
    },
    "csv": {
        "code": "csv",
        "name": "CSV",
        "extensions": [".csv", ".tsv"],
    },
}


# The first declaration owns shared suffixes, e.g. C owns .h. Plugin load
# order must never change the language attached to an indexed file.
EXTENSION_OWNERS: dict[str, str] = {}
for _language, _config in LANGUAGE_CONFIGS.items():
    for _extension in _config["extensions"]:
        EXTENSION_OWNERS.setdefault(_extension, _language)
        # Git and watcher filters use exact set membership. Include the case
        # variants already accepted by both JS/TS workers (2–3 ASCII letters)
        # without case-folding sensitive extensions such as Python's .py.
        if _language in {"javascript", "typescript"}:
            for _letters in product(*[(c, c.upper()) for c in _extension[1:]]):
                EXTENSION_OWNERS.setdefault("." + "".join(_letters), _language)


def get_all_extensions() -> set[str]:
    """Get all supported file extensions."""
    return set(EXTENSION_OWNERS)


def get_language_by_extension(extension: str) -> str | None:
    """Get language code by file extension."""
    return EXTENSION_OWNERS.get(extension)


#: Registry languages that are not backed by a tree-sitter grammar.
GRAMMARLESS_LANGUAGES = frozenset({"plaintext"})

#: Registry languages whose plugin is a document plugin
#: (``BaseDocumentPlugin``) that never loads a tree-sitter grammar. Their
#: grammar is still prefetched, but a missing one must not fail their files
#: (#116 re-check SHOULD-FIX 1).
PLUGIN_GRAMMARLESS_LANGUAGES = frozenset({"markdown", "plaintext"})

#: Grammars loaded directly by specialized plugins in addition to the
#: registry codes (the TypeScript plugin parses ``.tsx`` with ``tsx``).
EXTRA_PLUGIN_GRAMMARS = ("tsx",)

#: The registry language whose files need each extra plugin grammar.
EXTRA_PLUGIN_GRAMMAR_LANGUAGES = {"tsx": "typescript"}

#: Grammars a registry language's plugin loads besides its own
#: (Consiliency/Code-Index-MCP#117). The TypeScript plugin loads ``javascript``
#: when it is constructed and parses ``.tsx`` with ``tsx``, so ``.ts`` and
#: ``.tsx`` files need all three; a missing one must not be papered over by
#: parsing ``.tsx`` with the TypeScript grammar.
#: The shared HTML/CSS constructor also loads both of its grammars. The C plugin
#: reads C++ headers named ``.h`` with ``cpp``.
PLUGIN_EXTRA_GRAMMARS_BY_LANGUAGE = {
    "c": ("cpp",),
    "typescript": ("tsx", "javascript"),
    "html": ("css",),
    "css": ("html",),
}


def get_grammar_name(language: str) -> str | None:
    """Return the tree-sitter-language-pack grammar name for a registry language.

    Use this wherever the pack itself is asked for a grammar (``get_language``,
    ``prefetch``). The public language code is unchanged; for example
    ``c_sharp`` maps to the pack's ``csharp`` grammar. Returns ``None`` for
    languages without a grammar.
    """
    if language in GRAMMARLESS_LANGUAGES:
        return None
    config = LANGUAGE_CONFIGS.get(language)
    if config is None:
        return language
    return str(config.get("grammar", config["code"]))


def get_required_grammars() -> list[str]:
    """Return every pack grammar name the registry and plugins need, sorted."""
    names = {get_grammar_name(language) for language in LANGUAGE_CONFIGS}
    names.update(EXTRA_PLUGIN_GRAMMARS)
    return sorted(name for name in names if name)
