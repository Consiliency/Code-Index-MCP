"""
Comprehensive tests for the Dispatcher component.

Tests cover:
- Plugin registration and management
- Symbol lookup and caching
- Search functionality
- File indexing with caching
- Error handling and edge cases
"""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from mcp_server.config.settings import ModelEndpointRefused
from mcp_server.core.errors import TransientArtifactError
from mcp_server.core.repo_context import RepoContext
from mcp_server.dispatcher import EnhancedDispatcher as Dispatcher

# ---------------------------------------------------------------------------
# SL-1.1 imports (new Protocol-conformance tests)
# ---------------------------------------------------------------------------
from mcp_server.dispatcher.dispatcher_enhanced import (
    IndexResult,
    IndexResultStatus,
    SemanticSearchFailure,
)
from mcp_server.dispatcher.protocol import DispatcherProtocol
from mcp_server.dispatcher.query_intent import QueryIntent, classify
from mcp_server.dispatcher.simple_dispatcher import SimpleDispatcher
from mcp_server.indexing.admission import EXACT_BOUNDED_PYTHON_PATHS as _EXACT_BOUNDED_PYTHON_PATHS
from mcp_server.plugin_base import IPlugin, SearchResult, SymbolDef
from mcp_server.storage.sqlite_store import SQLiteStore
from tests.conftest import measure_time


@pytest.fixture
def literal_lookup(tmp_path):
    store = SQLiteStore(str(tmp_path / "lookup.db"))
    repo = store.create_repository(str(tmp_path), "literal")
    ctx = RepoContext(
        repo_id="literal",
        sqlite_store=store,
        workspace_root=tmp_path,
        tracked_branch="main",
        registry_entry=SimpleNamespace(tracked_branch="main"),
    )
    dispatcher = Dispatcher(
        [],
        enable_advanced_features=False,
        use_plugin_factory=False,
        semantic_search_enabled=False,
        multi_repo_enabled=False,
    )
    dispatcher._plugin_set_registry._cache[ctx.repo_id] = []

    def insert(
        name, kind="class", path="src/main.py", language="python", line=10, metadata=None, end=None
    ):
        file_id = store.store_file(repo, path, path, language=language)
        store.store_symbol(
            file_id, name, kind, line, end if end is not None else line + 2, metadata=metadata
        )

    return insert, lambda symbol: dispatcher.lookup(ctx, symbol, limit=1)


@pytest.mark.parametrize(
    "name,near",
    [
        ("FrozenEval", "FrozenEvalError"),
        ("RepositoryReadiness", "RepositoryReadinessState"),
        ("a_b", "axb"),
        ("a%b", "axxb"),
        ("a'b", "axb"),
        (r"a\b", "ab"),
        ("CaseSensitive", "casesensitive"),
    ],
)
def test_literal_symbol_names(literal_lookup, name, near):
    insert, lookup = literal_lookup
    insert(near)
    assert lookup(name) is None
    insert(name, line=23)
    assert lookup(name)["symbol"] == name
    assert lookup(name)["line"] == 23


@pytest.mark.parametrize(
    "stored,kind,query,match",
    [
        ("Owner.draw", "method", "draw", True),
        ("Widget.build", "build_method", "build", True),
        ("State.initState", "lifecycle_method", "initState", True),
        ("State.dispose", "lifecycle_method", "dispose", True),
        ("Widget.build", "build_method", "Widget.build", True),
        ("State.initState", "lifecycle_method", "State.initState", True),
        ("Widget.build", "build_method", "Build", False),
        ("State.initState", "lifecycle_method", "init", False),
        ("Prefix.Widget.build", "build_method", "Widget.build", False),
        ("Prefix.State.initState", "lifecycle_method", "State.initState", False),
        ("Owner.value", "getter", "value", True),
        ("Owner.value", "setter", "value", True),
        ("Owner.value", "property", "value", True),
        ("Owner.draw", "function", "draw", False),
        ("NS::Widget", "class", "Widget", True),
        ("Widget::draw", "function", "draw", True),
        ("Widget::Widget", "constructor", "Widget", True),
        ("Widget::~Widget", "destructor", "~Widget", True),
        ("NS::Widget::draw", "function", "Widget::draw", False),
        ("Prefix.Owner.draw", "method", "Owner.draw", False),
        ("Owner.draw", "method", "Owner.draw", True),
        ("NS::Widget", "class", "NS::Widget", True),
        ("Owner.Draw", "method", "draw", False),
        ("Owner.axb", "method", "a_b", False),
        ("Owner.a%b", "method", "a%b", True),
        ("Owner.a'b", "method", "a'b", True),
        (r"Owner.a\b", "method", r"a\b", True),
        ("UserManager.addUser", "method", "User", False),
        ("NS::Widget", "class", "Wid", False),
        ("Widget::draw", "method", "draw", True),
        ("NS::run", "function", "run", True),
        ("NS::a_b", "function", "a_b", True),
        ("NS::axb", "function", "a_b", False),
        ("NS::Draw", "function", "draw", False),
        ("Owner.value", "getter", "Owner.value", True),
        ("Owner.value", "setter", "Owner.value", True),
        ("Owner.value", "property", "Owner.value", True),
    ],
)
def test_literal_symbol_aliases(literal_lookup, stored, kind, query, match):
    insert, lookup = literal_lookup
    insert(stored, kind)
    result = lookup(query)
    assert (result is not None) is match
    if match:
        assert result["symbol"] == stored


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("name", ["FrozenEval", "RepositoryReadiness", "PluginManager", "Widget"])
def test_symbol_source_priority_and_stable_order(literal_lookup, reverse, name):
    insert, lookup = literal_lookup
    candidates = [
        (name, "class", "aaa.md", "markdown", 2),
        (name, "class", "src/z.py", "python", 8),
        (name, "class", "docs/example.py", "python", 9),
        (name, "class", "docs/example.py", "python", 4),
        ("Owner." + name, "method", "aaa.py", "python", 1),
    ]
    for candidate in reversed(candidates) if reverse else candidates:
        insert(*candidate)
    result = lookup(name)
    assert result["defined_in"] == "docs/example.py"
    assert (result["start_line"], result["end_line"]) == (4, 6)


@pytest.mark.parametrize(
    "language,kind,metadata",
    [
        ("markdown", "class", {"language": "python"}),
        ("plaintext", "class", None),
        ("rst", "class", None),
        ("latex", "class", None),
        (None, "class", {"in_code_block": True}),
        (None, "heading", None),
        (None, "section", None),
        (None, "document", None),
        (None, "chunk", None),
    ],
)
def test_source_alias_beats_document_exact(literal_lookup, language, kind, metadata):
    insert, lookup = literal_lookup
    insert("draw", kind, "sample.data", language, metadata=metadata)
    assert lookup("draw")["defined_in"] == "sample.data"
    insert("Owner.draw", "method", "src/main.py")
    assert lookup("draw")["symbol"] == "Owner.draw"


def test_unknown_language_uses_document_path_hint(literal_lookup):
    insert, lookup = literal_lookup
    insert("draw", "function", "docs/sample.unknown", "unknown")
    insert("NS::draw", "function", "src/main.cpp", "cpp")
    assert lookup("draw")["symbol"] == "NS::draw"


@pytest.mark.parametrize("reverse", [False, True])
def test_symbol_alias_ties_use_location_kind_and_name(literal_lookup, reverse):
    insert, lookup = literal_lookup
    candidates = [
        ("Z.draw", "method", 10, 14),
        ("A.draw", "method", 10, 14),
        ("NS::draw", "function", 10, 14),
        ("Earlier.draw", "method", 10, 13),
        ("Later.draw", "method", 11, 12),
    ]
    for name, kind, start, end in reversed(candidates) if reverse else candidates:
        insert(name, kind, line=start, end=end)
    assert lookup("draw")["symbol"] == "Earlier.draw"
    # Equal location: kind precedes stored name; dot and C++ aliases share one tier.
    insert("Z.tie", "method", line=20)
    insert("A.tie", "method", line=20)
    assert lookup("tie")["symbol"] == "A.tie"
    insert("NS::tie", "function", line=20)
    assert lookup("tie")["symbol"] == "NS::tie"
    # An exact source name outranks either alias regardless of path ordering.
    insert("tie", "function", "zzz.cpp", "cpp", line=30)
    assert lookup("tie")["symbol"] == "tie"


class TestDispatcherInitialization:
    """Test Dispatcher initialization and configuration."""

    def test_init_with_single_plugin(self, mock_plugin):
        """Test initialization with a single plugin."""
        dispatcher = Dispatcher([mock_plugin])

        assert len(dispatcher.plugins()) == 1
        assert mock_plugin in dispatcher.plugins()
        assert dispatcher._file_cache == {}

    def test_init_with_multiple_plugins(self):
        """Test initialization with multiple plugins."""
        plugin1 = Mock(spec=IPlugin, lang="python")
        plugin2 = Mock(spec=IPlugin, lang="javascript")
        plugin3 = Mock(spec=IPlugin, lang="java")

        dispatcher = Dispatcher([plugin1, plugin2, plugin3])

        assert len(dispatcher.plugins()) == 3
        assert plugin1 in dispatcher.plugins()
        assert plugin2 in dispatcher.plugins()
        assert plugin3 in dispatcher.plugins()

    def test_init_empty_plugins(self):
        """Test initialization with no plugins."""
        dispatcher = Dispatcher([])

        assert len(dispatcher.plugins()) == 0

    def test_plugins_method(self, mock_plugin):
        """Test the plugins() method returns list of plugins."""
        dispatcher = Dispatcher([mock_plugin])

        plugins = dispatcher.plugins()
        assert isinstance(plugins, list)
        assert mock_plugin in plugins

    @patch("mcp_server.dispatcher.dispatcher_enhanced.MultiRepositoryManager")
    @patch("mcp_server.dispatcher.dispatcher_enhanced.CrossRepositorySearchCoordinator")
    @patch("pathlib.Path.home")
    def test_multi_repo_default_registry_path_delegates_to_shared_manager_policy(
        self, mock_home, mock_cross_repo, mock_multi_repo
    ):
        """The manager owns MCP_REPO_REGISTRY/default resolution for every entrypoint."""
        mock_home.return_value = Path("/tmp/test-home")

        with patch.dict("os.environ", {"MCP_ENABLE_MULTI_REPO": "true"}, clear=False):
            Dispatcher([])

        registry_path = mock_multi_repo.call_args.kwargs["central_index_path"]
        assert registry_path is None


class TestPluginMatching:
    """Test plugin matching for files."""

    def test_match_plugin_success(self):
        """Test successful plugin matching."""
        py_plugin = Mock(spec=IPlugin, lang="python")
        py_plugin.supports.return_value = True

        js_plugin = Mock(spec=IPlugin, lang="javascript")
        js_plugin.supports.return_value = False

        dispatcher = Dispatcher([py_plugin, js_plugin])

        result = dispatcher._match_plugin(Path("test.py"))
        assert result == py_plugin
        py_plugin.supports.assert_called_with(Path("test.py"))

    def test_match_plugin_no_match(self, mock_plugin):
        """Test when no plugin matches the file."""
        mock_plugin.supports.return_value = False
        dispatcher = Dispatcher([mock_plugin])

        with pytest.raises(RuntimeError, match="No plugin"):
            dispatcher._match_plugin(Path("test.unknown"))

    def test_match_plugin_multiple_matches(self):
        """Test when multiple plugins match (first wins)."""
        plugin1 = Mock(spec=IPlugin, lang="plugin1")
        plugin1.supports.return_value = True

        plugin2 = Mock(spec=IPlugin, lang="plugin2")
        plugin2.supports.return_value = True

        dispatcher = Dispatcher([plugin1, plugin2])

        result = dispatcher._match_plugin(Path("test.file"))
        assert result == plugin1  # First matching plugin wins


class TestSymbolLookup:
    """Test symbol lookup functionality (first-hit semantics via run_gated_fallback)."""

    def test_lookup_found(self, mock_plugin):
        """Test successful symbol lookup — first-truthy-hit semantics (IF-0-P11-1)."""
        from mcp_server.dispatcher.fallback import run_gated_fallback

        expected_symbol = SymbolDef(name="test_func", kind="function", path="/test.py", line=10)
        mock_plugin.getDefinition.return_value = expected_symbol

        result = run_gated_fallback([mock_plugin], "test_func", source_ext=".py", timeout_ms=1000)

        assert result == expected_symbol
        mock_plugin.getDefinition.assert_called_once_with("test_func")

    def test_lookup_not_found(self, mock_plugin):
        """Test symbol lookup when not found — run_gated_fallback returns None."""
        from mcp_server.dispatcher.fallback import run_gated_fallback

        mock_plugin.getDefinition.return_value = None

        result = run_gated_fallback([mock_plugin], "nonexistent", source_ext=".py", timeout_ms=1000)

        assert result is None
        mock_plugin.getDefinition.assert_called_once_with("nonexistent")

    def test_lookup_multiple_plugins(self):
        """Test lookup across multiple plugins — stops at first truthy hit (IF-0-P11-1)."""
        from mcp_server.dispatcher.fallback import run_gated_fallback

        plugin1 = Mock(spec=IPlugin, lang="python")
        plugin1.getDefinition.return_value = None

        expected_symbol = SymbolDef(name="found", kind="class", path="/found.js", line=5)
        plugin2 = Mock(spec=IPlugin, lang="javascript")
        plugin2.getDefinition.return_value = expected_symbol

        plugin3 = Mock(spec=IPlugin, lang="java")
        plugin3.getDefinition.return_value = None

        result = run_gated_fallback(
            [plugin1, plugin2, plugin3], "found", source_ext=".py", timeout_ms=1000
        )

        assert result == expected_symbol
        plugin1.getDefinition.assert_called_once_with("found")
        plugin2.getDefinition.assert_called_once_with("found")
        # plugin3 is NOT called since plugin2 returned a truthy hit
        plugin3.getDefinition.assert_not_called()

    def test_lookup_plugin_error(self, mock_plugin):
        """Test lookup when plugin raises error."""
        mock_plugin.getDefinition.side_effect = Exception("Plugin error")

        ctx = _make_repo_ctx()
        dispatcher = Dispatcher([mock_plugin])

        # Dispatcher catches plugin errors and returns None
        result = dispatcher.lookup(ctx, "test")
        assert result is None


def _make_psr_with_plugins(repo_id: str, plugins: list):
    """Build a PluginSetRegistry pre-seeded with *plugins* for *repo_id*.

    This bypasses MemoryAwarePluginManager so mock plugins are visible to
    the dispatcher's plugin-fallback search path (first-hit semantics, SL-4).
    """
    from mcp_server.plugins.plugin_set_registry import PluginSetRegistry

    psr = PluginSetRegistry()
    psr._cache[repo_id] = list(plugins)
    return psr


class TestSearch:
    """Test search functionality."""

    _REPO_ID = "test-repo"

    def _make_no_sqlite_ctx(self):
        """Build a RepoContext with no sqlite_store so dispatcher falls back to plugins."""
        from pathlib import Path
        from unittest.mock import MagicMock

        from mcp_server.core.repo_context import RepoContext
        from mcp_server.storage.multi_repo_manager import RepositoryInfo

        registry_entry = MagicMock(spec=RepositoryInfo)
        registry_entry.tracked_branch = "main"
        return RepoContext(
            repo_id=self._REPO_ID,
            sqlite_store=None,
            workspace_root=Path("/tmp/test"),
            tracked_branch="main",
            registry_entry=registry_entry,
        )

    def test_search_basic(self, mock_plugin):
        """Test basic search across plugins when no sqlite_store (plugin fallback path)."""
        expected_results = [
            SearchResult(name="func1", kind="function", path="/f1.py", score=0.9),
            SearchResult(name="func2", kind="function", path="/f2.py", score=0.8),
        ]
        mock_plugin.search.return_value = expected_results

        ctx = self._make_no_sqlite_ctx()
        psr = _make_psr_with_plugins(self._REPO_ID, [mock_plugin])
        dispatcher = Dispatcher([mock_plugin], plugin_set_registry=psr)
        results = list(dispatcher.search(ctx, "func"))

        assert results == expected_results
        mock_plugin.search.assert_called_once_with("func", {"semantic": False, "limit": 20})

    def test_search_semantic(self, mock_plugin):
        """Test semantic search falls back to plugins when no sqlite/semantic indexer."""
        mock_plugin.search.return_value = []

        ctx = self._make_no_sqlite_ctx()
        psr = _make_psr_with_plugins(self._REPO_ID, [mock_plugin])
        dispatcher = Dispatcher([mock_plugin], plugin_set_registry=psr)
        dispatcher._semantic_indexer_fallback = None
        list(dispatcher.search(ctx, "test", semantic=True, limit=10))

        mock_plugin.search.assert_called_once_with("test", {"semantic": True, "limit": 10})

    def test_search_registered_semantic_returns_semantic_metadata(self):
        store = MagicMock()
        ctx = _make_repo_ctx(store)
        semantic_indexer = MagicMock()
        semantic_indexer.search.return_value = [
            {
                "relative_path": "mcp_server/utils/semantic_indexer.py",
                "line": 42,
                "snippet": "class SemanticIndexer:",
                "score": 0.84,
                "semantic_source": "semantic",
                "semantic_profile_id": "oss_high",
                "semantic_collection_name": "code_index__oss_high__v1",
            }
        ]

        dispatcher = Dispatcher([])
        dispatcher._semantic_registry = MagicMock(get=MagicMock(return_value=semantic_indexer))
        dispatcher._semantic_registry.lease.return_value.__enter__.return_value = semantic_indexer

        results = list(dispatcher.search(ctx, "class SemanticIndexer", semantic=True, limit=5))

        assert results[0]["file"] == "mcp_server/utils/semantic_indexer.py"
        assert results[0]["semantic_source"] == "semantic"
        assert results[0]["semantic_profile_id"] == "oss_high"
        assert results[0]["semantic_collection_name"] == "code_index__oss_high__v1"
        store.search_bm25.assert_not_called()

    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (RuntimeError("qdrant offline"), "RuntimeError"),
            (ModelEndpointRefused("Set SOME_URL to your own server."), "Set SOME_URL to your own"),
        ],
    )
    def test_search_registered_semantic_failure_does_not_fall_back_to_bm25(self, error, reason):
        store = MagicMock()
        store.search_bm25.return_value = [
            {"filepath": "docs/guides/semantic-onboarding.md", "score": -1.0, "snippet": "docs"}
        ]
        ctx = _make_repo_ctx(store)
        semantic_indexer = MagicMock()
        semantic_indexer.search.side_effect = error
        semantic_indexer.semantic_profile = SimpleNamespace(profile_id="oss_high")
        semantic_indexer.collection = "code_index__oss_high__v1"

        dispatcher = Dispatcher([])
        dispatcher._semantic_registry = MagicMock(get=MagicMock(return_value=semantic_indexer))
        dispatcher._semantic_registry.lease.return_value.__enter__.return_value = semantic_indexer

        with pytest.raises(SemanticSearchFailure, match=f"Semantic search failed: {reason}"):
            list(dispatcher.search(ctx, "class SemanticIndexer", semantic=True, limit=5))

        store.search_bm25.assert_not_called()

    def test_search_lexical_false_path_remains_unchanged_when_semantic_available(self):
        store = MagicMock()
        store.search_bm25.return_value = [
            {
                "filepath": "mcp_server/utils/semantic_indexer.py",
                "score": -2.0,
                "snippet": "class SemanticIndexer",
                "language": "python",
            }
        ]
        store.find_best_chunk_for_file.return_value = None
        ctx = _make_repo_ctx(store)
        semantic_indexer = MagicMock()

        dispatcher = Dispatcher([])
        dispatcher._semantic_registry = MagicMock(get=MagicMock(return_value=semantic_indexer))
        dispatcher._semantic_registry.lease.return_value.__enter__.return_value = semantic_indexer

        results = list(
            dispatcher.search(ctx, "semantic preflight validation", semantic=False, limit=5)
        )

        assert results[0]["file"] == "mcp_server/utils/semantic_indexer.py"
        semantic_indexer.search.assert_not_called()
        store.search_bm25.assert_called()

    def test_search_multiple_plugins(self):
        """Test search results from multiple plugins are combined (first-hit plugin path)."""
        plugin1 = Mock(spec=IPlugin, lang="python")
        plugin1.search.return_value = [
            SearchResult(name="py_func", kind="function", path="/test.py", score=0.9)
        ]

        plugin2 = Mock(spec=IPlugin, lang="javascript")
        plugin2.search.return_value = [
            SearchResult(name="js_func", kind="function", path="/test.js", score=0.8),
            SearchResult(name="js_class", kind="class", path="/test2.js", score=0.7),
        ]

        from pathlib import Path
        from unittest.mock import MagicMock

        from mcp_server.core.repo_context import RepoContext
        from mcp_server.storage.multi_repo_manager import RepositoryInfo

        registry_entry = MagicMock(spec=RepositoryInfo)
        registry_entry.tracked_branch = "main"
        ctx = RepoContext(
            repo_id=self._REPO_ID,
            sqlite_store=None,
            workspace_root=Path("/tmp/test"),
            tracked_branch="main",
            registry_entry=registry_entry,
        )

        psr = _make_psr_with_plugins(self._REPO_ID, [plugin1, plugin2])
        dispatcher = Dispatcher([plugin1, plugin2], plugin_set_registry=psr)
        results = list(dispatcher.search(ctx, "test"))

        assert len(results) == 3
        assert results[0]["name"] == "py_func"
        assert results[1]["name"] == "js_func"
        assert results[2]["name"] == "js_class"

    def test_search_empty_query(self, mock_plugin):
        """Test search with empty query."""
        mock_plugin.search.return_value = []

        ctx = self._make_no_sqlite_ctx()
        psr = _make_psr_with_plugins(self._REPO_ID, [mock_plugin])
        dispatcher = Dispatcher([mock_plugin], plugin_set_registry=psr)
        results = list(dispatcher.search(ctx, ""))

        assert results == []
        mock_plugin.search.assert_called_once()

    def test_search_plugin_error(self, mock_plugin):
        """Test search when plugin raises error."""
        mock_plugin.search.side_effect = Exception("Search error")

        ctx = self._make_no_sqlite_ctx()
        psr = _make_psr_with_plugins(self._REPO_ID, [mock_plugin])
        dispatcher = Dispatcher([mock_plugin], plugin_set_registry=psr)

        # Dispatcher catches plugin errors and returns empty results
        results = list(dispatcher.search(ctx, "test"))
        assert results == []


class TestFileHashing:
    """Test file content hashing functionality."""

    def test_get_file_hash(self, mock_plugin):
        """Test file hash calculation."""
        dispatcher = Dispatcher([mock_plugin])

        content = "def hello():\n    print('world')\n"
        expected_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

        result = dispatcher._get_file_hash(content)
        assert result == expected_hash

    def test_get_file_hash_unicode(self, mock_plugin):
        """Test file hash with unicode content."""
        dispatcher = Dispatcher([mock_plugin])

        content = "def 你好():\n    print('世界')\n"
        expected_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

        result = dispatcher._get_file_hash(content)
        assert result == expected_hash

    def test_get_file_hash_empty(self, mock_plugin):
        """Test file hash for empty content."""
        dispatcher = Dispatcher([mock_plugin])

        content = ""
        expected_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

        result = dispatcher._get_file_hash(content)
        assert result == expected_hash


class TestCacheLogic:
    """Test file caching logic."""

    def test_should_reindex_new_file(self, mock_plugin):
        """Test that new files should be indexed."""
        dispatcher = Dispatcher([mock_plugin])

        path = Path("/test/new_file.py")
        content = "print('hello')"

        assert dispatcher._should_reindex(path, content) is True

    def test_should_reindex_modified_file(self, mock_plugin):
        """Test that modified files should be reindexed."""
        dispatcher = Dispatcher([mock_plugin])

        path = Path("/test/file.py")
        old_content = "print('hello')"
        new_content = "print('hello world')"

        # First index
        with patch.object(Path, "stat") as mock_stat:
            mock_stat.return_value.st_mtime = 1000.0
            mock_stat.return_value.st_size = len(old_content)

            assert dispatcher._should_reindex(path, old_content) is True

            # Update cache manually
            dispatcher._file_cache[str(path)] = (
                1000.0,
                len(old_content),
                dispatcher._get_file_hash(old_content),
            )

        # Second index with different content
        with patch.object(Path, "stat") as mock_stat:
            mock_stat.return_value.st_mtime = 2000.0
            mock_stat.return_value.st_size = len(new_content)

            assert dispatcher._should_reindex(path, new_content) is True

    def test_should_not_reindex_unchanged_file(self, mock_plugin):
        """Test that unchanged files are not reindexed."""
        dispatcher = Dispatcher([mock_plugin])

        path = Path("/test/file.py")
        content = "print('hello')"
        content_hash = dispatcher._get_file_hash(content)

        # Set up cache
        dispatcher._file_cache[str(path)] = (1000.0, len(content), content_hash)

        # Same mtime and size
        with patch.object(Path, "stat") as mock_stat:
            mock_stat.return_value.st_mtime = 1000.0
            mock_stat.return_value.st_size = len(content)

            assert dispatcher._should_reindex(path, content) is False

    def test_should_reindex_size_changed_content_same(self, mock_plugin):
        """Test when size changes but content hash is same (rare edge case)."""
        dispatcher = Dispatcher([mock_plugin])

        path = Path("/test/file.py")
        content = "print('hello')"
        content_hash = dispatcher._get_file_hash(content)

        # Set up cache with different size
        dispatcher._file_cache[str(path)] = (1000.0, 999, content_hash)

        with patch.object(Path, "stat") as mock_stat:
            mock_stat.return_value.st_mtime = 2000.0
            mock_stat.return_value.st_size = len(content)

            # Should not reindex if hash is same
            assert dispatcher._should_reindex(path, content) is False

    def test_should_reindex_stat_error(self, mock_plugin):
        """Test when file stat fails."""
        dispatcher = Dispatcher([mock_plugin])

        path = Path("/test/file.py")
        content = "print('hello')"

        with patch.object(Path, "stat") as mock_stat:
            mock_stat.side_effect = OSError("File not found")

            assert dispatcher._should_reindex(path, content) is True


class TestIndexFile:
    """Test file indexing functionality."""

    def test_index_file_success(self, mock_plugin, tmp_path):
        """Test successful file indexing."""
        dispatcher = Dispatcher([mock_plugin], use_plugin_factory=False, lazy_load=False)

        # Create test file
        test_file = tmp_path / "test.py"
        test_file.write_text("def hello(): pass")

        mock_plugin.supports.return_value = True
        mock_plugin.indexFile.return_value = {"symbols": [{"name": "hello", "kind": "function"}]}

        ctx = _make_repo_ctx(workspace_root=tmp_path)
        dispatcher.index_file(ctx, test_file)

        mock_plugin.indexFile.assert_called_once()
        assert str(test_file) in dispatcher._file_cache

    def test_index_file_unicode_decode_error(self, mock_plugin, tmp_path):
        """Test indexing file with encoding issues."""
        dispatcher = Dispatcher([mock_plugin], use_plugin_factory=False, lazy_load=False)

        test_file = tmp_path / "test.py"
        # Write binary data that's not valid UTF-8
        test_file.write_bytes(b"\xff\xfe invalid utf-8")

        mock_plugin.supports.return_value = True

        # Should try latin-1 encoding
        ctx = _make_repo_ctx(workspace_root=tmp_path)
        dispatcher.index_file(ctx, test_file)

        # Plugin should be called with latin-1 decoded content
        mock_plugin.indexFile.assert_called_once()

    def test_index_file_read_error(self, mock_plugin):
        """Test indexing when file read fails."""
        dispatcher = Dispatcher([mock_plugin])

        path = Path("/nonexistent/file.py")
        mock_plugin.supports.return_value = True

        # Should not raise, just log error
        ctx = _make_repo_ctx()
        dispatcher.index_file(ctx, path)

        mock_plugin.indexFile.assert_not_called()

    def test_index_file_no_plugin_match(self, mock_plugin, tmp_path):
        """Test indexing file with no matching plugin."""
        dispatcher = Dispatcher([mock_plugin])

        test_file = tmp_path / "test.unknown"
        test_file.write_text("unknown content")

        mock_plugin.supports.return_value = False

        # Should not raise, just log debug
        ctx = _make_repo_ctx()
        dispatcher.index_file(ctx, test_file)

        mock_plugin.indexFile.assert_not_called()

    def test_index_file_plugin_error(self, mock_plugin, tmp_path):
        """Test indexing when plugin raises error."""
        dispatcher = Dispatcher([mock_plugin])

        test_file = tmp_path / "test.py"
        test_file.write_text("def hello(): pass")

        mock_plugin.supports.return_value = True
        mock_plugin.indexFile.side_effect = Exception("Plugin error")

        # Should not raise, just log error
        ctx = _make_repo_ctx()
        dispatcher.index_file(ctx, test_file)

        # File should not be cached on error
        assert str(test_file) not in dispatcher._file_cache

    def test_index_file_skip_cached(self, mock_plugin, tmp_path):
        """Test that cached files are skipped."""
        dispatcher = Dispatcher([mock_plugin], use_plugin_factory=False, lazy_load=False)

        test_file = tmp_path / "test.py"
        content = "def hello(): pass"
        test_file.write_text(content)

        # Pre-populate cache
        stat = test_file.stat()
        dispatcher._file_cache[str(test_file)] = (
            stat.st_mtime,
            stat.st_size,
            dispatcher._get_file_hash(content),
        )

        mock_plugin.supports.return_value = True

        ctx = _make_repo_ctx()
        dispatcher.index_file(ctx, test_file)

        # Should not call plugin for cached file
        mock_plugin.indexFile.assert_not_called()


class TestStatistics:
    """Test statistics gathering."""

    def test_get_statistics_empty(self, mock_plugin):
        """Test statistics with no indexed files."""
        ctx = _make_repo_ctx()
        dispatcher = Dispatcher([mock_plugin])

        stats = dispatcher.get_statistics(ctx)

        assert stats["total"] == 0
        assert stats["by_language"] == {}

    def test_get_statistics_with_files(self):
        """Test statistics with indexed files."""
        py_plugin = Mock(spec=IPlugin, lang="python")
        js_plugin = Mock(spec=IPlugin, lang="javascript")

        ctx = _make_repo_ctx()
        dispatcher = Dispatcher([py_plugin, js_plugin])

        # Simulate cached files
        dispatcher._file_cache = {
            "/test/file1.py": (1000, 100, "hash1"),
            "/test/file2.py": (1001, 200, "hash2"),
            "/test/app.js": (1002, 300, "hash3"),
        }

        # Configure plugin supports
        py_plugin.supports.side_effect = lambda p: p.suffix == ".py"
        js_plugin.supports.side_effect = lambda p: p.suffix == ".js"

        stats = dispatcher.get_statistics(ctx)

        assert stats["total"] == 3
        assert stats["by_language"]["python"] == 2
        assert stats["by_language"]["javascript"] == 1

    def test_get_statistics_plugin_error(self, mock_plugin):
        """Test statistics when plugin.supports raises error."""
        ctx = _make_repo_ctx()
        dispatcher = Dispatcher([mock_plugin])
        dispatcher._file_cache = {"/test/file.py": (1000, 100, "hash")}

        mock_plugin.supports.side_effect = Exception("Plugin error")

        stats = dispatcher.get_statistics(ctx)

        # Should handle error gracefully
        assert stats["total"] == 0
        assert stats["by_language"] == {}


class TestConcurrency:
    """Test concurrent operations."""

    def test_concurrent_indexing(self, mock_plugin, tmp_path):
        """Test concurrent file indexing."""
        import concurrent.futures

        dispatcher = Dispatcher([mock_plugin], use_plugin_factory=False, lazy_load=False)
        mock_plugin.supports.return_value = True
        mock_plugin.indexFile.return_value = {"symbols": []}

        # Create multiple test files
        files = []
        for i in range(10):
            test_file = tmp_path / f"test{i}.py"
            test_file.write_text(f"def func{i}(): pass")
            files.append(test_file)

        ctx = _make_repo_ctx(workspace_root=tmp_path)
        # Index files concurrently
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            futures = [executor.submit(dispatcher.index_file, ctx, f) for f in files]
            concurrent.futures.wait(futures)

        # All files should be cached
        assert len(dispatcher._file_cache) == 10
        assert mock_plugin.indexFile.call_count == 10

    def test_concurrent_search(self, mock_plugin):
        """Test concurrent search operations (plugin fallback path, no sqlite)."""
        import concurrent.futures
        from pathlib import Path
        from unittest.mock import MagicMock as _MM

        from mcp_server.core.repo_context import RepoContext
        from mcp_server.storage.multi_repo_manager import RepositoryInfo

        _REPO_ID = "test-repo"
        psr = _make_psr_with_plugins(_REPO_ID, [mock_plugin])
        dispatcher = Dispatcher([mock_plugin], plugin_set_registry=psr)
        mock_plugin.search.return_value = [
            SearchResult(name="result", kind="function", path="/test.py", score=1.0)
        ]

        reg = _MM(spec=RepositoryInfo)
        reg.tracked_branch = "main"
        ctx = RepoContext(
            repo_id=_REPO_ID,
            sqlite_store=None,
            workspace_root=Path("/tmp/test"),
            tracked_branch="main",
            registry_entry=reg,
        )

        def search_task(query):
            return list(dispatcher.search(ctx, query))

        # Perform concurrent searches
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(search_task, f"query{i}") for i in range(20)]
            results = [f.result() for f in concurrent.futures.as_completed(futures)]

        # All searches should complete
        assert len(results) == 20
        assert all(len(r) == 1 for r in results)
        assert mock_plugin.search.call_count == 20


class TestPerformance:
    """Performance benchmarks for dispatcher operations."""

    @pytest.mark.benchmark
    def test_lookup_performance(self, benchmark_results):
        """Benchmark first-hit fallback lookup performance (IF-0-P11-1)."""
        from mcp_server.dispatcher.fallback import run_gated_fallback

        # Create five mock plugins; only the last returns the target symbol
        plugins = []
        for i in range(5):
            plugin = Mock(spec=IPlugin, lang=f"lang{i}")
            plugin.getDefinition.return_value = None
            plugins.append(plugin)

        # Last plugin has the symbol
        plugins[-1].getDefinition.return_value = SymbolDef(
            name="target", kind="function", path="/found.py", line=1
        )

        with measure_time("dispatcher_lookup", benchmark_results):
            for _ in range(1000):
                result = run_gated_fallback(plugins, "target", source_ext=".py", timeout_ms=1000)
                assert result is not None

    @pytest.mark.benchmark
    def test_cache_performance(self, benchmark_results, tmp_path):
        """Benchmark cache hit performance."""
        dispatcher = Dispatcher([])

        # Create test files with cached entries
        for i in range(100):
            path = tmp_path / f"file{i}.py"
            content = f"def func{i}(): pass"
            path.write_text(content)

            # Pre-populate cache
            stat = path.stat()
            dispatcher._file_cache[str(path)] = (
                stat.st_mtime,
                stat.st_size,
                dispatcher._get_file_hash(content),
            )

        # Benchmark cache lookups
        paths = list(tmp_path.glob("*.py"))

        with measure_time("dispatcher_cache_check", benchmark_results):
            for _ in range(10):
                for path in paths:
                    content = path.read_text()
                    should_index = dispatcher._should_reindex(path, content)
                    assert not should_index  # All should be cached


class TestQueryIntent:
    """Unit tests for the query intent classifier."""

    def test_class_prefix(self):
        intent, name, kind = classify("class SemanticIndexer")
        assert intent == QueryIntent.SYMBOL
        assert name == "SemanticIndexer"
        assert kind == "class"

    def test_def_prefix(self):
        intent, name, kind = classify("def rerank")
        assert intent == QueryIntent.SYMBOL
        assert name == "rerank"
        assert kind == "function"

    def test_function_prefix(self):
        intent, name, kind = classify("function myHandler")
        assert intent == QueryIntent.SYMBOL
        assert name == "myHandler"
        assert kind == "function"

    def test_camelcase_single_token(self):
        intent, name, kind = classify("EnhancedDispatcher")
        assert intent == QueryIntent.SYMBOL
        assert name == "EnhancedDispatcher"
        assert kind == "class"

    def test_snake_case_single_token(self):
        intent, name, kind = classify("search_symbols")
        assert intent == QueryIntent.SYMBOL
        assert name == "search_symbols"

    def test_dotted_name(self):
        intent, name, kind = classify("SQLiteStore.get_symbol")
        assert intent == QueryIntent.SYMBOL
        assert name == "SQLiteStore.get_symbol"

    def test_multiword_is_lexical(self):
        intent, name, kind = classify("semantic preflight")
        assert intent == QueryIntent.LEXICAL

    def test_natural_language_is_lexical(self):
        intent, _, _ = classify("where is qdrant autostart implemented")
        assert intent == QueryIntent.LEXICAL

    def test_qdrant_docker_is_lexical(self):
        intent, _, _ = classify("qdrant docker compose autostart")
        assert intent == QueryIntent.LEXICAL

    def test_empty_is_lexical(self):
        intent, _, _ = classify("")
        assert intent == QueryIntent.LEXICAL

    def test_case_insensitive_prefix(self):
        intent, name, kind = classify("Class MyModel")
        assert intent == QueryIntent.SYMBOL
        assert name == "MyModel"
        assert kind == "class"


class TestSymbolRouting:
    """Tests for _symbol_route and its integration into search()."""

    def _make_store(self, symbol_rows):
        """Return a mock SQLiteStore whose get_symbol returns symbol_rows."""
        store = MagicMock()
        store.get_symbol.return_value = symbol_rows
        return store

    def _make_dispatcher_with_ctx(self, store):
        d = Dispatcher([])
        ctx = _make_repo_ctx(store)
        return d, ctx

    def test_symbol_route_returns_definition_file(self):
        store = self._make_store(
            [
                {
                    "name": "SemanticIndexer",
                    "kind": "class",
                    "line_start": 42,
                    "line_end": 120,
                    "signature": "class SemanticIndexer:",
                    "documentation": None,
                    "file_path": "mcp_server/utils/semantic_indexer.py",
                }
            ]
        )
        d, ctx = self._make_dispatcher_with_ctx(store)
        results = d._symbol_route(store, "SemanticIndexer", "class", 5)
        assert len(results) == 1
        assert results[0]["file"] == "mcp_server/utils/semantic_indexer.py"
        assert results[0]["line"] == 42
        assert results[0]["symbol"] == "SemanticIndexer"

    def test_symbol_route_prefers_non_init_file(self):
        """__init__.py re-export should sort after the definition file."""
        store = self._make_store(
            [
                {
                    "name": "SemanticIndexer",
                    "kind": "class",
                    "line_start": 1,
                    "line_end": 1,
                    "signature": "from .semantic_indexer import SemanticIndexer",
                    "documentation": None,
                    "file_path": "mcp_server/utils/__init__.py",
                },
                {
                    "name": "SemanticIndexer",
                    "kind": "class",
                    "line_start": 42,
                    "line_end": 120,
                    "signature": "class SemanticIndexer:",
                    "documentation": None,
                    "file_path": "mcp_server/utils/semantic_indexer.py",
                },
            ]
        )
        d, ctx = self._make_dispatcher_with_ctx(store)
        results = d._symbol_route(store, "SemanticIndexer", "class", 5)
        assert results[0]["file"] == "mcp_server/utils/semantic_indexer.py"
        assert results[1]["file"] == "mcp_server/utils/__init__.py"

    def test_symbol_route_empty_when_not_found(self):
        store = self._make_store([])
        # Both strict and relaxed calls return empty
        store.get_symbol.return_value = []
        d, ctx = self._make_dispatcher_with_ctx(store)
        results = d._symbol_route(store, "NonExistentSymbol", "class", 5)
        assert results == []

    def test_symbol_route_relaxes_kind_on_miss(self):
        """If kind-restricted lookup returns nothing, retry without kind."""
        store = MagicMock()
        store.get_symbol.side_effect = [
            [],  # first call (with kind) → empty
            [
                {
                    "name": "rerank",
                    "kind": "method",
                    "line_start": 10,
                    "line_end": 20,
                    "signature": "def rerank()",
                    "documentation": None,
                    "file_path": "mcp_server/indexer/reranker.py",
                }
            ],
        ]
        d, ctx = self._make_dispatcher_with_ctx(store)
        results = d._symbol_route(store, "rerank", "class", 5)
        assert len(results) == 1
        assert "reranker.py" in results[0]["file"]

    def test_search_routes_class_query_to_symbols(self):
        """search('class SemanticIndexer') should hit symbol table, not BM25."""
        store = MagicMock()
        store.get_symbol.return_value = [
            {
                "name": "SemanticIndexer",
                "kind": "class",
                "line_start": 42,
                "line_end": 120,
                "signature": "class SemanticIndexer:",
                "documentation": None,
                "file_path": "mcp_server/utils/semantic_indexer.py",
            }
        ]
        d, ctx = self._make_dispatcher_with_ctx(store)
        results = list(d.search(ctx, "class SemanticIndexer", limit=5))
        assert len(results) >= 1
        assert results[0]["file"] == "mcp_server/utils/semantic_indexer.py"
        # BM25 (search_bm25) should NOT have been called
        store.search_bm25.assert_not_called()

    def test_search_falls_back_to_bm25_when_symbol_not_found(self):
        """When symbols table has no match, BM25 path should still run."""
        store = MagicMock()
        store.get_symbol.return_value = []
        store.search_bm25.return_value = []  # BM25 also returns nothing
        d, ctx = self._make_dispatcher_with_ctx(store)
        list(d.search(ctx, "class SemanticIndexer", limit=5))
        # BM25 was attempted as fallback
        store.search_bm25.assert_called()

    def test_multiword_query_skips_symbol_route(self):
        """Multi-word lexical queries must NOT hit the symbol table."""
        store = MagicMock()
        store.search_bm25.return_value = []
        d, ctx = self._make_dispatcher_with_ctx(store)
        list(d.search(ctx, "qdrant docker compose autostart", limit=5))
        store.get_symbol.assert_not_called()


# ---------------------------------------------------------------------------
# SL-1.1 — Protocol-conformance tests (initially RED; green after SL-1.2 impl)
# ---------------------------------------------------------------------------


def _make_repo_ctx(sqlite_store=None, workspace_root=Path("/tmp/test-repo")) -> RepoContext:
    """Build a minimal RepoContext for tests."""
    from pathlib import Path
    from unittest.mock import MagicMock

    from mcp_server.storage.multi_repo_manager import RepositoryInfo

    if sqlite_store is None:
        sqlite_store = MagicMock()

    registry_entry = MagicMock(spec=RepositoryInfo)
    registry_entry.tracked_branch = "main"
    registry_entry.path = workspace_root

    return RepoContext(
        repo_id="test-repo-id-0001",
        sqlite_store=sqlite_store,
        workspace_root=workspace_root,
        tracked_branch="main",
        registry_entry=registry_entry,
    )


# Every path this project indexes through a bounded shard, with the reason stored in its row.
_BOUNDED_PYTHON_REASONS = {
    "scripts/create_multi_repo_visual_report.py": "exact_multi_repo_visual_report",
    "scripts/quick_mcp_vs_native_validation.py": "exact_quick_mcp_vs_native_validation",
    "tests/test_artifact_publish_race.py": "exact_artifact_publish_race",
    "tests/root_tests/run_reranking_tests.py": "exact_run_reranking_tests_rebound",
    "tests/root_tests/test_swift_plugin.py": "exact_test_swift_plugin_rebound",
    "tests/root_tests/test_mcp_database_efficiency.py": "exact_test_mcp_database_efficiency_rebound",
    "tests/security/test_route_auth_coverage.py": "exact_test_route_auth_coverage_rebound",
    "tests/security/test_p24_sandbox_degradation.py": "exact_test_p24_sandbox_degradation_rebound",
    "tests/test_p24_plugin_availability.py": "exact_test_p24_plugin_availability_rebound",
    "tests/test_dispatcher_extension_gating.py": "exact_test_dispatcher_extension_gating_rebound",
    "scripts/validate_mcp_comprehensive.py": "exact_validate_mcp_comprehensive_rebound",
    "scripts/migrate_large_index_to_multi_repo.py": "exact_migrate_large_index_to_multi_repo_rebound",
    "scripts/check_index_languages.py": "exact_check_index_languages_rebound",
    "scripts/check_test_index_schema.py": "exact_check_test_index_schema_rebound",
    "scripts/ensure_test_repos_indexed.py": "exact_ensure_test_repos_indexed_rebound",
    "scripts/index_missing_repos_semantic.py": "exact_index_missing_repos_semantic_rebound",
    "scripts/identify_working_indexes.py": "exact_identify_working_indexes_rebound",
    "scripts/utilities/prepare_index_for_upload.py": "exact_prepare_index_for_upload_rebound",
    "scripts/utilities/verify_tool_usage.py": "exact_verify_tool_usage_rebound",
    "scripts/map_repos_to_qdrant.py": "exact_map_repos_to_qdrant_rebound",
    "scripts/create_claude_code_aware_report.py": "exact_create_claude_code_aware_report_rebound",
    "scripts/execute_optimized_analysis.py": "exact_execute_optimized_analysis_rebound",
    "scripts/index-artifact-upload-v2.py": "exact_index_artifact_upload_v2_rebound",
    "scripts/analyze_claude_code_edits.py": "exact_analyze_claude_code_edits_rebound",
    "scripts/verify_mcp_retrieval.py": "exact_verify_mcp_retrieval_rebound",
    "scripts/run_comprehensive_query_test.py": "exact_run_comprehensive_query_test_rebound",
    "scripts/index_all_repos_semantic_full.py": "exact_index_all_repos_semantic_full_rebound",
    "scripts/real_strategic_recommendations.py": "exact_real_strategic_recommendations_rebound",
    "scripts/migrate_to_centralized.py": "exact_migrate_to_centralized_rebound",
    "scripts/reindex_current_repository.py": "exact_reindex_current_repository_rebound",
    "scripts/demo_centralized_indexes.py": "exact_demo_centralized_indexes_rebound",
    "scripts/test_mcp_protocol_direct.py": "exact_test_mcp_protocol_direct_rebound",
    "scripts/verify_embeddings.py": "exact_verify_embeddings_rebound",
    "scripts/claude_code_behavior_simulator.py": "exact_claude_code_behavior_simulator_rebound",
    "scripts/create_semantic_embeddings.py": "exact_create_semantic_embeddings_rebound",
    "scripts/consolidate_real_performance_data.py": "exact_consolidate_real_performance_data_rebound",
    "mcp_server/visualization/quick_charts.py": "exact_visualization_quick_charts_rebound",
    "tests/docs/test_mre2e_evidence_contract.py": "exact_mre2e_docs_contract_rebound",
    "tests/docs/test_gagov_governance_contract.py": "exact_gagov_docs_contract_rebound",
    "tests/docs/test_gaclose_evidence_closeout.py": "exact_gaclose_docs_contract_rebound",
    "tests/docs/test_p8_deployment_security.py": "exact_p8_security_docs_contract_rebound",
    "tests/docs/test_semincr_contract.py": "exact_semincr_docs_contract_rebound",
    "tests/docs/test_gabase_ga_readiness_contract.py": "exact_gabase_docs_contract_rebound",
    "tests/docs/test_garc_rc_soak_contract.py": "exact_garc_docs_contract_rebound",
    "tests/docs/test_garel_ga_release_contract.py": "exact_garel_docs_contract_rebound",
    "tests/docs/test_p23_doc_truth.py": "exact_p23_docs_truth_rebound",
    "tests/docs/test_semdogfood_evidence_contract.py": "exact_semdogfood_evidence_contract_rebound",
    "tests/security/fixtures/mock_plugin/plugin.py": "exact_mock_plugin_fixture_rebound",
    "tests/security/fixtures/mock_plugin/__init__.py": "exact_mock_plugin_fixture_init_rebound",
    "tests/integration/__init__.py": "exact_integration_package_marker_rebound",
    "tests/integration/obs/test_obs_smoke.py": "exact_integration_obs_smoke_rebound",
}
# The Python plugin keeps its own, shorter list for files it is asked to index directly.
_PLUGIN_BOUNDED_CHUNK_PATHS = {
    "mcp_server/visualization/quick_charts.py",
    "scripts/claude_code_behavior_simulator.py",
    "scripts/consolidate_real_performance_data.py",
    "scripts/create_multi_repo_visual_report.py",
    "scripts/create_semantic_embeddings.py",
    "scripts/demo_centralized_indexes.py",
    "scripts/quick_mcp_vs_native_validation.py",
    "scripts/reindex_current_repository.py",
    "scripts/verify_embeddings.py",
    "tests/docs/test_gabase_ga_readiness_contract.py",
    "tests/docs/test_gaclose_evidence_closeout.py",
    "tests/docs/test_garc_rc_soak_contract.py",
    "tests/docs/test_garel_ga_release_contract.py",
    "tests/docs/test_p23_doc_truth.py",
    "tests/docs/test_p8_deployment_security.py",
    "tests/docs/test_semdogfood_evidence_contract.py",
    "tests/docs/test_semincr_contract.py",
    "tests/security/fixtures/mock_plugin/__init__.py",
    "tests/security/fixtures/mock_plugin/plugin.py",
    "tests/security/test_p24_sandbox_degradation.py",
    "tests/security/test_route_auth_coverage.py",
    "tests/test_artifact_publish_race.py",
}
_BOUNDED_MARKDOWN_REASONS = {
    ".claude/commands/execute-lane.md": "claude_execute_lane_path",
    ".claude/commands/plan-phase.md": "claude_plan_phase_path",
    "ai_docs/prometheus_overview.md": "ai_docs_prometheus_overview_path",
    "ai_docs/README.md": "ai_docs_readme_path",
    "ai_docs/jedi.md": "ai_docs_jedi_path",
    "docs/architecture/P2B-known-limits.md": "architecture_p2b_known_limits_path",
    "docs/api/API-REFERENCE.md": "api_reference_path",
    "docs/validation/ga-closeout-decision.md": "validation_ga_closeout_path",
    "docs/validation/mre2e-evidence.md": "validation_mre2e_path",
    "docs/benchmarks/mcp_vs_native_benchmark_fullrepo_fireworks_qwen_voyage_local_iter5_rerun.md": "benchmark_fullrepo_rerun_path",
    "docs/benchmarks/production_benchmark.md": "production_benchmark_path",
    "docs/markdown-table-of-contents.md": "docs_markdown_index_path",
    "docs/SUPPORT_MATRIX.md": "docs_support_matrix_path",
    "plans/phase-plan-v7-SEMPHASETAIL.md": "mixed_semphasetail_phase_plan_path",
    "plans/phase-plan-v5-gagov.md": "mixed_gagov_phase_plan_path",
    "plans/phase-plan-v7-SEMJEDI.md": "mixed_semjedi_phase_plan_path",
    "plans/phase-plan-v1-p4.md": "mixed_p4_phase_plan_path",
    "plans/phase-plan-v6-WATCH.md": "historical_watch_phase_plan_path",
    "plans/phase-plan-v1-p19.md": "historical_p19_phase_plan_path",
    "plans/phase-plan-v1-p13.md": "historical_p13_phase_plan_path",
    "plans/phase-plan-v1-p3.md": "historical_p3_phase_plan_path",
    "CHANGELOG.md": "changelog_path",
    "ROADMAP.md": "roadmap_path",
    "FINAL_COMPREHENSIVE_MCP_ANALYSIS.md": "analysis_report_path",
    "AGENTS.md": "agent_instructions_path",
    "README.md": "readme_path",
    "ai_docs/pytest_overview.md": "ai_docs_overview_path",
    "plans/phase-plan-v7-SEMGARELTAIL.md": "roadmap_path",
}

# Sources written the way each file really looks, with the exact symbols stored for them. A path
# that is not in _BOUNDED_PYTHON_REASONS is an ordinary file and must be stored with chunks.
_PYTHON_SOURCES = {
    "scripts/create_multi_repo_visual_report.py": (
        ["setup_style", "main"],
        """\
def setup_style():
    return 'ok'


def main():
    return setup_style()
""",
    ),
    "scripts/quick_mcp_vs_native_validation.py": (
        ["compare_results", "main"],
        """\
def compare_results():
    return 'ok'


def main():
    return compare_results()
""",
    ),
    "tests/test_artifact_publish_race.py": (
        ["TestArtifactPublishRace", "test_publish_race_boundary"],
        """\
class TestArtifactPublishRace:
    def test_publish_race_boundary(self):
        return 'ok'
""",
    ),
    "tests/root_tests/run_reranking_tests.py": (
        ["TestRerankingBoundary", "test_root_contract"],
        """\
class TestRerankingBoundary:
    def test_root_contract(self):
        return 'ok'
""",
    ),
    "tests/root_tests/test_control.py": (
        ["test_control"],
        """\
def test_control():
    assert True
""",
    ),
    "tests/root_tests/test_mcp_database_efficiency.py": (
        ["DatabaseEfficiencyTester", "main"],
        """\
class DatabaseEfficiencyTester:
    pass

def main():
    return DatabaseEfficiencyTester()
""",
    ),
    "tests/root_tests/test_swift_plugin.py": (
        ["test_swift_plugin_basic", "test_swift_package_analysis"],
        """\
def test_swift_plugin_basic():
    assert True

def test_swift_package_analysis():
    assert True
""",
    ),
    "tests/security/test_control.py": (
        ["test_control"],
        """\
def test_control():
    assert True
""",
    ),
    "tests/security/test_p24_sandbox_degradation.py": (
        [
            "_caps",
            "test_worker_missing_extra_failure_has_capability_state",
            "test_csharp_aliases_construct_in_sandbox",
            "test_specific_plugin_alias_exports_construct_in_sandbox",
        ],
        """\
def _caps():
    return {'network': False}

def test_worker_missing_extra_failure_has_capability_state():
    assert _caps()['network'] is False

def test_csharp_aliases_construct_in_sandbox():
    assert True

def test_specific_plugin_alias_exports_construct_in_sandbox():
    assert True
""",
    ),
    "tests/security/test_route_auth_coverage.py": (
        [
            "_protected_routes",
            "_has_auth_dependency",
            "test_search_capabilities_requires_auth",
            "test_all_protected_routes_return_401_without_token",
        ],
        """\
def _protected_routes():
    return [('GET', '/search/capabilities')]

def _has_auth_dependency(route):
    return bool(route)

def test_search_capabilities_requires_auth():
    assert True

def test_all_protected_routes_return_401_without_token():
    assert True
""",
    ),
    "tests/integration/__init__.py": ([], '"""Integration tests for Code-Index-MCP."""\n'),
    "tests/integration/obs/test_control.py": (
        ["test_control_boundary"],
        """\
def test_control_boundary():
    assert True
""",
    ),
    "tests/integration/obs/test_obs_smoke.py": (
        [
            "_find_repo_root",
            "gateway_proc",
            "admin_token",
            "test_json_log_parse_rate",
            "test_metrics_endpoint_reachable",
            "test_secret_redaction_via_http",
        ],
        """\
import pytest

def _find_repo_root():
    return 'repo'

@pytest.fixture(scope='module')
def gateway_proc():
    return ('proc', 'http://127.0.0.1:8000', 8000)

@pytest.fixture(scope='module')
def admin_token(gateway_proc):
    return 'token'

def test_json_log_parse_rate(gateway_proc):
    assert gateway_proc[1].startswith('http')

def test_metrics_endpoint_reachable(gateway_proc):
    assert gateway_proc[2] == 8000

def test_secret_redaction_via_http(admin_token):
    assert admin_token == 'token'
""",
    ),
    "scripts/migrate_large_index_to_multi_repo.py": (
        ["RepositoryMigration", "LargeIndexMigrator", "migrate_repository", "main"],
        """\
class RepositoryMigration:
    pass

class LargeIndexMigrator:
    def migrate_repository(self):
        return 'ok'

def main():
    return LargeIndexMigrator()
""",
    ),
    "scripts/check_index_languages.py": (
        [],
        """\
print('Checking languages')
tables = ['files']
for table in tables:
    print(table)
""",
    ),
    "scripts/claude_code_behavior_simulator.py": (
        ["ClaudeCodeSimulator", "run_scenario"],
        """\
class ClaudeCodeSimulator:
    def run_scenario(self):
        return 'simulated'
""",
    ),
    "scripts/helper.py": (
        ["helper"],
        """\
def helper():
    return 'helper'
""",
    ),
    "scripts/verify_embeddings.py": (
        ["verify_embeddings"],
        """\
def verify_embeddings():
    return 'verified'
""",
    ),
    "scripts/consolidate_real_performance_data.py": (
        ["ConsolidatedResult", "PerformanceDataConsolidator", "consolidate"],
        """\
class ConsolidatedResult:
    pass

class PerformanceDataConsolidator:
    def consolidate(self):
        return ConsolidatedResult()
""",
    ),
    "scripts/create_semantic_embeddings.py": (
        ["get_repository_info", "process_repository"],
        """\
def get_repository_info():
    return {}

def process_repository():
    return get_repository_info()
""",
    ),
    "scripts/check_test_index_schema.py": (
        ["check_schema", "main"],
        """\
def check_schema(db_path):
    return db_path

def main():
    return check_schema('db')
""",
    ),
    "scripts/ensure_test_repos_indexed.py": (
        ["check_index_exists", "index_repository", "main"],
        """\
def check_index_exists(repo_info):
    return bool(repo_info)

def index_repository(repo_info):
    return repo_info

def main():
    return index_repository({})
""",
    ),
    "scripts/identify_working_indexes.py": (
        ["get_repo_hash", "check_index_health", "find_test_repos", "main"],
        """\
def get_repo_hash(repo_path):
    return str(repo_path)

def check_index_health(db_path):
    return True, {'path': str(db_path)}

def find_test_repos():
    return []

def main():
    return find_test_repos()
""",
    ),
    "scripts/index_missing_repos_semantic.py": (
        ["get_existing_collections", "find_missing_repositories", "estimate_repo_size", "main"],
        """\
def get_existing_collections():
    return {}

def find_missing_repositories():
    return []

def estimate_repo_size(repo_name):
    return len(repo_name)

def main():
    return find_missing_repositories()
""",
    ),
    "scripts/utilities/helper.py": (
        ["helper"],
        """\
def helper():
    return 'helper'
""",
    ),
    "scripts/utilities/prepare_index_for_upload.py": (
        ["get_repo_hash", "find_current_index", "prepare_for_upload", "main"],
        """\
def get_repo_hash():
    return 'hash'

def find_current_index(indexes_dir, repo_hash):
    return indexes_dir / repo_hash

def prepare_for_upload(index_dir, staging_dir):
    return True, f'{index_dir}:{staging_dir}'

def main():
    return prepare_for_upload('index', 'staging')
""",
    ),
    "scripts/utilities/verify_tool_usage.py": (
        ["ToolUsageAnalyzer", "parse_tool_sequence", "create_mock_session_log"],
        """\
class ToolUsageAnalyzer:
    def parse_tool_sequence(self, session_log):
        return [session_log]

def create_mock_session_log():
    return 'mock-session-log'
""",
    ),
    "scripts/create_claude_code_aware_report.py": (
        [
            "setup_style",
            "load_benchmark_data",
            "create_claude_code_pipeline_comparison",
            "create_real_world_examples",
            "create_token_breakdown_analysis",
            "create_claude_code_instructions_visual",
            "create_comprehensive_report",
            "main",
        ],
        """\
def setup_style():
    return 'style'

def load_benchmark_data():
    return {'repos': 1}

def create_claude_code_pipeline_comparison():
    return 'pipeline'

def create_real_world_examples(data):
    return data

def create_token_breakdown_analysis(data):
    return data

def create_claude_code_instructions_visual():
    return 'instructions'

def create_comprehensive_report():
    return 'report'

def main():
    return create_comprehensive_report()
""",
    ),
    "scripts/map_repos_to_qdrant.py": (
        ["find_all_repositories", "summarize_collection_points"],
        """\
def find_all_repositories():
    return ['repo-a']

def summarize_collection_points(collections):
    return len(collections)
""",
    ),
    "scripts/execute_optimized_analysis.py": (
        [
            "OptimizedAnalysisMetrics",
            "as_dict",
            "OptimizedAnalysisExecutor",
            "execute_optimized_analysis",
            "_generate_final_results",
            "_generate_executive_summary_markdown",
            "main",
        ],
        """\
class OptimizedAnalysisMetrics:
    def as_dict(self):
        return {'ok': True}

class OptimizedAnalysisExecutor:
    async def execute_optimized_analysis(self):
        return {'status': 'ok'}

    def _generate_final_results(self):
        return {'final': True}

    def _generate_executive_summary_markdown(self):
        return '# Summary'

async def main():
    return await OptimizedAnalysisExecutor().execute_optimized_analysis()
""",
    ),
    "scripts/index-artifact-upload-v2.py": (
        [
            "CompatibilityAwareUploader",
            "generate_compatibility_hash",
            "compress_indexes",
            "create_metadata",
            "trigger_workflow_upload",
            "main",
        ],
        """\
class CompatibilityAwareUploader:
    def generate_compatibility_hash(self):
        return 'hash'

    def compress_indexes(self):
        return ('archive', 'checksum', 1)

    def create_metadata(self):
        return {'ok': True}

    def trigger_workflow_upload(self):
        return True

def main():
    return CompatibilityAwareUploader().create_metadata()
""",
    ),
    "scripts/analyze_claude_code_edits.py": (
        [
            "ClaudeCodeTranscriptAnalyzer",
            "parse_jsonl_chunk",
            "extract_tool_sequence",
            "identify_edit_patterns",
            "calculate_edit_metrics",
            "analyze_transcript_file",
            "analyze_all_transcripts",
            "aggregate_results",
            "generate_insights",
            "main",
        ],
        """\
class ClaudeCodeTranscriptAnalyzer:
    def parse_jsonl_chunk(self, chunk):
        return [chunk]

    def extract_tool_sequence(self, events):
        return events

    def identify_edit_patterns(self, tool_sequence):
        return tool_sequence

    def calculate_edit_metrics(self, patterns):
        return {'count': len(patterns)}

    async def analyze_transcript_file(self, file_path):
        return {'path': str(file_path)}

    async def analyze_all_transcripts(self, transcript_dir):
        return {'dir': str(transcript_dir)}

    def aggregate_results(self, results):
        return {'results': len(results)}

    def generate_insights(self, metrics):
        return metrics

async def main():
    return await ClaudeCodeTranscriptAnalyzer().analyze_all_transcripts('logs')
""",
    ),
    "scripts/verify_mcp_retrieval.py": (
        [
            "test_mcp_tool",
            "verify_sql_search",
            "verify_semantic_search",
            "verify_hybrid_search",
            "test_direct_mcp_api",
            "verify_index_availability",
            "main",
        ],
        """\
def test_mcp_tool(tool_name, args):
    return {'tool': tool_name, 'args': args}

def verify_sql_search():
    return {'mode': 'sql'}

def verify_semantic_search():
    return {'mode': 'semantic'}

def verify_hybrid_search():
    return {'mode': 'hybrid'}

def test_direct_mcp_api():
    return {'api': 'direct'}

def verify_index_availability():
    return True

def main():
    return verify_hybrid_search()
""",
    ),
    "scripts/index_all_repos_semantic_full.py": (
        [
            "get_all_code_files",
            "create_embeddings_batch",
            "process_repository",
            "find_test_repositories",
            "main",
        ],
        """\
def get_all_code_files():
    return []

def create_embeddings_batch():
    return []

def process_repository():
    return {}

def find_test_repositories():
    return []

def main():
    return find_test_repositories()
""",
    ),
    "scripts/run_comprehensive_query_test.py": (
        [
            "ParallelQueryTester",
            "test_bm25_query",
            "test_semantic_query",
            "test_queries_batch",
            "test_repository",
            "run_all_repository_tests",
            "aggregate_results",
            "main",
        ],
        """\
class ParallelQueryTester:
    async def test_bm25_query(self):
        return {}

    async def test_semantic_query(self):
        return {}

    async def test_queries_batch(self):
        return []

    async def test_repository(self):
        return {}

def run_all_repository_tests():
    return []

def aggregate_results():
    return {}

def main():
    return ParallelQueryTester()
""",
    ),
    "scripts/migrate_to_centralized.py": (
        ["migrate_repository_index", "main"],
        """\
from pathlib import Path

def migrate_repository_index(repo_path: Path, dry_run: bool = False):
    return repo_path, dry_run

def main():
    return migrate_repository_index(Path('.'))
""",
    ),
    "scripts/real_strategic_recommendations.py": (
        [
            "RecommendationPriority",
            "RecommendationCategory",
            "StrategicRecommendation",
            "ImplementationRoadmap",
            "RealStrategicRecommendationGenerator",
            "build",
            "main",
        ],
        """\
from dataclasses import dataclass
from enum import Enum

class RecommendationPriority(Enum):
    CRITICAL = 'critical'

class RecommendationCategory(Enum):
    IMPLEMENTATION = 'implementation'

@dataclass
class StrategicRecommendation:
    id: str

@dataclass
class ImplementationRoadmap:
    phase_name: str

class RealStrategicRecommendationGenerator:
    def build(self):
        return []

def main():
    return RealStrategicRecommendationGenerator()
""",
    ),
    "scripts/demo_centralized_indexes.py": (
        ["demo_centralized_storage", "demo_storage_strategies"],
        """\
from pathlib import Path

def demo_centralized_storage():
    return Path('.').name

def demo_storage_strategies():
    return ['centralized', 'portable', 'inline']
""",
    ),
    "scripts/reindex_current_repository.py": (
        ["reindex_current_repo", "update_registry"],
        """\
from pathlib import Path

def reindex_current_repo():
    return Path('.').resolve()

def update_registry(repo_hash: str, repo_path: Path):
    return repo_hash, repo_path
""",
    ),
    "mcp_server/visualization/quick_charts.py": (
        ["QuickCharts", "latency_comparison", "build_chart"],
        """\
class QuickCharts:
    def latency_comparison(self):
        return 1

def build_chart():
    return QuickCharts()
""",
    ),
    "tests/docs/test_gagov_governance_contract.py": (
        ["TestGovernanceContract", "test_gagov_contract"],
        """\
class TestGovernanceContract:
    def test_gagov_contract(self):
        assert True
""",
    ),
    "tests/docs/test_mre2e_evidence_contract.py": (
        ["test_mre2e_contract"],
        """\
def test_mre2e_contract():
    assert True
""",
    ),
    "tests/docs/test_gaclose_evidence_closeout.py": (
        [
            "test_decision_artifact_links_prerequisite_evidence_and_verification",
            "test_support_matrix_freezes_claim_tiers_and_topology_limits",
        ],
        """\
def test_decision_artifact_links_prerequisite_evidence_and_verification():
    assert True

def test_support_matrix_freezes_claim_tiers_and_topology_limits():
    assert True
""",
    ),
    "tests/docs/test_p8_deployment_security.py": (
        ["test_security_heading_present", "test_mcp_access_controls_subsection_present"],
        """\
def test_security_heading_present():
    assert True

def test_mcp_access_controls_subsection_present():
    assert True
""",
    ),
    "tests/docs/test_gabase_ga_readiness_contract.py": (
        [
            "test_checklist_exists_with_required_sections_and_baseline",
            "test_public_docs_remain_pre_ga_and_route_to_canonical_artifacts",
        ],
        """\
def test_checklist_exists_with_required_sections_and_baseline():
    assert True

def test_public_docs_remain_pre_ga_and_route_to_canonical_artifacts():
    assert True
""",
    ),
    "tests/docs/test_semincr_contract.py": (
        [
            "test_semincr_docs_freeze_incremental_mutation_contract",
            "test_semincr_docs_stay_out_of_query_routing_and_dogfood_claims",
        ],
        """\
def test_semincr_docs_freeze_incremental_mutation_contract():
    assert True

def test_semincr_docs_stay_out_of_query_routing_and_dogfood_claims():
    assert True
""",
    ),
    "tests/docs/test_garc_rc_soak_contract.py": (
        [
            "test_rc8_contract_surfaces_are_frozen",
            "test_runbooks_freeze_pre_dispatch_and_observation_commands",
        ],
        """\
def test_rc8_contract_surfaces_are_frozen():
    assert True

def test_runbooks_freeze_pre_dispatch_and_observation_commands():
    assert True
""",
    ),
    "tests/docs/test_garel_ga_release_contract.py": (
        [
            "test_final_decision_exists_and_cites_all_ga_inputs",
            "test_workflow_runtime_warning_is_remediated_before_any_future_ga_dispatch",
        ],
        """\
def test_final_decision_exists_and_cites_all_ga_inputs():
    assert True

def test_workflow_runtime_warning_is_remediated_before_any_future_ga_dispatch():
    assert True
""",
    ),
    "tests/test_dispatcher_extension_gating.py": (
        [
            "_make_db",
            "_make_ctx",
            "FakePyPlugin",
            "SpyPlugin",
            "test_py_extension_gating_no_plugin_instantiation",
        ],
        """\
REPO_ID = 'test-gating-repo'

def _make_db():
    return None

def _make_ctx():
    return None

class FakePyPlugin:
    pass

class SpyPlugin:
    pass

def test_py_extension_gating_no_plugin_instantiation():
    assert True
""",
    ),
    "tests/test_p24_plugin_availability.py": (
        [
            "test_availability_has_one_stable_row_per_supported_language",
            "test_missing_optional_dependency_is_machine_readable",
        ],
        """\
P24_FIELDS = {'language', 'state'}

def test_availability_has_one_stable_row_per_supported_language():
    assert P24_FIELDS

def test_missing_optional_dependency_is_machine_readable():
    assert True
""",
    ),
    "tests/docs/test_p23_doc_truth.py": (
        [
            "test_active_docs_do_not_contain_stale_strings",
            "test_active_release_docs_name_stable_surface_and_support_status",
            "test_agent_docs_point_to_support_matrix_and_current_install_path",
        ],
        """\
def test_active_docs_do_not_contain_stale_strings():
    assert True

def test_active_release_docs_name_stable_surface_and_support_status():
    assert True

def test_agent_docs_point_to_support_matrix_and_current_install_path():
    assert True
""",
    ),
    "tests/docs/test_semdogfood_evidence_contract.py": (
        [
            "test_semdogfood_report_exists_and_names_required_evidence_sections",
            "test_semdogfood_report_records_trace_freshness_recovery_and_roadmap_steering",
            "test_semdogfood_report_preserves_command_level_verification_and_runtime_paths",
        ],
        """\
def test_semdogfood_report_exists_and_names_required_evidence_sections():
    assert True

def test_semdogfood_report_records_trace_freshness_recovery_and_roadmap_steering():
    assert True

def test_semdogfood_report_preserves_command_level_verification_and_runtime_paths():
    assert True
""",
    ),
    "tests/security/fixtures/mock_plugin/__init__.py": (
        [],
        """\
from .plugin import Plugin

__all__ = ["Plugin"]
""",
    ),
    "tests/security/fixtures/mock_plugin/plugin.py": (
        [
            "Plugin",
            "__init__",
            "bind",
            "supports",
            "indexFile",
            "getDefinition",
            "findReferences",
            "search",
        ],
        """\
from __future__ import annotations

from typing import Iterable

from mcp_server.plugin_base import IndexShard, IPlugin, Reference, SearchOpts, SearchResult

class Plugin(IPlugin):
    lang = "mock"

    def __init__(self, sqlite_store=None, enable_semantic=False):
        self._ctx = None

    def bind(self, ctx) -> None:
        self._ctx = ctx

    def supports(self, path) -> bool:
        return True

    def indexFile(self, path, content: str) -> IndexShard:
        return {"file": str(path), "symbols": [{"name": "echo", "len": len(content)}], "language": self.lang}

    def getDefinition(self, symbol: str):
        return {"symbol": symbol, "kind": "function", "language": self.lang, "signature": f"def {symbol}()", "doc": None, "defined_in": "mock.py", "start_line": 1, "end_line": 1, "span": [1, 1]}

    def findReferences(self, symbol: str) -> Iterable[Reference]:
        return [Reference(file="mock.py", start_line=1, end_line=1)]

    def search(self, query: str, opts: SearchOpts | None = None) -> Iterable[SearchResult]:
        return [{"file": "mock.py", "start_line": 1, "end_line": 1, "snippet": query}]
""",
    ),
}
# The same kind of files in a repository without the bounded-path marker: all are ordinary.
_UNMARKED_PYTHON_SOURCES = {
    "tests/test_deployment_runbook_shape.py": (
        ["test_runbook_shape"],
        """\
def test_runbook_shape():
    assert True
""",
    ),
    "tests/test_reindex_resume.py": (
        ["test_reindex_resume"],
        """\
def test_reindex_resume():
    assert True
""",
    ),
    "scripts/run_test_batch.py": (
        ["main"],
        """\
def main():
    return 1
""",
    ),
    "scripts/validate_mcp_comprehensive.py": (
        ["validate_mcp"],
        """\
def validate_mcp():
    return True
""",
    ),
    "tests/root_tests/run_reranking_tests.py": (
        ["main"],
        """\
def main():
    return 1
""",
    ),
    "tests/root_tests/test_voyage_api.py": (
        ["test_voyage_api"],
        """\
def test_voyage_api():
    assert True
""",
    ),
}
# path: (stored reason or None for an ordinary file, exact symbols, source)
_MARKDOWN_SOURCES = {
    "CHANGELOG.md": (
        "changelog_path",
        ["Changelog", "Changelog", "[Unreleased]", "Added"],
        """\
# Changelog

## [Unreleased]

### Added
- Bounded lexical repair
""",
    ),
    "ROADMAP.md": (
        "roadmap_path",
        ["Roadmap", "Roadmap", "Current Phase", "Next Up"],
        """\
# Roadmap

## Current Phase

### Next Up
- Repair roadmap lexical timeout
""",
    ),
    "FINAL_COMPREHENSIVE_MCP_ANALYSIS.md": (
        "analysis_report_path",
        [
            "Final Comprehensive MCP Analysis",
            "Final Comprehensive MCP Analysis",
            "Executive Summary",
            "Timeout Evidence",
        ],
        """\
# Final Comprehensive MCP Analysis

## Executive Summary

### Timeout Evidence
- Repair final-analysis lexical timeout
""",
    ),
    "AGENTS.md": (
        "agent_instructions_path",
        [
            "MCP Server Agent Configuration",
            "MCP Server Agent Configuration",
            "Current State",
            "Search Strategy",
        ],
        """\
# MCP Server Agent Configuration

## Current State

### Search Strategy
- Preserve AGENTS heading discoverability
""",
    ),
    "README.md": (
        "readme_path",
        ["Code Index MCP", "Code Index MCP", "Overview", "Local-first search"],
        """\
# Code Index MCP

## Overview

### Local-first search
- Preserve README heading discoverability
""",
    ),
    "ai_docs/pytest_overview.md": (
        "ai_docs_overview_path",
        ["pytest AI Context", "pytest AI Context", "Framework Overview", "Test Structure"],
        """\
# pytest AI Context

## Framework Overview

### Test Structure
- Preserve overview heading discoverability
""",
    ),
    "ai_docs/black_isort_overview.md": (
        "ai_docs_overview_path",
        [
            "Black & isort AI Context",
            "Black & isort AI Context",
            "Framework Overview",
            "Tooling Contract",
        ],
        """\
# Black & isort AI Context

## Framework Overview

### Tooling Contract
- Preserve lexical discoverability
""",
    ),
    "ai_docs/jedi.md": (
        "ai_docs_jedi_path",
        [
            "Jedi Documentation",
            "Jedi Documentation",
            "Overview and Key Features",
            "Code Completion",
        ],
        """\
# Jedi Documentation

## Overview and Key Features

### Code Completion
- Preserve the exact bounded path
""",
    ),
    "ai_docs/qdrant.md": (
        None,
        [
            "Qdrant Notes",
            "Qdrant Notes",
            "Heavy Path",
            "Guardrail",
            "Qdrant Notes",
            "Heavy Path",
            "Guardrail",
        ],
        """\
# Qdrant Notes

## Heavy Path

### Guardrail
- Do not broaden ai_docs bounds
""",
    ),
    "ai_docs/sqlite_fts5_overview.md": (
        "ai_docs_overview_path",
        [
            "SQLite FTS5 Comprehensive Guide for Code Indexing",
            "SQLite FTS5 Comprehensive Guide for Code Indexing",
            "Table of Contents",
            "Introduction to FTS5",
        ],
        """\
# SQLite FTS5 Comprehensive Guide for Code Indexing

## Table of Contents

### Introduction to FTS5
- Keep the later overview seam on the bounded path
""",
    ),
    "docs/validation/ga-closeout-decision.md": (
        "validation_ga_closeout_path",
        ["GA Closeout Decision", "GA Closeout Decision", "Summary", "Final decision"],
        """\
# GA Closeout Decision

## Summary

### Final decision
- stay on RC/public-alpha
""",
    ),
    "docs/validation/mre2e-evidence.md": (
        "validation_mre2e_path",
        [
            "MRE2E Evidence",
            "MRE2E Evidence",
            "Fresh-State Multi-Repo Lifecycle",
            "Frozen command set",
        ],
        """\
# MRE2E Evidence

## Fresh-State Multi-Repo Lifecycle

### Frozen command set
- preserve lifecycle evidence
""",
    ),
    ".claude/commands/execute-lane.md": (
        "claude_execute_lane_path",
        ["Execute Lane", "Execute Lane", "Workflow", "Lane execution"],
        """\
# Execute Lane

## Workflow

### Lane execution
- preserve lexical progress
""",
    ),
    ".claude/commands/plan-phase.md": (
        "claude_plan_phase_path",
        ["Plan Phase", "Plan Phase", "Planning Rules", "Dependency freeze"],
        """\
# Plan Phase

## Planning Rules

### Dependency freeze
- preserve heading discoverability
""",
    ),
    ".claude/commands/review-phase.md": (
        None,
        [
            "Review Phase",
            "Review Phase",
            "Review Rules",
            "Manual follow-up",
            "Review Phase",
            "Review Rules",
            "Manual follow-up",
        ],
        """\
# Review Phase

## Review Rules

### Manual follow-up
- stay on heavy Markdown path
""",
    ),
    "docs/benchmarks/mcp_vs_native_benchmark_fullrepo_fireworks_qwen_voyage_local_iter5_rerun.md": (
        "benchmark_fullrepo_rerun_path",
        ["MCP vs Native Benchmark", "MCP vs Native Benchmark", "Native Tools", "ripgrep"],
        """\
# MCP vs Native Benchmark

## Native Tools

### ripgrep
- Preserve benchmark evidence
""",
    ),
    "docs/benchmarks/production_benchmark.md": (
        "production_benchmark_path",
        [
            "Production Retrieval Benchmark",
            "Production Retrieval Benchmark",
            "MCP Dispatcher Results",
            "Hybrid search",
        ],
        """\
# Production Retrieval Benchmark

## MCP Dispatcher Results

### Hybrid search
- Preserve production benchmark evidence
""",
    ),
    "plans/phase-plan-v7-SEMCODEXLOOPRELAPSETAIL.md": (
        "roadmap_path",
        [
            "Phase Plan v7 SEMCODEXLOOPRELAPSETAIL",
            "SEMCODEXLOOPRELAPSETAIL Recovery",
            "Context",
            "Legacy loop rebound",
            "Automation Handoff",
            "Phase-loop compatibility",
        ],
        """\
---
title: Phase Plan v7 SEMCODEXLOOPRELAPSETAIL
---
# SEMCODEXLOOPRELAPSETAIL Recovery

## Context

### Legacy loop rebound
- Preserve bounded discoverability

## Automation Handoff

### Phase-loop compatibility
- Preserve heading discoverability
""",
    ),
    "plans/phase-plan-v7-SEMGARELTAIL.md": (
        "roadmap_path",
        [
            "Phase Plan v7 SEMGARELTAIL",
            "SEMGARELTAIL Follow-up",
            "Verification",
            "Later blocker",
            "Acceptance Criteria",
            "Release docs seam",
        ],
        """\
---
title: Phase Plan v7 SEMGARELTAIL
---
# SEMGARELTAIL Follow-up

## Verification

### Later blocker
- Preserve bounded discoverability

## Acceptance Criteria

### Release docs seam
- Preserve heading discoverability
""",
    ),
    "plans/phase-plan-v7-SEMUNRELATED.md": (
        "roadmap_path",
        ["SEMUNRELATED Notes", "SEMUNRELATED Notes", "Scope", "Guardrail"],
        """\
# SEMUNRELATED Notes

## Scope

### Guardrail
- Keep generic phase-plan handling intact
""",
    ),
    "plans/phase-plan-v1-p19.md": (
        "historical_p19_phase_plan_path",
        [
            "P19: Release Readiness",
            "P19: Release Readiness",
            "Context",
            "What actually exists today",
            "Lane Index & Dependencies",
            "Wave plan",
        ],
        """\
# P19: Release Readiness

## Context

### What actually exists today
- Preserve bounded discoverability

## Lane Index & Dependencies

### Wave plan
- Keep legacy heading discoverability
""",
    ),
    "plans/phase-plan-v6-WATCH.md": (
        "historical_watch_phase_plan_path",
        [
            "Phase Plan v6 WATCH",
            "WATCH: Multi-Repo Watcher Event Correctness",
            "Context",
            "Watch truth",
        ],
        """\
---
title: Phase Plan v6 WATCH
---
# WATCH: Multi-Repo Watcher Event Correctness

## Context

### Watch truth
- Preserve bounded discoverability
""",
    ),
    "plans/phase-plan-v1-p13.md": (
        "historical_p13_phase_plan_path",
        [
            "P13: Reindex Durability + Artifact Automation",
            "P13: Reindex Durability + Artifact Automation",
            "Context",
            "What exists today",
            "Interface Freeze Gates",
            "Gate contract",
        ],
        """\
# P13: Reindex Durability + Artifact Automation

## Context

### What exists today
- Preserve bounded discoverability

## Interface Freeze Gates

### Gate contract
- Keep interface-freeze prose searchable
""",
    ),
    "plans/phase-plan-v1-p17.md": (
        "roadmap_path",
        ["P17: Another Historical Plan", "P17: Another Historical Plan", "Context", "Guardrail"],
        """\
# P17: Another Historical Plan

## Context

### Guardrail
- Keep generic phase-plan handling intact
""",
    ),
    "plans/phase-plan-v1-p3.md": (
        "historical_p3_phase_plan_path",
        [
            "PHASE-3-per-repo-plugins-stores-memory",
            "PHASE-3-per-repo-plugins-stores-memory",
            "Context",
            "What exists",
            "Lane Index & Dependencies",
            "Wave plan",
        ],
        """\
> Plan doc produced by `/plan-phase P3 --consensus`

# PHASE-3-per-repo-plugins-stores-memory

## Context

### What exists
- Preserve quoted preamble discoverability

## Lane Index & Dependencies

### Wave plan
- Keep lane-table structure searchable
""",
    ),
    "plans/phase-plan-v5-gagov.md": (
        "mixed_gagov_phase_plan_path",
        ["Phase Plan v5 GAGOV", "GAGOV: Governance Recovery", "Context", "Legacy loop note"],
        """\
---
title: Phase Plan v5 GAGOV
---
# GAGOV: Governance Recovery

## Context

### Legacy loop note
- Keep `.codex/phase-loop/` prose discoverable
""",
    ),
    "plans/phase-plan-v7-SEMPHASETAIL.md": (
        "mixed_semphasetail_phase_plan_path",
        ["Phase Plan v7 SEMPHASETAIL", "SEMPHASETAIL Tail Recovery", "Context", "Later blocker"],
        """\
---
title: Phase Plan v7 SEMPHASETAIL
---
# SEMPHASETAIL Tail Recovery

## Context

### Later blocker
- Preserve bounded discoverability
""",
    ),
    "plans/phase-plan-v1-p4.md": (
        "mixed_p4_phase_plan_path",
        ["PHASE-4-legacy-plan", "PHASE-4-legacy-plan", "Context", "Execution notes"],
        """\
"Historical phase plan"

# PHASE-4-legacy-plan

## Context

### Execution notes
- Keep quoted preamble discoverable
""",
    ),
    "plans/phase-plan-v7-SEMJEDI.md": (
        "mixed_semjedi_phase_plan_path",
        ["Phase Plan v7 SEMJEDI", "SEMJEDI Tail Recovery", "Context", "Later blocker"],
        """\
---
title: Phase Plan v7 SEMJEDI
---
# SEMJEDI Tail Recovery

## Context

### Later blocker
- Preserve bounded frontmatter and heading discoverability
""",
    ),
    "docs/OTHER.md": (
        None,
        ["Other Doc", "Other Doc", "Scope", "Guardrail", "Other Doc", "Scope", "Guardrail"],
        """\
# Other Doc

## Scope

### Guardrail
- Keep generic Markdown handling intact
""",
    ),
    "docs/SUPPORT_MATRIX.md": (
        "docs_support_matrix_path",
        [
            "Code-Index-MCP Support Matrix",
            "Code-Index-MCP Support Matrix",
            "Claim tiers",
            "Machine-checkable support facts",
        ],
        """\
# Code-Index-MCP Support Matrix

## Claim tiers

## Machine-checkable support facts

| Language | Support tier | Runtime behavior | Parser status | Sandbox support | Required extras | Symbol quality | Semantic support | Known limitations |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Python | GA-supported | Specialized plugin | Tree-sitter plus Jedi | Default sandbox module | Core | High for Python symbols | Optional provider/API key | Dynamic runtime behavior is best effort |
""",
    ),
    "docs/markdown-table-of-contents.md": (
        "docs_markdown_index_path",
        [
            "Code-Index-MCP Documentation Table of Contents",
            "Code-Index-MCP Documentation Table of Contents",
            "Executive Summary",
            "Project Overview",
        ],
        """\
# Code-Index-MCP Documentation Table of Contents

## Executive Summary

### Project Overview
- Preserve navigation headings
""",
    ),
    "plans/phase-plan-v7-SEMAPIDOCSTAIL.md": (
        "roadmap_path",
        [
            "Phase Plan v7 SEMAPIDOCSTAIL",
            "SEMAPIDOCSTAIL Live Rerun Check",
            "Context",
            "Earlier docs blocker",
            "Interface Freeze Gates",
            "Exact seam",
            "Lane Index & Dependencies",
            "Sequential proof",
            "Verification",
            "Status proof",
            "Acceptance Criteria",
            "Rebound verdict",
            "Automation Handoff",
            "Stale downstream warning",
        ],
        """\
---
title: Phase Plan v7 SEMAPIDOCSTAIL
---
# SEMAPIDOCSTAIL Live Rerun Check

## Context

### Earlier docs blocker
- Preserve bounded discoverability

## Interface Freeze Gates

### Exact seam
- Preserve title and heading discoverability

## Lane Index & Dependencies

### Sequential proof
- Keep lexical storage discoverable

## Verification

### Status proof
- Preserve operator headings

## Acceptance Criteria

### Rebound verdict
- Keep file-level storage discoverable

## Automation Handoff

### Stale downstream warning
- Preserve rebound phase context
""",
    ),
    "plans/phase-plan-v7-SEMVERIFYSIMTAIL.md": (
        "roadmap_path",
        [
            "Phase Plan v7 SEMVERIFYSIMTAIL",
            "SEMVERIFYSIMTAIL Live Rerun Check",
            "Context",
            "Later Python-script blocker",
            "Interface Freeze Gates",
            "Tight contract",
            "Lane Index & Dependencies",
            "Serial recovery",
            "Verification",
            "Rerun proof",
            "Acceptance Criteria",
            "Steering",
            "Automation Handoff",
            "Downstream note",
        ],
        """\
---
title: Phase Plan v7 SEMVERIFYSIMTAIL
---
# SEMVERIFYSIMTAIL Live Rerun Check

## Context

### Later Python-script blocker
- Preserve bounded discoverability

## Interface Freeze Gates

### Tight contract
- Keep frontmatter-derived title discoverable

## Lane Index & Dependencies

### Serial recovery
- Keep heading discoverability bounded

## Verification

### Rerun proof
- Preserve lexical evidence

## Acceptance Criteria

### Steering
- Keep document-level discoverability

## Automation Handoff

### Downstream note
- Preserve rebound phase context
""",
    ),
}
# Two neighbouring files, in the order they are walked.
_HANDOFF_PAIRS = [
    ("tests/test_deployment_runbook_shape.py", "tests/test_reindex_resume.py"),
    ("scripts/run_test_batch.py", "scripts/validate_mcp_comprehensive.py"),
    ("tests/root_tests/test_voyage_api.py", "tests/root_tests/run_reranking_tests.py"),
    ("scripts/migrate_large_index_to_multi_repo.py", "scripts/check_index_languages.py"),
    ("tests/docs/test_mre2e_evidence_contract.py", "tests/docs/test_gagov_governance_contract.py"),
    ("tests/docs/test_gaclose_evidence_closeout.py", "tests/docs/test_p8_deployment_security.py"),
    ("tests/docs/test_semincr_contract.py", "tests/docs/test_gabase_ga_readiness_contract.py"),
    ("tests/docs/test_garc_rc_soak_contract.py", "tests/docs/test_garel_ga_release_contract.py"),
    ("tests/test_p24_plugin_availability.py", "tests/test_dispatcher_extension_gating.py"),
    ("scripts/check_test_index_schema.py", "scripts/ensure_test_repos_indexed.py"),
    ("scripts/index_missing_repos_semantic.py", "scripts/identify_working_indexes.py"),
    ("scripts/utilities/prepare_index_for_upload.py", "scripts/utilities/verify_tool_usage.py"),
    ("scripts/map_repos_to_qdrant.py", "scripts/create_claude_code_aware_report.py"),
    ("scripts/analyze_claude_code_edits.py", "scripts/verify_mcp_retrieval.py"),
    ("tests/docs/test_p23_doc_truth.py", "tests/docs/test_semdogfood_evidence_contract.py"),
    (
        "tests/security/fixtures/mock_plugin/plugin.py",
        "tests/security/fixtures/mock_plugin/__init__.py",
    ),
]
_LEGACY_RUN_FILES = [
    pytest.param(
        {
            "20260424T190651Z-01-garc-plan/launch.json": '{"command": ["codex", "plan"], "phase": "GARC", ".codex/phase-loop": "legacy"}\n',
            "20260427T075236Z-05-idxsafe-repair/terminal-summary.json": '{"artifact_paths": {"terminal": "terminal-summary.json"}, "terminal_status": "interrupted", "next_action": "repair"}\n',
        },
        id="later_rebound",
    ),
    pytest.param(
        {
            "20260427T081107Z-08-ciflow-plan/launch.json": '{"command": ["codex", "plan"], "phase": "SEMCODEXLOOPRELAPSETAIL", ".codex/phase-loop": "legacy"}\n',
            "20260427T081107Z-08-ciflow-plan/terminal-summary.json": '{"artifact_paths": {"terminal": "terminal-summary.json"}, "terminal_status": "interrupted", "next_action": "repair", "current_phase": "SEMQUERYFULLREBOUNDTAIL"}\n',
        },
        id="plan_relapse",
    ),
    pytest.param(
        {
            "20260424T190651Z-01-garc-plan/launch.json": '{"command": ["codex", "plan"], "phase": "GARC", ".codex/phase-loop": "legacy"}\n',
            "20260427T075236Z-05-idxsafe-repair/terminal-summary.json": '{"artifact_paths": {"terminal": "terminal-summary.json"}, "terminal_status": "interrupted", "next_action": "repair"}\n',
            "20260427T081704Z-09-ciflow-execute/launch.json": '{"command": ["codex", "exec"], "phase": "SEMCODEXLOOPCIFLOWEXECRELAPSETAIL", ".codex/phase-loop": "legacy"}\n',
            "20260427T081704Z-09-ciflow-execute/terminal-summary.json": '{"artifact_paths": {"terminal": "terminal-summary.json"}, "terminal_status": "interrupted", "next_action": "repair", "current_phase": "SEMCODEXLOOPCIFLOWEXECRELAPSETAIL"}\n',
        },
        id="execute_relapse",
    ),
    pytest.param(
        {
            "20260425T051448Z-01-garecut-execute/heartbeat.json": '{"phase": "GARECUT", "current_phase": "SEMCODEXLOOPGARECUTHEARTBEATTAIL", "status": "interrupted", "trace": "legacy-heartbeat", "heartbeat": {"status": "pending"}}\n',
            "20260425T051448Z-01-garecut-execute/launch.json": '{"command": ["codex", "exec"], "phase": "GARECUT", ".codex/phase-loop": "legacy"}\n',
            "20260427T071207Z-01-artpub-plan/heartbeat.json": '{"phase": "ARTPUB", "current_phase": "ARTPUB", "status": "exited"}\n',
            "20260427T081107Z-08-ciflow-plan/terminal-summary.json": '{"artifact_paths": {"terminal": "terminal-summary.json"}, "terminal_status": "interrupted", "current_phase": "SEMQUERYFULLREBOUNDTAIL"}\n',
        },
        id="execute_heartbeat",
    ),
]


def _index_and_read_rows(tmp_path, contents, **options):
    """Index real files into a real store; return the result and each path's stored row."""
    repo = tmp_path / "repo"
    for relative, content in contents.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    store = SQLiteStore(str(tmp_path / "index.db"))
    repo_id = "test-repo-id-0001"
    entry = SimpleNamespace(tracked_branch="main", path=repo, name="repo", repository_id=repo_id)
    ctx = RepoContext(
        repo_id=repo_id,
        sqlite_store=store,
        workspace_root=repo,
        tracked_branch="main",
        registry_entry=entry,
    )
    result = Dispatcher([]).index_directory(ctx, repo, **options)
    rows = {}
    with store._get_connection() as conn:
        for file_id, relative, metadata in conn.execute(
            "SELECT id, relative_path, metadata FROM files"
        ).fetchall():
            rows[relative] = (
                [
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM symbols WHERE file_id = ? ORDER BY id", (file_id,)
                    )
                ],
                conn.execute(
                    "SELECT COUNT(*) FROM code_chunks WHERE file_id = ?", (file_id,)
                ).fetchone()[0],
                json.loads(metadata or "{}"),
                [
                    row[0]
                    for row in conn.execute(
                        "SELECT content FROM fts_code WHERE file_id = ?", (file_id,)
                    )
                ],
            )
    store.close()
    return result, rows


def _assert_each_file_reported(result, snapshots, tmp_path, files):
    """Every file was reported as finished, and the result agrees with the last report."""
    assert {snapshot["last_progress_path"] for snapshot in snapshots} - {None} == {
        str((tmp_path / "repo" / path).resolve()) for path in files
    }
    assert result["last_progress_path"] == snapshots[-1]["last_progress_path"]


def _assert_only_own_reason(rows, reasons):
    """No stored metadata names another file's reason, under any key."""
    known = {reason for reason in reasons.values() if reason}
    known.update(_BOUNDED_PYTHON_REASONS.values())
    assert {
        path: {reason for reason in known if reason in json.dumps(metadata)}
        for path, (_, _, metadata, _) in rows.items()
    } == {
        path: {reason for reason in known if reason in (own or "")} for path, own in reasons.items()
    }


class TestEnhancedDispatcherProtocolConformance:
    """EnhancedDispatcher must conform to DispatcherProtocol (SL-1.1)."""

    def test_direct_symbol_response_satisfies_http_contract(self, sqlite_store):
        from pydantic import TypeAdapter

        from mcp_server.plugin_base import SymbolDef

        repo = sqlite_store.create_repository("/tmp/test-repo", "fixture")
        file_id = sqlite_store.store_file(
            repo, "/tmp/test-repo/source.py", "source.py", language="python"
        )
        sqlite_store.store_symbol(file_id, "fixture_symbol", "function", line_start=3, line_end=18)
        result = Dispatcher([]).lookup(_make_repo_ctx(sqlite_store), "fixture_symbol")
        value = TypeAdapter(SymbolDef).validate_python(result)
        assert value["start_line"] == 3
        assert value["end_line"] == 18
        assert value["language"] == "python"

    def test_isinstance_dispatcher_protocol(self):
        """runtime_checkable isinstance check must pass."""
        d = Dispatcher([])
        assert isinstance(d, DispatcherProtocol)

    def test_ctor_rejects_sqlite_store_kwarg(self):
        """EnhancedDispatcher() must raise TypeError when sqlite_store= is passed."""
        with pytest.raises(TypeError):
            Dispatcher(sqlite_store=MagicMock())

    def test_lookup_accepts_ctx_first_arg(self):
        """lookup(ctx, symbol) must route through ctx.sqlite_store."""
        store = MagicMock()
        store.get_symbol.return_value = []
        ctx = _make_repo_ctx(store)
        d = Dispatcher([])
        # Should not raise; returns None when nothing found
        result = d.lookup(ctx, "nonexistent_symbol_xyz")
        assert result is None

    def test_search_accepts_ctx_first_arg(self):
        """search(ctx, query) must not raise and must use ctx.sqlite_store."""
        store = MagicMock()
        store.search_bm25.return_value = []
        ctx = _make_repo_ctx(store)
        d = Dispatcher([])
        results = list(d.search(ctx, "test query"))
        assert isinstance(results, list)

    def test_search_uses_ctx_sqlite_store_not_instance_store(self):
        """search must consult ctx.sqlite_store, not a captured self._sqlite_store."""
        store_a = MagicMock()
        store_a.search_bm25.return_value = [
            {"filepath": "/repo_a/file.py", "snippet": "hello", "score": 1.0, "language": "python"}
        ]
        store_a.find_best_chunk_for_file = MagicMock(return_value=None)
        ctx_a = _make_repo_ctx(store_a)

        store_b = MagicMock()
        store_b.search_bm25.return_value = []
        ctx_b = _make_repo_ctx(store_b)

        d = Dispatcher([])
        # Search via ctx_a should use store_a
        list(d.search(ctx_a, "hello"))
        store_a.search_bm25.assert_called()
        # store_b was never accessed
        store_b.search_bm25.assert_not_called()

        # Search via ctx_b should use store_b (not store_a again)
        list(d.search(ctx_b, "hello"))
        store_b.search_bm25.assert_called()

    def test_health_check_accepts_ctx(self):
        """health_check(ctx) must accept ctx and return a dict."""
        ctx = _make_repo_ctx()
        d = Dispatcher([])
        result = d.health_check(ctx)
        assert isinstance(result, dict)
        assert "status" in result

    def test_get_statistics_accepts_ctx(self):
        """get_statistics(ctx) must accept ctx and return a dict."""
        ctx = _make_repo_ctx()
        d = Dispatcher([])
        result = d.get_statistics(ctx)
        assert isinstance(result, dict)

    def test_index_file_accepts_ctx(self, tmp_path):
        """index_file(ctx, path) must accept ctx as first positional arg."""
        ctx = _make_repo_ctx(workspace_root=tmp_path)
        d = Dispatcher([])
        f = tmp_path / "test.py"
        f.write_text("x = 1")
        result = d.index_file(ctx, f)
        assert result.status == IndexResultStatus.INDEXED

    def test_index_directory_accepts_ctx(self, tmp_path):
        """index_directory(ctx, path) must accept ctx and return a dict."""
        ctx = _make_repo_ctx()
        d = Dispatcher([])
        result = d.index_directory(ctx, tmp_path)
        assert isinstance(result, dict)

    def test_index_directory_treats_unsupported_plugin_files_as_ignored(self, tmp_path):
        ctx = _make_repo_ctx(workspace_root=tmp_path)
        target = tmp_path / "data.json"
        target.write_text('{"ok": true}\n')

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert result["failed_files"] == 0
        assert result["ignored_files"] == 1

    def test_index_directory_records_low_level_lexical_timeout(self, tmp_path, monkeypatch):
        store = MagicMock(db_path=str(tmp_path / "index.db"))
        store.health_check.return_value = {
            "status": "healthy",
            "journal_mode": "WAL",
            "busy_timeout_ms": 5000,
        }
        ctx = _make_repo_ctx(sqlite_store=store)
        target = tmp_path / "sample.py"
        target.write_text("x = 1\n")

        def _timeout(self, _ctx, _path, _stats, progress_callback=None):
            _stats["lexical_stage"] = "walking"
            _stats["lexical_files_attempted"] += 1
            _stats["in_flight_path"] = str(_path.resolve())
            raise TimeoutError("Operation timed out after 20 seconds")

        monkeypatch.setattr(Dispatcher, "_index_file_with_lexical_timeout", _timeout)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert result["lexical_stage"] == "blocked_file_timeout"
        assert result["lexical_files_attempted"] == 1
        assert result["lexical_files_completed"] == 0
        assert result["last_progress_path"] is None
        assert result["in_flight_path"] == str(target.resolve())
        assert result["semantic_stage"] == "not_run"
        assert result["low_level_blocker"]["code"] == "lexical_file_timeout"
        assert result["storage_diagnostics"]["journal_mode"] == "WAL"
        store.health_check.assert_called_once()

    def test_index_directory_emits_in_flight_progress_before_lexical_completion(
        self, tmp_path, monkeypatch
    ):
        ctx = _make_repo_ctx()
        first = tmp_path / "first.py"
        second = tmp_path / "second.py"
        first.write_text("x = 1\n", encoding="utf-8")
        second.write_text("y = 2\n", encoding="utf-8")
        snapshots = []

        monkeypatch.setattr(
            "mcp_server.dispatcher.dispatcher_enhanced.os.walk",
            lambda _root, followlinks=False, onerror=None: [
                (str(tmp_path), [], [first.name, second.name])
            ],
        )

        def _index_file(self, _ctx, path, do_semantic=False):
            if path == second:
                assert any(
                    snapshot["last_progress_path"] == str(first.resolve())
                    and snapshot["in_flight_path"] == str(second.resolve())
                    for snapshot in snapshots
                )
            return IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            )

        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)
        monkeypatch.setattr(Dispatcher, "index_file", _index_file)

        result = Dispatcher([]).index_directory(
            ctx,
            tmp_path,
            progress_callback=lambda snapshot: snapshots.append(dict(snapshot)),
        )

        assert result["indexed_files"] == 2
        assert result["failed_files"] == 0
        assert any(
            snapshot["last_progress_path"] == str(first.resolve())
            and snapshot["in_flight_path"] == str(second.resolve())
            for snapshot in snapshots
        )
        assert snapshots[-1]["last_progress_path"] == str(second.resolve())
        assert snapshots[-1]["in_flight_path"] is None

    def _assert_python_rows(self, tmp_path, files, marked=True, snapshots=None):
        """Index {path: (symbols, source)} and compare every stored row exactly."""
        contents = {path: source for path, (_, source) in files.items()}
        reasons = {path: _BOUNDED_PYTHON_REASONS.get(path) if marked else None for path in files}
        if marked:
            contents[".mcp-index-bounded"] = "code-index-mcp-v1\n"
        snapshots = [] if snapshots is None else snapshots
        result, rows = _index_and_read_rows(
            tmp_path,
            contents,
            progress_callback=lambda snapshot: snapshots.append(dict(snapshot)),
        )

        assert result["indexed_files"] == len(files)
        assert result["failed_files"] == 0
        assert result["lexical_stage"] == "completed"
        _assert_each_file_reported(result, snapshots, tmp_path, files)
        _assert_only_own_reason(rows, reasons)
        assert {
            path: (symbols, chunks > 0, metadata.get("bounded_path_reason"), fts)
            for path, (symbols, chunks, metadata, fts) in rows.items()
        } == {
            path: (symbols, reasons[path] is None, reasons[path], [source])
            for path, (symbols, source) in files.items()
        }
        return result

    def test_python_files_store_exactly_the_expected_rows(self, tmp_path, monkeypatch):
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)
        self._assert_python_rows(tmp_path, _PYTHON_SOURCES)

    def test_every_bounded_python_path_handles_other_source_shapes(self, tmp_path, monkeypatch):
        assert _EXACT_BOUNDED_PYTHON_PATHS == _BOUNDED_PYTHON_REASONS
        mixed = (
            ["Sample", "run", "arun", "fetch", "main"],
            "class Sample:\n    def run(self):\n        return 1\n\n"
            "    async def arun(self):\n        return 2\n\n"
            "async def fetch():\n    return 3\n\ndef main():\n    return 4\n",
        )
        methods = [f"method_{number}" for number in range(8)]
        functions = [f"function_{number}" for number in range(8)]
        files = {
            path: mixed
            for path in [
                *_BOUNDED_PYTHON_REASONS,
                "scripts/utilities/helper.py",
                "tests/docs/test_control.py",
                "tests/integration/obs/test_control.py",
                "tests/root_tests/test_control.py",
                "tests/security/test_control.py",
            ]
        } | {
            "scripts/helper.py": (["helper"], "def helper():\n    return True\n"),
            "tests/integration/__init__.py": ([], '"""Integration tests."""\n'),
            "tests/docs/test_gagov_governance_contract.py": (
                ["test_gagov_contract"],
                "def test_gagov_contract():\n    assert True\n",
            ),
            "tests/integration/obs/test_obs_smoke.py": (
                ["gateway", "token", "TestObs", "test_log"],
                "import pytest\n\n@pytest.fixture(scope='module')\ndef gateway():\n    return 1\n\n"
                "@pytest.fixture\nasync def token():\n    return 2\n\n"
                "@pytest.mark.slow\nclass TestObs:\n"
                "    @staticmethod\n    def test_log():\n        assert True\n",
            ),
            "scripts/index-artifact-upload-v2.py": (
                ["Uploader", *methods, *functions],
                "class Uploader:\n"
                + "".join(f"    def {name}(self):\n        return 1\n\n" for name in methods)
                + "".join(f"def {name}():\n    return 1\n\n" for name in functions),
            ),
        }
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)
        self._assert_python_rows(tmp_path, files)

    @pytest.mark.parametrize("prior, blocked", _HANDOFF_PAIRS)
    def test_python_pair_reports_each_step_before_the_closeout_handoff(
        self, tmp_path, monkeypatch, prior, blocked
    ):
        marked = prior not in _UNMARKED_PYTHON_SOURCES
        sources = _PYTHON_SOURCES if marked else _UNMARKED_PYTHON_SOURCES
        first, second = (str((tmp_path / "repo" / path).resolve()) for path in (prior, blocked))
        snapshots = []

        def _fake_walk(_directory, followlinks=False, onerror=None):
            assert callable(onerror)
            assert followlinks is False
            yield str(Path(first).parent), [], [Path(first).name, Path(second).name]

        def _explode_before_semantic_progress(self, _ctx, _paths, **_options):
            raise RuntimeError("semantic closeout entry stalled before emitting progress")

        monkeypatch.setattr("mcp_server.dispatcher.dispatcher_enhanced.os.walk", _fake_walk)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: object())
        monkeypatch.setattr(
            Dispatcher, "rebuild_semantic_for_paths", _explode_before_semantic_progress
        )

        result = self._assert_python_rows(
            tmp_path,
            {path: sources[path] for path in (prior, blocked)},
            marked=marked,
            snapshots=snapshots,
        )

        assert result["semantic_stage"] == "failed"
        assert [
            tuple(
                snapshot[key]
                for key in ("stage", "stage_family", "last_progress_path", "in_flight_path")
            )
            for snapshot in snapshots
        ] == [
            ("lexical_walking", "lexical", None, first),
            ("lexical_walking", "lexical", first, None),
            ("lexical_walking", "lexical", first, second),
            ("lexical_walking", "lexical", second, None),
            ("force_full_closeout_handoff", "final_closeout", second, None),
        ]

    def _assert_markdown_rows(self, tmp_path, monkeypatch, files):
        """Index {path: (reason, symbols, source)} and compare every stored row exactly."""
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        snapshots = []
        result, rows = _index_and_read_rows(
            tmp_path,
            {path: source for path, (_, _, source) in files.items()},
            progress_callback=lambda snapshot: snapshots.append(dict(snapshot)),
        )

        assert result["indexed_files"] == len(files)
        assert result["failed_files"] == 0
        assert result["lexical_stage"] == "completed"
        _assert_each_file_reported(result, snapshots, tmp_path, files)
        _assert_only_own_reason(rows, {path: reason for path, (reason, _, _) in files.items()})
        assert {
            path: (metadata.get("lightweight_reason"), symbols, chunks > 0, fts)
            for path, (symbols, chunks, metadata, fts) in rows.items()
        } == {
            path: (reason, symbols, reason is None, [source])
            for path, (reason, symbols, source) in files.items()
        }

    def test_markdown_files_store_exactly_the_expected_rows(self, tmp_path, monkeypatch):
        self._assert_markdown_rows(tmp_path, monkeypatch, _MARKDOWN_SOURCES)

    def test_every_bounded_markdown_path_handles_plain_and_front_matter_text(
        self, tmp_path, monkeypatch
    ):
        source = "# Title\n\n## Context\n\n### Detail\n- Keep headings searchable\n"
        headings = ["Title", "Context", "Detail"]
        files = {
            path: (reason, ["Title", *headings], source)
            for path, reason in _BOUNDED_MARKDOWN_REASONS.items()
        }
        # One exact path and one path matched by a name rule.
        for path in ("plans/phase-plan-v7-SEMJEDI.md", "plans/phase-plan-v7-SEMGARELTAIL.md"):
            files[path] = (
                _BOUNDED_MARKDOWN_REASONS[path],
                ["Plan title", *headings],
                "---\n# Not a heading\ntitle: Plan title\n---\n" + source,
            )
        files[".claude/commands/review-phase.md"] = (None, ["Title", *headings, *headings], source)
        # A second text for a path that is also in _MARKDOWN_SOURCES.
        files["ai_docs/jedi.md"] = (
            "ai_docs_jedi_path",
            [
                "Jedi Documentation",
                "Jedi Documentation",
                "Overview and Key Features",
                "Code Completion",
            ],
            "# Jedi Documentation\n\n## Overview and Key Features\n\n### Code Completion\n"
            "- Preserve heading discoverability\n",
        )
        self._assert_markdown_rows(tmp_path, monkeypatch, files)

    @pytest.mark.parametrize("files", _LEGACY_RUN_FILES)
    def test_legacy_codex_run_files_keep_their_text_without_chunks(
        self, tmp_path, monkeypatch, files
    ):
        contents = {f".codex/phase-loop/runs/{path}": text for path, text in files.items()}

        def _unexpected_json_plugin_load(_self, language):
            if language == "json":
                raise AssertionError("legacy run files should bypass plugin load")
            return None

        monkeypatch.setattr(Dispatcher, "_ensure_plugin_loaded", _unexpected_json_plugin_load)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result, rows = _index_and_read_rows(tmp_path, contents)

        assert result["indexed_files"] == len(files)
        assert result["failed_files"] == 0
        assert {
            path: (symbols, chunks, fts) for path, (symbols, chunks, _, fts) in rows.items()
        } == {path: ([], 0, [text]) for path, text in contents.items()}

    def test_index_directory_persists_bounded_readme_without_per_symbol_store_calls(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        repo.mkdir()
        readme = repo / "README.md"
        readme.write_text(
            "# Code-Index-MCP\n\n## Overview\n\n### Search Strategy\n- Preserve README heading discoverability\n",
            encoding="utf-8",
        )
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        monkeypatch.setattr(
            SQLiteStore,
            "store_symbol",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("README bounded persistence should not call store_symbol")
            ),
        )
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 1
        with store._get_connection() as conn:
            symbol_count = conn.execute(
                "SELECT COUNT(*) FROM symbols WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'README.md')"
            ).fetchone()[0]
        store.close()
        assert symbol_count >= 3

    def test_index_directory_uses_exact_bounded_markdown_path_for_ai_docs_readme_tail_pair(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.plugins.markdown_plugin.plugin import MarkdownPlugin
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        ai_docs_dir = repo / "ai_docs"
        ai_docs_dir.mkdir(parents=True)
        prometheus_doc = ai_docs_dir / "prometheus_overview.md"
        ai_docs_readme = ai_docs_dir / "README.md"
        unrelated_doc = ai_docs_dir / "qdrant.md"
        jedi_doc = ai_docs_dir / "jedi.md"
        root_readme = repo / "README.md"
        prometheus_doc.write_text(
            "# Prometheus Overview\n\n## Introduction\n\n```python\n"
            "# Ignore this code comment heading\n```\n\n### Monitoring surface\n"
            "- Preserve title and heading discoverability\n",
            encoding="utf-8",
        )
        ai_docs_readme.write_text(
            "# AI Documentation Index\n\n## Core Frameworks\n\n"
            "### [FastAPI](./fastapi_overview.md)\n- Keep the exact README tail bounded\n"
            "\n## Security & Monitoring\n\n### [Prometheus](./prometheus_overview.md)\n"
            "- Preserve cross-link discoverability\n",
            encoding="utf-8",
        )
        unrelated_doc.write_text(
            "# Qdrant Notes\n\n## Heavy Path\n\n### Guardrail\n"
            "- Do not broaden the exact ai_docs pair\n",
            encoding="utf-8",
        )
        jedi_doc.write_text("# Jedi Documentation\n", encoding="utf-8")
        root_readme.write_text(
            "# Root README\n\n## Overview\n\n### Install\n- Keep generic README handling intact\n",
            encoding="utf-8",
        )

        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        def _unexpected(*_args, **_kwargs):
            raise AssertionError(
                "heavy Markdown path should not run for the exact ai_docs README-tail pair"
            )

        monkeypatch.setattr(MarkdownPlugin, "extract_structure", _unexpected)
        monkeypatch.setattr(MarkdownPlugin, "chunk_document", _unexpected)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        plugin = MarkdownPlugin()
        assert (
            plugin._resolve_lightweight_reason(
                prometheus_doc, prometheus_doc.read_text(encoding="utf-8")
            )
            == "ai_docs_prometheus_overview_path"
        )
        assert (
            plugin._resolve_lightweight_reason(
                ai_docs_readme, ai_docs_readme.read_text(encoding="utf-8")
            )
            == "ai_docs_readme_path"
        )
        assert (
            plugin._resolve_lightweight_reason(
                unrelated_doc, unrelated_doc.read_text(encoding="utf-8")
            )
            is None
        )
        assert (
            plugin._resolve_lightweight_reason(jedi_doc, jedi_doc.read_text(encoding="utf-8"))
            == "ai_docs_jedi_path"
        )
        assert (
            plugin._resolve_lightweight_reason(root_readme, root_readme.read_text(encoding="utf-8"))
            == "readme_path"
        )

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 5
        assert result["failed_files"] == 0
        assert result["lexical_stage"] == "completed"
        assert result["last_progress_path"] in {
            str(prometheus_doc.resolve()),
            str(ai_docs_readme.resolve()),
            str(unrelated_doc.resolve()),
            str(jedi_doc.resolve()),
            str(root_readme.resolve()),
        }
        with store._get_connection() as conn:
            prometheus_symbols = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN "
                    "(SELECT id FROM files WHERE relative_path = "
                    "'ai_docs/prometheus_overview.md') ORDER BY id"
                ).fetchall()
            ]
            ai_docs_readme_symbols = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN "
                    "(SELECT id FROM files WHERE relative_path = "
                    "'ai_docs/README.md') ORDER BY id"
                ).fetchall()
            ]
            prometheus_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = "
                "'ai_docs/prometheus_overview.md')"
            ).fetchone()[0]
            ai_docs_readme_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = "
                "'ai_docs/README.md')"
            ).fetchone()[0]
        store.close()

        assert prometheus_symbols == [
            "Prometheus Overview",
            "Prometheus Overview",
            "Introduction",
            "Monitoring surface",
        ]
        assert ai_docs_readme_symbols == [
            "AI Documentation Index",
            "AI Documentation Index",
            "Core Frameworks",
            "[FastAPI](./fastapi_overview.md)",
            "Security & Monitoring",
            "[Prometheus](./prometheus_overview.md)",
        ]
        assert prometheus_chunk_count == 0
        assert ai_docs_readme_chunk_count == 0

    def test_index_directory_uses_exact_bounded_markdown_path_for_architecture_api_docs(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.plugins.markdown_plugin.plugin import MarkdownPlugin
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        architecture_dir = repo / "docs" / "architecture"
        api_dir = repo / "docs" / "api"
        architecture_dir.mkdir(parents=True)
        api_dir.mkdir(parents=True)
        p2b_doc = architecture_dir / "P2B-known-limits.md"
        api_doc = api_dir / "API-REFERENCE.md"
        unrelated_doc = api_dir / "OTHER.md"
        p2b_doc.write_text(
            "# P2B Known Limits - Deferred Per-Repo Global State\n\n"
            "## Status\n\n"
            "### Deferred: Process-Global Dispatcher State\n"
            "- Preserve exact bounded lexical discoverability\n\n"
            "## Impact\n\n"
            "## Resolution Plan\n",
            encoding="utf-8",
        )
        api_doc.write_text(
            "# Code-Index-MCP API Reference\n\n"
            "## Overview\n\n"
            "## Authentication\n\n"
            "## API Endpoints\n\n"
            "#### POST /auth/login\n",
            encoding="utf-8",
        )
        unrelated_doc.write_text(
            "# Other API Notes\n\n"
            "## Scope\n\n"
            "### Guardrail\n"
            "- Keep unrelated docs on the heavy Markdown path\n",
            encoding="utf-8",
        )
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        def _unexpected(*_args, **_kwargs):
            raise AssertionError(
                "heavy Markdown path should not run for the exact P2B/API-reference pair"
            )

        monkeypatch.setattr(MarkdownPlugin, "extract_structure", _unexpected)
        monkeypatch.setattr(MarkdownPlugin, "chunk_document", _unexpected)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        plugin = MarkdownPlugin()
        assert (
            plugin._resolve_lightweight_reason(p2b_doc, p2b_doc.read_text(encoding="utf-8"))
            == "architecture_p2b_known_limits_path"
        )
        assert (
            plugin._resolve_lightweight_reason(api_doc, api_doc.read_text(encoding="utf-8"))
            == "api_reference_path"
        )
        assert (
            plugin._resolve_lightweight_reason(
                unrelated_doc, unrelated_doc.read_text(encoding="utf-8")
            )
            is None
        )

        result = Dispatcher([]).index_directory(ctx, repo / "docs")

        assert result["indexed_files"] == 3
        assert result["failed_files"] == 0
        assert result["lexical_stage"] == "completed"
        assert result["last_progress_path"] in {
            str(p2b_doc.resolve()),
            str(api_doc.resolve()),
            str(unrelated_doc.resolve()),
        }
        with store._get_connection() as conn:
            p2b_symbols = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN "
                    "(SELECT id FROM files WHERE relative_path = "
                    "'docs/architecture/P2B-known-limits.md') ORDER BY id"
                ).fetchall()
            ]
            api_symbols = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN "
                    "(SELECT id FROM files WHERE relative_path = "
                    "'docs/api/API-REFERENCE.md') ORDER BY id"
                ).fetchall()
            ]
            unrelated_symbols = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN "
                    "(SELECT id FROM files WHERE relative_path = 'docs/api/OTHER.md') "
                    "ORDER BY id"
                ).fetchall()
            ]
            p2b_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = "
                "'docs/architecture/P2B-known-limits.md')"
            ).fetchone()[0]
            api_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = 'docs/api/API-REFERENCE.md')"
            ).fetchone()[0]
            unrelated_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = 'docs/api/OTHER.md')"
            ).fetchone()[0]
            p2b_fts_rows = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = "
                "'docs/architecture/P2B-known-limits.md')"
            ).fetchall()
            api_fts_rows = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = 'docs/api/API-REFERENCE.md')"
            ).fetchall()
        store.close()

        assert p2b_symbols[0] == "P2B Known Limits - Deferred Per-Repo Global State"
        assert "Status" in p2b_symbols
        assert "Deferred: Process-Global Dispatcher State" in p2b_symbols
        assert "Impact" in p2b_symbols
        assert "Resolution Plan" in p2b_symbols
        assert api_symbols[0] == "Code-Index-MCP API Reference"
        assert "Overview" in api_symbols
        assert "Authentication" in api_symbols
        assert "API Endpoints" in api_symbols
        assert "POST /auth/login" in api_symbols
        assert "Other API Notes" in unrelated_symbols
        assert "Scope" in unrelated_symbols
        assert "Guardrail" in unrelated_symbols
        assert p2b_chunk_count == 0
        assert api_chunk_count == 0
        assert unrelated_chunk_count > 0
        assert len(p2b_fts_rows) == 1
        assert len(api_fts_rows) == 1
        assert "Deferred: Process-Global Dispatcher State" in p2b_fts_rows[0][0]
        assert "Resolution Plan" in p2b_fts_rows[0][0]
        assert "Authentication" in api_fts_rows[0][0]
        assert "POST /auth/login" in api_fts_rows[0][0]

    def test_index_directory_uses_exact_bounded_python_path_for_validate_script(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        script = repo / "scripts" / "validate_mcp_comprehensive.py"
        script.parent.mkdir(parents=True)
        script.write_text(
            "class ValidationSuite:\n"
            "    def run(self):\n"
            "        return True\n\n"
            "def validate_mcp():\n"
            "    return ValidationSuite().run()\n",
            encoding="utf-8",
        )
        (repo / ".mcp-index-bounded").write_text("code-index-mcp-v1\n")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        calls = []

        def _tracked_chunk_text(*_args, **_kwargs):
            calls.append("called")
            return []

        monkeypatch.setattr(
            "mcp_server.plugins.python_plugin.plugin.chunk_text", _tracked_chunk_text
        )
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 1
        assert result["failed_files"] == 0
        assert result["lexical_stage"] == "completed"
        assert result["last_progress_path"] == str(script.resolve())
        with store._get_connection() as conn:
            symbol_names = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/validate_mcp_comprehensive.py') ORDER BY id"
                ).fetchall()
            ]
            chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/validate_mcp_comprehensive.py')"
            ).fetchone()[0]
            fts_rows = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/validate_mcp_comprehensive.py')"
            ).fetchall()
        assert store.get_symbol("ValidationSuite.run")[0]["line_start"] == 2
        store.close()
        assert "ValidationSuite" in symbol_names
        assert "run" in symbol_names
        assert "validate_mcp" in symbol_names
        assert chunk_count == 0
        assert calls == []
        assert len(fts_rows) == 1
        assert "validate_mcp" in fts_rows[0][0]

    def test_index_directory_uses_exact_bounded_script_pair_for_preflight_upgrade_tail(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        shell_script = repo / "scripts" / "preflight_upgrade.sh"
        python_script = repo / "scripts" / "test_mcp_protocol_direct.py"
        shell_script.parent.mkdir(parents=True)
        shell_script.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'exec "$PYTHON" -m mcp_server.cli preflight_env "$1"\n',
            encoding="utf-8",
        )
        python_script.write_text(
            "import asyncio\n\n"
            "async def test_mcp_protocol():\n"
            "    return 'ok'\n\n"
            "if __name__ == '__main__':\n"
            "    asyncio.run(test_mcp_protocol())\n",
            encoding="utf-8",
        )
        (repo / ".mcp-index-bounded").write_text("code-index-mcp-v1\n")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        calls = []

        def _tracked_chunk_text(*_args, **_kwargs):
            calls.append("called")
            return []

        monkeypatch.setattr(
            "mcp_server.plugins.python_plugin.plugin.chunk_text", _tracked_chunk_text
        )
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 2
        assert result["failed_files"] == 0
        assert result["lexical_stage"] == "completed"
        assert result["last_progress_path"] in {
            str(shell_script.resolve()),
            str(python_script.resolve()),
        }
        with store._get_connection() as conn:
            shell_symbols = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/preflight_upgrade.sh') ORDER BY id"
                ).fetchall()
            ]
            python_symbols = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/test_mcp_protocol_direct.py') ORDER BY id"
                ).fetchall()
            ]
            shell_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/preflight_upgrade.sh')"
            ).fetchone()[0]
            python_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/test_mcp_protocol_direct.py')"
            ).fetchone()[0]
            shell_fts_rows = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/preflight_upgrade.sh')"
            ).fetchall()
            python_fts_rows = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/test_mcp_protocol_direct.py')"
            ).fetchall()
        store.close()
        assert shell_symbols == ["preflight_env"]
        assert "test_mcp_protocol" in python_symbols
        assert shell_chunk_count == 0
        assert python_chunk_count == 0
        assert calls == []
        assert len(shell_fts_rows) == 1
        assert "preflight_env" in shell_fts_rows[0][0]
        assert len(python_fts_rows) == 1
        assert "test_mcp_protocol" in python_fts_rows[0][0]

    def test_index_directory_keeps_unrelated_scripts_off_exact_preflight_upgrade_bypass(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        exact_shell = repo / "scripts" / "preflight_upgrade.sh"
        unrelated_shell = repo / "scripts" / "deploy_helper.sh"
        unrelated_python = repo / "scripts" / "helper.py"
        exact_shell.parent.mkdir(parents=True)
        exact_shell.write_text(
            "#!/usr/bin/env bash\n" 'exec "$PYTHON" -m mcp_server.cli preflight_env "$1"\n',
            encoding="utf-8",
        )
        unrelated_shell.write_text("#!/usr/bin/env bash\necho helper\n", encoding="utf-8")
        unrelated_python.write_text("def helper():\n    return 'ok'\n", encoding="utf-8")
        (repo / ".mcp-index-bounded").write_text("code-index-mcp-v1\n")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        calls = []

        def _tracked_chunk_text(*_args, **_kwargs):
            calls.append("called")
            return []

        monkeypatch.setattr(
            "mcp_server.plugins.python_plugin.plugin.chunk_text", _tracked_chunk_text
        )
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 2
        assert result["ignored_files"] == 2  # project marker and unrelated shell script
        with store._get_connection() as conn:
            exact_metadata = conn.execute(
                "SELECT metadata FROM files WHERE relative_path = 'scripts/preflight_upgrade.sh'"
            ).fetchone()[0]
            unrelated_shell_row = conn.execute(
                "SELECT metadata FROM files WHERE relative_path = 'scripts/deploy_helper.sh'"
            ).fetchone()
            unrelated_python_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/helper.py')"
            ).fetchone()[0]
        store.close()
        assert "exact_preflight_upgrade_rebound" in exact_metadata
        assert unrelated_shell_row is None
        assert unrelated_python_chunk_count > 0

    def test_index_directory_uses_exact_bounded_json_path_for_devcontainer_config(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        config_file = repo / ".devcontainer" / "devcontainer.json"
        config_file.parent.mkdir(parents=True)
        config_file.write_text('{"name": "devcontainer"}\n', encoding="utf-8")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        def _unexpected_json_plugin_load(_self, language):
            if language == "json":
                raise AssertionError(
                    "exact bounded devcontainer JSON path should bypass plugin load"
                )
            return None

        monkeypatch.setattr(Dispatcher, "_ensure_plugin_loaded", _unexpected_json_plugin_load)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 1
        assert result["failed_files"] == 0
        assert result["lexical_stage"] == "completed"
        assert result["last_progress_path"] == str(config_file.resolve())
        with store._get_connection() as conn:
            chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = '.devcontainer/devcontainer.json')"
            ).fetchone()[0]
            fts_rows = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN (SELECT id FROM files WHERE relative_path = '.devcontainer/devcontainer.json')"
            ).fetchall()
        store.close()
        assert chunk_count == 0
        assert len(fts_rows) == 1
        assert "devcontainer" in fts_rows[0][0]

    def test_index_directory_emits_post_lexical_handoff_after_devcontainer_boundary(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        config_file = repo / ".devcontainer" / "devcontainer.json"
        config_file.parent.mkdir(parents=True)
        config_file.write_text('{"name": "devcontainer"}\n', encoding="utf-8")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )
        snapshots = []

        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: object())

        def _fake_index_file_with_lexical_timeout(self, _ctx, path, stats, progress_callback=None):
            stats["lexical_stage"] = "walking"
            stats["lexical_files_attempted"] += 1
            stats["in_flight_path"] = str(path.resolve())
            if progress_callback is not None:
                progress_callback("lexical_walking", "lexical", "lexical_mutation")
            stats["lexical_files_completed"] += 1
            stats["last_progress_path"] = str(path.resolve())
            stats["in_flight_path"] = None
            return IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            )

        monkeypatch.setattr(
            Dispatcher,
            "_index_file_with_lexical_timeout",
            _fake_index_file_with_lexical_timeout,
        )

        def _explode_before_semantic_progress(self, _ctx, _paths, progress_callback=None):
            raise RuntimeError("semantic closeout entry stalled before emitting progress")

        monkeypatch.setattr(
            Dispatcher,
            "rebuild_semantic_for_paths",
            _explode_before_semantic_progress,
        )

        dispatcher = Dispatcher([])

        class _FakeBashPlugin:
            @staticmethod
            def supports(path):
                return path.name == "post_create.sh"

        dispatcher._plugin_set_registry.plugins_for = lambda _repo_id: [_FakeBashPlugin()]

        result = dispatcher.index_directory(
            ctx,
            repo,
            progress_callback=lambda snapshot: snapshots.append(dict(snapshot)),
        )

        store.close()
        assert result["indexed_files"] == 1
        assert result["semantic_stage"] == "failed"
        assert snapshots[-1]["stage"] == "force_full_closeout_handoff"
        assert snapshots[-1]["stage_family"] == "final_closeout"
        assert snapshots[-1]["last_progress_path"] == str(config_file.resolve())
        assert snapshots[-1]["in_flight_path"] is None

    def test_index_file_with_lexical_timeout_records_same_devcontainer_path_before_handoff(
        self, tmp_path, monkeypatch
    ):
        repo = tmp_path / "repo"
        config_file = repo / ".devcontainer" / "devcontainer.json"
        config_file.parent.mkdir(parents=True)
        config_file.write_text('{"name": "devcontainer"}\n', encoding="utf-8")
        stats = {
            "lexical_stage": "not_run",
            "lexical_files_attempted": 0,
            "lexical_files_completed": 0,
            "last_progress_path": None,
            "in_flight_path": None,
        }
        snapshots = []
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=MagicMock(),
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        mutation = Dispatcher([])._index_file_with_lexical_timeout(
            ctx,
            config_file,
            stats,
            progress_callback=lambda stage, family, source: snapshots.append(
                {
                    "stage": stage,
                    "stage_family": family,
                    "blocker_source": source,
                    "last_progress_path": stats["last_progress_path"],
                    "in_flight_path": stats["in_flight_path"],
                }
            ),
        )

        assert mutation.status == IndexResultStatus.INDEXED
        assert snapshots == [
            {
                "stage": "lexical_walking",
                "stage_family": "lexical",
                "blocker_source": "lexical_mutation",
                "last_progress_path": None,
                "in_flight_path": str(config_file.resolve()),
            }
        ]
        assert stats["lexical_stage"] == "walking"
        assert stats["lexical_files_attempted"] == 1
        assert stats["lexical_files_completed"] == 1
        assert stats["last_progress_path"] == str(config_file.resolve())
        assert stats["in_flight_path"] is None
        assert ".devcontainer/post_create.sh" not in stats["last_progress_path"]
        assert "tests/test_reindex_resume.py" not in stats["last_progress_path"]
        assert "scripts/validate_mcp_comprehensive.py" not in stats["last_progress_path"]
        assert "tests/root_tests/run_reranking_tests.py" not in stats["last_progress_path"]

    def test_index_directory_emits_exact_devcontainer_tail_pair_before_closeout_handoff(
        self, tmp_path, monkeypatch
    ):
        import mcp_server.dispatcher.dispatcher_enhanced as dispatcher_module
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        devcontainer_dir = repo / ".devcontainer"
        devcontainer_dir.mkdir(parents=True)
        post_create = devcontainer_dir / "post_create.sh"
        config_file = devcontainer_dir / "devcontainer.json"
        post_create.write_text("#!/bin/bash\necho devcontainer\n", encoding="utf-8")
        config_file.write_text('{"name": "devcontainer"}\n', encoding="utf-8")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )
        snapshots = []

        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: object())

        def _fake_index_file_with_lexical_timeout(self, _ctx, path, stats, progress_callback=None):
            stats["lexical_stage"] = "walking"
            stats["lexical_files_attempted"] += 1
            stats["in_flight_path"] = str(path.resolve())
            if progress_callback is not None:
                progress_callback("lexical_walking", "lexical", "lexical_mutation")
            stats["lexical_files_completed"] += 1
            stats["last_progress_path"] = str(path.resolve())
            stats["in_flight_path"] = None
            return IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            )

        monkeypatch.setattr(
            Dispatcher,
            "_index_file_with_lexical_timeout",
            _fake_index_file_with_lexical_timeout,
        )
        # Admit the shell half of the pair as if its plugin were enabled.
        original_admission = dispatcher_module._index_admission_reason
        monkeypatch.setattr(
            dispatcher_module,
            "_index_admission_reason",
            lambda path, root, is_excluded, size_bytes=None, **kwargs: (
                None
                if path.suffix == ".sh"
                else original_admission(path, root, is_excluded, size_bytes, **kwargs)
            ),
        )

        def _explode_before_semantic_progress(self, _ctx, _paths, progress_callback=None):
            raise RuntimeError("semantic closeout entry stalled before emitting progress")

        monkeypatch.setattr(
            Dispatcher,
            "rebuild_semantic_for_paths",
            _explode_before_semantic_progress,
        )

        result = Dispatcher([]).index_directory(
            ctx,
            repo,
            progress_callback=lambda snapshot: snapshots.append(dict(snapshot)),
        )

        store.close()
        assert result["indexed_files"] == 2
        assert result["semantic_stage"] == "failed"
        assert {
            snapshot["in_flight_path"]
            for snapshot in snapshots
            if snapshot["stage"] == "lexical_walking" and snapshot["in_flight_path"] is not None
        } == {str(post_create.resolve()), str(config_file.resolve())}
        assert snapshots[-1]["stage"] == "force_full_closeout_handoff"
        assert snapshots[-1]["stage_family"] == "final_closeout"
        assert snapshots[-1]["last_progress_path"] in {
            str(post_create.resolve()),
            str(config_file.resolve()),
        }
        assert snapshots[-1]["in_flight_path"] is None

    def test_index_directory_emits_optimized_upload_pair_before_closeout_handoff(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        scripts_dir = repo / "scripts"
        scripts_dir.mkdir(parents=True)
        prior_file = scripts_dir / "execute_optimized_analysis.py"
        prior_file.write_text(
            "class OptimizedAnalysisMetrics:\n"
            "    def as_dict(self):\n"
            "        return {'ok': True}\n\n"
            "class OptimizedAnalysisExecutor:\n"
            "    async def execute_optimized_analysis(self):\n"
            "        return {'status': 'ok'}\n\n"
            "    def _generate_final_results(self):\n"
            "        return {'final': True}\n\n"
            "async def main():\n"
            "    return await OptimizedAnalysisExecutor().execute_optimized_analysis()\n",
            encoding="utf-8",
        )
        blocked_file = scripts_dir / "index-artifact-upload-v2.py"
        blocked_file.write_text(
            "class CompatibilityAwareUploader:\n"
            "    def generate_compatibility_hash(self):\n"
            "        return 'hash'\n\n"
            "    def compress_indexes(self):\n"
            "        return ('archive', 'checksum', 1)\n\n"
            "    def create_metadata(self):\n"
            "        return {'ok': True}\n\n"
            "def main():\n"
            "    return CompatibilityAwareUploader().create_metadata()\n",
            encoding="utf-8",
        )
        (repo / ".mcp-index-bounded").write_text("code-index-mcp-v1\n")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )
        snapshots = []

        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: object())

        def _fake_walk(_directory, followlinks=False, onerror=None):
            assert callable(onerror)
            assert followlinks is False
            yield str(scripts_dir), [], [prior_file.name, blocked_file.name]

        def _explode_before_semantic_progress(self, _ctx, _paths, progress_callback=None):
            raise RuntimeError("semantic closeout entry stalled before emitting progress")

        monkeypatch.setattr("mcp_server.dispatcher.dispatcher_enhanced.os.walk", _fake_walk)
        monkeypatch.setattr(
            Dispatcher,
            "rebuild_semantic_for_paths",
            _explode_before_semantic_progress,
        )

        result = Dispatcher([]).index_directory(
            ctx,
            repo,
            progress_callback=lambda snapshot: snapshots.append(dict(snapshot)),
        )

        assert result["indexed_files"] == 2
        assert result["failed_files"] == 0
        assert result["semantic_stage"] == "failed"
        assert result["last_progress_path"] == str(blocked_file.resolve())
        lexical_pair = [
            snapshot
            for snapshot in snapshots
            if snapshot["stage"] == "lexical_walking"
            and snapshot["last_progress_path"] == str(prior_file.resolve())
            and snapshot["in_flight_path"] == str(blocked_file.resolve())
        ]
        assert lexical_pair
        with store._get_connection() as conn:
            analysis_symbols = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/execute_optimized_analysis.py') ORDER BY id"
                ).fetchall()
            ]
            upload_symbols = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/index-artifact-upload-v2.py') ORDER BY id"
                ).fetchall()
            ]
            analysis_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/execute_optimized_analysis.py')"
            ).fetchone()[0]
            upload_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/index-artifact-upload-v2.py')"
            ).fetchone()[0]
            analysis_fts = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/execute_optimized_analysis.py')"
            ).fetchall()
            upload_fts = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/index-artifact-upload-v2.py')"
            ).fetchall()
        store.close()
        assert analysis_symbols == [
            "OptimizedAnalysisMetrics",
            "as_dict",
            "OptimizedAnalysisExecutor",
            "execute_optimized_analysis",
            "_generate_final_results",
            "main",
        ]
        assert upload_symbols == [
            "CompatibilityAwareUploader",
            "generate_compatibility_hash",
            "compress_indexes",
            "create_metadata",
            "main",
        ]
        assert analysis_chunk_count == 0
        assert upload_chunk_count == 0
        assert len(analysis_fts) == 1
        assert "OptimizedAnalysisExecutor" in analysis_fts[0][0]
        assert "execute_optimized_analysis" in analysis_fts[0][0]
        assert len(upload_fts) == 1
        assert "CompatibilityAwareUploader" in upload_fts[0][0]
        assert "create_metadata" in upload_fts[0][0]
        assert snapshots[-1]["stage"] == "force_full_closeout_handoff"
        assert snapshots[-1]["stage_family"] == "final_closeout"
        assert snapshots[-1]["last_progress_path"] == str(blocked_file.resolve())
        assert snapshots[-1]["in_flight_path"] is None
        assert all(
            needle
            not in (
                (snapshot.get("last_progress_path") or "")
                + " "
                + (snapshot.get("in_flight_path") or "")
            )
            for needle in (
                "scripts/utilities/prepare_index_for_upload.py",
                "scripts/utilities/verify_tool_usage.py",
                "scripts/map_repos_to_qdrant.py",
                "scripts/create_claude_code_aware_report.py",
            )
            for snapshot in snapshots
        )
        assert snapshots[-1]["stage"] == "force_full_closeout_handoff"
        assert snapshots[-1]["stage_family"] == "final_closeout"
        assert snapshots[-1]["last_progress_path"] == str(blocked_file.resolve())
        assert snapshots[-1]["in_flight_path"] is None
        assert all(
            needle
            not in (
                (snapshot.get("last_progress_path") or "")
                + " "
                + (snapshot.get("in_flight_path") or "")
            )
            for needle in (
                "scripts/check_test_index_schema.py",
                "scripts/ensure_test_repos_indexed.py",
                "scripts/index_missing_repos_semantic.py",
                "scripts/identify_working_indexes.py",
            )
            for snapshot in snapshots
        )

    def test_index_directory_keeps_invalid_exact_bounded_python_path_discoverable(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        scripts_dir = repo / "scripts"
        scripts_dir.mkdir(parents=True)
        blocked_file = scripts_dir / "consolidate_real_performance_data.py"
        blocked_file.write_text(
            "class PerformanceDataConsolidator:\n"
            "    def __init__(self):\n"
            '        self.transcript_dir = Path("Path.home() / ".claude"/projects")\n',
            encoding="utf-8",
        )
        (repo / ".mcp-index-bounded").write_text("code-index-mcp-v1\n")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 1
        assert result["failed_files"] == 0
        assert result["last_progress_path"] == str(blocked_file.resolve())
        with store._get_connection() as conn:
            symbol_count = conn.execute(
                "SELECT COUNT(*) FROM symbols WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/consolidate_real_performance_data.py')"
            ).fetchone()[0]
            chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/consolidate_real_performance_data.py')"
            ).fetchone()[0]
            fts_rows = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'scripts/consolidate_real_performance_data.py')"
            ).fetchall()
        store.close()
        assert symbol_count == 0
        assert chunk_count == 0
        assert len(fts_rows) == 1
        assert 'Path("Path.home() / ".claude"/projects")' in fts_rows[0][0]

    def test_index_directory_uses_exact_bounded_json_path_for_archive_tail_successor(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        archive_json = repo / "analysis_archive" / "semantic_vs_sql_comparison_1750926162.json"
        archive_json.parent.mkdir(parents=True)
        archive_json.write_text('{"comparison": "archive tail"}\n', encoding="utf-8")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        def _unexpected_json_plugin_load(_self, language):
            if language == "json":
                raise AssertionError(
                    "exact bounded archive-tail JSON path should bypass plugin load"
                )
            return None

        monkeypatch.setattr(Dispatcher, "_ensure_plugin_loaded", _unexpected_json_plugin_load)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 1
        assert result["failed_files"] == 0
        assert result["lexical_stage"] == "completed"
        assert result["last_progress_path"] == str(archive_json.resolve())
        with store._get_connection() as conn:
            chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'analysis_archive/semantic_vs_sql_comparison_1750926162.json')"
            ).fetchone()[0]
            fts_rows = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'analysis_archive/semantic_vs_sql_comparison_1750926162.json')"
            ).fetchall()
        store.close()
        assert chunk_count == 0
        assert len(fts_rows) == 1
        assert "archive tail" in fts_rows[0][0]

    def test_index_directory_uses_exact_bounded_json_path_for_optimized_final_report_pair(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.plugins.markdown_plugin.plugin import MarkdownPlugin
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        report_dir = repo / "final_optimized_report_final_report_1750958096"
        report_dir.mkdir(parents=True)
        report_json = report_dir / "final_report_data.json"
        report_markdown = report_dir / "FINAL_OPTIMIZED_ANALYSIS_REPORT.md"
        unrelated_json = repo / "config.json"
        report_json.write_text(
            "{\n"
            '  "session_id": "final_report_1750958096",\n'
            '  "business_metrics": {"time_reduction_percent": 81.0},\n'
            '  "executive_dashboard": {"headline_metrics": {"speedup_factor": "5.3x"}},\n'
            '  "technical_analysis": {"throughput_improvement": "5.3x"},\n'
            '  "recommendations": {"immediate_actions": ["Deploy optimized analysis framework"]}\n'
            "}\n",
            encoding="utf-8",
        )
        report_markdown.write_text(
            "# Optimized Enhanced MCP Analysis - Final Report\n\n"
            "## Executive Summary\n\n"
            "A concise summary.\n\n"
            "## Technical Achievements\n\n"
            "- Parallelization and bounded indexing.\n\n"
            "## Financial Analysis\n\n"
            "- Savings and ROI.\n\n"
            "## Quality Improvements\n\n"
            "- Better precision.\n\n"
            "## Strategic Recommendations\n\n"
            "- Preserve discoverability.\n",
            encoding="utf-8",
        )
        unrelated_json.write_text('{"name": "config"}\n', encoding="utf-8")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        class _FakeJsonPlugin:
            lang = "json"
            language = "json"

            def indexFile(self, path, content):
                if Path(path).resolve() == report_json.resolve():
                    raise AssertionError(
                        "exact bounded optimized final report JSON path should bypass plugin load"
                    )
                return {"symbols": [], "chunks": [{"content": content}], "metadata": {"fake": True}}

        def _unexpected_markdown_heavy_path(*_args, **_kwargs):
            raise AssertionError(
                "heavy Markdown path should not run for the optimized final report Markdown file"
            )

        original_ensure_plugin_loaded = Dispatcher._ensure_plugin_loaded

        monkeypatch.setattr(
            Dispatcher,
            "_ensure_plugin_loaded",
            lambda _self, language: (
                _FakeJsonPlugin()
                if language == "json"
                else original_ensure_plugin_loaded(_self, language)
            ),
        )
        monkeypatch.setattr(MarkdownPlugin, "extract_structure", _unexpected_markdown_heavy_path)
        monkeypatch.setattr(MarkdownPlugin, "chunk_document", _unexpected_markdown_heavy_path)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        plugin = MarkdownPlugin()
        assert (
            plugin._resolve_lightweight_reason(
                report_markdown, report_markdown.read_text(encoding="utf-8")
            )
            == "analysis_report_path"
        )

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 3
        assert result["failed_files"] == 0
        assert result["lexical_stage"] == "completed"
        assert result["last_progress_path"] in {
            str(report_json.resolve()),
            str(report_markdown.resolve()),
            str(unrelated_json.resolve()),
        }
        with store._get_connection() as conn:
            report_json_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = "
                "'final_optimized_report_final_report_1750958096/final_report_data.json')"
            ).fetchone()[0]
            report_json_fts_rows = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = "
                "'final_optimized_report_final_report_1750958096/final_report_data.json')"
            ).fetchall()
            report_markdown_symbols = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM symbols WHERE file_id IN "
                    "(SELECT id FROM files WHERE relative_path = "
                    "'final_optimized_report_final_report_1750958096/FINAL_OPTIMIZED_ANALYSIS_REPORT.md') "
                    "ORDER BY id"
                ).fetchall()
            ]
            report_markdown_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = "
                "'final_optimized_report_final_report_1750958096/FINAL_OPTIMIZED_ANALYSIS_REPORT.md')"
            ).fetchone()[0]
            report_markdown_fts_rows = conn.execute(
                "SELECT content FROM fts_code WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = "
                "'final_optimized_report_final_report_1750958096/FINAL_OPTIMIZED_ANALYSIS_REPORT.md')"
            ).fetchall()
            unrelated_json_chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN "
                "(SELECT id FROM files WHERE relative_path = 'config.json')"
            ).fetchone()[0]
        store.close()

        assert report_json_chunk_count == 0
        assert len(report_json_fts_rows) == 1
        assert "business_metrics" in report_json_fts_rows[0][0]
        assert "executive_dashboard" in report_json_fts_rows[0][0]
        assert "recommendations" in report_json_fts_rows[0][0]
        assert report_markdown_symbols == [
            "Optimized Enhanced MCP Analysis - Final Report",
            "Optimized Enhanced MCP Analysis - Final Report",
            "Executive Summary",
            "Technical Achievements",
            "Financial Analysis",
            "Quality Improvements",
            "Strategic Recommendations",
        ]
        assert report_markdown_chunk_count == 0
        assert len(report_markdown_fts_rows) == 1
        assert "Technical Achievements" in report_markdown_fts_rows[0][0]
        assert "Strategic Recommendations" in report_markdown_fts_rows[0][0]
        assert unrelated_json_chunk_count > 0

    def test_index_directory_uses_exact_bounded_paths_for_legacy_codex_phase_loop_runtime(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        launch_file = (
            repo
            / ".codex"
            / "phase-loop"
            / "runs"
            / "20260424T180441Z-01-gagov-execute"
            / "launch.json"
        )
        terminal_file = (
            repo
            / ".codex"
            / "phase-loop"
            / "runs"
            / "20260427T071807Z-02-artpub-execute"
            / "terminal-summary.json"
        )
        heartbeat_file = (
            repo
            / ".codex"
            / "phase-loop"
            / "runs"
            / "20260427T085911Z-02-mrready-execute"
            / "heartbeat.json"
        )
        archive_events = (
            repo / ".codex" / "phase-loop" / "archive" / "20260424T211515Z" / "events.jsonl"
        )
        archive_state = (
            repo / ".codex" / "phase-loop" / "archive" / "20260424T211515Z" / "state.json"
        )
        for path in (launch_file, terminal_file, heartbeat_file, archive_events, archive_state):
            path.parent.mkdir(parents=True, exist_ok=True)
        launch_file.write_text('{"command": ["codex"], "phase": "GAGOV"}\n', encoding="utf-8")
        terminal_file.write_text(
            '{"artifact_paths": {"terminal": "terminal-summary.json"}, "terminal_status": "executed", "next_action": "preserve"}\n',
            encoding="utf-8",
        )
        heartbeat_file.write_text(
            '{"phase": "MRREADY", "current_phase": "MRREADY", "next_action": "monitor"}\n',
            encoding="utf-8",
        )
        archive_events.write_text(
            '{"phase": "GARC", "next_action": "resume"}\n{"phase": "GAREL", "next_action": "wait"}\n',
            encoding="utf-8",
        )
        archive_state.write_text(
            '{"current_phase": "GARC", "artifact_paths": ["launch.json"]}\n', encoding="utf-8"
        )

        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        def _unexpected_json_plugin_load(_self, language):
            if language == "json":
                raise AssertionError(
                    "legacy .codex/phase-loop JSON paths should bypass plugin load"
                )
            return None

        monkeypatch.setattr(Dispatcher, "_ensure_plugin_loaded", _unexpected_json_plugin_load)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 5
        assert result["failed_files"] == 0
        with store._get_connection() as conn:
            chunk_counts = conn.execute(
                "SELECT relative_path, COUNT(*) FROM code_chunks "
                "JOIN files ON code_chunks.file_id = files.id "
                "GROUP BY relative_path"
            ).fetchall()
            fts_rows = dict(
                conn.execute(
                    "SELECT relative_path, content FROM fts_code "
                    "JOIN files ON fts_code.file_id = files.id"
                ).fetchall()
            )
        store.close()
        assert chunk_counts == []
        assert ".codex/phase-loop/runs/20260424T180441Z-01-gagov-execute/launch.json" in fts_rows
        assert (
            "command"
            in fts_rows[".codex/phase-loop/runs/20260424T180441Z-01-gagov-execute/launch.json"]
        )
        assert (
            ".codex/phase-loop/runs/20260427T071807Z-02-artpub-execute/terminal-summary.json"
            in fts_rows
        )
        assert (
            "terminal_status"
            in fts_rows[
                ".codex/phase-loop/runs/20260427T071807Z-02-artpub-execute/terminal-summary.json"
            ]
        )
        assert (
            ".codex/phase-loop/runs/20260427T085911Z-02-mrready-execute/heartbeat.json" in fts_rows
        )
        assert (
            "current_phase"
            in fts_rows[".codex/phase-loop/runs/20260427T085911Z-02-mrready-execute/heartbeat.json"]
        )
        assert ".codex/phase-loop/archive/20260424T211515Z/events.jsonl" in fts_rows
        assert "next_action" in fts_rows[".codex/phase-loop/archive/20260424T211515Z/events.jsonl"]
        assert ".codex/phase-loop/archive/20260424T211515Z/state.json" in fts_rows
        assert "current_phase" in fts_rows[".codex/phase-loop/archive/20260424T211515Z/state.json"]

    def test_index_directory_uses_exact_bounded_paths_for_legacy_codex_phase_loop_heartbeat_pair(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        launch_file = (
            repo
            / ".codex"
            / "phase-loop"
            / "runs"
            / "20260427T071207Z-01-artpub-plan"
            / "launch.json"
        )
        heartbeat_file = (
            repo
            / ".codex"
            / "phase-loop"
            / "runs"
            / "20260427T071207Z-01-artpub-plan"
            / "heartbeat.json"
        )
        prior_terminal = (
            repo
            / ".codex"
            / "phase-loop"
            / "runs"
            / "20260427T081107Z-08-ciflow-plan"
            / "terminal-summary.json"
        )
        for path in (launch_file, heartbeat_file, prior_terminal):
            path.parent.mkdir(parents=True, exist_ok=True)
        launch_file.write_text(
            '{"command": ["codex", "exec"], "phase": "ARTPUB", ".codex/phase-loop": "legacy"}\n',
            encoding="utf-8",
        )
        heartbeat_file.write_text(
            '{"phase": "ARTPUB", "current_phase": "ARTPUB", "status": "exited", "heartbeat_status": "exited"}\n',
            encoding="utf-8",
        )
        prior_terminal.write_text(
            '{"artifact_paths": {"terminal": "terminal-summary.json"}, "terminal_status": "interrupted", "current_phase": "SEMQUERYFULLREBOUNDTAIL"}\n',
            encoding="utf-8",
        )

        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        def _unexpected_json_plugin_load(_self, language):
            if language == "json":
                raise AssertionError(
                    "legacy .codex/phase-loop JSON paths should bypass plugin load"
                )
            return None

        monkeypatch.setattr(Dispatcher, "_ensure_plugin_loaded", _unexpected_json_plugin_load)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 3
        assert result["failed_files"] == 0
        with store._get_connection() as conn:
            chunk_counts = conn.execute(
                "SELECT relative_path, COUNT(*) FROM code_chunks "
                "JOIN files ON code_chunks.file_id = files.id "
                "GROUP BY relative_path"
            ).fetchall()
            fts_rows = dict(
                conn.execute(
                    "SELECT relative_path, content FROM fts_code "
                    "JOIN files ON fts_code.file_id = files.id"
                ).fetchall()
            )
        store.close()
        assert chunk_counts == []
        assert ".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/launch.json" in fts_rows
        assert (
            "command"
            in fts_rows[".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/launch.json"]
        )
        assert (
            "phase"
            in fts_rows[".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/launch.json"]
        )
        assert (
            ".codex/phase-loop"
            in fts_rows[".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/launch.json"]
        )
        assert ".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/heartbeat.json" in fts_rows
        assert (
            "current_phase"
            in fts_rows[".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/heartbeat.json"]
        )
        assert (
            "status"
            in fts_rows[".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/heartbeat.json"]
        )
        assert (
            "heartbeat_status"
            in fts_rows[".codex/phase-loop/runs/20260427T071207Z-01-artpub-plan/heartbeat.json"]
        )
        assert (
            ".codex/phase-loop/runs/20260427T081107Z-08-ciflow-plan/terminal-summary.json"
            in fts_rows
        )
        assert (
            "terminal_status"
            in fts_rows[
                ".codex/phase-loop/runs/20260427T081107Z-08-ciflow-plan/terminal-summary.json"
            ]
        )

    def test_index_directory_keeps_canonical_phase_loop_json_on_normal_plugin_path(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        legacy_launch = (
            repo
            / ".codex"
            / "phase-loop"
            / "runs"
            / "20260424T180441Z-01-gagov-execute"
            / "launch.json"
        )
        canonical_state = repo / ".phase-loop" / "state.json"
        for path in (legacy_launch, canonical_state):
            path.parent.mkdir(parents=True, exist_ok=True)
        legacy_launch.write_text('{"command": ["codex"], "phase": "GAGOV"}\n', encoding="utf-8")
        canonical_state.write_text('{"current_phase": "SEMCODEXLOOPTAIL"}\n', encoding="utf-8")

        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        json_plugin = Mock()
        json_plugin.language = "json"
        json_plugin.lang = "json"
        json_plugin.supports.side_effect = lambda path: Path(path).suffix == ".json"
        json_plugin.indexFile.return_value = {
            "symbols": [],
            "chunks": [],
            "metadata": {"plugin_path": "normal_json_plugin"},
        }

        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([json_plugin]).index_directory(ctx, repo)

        assert result["indexed_files"] == 2
        assert result["failed_files"] == 0
        assert json_plugin.indexFile.call_count == 1
        indexed_path = json_plugin.indexFile.call_args.args[0]
        assert Path(indexed_path).resolve() == canonical_state.resolve()
        with store._get_connection() as conn:
            fts_rows = dict(
                conn.execute(
                    "SELECT relative_path, content FROM fts_code "
                    "JOIN files ON fts_code.file_id = files.id"
                ).fetchall()
            )
        store.close()
        assert ".codex/phase-loop/runs/20260424T180441Z-01-gagov-execute/launch.json" in fts_rows
        assert ".phase-loop/state.json" in fts_rows

    def test_index_directory_emits_archive_tail_successor_before_closeout_handoff(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        prior_file = (
            repo
            / "analysis_archive"
            / "scripts_archive"
            / "scripts_test_files"
            / "verify_mcp_fix.py"
        )
        prior_file.parent.mkdir(parents=True)
        prior_file.write_text("def verify_fix():\n    return True\n", encoding="utf-8")
        archive_json = repo / "analysis_archive" / "semantic_vs_sql_comparison_1750926162.json"
        archive_json.write_text('{"comparison": "archive tail"}\n', encoding="utf-8")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )
        snapshots = []

        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: object())

        def _fake_walk(_directory, followlinks=False, onerror=None):
            assert callable(onerror)
            assert followlinks is False
            yield str(prior_file.parent), [], [prior_file.name]
            yield str(archive_json.parent), [], [archive_json.name]

        def _explode_before_semantic_progress(self, _ctx, _paths, progress_callback=None):
            raise RuntimeError("semantic closeout entry stalled before emitting progress")

        monkeypatch.setattr("mcp_server.dispatcher.dispatcher_enhanced.os.walk", _fake_walk)
        monkeypatch.setattr(
            Dispatcher,
            "rebuild_semantic_for_paths",
            _explode_before_semantic_progress,
        )

        result = Dispatcher([]).index_directory(
            ctx,
            repo,
            progress_callback=lambda snapshot: snapshots.append(dict(snapshot)),
        )

        store.close()
        assert result["indexed_files"] == 2
        assert result["semantic_stage"] == "failed"
        lexical_pair = [
            snapshot
            for snapshot in snapshots
            if snapshot["stage"] == "lexical_walking"
            and snapshot["last_progress_path"] == str(prior_file.resolve())
            and snapshot["in_flight_path"] == str(archive_json.resolve())
        ]
        assert lexical_pair
        assert snapshots[-1]["stage"] == "force_full_closeout_handoff"
        assert snapshots[-1]["stage_family"] == "final_closeout"
        assert snapshots[-1]["last_progress_path"] == str(archive_json.resolve())
        assert snapshots[-1]["in_flight_path"] is None
        assert all(
            needle
            not in (
                (snapshot.get("last_progress_path") or "")
                + " "
                + (snapshot.get("in_flight_path") or "")
            )
            for needle in (
                ".devcontainer/devcontainer.json",
                "mcp_server/visualization/quick_charts.py",
                "docs/benchmarks/production_benchmark.md",
                "test_workspace/",
            )
            for snapshot in snapshots
        )

    def test_index_directory_keeps_unrelated_json_files_off_exact_devcontainer_bypass(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        config_file = repo / "config.json"
        repo.mkdir()
        config_file.write_text('{"name": "config"}\n', encoding="utf-8")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        calls = []

        class _FakeJsonPlugin:
            lang = "json"
            language = "json"

            def indexFile(self, path, content):
                calls.append(Path(path).name)
                return {"symbols": [], "chunks": [], "metadata": {"fake": True}}

        monkeypatch.setattr(
            Dispatcher, "_ensure_plugin_loaded", lambda _self, language: _FakeJsonPlugin()
        )
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 1
        assert result["failed_files"] == 0
        assert result["last_progress_path"] == str(config_file.resolve())
        assert calls == ["config.json"]

    def test_index_directory_keeps_other_bounded_python_tests_on_chunked_path(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.plugins.python_plugin.plugin import Plugin
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        test_file = repo / "tests" / "test_benchmarks.py"
        test_file.parent.mkdir(parents=True)
        test_file.write_text(
            "def test_benchmark_listing():\n" "    return 'ok'\n",
            encoding="utf-8",
        )
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )

        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 1
        assert result["failed_files"] == 0
        assert result["last_progress_path"] == str(test_file.resolve())
        with store._get_connection() as conn:
            chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'tests/test_benchmarks.py')"
            ).fetchone()[0]
        store.close()
        assert chunk_count > 0
        assert Plugin._BOUNDED_CHUNK_PATHS == _PLUGIN_BOUNDED_CHUNK_PATHS

    def test_index_directory_keeps_unrelated_status_markdown_on_heavy_path(
        self, tmp_path, monkeypatch
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo = tmp_path / "repo"
        status_doc = repo / "docs" / "status" / "SEMANTIC_DOGFOOD_REBUILD.md"
        status_doc.parent.mkdir(parents=True)
        status_doc.write_text(
            "# Semantic Dogfood Rebuild\n\n## Dogfood Verdict\n\n- Preserve the existing heavy Markdown path here.\n",
            encoding="utf-8",
        )
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = RepoContext(
            repo_id="test-repo-id-0001",
            sqlite_store=store,
            workspace_root=repo,
            tracked_branch="main",
            registry_entry=SimpleNamespace(
                tracked_branch="main",
                path=repo,
                name="repo",
                repository_id="test-repo-id-0001",
            ),
        )
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)

        result = Dispatcher([]).index_directory(ctx, repo)

        assert result["indexed_files"] == 1
        assert result["failed_files"] == 0
        assert result["last_progress_path"] == str(status_doc.resolve())
        with store._get_connection() as conn:
            chunk_count = conn.execute(
                "SELECT COUNT(*) FROM code_chunks WHERE file_id IN (SELECT id FROM files WHERE relative_path = 'docs/status/SEMANTIC_DOGFOOD_REBUILD.md')"
            ).fetchone()[0]
        store.close()
        assert chunk_count > 0

    def test_index_directory_runs_lexical_then_summaries_then_semantic(self, tmp_path, monkeypatch):
        events = []
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        target = tmp_path / "sample.py"
        target.write_text("x = 1\n")

        class FakeWriter:
            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                events.append(("summary", sorted(str(path) for path in kwargs["target_paths"])))
                return SimpleNamespace(
                    summaries_written=1,
                    chunks_attempted=1,
                    authoritative_chunks=1,
                    missing_chunk_ids=[],
                    files_attempted=1,
                    files_summarized=1,
                )

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                events.append(("semantic", [str(path) for path in paths], kwargs))
                return {"files_indexed": 1, "files_failed": 0, "files_skipped": 0}

        remaining_counts = [1, 0]

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: 0 if events and events[-1][0] == "summary" else 1,
        )

        def _fake_index_file(self, _ctx, path, do_semantic=False):
            events.append(("lexical", str(path), do_semantic))
            return IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            )

        monkeypatch.setattr(Dispatcher, "index_file", _fake_index_file)

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert [event[0] for event in events] == ["lexical", "summary", "semantic"]
        assert result["lexical_stage"] == "completed"
        assert result["lexical_files_attempted"] == 1
        assert result["lexical_files_completed"] == 1
        assert result["last_progress_path"] == str(target.resolve())
        assert result["semantic_stage"] == "indexed"

    def test_index_directory_blocks_semantic_stage_when_summaries_missing(
        self, tmp_path, monkeypatch
    ):
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        target = tmp_path / "sample.py"
        target.write_text("x = 1\n")

        class FakeWriter:
            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                return SimpleNamespace(
                    summaries_written=0,
                    chunks_attempted=1,
                    authoritative_chunks=0,
                    missing_chunk_ids=["chunk-1"],
                    files_attempted=1,
                    files_summarized=0,
                    remaining_chunks=0,
                )

        semantic_called = {"value": False}

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                semantic_called["value"] = True
                return {"files_indexed": 0, "files_failed": 0, "files_skipped": 0}

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: 1,
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert semantic_called["value"] is False
        assert result["semantic_stage"] == "blocked_missing_summaries"
        assert result["semantic_blocked"] == 1

    def test_index_directory_retries_summary_generation_until_scope_is_drained(
        self, tmp_path, monkeypatch
    ):
        summary_limits = []
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        target = tmp_path / "sample.py"
        target.write_text("x = 1\n")

        class FakeWriter:
            call_count = 0

            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                FakeWriter.call_count += 1
                summary_limits.append(kwargs["limit"])
                assert kwargs["max_batches"] == 1
                if FakeWriter.call_count == 1:
                    return SimpleNamespace(
                        summaries_written=1,
                        chunks_attempted=1,
                        authoritative_chunks=1,
                        missing_chunk_ids=[],
                        files_attempted=1,
                        files_summarized=1,
                    )
                return SimpleNamespace(
                    summaries_written=1,
                    chunks_attempted=1,
                    authoritative_chunks=1,
                    missing_chunk_ids=[],
                    files_attempted=1,
                    files_summarized=1,
                )

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                return {"files_indexed": 1, "files_failed": 0, "files_skipped": 0}

        unresolved = [{"remaining": 2}, {"remaining": 1}, {"remaining": 0}]

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: remaining_counts.pop(0),
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: unresolved.pop(0)["remaining"],
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert result["semantic_stage"] == "indexed"
        assert result["summaries_written"] == 2
        assert result["summary_chunks_attempted"] == 2
        assert summary_limits == [64, 64]

    def test_index_directory_blocks_when_summary_progress_plateaus(self, tmp_path, monkeypatch):
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        target = tmp_path / "sample.py"
        target.write_text("x = 1\n")

        class FakeWriter:
            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                assert kwargs["max_batches"] == 1
                return SimpleNamespace(
                    summaries_written=1,
                    chunks_attempted=1,
                    authoritative_chunks=1,
                    missing_chunk_ids=["chunk-1"],
                    files_attempted=1,
                    files_summarized=1,
                )

        semantic_called = {"value": False}

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                semantic_called["value"] = True
                return {"files_indexed": 1, "files_failed": 0, "files_skipped": 0}

        unresolved = [{"remaining": 2}, {"remaining": 2}, {"remaining": 2}]

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: unresolved.pop(0)["remaining"],
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert semantic_called["value"] is False
        assert result["semantic_stage"] == "blocked_summary_plateau"
        assert result["semantic_blocked"] == 1
        assert result["summary_missing_chunks"] == 2
        assert result["summary_passes"] == 2

    def test_index_directory_retries_summary_timeout_with_smaller_batch_limit(
        self, tmp_path, monkeypatch
    ):
        summary_limits = []
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        target = tmp_path / "sample.py"
        target.write_text("x = 1\n")

        class FakeWriter:
            call_count = 0

            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                FakeWriter.call_count += 1
                summary_limits.append(kwargs["limit"])
                assert kwargs["max_batches"] == 1
                if FakeWriter.call_count == 1:
                    raise TimeoutError("synthetic timeout")
                return SimpleNamespace(
                    summaries_written=1,
                    chunks_attempted=1,
                    authoritative_chunks=1,
                    missing_chunk_ids=[],
                    files_attempted=1,
                    files_summarized=1,
                )

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                return {"files_indexed": 1, "files_failed": 0, "files_skipped": 0}

        unresolved = [{"remaining": 1}, {"remaining": 1}, {"remaining": 0}]

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: unresolved.pop(0)["remaining"],
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert result["semantic_stage"] == "indexed"
        assert result["summaries_written"] == 1
        assert result["summary_passes"] == 1
        assert summary_limits == [64, 32]

    def test_index_directory_blocks_on_first_summary_call_timeout(self, tmp_path, monkeypatch):
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        first = tmp_path / "sample_a.md"
        second = tmp_path / "sample_b.md"
        first.write_text("doc\n")
        second.write_text("doc\n")

        class FakeWriter:
            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                assert kwargs["max_batches"] == 1
                return SimpleNamespace(
                    summaries_written=0,
                    chunks_attempted=1,
                    authoritative_chunks=0,
                    missing_chunk_ids=["sample-a-chunk-1", "sample-a-chunk-2"],
                    files_attempted=1,
                    files_summarized=0,
                    remaining_chunks=2,
                    scope_drained=False,
                    blocked_call_reason="timeout",
                    blocked_call_file_path=str(first),
                    blocked_call_chunk_ids=["sample-a-chunk-1"],
                    blocked_call_timeout_seconds=30.0,
                )

        semantic_called = {"value": False}

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                semantic_called["value"] = True
                return {"files_indexed": 2, "files_failed": 0, "files_skipped": 0}

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: 2,
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert semantic_called["value"] is False
        assert result["semantic_stage"] == "blocked_summary_call_timeout"
        assert result["semantic_blocked"] == 2
        assert result["summary_passes"] == 0
        assert result["summary_missing_chunks"] == 2
        assert result["summary_remaining_chunks"] == 2
        assert result["summary_call_timed_out"] is True
        assert result["summary_call_file_path"] == str(first)
        assert result["summary_call_chunk_ids"] == ["sample-a-chunk-1"]
        assert result["summary_call_timeout_seconds"] == 30.0

    def test_index_directory_emits_force_full_progress_snapshots(self, tmp_path, monkeypatch):
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        first = tmp_path / "sample_a.md"
        second = tmp_path / "sample_b.md"
        first.write_text("doc\n")
        second.write_text("doc\n")
        snapshots = []

        class FakeWriter:
            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                return SimpleNamespace(
                    summaries_written=0,
                    chunks_attempted=1,
                    authoritative_chunks=0,
                    missing_chunk_ids=["sample-a-chunk-1", "sample-a-chunk-2"],
                    files_attempted=1,
                    files_summarized=0,
                    remaining_chunks=2,
                    scope_drained=False,
                    blocked_call_reason="timeout",
                    blocked_call_file_path=str(first),
                    blocked_call_chunk_ids=["sample-a-chunk-1"],
                    blocked_call_timeout_seconds=30.0,
                )

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: object(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: 2,
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(
            ctx,
            tmp_path,
            progress_callback=lambda snapshot: snapshots.append(dict(snapshot)),
        )

        stages = [snapshot["stage"] for snapshot in snapshots]
        assert stages == [
            "lexical_walking",
            "lexical_walking",
            "lexical_walking",
            "lexical_walking",
            "force_full_closeout_handoff",
            "summary_shutdown_started",
            "blocked_summary_call_timeout",
        ]
        assert snapshots[0]["stage_family"] == "lexical"
        assert {
            snapshots[0]["in_flight_path"],
            snapshots[2]["in_flight_path"],
        } == {str(first.resolve()), str(second.resolve())}
        assert snapshots[1]["last_progress_path"] == snapshots[0]["in_flight_path"]
        assert snapshots[3]["last_progress_path"] == snapshots[2]["in_flight_path"]
        assert snapshots[4]["stage_family"] == "final_closeout"
        assert snapshots[4]["last_progress_path"] == snapshots[3]["last_progress_path"]
        assert snapshots[4]["in_flight_path"] is None
        assert snapshots[5]["stage_family"] == "summary_shutdown"
        assert snapshots[6]["stage_family"] == "semantic_closeout"
        assert snapshots[6]["summary_call_timed_out"] is True
        assert snapshots[6]["summary_call_file_path"] == str(first)
        assert snapshots[6]["semantic_stage"] == "blocked_summary_call_timeout"
        assert result["semantic_stage"] == "blocked_summary_call_timeout"

    def test_index_directory_classifies_post_lexical_storage_closeout(self, tmp_path, monkeypatch):
        store = MagicMock(db_path=str(tmp_path / "index.db"))
        store.health_check.return_value = {
            "status": "degraded",
            "journal_mode": "WAL",
            "busy_timeout_ms": 5000,
            "readonly": True,
        }
        store.get_readonly_diagnostics.return_value = {
            "storage_failure_family": "sqlite_operational",
            "storage_failure_reason": "disk_io_error",
            "storage_failure_message": "disk I/O error",
            "readonly": True,
        }
        ctx = _make_repo_ctx(sqlite_store=store)
        sample = tmp_path / "sample.py"
        sample.write_text("x = 1\n", encoding="utf-8")
        snapshots = []

        class FakeSemanticIndexer:
            def index_files_batch(self, *_args, **_kwargs):
                raise TransientArtifactError("disk I/O error")

        monkeypatch.setattr(
            "mcp_server.dispatcher.dispatcher_enhanced.reload_settings",
            lambda: SimpleNamespace(
                semantic_default_profile="oss_high",
                semantic_preflight_timeout_seconds=5,
                get_profile_summarization_config=lambda _profile: {},
            ),
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher, "_get_semantic_indexer", lambda self, _ctx: FakeSemanticIndexer()
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: 0,
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(
            ctx,
            tmp_path,
            progress_callback=lambda snapshot: snapshots.append(dict(snapshot)),
        )

        assert result["semantic_stage"] == "blocked_storage_error"
        assert result["semantic_error"] == "disk I/O error"
        assert result["semantic_blocker"] == {
            "code": "storage_closeout",
            "message": "disk I/O error",
        }
        assert result["storage_failure_family"] == "sqlite_operational"
        assert result["storage_failure_reason"] == "disk_io_error"
        assert result["storage_diagnostics"]["readonly"] is True
        assert snapshots[-1]["stage"] == "blocked_storage_error"
        assert snapshots[-1]["stage_family"] == "final_closeout"
        assert snapshots[-1]["blocker_source"] == "storage_closeout"

    def test_index_directory_skips_fast_report_family_via_repo_ignore_boundary(
        self, tmp_path, monkeypatch
    ):
        ctx = _make_repo_ctx()
        (tmp_path / ".mcp-index-ignore").write_text("fast_test_results/fast_report_*.md\n")
        sample = tmp_path / "src" / "sample.py"
        sample.parent.mkdir()
        sample.write_text("x = 1\n")
        fast_report = tmp_path / "fast_test_results" / "fast_report_20250628_193425.md"
        fast_report.parent.mkdir()
        fast_report.write_text("# generated\n")

        monkeypatch.setattr(
            "mcp_server.dispatcher.dispatcher_enhanced.os.walk",
            lambda _root, followlinks=False, onerror=None: [
                (str(tmp_path), ["src", "fast_test_results"], []),
                (str(sample.parent), [], [sample.name]),
                (str(fast_report.parent), [], [fast_report.name]),
            ],
        )
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert result["indexed_files"] == 1
        assert result["ignored_files"] == 1
        assert result["failed_files"] == 0
        assert result["lexical_files_attempted"] == 1
        assert result["last_progress_path"] == str(sample.resolve())
        assert result["last_progress_path"] != str(fast_report.resolve())

    def test_index_directory_prunes_test_workspace_after_devcontainer_tail(
        self, tmp_path, monkeypatch
    ):
        ctx = _make_repo_ctx()
        (tmp_path / ".mcp-index-ignore").write_text(
            "fast_test_results/fast_report_*.md\ntest_workspace/\n"
        )
        devcontainer = tmp_path / ".devcontainer" / "devcontainer.json"
        devcontainer.parent.mkdir()
        devcontainer.write_text('{"name": "devcontainer"}\n', encoding="utf-8")
        fast_report = tmp_path / "fast_test_results" / "fast_report_20250628_193425.md"
        fast_report.parent.mkdir()
        fast_report.write_text("# generated\n", encoding="utf-8")
        ignored_workspace_file = (
            tmp_path / "test_workspace" / "real_repos" / "search_scaling" / "package.json"
        )
        ignored_workspace_file.parent.mkdir(parents=True)
        ignored_workspace_file.write_text('{"name": "ignored-fixture"}\n', encoding="utf-8")
        later_file = tmp_path / "src" / "later.py"
        later_file.parent.mkdir()
        later_file.write_text("value = 1\n", encoding="utf-8")

        def _fake_walk(_root, followlinks=False, onerror=None):
            assert callable(onerror)
            root_dirnames = [".devcontainer", "fast_test_results", "test_workspace", "src"]
            yield str(tmp_path), root_dirnames, []
            if ".devcontainer" in root_dirnames:
                yield str(devcontainer.parent), [], [devcontainer.name]
            if "fast_test_results" in root_dirnames:
                yield str(fast_report.parent), [], [fast_report.name]
            if "test_workspace" in root_dirnames:
                raise AssertionError(
                    "ignored test_workspace subtree should be pruned before walking"
                )
            if "src" in root_dirnames:
                yield str(later_file.parent), [], [later_file.name]

        monkeypatch.setattr("mcp_server.dispatcher.dispatcher_enhanced.os.walk", _fake_walk)
        monkeypatch.setattr(Dispatcher, "_get_semantic_indexer", lambda self, _ctx: None)
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert result["indexed_files"] == 2
        assert result["ignored_files"] == 1
        assert result["failed_files"] == 0
        assert result["lexical_files_attempted"] == 2
        assert result["last_progress_path"] == str(later_file.resolve())
        assert result["last_progress_path"] != str(devcontainer.resolve())
        assert result["last_progress_path"] != str(ignored_workspace_file.resolve())

    def test_index_directory_keeps_halving_summary_limit_until_timeout_recovers(
        self, tmp_path, monkeypatch
    ):
        summary_limits = []
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        target = tmp_path / "sample.py"
        target.write_text("x = 1\n")

        class FakeWriter:
            call_count = 0

            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                FakeWriter.call_count += 1
                summary_limits.append(kwargs["limit"])
                assert kwargs["max_batches"] == 1
                if FakeWriter.call_count < 4:
                    raise TimeoutError("synthetic timeout")
                return SimpleNamespace(
                    summaries_written=1,
                    chunks_attempted=1,
                    authoritative_chunks=1,
                    missing_chunk_ids=[],
                    files_attempted=1,
                    files_summarized=1,
                    remaining_chunks=0,
                    scope_drained=True,
                )

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                return {"files_indexed": 1, "files_failed": 0, "files_skipped": 0}

        unresolved = [1, 1, 1, 1, 0]

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: unresolved.pop(0),
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert result["semantic_stage"] == "indexed"
        assert result["summaries_written"] == 1
        assert result["summary_passes"] == 1
        assert summary_limits == [64, 32, 16, 8]

    def test_index_directory_returns_bounded_summary_continuation_for_repo_scope(
        self, tmp_path, monkeypatch
    ):
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        first = tmp_path / "sample_a.py"
        second = tmp_path / "sample_b.py"
        first.write_text("x = 1\n")
        second.write_text("y = 2\n")

        class FakeWriter:
            call_count = 0

            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                FakeWriter.call_count += 1
                assert kwargs["max_batches"] == 1
                return SimpleNamespace(
                    summaries_written=1,
                    chunks_attempted=1,
                    authoritative_chunks=1,
                    missing_chunk_ids=[f"chunk-{FakeWriter.call_count}"],
                    files_attempted=1,
                    files_summarized=1,
                )

        semantic_called = {"value": False}

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                semantic_called["value"] = True
                return {"files_indexed": 2, "files_failed": 0, "files_skipped": 0}

        unresolved = [9, 8, 7, 6, 5, 4, 3, 2, 1]

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: unresolved.pop(0),
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert semantic_called["value"] is False
        assert result["semantic_stage"] == "blocked_missing_summaries"
        assert result["semantic_blocked"] == 2
        assert result["summary_passes"] == 8
        assert result["summaries_written"] == 8
        assert result["summary_missing_chunks"] == 1
        assert result["summary_remaining_chunks"] == 1
        assert result["summary_scope_drained"] is False
        assert result["summary_continuation_required"] is True
        assert "8 bounded summary passes" in result["semantic_error"]

    def test_index_directory_uses_strict_remaining_for_repo_scope_continuation(
        self, tmp_path, monkeypatch
    ):
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        first = tmp_path / "sample_a.md"
        second = tmp_path / "sample_b.md"
        first.write_text("doc\n")
        second.write_text("doc\n")

        class FakeWriter:
            call_count = 0

            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                FakeWriter.call_count += 1
                assert kwargs["max_batches"] == 1
                return SimpleNamespace(
                    summaries_written=1,
                    chunks_attempted=1,
                    authoritative_chunks=1,
                    missing_chunk_ids=[f"chunk-{FakeWriter.call_count}"],
                    files_attempted=1,
                    files_summarized=1,
                    remaining_chunks=9 - FakeWriter.call_count,
                    scope_drained=False,
                )

        semantic_called = {"value": False}

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                semantic_called["value"] = True
                return {"files_indexed": 2, "files_failed": 0, "files_skipped": 0}

        strict_counts = list(range(9, 0, -1))

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: strict_counts.pop(0),
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert semantic_called["value"] is False
        assert result["semantic_stage"] == "blocked_missing_summaries"
        assert result["summary_passes"] == 8
        assert result["summary_remaining_chunks"] == 1
        assert result["summary_missing_chunks"] == 1
        assert result["summary_scope_drained"] is False
        assert result["summary_continuation_required"] is True

    def test_index_directory_bootstraps_missing_collection_before_semantic_writes(
        self, tmp_path, monkeypatch
    ):
        events = []
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        target = tmp_path / "sample.py"
        target.write_text("x = 1\n")

        class FakeWriter:
            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                assert kwargs["max_batches"] == 1
                return SimpleNamespace(
                    summaries_written=1,
                    chunks_attempted=1,
                    authoritative_chunks=1,
                    missing_chunk_ids=[],
                    files_attempted=1,
                    files_summarized=1,
                )

        preflight_calls = {"count": 0}

        def _fake_preflight(**_kwargs):
            preflight_calls["count"] += 1
            if preflight_calls["count"] == 1:
                payload = {
                    "overall_ready": False,
                    "can_write_semantic_vectors": False,
                    "blocker": {
                        "code": "collection_missing",
                        "message": "Qdrant collection is missing for the active semantic profile",
                    },
                    "effective_config": {
                        "selected_profile": "oss_high",
                        "collection_name": "code_index__oss_high__v1",
                        "normalized_collection_name": "code_index__oss_high__v1",
                        "qdrant_url": "http://localhost:6333",
                        "vector_dimension": 4096,
                        "distance_metric": "cosine",
                    },
                }
            else:
                payload = {
                    "overall_ready": True,
                    "can_write_semantic_vectors": True,
                    "blocker": None,
                    "effective_config": {
                        "selected_profile": "oss_high",
                        "collection_name": "code_index__oss_high__v1",
                        "normalized_collection_name": "code_index__oss_high__v1",
                        "qdrant_url": "http://localhost:6333",
                        "vector_dimension": 4096,
                        "distance_metric": "cosine",
                    },
                }
            return SimpleNamespace(to_dict=lambda: payload)

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                events.append(("semantic", [str(path) for path in paths], kwargs))
                return {"files_indexed": 1, "files_failed": 0, "files_skipped": 0}

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            _fake_preflight,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.bootstrap_active_profile_collection",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"status": "created", "message": "created"},
                status="created",
                message="created",
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: remaining.pop(0),
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        remaining = [1, 0]

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert preflight_calls["count"] == 2
        assert result["semantic_stage"] == "indexed"
        assert result["semantic_collection_bootstrap"]["status"] == "created"

    @pytest.mark.parametrize("indexed", [0, 1])
    @pytest.mark.parametrize("outcome", ["blocked", "failed"])
    def test_index_directory_records_semantic_batch_blockers(
        self, tmp_path, monkeypatch, indexed, outcome
    ):
        ctx = _make_repo_ctx(sqlite_store=MagicMock(db_path=str(tmp_path / "index.db")))
        target = tmp_path / "sample.py"
        target.write_text("x = 1\n")
        if indexed:
            (tmp_path / "successful.py").write_text("x = 2\n")

        class FakeWriter:
            def __init__(self, *args, **kwargs):
                pass

            async def process_scope(self, **kwargs):
                return SimpleNamespace(
                    summaries_written=1,
                    chunks_attempted=1,
                    authoritative_chunks=1,
                    missing_chunk_ids=[],
                    files_attempted=1,
                    files_summarized=1,
                )

        class FakeSemanticIndexer:
            def index_files_batch(self, paths, **kwargs):
                return {
                    "files_indexed": indexed,
                    "files_failed": int(outcome == "failed"),
                    "files_skipped": 0,
                    "files_blocked": int(outcome == "blocked"),
                    "semantic_blocker": {
                        "code": "semantic_batch_blocked",
                        "message": "Semantic batch writes were blocked after summaries were generated",
                    },
                    "semantic_error": "Semantic batch writes were blocked after summaries were generated",
                }

        monkeypatch.setattr(
            "mcp_server.indexing.summarization.ComprehensiveChunkWriter",
            FakeWriter,
        )
        monkeypatch.setattr(
            "mcp_server.setup.semantic_preflight.run_semantic_preflight",
            lambda **_kwargs: SimpleNamespace(
                to_dict=lambda: {"can_write_semantic_vectors": True, "blocker": None}
            ),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_get_semantic_indexer",
            lambda self, _ctx: FakeSemanticIndexer(),
        )
        monkeypatch.setattr(
            Dispatcher,
            "_count_missing_summaries_for_paths",
            lambda self, _ctx, _paths: 0,
        )
        monkeypatch.setattr(
            Dispatcher,
            "index_file",
            lambda self, _ctx, path, do_semantic=False: IndexResult(
                status=IndexResultStatus.INDEXED,
                path=path,
                observed_hash=None,
                actual_hash=None,
            ),
        )

        result = Dispatcher([]).index_directory(ctx, tmp_path)

        assert result["semantic_stage"] == f"{outcome}_semantic_batch"
        assert result[f"semantic_{outcome}"] == 1
        assert (
            result["semantic_error"]
            == "Semantic batch writes were blocked after summaries were generated"
        )

    def test_remove_file_accepts_ctx(self, tmp_path):
        """remove_file(ctx, path) must accept ctx as first positional arg."""
        ctx = _make_repo_ctx()
        d = Dispatcher([])
        f = tmp_path / "foo.py"
        f.write_text("x = 1")
        d.remove_file(ctx, f)  # must not raise

    def test_move_file_accepts_ctx(self, tmp_path):
        """move_file(ctx, old, new) must accept ctx as first positional arg."""
        ctx = _make_repo_ctx()
        d = Dispatcher([])
        d.move_file(ctx, tmp_path / "old.py", tmp_path / "new.py")  # must not raise

    def test_remove_file_uses_ctx_repository_row(self, tmp_path):
        """remove_file must delete from the repository row matching ctx root, not row 1."""
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo_a = tmp_path / "repo-a"
        repo_b = tmp_path / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()
        target_a = repo_a / "same.py"
        target_b = repo_b / "same.py"
        target_a.write_text("a = 1\n")
        target_b.write_text("b = 1\n")

        store = SQLiteStore(str(tmp_path / "index.db"))
        row_a = store.ensure_repository_row(repo_a, name="a")
        row_b = store.ensure_repository_row(repo_b, name="b")
        store.store_file(repository_id=row_a, path=target_a, relative_path="same.py")
        store.store_file(repository_id=row_b, path=target_b, relative_path="same.py")

        ctx = _make_repo_ctx(store)
        ctx.registry_entry.path = repo_b
        ctx.registry_entry.name = "b"
        ctx = RepoContext(
            repo_id=ctx.repo_id,
            sqlite_store=store,
            workspace_root=repo_b,
            tracked_branch=ctx.tracked_branch,
            registry_entry=ctx.registry_entry,
        )

        result = Dispatcher([]).remove_file(ctx, target_b)

        assert result.status == IndexResultStatus.DELETED
        assert store.get_file_by_path("same.py", row_a) is not None
        assert store.get_file_by_path("same.py", row_b) is None

    def test_index_file_returns_not_found_for_missing_required_path(self, tmp_path):
        ctx = _make_repo_ctx(workspace_root=tmp_path)
        result = Dispatcher([]).index_file(ctx, tmp_path / "missing.py")

        assert result.status == IndexResultStatus.NOT_FOUND
        assert result.error == "file not found"

    def test_index_file_returns_explicit_plugin_failure(self, tmp_path):
        plugin = MagicMock(spec=IPlugin, lang="python")
        plugin.supports.return_value = True
        plugin.indexFile.side_effect = RuntimeError("plugin boom")
        dispatcher = Dispatcher([plugin])
        ctx = _make_repo_ctx(workspace_root=tmp_path)
        target = tmp_path / "test.py"
        target.write_text("x = 1\n")

        result = dispatcher.index_file(ctx, target)

        assert result.status == IndexResultStatus.ERROR
        assert result.error == "plugin boom"

    def test_index_file_persists_plugin_shard_to_ctx_sqlite_store(self, tmp_path):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        target = repo_root / "sample.py"
        target.write_text("def persisted():\n    return 1\n")
        store = SQLiteStore(str(tmp_path / "index.db"))

        plugin = MagicMock(spec=IPlugin, lang="python")
        plugin.language = "python"
        plugin.supports.return_value = True
        plugin.indexFile.return_value = {
            "file": str(target),
            "language": "python",
            "symbols": [
                {
                    "symbol": "persisted",
                    "kind": "function",
                    "line": 1,
                    "span": [1, 2],
                    "signature": "def persisted():",
                }
            ],
        }
        ctx = _make_repo_ctx(store)
        ctx.registry_entry.path = repo_root
        ctx.registry_entry.name = "repo"
        ctx = RepoContext(
            repo_id=ctx.repo_id,
            sqlite_store=store,
            workspace_root=repo_root,
            tracked_branch=ctx.tracked_branch,
            registry_entry=ctx.registry_entry,
        )

        result = Dispatcher([plugin]).index_file(ctx, target)

        repo_row = store.ensure_repository_row(repo_root, name="repo")
        file_row = store.get_file_by_path("sample.py", repo_row)
        assert result.status == IndexResultStatus.INDEXED
        assert file_row is not None
        assert store.get_symbol("persisted")[0]["file_id"] == file_row["id"]

    def test_index_file_returns_skipped_unchanged_when_cache_matches(self, tmp_path):
        plugin = MagicMock(spec=IPlugin, lang="python")
        plugin.supports.return_value = True
        plugin.indexFile.return_value = {"symbols": []}
        dispatcher = Dispatcher([plugin])
        ctx = _make_repo_ctx(workspace_root=tmp_path)
        target = tmp_path / "test.py"
        target.write_text("x = 1\n")

        first = dispatcher.index_file(ctx, target)
        second = dispatcher.index_file(ctx, target)

        assert first.status == IndexResultStatus.INDEXED
        assert second.status == IndexResultStatus.SKIPPED_UNCHANGED

    @pytest.mark.parametrize("guarded", [False, True])
    @pytest.mark.parametrize("failure", ["exception", "semantic_failed", "semantic_blocked"])
    def test_single_file_semantic_failure_retries_unchanged_content(
        self, tmp_path, monkeypatch, guarded, failure
    ):
        from mcp_server.storage.sqlite_store import SQLiteStore

        target = tmp_path / "sample.py"
        target.write_text("value = 1\n")
        store = SQLiteStore(str(tmp_path / "index.db"))
        ctx = _make_repo_ctx(store, workspace_root=tmp_path)
        plugin = MagicMock(spec=IPlugin, lang="python")
        plugin.language = "python"
        plugin.supports.return_value = True
        plugin.indexFile.return_value = {"symbols": []}
        dispatcher = Dispatcher([plugin], semantic_search_enabled=False)
        monkeypatch.setattr(dispatcher, "_get_semantic_indexer", lambda ctx: object())
        semantic = MagicMock(
            side_effect=[
                RuntimeError("provider failed") if failure == "exception" else {failure: 1},
                {"semantic_indexed": 1, "semantic_failed": 0, "semantic_blocked": 0},
            ]
        )
        monkeypatch.setattr(dispatcher, "rebuild_semantic_for_paths", semantic)

        def index():
            if guarded:
                return dispatcher.index_file_guarded(
                    ctx, target, hashlib.sha256(target.read_bytes()).hexdigest()
                )
            return dispatcher.index_file(ctx, target)

        try:
            assert index().status == IndexResultStatus.ERROR
            assert store.get_file(target) is not None
            assert str(target) not in dispatcher._file_cache
            assert index().status == IndexResultStatus.INDEXED
            assert semantic.call_count == 2
            assert index().status == IndexResultStatus.SKIPPED_UNCHANGED
        finally:
            dispatcher.shutdown()
            store.close()

    def test_skip_cache_does_not_suppress_writes_to_another_store(self, tmp_path):
        from dataclasses import replace

        from mcp_server.storage.sqlite_store import SQLiteStore

        target = tmp_path / "sample.py"
        target.write_text("value = 1\n")
        plugin = MagicMock(spec=IPlugin, lang="python")
        plugin.language = "python"
        plugin.supports.return_value = True
        plugin.indexFile.return_value = {"symbols": []}
        dispatcher = Dispatcher([plugin])
        stores = [SQLiteStore(str(tmp_path / name)) for name in ("active.db", "staged.db")]
        ctx = _make_repo_ctx(stores[0])
        ctx.registry_entry.path = tmp_path
        ctx = replace(ctx, workspace_root=tmp_path)
        try:
            assert dispatcher.index_file(ctx, target).status == IndexResultStatus.INDEXED
            staged_ctx = replace(ctx, sqlite_store=stores[1])
            assert dispatcher.index_file(staged_ctx, target).status == IndexResultStatus.INDEXED
            assert stores[1].get_file(target)["content_hash"] == dispatcher._get_file_hash(
                target.read_text()
            )
            assert (
                dispatcher.index_file(staged_ctx, target).status
                == IndexResultStatus.SKIPPED_UNCHANGED
            )
            target.write_text("value = 2\n")
            assert dispatcher.index_file(staged_ctx, target).status == IndexResultStatus.INDEXED
            assert dispatcher.index_file(ctx, target).status == IndexResultStatus.INDEXED
        finally:
            for store in stores:
                store.close()

    def test_remove_file_returns_not_found_when_repo_row_missing(self, tmp_path):
        from mcp_server.storage.sqlite_store import SQLiteStore

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        target = repo_root / "missing.py"
        target.write_text("x = 1\n")
        store = SQLiteStore(str(tmp_path / "index.db"))
        store.ensure_repository_row(repo_root, name="repo")
        ctx = _make_repo_ctx(store)
        ctx.registry_entry.path = repo_root
        ctx.registry_entry.name = "repo"
        ctx = RepoContext(
            repo_id=ctx.repo_id,
            sqlite_store=store,
            workspace_root=repo_root,
            tracked_branch=ctx.tracked_branch,
            registry_entry=ctx.registry_entry,
        )

        result = Dispatcher([]).remove_file(ctx, target)

        assert result.status == IndexResultStatus.NOT_FOUND

    def test_runtime_feature_status_registered_refuses_missing_generation_owner(
        self,
    ):
        ctx = _make_repo_ctx(MagicMock())
        ctx.registry_entry.path = ctx.workspace_root
        d = Dispatcher([])
        d._semantic_registry = None
        d._semantic_indexer_fallback = None

        status = d.get_runtime_feature_status(ctx)

        assert status["semantic"]["status"] == "unavailable"
        assert status["semantic"]["reason"] == "semantic_indexer_unavailable"

    def test_plugins_takes_no_ctx(self):
        """plugins() is process-global; must accept no ctx arg."""
        d = Dispatcher([])
        result = d.plugins()
        assert isinstance(result, list)

    def test_supported_languages_takes_no_ctx(self):
        """supported_languages() is process-global; must accept no ctx arg."""
        d = Dispatcher([])
        result = d.supported_languages()
        assert isinstance(result, list)

    def test_get_plugins_for_file_accepts_ctx(self, tmp_path):
        """get_plugins_for_file(ctx, path) must accept ctx as first arg."""
        ctx = _make_repo_ctx()
        d = Dispatcher([])
        f = tmp_path / "test.py"
        result = d.get_plugins_for_file(ctx, f)
        assert isinstance(result, list)

    def test_search_scoped_to_ctx_repo_id(self):
        """Results from search(ctx_a, q) must not bleed store_b data."""
        store_a = MagicMock()
        store_a.search_bm25.return_value = [
            {"filepath": "/repo_a/x.py", "snippet": "foo", "score": 1.0, "language": "python"}
        ]
        store_a.find_best_chunk_for_file = MagicMock(return_value=None)

        store_b = MagicMock()
        store_b.search_bm25.return_value = [
            {"filepath": "/repo_b/y.py", "snippet": "foo", "score": 1.0, "language": "python"}
        ]

        ctx_a = _make_repo_ctx(store_a)
        d = Dispatcher([])
        list(d.search(ctx_a, "foo"))
        # store_b must never be touched
        store_b.search_bm25.assert_not_called()


class TestSimpleDispatcherProtocolConformance:
    """SimpleDispatcher must conform to the query subset of DispatcherProtocol (SL-1.1)."""

    def test_isinstance_dispatcher_protocol(self):
        """runtime_checkable isinstance check must pass for SimpleDispatcher."""
        d = SimpleDispatcher()
        assert isinstance(d, DispatcherProtocol)

    def test_ctor_rejects_sqlite_store_kwarg(self):
        """SimpleDispatcher() must raise TypeError when sqlite_store= is passed."""
        with pytest.raises(TypeError):
            SimpleDispatcher(sqlite_store=MagicMock())

    def test_search_accepts_ctx(self):
        """SimpleDispatcher.search(ctx, query) must accept ctx first positional arg."""
        store = MagicMock()
        store.search_bm25.return_value = []
        ctx = _make_repo_ctx(store)
        d = SimpleDispatcher()
        results = list(d.search(ctx, "hello"))
        assert isinstance(results, list)

    def test_health_check_accepts_ctx(self):
        """SimpleDispatcher.health_check(ctx) must accept ctx."""
        ctx = _make_repo_ctx()
        d = SimpleDispatcher()
        result = d.health_check(ctx)
        assert isinstance(result, dict)

    def test_get_statistics_accepts_ctx(self):
        """SimpleDispatcher.get_statistics(ctx) must accept ctx."""
        ctx = _make_repo_ctx()
        d = SimpleDispatcher()
        result = d.get_statistics(ctx)
        assert isinstance(result, dict)


class TestStorageCrossRepoCoordinatorDeleted:
    """mcp_server.storage.cross_repo_coordinator must be deleted (SL-1.1)."""

    def test_storage_cross_repo_import_raises(self):
        """Importing from mcp_server.storage.cross_repo_coordinator must raise ModuleNotFoundError."""
        import importlib
        import sys

        # Remove from sys.modules cache if already imported (pre-deletion)
        sys.modules.pop("mcp_server.storage.cross_repo_coordinator", None)
        with pytest.raises((ModuleNotFoundError, ImportError)):
            importlib.import_module("mcp_server.storage.cross_repo_coordinator")
