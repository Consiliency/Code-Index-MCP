"""One Java file through the Java plugin."""

import pytest

pytest.importorskip("javalang")

from mcp_server.plugins.java_plugin import Plugin  # noqa: E402


def test_java_plugin_simple():
    """Test basic Java plugin functionality."""

    # Simple Java code
    java_code = """package com.example;

import java.util.List;
import java.util.ArrayList;

public class HelloWorld {
    private String message;
    
    public HelloWorld(String message) {
        this.message = message;
    }
    
    public void sayHello() {
        System.out.println(message);
    }
    
    public static void main(String[] args) {
        HelloWorld hw = new HelloWorld("Hello, World!");
        hw.sayHello();
    }
}"""

    # Create plugin without semantic search to simplify
    plugin = Plugin(enable_semantic=False)

    assert plugin.supports("HelloWorld.java")
    assert not plugin.supports("hello.py")

    shard = plugin.indexFile("HelloWorld.java", java_code)
    assert [(symbol["kind"], symbol["symbol"]) for symbol in shard["symbols"]] == [
        ("class", "HelloWorld"),
        ("field", "message"),
        ("constructor", "HelloWorld"),
        ("method", "sayHello"),
        ("method", "main"),
    ]

    lines = [result["line"] for result in plugin.search("HelloWorld")]
    assert lines == [6, 9, 18]
