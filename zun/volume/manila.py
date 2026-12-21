# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""The few Manila calls an NFS volume needs, on the request's own session.

Raw REST rather than python-manilaclient, deliberately: the dependency would
have to reach every compute node for four calls, and the calls are the easy
kind -- one action endpoint, polled once.

Everything here runs with the request context's token. That is the tenant's
own credential, which is what makes the grant model work: a node can only
manage access to shares of the tenant whose capsule it is placing, because
that is whose token it is holding.
"""

import time

from oslo_log import log as logging

from zun.common import clients
from zun.common import exception
from zun.common.i18n import _
import zun.conf

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

# The oldest microversion that carries everything used here. Access rules and
# their state predate it comfortably.
_API_VERSION = '2.14'


def _session(context):
    return clients.OpenStackClients(context).keystone().session


def _endpoint(context):
    if CONF.manila_client.endpoint_override:
        return CONF.manila_client.endpoint_override.rstrip('/')
    sess = _session(context)
    # The interface and region come from [manila_client], as they do for
    # every other service this code calls: a compute node often reaches only
    # the internal endpoints.
    for service_type in ('sharev2', 'shared-file-system'):
        try:
            ep = sess.get_endpoint(
                service_type=service_type,
                interface=CONF.manila_client.endpoint_type,
                region_name=CONF.manila_client.region_name)
            if ep:
                return ep.rstrip('/')
        except Exception:
            continue
    raise exception.ZunException(_(
        'this deployment has no shared filesystem endpoint'))


class ShareNotFound(exception.ZunException):
    message = _('share %(share)s does not exist')


def _action(context, share_id, body, retries=5):
    """One share action, retried while manila is busy applying rules.

    Two nodes granting themselves access to the same share at the same time is
    the normal case, not a corner: a ReadWriteMany claim exists to be mounted
    from several places at once, and every one of those mounts starts with a
    grant. Manila applies rules one at a time and answers 400 to the second
    request while the first is in flight, so the second asks again rather than
    failing a pod over winning second place in a race.
    """
    sess = _session(context)
    url = '%s/shares/%s/action' % (_endpoint(context), share_id)
    delay = 2
    for attempt in range(retries):
        resp = sess.post(url, json=body, raise_exc=False,
                         headers={'X-OpenStack-Manila-API-Version':
                                  _API_VERSION})
        if resp.status_code < 400:
            return resp
        if resp.status_code == 404 and 'access_list' in body:
            raise ShareNotFound(share=share_id)
        if resp.status_code == 400 and attempt < retries - 1:
            LOG.debug('manila is busy (%(status)s) for %(action)s on '
                      '%(share)s; asking again',
                      {'status': resp.status_code, 'action': list(body)[0],
                       'share': share_id})
            time.sleep(delay)
            delay = min(delay * 2, 15)
            continue
        raise exception.ZunException(_(
            'manila refused %(action)s on share %(share)s: %(status)s %(text)s')
            % {'action': list(body)[0], 'share': share_id,
               'status': resp.status_code, 'text': resp.text[:300]})


def access_rules(context, share_id):
    """The share's access rules, each {'id', 'access_to', 'state', ...}."""
    resp = _action(context, share_id, {'access_list': None})
    return resp.json().get('access_list', [])


def export_paths(context, share_id):
    """The paths the share is exported under."""
    return [location.get('path')
            for location in export_locations(context, share_id)]


def preferred_export(context, share_id):
    """The path to mount the share by, or None when it is exported nowhere.

    The one Manila marks as preferred, and the first it lists without one.
    """
    locations = [location for location in export_locations(context, share_id)
                 if location.get('path')]
    for location in locations:
        if location.get('preferred'):
            return location['path']
    return locations[0]['path'] if locations else None


def export_locations(context, share_id):
    """Where the share is exported, each {'path', 'preferred', ...}."""
    resp = _session(context).get(
        '%s/shares/%s/export_locations' % (_endpoint(context), share_id),
        headers={'X-OpenStack-Manila-API-Version': _API_VERSION},
        raise_exc=False)
    if resp.status_code >= 400:
        raise exception.ZunException(_(
            'manila refused the export locations of share %(share)s: '
            '%(status)s %(text)s')
            % {'share': share_id, 'status': resp.status_code,
               'text': resp.text[:300]})
    return resp.json().get('export_locations', [])


def grant(context, share_id, client_ip, timeout=60, access_level='rw'):
    """Let an address, or a subnet, mount the share; wait until it can.

    A rule already there is not an error: every capsule of a project but
    its first finds one. A rule in error is: it would stay so, and hold up
    the project's every capsule that mounts the share. It is withdrawn and
    asked for again, once.
    """
    for attempt in range(2):
        rule = _rule_for(context, share_id, client_ip)
        if rule is not None and rule.get('state') == 'error' and not attempt:
            LOG.warning('access rule for %(ip)s on share %(share)s is in '
                        'error; asking for it again',
                        {'ip': client_ip, 'share': share_id})
            _revoke_and_wait(context, share_id, client_ip, [rule], timeout)
            rule = None
        if rule is None:
            try:
                _action(context, share_id, {'allow_access': {
                    'access_type': 'ip', 'access_to': client_ip,
                    'access_level': access_level}})
            except exception.ZunException:
                # Another capsule of the project asked first.
                if _rule_for(context, share_id, client_ip) is None:
                    raise
        try:
            _wait_active(context, share_id, client_ip, timeout)
            return
        except RuleInError:
            if attempt:
                raise


# The microversion a certificate is asked of an access rule with.
_CERTIFICATE_API_VERSION = '2.100'


class CertificateRefused(exception.ZunException):
    message = _('manila gave no certificate for access rule %(rule)s: '
                '%(status)s %(text)s')


def grant_certificate_identity(context, share_id, identity, timeout=60):
    """Let who presents a certificate with this identity mount the share.

    Returns the id of the rule, there already or asked for now.

    ⚠️ Nothing is withdrawn here, a rule in error neither: the rule is the
    project's, every VM of the project mounts by it, and it is asked for
    with the token of whoever happened to start one.
    """
    rule = _rule_for(context, share_id, identity)
    if rule is None:
        try:
            _action(context, share_id, {'allow_access': {
                'access_type': 'cert', 'access_to': identity,
                'access_level': 'rw'}})
        except exception.ZunException:
            # Another capsule of the project asked first.
            if _rule_for(context, share_id, identity) is None:
                raise
    _wait_active(context, share_id, identity, timeout)
    return _rule_for(context, share_id, identity)['id']


def issue_certificate(context, rule_id, request_pem):
    """Have the authority sign a client certificate for an access rule.

    Whom the certificate names is the rule's to say: nothing of the request
    counts but its key. Returns {'certificate', 'ca_certificates',
    'expires_at', 'access_to', ...}.
    """
    resp = _session(context).post(
        '%s/share-access-rules/%s/action' % (_endpoint(context), rule_id),
        json={'issue_certificate': {'csr': request_pem}}, raise_exc=False,
        headers={'X-OpenStack-Manila-API-Version':
                 _CERTIFICATE_API_VERSION})
    if resp.status_code != 200:
        raise CertificateRefused(rule=rule_id, status=resp.status_code,
                                 text=resp.text[:300])
    return resp.json()['certificate']


def _rule_for(context, share_id, client_ip):
    for rule in access_rules(context, share_id):
        if rule.get('access_to') == client_ip:
            return rule
    return None


class RuleInError(exception.ZunException):
    message = _('the access rule for %(ip)s on share %(share)s failed')


def shares_of(context, project_id):
    """The ids of a project's shares. Needs an admin's context."""
    resp = _session(context).get(
        '%s/shares?all_tenants=1&project_id=%s' % (_endpoint(context),
                                                   project_id),
        headers={'X-OpenStack-Manila-API-Version': _API_VERSION},
        raise_exc=False)
    if resp.status_code >= 400:
        raise exception.ZunException(_(
            'manila refused the shares of project %(project)s: '
            '%(status)s %(text)s')
            % {'project': project_id, 'status': resp.status_code,
               'text': resp.text[:300]})
    return [share['id'] for share in resp.json().get('shares', [])]


def share_project(context, share_id):
    """The project that owns the share, as the context may see it."""
    resp = _session(context).get(
        '%s/shares/%s' % (_endpoint(context), share_id),
        headers={'X-OpenStack-Manila-API-Version': _API_VERSION},
        raise_exc=False)
    if resp.status_code >= 400:
        raise exception.ZunException(_(
            'manila refused share %(share)s: %(status)s')
            % {'share': share_id, 'status': resp.status_code})
    return resp.json()['share'].get('project_id')


def _wait_active(context, share_id, client_ip, timeout):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for rule in access_rules(context, share_id):
            if rule.get('access_to') != client_ip:
                continue
            state = rule.get('state')
            if state == 'active':
                return
            if state == 'error':
                raise RuleInError(ip=client_ip, share=share_id)
        time.sleep(2)
    raise exception.ZunException(_(
        'the access rule for %(ip)s on share %(share)s did not become '
        'active within %(t)ss')
        % {'ip': client_ip, 'share': share_id, 't': timeout})


def revoke(context, share_id, client_ip, wait=False, timeout=60):
    """Withdraw an address's access. Quiet when there was none.

    wait: return only once the rule is gone, and raise if it does not go.
    For an address somebody else will be given next.
    """
    try:
        rules = access_rules(context, share_id)
    except ShareNotFound:
        # Deleted before the last capsule that had it mounted. Its rules went
        # with it.
        return
    if wait:
        _revoke_and_wait(context, share_id, client_ip, rules, timeout)
        return
    for rule in rules:
        if rule.get('access_to') == client_ip:
            try:
                _action(context, share_id,
                        {'deny_access': {'access_id': rule['id']}})
            except exception.ZunException as e:
                # Best effort: the mount is already gone, and a rule left
                # behind is a smaller wrong than a detach that cannot finish.
                LOG.warning('could not revoke %(ip)s on share %(share)s: '
                            '%(err)s',
                            {'ip': client_ip, 'share': share_id, 'err': e})


def _revoke_and_wait(context, share_id, client_ip, rules, timeout):
    deadline = time.time() + timeout
    asked = set()
    while True:
        rules = [r for r in rules if r.get('access_to') == client_ip]
        if not rules:
            return
        for rule in rules:
            if rule['id'] not in asked:
                _action(context, share_id,
                        {'deny_access': {'access_id': rule['id']}})
                asked.add(rule['id'])
        if time.time() >= deadline:
            raise exception.ZunException(_(
                'the access rule for %(ip)s on share %(share)s did not go '
                'within %(t)ss')
                % {'ip': client_ip, 'share': share_id, 't': timeout})
        time.sleep(1)
        try:
            rules = access_rules(context, share_id)
        except ShareNotFound:
            return
