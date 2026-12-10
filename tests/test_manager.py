from datetime import datetime, timedelta
import unittest
from unittest.mock import MagicMock, patch

import dateutil.tz

from moneta import json
from moneta.http.http import HTTPRequest
from moneta.manager import MonetaManager


class TestMonetaManager(unittest.TestCase):
    def setUp(self):
        self.manager = MonetaManager.__new__(MonetaManager)
        self.manager.cluster = MagicMock()
        self.manager.cluster.leader = "moneta1"
        self.manager.running_processes = {}
        self.manager.watcher_timeout = 5

    def request(self, processid, finished=True):
        return HTTPRequest(
            uri="/processes/%s" % processid,
            method="UPDATE",
            body=json.dumps({
                "task": "task1",
                "node": "moneta1",
                "finished": finished,
            }),
        )

    def test_expiration_removes_multiple_stale_processes(self):
        expired = datetime.utcnow().replace(tzinfo=dateutil.tz.tzutc()) - timedelta(seconds=10)
        self.manager.running_processes = {
            "first": {"last_update": expired},
            "second": {"last_update": expired},
        }

        with patch("moneta.manager.sleep", side_effect=StopIteration):
            with self.assertRaises(StopIteration):
                self.manager.expiration_timer()

        self.assertEqual({}, self.manager.running_processes)

    def test_finished_process_retries_when_leader_is_unreachable(self):
        self.manager.cluster.query_node.side_effect = OSError("leader unreachable")

        reply = self.manager.handle_update(self.request("process1"))

        self.assertEqual(503, reply.code)
        self.assertIn("process1", self.manager.running_processes)

    def test_finished_process_retries_when_leader_rejects_report(self):
        self.manager.cluster.query_node.return_value = {"code": 503}

        reply = self.manager.handle_update(self.request("process1"))

        self.assertEqual(503, reply.code)
        self.assertIn("process1", self.manager.running_processes)

    def test_finished_process_is_removed_after_report(self):
        self.manager.cluster.query_node.return_value = {"code": 200}

        reply = self.manager.handle_update(self.request("process1"))

        self.assertEqual(204, reply.code)
        self.assertNotIn("process1", self.manager.running_processes)
