# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from concurrent import futures
import multiprocessing
import os
import threading
import time

import cotyledon
import flask
from futurist import periodics
from http import client as httplib
from oslo_concurrency import lockutils
from oslo_config import cfg
from oslo_log import log as logging
from oslo_privsep import priv_context
from oslo_serialization import jsonutils

from zun.cni import api as cni_api
from zun.cni.binding import storage_link
from zun.cni.plugins import zun_cni_registry
from zun.cni import utils as cni_utils
from zun.common import consts
from zun.common import context as zun_context
from zun.common import exception
from zun.common import privileged
from zun.common import utils
from zun.network import neutron
from zun import objects

LOG = logging.getLogger(__name__)
CONF = cfg.CONF


def start_privileged():
    """Fork this request's privileged daemons, rather than execute them.

    A request is served in a process of its own, so the daemons it calls are
    its own as well. Started as they are first called for, each was a new
    interpreter that imported all of this again: three of the five seconds
    a container waited for its network, and a CPU busy for as long. Forked,
    they have it all already.

    ⚠️ Before anything else in the request: it has one thread until then,
    and a fork among several copies whatever locks the others hold.

    Forking takes the privileges being there. Without them the daemons are
    started as before, through the root helper.
    """
    if os.geteuid() != 0:
        return
    for context in (privileged.default, privileged.cni):
        if context.channel is not None:
            continue
        try:
            context.start(priv_context.Method.FORK)
        except Exception:
            # Left to be started by the first call that needs it.
            LOG.exception('A privileged daemon could not be forked')


class DaemonServer(object):
    def __init__(self, plugin):
        self.plugin = plugin
        self.application = flask.Flask('zun-cni-daemon')
        self.application.add_url_rule(
            '/addNetwork', methods=['POST'], view_func=self.add)
        self.application.add_url_rule(
            '/delNetwork', methods=['POST'], view_func=self.delete)
        self.application.add_url_rule(
            '/cni', methods=['POST'], view_func=self.cni)
        self.headers = {'ContentType': 'application/json',
                        'Connection': 'close'}

    def _prepare_request(self):
        start_privileged()
        params = cni_utils.CNIParameters(flask.request.get_json())
        LOG.debug('Received %s request. CNI Params: %s',
                  params.CNI_COMMAND, params)
        return params

    def add(self):
        try:
            params = self._prepare_request()
        except Exception:
            LOG.exception('Exception when reading CNI params.')
            return '', httplib.BAD_REQUEST, self.headers

        try:
            vif = self.plugin.add(params)
            data = jsonutils.dumps(vif.obj_to_primitive())
        except exception.ResourceNotReady:
            LOG.error('Error when processing addNetwork request')
            return '', httplib.GATEWAY_TIMEOUT, self.headers
        except Exception:
            LOG.exception('Error when processing addNetwork request. CNI '
                          'Params: %s', params)
            return '', httplib.INTERNAL_SERVER_ERROR, self.headers

        return data, httplib.ACCEPTED, self.headers

    def delete(self):
        try:
            params = self._prepare_request()
        except Exception:
            LOG.exception('Exception when reading CNI params.')
            return '', httplib.BAD_REQUEST, self.headers

        try:
            self.plugin.delete(params)
        except exception.ResourceNotReady:
            # NOTE(dulek): It's better to ignore this error - most of the time
            # it will happen when capsule/container is long gone and runtime
            # overzealously tries to delete it from the network. We cannot
            # really do anything without VIF metadata, so let's just tell
            # runtime to move along.
            LOG.warning('Error when processing delNetwork request. '
                        'Ignoring this error, capsule/container is most '
                        'likely gone')
            return '', httplib.NO_CONTENT, self.headers
        except Exception:
            LOG.exception('Error when processing delNetwork request. CNI '
                          'Params: %s.', params)
            return '', httplib.INTERNAL_SERVER_ERROR, self.headers
        return '', httplib.NO_CONTENT, self.headers

    def _cni_output(self, dct, status):
        output = {'cniVersion': cni_api.CNIRunner.VERSION}
        output.update(dct)
        return jsonutils.dumps(output), status, self.headers

    def _cni_error(self, msg, status, code=consts.CNI_EXCEPTION_CODE):
        return self._cni_output({'code': code, 'msg': msg}, status)

    def cni(self):
        """One whole CNI call, answered in the words CNI expects.

        /addNetwork answers with a VIF object and leaves turning it into a CNI
        result to the plugin -- which is why the plugin the runtime executes
        has needed this Python environment, and so could only run on a host
        that has one. Here the daemon does that conversion itself, so the
        binary on the host has nothing left to do but forward the call and
        print what comes back. A deployment whose daemon runs in a container
        cannot put this environment on the host at all.

        Success is 200 with the CNI result (nothing for DEL). A failure is a
        non-200 status whose body is a CNI error, which the forwarder prints
        and exits non-zero on.
        """
        # VERSION carries no CNI_ARGS and no container, and CNIParameters
        # cannot be built without them: answer it before parsing the rest.
        body = flask.request.get_json(silent=True) or {}
        if body.get('CNI_COMMAND') == 'VERSION':
            return self._cni_output(
                {'supportedVersions': cni_api.CNIRunner.SUPPORTED_VERSIONS},
                httplib.OK)

        try:
            params = self._prepare_request()
            command = params.CNI_COMMAND
        except Exception:
            LOG.exception('Exception when reading CNI params.')
            return self._cni_error('could not read the CNI request',
                                   httplib.BAD_REQUEST)

        if command == 'ADD':
            try:
                vif = self.plugin.add(params)
                result = cni_api.vif_to_cni_result(
                    vif, params.CNI_IFNAME, params.CNI_CONTAINERID)
            except exception.ResourceNotReady:
                LOG.error('Error when processing CNI ADD request')
                return self._cni_error(
                    'the port did not become active in time',
                    httplib.GATEWAY_TIMEOUT, code=consts.CNI_TIMEOUT_CODE)
            except Exception as e:
                LOG.exception('Error when processing CNI ADD request. CNI '
                              'Params: %s', params)
                return self._cni_error(str(e),
                                       httplib.INTERNAL_SERVER_ERROR)
            return self._cni_output(result, httplib.OK)

        if command == 'DEL':
            try:
                self.plugin.delete(params)
            except exception.ResourceNotReady:
                # Same as /delNetwork: without VIF metadata there is nothing
                # to unplug, and the runtime has to be let move on.
                LOG.warning('Error when processing CNI DEL request. '
                            'Ignoring this error, capsule/container is most '
                            'likely gone')
            except Exception as e:
                LOG.exception('Error when processing CNI DEL request. CNI '
                              'Params: %s.', params)
                return self._cni_error(str(e),
                                       httplib.INTERNAL_SERVER_ERROR)
            return '', httplib.OK, self.headers

        return self._cni_error('unknown CNI_COMMAND: %s' % command,
                               httplib.BAD_REQUEST)

    def run(self):
        address = CONF.cni_daemon.cni_daemon_host
        port = CONF.cni_daemon.cni_daemon_port

        try:
            self.application.run(address, port, threaded=False,
                                 processes=CONF.cni_daemon.worker_num)
        except Exception:
            LOG.exception('Failed to start zun-cni-daemon.')
            raise


class CNIDaemonServerService(cotyledon.Service):
    name = "server"

    def __init__(self, worker_id, registry):
        super(CNIDaemonServerService, self).__init__(worker_id)
        self.registry = registry
        self.plugin = zun_cni_registry.ZunCNIRegistryPlugin(registry)
        self.server = DaemonServer(self.plugin)

    def run(self):
        # Run HTTP server
        self.server.run()


class CNIDaemonWatcherService(cotyledon.Service):
    name = "watcher"

    def __init__(self, worker_id, registry):
        super(CNIDaemonWatcherService, self).__init__(worker_id)
        self.registry = registry
        self.host = CONF.host
        self.context = zun_context.get_admin_context(all_projects=True)
        self.neutron_api = neutron.NeutronAPI(self.context)
        self.periodic = periodics.PeriodicWorker.create(
            [], executor_factory=lambda: futures.ThreadPoolExecutor(
                max_workers=1))

    def run(self):
        self.periodic.add(self.sync_containers)
        self.periodic.add(self.poll_vif_status)
        self.periodic.add(self.hold_storage_links)
        self.periodic.start()

    @periodics.periodic(spacing=60, run_immediately=True)
    def hold_storage_links(self):
        """Keep the node's rules for the storage links as they are to be.

        They were set as a capsule connected, and so only then: capsules
        that ran on before this version, or past a change of the node's
        rules (dockerd turning FORWARD to DROP as it starts, say), lost
        their file server until another capsule happened to start here.
        """
        if not (CONF.volume.storage_link_cidr and
                CONF.volume.storage_server_address):
            return
        try:
            storage_link.hold(CONF.volume.storage_link_cidr,
                              CONF.volume.storage_server_address,
                              CONF.volume.storage_server_port or 2049)
        except Exception:
            LOG.exception('Storage links are not held to the file server')

    @periodics.periodic(spacing=60, run_immediately=True)
    def sync_containers(self):
        LOG.debug('Start syncing capsule/container states.')
        capsules = objects.Capsule.list_by_host(self.context, self.host)
        containers = objects.Container.list_by_host(self.context, self.host)
        container_in_db = set()
        for container in (capsules + containers):
            container_in_db.add(container.uuid)
        container_in_registry = self.registry.keys()
        # process capsules/containers that are deleted
        for uuid in container_in_registry:
            if uuid not in container_in_db:
                self._on_container_deleted(uuid)

    def _on_container_deleted(self, container_uuid):
        try:
            # NOTE(ndesh): We need to lock here to avoid race condition
            #              with the deletion code for CNI DEL so that
            #              we delete the registry entry exactly once
            with lockutils.lock(container_uuid, external=True):
                if self.registry[container_uuid]['vif_unplugged']:
                    LOG.debug("Remove capsule/container %(container)s from "
                              "registry", {'container': container_uuid})
                    del self.registry[container_uuid]
                else:
                    LOG.debug("Received delete for capsule/container "
                              "%(container)s", {'container': container_uuid})
                    container_dict = self.registry[container_uuid]
                    container_dict['del_received'] = True
                    self.registry[container_uuid] = container_dict
        except KeyError:
            # This means someone else removed it. It's odd but safe to ignore.
            LOG.debug('Capsule/Container %s entry already removed from '
                      'registry while handling DELETED event. Ignoring.',
                      container_uuid)
            pass

    @periodics.periodic(spacing=1)
    def poll_vif_status(self):
        # get a copy of registry data stored in manager process
        registry_dict = self.registry.copy()
        # ⚠️ Keyed by port, to the container that port is in. A port is
        # one container's: marking it active in every container marked
        # the others' interfaces of that name active early, and failed --
        # every second, for every container on the node -- on one that has
        # no interface of that name (a capsule's storage interface is only
        # in capsules with shares).
        inactive_vifs = {}
        for container_uuid in registry_dict:
            for ifname in registry_dict[container_uuid]['vifs']:
                vif_dict = registry_dict[container_uuid]['vifs'][ifname]
                if not vif_dict['active']:
                    inactive_vifs[vif_dict['id']] = (container_uuid, ifname)
        if not inactive_vifs:
            return

        LOG.debug('Checking status of vifs: %s', inactive_vifs.keys())
        # TODO(hongbin): search ports by device_owner as well
        search_opts = {'binding:host_id': self.host}
        ports = self.neutron_api.list_ports(**search_opts)['ports']
        for port in ports:
            port_id = port['id']
            if port_id in inactive_vifs and utils.is_port_active(port):
                container_uuid, ifname = inactive_vifs[port_id]
                LOG.debug('sync status of port: %s', port_id)
                self._update_vif_status(container_uuid, ifname)

    def _update_vif_status(self, container_uuid, ifname):
        with lockutils.lock(container_uuid, external=True):
            container_dict = self.registry.get(container_uuid)
            if container_dict and ifname in container_dict['vifs']:
                container_dict['vifs'][ifname]['active'] = True
                self.registry[container_uuid] = container_dict

    def terminate(self):
        if self.periodic:
            self.periodic.stop()


class CNIDaemonServiceManager(cotyledon.ServiceManager):
    def __init__(self):
        # Forked workers, explicitly: Python 3.14 made forkserver the
        # default start method on Linux (gh-84559), and a worker started in
        # a fresh interpreter has none of what main() set up -- above all
        # the parsed configuration. Both workers then died on their first
        # option ([keystone_auth] auth_url unset), were not restarted, and
        # nothing listened on the daemon's port: no capsule got a network.
        ctx = multiprocessing.get_context('fork')
        super(CNIDaemonServiceManager, self).__init__(mp_context=ctx)
        # TODO(dulek): Use cotyledon.oslo_config_glue to support conf reload.
        self.manager = ctx.Manager()
        registry = self.manager.dict()  # For Watcher->Server communication.
        self.add(CNIDaemonWatcherService, workers=1, args=(registry,))
        self.add(CNIDaemonServerService, workers=1, args=(registry,))
        self.register_hooks(on_terminate=self.terminate)

    def run(self):
        reaper_thread = threading.Thread(target=self._zombie_reaper,
                                         daemon=True)
        self._terminate_called = threading.Event()
        reaper_thread.start()
        super(CNIDaemonServiceManager, self).run()

    def _zombie_reaper(self):
        while True:
            try:
                res = os.waitpid(-1, os.WNOHANG)
                # don't sleep or stop if a zombie process was found
                # as there could be more
                if res != (0, 0):
                    continue
            except ChildProcessError:
                # There are no child processes yet (or they have been killed)
                pass
            except os.error:
                LOG.exception("Got OS error while reaping zombie processes")
            if self._terminate_called.isSet():
                break
            time.sleep(1)

    def terminate(self):
        self._terminate_called.set()
        self.manager.shutdown()
