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

"""A container's own healthcheck, kept where the runtime keeps none.

Docker runs a container's HEALTHCHECK itself and says starting, healthy
or unhealthy. The CRI has no such thing -- Kubernetes has probes, and
the kubelet runs them -- so the driver runs the check and this is what
it decides by: docker's rules, so `depends_on: condition:
service_healthy` waits for the same thing on either runtime.
"""

#: Docker's own defaults, in seconds and in tries.
INTERVAL = 30
TIMEOUT = 30
RETRIES = 3

#: How many results are kept, and how much of what each one printed:
#: what docker keeps, and what the docker driver records.
CHECKS_KEPT = 5
OUTPUT_KEPT = 4096

STARTING = 'starting'
HEALTHY = 'healthy'
UNHEALTHY = 'unhealthy'

_SHELL = '/bin/sh'


def command(spec):
    """The words to run inside the container, or None for no check."""
    spec = spec or {}
    test = spec.get('test')
    if not test or spec.get('disable'):
        return None
    if isinstance(test, str):
        return [_SHELL, '-c', test]
    test = [str(word) for word in test]
    if test[0] == 'NONE':
        return None
    if test[0] == 'CMD':
        return test[1:] or None
    if test[0] == 'CMD-SHELL':
        return [_SHELL, '-c', ' '.join(test[1:])] if test[1:] else None
    return test


def _seconds(spec, name, otherwise):
    try:
        value = int((spec or {}).get(name) or 0)
    except (TypeError, ValueError):
        value = 0
    return value if value > 0 else otherwise


def interval(spec):
    return _seconds(spec, 'interval', INTERVAL)


def timeout(spec):
    return _seconds(spec, 'timeout', TIMEOUT)


def verdict(spec, health, streak, exit_code, since_start):
    """What the container is after one more check: (health, streak).

    A failure while the container is still starting, within its start
    period, is not held against it; after that `retries` failures in a
    row are what unhealthy means, and one pass undoes them.
    """
    if exit_code == 0:
        return HEALTHY, 0
    health = health or STARTING
    streak = int(streak or 0)
    if (health == STARTING
            and since_start < _seconds(spec, 'start_period', 0)):
        return health, streak
    streak += 1
    if streak >= _seconds(spec, 'retries', RETRIES):
        return UNHEALTHY, streak
    return health, streak


def logged(log, start, end, exit_code, output):
    """The log with one more result, the oldest dropped."""
    if isinstance(output, bytes):
        output = output.decode('utf-8', 'replace')
    entry = {'start': start, 'end': end, 'exit_code': exit_code,
             'output': str(output or '')[:OUTPUT_KEPT]}
    kept = [c for c in (log or []) if isinstance(c, dict)]
    return (kept + [entry])[-CHECKS_KEPT:]
