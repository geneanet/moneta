# Zookeeper ConnectionLoss Resilience Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate fatal crashes (`exit(1)`) caused by transient ZooKeeper `ConnectionLoss` in `moneta/cluster.py`, add retry handling, guard against concurrent starts, prevent watcher duplication, and correct cluster lifecycle bugs.

**Architecture:** Refactor `MonetaCluster` to handle ZooKeeper disconnections as transient events rather than fatal errors. Operations on ZooKeeper will use Kazoo's built-in retry mechanism (`zk.retry`), `start()` will be guarded against concurrent executions, watchers will be instantiated once rather than duplicated on every reconnection, and leadership will be safely demoted when connectivity is suspended or transferred.

**Tech Stack:** Python 3, Gevent, Kazoo (`KazooClient`, `KazooState`, `kazoo.exceptions`), Pytest, unittest.mock.

**Spec:** Analysis of the 2016 production traceback (`moneta.cluster ERROR: Exception encountered while starting cluster -> ConnectionLoss -> exit(1)`), Kazoo state lifecycle specifications, and `moneta/cluster.py`.

## Global Constraints

- Never call `exit(1)` or `sys.exit` in `cluster.py` for network/ZooKeeper disconnections.
- Preserve all existing public interfaces and properties of `MonetaCluster` (`cluster_joined`, `pools_joined`, `contending_for_lead`, `is_leader`, `leader`, `nodes`, `pools`, `nodename`, `addr`).
- Do not introduce external dependencies beyond those already declared in `setup.py` (`gevent`, `kazoo`, `python-dateutil`, `PyYAML`, `Jinja2`).
- Ensure all tests run with `pytest` in `.venv/bin/pytest`.

## Review Focus

- Connection dropped during `start()`: must log warning and return without calling `exit(1)` or leaving `self._starting` locked.
- Reconnection after session loss: must recreate ephemeral znodes without creating duplicate `ChildrenWatch` callbacks.
- Temporary disconnection (`SUSPENDED`): must pause scheduler and clear `is_leader` so another node can safely assume leadership.
- Concurrent calls to `start()`: must be ignored if a start is already in progress.
- `quit_leader_election()`: must reset `self.contending_for_lead = False` (fixing existing line 190 bug).

---

### Task 1: Scaffolding and Test Infrastructure

**Files:**
- Modify: `.gitignore`
- Create: `tests/__init__.py`
- Create: `tests/test_cluster.py`

**Interfaces:**
- Produces: Test harness and mock helpers in `tests/test_cluster.py` for testing `MonetaCluster` with mock `KazooClient`.

- [ ] **Step 1: Update `.gitignore` to ignore `.venv/` and `moneta.egg-info/`**

Add `.venv/` and `*.egg-info/` to `.gitignore`.

- [ ] **Step 2: Create `tests/__init__.py`**

Empty file to make `tests` a package.

- [ ] **Step 3: Create base test file `tests/test_cluster.py` with mock fixtures**

Create helper `make_cluster()` using `unittest.mock.MagicMock` for `KazooClient` and `SequentialGeventHandler`.

```python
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
```

- [ ] **Step 4: Run test suite to verify test infrastructure works**

Run: `.venv/bin/pytest tests/test_cluster.py -v`
Expected: PASS (0 tests or base class passed).

- [ ] **Step 5: Commit**

```bash
git add .gitignore tests/
git commit -m "test: add test scaffolding for moneta cluster"
```

---

### Task 2: Fix `quit_leader_election` Bug and Safe Shutdown

**Files:**
- Modify: `moneta/cluster.py:180-192,75-92`
- Test: `tests/test_cluster.py`

**Interfaces:**
- Consumes: `MonetaCluster.quit_leader_election()`, `MonetaCluster.stop()`
- Produces: Correct `self.contending_for_lead = False` state after quitting leader election; non-fatal `stop()` without `exit(1)`.

- [ ] **Step 1: Write failing tests for `quit_leader_election` and `stop`**

In `tests/test_cluster.py`:
```python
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_cluster.py -k "test_quit_leader_election_resets_contending_flag or test_stop_does_not_call_exit_on_zookeeper_error" -v`
Expected: FAIL (`AssertionError: True is not false` on line 190 bug, and `mock_exit` called on `stop()`).

- [ ] **Step 3: Implement fixes in `moneta/cluster.py`**

1. In `quit_leader_election()`:
   - Change `self.contending_for_lead = True` to `self.contending_for_lead = False`.
   - Wrap `self.zk.delete(self.electionticket)` with `try ... except (NoNodeError, ConnectionLoss): pass` and guard with `if self.electionticket:`.
2. In `quit_pools()` and `quit_cluster()`:
   - Wrap `zk.delete` with `try ... except (NoNodeError, ConnectionLoss): pass`.
3. In `stop()`:
   - Remove `exit(1)` from `except Exception:` block so stopping the daemon cannot crash termination handlers.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/pytest tests/test_cluster.py -k "test_quit_leader_election_resets_contending_flag or test_stop_does_not_call_exit_on_zookeeper_error" -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add moneta/cluster.py tests/test_cluster.py
git commit -m "fix(cluster): reset contending_for_lead on quit and make stop resilient"
```

---

### Task 3: Prevent Watcher Duplication and Guard `_handle_config_update`

**Files:**
- Modify: `moneta/cluster.py:35-45,105-120,170-180,250-265`
- Test: `tests/test_cluster.py`

**Interfaces:**
- Consumes: `MonetaCluster.join_cluster()`, `MonetaCluster.join_leader_election()`, `MonetaCluster._handle_config_update(data, stat)`
- Produces: Single instance of `ChildrenWatch` for `/moneta/nodes`, `/moneta/pools`, and `/moneta/election`; safe handling of `data=None` in config watch.

- [ ] **Step 1: Write failing tests for watcher idempotence and config update**

In `tests/test_cluster.py`:
```python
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_cluster.py -k "test_watchers_are_not_duplicated_on_multiple_joins or test_handle_config_update_handles_none_data" -v`
Expected: FAIL (`call_count` is 6 instead of 3, and `AttributeError` on `None.decode`).

- [ ] **Step 3: Implement watcher tracking and `None` check in `moneta/cluster.py`**

1. In `__init__`:
   Add `self.nodes_watcher = None`, `self.pools_watcher = None`, `self.election_watcher = None`.
2. In `join_cluster()`:
   - Only initialize `self.nodes_watcher = self.zk.ChildrenWatch("/moneta/nodes", self._handle_nodes_update)` if `self.nodes_watcher is None`.
   - Remove `self.pools_watchers = {}` wipe.
   - Only initialize `self.pools_watcher = self.zk.ChildrenWatch("/moneta/pools", self._handle_pools_update)` if `self.pools_watcher is None`.
3. In `join_leader_election()`:
   - Only initialize `self.election_watcher = self.zk.ChildrenWatch("/moneta/election", self._handle_election_update)` if `self.election_watcher is None`.
4. In `_handle_config_update(self, data, stat)`:
   - If `data is None: return`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/pytest tests/test_cluster.py -k "test_watchers_are_not_duplicated_on_multiple_joins or test_handle_config_update_handles_none_data" -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add moneta/cluster.py tests/test_cluster.py
git commit -m "fix(cluster): prevent duplicate kazoo watchers and handle empty config data"
```

---

### Task 4: Fix Leader Demotion and Suspended State Handling

**Files:**
- Modify: `moneta/cluster.py:215-245`
- Test: `tests/test_cluster.py`

**Interfaces:**
- Consumes: `MonetaCluster._handle_connection_change(state)`, `MonetaCluster._handle_election_update(children)`
- Produces: Safe demotion of leadership on `SUSPENDED` and when `/moneta/election` changes leader.

- [ ] **Step 1: Write failing tests for suspended state and leader demotion**

In `tests/test_cluster.py`:
```python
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_cluster.py -k "test_suspended_state_resets_is_leader_and_stops_scheduler or test_election_update_demotes_previous_leader" -v`
Expected: FAIL (`self.cluster.is_leader` is still `True`).

- [ ] **Step 3: Implement fixes in `moneta/cluster.py`**

1. In `_handle_connection_change`:
   - Under `elif state == KazooState.SUSPENDED:`, add `self.is_leader = False`.
2. In `_handle_election_update`:
   - Guard node retrieval against `NoNodeError` (if node ticket disappears concurrently).
   - Add leader demotion branch:
     ```python
     elif self.is_leader and self.leader != self.nodename:
         logger.info("I am no longer the leader.")
         self.is_leader = False
         if self.scheduler.running:
             self.scheduler.stop()
     ```

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/pytest tests/test_cluster.py -k "test_suspended_state_resets_is_leader_and_stops_scheduler or test_election_update_demotes_previous_leader" -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add moneta/cluster.py tests/test_cluster.py
git commit -m "fix(cluster): ensure leader demotion on suspended state and election change"
```

---

### Task 5: Eliminate `exit(1)` on Connection Loss & Add Retry and Concurrency Guard

**Files:**
- Modify: `moneta/cluster.py:40-50,64-80,95-175`
- Test: `tests/test_cluster.py`

**Interfaces:**
- Consumes: `MonetaCluster.start()`, `MonetaCluster.join_cluster()`, `MonetaCluster.join_pools()`, `MonetaCluster.join_leader_election()`
- Produces: Resilient `start()` that uses `zk.retry`, prevents concurrent runs, catches `ConnectionLoss` without calling `exit(1)`, and handles existing registrations gracefully.

- [ ] **Step 1: Write failing tests for ConnectionLoss and concurrent start**

In `tests/test_cluster.py`:
```python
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv/bin/pytest tests/test_cluster.py -k "test_start_does_not_exit_on_connection_loss or test_concurrent_start_is_prevented or test_join_cluster_reuses_existing_node_if_address_matches" -v`
Expected: FAIL (`mock_exit` called with 1, `_starting` attribute missing).

- [ ] **Step 3: Implement resilient `start()` and retry handling in `moneta/cluster.py`**

1. In `__init__`:
   Add `self._starting = False`.
2. In `start()`:
   - Check `if self._starting: return`.
   - Set `self._starting = True`.
   - In `try ... finally: self._starting = False`.
   - Catch `(kazoo.exceptions.ConnectionLoss, kazoo.exceptions.SessionExpiredError)`: log warning, do NOT call `exit(1)`.
   - In `except Exception:`: log exception, do NOT call `exit(1)`.
3. In `join_cluster()`:
   - Use `self.zk.retry(self.zk.create, ...)` for `/moneta/nodes/%s`, `/moneta/pools`, and `/moneta/config`.
   - In `except NodeExistsError:` for node registration, query `/moneta/nodes/%s`. If address matches `self.addr`, mark `self.cluster_joined = True` and continue. If address is different, log error and raise.
4. In `join_pools()`:
   - Use `self.zk.retry(self.zk.create, ...)`.
   - If `NodeExistsError` is caught, verify if `/moneta/pools/<pool>/<nodename>` matches `self.addr`.
5. In `join_leader_election()`:
   - Use `self.zk.retry(self.zk.create, ...)`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv/bin/pytest tests/test_cluster.py -k "test_start_does_not_exit_on_connection_loss or test_concurrent_start_is_prevented or test_join_cluster_reuses_existing_node_if_address_matches" -v`
Expected: PASS.

- [ ] **Step 5: Run full test suite**

Run: `.venv/bin/pytest tests/ -v`
Expected: ALL PASS.

- [ ] **Step 6: Commit**

```bash
git add moneta/cluster.py tests/test_cluster.py
git commit -m "fix(cluster): handle ConnectionLoss gracefully in start without exiting"
```

---

### Task 6: Full Verification and Regression Testing

**Files:**
- Test: `tests/test_cluster.py`

**Interfaces:**
- Consumes: All `MonetaCluster` operations
- Produces: Complete passing test suite covering the 2016 scenario (SUSPENDED -> LOST -> CONNECTED -> SUSPENDED while joining).

- [ ] **Step 1: Add end-to-end simulation of the 2016 flapping scenario**

Write test `test_2016_flapping_connection_scenario` in `tests/test_cluster.py`:
- Simulate `_handle_connection_change(KazooState.SUSPENDED)`
- Simulate `_handle_connection_change(KazooState.LOST)`
- Simulate `_handle_connection_change(KazooState.CONNECTED)`
- Simulate `ConnectionLoss` during `start()`
- Verify process did not exit, flags are consistent
- Simulate subsequent `_handle_connection_change(KazooState.CONNECTED)` where `zk.retry` succeeds
- Verify cluster is successfully joined and leader election is completed without duplication.

- [ ] **Step 2: Run full test suite**

Run: `.venv/bin/pytest tests/ -v`
Expected: All tests PASS.

- [ ] **Step 3: Commit**

```bash
git add tests/test_cluster.py
git commit -m "test(cluster): add regression test for 2016 zookeeper connection loss flapping"
```
