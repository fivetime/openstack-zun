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

import datetime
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


def _moment(seconds):
    """An event's time as the record keeps one, or None."""
    if not seconds:
        return None
    return datetime.datetime.fromtimestamp(
        seconds, tz=datetime.timezone.utc).replace(microsecond=0)


#: How long to wait before listening again after the stream ended.
RETRY_SECONDS = 5
#: How often one event is looked into before it is left to the sync.
LOOKS = 2
#: How many containers are attended to at once. Each is a thread that may
#: wait on the runtime for most of a minute; more than this at a time
#: wait their turn, in the order they were heard of.
LINES = 32


class RuntimeWatch(object):

    def __init__(self, driver, host, ended=None, removed=None):
        self.driver = driver
        self.host = host
        # Called with the context and the uuid of a container that was
        # found stopped after it ended by itself.
        self._ended = ended
        # Called with the context and a container made to be removed
        # when it ends, which the runtime has removed.
        self._removed = removed
        self._thread = None
        self._stopped = threading.Event()
        #: The time of the last thing heard, to ask again from.
        self._since = None
        #: What has been heard of each container and not yet acted on.
        self._waiting = {}
        #: Containers heard of with nobody free to attend to them.
        self._unattended = []
        self._attending = 0
        self._lock = threading.Lock()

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
            self._hand_on(context, event)

    @staticmethod
    def _returned(context, container, code, when=None):
        """What a container the runtime has already removed returned.

        The runtime removes a container made to be removed the moment it
        ends, and asked about it then has nothing to say: the record was
        marked deleted with no exit code -- by this look or by a show
        that got there first -- and `docker run --rm` of a command that
        failed came back 0 (production, 2026-12-11). The event that told
        of the ending carries the code.
        """
        if not container.auto_remove:
            # Deleted by somebody, who wrote how it ended.
            return
        if container.exit_code == code and (container.finished_at or
                                            not when):
            return
        container.exit_code = code
        if when and not container.finished_at:
            container.finished_at = when
        return container.save(context)

    def _hand_on(self, context, event):
        """Act on an event without making the next one wait for it.

        Asking the runtime about a container it is restarting does not
        return until the restart is done: three seconds while the old run
        is cleared away and eight while the new one comes up, for one
        container in a virtual machine, and twenty to thirty with six at
        once (measured, 2026-12-11). Acted on one after another, every
        other container's events waited behind that, and by the time one
        was looked at the run it told of had come and gone: of six
        restarted twice, four were told of once.

        So each container has its own line. What one container did is
        still acted on in the order it did it.
        """
        uuid = event.get('uuid')
        with self._lock:
            line = self._waiting.get(uuid)
            if line is not None:
                line.append(event)
                return
            self._waiting[uuid] = [event]
            if self._attending >= LINES:
                # A node whose containers all fail at once is not given a
                # thread for each of them.
                self._unattended.append(uuid)
                return
            self._attending += 1
        threading.Thread(target=self._work_through, args=(context, uuid),
                         daemon=True, name='runtime-watch').start()

    def _work_through(self, context, uuid):
        while True:
            with self._lock:
                line = self._waiting.get(uuid)
                if not line:
                    self._waiting.pop(uuid, None)
                    if not self._unattended:
                        self._attending -= 1
                        return
                    # On to the one that has waited longest.
                    uuid = self._unattended.pop(0)
                    continue
                event = line.pop(0)
            try:
                self.heard(context, event)
            except Exception as exc:                        # noqa: BLE001
                LOG.warning('Could not act on %(action)s of %(uuid)s: '
                            '%(err)s', {'action': event.get('action'),
                                        'uuid': uuid, 'err': exc})

    def heard(self, context, event):
        """Bring one container's record to what the runtime says now.

        Written only if the record is as it was when read. Asking the
        runtime can take most of a minute, and a write made from what it
        said then, over what somebody has since written, puts the record
        back: so if it has changed, it is read and asked about once more.
        """
        for _again in range(LOOKS):
            if self._look(context, event) is not False:
                return

    def _tell_ended(self, context, container):
        if self._ended is None or container.status != consts.STOPPED:
            return
        try:
            self._ended(context, container.uuid)
        except Exception as exc:                            # noqa: BLE001
            LOG.warning('Could not see to what %(uuid)s left when it '
                        'ended: %(err)s',
                        {'uuid': container.uuid, 'err': exc})

    def _tell_removed(self, context, container):
        """Have what a container the runtime removed held released.

        Whoever marks it removed does: a show and the state sync did, a
        look from here did not, and the sync passes over what is marked
        already. One nobody was asking after kept its volumes and its
        ports until the periodic delete.
        """
        if self._removed is None or not container.auto_remove:
            return
        try:
            self._removed(context, container)
        except Exception as exc:                            # noqa: BLE001
            LOG.warning('Could not release what %(uuid)s held: %(err)s',
                        {'uuid': container.uuid, 'err': exc})

    def _look(self, context, event):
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
        code = event.get('exit_code')
        died = event.get('action') == 'die' and code is not None
        when = _moment(event.get('time'))
        if container.status in (consts.DELETED, consts.DELETING):
            if container.status == consts.DELETED:
                self._tell_removed(context, container)
            if died and container.status == consts.DELETED:
                return self._returned(context, container, code, when)
            return
        if event.get('action') == 'destroy' and not container.auto_remove:
            # Removed by an operation, which sees to what it held; or
            # behind our back, which the state sync heals.
            return
        container.obj_reset_changes()
        if died and container.auto_remove and when:
            # The runtime removes it the moment it ends, and asked then
            # has nothing to say: the driver marks it deleted and saves
            # there and then. What the event said goes into that same
            # write, so the one change tells that it ended, when, and
            # with what. One still there is read, and that is what holds.
            container.exit_code = code
            container.finished_at = when
        self.driver.show(context, container)
        if container.status == consts.DELETED:
            self._tell_removed(context, container)
        if died and container.status == consts.DELETED:
            return self._returned(context, container, code, when)
        if died and container.status in (consts.RUNNING,
                                         consts.RESTARTING):
            # Up again, or about to be: the runtime's answer no longer
            # says what the run that just ended returned. What it said
            # when that run ended does.
            container.exit_code = code
        if container.obj_what_changed():
            saved = container.save(context, if_unmoved=True)
            if saved is not False and died:
                self._tell_ended(context, container)
            return saved
