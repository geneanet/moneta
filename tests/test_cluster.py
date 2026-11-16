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

    def test_watchers_are_not_duplicated_on_multiple_joins(self):
        # First join
        self.cluster.join_cluster()
        self.cluster.join_leader_election()
        self.assertEqual(self.mock_zk.ChildrenWatch.call_count, 3)  # nodes, pools, election

        # Simulate reconnect: flags reset by LOST
        self.cluster.cluster_joined = False
        self.cluster.contending_for_lead = False

        # Second join
        self.cluster.join_cluster()
        self.cluster.join_leader_election()
        # ChildrenWatch should still only have been created once for each path
        self.assertEqual(self.mock_zk.ChildrenWatch.call_count, 3)

    def test_handle_config_update_handles_none_data(self):
        # Must not raise AttributeError: 'NoneType' object has no attribute 'decode'
        self.cluster._handle_config_update(None, None)

    def test_suspended_state_resets_is_leader_and_stops_scheduler(self):
        self.cluster.is_leader = True
        self.cluster.scheduler = MagicMock()
        self.cluster.scheduler.running = True

        self.cluster._handle_connection_change(KazooState.SUSPENDED)

        self.assertFalse(self.cluster.is_leader)
        self.cluster.scheduler.stop.assert_called_once()

    def test_election_update_demotes_previous_leader(self):
        self.cluster.is_leader = True
        self.cluster.scheduler = MagicMock()
        self.cluster.scheduler.running = True
        self.cluster.nodename = 'node1'

        # Another node is lowest ticket (leader)
        self.mock_zk.get.side_effect = lambda path: (b'node2', MagicMock())

        self.cluster._handle_election_update(['0001_node2', '0002_node1'])

        self.assertEqual(self.cluster.leader, 'node2')
        self.assertFalse(self.cluster.is_leader)
        self.cluster.scheduler.stop.assert_called_once()

    def test_start_does_not_exit_on_connection_loss(self):
        # Configure zk.retry to raise ConnectionLoss (simulate unrecoverable connection drop)
        self.mock_zk.retry.side_effect = ConnectionLoss("Connection dropped")

        with patch('moneta.cluster.exit') as mock_exit:
            self.cluster.start()
            mock_exit.assert_not_called()
            self.assertFalse(self.cluster._starting)

    def test_concurrent_start_is_prevented(self):
        self.cluster._starting = True
        with patch.object(self.cluster, 'join_cluster') as mock_join:
            self.cluster.start()
            mock_join.assert_not_called()

    def test_join_cluster_reuses_existing_node_if_address_matches(self):
        # Simulate zk.retry(zk.create, ...) raising NodeExistsError because it was created in previous attempt
        self.mock_zk.retry.side_effect = NodeExistsError("Node exists")
        # zk.get returns our own address
        self.mock_zk.get.return_value = (b'{"address": "127.0.0.1:32000", "pools": ["default"]}', MagicMock())

        self.cluster.join_cluster()
        self.assertTrue(self.cluster.cluster_joined)

    def test_join_cluster_fails_if_existing_node_has_different_address(self):
        self.mock_zk.retry.side_effect = NodeExistsError("Node exists")
        self.mock_zk.get.return_value = (b'{"address": "192.168.1.100:32000", "pools": ["default"]}', MagicMock())

        with self.assertRaises(Exception) as ctx:
            self.cluster.join_cluster()
        self.assertIn("already exists with address", str(ctx.exception))
        self.assertFalse(self.cluster.cluster_joined)

    def test_2016_flapping_connection_scenario(self):
        """Replicates the 2016 log scenario:
        1. Node is running, becomes leader.
        2. Connection is SUSPENDED -> scheduler paused, is_leader reset.
        3. Connection is LOST -> all joined flags reset.
        4. Connection is OK (CONNECTED) -> start() is spawned.
        5. While start() is executing join_cluster, connection is SUSPENDED and ConnectionLoss occurs.
           Verified: Moneta does NOT call exit(1), remains alive.
        6. Connection is OK (CONNECTED) again -> start() succeeds.
        7. Verified: cluster_joined=True, pools_joined=True, contending_for_lead=True, watchers not duplicated.
        """
        self.cluster.scheduler = MagicMock()
        self.cluster.is_leader = True
        self.cluster.scheduler.running = True

        # 2. Connection SUSPENDED
        self.cluster._handle_connection_change(KazooState.SUSPENDED)
        self.assertFalse(self.cluster.is_leader)
        self.cluster.scheduler.stop.assert_called_once()

        # 3. Connection LOST
        self.cluster._handle_connection_change(KazooState.LOST)
        self.assertFalse(self.cluster.cluster_joined)
        self.assertFalse(self.cluster.pools_joined)
        self.assertFalse(self.cluster.contending_for_lead)

        # 4 & 5. Connection CONNECTED, but drops with ConnectionLoss during join
        self.mock_zk.retry.side_effect = ConnectionLoss("Zookeeper connection lost during start")
        with patch('moneta.cluster.exit') as mock_exit:
            self.cluster.start()
            mock_exit.assert_not_called()
            self.assertFalse(self.cluster._starting)
            self.assertFalse(self.cluster.cluster_joined)

        # 6. Connection CONNECTED again and ZK operations succeed
        self.mock_zk.retry.side_effect = lambda func, *args, **kwargs: func(*args, **kwargs)
        self.mock_zk.create.return_value = '/moneta/election/0001'
        self.cluster.start()

        # 7. Verify full recovery
        self.assertTrue(self.cluster.cluster_joined)
        self.assertTrue(self.cluster.pools_joined)
        self.assertTrue(self.cluster.contending_for_lead)
        self.assertEqual(self.mock_zk.ChildrenWatch.call_count, 3)





