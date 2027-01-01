"""A small Maven project through the Java plugin."""

from pathlib import Path

import pytest

pytest.importorskip("javalang")

from mcp_server.plugins.java_plugin import Plugin  # noqa: E402

MAIN = "src/main/java/com/example"


@pytest.fixture
def plugin(monkeypatch, tmp_path):
    """The plugin after it indexed the main sources of a Maven project."""
    project_root = tmp_path

    # Create Maven project structure
    (project_root / "src/main/java/com/example").mkdir(parents=True)
    (project_root / "src/test/java/com/example").mkdir(parents=True)

    # Create a sample pom.xml
    pom_content = """<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0"
         xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
         xsi:schemaLocation="http://maven.apache.org/POM/4.0.0 
         http://maven.apache.org/xsd/maven-4.0.0.xsd">
    <modelVersion>4.0.0</modelVersion>
    
    <groupId>com.example</groupId>
    <artifactId>test-project</artifactId>
    <version>1.0.0</version>
    
    <dependencies>
        <dependency>
            <groupId>junit</groupId>
            <artifactId>junit</artifactId>
            <version>4.13.2</version>
            <scope>test</scope>
        </dependency>
        <dependency>
            <groupId>org.apache.commons</groupId>
            <artifactId>commons-lang3</artifactId>
            <version>3.12.0</version>
        </dependency>
    </dependencies>
</project>"""
    (project_root / "pom.xml").write_text(pom_content)

    # Create sample Java files
    main_class = """package com.example;

import java.util.List;
import java.util.ArrayList;
import org.apache.commons.lang3.StringUtils;

/**
 * Main application class demonstrating various Java features.
 */
public class Application {
    private String name;
    private List<String> features;
    
    public Application(String name) {
        this.name = name;
        this.features = new ArrayList<>();
    }
    
    public void addFeature(String feature) {
        if (StringUtils.isNotBlank(feature)) {
            features.add(feature);
        }
    }
    
    public List<String> getFeatures() {
        return new ArrayList<>(features);
    }
    
    public static void main(String[] args) {
        Application app = new Application("Test App");
        app.addFeature("Feature 1");
        app.addFeature("Feature 2");
        
        System.out.println("Application: " + app.name);
        System.out.println("Features: " + app.getFeatures());
    }
}"""
    (project_root / "src/main/java/com/example/Application.java").write_text(main_class)

    # Create an interface
    interface_code = """package com.example;

import java.util.List;

/**
 * Service interface with generic type support.
 */
public interface Service<T> {
    void process(T item);
    List<T> getAll();
    T findById(String id);
}"""
    (project_root / "src/main/java/com/example/Service.java").write_text(interface_code)

    # Create implementation
    impl_code = """package com.example;

import java.util.List;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Map;

/**
 * Implementation of the Service interface.
 */
public class ServiceImpl<T extends Model> implements Service<T> {
    private Map<String, T> storage = new HashMap<>();
    
    @Override
    public void process(T item) {
        storage.put(item.getId(), item);
    }
    
    @Override
    public List<T> getAll() {
        return new ArrayList<>(storage.values());
    }
    
    @Override
    public T findById(String id) {
        return storage.get(id);
    }
}"""
    (project_root / "src/main/java/com/example/ServiceImpl.java").write_text(impl_code)

    # Create Model class
    model_code = """package com.example;

/**
 * Base model class.
 */
public abstract class Model {
    protected String id;
    
    public String getId() {
        return id;
    }
    
    public void setId(String id) {
        this.id = id;
    }
}"""
    (project_root / "src/main/java/com/example/Model.java").write_text(model_code)

    # Create a test class
    test_code = """package com.example;

import org.junit.Test;
import org.junit.Before;
import static org.junit.Assert.*;

public class ApplicationTest {
    private Application app;
    
    @Before
    public void setUp() {
        app = new Application("Test");
    }
    
    @Test
    public void testAddFeature() {
        app.addFeature("Test Feature");
        assertEquals(1, app.getFeatures().size());
    }
    
    @Test
    public void testEmptyFeature() {
        app.addFeature("");
        assertEquals(0, app.getFeatures().size());
    }
}"""
    (project_root / "src/test/java/com/example/ApplicationTest.java").write_text(test_code)

    monkeypatch.chdir(project_root)
    plugin = Plugin(enable_semantic=False)
    # Created on first use, and knows only files indexed after that
    assert plugin.type_analyzer
    for name in ("Application", "Service", "ServiceImpl", "Model"):
        path = f"{MAIN}/{name}.java"
        plugin.indexFile(path, Path(path).read_text())
    return plugin


def test_java_plugin(plugin):
    """Symbols, build file, types, imports, packages and search of the project."""
    assert plugin.supports("Application.java")
    assert plugin.supports(Path(f"{MAIN}/Application.java"))
    assert not plugin.supports("test.py")

    app_path = f"{MAIN}/Application.java"
    shard = plugin.indexFile(app_path, Path(app_path).read_text())
    assert [(symbol["kind"], symbol["symbol"]) for symbol in shard["symbols"]] == [
        ("class", "Application"),
        ("field", "name"),
        ("field", "features"),
        ("constructor", "Application"),
        ("method", "addFeature"),
        ("method", "getFeatures"),
        ("method", "main"),
    ]
    assert shard["symbols"][-1]["qualified_name"] == "com.example.Application.main"

    dependencies = {
        (dep.group_id, dep.name, dep.version, dep.is_dev_dependency)
        for dep in plugin.get_project_dependencies()
    }
    assert dependencies == {
        ("junit", "junit", "4.13.2", True),
        ("org.apache.commons", "commons-lang3", "3.12.0", False),
    }

    type_info = plugin.type_analyzer.get_type_info("ServiceImpl", "")
    assert type_info.is_generic
    assert type_info.type_name == "com.example.ServiceImpl"

    import_info = plugin.import_resolver.parse_import_statement("import java.util.List;")
    assert import_info.module_path == "java.util.List"
    assert not import_info.is_static
    assert not import_info.is_wildcard

    hierarchy = plugin.get_class_hierarchy("ServiceImpl")
    assert [name.partition("<")[0] for name in hierarchy["implements"]] == ["Service"]

    packages = plugin.get_package_structure()
    assert set(packages) == {"com.example"}
    assert len(packages["com.example"]) == 4

    results = list(plugin.search("Application"))
    assert app_path in {result["file"] for result in results}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="known limit in java_plugin/AGENTS.md: the chunker supplies no name to compare",
)
def test_java_definition_and_references(plugin):
    """getDefinition and, through it, findReferences find a class of the project."""
    assert plugin.getDefinition("Model") is not None
    assert list(plugin.findReferences("Model"))
