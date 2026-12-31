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

"""A capsule that failed on one of its containers names it.

The reason a capsule gives is one sentence for the whole of it, and every
member that had not run is marked with the same. Whoever shows the capsule
as a pod had to guess which container the sentence was about. The name is
the one the template gave, as the names Zun makes are not the caller's.
"""

from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.compute import reasons
from zun.container.cri import driver as cri_driver
from zun.tests import base


def _member(given, name, **kwargs):
    member = mock.Mock(uuid='m-' + name, given_name=given, restart_policy={},
                       healthcheck={}, **kwargs)
    member.name = name
    return member


class _Driver(base.TestCase):

    def setUp(self):
        super(_Driver, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver._abandoned = set()
        self.context = mock.Mock()
        self.web = _member('web', 'capsule-c-mu-4')
        self.log = _member('log', 'capsule-c-tau-5')
        self.capsule = mock.Mock(
            uuid='c-1', container_id=None, addresses=None,
            containers=[self.web, self.log], init_containers=[],
            failed_container='older', status=consts.CREATING,
            status_reason=None, task_state=None, started_at=None)
        self.create_sandbox = self._patch('_create_pod_sandbox')
        self.create_container = self._patch('_create_container')
        self._patch('_record_start')
        self._patch('_delete_sandbox')
        self._patch('_delete_neutron_ports')
        self._patch('_release_shares')
        self._patch('_release_cgroup_of_no_sandbox')

    def _patch(self, name, **kwargs):
        patcher = mock.patch.object(cri_driver.CriDriver, name, **kwargs)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def _fails_on(self, member, error=None):
        def create(context, capsule, container, *args, **kwargs):
            if container is member:
                raise error or RuntimeError('no such image')
        self.create_container.side_effect = create


class TestACreateNamesTheContainerItFailedOn(_Driver):

    def _create(self):
        return self.driver.create_capsule(self.context, self.capsule, {},
                                          [{'network': 'net-1'}], {})

    def test_by_the_name_the_template_gave(self):
        self._fails_on(self.log)

        self.assertRaises(RuntimeError, self._create)

        self.assertEqual('log', self.capsule.failed_container)

    def test_by_its_own_name_when_the_template_gave_none(self):
        self.web.given_name = None
        self._fails_on(self.web)

        self.assertRaises(RuntimeError, self._create)

        self.assertEqual('capsule-c-mu-4', self.capsule.failed_container)

    def test_an_init_container_as_well(self):
        init = _member('migrate', 'capsule-c-pi-1')
        self.capsule.init_containers = [init]
        self._patch('_wait_for_init_container')
        self._fails_on(init)

        self.assertRaises(RuntimeError, self._create)

        self.assertEqual('migrate', self.capsule.failed_container)

    def test_one_that_ran_and_failed_as_well(self):
        init = _member('migrate', 'capsule-c-pi-1')
        self.capsule.init_containers = [init]
        self.capsule.restart_policy = {'Name': 'no'}

        def ran(context, capsule, member, sidecars):
            member.status_detail = 'exit:3'
        self._patch('_wait_for_init_container', side_effect=ran)

        self.assertRaises(exception.InitContainerFailed, self._create)

        self.assertEqual('migrate', self.capsule.failed_container)

    def test_none_when_the_sandbox_is_what_failed(self):
        """What an earlier try said of a container does not stay."""
        self.create_sandbox.side_effect = RuntimeError('no address')

        self.assertRaises(RuntimeError, self._create)

        self.assertIsNone(self.capsule.failed_container)

    def test_none_when_it_was_given_up_for_a_delete(self):
        self.capsule.failed_container = None
        self._fails_on(self.web, exception.CapsuleCreateAbandoned(
            capsule='c-1'))

        self.assertRaises(exception.CapsuleCreateAbandoned, self._create)

        self.assertIsNone(self.capsule.failed_container)

    def test_none_once_it_runs(self):
        self._create()

        self.assertIsNone(self.capsule.failed_container)


class TestAnInitContainerTriedAgainIsNamedMeanwhile(_Driver):
    """Still Creating, with the reason saying which and why: named too."""

    def test_named_while_it_is_tried_again(self):
        init = _member('migrate', 'capsule-c-pi-1')
        self.capsule.failed_container = None
        self._patch('_tend_sidecars')

        with mock.patch('time.sleep'):
            self.driver._wait_to_retry(self.context, self.capsule, [], 1,
                                       'Init container failed', init)

        self.assertEqual('migrate', self.capsule.failed_container)
        self.capsule.save.assert_called_once_with(self.context)

    def test_no_longer_once_the_init_containers_are_through(self):
        init = _member('migrate', 'capsule-c-pi-1')
        self.capsule.init_containers = [init]
        self.capsule.failed_container = 'migrate'
        self.capsule.status_reason = 'Init container failed; trying again'
        self._patch('_run_init_container')

        self.driver._run_init_members(self.context, self.capsule,
                                      lambda member: {})

        self.assertIsNone(self.capsule.failed_container)
        self.capsule.save.assert_called_once_with(self.context)


class TestARebuildNamesTheContainerItFailedOn(_Driver):

    def setUp(self):
        super(TestARebuildNamesTheContainerItFailedOn, self).setUp()
        self.capsule.status = consts.REBUILDING
        self.capsule.container_id = 'sb-old'
        self._patch('_networks_on_record', return_value=[])
        patcher = mock.patch('zun.objects.Capsule.get_by_uuid',
                             return_value=self.capsule)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch('zun.objects.VolumeMapping.list_by_container',
                             return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def _rebuild(self):
        self.driver._rebuild_under_lock(self.context, 'c-1', None)

    def test_a_member_that_fails_is_named_and_kept(self):
        self.capsule.failed_container = None
        self._fails_on(self.log)

        self._rebuild()

        self.assertEqual('log', self.capsule.failed_container)
        self.assertEqual(consts.STOPPED, self.capsule.status)
        self.capsule.save.assert_called_with(self.context)

    def test_the_name_of_an_earlier_try_goes_when_the_sandbox_fails(self):
        self.capsule.failed_container = 'log'
        self.create_sandbox.side_effect = RuntimeError('no address')

        self._rebuild()

        self.assertIsNone(self.capsule.failed_container)

    def test_the_name_is_not_taken_away_while_it_is_tried_again(self):
        """It would go and come back with every try, as the reason would."""
        self.capsule.failed_container = 'log'
        seen = []
        self.capsule.save.side_effect = (
            lambda context: seen.append(self.capsule.failed_container))
        self._fails_on(self.log)

        self._rebuild()

        self.assertEqual({'log'}, set(seen))

    def test_none_once_it_runs_again(self):
        self.capsule.failed_container = 'log'

        self._rebuild()

        self.assertIsNone(self.capsule.failed_container)
        self.assertIsNone(self.capsule.status_reason)

    def test_a_moved_one_tells_its_caller_by_the_error(self):
        """make_moved raises, and the manager writes what it says."""
        self._fails_on(self.web)

        error = self.assertRaises(RuntimeError, self.driver.make_moved,
                                  self.context, self.capsule)

        self.assertEqual('web', reasons.failed_container_of(error))

    def test_an_error_of_no_container_names_none(self):
        self.assertIsNone(
            reasons.failed_container_of(RuntimeError('no address')))
