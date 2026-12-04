"""scripts/graph_stats.py: the pure parts (scopes, totals, report shape)."""
from scripts import graph_stats


def test_scopes_are_the_whole_clone_and_the_fastapi_package():
    scopes = graph_stats.scopes("/tmp/fastapi-0f7b6fd")
    assert scopes == {"whole_repo": "/tmp/fastapi-0f7b6fd/",
                      "fastapi_package": "/tmp/fastapi-0f7b6fd/fastapi/"}


def test_report_totals_nodes_and_edges_per_scope():
    counts = {
        "whole_repo": {"nodes": {"File": 3, "Function": 5}, "edges": {"CALLS": 4, "CONTAINS": 5},
                       "calls_cross_file": 2, "calls_to_init": 0},
        "fastapi_package": {"nodes": {"File": 1}, "edges": {}, "calls_cross_file": 0,
                            "calls_to_init": 0},
    }
    report = graph_stats.build_report(
        counts, repo_url="u", commit="abc", path="/tmp/x", scan_seconds=1.25,
        graph_version=3)

    assert report["scopes"]["whole_repo"]["total_nodes"] == 8
    assert report["scopes"]["whole_repo"]["total_edges"] == 9
    assert report["scopes"]["fastapi_package"]["total_nodes"] == 1
    assert report["scopes"]["fastapi_package"]["total_edges"] == 0
    assert report["source"] == {"repo_url": "u", "commit": "abc", "path": "/tmp/x"}
    assert report["scan"]["seconds"] == 1.25
    assert report["scan"]["graph_version"] == 3
    assert "edge_rule" in report["definitions"]
