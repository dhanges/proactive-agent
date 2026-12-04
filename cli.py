import sys
import argparse
from dotenv import load_dotenv
load_dotenv()


def cmd_watch(args):
    """Start the file watcher on a directory."""
    from watcher import watch
    watch(args.path)


def cmd_scan(args):
    """One-time scan of a directory — parse, analyze, run pipeline."""
    from crawler import crawl
    from orchestrator import run_pipeline
    import os

    from ignore import find_source_files

    print(f"Scanning: {args.path}")
    if args.graph_only:
        # structure only: no complexity LLM calls, no tests, no fix pipeline
        crawl(args.path, full=args.full, generate_tests=False, analyse_complexity=False)
        return
    crawl(args.path, full=args.full)

    from actor import git_actor
    who = git_actor(args.path)
    for filepath in find_source_files(args.path):
        run_pipeline(filepath, triggered_by=who)


def cmd_log(args):
    """Display the audit ledger in a formatted table."""
    from ledger import query_log, query_by_entity

    if args.entity:
        rows = query_by_entity(args.entity)
        print(f"\nAudit log for entity: '{args.entity}'")
    else:
        rows = query_log(limit=args.limit)
        print(f"\nAudit log (last {args.limit} entries)")

    if not rows:
        print("  No entries found.")
        return

    print("─" * 80)
    for row in rows:
        status = "✓PASS" if row.validation_passed else "✗ FAIL"
        complexity = f"{row.complexity_before} → {row.complexity_after}" \
                     if row.complexity_before else "bug fix"
        print(f"{status}  {row.timestamp.strftime('%Y-%m-%d %H:%M')}  "
              f"{row.affected_file}")
        print(f"       {row.issue_type} | {complexity} | "
              f"tests: {row.tests_passed}/{row.tests_run} | "
              f"retries: {row.retry_count}")
        if getattr(row, "triggered_by", None):
            print(f"       triggered by: {row.triggered_by}"
                  + (f" | approved by: {row.approved_by}" if row.approved_by else ""))
        if hasattr(row, 'entities_changed') and row.entities_changed:
            import json
            try:
                entities = json.loads(row.entities_changed) \
                    if isinstance(row.entities_changed, str) \
                    else row.entities_changed
                print(f"       entities: {', '.join(entities)}")
            except Exception:
                pass
        print("─" * 80)


def cmd_fixes(args):
    """Review queue: list proposals, approve or reject one."""
    import fixes
    from actor import git_actor
    who = args.actor if getattr(args, "actor", None) else git_actor(".")

    if args.fixes_command == "list":
        rows = fixes.list_proposals(status=args.status, limit=args.limit)
        if not rows:
            print("No proposals" + (f" with status {args.status}." if args.status else "."))
            return
        for p in rows:
            created = p["created_at"].strftime("%Y-%m-%d %H:%M") if p["created_at"] else ""
            print(f"#{p['id']:<4} {p['status']:<8} {created}  {p['affected_file']}  "
                  f"[{p['entity']}] {p['issue_type']} "
                  f"{p['complexity_before'] or ''}→{p['complexity_after'] or ''}  "
                  f"tests {p['tests_passed']}/{p['tests_run']}  by {p['triggered_by']}"
                  + (f"  decided by {p['decided_by']}" if p["decided_by"] else ""))
        return

    try:
        if args.fixes_command == "approve":
            p = fixes.approve(args.id, actor=who)
            print(f"Approved #{p['id']}: wrote {p['affected_file']} (by {who}).")
        else:
            p = fixes.reject(args.id, actor=who, reason=args.reason)
            print(f"Rejected #{p['id']} (by {who})" + (f": {args.reason}" if args.reason else "."))
    except (fixes.ProposalNotFound, fixes.ProposalConflict) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_bench(args):
    """Run the planted-issue bench and print the report."""
    import bench
    sys.exit(bench.main(fake=args.fake, keep=args.keep, runs=args.runs))


def cmd_conflicts(args):
    """Functions both branches change since they forked from base (read-only)."""
    import conflicts
    try:
        report = conflicts.find_conflicts(args.path, args.a, args.b, base=args.base)
    except conflicts.GitError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)
    print(conflicts.format_report(report))
    sys.exit(1 if report["conflicts"] else 0)


def cmd_status(args):
    """Show current state of the Structure DB."""
    from db import get_driver
    driver = get_driver()

    with driver.session() as session:
        result = session.run("""
            MATCH (n)
            WHERE n.complexity_score IS NOT NULL
            RETURN labels(n)[0] AS type,
                   count(n) AS count,
                   sum(CASE WHEN n.is_buggy = true THEN 1 ELSE 0 END) AS buggy,
                   sum(CASE WHEN n.complexity_score > 4 THEN 1 ELSE 0 END) AS high_complexity
        """)
        rows = list(result)

    print("\nStructure DB Status")
    print("─" * 40)
    total_buggy = 0
    total_complex = 0
    for row in rows:
        print(f"  {row['type']:<12} {row['count']:>4} nodes  "
              f"buggy: {row['buggy']}  high complexity: {row['high_complexity']}")
        total_buggy += row['buggy']
        total_complex += row['high_complexity']
    print("─" * 40)
    print(f"  Total flagged: {total_buggy} buggy, {total_complex} high complexity")


def main():
    parser = argparse.ArgumentParser(
        prog="proactive-agent",
        description="Proactive coding agent — autonomous code optimization"
    )
    subparsers = parser.add_subparsers(dest="command")

    # watch command
    watch_parser = subparsers.add_parser("watch", help="Watch a directory")
    watch_parser.add_argument("path", help="Directory to watch")

    # scan command
    scan_parser = subparsers.add_parser("scan", help="One-time scan")
    scan_parser.add_argument("path", help="Directory to scan")
    scan_parser.add_argument("--full", action="store_true",
                             help="Clear and rebuild the graph instead of syncing changes")
    scan_parser.add_argument("--graph-only", action="store_true",
                             help="Only sync the graph: no LLM calls, no tests, no fixes")

    # log command
    log_parser = subparsers.add_parser("log", help="Show audit log")
    log_parser.add_argument("--limit", type=int, default=20,
                            help="Number of entries to show")
    log_parser.add_argument("--entity", type=str, default=None,
                            help="Filter by function/entity name")

    # status command
    subparsers.add_parser("status", help="Show Structure DB status")

    # fixes command: the review queue
    fixes_parser = subparsers.add_parser("fixes", help="Review proposed fixes")
    fixes_sub = fixes_parser.add_subparsers(dest="fixes_command", required=True)
    list_parser = fixes_sub.add_parser("list", help="List proposals")
    list_parser.add_argument("--status", choices=["pending", "approved", "rejected", "stale"],
                             default=None)
    list_parser.add_argument("--limit", type=int, default=50)
    for name in ("approve", "reject"):
        p = fixes_sub.add_parser(name, help=f"{name.capitalize()} a proposal")
        p.add_argument("id", type=int)
        p.add_argument("--actor", default=None,
                       help="Recorded as decided_by (default: git user.email)")
        if name == "reject":
            p.add_argument("--reason", default=None)

    # bench command: reproducible numbers on bench/
    bench_parser = subparsers.add_parser("bench", help="Run the planted-issue bench")
    bench_parser.add_argument("--fake", action="store_true",
                              help="Use the offline fake provider (CI smoke test)")
    bench_parser.add_argument("--keep", action="store_true",
                              help="Keep the temp copy with the applied fixes")
    bench_parser.add_argument("--runs", type=int, default=1,
                              help="Run the bench N times; real runs write "
                                   "bench/results/run_*.json and, for N > 1, summary.json")

    # conflicts command: what two branches both change
    conflicts_parser = subparsers.add_parser(
        "conflicts", help="Functions two branches both change (exit 1 if any)")
    conflicts_parser.add_argument("a", help="first branch")
    conflicts_parser.add_argument("b", help="second branch")
    conflicts_parser.add_argument("--base", default="main", help="base branch (default main)")
    conflicts_parser.add_argument("--path", default=".", help="repository (default .)")

    args = parser.parse_args()

    if args.command == "watch":
        cmd_watch(args)
    elif args.command == "scan":
        cmd_scan(args)
    elif args.command == "log":
        cmd_log(args)
    elif args.command == "status":
        cmd_status(args)
    elif args.command == "fixes":
        cmd_fixes(args)
    elif args.command == "bench":
        cmd_bench(args)
    elif args.command == "conflicts":
        cmd_conflicts(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()