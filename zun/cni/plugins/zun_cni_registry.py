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

import time

from os_vif import objects as obj_vif
from oslo_concurrency import lockutils
from oslo_config import cfg
from oslo_log import log as logging

from zun.cni import api as cni_api
from zun.cni.binding import base as b_base
from zun.cni import utils as cni_utils
from zun.common import consts
from zun.common import context as zun_context
from zun.common import exception
from zun.network import neutron
from zun import objects


LOG = logging.getLogger(__name__)
CONF = cfg.CONF
# Milliseconds between looks at the registry, which is on this node: what asks
# neutron is the watcher, once a second for all of them.
RETRY_DELAY = 125
TYPE_CAPSULE = 'CAPSULE'
TYPE_CONTAINER = 'CONTAINER'


class ZunCNIRegistryPlugin(object):
    def __init__(self, registry):
        self.registry = registry
        self.host = CONF.host
        self.context = zun_context.get_admin_context(all_projects=True)
        self.neutron_api = neutron.NeutronAPI(self.context)

    def _get_container_uuid(self, params):
        # NOTE(hongbin): The runtime should set K8S_POD_NAME as
        # capsule/container uuid
        return params.args.K8S_POD_NAME

    def _get_container_type(self, params):
        return getattr(params.args, 'ZUN_CONTAINER_TYPE', TYPE_CAPSULE)

    def add(self, params):
        started = time.monotonic()
        vifs = self._do_work(params, b_base.connect)

        container_uuid = self._get_container_uuid(params)

        # NOTE(dulek): Saving containerid to be able to distinguish old DEL
        #              requests that we should ignore. We need a lock to
        #              prevent race conditions and replace whole object in the
        #              dict for multiprocessing.Manager to notice that.
        with lockutils.lock(container_uuid, external=True):
            if self._taken_down(self.registry.get(container_uuid),
                                params.CNI_CONTAINERID):
                LOG.warning('Sandbox %(sandbox)s of %(uuid)s was taken down '
                            'while it was being connected; not kept',
                            {'sandbox': params.CNI_CONTAINERID,
                             'uuid': container_uuid})
                raise exception.ResourceNotReady(resource=container_uuid)
            self.registry[container_uuid] = {
                'containerid': params.CNI_CONTAINERID,
                'vif_unplugged': False,
                'del_received': False,
                'vifs': {ifname: {'active': vif.active, 'id': vif.id}
                         for ifname, vif in vifs.items()},
            }
            LOG.debug('Saved containerid = %s for capsule/container %s',
                      params.CNI_CONTAINERID, container_uuid)

        # ⚠️ No longer than the plugin waits for this answer: past that the
        # runtime has given the sandbox up, and an ADD still waiting here
        # held on to it for nobody -- for a minute each, while the next ones
        # queued behind it.
        deadline = started + min(CONF.cni_daemon.vif_active_timeout,
                                 cni_api.DAEMON_TIMEOUT - 2)
        while True:
            entry = self.registry.get(container_uuid)
            if (entry is None or
                    entry['containerid'] != params.CNI_CONTAINERID or
                    entry['vif_unplugged']):
                # Taken down, or another sandbox in its place: waiting on
                # is waiting for something that is not to come.
                LOG.warning('Sandbox %(sandbox)s of %(uuid)s went away while '
                            'its interfaces were awaited',
                            {'sandbox': params.CNI_CONTAINERID,
                             'uuid': container_uuid})
                raise exception.ResourceNotReady(resource=container_uuid)
            if all(vif['active'] for vif in entry['vifs'].values()):
                return vifs[consts.DEFAULT_IFNAME]
            if time.monotonic() >= deadline:
                LOG.error("Timed out waiting for vifs to become active")
                raise exception.ResourceNotReady(resource=container_uuid)
            time.sleep(RETRY_DELAY / 1000.0)

    @staticmethod
    def _taken_down(entry, containerid):
        """Whether a DEL for this very sandbox came first."""
        return bool(entry and entry['containerid'] == containerid and
                    entry['vif_unplugged'])

    def delete(self, params):
        container_uuid = self._get_container_uuid(params)
        try:
            entry = self.registry[container_uuid]
            reg_ci = entry['containerid']
            LOG.debug('Read containerid = %s for capsule/container %s',
                      reg_ci, container_uuid)
            # Only an entry still in use is a newer ADD's to protect: one
            # unplugged is an earlier sandbox's, maybe the mark its DEL
            # left, and this DEL is for the sandbox after it.
            if (reg_ci and reg_ci != params.CNI_CONTAINERID and
                    not entry['vif_unplugged']):
                # NOTE(dulek): This is a DEL request for some older (probably
                #              failed) ADD call. We should ignore it or we'll
                #              unplug a running capsule/container.
                LOG.warning('Received DEL request for unknown ADD call. '
                            'Ignoring.')
                return
        except KeyError:
            pass

        try:
            self._do_work(params, b_base.disconnect)
        except exception.ContainerNotFound:
            LOG.warning('Capsule/Container is not found in DB. Ignoring.')
            pass

        # NOTE(ndesh): We need to lock here to avoid race condition
        #              with the deletion code in the watcher to ensure that
        #              we delete the registry entry exactly once
        try:
            with lockutils.lock(container_uuid, external=True):
                entry = self.registry.get(container_uuid)
                if entry is None or (
                        entry['containerid'] != params.CNI_CONTAINERID and
                        entry['vif_unplugged']):
                    # The DEL came before its ADD was done -- the runtime
                    # gave that up. Left behind for it to see, so that it
                    # stops there rather than keep what is gone; in place
                    # of what an earlier sandbox left, which no ADD is to
                    # look for any more.
                    self.registry[container_uuid] = {
                        'containerid': params.CNI_CONTAINERID,
                        'vif_unplugged': True,
                        'del_received': False,
                        'vifs': {},
                    }
                    LOG.debug('DEL of %s before its ADD was done',
                              container_uuid)
                    return
                if self.registry[container_uuid]['del_received']:
                    LOG.debug("Remove capsule/container %(container)s from "
                              "registry", {'container': container_uuid})
                    del self.registry[container_uuid]
                else:
                    LOG.debug("unplug vif for capsule/container %(container)s",
                              {'container': container_uuid})
                    container_dict = self.registry[container_uuid]
                    container_dict['vif_unplugged'] = True
                    self.registry[container_uuid] = container_dict
        except KeyError:
            # This means the capsule/container was removed before vif was
            # unplugged. This shouldn't happen, but we can't do anything
            # about it now
            LOG.debug('Capsule/Container %s not found while handling DEL '
                      'request. Ignoring.', container_uuid)
            pass

    def _find_owner(self, container_uuid, container_type):
        """Find whoever owns this sandbox, whichever kind it is.

        The type comes from a CNI argument the runtime does not send: under
        the CRI only the K8S_* arguments arrive, so ZUN_CONTAINER_TYPE always
        falls back to its default. Trusting it means one kind is looked up
        with the other's class -- and each class filters on its own type, so
        the answer is "not found" for something that plainly exists.

        The hinted type is tried first because it is right whenever it was
        actually supplied; the other follows. Same trap, and same fix, as the
        websocket proxy's session lookup.
        """
        order = ([objects.Capsule, objects.Container]
                 if container_type == TYPE_CAPSULE
                 else [objects.Container, objects.Capsule])
        for cls in order:
            try:
                return cls.get_by_uuid(self.context, container_uuid)
            except exception.ContainerNotFound:
                continue
        raise exception.ContainerNotFound(container=container_uuid)

    def _do_work(self, params, fn):
        container_uuid = self._get_container_uuid(params)
        container_type = self._get_container_type(params)

        container = self._find_owner(container_uuid, container_type)

        vifs = cni_utils.get_vifs(container)

        for ifname, vif in vifs.items():
            is_default_gateway = (ifname == consts.DEFAULT_IFNAME)
            if is_default_gateway:
                # NOTE(ygupta): if this is the default interface, we should
                # use the ifname supplied in the CNI ADD request
                ifname = params.CNI_IFNAME

            fn(vif, self._get_inst(container), ifname, params.CNI_NETNS,
               is_default_gateway=is_default_gateway,
               container_id=params.CNI_CONTAINERID)
        return vifs

    def _get_inst(self, container):
        return obj_vif.instance_info.InstanceInfo(
            uuid=container.uuid, name=container.name)
