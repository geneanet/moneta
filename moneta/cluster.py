# -*- coding: utf-8 -*-



from kazoo.client import KazooClient, KazooState
from kazoo.handlers.gevent import SequentialGeventHandler
from kazoo.exceptions import NodeExistsError, NoNodeError, ConnectionLoss, SessionExpiredError

import logging
import gevent
import gevent.lock

from moneta import json
from moneta.scheduler import MonetaScheduler
from moneta.pluginregistry import get_plugin_registry
from moneta.clusterconfig import MonetaClusterConfig
from moneta.http.http import HTTPRequest, parse_host_port
from moneta.http.client import HTTPClient

logger = logging.getLogger('moneta.cluster')

class MonetaCluster(object):
    def __init__(self, nodename, addr, zkhosts, handler=SequentialGeventHandler(), pools = ["default"], contend_for_lead = True):
        """ Constructor """
        self.scheduler = MonetaScheduler(self)

        self.nodename = nodename
        self.addr = addr
        self.mypools = pools
        self.contend_for_lead = contend_for_lead

        self.nodes = {}
        self.pools = {}
        self.leader = None

        self.config = MonetaClusterConfig(self)
        self.config.create_key('tasks', {})
        self.config.create_key('tick', 60)

        self.electionticket = None
        self.pools_watchers = {}

        self.nodes_watcher = None
        self.pools_watcher = None
        self.election_watcher = None

        self._start_lock = gevent.lock.BoundedSemaphore(1)
        self.cluster_joined = False
        self.pools_joined = False
        self.contending_for_lead = False
        self._election_recheck_needed = False

        self.is_leader = False

        self.zk = KazooClient(zkhosts, handler = handler)

        # Watch for connection/disconnection to Zookeeper
        self.zk.add_listener(self._handle_connection_change)

        # Watch for config changes
        self.zk.DataWatch("/moneta/config", self._handle_config_update)

    def connect(self):
        """ Connect to the zookeeper cluster """
        self.zk.start()

    def disconnect(self):
        """ Connect to the zookeeper cluster """
        self.zk.stop()

    def _current_session_id(self):
        client_id = self.zk.client_id
        return client_id[0] if client_id is not None else None

    def _owns_ephemeral(self, stat):
        session_id = self._current_session_id()
        return session_id is not None and stat.ephemeralOwner == session_id

    def _ensure_same_session(self, session_id):
        if session_id is None or self._current_session_id() != session_id:
            raise SessionExpiredError("Zookeeper session changed during cluster registration")

    def start(self):
        """ Start the Moneta cluster client: join cluster, pools, contend for lead if necessary """
        if not self._start_lock.acquire(blocking=False):
            logger.debug("Cluster start already in progress, skipping concurrent run")
            return

        try:
            while self.zk.connected and (
                not (self.cluster_joined and self.pools_joined and (not self.contend_for_lead or self.contending_for_lead))
                or self._election_recheck_needed
            ):
                try:
                    self.join_cluster()
                    self.join_pools()

                    if self.contend_for_lead:
                        self.join_leader_election()

                    if self._election_recheck_needed:
                        if self.contending_for_lead:
                            try:
                                children = self.zk.get_children("/moneta/election")
                                self._handle_election_update(children)
                            except NoNodeError:
                                self.contending_for_lead = False
                                self.electionticket = None
                                continue
                        self._election_recheck_needed = False

                    if self.is_leader:
                        self.scheduler.run()
                except (ConnectionLoss, SessionExpiredError) as e:
                    logger.warning("Zookeeper connection lost while starting cluster: %s. Retrying...", e)
                    gevent.sleep(1)
                except Exception:
                    logger.exception("Exception encountered while starting cluster. Retrying in 5 seconds...")
                    gevent.sleep(5)
        finally:
            self._start_lock.release()


    def stop(self):
        """ Stop the Moneta cluster client: quit pools, leader election, cluster """
        try:
            if self.is_leader:
                self.scheduler.stop()

            self.quit_leader_election()
            self.quit_pools()
            self.quit_cluster()
        except Exception:
            logger.exception("Exception encountered while stopping cluster")

    def join_cluster(self):
        """ Join Moneta cluster: register node, set up config and pools change callbacks """
        if self.cluster_joined:
            return

        session_id = self._current_session_id()
        logger.debug("Joining cluster")

        # Register node
        try:
            self.zk.create('/moneta/nodes/%s' % self.nodename, json.dumps({ "address": self.addr, "pools": self.mypools}).encode('utf8'), ephemeral = True, makepath = True)
            logger.info("Joined cluster")
        except NodeExistsError:
            try:
                path = '/moneta/nodes/%s' % self.nodename
                data, stat = self.zk.get(path)
                node_data = json.loads(data.decode('utf8'))
                if node_data.get('address') == self.addr:
                    if self._owns_ephemeral(stat):
                        logger.info("Joined cluster (reusing existing registration for %s)", self.nodename)
                    else:
                        logger.warning("Replacing stale cluster registration for %s", self.nodename)
                        try:
                            self.zk.delete(path, version=stat.version)
                        except NoNodeError:
                            pass
                        self.zk.create(path, json.dumps({ "address": self.addr, "pools": self.mypools}).encode('utf8'), ephemeral = True, makepath = True)
                        logger.info("Joined cluster")
                else:
                    self.cluster_joined = False
                    raise Exception("Another node with ID %s already exists with address %s (our address is %s)." % (self.nodename, node_data.get('address'), self.addr))
            except NoNodeError:
                self.zk.create('/moneta/nodes/%s' % self.nodename, json.dumps({ "address": self.addr, "pools": self.mypools}).encode('utf8'), ephemeral = True, makepath = True)
                logger.info("Joined cluster")

        # Watch for node changes
        if not self.nodes_watcher or getattr(self.nodes_watcher, '_stopped', False) is True:
            self.nodes_watcher = self.zk.ChildrenWatch("/moneta/nodes", self._handle_nodes_update)

        # Watch for pool changes
        try:
            self.zk.create('/moneta/pools')
        except NodeExistsError:
            pass
        if not self.pools_watcher or getattr(self.pools_watcher, '_stopped', False) is True:
            self.pools_watcher = self.zk.ChildrenWatch("/moneta/pools", self._handle_pools_update)

        # Set default config if needed
        try:
            self.zk.create('/moneta/config', json.dumps(self.config.get_config()).encode('utf8'), makepath = True)
            logger.info("No cluster config found, default values have been set.")
        except NodeExistsError:
            pass

        self._ensure_same_session(session_id)
        self.cluster_joined = True

    def quit_cluster(self):
        """ Quit moneta cluster """
        if not self.cluster_joined:
            return

        logger.debug("Quitting cluster")

        try:
            self.zk.delete('/moneta/nodes/%s' % self.nodename)
        except (NoNodeError, ConnectionLoss):
            pass
        self.cluster_joined = False

        logger.info("Quitted cluster")

    def join_pools(self):
        """ Join pools """
        if self.pools_joined:
            return

        session_id = self._current_session_id()
        try:
            for pool in self.mypools:
                try:
                    logger.debug("Joining pool %s", pool)
                    path = '/moneta/pools/%s/%s' % (pool, self.nodename)
                    self.zk.create(path, self.addr.encode('utf8'), ephemeral = True, makepath = True)
                    logger.info("Joined pool %s", pool)
                except NodeExistsError:
                    try:
                        data, stat = self.zk.get(path)
                        if data.decode('utf8') == self.addr:
                            if self._owns_ephemeral(stat):
                                logger.info("Joined pool %s (reusing existing registration)", pool)
                            else:
                                logger.warning("Replacing stale registration for pool %s", pool)
                                try:
                                    self.zk.delete(path, version=stat.version)
                                except NoNodeError:
                                    pass
                                self.zk.create(path, self.addr.encode('utf8'), ephemeral = True, makepath = True)
                                logger.info("Joined pool %s", pool)
                        else:
                            raise Exception("Unable to join pool %s: another node exists with address %s" % (pool, data.decode('utf8')))
                    except NoNodeError:
                        self.zk.create('/moneta/pools/%s/%s' % (pool, self.nodename), self.addr.encode('utf8'), ephemeral = True, makepath = True)
                        logger.info("Joined pool %s", pool)
            self._ensure_same_session(session_id)
            self.pools_joined = True

        except Exception:
            self.pools_joined = False
            raise

    def quit_pools(self):
        """ Quit pools """
        if not self.pools_joined:
            return

        for pool in self.mypools:
            logger.debug("Quitting pool %s", pool)
            try:
                self.zk.delete('/moneta/pools/%s/%s' % (pool, self.nodename))
            except (NoNodeError, ConnectionLoss):
                pass
            logger.info("Quitted pool %s", pool)

        self.pools_joined = False

    def _find_existing_election_ticket(self):
        try:
            children = self.zk.get_children('/moneta/election')
        except NoNodeError:
            return None

        for child in sorted(children):
            path = '/moneta/election/%s' % child
            try:
                data, stat = self.zk.get(path)
            except NoNodeError:
                continue
            if self._owns_ephemeral(stat) and data.decode('utf8') == self.nodename:
                return path
        return None

    def join_leader_election(self):
        """ Contend for lead """
        if self.contending_for_lead:
            return

        session_id = self._current_session_id()
        logger.info("Contending for lead")
        existing_ticket = self._find_existing_election_ticket()
        if existing_ticket:
            self.electionticket = existing_ticket
            logger.info("Reusing existing election ticket %s", self.electionticket)
        else:
            self.electionticket = self.zk.create('/moneta/election/', self.nodename.encode('utf8'), ephemeral = True, sequence = True, makepath = True)
        if not self.election_watcher or getattr(self.election_watcher, '_stopped', False) is True:
            self.election_watcher = self.zk.ChildrenWatch("/moneta/election", self._handle_election_update)
        self._ensure_same_session(session_id)
        self.contending_for_lead = True

    def quit_leader_election(self):
        """ Quit leader election """
        if not self.contending_for_lead:
            return

        if self.scheduler.running:
            self.scheduler.stop()

        logger.info("Abandonning participation in leader election")
        if self.electionticket:
            try:
                self.zk.delete(self.electionticket)
            except (NoNodeError, ConnectionLoss):
                pass
            self.electionticket = None
        self.contending_for_lead = False

    def get_last_tick(self):
        """ Return the last time the scheduler was run on the cluster """
        try:
            (tick, stat) = self.zk.get('/moneta/last_tick')
            return float(tick.decode('utf8'))
        except NoNodeError:
            return None

    def update_last_tick(self, tick):
        """ Update the last time the scheduler was run on the cluster """
        try:
            self.zk.set('/moneta/last_tick', ("%f" % tick).encode('utf8'))
        except NoNodeError:
            self.zk.create('/moneta/last_tick', ("%f" % tick).encode('utf8'), makepath = True)

    def update_config(self, config):
        """ Update the cluster shared configuration """
        self.zk.set('/moneta/config', json.dumps(config).encode('utf8'))

    def _handle_connection_change(self, state):
        """ Handle Zookeeper connection events """
        if state == KazooState.LOST:
            logger.error("Zookeeper connection lost")

            self.pools_joined = False
            self.cluster_joined = False
            self.contending_for_lead = False
            self.electionticket = None
            self._election_recheck_needed = False
            self.is_leader = False

            if self.scheduler.running:
                self.scheduler.stop()

        elif state == KazooState.SUSPENDED:
            logger.warning("Zookeeper connection suspended")

            self.is_leader = False
            if self.contend_for_lead:
                self._election_recheck_needed = True
            if self.scheduler.running:
                self.scheduler.stop()

        else:
            logger.info("Zookeeper connection OK")
            gevent.spawn(self.start)

    def _handle_election_update(self, children):
        """ Handle leader election events (node joined/quitted the election) """
        children.sort()

        nodes = []
        try:
            for child in children:
                try:
                    ticket_data = self.zk.get("/moneta/election/%s" % child)[0].decode('utf8')
                    nodes.append(ticket_data)
                except NoNodeError:
                    pass
        except (ConnectionLoss, SessionExpiredError):
            if self.election_watcher is not None:
                self.election_watcher._prior_children = None
            raise

        oldleader = self.leader

        if nodes:
            self.leader = nodes[0]
        else:
            self.leader = None

        if oldleader != self.leader:
            logger.info("Leader change : %s", self.leader)

        if not self.is_leader and self.leader == self.nodename:
            logger.info("I am now the leader.")
            self.is_leader = True
            self.scheduler.run()
        elif self.is_leader and self.leader != self.nodename:
            logger.info("I am no longer the leader.")
            self.is_leader = False
            if self.scheduler.running:
                self.scheduler.stop()

    def _handle_config_update(self, data, stat):
        """ Handle the shared cluster configuration update """
        if data is None:
            return
        data = data.decode('utf8')
        logger.debug("Cluster config update")
        logger.debug("Cluster config : %s", data)
        self.config.set_config(json.loads(data))
        get_plugin_registry().call_hook('ConfigUpdated', self.config)

    def _handle_nodes_update(self, children):
        """ Handle cluster nodes update (a node joined/quitted the cluster) """
        nodes = {}
        try:
            for child in children:
                try:
                    nodes[child] = json.loads(self.zk.get('/moneta/nodes/%s' % child)[0].decode('utf8'))
                except NoNodeError:
                    pass
        except (ConnectionLoss, SessionExpiredError):
            if self.nodes_watcher is not None:
                self.nodes_watcher._prior_children = None
            raise

        self.nodes = nodes

        logger.info("Cluster change : %s", self.nodes)

    def _handle_pools_update(self, pools):
        """ Handle cluster pools update (a node joined/quitted a pool) """
        pools_watchers = {}

        for pool in pools:
            if pool in self.pools_watchers and not getattr(self.pools_watchers[pool], '_stopped', False):
                pools_watchers[pool] = self.pools_watchers[pool]
            else:
                logger.debug("Watching pool %s for changes.", pool)

                def handle_pool_update(nodes, pool = pool):
                    logger.debug("Pool update %s: %s", pool, nodes)

                    if nodes:
                        self.pools[pool] = nodes
                    elif pool in self.pools:
                        del self.pools[pool]

                pools_watchers[pool] = self.zk.ChildrenWatch("/moneta/pools/%s" % pool, handle_pool_update)

        self.pools_watchers = pools_watchers

    def query_node(self, nodename, method = "GET", uri = "/", body = None, headers = None):
        if headers == None:
            headers = {}

        if body:
            body = json.dumps(body)
            headers['Content-Type'] = "application/javascript"
        else:
            body = ""

        addr = parse_host_port(self.nodes[nodename]['address'])
        client = HTTPClient(addr)
        response = client.request(HTTPRequest(method = method, uri = uri, body = body, headers = headers))

        if response.body and response.get_header("Content-Type") == "application/javascript":
            data = json.loads(response.body)
        else:
            data = None
            
        return {
            "code": response.code,
            "data": data
        }

    def list_running_processes(self):
        """ Ask every node in the cluster for its status and return a summary of running processes """
        processes = {}

        for nodename in self.nodes.keys():
            logger.debug("Asking node %s for status", nodename)
            response = self.query_node(nodename, uri = '/status')
            if response['code'] == 200:
                for (processid, processdata) in response['data']['running_processes'].items():
                    processes[processid] = processdata
                    processes[processid]['node'] = nodename
            else:
                raise Exception('Error while gathering status information from nodes. Node %s returned code %d.' % (nodename, response['code']))

        return processes

    def list_running_tasks(self):
        """ List all tasks having at least one process currently running """
        tasks = set()
        processes = self.list_running_processes()
        
        for process in processes.values():
            tasks.add(process['task'])
        return tasks

    def is_task_running(self, task):
        """ Check if a task is currently running on any node in the cluster """
        return task in self.list_running_tasks()

    def list_task_processes(self, task):
        """ List the running processes for a task """
        processes = { processid:processdata for (processid,processdata) in self.list_running_processes().items() if processdata['task'] == task }
        return processes
        