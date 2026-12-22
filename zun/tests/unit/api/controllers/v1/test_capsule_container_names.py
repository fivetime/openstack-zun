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

from unittest import mock

from zun.api.controllers.v1 import capsules
from zun.common import name_generator
from zun.tests import base


class TestCapsuleContainerNames(base.TestCase):
    """The containers of one capsule each get a name of their own.

    The runtime keeps one container per name and refuses the second, which
    left the whole capsule in Error.
    """

    def setUp(self):
        super(TestCapsuleContainerNames, self).setUp()
        self.controller = capsules.CapsuleController()
        self.capsule = mock.Mock(uuid='c8c31ceb')
        self.capsule.name = 'web'

    def _names(self, drawn, count):
        taken = set()
        with mock.patch.object(name_generator.NameGenerator, 'generate',
                               side_effect=drawn):
            return [self.controller._generate_name_for_capsule_container(
                self.capsule, taken) for _ in range(count)]

    def test_a_name_drawn_twice_is_drawn_again(self):
        names = self._names(['mu-4', 'mu-4', 'tau-5'], 2)

        self.assertEqual(['capsule-web-mu-4', 'capsule-web-tau-5'], names)

    def test_a_generator_out_of_names_still_gives_different_ones(self):
        names = self._names(['mu-4'] * 400, 3)

        self.assertEqual(3, len(set(names)))
        self.assertEqual('capsule-web-mu-4', names[0])

    def test_a_capsule_without_a_name_uses_its_uuid(self):
        self.capsule.name = None

        names = self._names(['mu-4'], 1)

        self.assertEqual(['capsule-c8c31ceb-mu-4'], names)
