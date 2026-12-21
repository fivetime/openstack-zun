#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

from oslo_log import log as logging

from zun.scheduler import filters

LOG = logging.getLogger(__name__)

#: The labels a host tells of itself with (see the CRI driver).
RUNTIMES = 'share_volume_runtimes'
DEFAULT = 'share_volume_default'


class ShareVolumeFilter(filters.BaseHostFilter):
    """Keep a container that mounts a share to the hosts that can do it.

    A share is mounted by the container's own virtual machine, over a
    network of the host's. A host says under which runtimes its containers
    can, and whether the one it runs a container under by default is one.
    A host that says nothing cannot: one whose containers a driver without
    virtual machines of its own makes, or one from before this was told.
    """

    run_filter_once_per_request = True

    def host_passes(self, host_state, container, extra_spec):
        if not (extra_spec or {}).get('share_volumes'):
            return True
        labels = host_state.labels or {}
        runtimes = [name for name in (labels.get(RUNTIMES) or '').split(',')
                    if name]
        runtime = getattr(container, 'runtime', None)
        if runtime:
            passes = runtime in runtimes
        else:
            passes = bool(runtimes) and labels.get(DEFAULT) == 'true'
        if not passes:
            LOG.debug('%(host)s cannot mount a share in a container under '
                      '%(runtime)s: it can under %(runtimes)s',
                      {'host': host_state,
                       'runtime': runtime or 'its default runtime',
                       'runtimes': runtimes or 'none'})
        return passes
