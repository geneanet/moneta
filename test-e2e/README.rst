Moneta end-to-end stability tests
================================

This directory contains an isolated Docker Compose environment with three
ZooKeeper servers and three Moneta nodes. The endpoints are bound to loopback:

* ZooKeeper: ``127.0.0.1:2181-2183``
* Moneta: ``127.0.0.1:3211-3213``

Run the complete suite::

  ./test-e2e/run.sh

By default, the suite removes the environment and its data on exit. Preserve a
healthy environment for manual inspection with::

  ./test-e2e/run.sh --keep

The suite verifies:

* normal three-node membership and leader election;
* a ZooKeeper follower outage;
* ZooKeeper leader failover;
* complete ZooKeeper quorum loss and automatic recovery;
* a stopped Moneta follower and leader, including leader re-election;
* loss and restoration of a Moneta node's Docker network;
* repeated short network interruptions;
* replication of shared configuration;
* completion of short and long tasks while ZooKeeper and Moneta failures occur.

Manual controls
---------------

All containers can also be controlled individually::

  ./test-e2e/chaos.sh up-moneta
  ./test-e2e/chaos.sh status
  ./test-e2e/chaos.sh moneta-status
  ./test-e2e/chaos.sh fail-leader
  ./test-e2e/chaos.sh lose-quorum
  ./test-e2e/chaos.sh disconnect moneta2
  ./test-e2e/chaos.sh reconnect moneta2
  ./test-e2e/chaos.sh restore
  ./test-e2e/chaos.sh down

``reset`` also removes all ZooKeeper volumes::

  ./test-e2e/chaos.sh reset
