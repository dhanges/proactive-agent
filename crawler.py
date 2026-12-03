import os
from parser import parse_file
from graph_writer import update_file, remove_missing_files, relink
from resolver import repo_root
from db import close_driver
from ignore import find_source_files, reload_repo_spec
from test_generator import generate_tests_for_repo


def find_python_files(directory):
    return find_source_files(directory)


def clear_graph(directory):
    from db import get_driver
    with get_driver().session() as session:
        total = session.run("""
            MATCH (n) WHERE n.file STARTS WITH $directory
                         OR (n:File AND n.path STARTS WITH $directory)
            RETURN count(n) AS total
        """, directory=directory).single()["total"]
        session.run("""
            MATCH (n) WHERE n.file STARTS WITH $directory
                         OR (n:File AND n.path STARTS WITH $directory)
            DETACH DELETE n
        """, directory=directory)
    print(f"  Cleared {total} existing nodes.")


def crawl(directory, full=False, generate_tests=True, analyse_complexity=True):
    """
    Sync a repository into the Structure DB. By default this is incremental:
    files whose content hash matches the graph are skipped, and only changed
    functions are re-analysed for complexity. full=True rebuilds from scratch.
    analyse_complexity=False and generate_tests=False make no LLM calls at all.
    """
    print(f"Crawling: {directory}" + (" (full rebuild)" if full else ""))
    print("─" * 40)
    reload_repo_spec()

    if full:
        print("Phase 0: Clearing existing graph...")
        clear_graph(directory)

    files = find_python_files(directory)
    print(f"Found {len(files)} Python files\n")

    removed = remove_missing_files(directory, files)
    if removed:
        print(f"Removed {len(removed)} deleted file(s) from the graph.\n")

    print("Phase 1: Parsing all files...")
    parsed_results = []
    for filepath in files:
        result = parse_file(filepath)
        parsed_results.append(result)
        if result["error"]:
            print(f"  ERROR: {filepath} — {result['error']}")

    # write every file first, then resolve calls and imports once: a call
    # can only be resolved when the file it imports from is in the graph
    print("\nPhase 2: Syncing graph...")
    root = repo_root(directory)
    changed_by_file = {}
    for result in parsed_results:
        update = update_file(result, root=root, link=False)
        if not update["skipped"]:
            changed_by_file[result["filepath"]] = update["changed"]
    print(f"  {len(changed_by_file)} file(s) changed, "
          f"{len(parsed_results) - len(changed_by_file)} unchanged.")
    if changed_by_file:
        linked = relink(root, list(changed_by_file))
        print(f"  Resolved {linked['calls']} call(s) and {linked['imports']} import(s) "
              f"from {linked['callers']} function(s).")

    if analyse_complexity:
        print("\nPhase 3: Analysing complexity...")
        from complexity_analyzer import update_complexity_in_graph
        for filepath, changed in changed_by_file.items():
            update_complexity_in_graph(filepath, only=changed)
    print("\n" + "─" * 40)
    print(f"Done. {len(parsed_results)} files in Structure DB.")

    if generate_tests:
        print("\nPhase 4: Generating tests...")
        generate_tests_for_repo(directory, only=list(changed_by_file) if not full else None)


if __name__ == "__main__":
    import sys
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        print("Usage: python crawler.py <directory> [--full]")
        sys.exit(1)
    crawl(args[0], full="--full" in sys.argv)
