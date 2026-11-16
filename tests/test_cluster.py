import unittest
from unittest.mock import MagicMock, patch
from kazoo.client import KazooState
from kazoo.exceptions import ConnectionLoss, NodeExistsError, NoNodeError, SessionExpiredError
from moneta.cluster import MonetaCluster


class TestMonetaClusterBase(unittest.TestCase):
    def setUp(self):
        with patch('moneta.cluster.KazooClient') as mock_zk_cls:
            self.mock_zk = MagicMock()
            mock_zk_cls.return_value = self.mock_zk
            self.cluster = MonetaCluster('node1', '127.0.0.1:32000', 'localhost:2181', pools=['default', 'web'])

    def test_cluster_initial_state(self):
        self.assertEqual(self.cluster.nodename, 'node1')
        self.assertEqual(self.cluster.addr, '127.0.0.1:32000')
        self.assertFalse(self.cluster.cluster_joined)
        self.assertFalse(self.cluster.pools_joined)
        self.assertFalse(self.cluster.contending_for_lead)
        self.assertFalse(self.cluster.is_leader)

    def test_quit_leader_election_resets_contending_flag(self):
        self.cluster.contending_for_lead = True
        self.cluster.electionticket = '/moneta/election/0001'
        self.cluster.quit_leader_election()
        self.assertFalse(self.cluster.contending_for_lead)
        self.assertIsNone(self.cluster.electionticket)
        self.mock_zk.delete.assert_called_once_with('/moneta/election/0001')

    def test_stop_does_not_call_exit_on_zookeeper_error(self):
        self.cluster.cluster_joined = True
        self.mock_zk.delete.side_effect = ConnectionLoss("Connection lost")
        with patch('moneta.cluster.exit') as mock_exit:
            self.cluster.stop()
            mock_exit.assert_not_called()

