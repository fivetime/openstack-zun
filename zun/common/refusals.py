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

"""What a runtime says of a program it could not run, in docker's words."""

import re

#: That it is not in the container: runc and kata's Go agent, and the
#: agent of runtime-rs. The quotes come with backslashes from a runtime
#: that quotes another.
_MISSING = re.compile(
    r'exec: \\*"([^"\\]+)\\*": executable file not found|'
    r'the file (\S+) was not found')
#: That it is there and may not be run.
_DENIED = re.compile(r'exec: \\*"([^"\\]+)\\*": permission denied')


def program(said):
    """(exit code, sentence) for a program that was not run, else None."""
    denied = _DENIED.search(said or '')
    if denied:
        return 126, 'exec: "%s": permission denied' % denied.group(1)
    missing = _MISSING.search(said or '')
    if missing:
        return 127, ('exec: "%s": executable file not found in $PATH'
                     % (missing.group(1) or missing.group(2)))
    return None
