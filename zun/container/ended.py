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

"""Whether a capsule has run to its end, read from its records alone.

Asked by the host that runs it, and by the API about one whose host is
off: both must answer the same, so neither asks a runtime.
"""

from zun.common import consts


def restart_count(container):
    """How many times a probe has had this container replaced."""
    state = (container.healthcheck or {}).get('k8s_probe_state') or {}
    try:
        return int(state.get('restarts') or 0)
    except (TypeError, ValueError):
        return 0


def is_sidecar(container):
    """Whether this init container is a Kubernetes native sidecar.

    Marked by restart policy, as in a pod spec. The API gives a plain init
    container its capsule's policy with `always` turned into `on-failure`,
    so nothing else among init containers carries this name, and no column
    or migration is needed for it.
    """
    return (container.restart_policy or {}).get('Name') == 'always'


def sidecars_of(capsule):
    # A list that cannot be loaded must not stop the sweep, the delete or
    # the sandbox.
    try:
        return [m for m in getattr(capsule, 'init_containers', None) or []
                if is_sidecar(m)]
    except Exception:
        return []


def mains_finished(members):
    """Whether none of a capsule's main containers will run again."""
    for member in members:
        if member.status != consts.STOPPED:
            return False
        policy = member.restart_policy or {}
        name = policy.get('Name')
        if name in ('always', 'unless-stopped'):
            return False
        if name == 'on-failure':
            code = member.exit_code
            limit = int(policy.get('MaximumRetryCount') or 0)
            if (code is not None and int(code) != 0 and
                    (not limit or restart_count(member) < limit)):
                return False
    return True


def finished(capsule):
    """Whether nothing of a capsule will run again, by itself or asked.

    Each main container must say how it ended. One its owner stopped
    says so instead, and may be started again; one with no word at
    all is not known to have ended.
    """
    members = getattr(capsule, 'containers', None)
    if not members or capsule.status != consts.STOPPED:
        return False
    for member in members:
        if not (member.status_detail or '').startswith('exit:'):
            return False
    if not mains_finished(members):
        return False
    return all(member.status != consts.RUNNING
               for member in sidecars_of(capsule))
