import unittest
from unittest.mock import MagicMock, patch
from kazoo.client import KazooState
from kazoo.exceptions import ConnectionLoss, NodeExistsError, NoNodeError, SessionExpiredError
from moneta.cluster import MonetaCluster


class TestMonetaClusterBase(unittest.TestCase):
    def setUp(self):
        with patch('moneta.cluster.KazooClient') as mock_zk_cls:
            self.mock_zk = MagicMock()
            self.mock_zk.connected = True
            self.mock_zk.client_id = (1234, b'password')
            self.mock_zk.retry.side_effect = lambda func, *args, **kwargs: func(*args, **kwargs)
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
        # Configure zk.create to raise ConnectionLoss and simulate dropped connection
        def mock_create_loss(*args, **kwargs):
            self.mock_zk.connected = False
            raise ConnectionLoss("Connection dropped")
        self.mock_zk.create.side_effect = mock_create_loss

        with patch('moneta.cluster.exit') as mock_exit:
            self.cluster.start()
            mock_exit.assert_not_called()

    def test_concurrent_start_is_prevented(self):
        self.cluster._start_lock.acquire()
        with patch.object(self.cluster, 'join_cluster') as mock_join:
            self.cluster.start()
            mock_join.assert_not_called()
        self.cluster._start_lock.release()

    def test_join_cluster_reuses_existing_node_if_address_matches(self):
        # Simulate zk.create raising NodeExistsError because it was created in previous attempt
        self.mock_zk.create.side_effect = NodeExistsError("Node exists")
        # zk.get returns our own address
        stat = MagicMock(ephemeralOwner=1234)
        self.mock_zk.get.return_value = (b'{"address": "127.0.0.1:32000", "pools": ["default"]}', stat)

        self.cluster.join_cluster()
        self.assertTrue(self.cluster.cluster_joined)

    def test_join_cluster_replaces_matching_registration_owned_by_old_session(self):
        create_calls = []

        def create(path, *args, **kwargs):
            create_calls.append(path)
            if path == '/moneta/nodes/node1' and len([call for call in create_calls if call == path]) == 1:
                raise NodeExistsError("Stale node exists")
            return path

        stat = MagicMock(ephemeralOwner=5678, version=3)
        self.mock_zk.create.side_effect = create
        self.mock_zk.get.return_value = (b'{"address": "127.0.0.1:32000", "pools": ["default"]}', stat)

        self.cluster.join_cluster()

        self.assertTrue(self.cluster.cluster_joined)
        self.assertEqual(create_calls.count('/moneta/nodes/node1'), 2)
        self.mock_zk.delete.assert_called_once_with('/moneta/nodes/node1', version=3)

    def test_join_cluster_fails_if_existing_node_has_different_address(self):
        self.mock_zk.create.side_effect = NodeExistsError("Node exists")
        self.mock_zk.get.return_value = (b'{"address": "192.168.1.100:32000", "pools": ["default"]}', MagicMock())

        with self.assertRaises(Exception) as ctx:
            self.cluster.join_cluster()
        self.assertIn("already exists with address", str(ctx.exception))
        self.assertFalse(self.cluster.cluster_joined)

    def test_join_cluster_recreates_node_if_ghost_node_disappears(self):
        create_calls = []
        def mock_create(path, *args, **kwargs):
            create_calls.append(path)
            if len(create_calls) == 1:
                raise NodeExistsError("Ghost exists")
            return path

        self.mock_zk.create.side_effect = mock_create
        self.mock_zk.get.side_effect = NoNodeError("Ghost disappeared")

        self.cluster.join_cluster()
        self.assertTrue(self.cluster.cluster_joined)

    def test_join_pools_creates_node_if_ghost_node_disappears(self):
        create_calls = []
        def mock_create(path, *args, **kwargs):
            create_calls.append(path)
            if len(create_calls) == 1:
                raise NodeExistsError("Ghost pool node")
            return path

        self.mock_zk.create.side_effect = mock_create
        self.mock_zk.get.side_effect = NoNodeError("Ghost pool disappeared")

        self.cluster.join_pools()
        self.assertTrue(self.cluster.pools_joined)
        self.assertEqual(len(create_calls), 3)

    def test_join_pools_replaces_matching_registration_owned_by_old_session(self):
        create_calls = []

        def create(path, *args, **kwargs):
            create_calls.append(path)
            if path == '/moneta/pools/default/node1' and create_calls.count(path) == 1:
                raise NodeExistsError("Stale pool node exists")
            return path

        stat = MagicMock(ephemeralOwner=5678, version=4)
        self.mock_zk.create.side_effect = create
        self.mock_zk.get.return_value = (b'127.0.0.1:32000', stat)

        self.cluster.join_pools()

        self.assertTrue(self.cluster.pools_joined)
        self.assertEqual(create_calls.count('/moneta/pools/default/node1'), 2)
        self.mock_zk.delete.assert_called_once_with('/moneta/pools/default/node1', version=4)

    def test_start_retries_while_connected_until_joined(self):
        attempts = [0]
        def mock_join_cluster():
            attempts[0] += 1
            if attempts[0] == 1:
                raise ConnectionLoss("Transient drop")
            self.cluster.cluster_joined = True

        with patch.object(self.cluster, 'join_cluster', side_effect=mock_join_cluster):
            with patch.object(self.cluster, 'join_pools') as mock_pools:
                with patch.object(self.cluster, 'join_leader_election') as mock_election:
                    def set_flags():
                        self.cluster.pools_joined = True
                        self.cluster.contending_for_lead = True
                    mock_election.side_effect = set_flags
                    with patch('gevent.sleep') as mock_sleep:
                        self.cluster.start()
                        self.assertEqual(attempts[0], 2)
                        self.assertTrue(self.cluster.cluster_joined)
                        mock_sleep.assert_called_once_with(1)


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
        def mock_flapping_loss(*args, **kwargs):
            self.mock_zk.connected = False
            raise ConnectionLoss("Zookeeper connection lost during start")
        self.mock_zk.create.side_effect = mock_flapping_loss
        with patch('moneta.cluster.exit') as mock_exit:
            self.cluster.start()
            mock_exit.assert_not_called()
            self.assertFalse(self.cluster.cluster_joined)

        # 6. Connection CONNECTED again and ZK operations succeed
        self.mock_zk.connected = True
        self.mock_zk.create.side_effect = None
        self.mock_zk.create.return_value = '/moneta/election/0001'
        self.cluster.start()

        # 7. Verify full recovery
        self.assertTrue(self.cluster.cluster_joined)
        self.assertTrue(self.cluster.pools_joined)
        self.assertTrue(self.cluster.contending_for_lead)
        self.assertEqual(self.mock_zk.ChildrenWatch.call_count, 3)

    def test_suspended_then_connected_restarts_leader_scheduler(self):
        self.cluster.cluster_joined = True
        self.cluster.pools_joined = True
        self.cluster.contending_for_lead = True
        self.cluster.is_leader = True
        self.cluster.leader = 'node1'
        self.cluster.scheduler = MagicMock()
        self.cluster.scheduler.running = True

        self.cluster._handle_connection_change(KazooState.SUSPENDED)
        self.assertFalse(self.cluster.is_leader)
        self.cluster.scheduler.stop.assert_called_once()

        # Reconnect without session loss: election children are unchanged so ChildrenWatch won't fire
        self.mock_zk.get_children.return_value = ['0000000001']
        self.mock_zk.get.return_value = (b'node1', MagicMock())
        self.cluster.start()

        self.assertTrue(self.cluster.is_leader)
        self.cluster.scheduler.run.assert_called()

    def test_suspended_then_connected_keeps_follower_demoted(self):
        self.cluster.cluster_joined = True
        self.cluster.pools_joined = True
        self.cluster.contending_for_lead = True
        self.cluster.is_leader = False
        self.cluster.leader = 'node2'
        self.cluster.scheduler = MagicMock()
        self.cluster.scheduler.running = False

        self.cluster._handle_connection_change(KazooState.SUSPENDED)

        self.mock_zk.get_children.return_value = ['0000000001', '0000000002']
        self.mock_zk.get.side_effect = [
            (b'node2', MagicMock()),
            (b'node1', MagicMock()),
        ]
        self.cluster.start()

        self.assertFalse(self.cluster.is_leader)
        self.assertEqual(self.cluster.leader, 'node2')
        self.cluster.scheduler.run.assert_not_called()

    def test_join_pools_raises_if_session_changes_mid_join(self):
        def create(path, *args, **kwargs):
            if path == '/moneta/pools/default/node1':
                # Simulate session expiration and reconnect between first and second pool
                self.mock_zk.client_id = (5678, b'new_password')
            return path

        self.mock_zk.create.side_effect = create

        with self.assertRaises(SessionExpiredError):
            self.cluster.join_pools()
        self.assertFalse(self.cluster.pools_joined)

    def test_join_leader_election_raises_if_session_changes_during_watch_setup(self):
        self.mock_zk.get_children.return_value = []
        self.mock_zk.create.return_value = '/moneta/election/0000000001'

        def watch_setup(*args, **kwargs):
            self.mock_zk.client_id = (5678, b'new_password')
            return MagicMock(_stopped=False)

        self.mock_zk.ChildrenWatch.side_effect = watch_setup

        with self.assertRaises(SessionExpiredError):
            self.cluster.join_leader_election()
        self.assertFalse(self.cluster.contending_for_lead)

    def test_join_leader_election_reuses_existing_ticket_from_same_session(self):
        self.mock_zk.get_children.return_value = ['0000000001', '0000000002']
        self.mock_zk.get.side_effect = [
            (b'node2', MagicMock(ephemeralOwner=9999)),
            (b'node1', MagicMock(ephemeralOwner=1234)),
        ]

        self.cluster.join_leader_election()

        self.assertTrue(self.cluster.contending_for_lead)
        self.assertEqual(self.cluster.electionticket, '/moneta/election/0000000002')
        self.mock_zk.create.assert_not_called()

    def test_join_cluster_stays_unjoined_if_pools_or_watchers_fail(self):
        attempts = {'pools': 0}

        def create(path, *args, **kwargs):
            if path == '/moneta/pools':
                attempts['pools'] += 1
                if attempts['pools'] == 1:
                    raise ConnectionLoss("Transient failure on /moneta/pools")
            elif path == '/moneta/nodes/node1' and attempts['pools'] >= 1:
                raise NodeExistsError("Already created")
            return path

        self.mock_zk.create.side_effect = create
        self.mock_zk.get.return_value = (
            b'{"address": "127.0.0.1:32000", "pools": ["default", "web"]}',
            MagicMock(ephemeralOwner=1234),
        )

        with self.assertRaises(ConnectionLoss):
            self.cluster.join_cluster()
        self.assertFalse(self.cluster.cluster_joined)
        self.assertIsNone(self.cluster.pools_watcher)

        # Retry completes setup without skipping watchers
        self.cluster.join_cluster()
        self.assertTrue(self.cluster.cluster_joined)
        self.assertIsNotNone(self.cluster.pools_watcher)

    def test_lost_state_clears_electionticket_and_nodes_is_dict(self):
        self.assertIsInstance(self.cluster.nodes, dict)
        self.cluster.electionticket = '/moneta/election/0000000001'
        self.cluster._handle_connection_change(KazooState.LOST)
        self.assertIsNone(self.cluster.electionticket)

    def test_watcher_callbacks_reset_prior_children_on_connection_loss(self):
        self.cluster.election_watcher = MagicMock(_prior_children=['0001'])
        self.cluster.nodes_watcher = MagicMock(_prior_children=['node1'])
        self.mock_zk.get.side_effect = ConnectionLoss("Dropped during watch callback")

        with self.assertRaises(ConnectionLoss):
            self.cluster._handle_election_update(['0001'])
        self.assertIsNone(self.cluster.election_watcher._prior_children)

        with self.assertRaises(ConnectionLoss):
            self.cluster._handle_nodes_update(['node1'])
        self.assertIsNone(self.cluster.nodes_watcher._prior_children)

    def test_handle_pools_update_recreates_stopped_pool_watcher(self):
        stopped_watcher = MagicMock(_stopped=True)
        new_watcher = MagicMock(_stopped=False)
        self.cluster.pools_watchers = {'default': stopped_watcher}
        self.mock_zk.ChildrenWatch.return_value = new_watcher

        self.cluster._handle_pools_update(['default'])

        self.assertIs(self.cluster.pools_watchers['default'], new_watcher)
        self.mock_zk.ChildrenWatch.assert_called_once()





