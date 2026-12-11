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

"""Hear from the runtime when a container does something by itself.

A container's record was brought up to date in two ways: every minute by
the state sync, and whenever somebody read the container. One that ended
with nobody reading it was found up to a minute later (61 seconds,
measured), and a restart under its policy that began and ended between
two syncs was never seen as one at all.

The runtime says these things as they happen. This listens, and for each
does the one thing the sync does for every container: reads that
container's state from the runtime and saves what changed. Nothing is
decided here -- what a change means, and what is told about it, is
decided where every other change is, in the save.

The sync stays. What is heard is only what was said while listening: a
runtime that restarted forgets what it said, and the sync is how the
record catches up then.
"""

import threading
import time

from oslo_log import log as logging

from zun.common import consts
from zun.common import context as zun_context
from zun.common import exception
import zun.conf
from zun import objects

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

#: How long to wait before listening again after the stream ended.
RETRY_SECONDS = 5


class RuntimeWatch(object):

    def __init__(self, driver, host):
        self.driver = driver
        self.host = host
        self._thread = None
        self._stopped = threading.Event()
        #: The time of the last thing heard, to ask again from.
        self._since = None

    def start(self):
        if self._thread is not None:
            return
        if not hasattr(self.driver, 'runtime_events'):
            return
        self._since = time.time()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name='runtime-watch')
        self._thread.start()
        LOG.info('Listening to the runtime for containers that end, '
                 'restart or change health by themselves.')

    def stop(self):
        self._stopped.set()

    def _run(self):
        while not self._stopped.is_set():
            try:
                self._listen()
            except Exception as exc:                        # noqa: BLE001
                LOG.warning('The runtime stopped saying what its '
                            'containers do (%s); asking again in %s '
                            'seconds. The state sync covers the gap.',
                            exc, RETRY_SECONDS)
            self._stopped.wait(RETRY_SECONDS)

    def _listen(self):
        context = zun_context.get_admin_context(all_projects=True)
        for event in self.driver.runtime_events(self._since):
            if self._stopped.is_set():
                return
            # Heard again after a reconnect, a thing already acted on
            # changes nothing: the record is as the runtime says.
            self._since = max(self._since or 0, event.get('time') or 0)
            try:
                self.heard(context, event)
            except Exception as exc:                        # noqa: BLE001
                LOG.warning('Could not act on %(action)s of %(uuid)s: '
                            '%(err)s', {'action': event.get('action'),
                                        'uuid': event.get('uuid'),
                                        'err': exc})

    def heard(self, context, event):
        """Bring one container's record to what the runtime says now."""
        try:
            container = objects.Container.get_by_uuid(context,
                                                      event['uuid'])
        except exception.ContainerNotFound:
            # A capsule's container, or one whose record is gone.
            return
        if container.host != self.host:
            return
        if container.task_state:
            # Somebody is working on it, and what the runtime did is
            # that work: the operation writes how it ended.
            return
        if container.status in (consts.DELETED, consts.DELETING):
            return
        container.obj_reset_changes()
        self.driver.show(context, container)
        code = event.get('exit_code')
        if (event.get('action') == 'die' and code is not None and
                container.status in (consts.RUNNING, consts.RESTARTING)):
            # Up again, or about to be: the runtime's answer no longer
            # says what the run that just ended returned. What it said
            # when that run ended does.
            container.exit_code = code
        if container.obj_what_changed():
            container.save(context)
