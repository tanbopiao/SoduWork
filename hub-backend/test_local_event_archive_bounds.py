"""Real event archives stay bounded during history paging and restart recovery."""
import json
from pathlib import Path
import tempfile
import tracemalloc
import unittest
from unittest.mock import patch

from app.services import ai_local, local_base


class LocalEventArchiveBoundsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="soduwork-event-archive-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.ref = "bounded-history-fixture"
        for module in (local_base, ai_local):
            store = patch.object(module, "_STORE", str(self.root))
            store.start()
            self.addCleanup(store.stop)
        runs = patch.dict(local_base._RUNS, clear=True)
        runs.start()
        self.addCleanup(runs.stop)
        self.directory = self.root / self.ref
        self.directory.mkdir()
        self.events = self.directory / "events.jsonl"

    def _metadata(self, **extra):
        values = {"cli": "pi", "state": "done", "seq": 1, "segment": 1,
                  "round": 1, "taskId": "archived-task", "ws": str(self.root),
                  "eventDestination": "hub", **extra}
        (self.directory / "meta.json").write_text(json.dumps(values), encoding="utf-8")
        return values

    def test_session_history_stops_decoding_when_the_requested_page_is_full(self):
        rows = [{"seq": number, "kind": "say", "text": f"message {number}"}
                for number in range(1, 501)]
        self.events.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        local_base._RUNS[self.ref] = {**self._metadata(seq=500), "lines": rows[-4:]}
        for since, limit in ((0, 5), (5, 7), (490, 20)):
            with self.subTest(since=since, limit=limit), \
                    patch.object(local_base.json, "loads", wraps=json.loads) as decode:
                page = ai_local.session_sync({}, self.ref, since, limit)
                self.assertEqual(page["items"], rows[since:since + limit])
                self.assertEqual(page["last"], min(since + limit, 500))
                self.assertEqual(page["seq"], 500)
                self.assertLessEqual(decode.call_count, min(since + limit, 500))

    def test_reclaim_retains_only_the_existing_memory_tail_and_checkpoint(self):
        total = 12_000
        with self.events.open("w", encoding="utf-8") as handle:
            for number in range(1, total + 1):
                row = {"seq": number, "kind": "say", "text": "x" * 1024,
                       "_stream": "out", "_streamEnd": number * 17}
                if number == total:
                    row["_terminal"] = {"pending": "retained partial"}
                handle.write(json.dumps(row) + "\n")
                if number % 1000 == 0:
                    handle.write("\nnot valid json\n")
        self._metadata(stream={"offsets": {"out": 17}})
        tracemalloc.start()
        try:
            self.assertEqual(local_base.reclaim(), {"live": 0, "ended": 0})
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        run = local_base._RUNS[self.ref]
        self.assertLess(peak, self.events.stat().st_size)
        self.assertEqual(len(run["lines"]), local_base._MEM_LINES)
        self.assertEqual([row["seq"] for row in run["lines"]],
                         list(range(total - local_base._MEM_LINES + 1, total + 1)))
        self.assertEqual(run["seq"], total)
        self.assertEqual(run["stream"]["offsets"], {"out": total * 17})
        self.assertEqual(run["terminal"], {"pending": "retained partial"})
        page = ai_local.session_sync({}, self.ref, total - 2, 10)
        self.assertEqual([row["seq"] for row in page["items"]], [total - 1, total])
        self.assertEqual(page["last"], total)
        self.assertEqual(page["status"], "done")

    def test_blank_and_bad_json_lines_do_not_consume_page_capacity(self):
        rows = [{"seq": number, "kind": "say", "text": str(number)} for number in range(1, 5)]
        self.events.write_text("\ninvalid json\n" + "\n\n".join(json.dumps(row) for row in rows)
                               + "\n{unfinished", encoding="utf-8")
        self.assertEqual(local_base._read_events(self.ref, 1, 2), rows[1:3])
        self.assertEqual(local_base._read_events(self.ref, 3, 20), rows[3:])
        self.assertEqual(local_base._read_events(self.ref, 4, 20), [])
        self._metadata()
        local_base.reclaim()
        self.assertEqual(local_base._RUNS[self.ref]["lines"], rows)

    def test_semantically_invalid_tail_keeps_the_same_recovered_prefix(self):
        rows = [{"seq": number, "kind": "say", "text": str(number)} for number in range(1, 5)]
        for malformed in ('{"seq":"invalid"}', '[]'):
            with self.subTest(malformed=malformed):
                local_base._RUNS.clear()
                self.events.write_text("".join(json.dumps(row) + "\n" for row in rows[:3])
                                       + malformed + "\n" + json.dumps(rows[3]) + "\n", encoding="utf-8")
                self.assertEqual(local_base._read_events(self.ref, 0, 2), rows[:2])
                self.assertEqual(local_base._read_events(self.ref, 0, 20), rows[:3])
                self._metadata()
                local_base.reclaim()
                self.assertEqual(local_base._RUNS[self.ref]["lines"], rows[:3])
                self.assertEqual(local_base._RUNS[self.ref]["seq"], 3)

    def test_existing_zero_negative_and_missing_archive_results(self):
        rows = [{"seq": number} for number in range(1, 5)]
        self.events.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        for limit in (0, -1, -3, 10):
            with self.subTest(limit=limit):
                self.assertEqual(local_base._read_events(self.ref, 0, limit), rows[:limit])
        self.events.unlink()
        self.assertEqual(local_base._read_events(self.ref), [])


if __name__ == "__main__":
    unittest.main()
