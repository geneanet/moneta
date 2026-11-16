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
