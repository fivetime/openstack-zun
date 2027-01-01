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

"""What a tenant may read about a failure.

A runtime's error names this node's resolver, paths and internal API, and on
kata a whole backtrace. Measured on a production create: the image-pull error
a tenant was shown named the node's DNS address. Whatever is matched below only
chooses among sentences written here, so nothing of the error itself is passed
on; the log keeps it.
"""

import re

from zun.common import exception
from zun.common.i18n import _

NOT_CREATED = _('The container could not be created')
NOT_STARTED = _('The container could not be started')
NOT_DELETED = _('The container could not be deleted')
NOT_REBUILT = _('The container could not be rebuilt')
# Of one whose host failed, when making it on another was given up. No host
# is named and nothing of the platform: its owner reads this.
NOT_MOVED = _('Its host failed and it could not be started on another')
VOLUME_NOT_ATTACHED = _('A volume of the container could not be attached')
VOLUME_NOT_GIVEN = _('A volume could not be given to the container as it '
                     'started; it may work when tried again')
NO_ROOM = _('The node chosen for this container did not have enough room')
# ⚠️ kubezun reads these two: "failed to start sandbox" is worth trying again
# and "no runtime for" is not (pkg/zun/status.go, SandboxFailed). They are the
# runtime's own words on purpose, so a kubezun that matches those still works.
SANDBOX_NOT_STARTED = _('The runtime failed to start sandbox for this '
                        'container')
# ⚠️ And this one, which is worth trying again as well.
EXPORT_NOT_MOUNTED = _('The NFS export could not be mounted')
# ⚠️ These two are told apart word for word as well. The first is worth
# trying again: the authority did not answer, or not yet. The second is
# not: it answered, and no.
CERTIFICATE_NOT_OBTAINED = _('The certificate for a shared volume could not '
                             'be obtained')
CERTIFICATE_REFUSED = _('The certificate for a shared volume was refused')
# Not worth trying again either: the share is where it is.
SHARE_TAKES_NO_CERTIFICATE = _('A shared volume is on a file server that '
                               'containers cannot mount from')
NO_RUNTIME = _('This node has no runtime for this container')
IMAGE_NOT_PULLED = _('The image could not be pulled')
IMAGE_NAME_INVALID = _('The name of the image is not a valid one')
IMAGE_NOT_FOUND = _('The image could not be pulled: it was not found')
IMAGE_DENIED = _('The image could not be pulled: access was denied')
REGISTRY_UNREACHABLE = _('The image could not be pulled: its registry could '
                         'not be reached')
# Worth trying again: the node had the image and lost it before the
# container was made of it, which the next attempt pulls anew.
IMAGE_GONE = _('The image was removed from the node before the container '
               'could be created from it; create the container again')
COMMAND_NOT_FOUND = _("The container's command was not found in its image")
COMMAND_DENIED = _("The container's command could not be run: permission "
                   "denied")
MOUNT_PATH_INVALID = _('The path a volume is to be mounted at is not valid: '
                       'it has to be an absolute path in the container, and '
                       'not its root')
USER_NOT_FOUND = _('The user the container is to run as was not found in its '
                   'image')
GROUP_NOT_FOUND = _('The group the container is to run as was not found in '
                    'its image')
NO_COMMAND = _('No command was given for the container, and its image has '
               'none')
NOT_A_DIRECTORY = _('The working directory of the container, or a path '
                    'something is mounted at, is a file in its image')
ADDRESS_NOT_IN_NETWORK = _('The IP address asked for is not one of the '
                           'network')
ADDRESS_IN_USE = _('The IP address asked for is already in use')
NO_ADDRESS_LEFT = _('The network has no IP address left')

# Written to be read by the owner of the container. A bare ZunException is
# not: it is what this code raises for its operators, with paths in it.
_WRITTEN_FOR_THE_TENANT = (exception.VolumeNotPrepared,
                           exception.InitContainerFailed,
                           exception.PostStartHookFailed,
                           exception.CapsuleCreateAbandoned,
                           exception.ImagePullRefused)

_NO_RUNTIME = re.compile(r'no runtime for')
_IMAGE_GONE = re.compile(r'no such image', re.I)
# What the Kata agent of this fork says of a share it could not mount as the
# VM started. Read before _SANDBOX, whose words it comes wrapped in.
_EXPORT = re.compile(r'could not mount the NFS export')
# The runtime's, of a block volume it could not plug into the VM of a
# container that was being made: the volume was attached to the node, and
# was slow or busy when the VM was to take it.
# Or one it is still taking: a try before timed out, and the hypervisor
# has not said how that went (kata-containers, volume_update_pending).
_VOLUME_INTO_VM = re.compile(r'handle direct volume.{0,2000}?'
                             r'(hotplug block device|failed to add device)'
                             r'|volume_update_pending',
                             re.S)
_SANDBOX = re.compile(r'failed to start sandbox'
                      r'|failed to setup network for sandbox')
_PULL = re.compile(r'failed to pull|error on pulling image|pull access denied'
                   r'|manifest unknown', re.I)
_DENIED = re.compile(r'denied|unauthori[sz]ed|forbidden', re.I)
_UNREACHABLE = re.compile(r'no such host|connection refused|timeout'
                          r'|network is unreachable', re.I)
_NOT_FOUND = re.compile(r'not found|manifest unknown', re.I)
# The quotes come with backslashes from a runtime that quotes another.
_EXEC = r'exec: \\*"[^"]*":.*'
_COMMAND_MISSING = re.compile(
    _EXEC + r'(no such file|executable file not found)'
    r'|the file \S+ was not found|executable file not found', re.I)
_MOUNT_PATH = re.compile(r'invalid mount (config|path)'
                         r'|invalid volume spec(ification)?', re.I)
_COMMAND_DENIED = re.compile(_EXEC + r'permission denied', re.I)
_USER_MISSING = re.compile(r'no users found|unable to find user\b')
_GROUP_MISSING = re.compile(r'no groups found|unable to find group\b')
# The second is the agent's, of a program with no name.
_NO_COMMAND = re.compile(r'no command specified|the file  was not found', re.I)
# The agent's, only of the container it was making: the same two errors come
# of the node's own files and routes, which are none of the tenant's doing.
_NOT_A_DIRECTORY = re.compile(
    r'agent create container.{0,200}?(File exists \(os error 17\)'
    r'|Not a directory \(os error 20\))'
    r'|Cannot mkdir: \S+ is not a directory', re.S)
# Neutron's.
_ADDRESS_OUTSIDE = re.compile(r'is not a valid IP for (any of the subnets|the '
                              r'specified subnet)')
_ADDRESS_TAKEN = re.compile(r'IP address \S+ already allocated in subnet')
_NO_ADDRESS = re.compile(r'No more IP addresses available')

_WHAT_WAS_ASKED_FOR = (
    (_USER_MISSING, USER_NOT_FOUND),
    (_GROUP_MISSING, GROUP_NOT_FOUND),
    (_NO_COMMAND, NO_COMMAND),
    (_NOT_A_DIRECTORY, NOT_A_DIRECTORY),
    (_ADDRESS_OUTSIDE, ADDRESS_NOT_IN_NETWORK),
    (_ADDRESS_TAKEN, ADDRESS_IN_USE),
    (_NO_ADDRESS, NO_ADDRESS_LEFT),
)


def will_not_mend():
    """The reasons no further try changes, on this host or another.

    What was asked for cannot be had: an image that is not there or not
    for this caller, a command or user its image has not, a share whose
    file server said no. Everything else -- a registry out of reach, a
    volume that would not attach, a sandbox that did not start -- may be
    otherwise the next time.
    """
    return frozenset((
        IMAGE_NAME_INVALID, IMAGE_NOT_FOUND, IMAGE_DENIED,
        COMMAND_NOT_FOUND, COMMAND_DENIED, MOUNT_PATH_INVALID,
        USER_NOT_FOUND, GROUP_NOT_FOUND, NO_COMMAND,
        CERTIFICATE_REFUSED, SHARE_TAKES_NO_CERTIFICATE))


def of_the_asking(error):
    """Whether this failure is of what was asked for, and not of the node.

    A user or a command its image has not, a group named where only a
    number can be given: the caller is told, and the node's log need not
    carry a stack for it as it does for what may be its own fault.
    """
    return (isinstance(error, exception.Invalid) or
            for_tenant(error, None) in will_not_mend())


def _of_a_pull(text):
    if _DENIED.search(text):
        return IMAGE_DENIED
    if _UNREACHABLE.search(text):
        return REGISTRY_UNREACHABLE
    if _NOT_FOUND.search(text):
        return IMAGE_NOT_FOUND
    return IMAGE_NOT_PULLED


def for_tenant(error, fallback):
    """The reason to record for this error, or the fallback when none fits."""
    if isinstance(error, _WRITTEN_FOR_THE_TENANT):
        return str(error)
    if isinstance(error, exception.ResourcesUnavailable):
        return NO_ROOM
    if isinstance(error, exception.ImageNotFound):
        return IMAGE_NOT_FOUND
    text = str(error)
    # In this order: a runtime nothing offers is also reported as a sandbox
    # that failed to start, and only that one is not worth trying again.
    if _NO_RUNTIME.search(text):
        return NO_RUNTIME
    if _EXPORT.search(text):
        return EXPORT_NOT_MOUNTED
    if _VOLUME_INTO_VM.search(text):
        return VOLUME_NOT_GIVEN
    if _SANDBOX.search(text):
        return SANDBOX_NOT_STARTED
    if _PULL.search(text):
        return _of_a_pull(text)
    if _IMAGE_GONE.search(text):
        return IMAGE_GONE
    if _COMMAND_MISSING.search(text):
        return COMMAND_NOT_FOUND
    if _COMMAND_DENIED.search(text):
        return COMMAND_DENIED
    if _MOUNT_PATH.search(text):
        return MOUNT_PATH_INVALID
    for pattern, reason in _WHAT_WAS_ASKED_FOR:
        if pattern.search(text):
            return reason
    # Refusals answered to the API as well, about what was asked for.
    if isinstance(error, exception.Invalid):
        return text
    return fallback


def failed_on(error, name):
    """Mark an error as one container's, by name, and give it back.

    A capsule's reason is one sentence for the whole of it. Which of its
    containers a failure was about is known only where that container was
    being made, and is carried from there by the error itself to whoever
    writes the capsule down as failed.
    """
    try:
        error.zun_failed_container = name
    except Exception:
        # An error that takes no attribute names none, which is always
        # allowed: it is never a guess.
        pass
    return error


def failed_container_of(error):
    """The name failed_on put on an error, or None."""
    return getattr(error, 'zun_failed_container', None)
