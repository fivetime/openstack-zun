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

"""What a container does by itself while something else is done to it.

Its healthcheck concluded "healthy" while a network was being taken off
it, and that was told as the operation's doing: `docker events` never said
health_status (production, 2026-12-29: 3 of 4 containers).
"""

import datetime
import types

from zun.common import consts
from zun.compute import notifications
from zun.tests import base

STARTED = datetime.datetime(2026, 12, 29, 11, 28, 50)
ENDED = datetime.datetime(2026, 12, 29, 11, 29, 20)

BESIDE = (consts.NETWORK_ATTACHING, consts.NETWORK_DETACHING,
          consts.SG_ADDING, consts.SG_REMOVING)
OF_THE_PROCESS = (consts.CONTAINER_STARTING, consts.CONTAINER_STOPPING,
                  consts.CONTAINER_REBOOTING, consts.CONTAINER_KILLING,
                  consts.CONTAINER_REBUILDING, consts.CONTAINER_DELETING)


def _reason(changed, now=None, was=None, wrote=None):
    row = {'status': consts.RUNNING, 'task_state': was, 'exit_code': None,
           'restart_count': 0, 'oom_killed': False, 'health': 'starting',
           'started_at': STARTED, 'finished_at': None}
    held = dict(row, task_state=now, **changed)
    container = types.SimpleNamespace(
        obj_attr_is_set=lambda name: name in held, **held)
    return notifications.reason_for(
        container, row, changed if wrote is None else wrote)


class TestWhatHappensUnderAnOperation(base.TestCase):

    def test_a_health_concluded_beside_an_operation_is_told(self):
        for task in BESIDE:
            for now, was in ((task, task), (task, None), (None, task)):
                self.assertEqual(
                    notifications.REASON_HEALTH,
                    _reason({'health': 'healthy'}, now, was), (now, was))

    def test_an_end_beside_an_operation_is_an_end(self):
        ended = {'status': consts.STOPPED, 'exit_code': 3,
                 'finished_at': ENDED}
        for task in BESIDE:
            self.assertEqual(notifications.REASON_EXITED,
                             _reason(ended, task, task))
            self.assertEqual(notifications.REASON_OOM,
                             _reason(dict(ended, oom_killed=True),
                                     task, task))

    def test_the_operation_itself_is_the_operation(self):
        for task in BESIDE:
            self.assertEqual(notifications.REASON_OPERATION,
                             _reason({}, task, None))
            self.assertEqual(notifications.REASON_OPERATION,
                             _reason({}, None, task))

    def test_what_an_operation_does_to_the_process_is_its_doing(self):
        ended = {'status': consts.STOPPED, 'exit_code': 137,
                 'finished_at': ENDED}
        for task in OF_THE_PROCESS:
            for changed in (ended, {'health': 'healthy'}):
                self.assertEqual(notifications.REASON_OPERATION,
                                 _reason(changed, task, task))
                self.assertEqual(notifications.REASON_OPERATION,
                                 _reason(changed, None, task))

    def test_from_one_to_the_other_is_the_operation(self):
        ended = {'status': consts.STOPPED, 'finished_at': ENDED}
        self.assertEqual(notifications.REASON_OPERATION,
                         _reason(ended, consts.CONTAINER_STOPPING,
                                 consts.NETWORK_DETACHING))

    def test_an_old_look_is_not_news(self):
        """The operation's copy of the record is from before the verdict.

        It wrote that it was done, held "starting" from when it began, and
        the "healthy" written in between was followed by a "starting"
        nobody had concluded.
        """
        for task in BESIDE:
            self.assertEqual(
                notifications.REASON_OPERATION,
                _reason({'health': 'unhealthy'}, None, task,
                        wrote={'task_state': None}))
            self.assertEqual(
                notifications.REASON_OPERATION,
                _reason({'status': consts.STOPPED, 'finished_at': ENDED},
                        None, task, wrote={'task_state': None}))
