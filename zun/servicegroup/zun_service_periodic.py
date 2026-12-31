#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.

"""Zun Service Layer"""

import time

from oslo_log import log
from oslo_service import periodic_task

from zun.common import context
from zun import objects


LOG = log.getLogger(__name__)


class ZunServicePeriodicTasks(periodic_task.PeriodicTasks):
    """Zun periodic Task class

    Any periodic task job need to be added into this class
    """

    def __init__(self, conf, binary):
        self.zun_service_ref = None
        self.host = conf.host
        self.binary = binary
        self.availability_zone = conf.default_availability_zone
        super(ZunServicePeriodicTasks, self).__init__(conf)
        # Its own copy: the decorator's spacing is fixed when the class is
        # made, before any configuration is read.
        self._periodic_spacing = dict(
            self._periodic_spacing,
            update_zun_service=conf.service_heartbeat_interval)

    def say_started(self):
        """The first heartbeat of this start, written before it returns.

        Until it is, nothing this host holds may be started: the heartbeat
        is what ends "forced down and silent", on which another host may
        be making again what ran here. Tried again for as long as it takes.
        """
        while True:
            try:
                self._report(context.get_admin_context(), started=True)
                return
            except Exception:
                LOG.exception('Could not write the first heartbeat of this '
                              'start; nothing is started until it is')
                time.sleep(self.FIRST_HEARTBEAT_RETRY)

    #: Seconds between two tries at the first heartbeat.
    FIRST_HEARTBEAT_RETRY = 5

    @periodic_task.periodic_task(run_immediately=True)
    @context.set_context
    def update_zun_service(self, ctx):
        self._report(ctx)

    def _report(self, ctx, started=False):
        LOG.debug('Update zun_service')
        if self.zun_service_ref is None:
            self.zun_service_ref = \
                objects.ZunService.get_by_host_and_binary(
                    ctx, self.host, self.binary)
            if self.zun_service_ref is None:
                zun_service_dict = {
                    'host': self.host,
                    'binary': self.binary,
                    'availability_zone': self.availability_zone
                }
                self.zun_service_ref = objects.ZunService(
                    ctx, **zun_service_dict)
                self.zun_service_ref.create()
            else:
                self.zun_service_ref.availability_zone = \
                    self.availability_zone
        # What a reader of host_status waits by, so what this service does
        # and not what the file of the one that answers says.
        self.zun_service_ref.heartbeat_interval = int(
            self.conf.service_heartbeat_interval)
        if started:
            self.zun_service_ref.report_started()
        else:
            self.zun_service_ref.report_state_up()


def setup(conf, binary, tg, say_started=False):
    pt = ZunServicePeriodicTasks(conf, binary)
    if say_started:
        pt.say_started()
    tg.add_dynamic_timer(
        pt.run_periodic_tasks,
        periodic_interval_max=min(conf.periodic_interval_max,
                                  conf.service_heartbeat_interval),
        context=None)
