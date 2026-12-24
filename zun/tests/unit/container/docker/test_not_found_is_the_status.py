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

"""Not found is what the daemon answered, not three digits in its words.

An error of docker's reads "500 Server Error for
http+docker://localhost/v1.43/containers/<id>/stop: ...", and "404" was
looked for anywhere in it: in one container in sixty-odd the id has
those digits, and every error about such a container was taken for the
container being gone -- a removal that failed, for one that was done.
Found through a test whose mock had them in its own name now and then.
"""

from docker import errors
import requests

from zun.common import exception
from zun.container.docker import driver
from zun.tests import base

ID = '9f2c1a404b7d' + '0' * 52


def _answered(status, reason, explanation):
    response = requests.Response()
    response.status_code = status
    response.reason = reason
    response.url = ('http+docker://localhost/v1.43/containers/%s/stop'
                    % ID)
    return errors.APIError('%d %s' % (status, reason), response=response,
                           explanation=explanation)


class TestNotFound(base.TestCase):

    def test_an_error_about_a_container_with_the_digits_in_its_id(self):
        failed = _answered(500, 'Internal Server Error',
                           'cannot stop container: did not receive an '
                           'exit event')

        self.assertIn('404', str(failed))
        self.assertFalse(driver.is_not_found(failed))

    def test_one_the_daemon_does_not_have(self):
        self.assertTrue(driver.is_not_found(
            _answered(404, 'Not Found', 'No such container: ' + ID)))

    def test_one_told_in_words_alone(self):
        # Carried on as text by what wraps the daemon's errors.
        self.assertTrue(driver.is_not_found(exception.DockerError(
            error_msg='404 Client Error for http+docker://localhost/v1.43/'
                      'containers/c1/json: Not Found ("No such container: '
                      'c1")')))
        self.assertFalse(driver.is_not_found(exception.DockerError(
            error_msg='500 Server Error for http+docker://localhost/v1.43/'
                      'containers/%s/json: Internal Server Error' % ID)))
