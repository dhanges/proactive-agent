import os
import sys
import time
import threading
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler
from hashing import content_hash, file_hash
from ignore import is_source_file
from parser import parse_file
from graph_writer import update_file, remove_file
from db import close_driver

DEBOUNCE_DELAY = float(os.getenv("WATCH_DEBOUNCE_SECONDS", "1.5"))

_timers = {}
_timers_lock = threading.Lock()

# realpath -> sha256 of content the agent itself wrote. An event whose file
# hash matches is the agent's own write: the graph is updated (line numbers
# moved) but the pipeline is not re-triggered. A later user edit produces a
# different hash and triggers normally, however soon it happens.
_expected_writes = {}
_expected_lock = threading.Lock()

_stop = threading.Event()


def mark_committed(filepath: str, content: str = None):
    """Register a write the agent is about to make so it won't retrigger the pipeline."""
    path = os.path.realpath(filepath)
    digest = content_hash(content) if content is not None else file_hash(path)
    with _expected_lock:
        _expected_writes[path] = digest


def _is_own_write(path: str, current_hash: str) -> bool:
    with _expected_lock:
        if current_hash and _expected_writes.get(path) == current_hash:
            del _expected_writes[path]
            return True
    return False


def _feed(tag: str, msg: str):
    try:
        from api import add_feed_message
        add_feed_message(tag, msg)
    except ImportError:
        pass


class CodeChangeHandler(FileSystemEventHandler):

    def __init__(self, repo_root: str):
        self.repo_root = os.path.realpath(repo_root)
        # watch-triggered runs are attributed to the repo's git user.email
        import actor
        self.actor = actor.git_actor(self.repo_root)

    def on_modified(self, event):
        if not event.is_directory:
            self._debounce(event.src_path)

    def on_created(self, event):
        if not event.is_directory:
            self._debounce(event.src_path)

    def on_deleted(self, event):
        if not event.is_directory:
            self._debounce(event.src_path)

    def on_moved(self, event):
        # editors that save via rename-over show up as moves
        if not event.is_directory:
            self._debounce(event.src_path)
            self._debounce(event.dest_path)

    def _debounce(self, filepath):
        path = os.path.realpath(filepath)
        if not is_source_file(path, self.repo_root):
            return
        with _timers_lock:
            if path in _timers:
                _timers[path].cancel()
            t = threading.Timer(DEBOUNCE_DELAY, self._process, args=[path])
            _timers[path] = t
            t.start()

    def _process(self, filepath):
        with _timers_lock:
            _timers.pop(filepath, None)

        if not os.path.exists(filepath):
            remove_file(filepath)
            return

        own_write = _is_own_write(filepath, file_hash(filepath))

        result = parse_file(filepath)
        if result["error"]:
            print(f"  Parse error: {result['error']}")
            return
        update = update_file(result)
        if update["skipped"]:
            return  # bytes identical to what the graph already has

        from complexity_analyzer import update_complexity_in_graph
        update_complexity_in_graph(filepath, only=update["changed"])

        if own_write:
            print(f"  [Watcher] {filepath} — agent's own write, graph updated, "
                  f"pipeline not re-triggered.")
            return

        if not update["changed"]:
            print(f"  [Watcher] {filepath} — no semantic change "
                  f"(comments/formatting only), skipping analysis.")
            _feed('info', f'formatting-only change in '
                          f'<strong>{os.path.basename(filepath)}</strong> — skipped')
            return

        print(f"\n[CHANGE DETECTED] {filepath}: {', '.join(update['changed'])}")
        _feed('info', f'change detected: <strong>{filepath}</strong>')

        from orchestrator import run_pipeline
        run_pipeline(filepath, changed_entities=update["changed"], triggered_by=self.actor)


def stop_watching():
    _stop.set()


def watch(directory):
    print(f"Watching: {directory}")
    print("Save any .py file to trigger the pipeline.")
    print("Press Ctrl+C to stop.\n")

    _stop.clear()
    event_handler = CodeChangeHandler(directory)
    observer = Observer()
    observer.schedule(event_handler, path=directory, recursive=True)
    observer.start()

    try:
        while not _stop.is_set():
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        print("\nStopping watcher...")
        observer.stop()
        observer.join()
        with _timers_lock:
            for t in _timers.values():
                t.cancel()
            _timers.clear()
        close_driver()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python watcher.py <directory>")
        sys.exit(1)
    watch(sys.argv[1])
