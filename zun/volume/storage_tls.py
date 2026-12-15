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

"""Client certificates for the VMs that mount NFS exports themselves.

A file server that goes by the address of a client needs one address per
tenant that it can tell apart, which is a port per capsule or a subnet per
project. One that goes by the client certificate (RPC-with-TLS, RFC 9289)
needs neither: the capsules can all come from one address, and each reaches
the exports of the project its certificate names.

Each VM gets a key of its own and a certificate that says which project it
runs for. Both are made here, in memory, and go to the VM with the list of
what it is to mount (see zun.volume.storage_network.register_sandbox); the
Kata agent keeps them in the VM's memory, outside every container.

A certificate runs out, and a VM may outlive it. A connection that stands
is not asked for it again, but the next one is, and a mount that was
refused once does not come back. So the VM is given a new certificate well
before: for the same key, which never leaves it, from the request that was
signed the first time (``renew``). The request is no secret and stays on
the node with the day the certificate runs out.

Who signs is Manila: it knows whose a share is, and signs for an access
rule of type cert only what that rule already lets in (see
zun.volume.manila.issue_certificate). A node that is broken into can ask
for certificates as this service may; it holds no authority's key.

⚠️ For trying things out, the node can sign itself, with the key of an
authority read from a file (``storage_tls_ca_key``). A node that is broken
into can then name any project.
"""

import datetime
import ipaddress

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID
from cryptography.x509.oid import NameOID
from oslo_log import log as logging
from oslo_utils import timeutils

from zun.common import context as zun_context
from zun.common import exception
from zun.compute import reasons
import zun.conf
from zun.volume import manila


CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)


class Refused(Exception):
    """The authority answered, and asking again would change nothing."""


# What Manila answers when asking again would get the same: the request
# or the rule is not what it signs for (400), the caller may not (403), the
# rule is not there for them (404), Manila has no authority (501). Anything
# else may pass: a token that ran out (401), too many requests (429), a
# rule not active yet (409), Manila unwell. ⚠️ Listed this way round on
# purpose: an answer nobody thought of costs a few more tries, not a VM
# that is given up for good.
_NO_FOR_GOOD = (400, 403, 404, 501)

# What the server is told to look for in a certificate, per project.
IDENTITY = 'urn:openstack:project:%s'

# The mount options that make the VM present its certificate.
MOUNT_OPTIONS = ['xprtsec=mtls']

# The keys of a sandbox registration's metadata the Kata runtime hands on.
CA = 'tls.ca'
CERT = 'tls.cert'
KEY = 'tls.key'

# What stays on the node with the registration, and the runtime leaves
# there: the signing request of the VM's key, and when its certificate runs
# out (ISO 8601).
REQUEST = 'zun.tls.request'
EXPIRES = 'zun.tls.expires'
# The access rules a new certificate may be asked by, ids with commas
# between: one for each share the VM mounts. None when signing is done here.
RULES = 'zun.tls.rules'
KEPT = (REQUEST, EXPIRES, RULES)

# Clocks differ; a certificate not yet valid is refused.
BACKDATED = datetime.timedelta(minutes=5)


def _local():
    return bool(CONF.volume.storage_tls_ca_cert and
                CONF.volume.storage_tls_ca_key)


def enabled():
    return CONF.volume.storage_tls or _local()


def access_to(project_id):
    """What an access rule of type cert names the project's VMs by."""
    return 'URI:' + identity(project_id)


def identity(project_id):
    return IDENTITY % project_id


def _read(path):
    with open(path, 'rb') as f:
        return f.read()


def _sign(request, project_id):
    """A certificate for the key of a signing request.

    ⚠️ For trying things out, see above. Nothing of the request is
    believed but the key and the name it gives the VM: which project the
    certificate names is for the signer to say.
    """
    if not request.is_signature_valid:
        raise ValueError('the signing request is not signed by its key')
    ca = x509.load_pem_x509_certificate(
        _read(CONF.volume.storage_tls_ca_cert))
    ca_key = serialization.load_pem_private_key(
        _read(CONF.volume.storage_tls_ca_key), password=None)
    now = timeutils.utcnow(with_timezone=True)
    return (
        x509.CertificateBuilder()
        .subject_name(request.subject)
        .issuer_name(ca.subject)
        .public_key(request.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - BACKDATED)
        .not_valid_after(now + datetime.timedelta(
            days=CONF.volume.storage_tls_cert_days))
        # The identity: the server takes the first URI, and nothing else.
        .add_extension(x509.SubjectAlternativeName([
            x509.UniformResourceIdentifier(identity(project_id))]),
            critical=False)
        # It can prove who a client is, and nothing more: not sign, not
        # stand for a server.
        .add_extension(x509.BasicConstraints(ca=False, path_length=None),
                       critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False,
            key_encipherment=False, data_encipherment=False,
            key_agreement=False, key_cert_sign=False, crl_sign=False,
            encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage(
            [ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256()))


def _pem(what):
    return what.public_bytes(serialization.Encoding.PEM).decode()


def _expires(cert):
    return cert.not_valid_after_utc.isoformat()


def _signed(context, project_id, request, rules):
    """Have the request signed. Returns the certificate and, if the signer
    said, whom to believe to be the server.

    ⚠️ What comes back is checked to be for the request's key, to name the
    project and no other, and to be good for longer than a renewal is due
    in. The VM would present anything it is given, be refused, and lose its
    mounts for good.
    """
    server_ca = None
    if _local():
        cert = _sign(request, project_id)
    else:
        answer = None
        failures = []
        # Any of the project's rules will do: one may be gone with its
        # share while the VM still runs.
        for rule in rules:
            try:
                answer = manila.issue_certificate(context, rule,
                                                  _pem(request))
                break
            except Exception as e:
                failures.append(e)
        if answer is None:
            if not failures:
                raise Refused('there is no access rule to ask a '
                              'certificate by')
            # One that may yet answer otherwise is reason to ask again.
            for failure in failures:
                if not (isinstance(failure, manila.CertificateRefused) and
                        failure.kwargs.get('status') in _NO_FOR_GOOD):
                    raise failure
            raise Refused(str(failures[-1]))
        cert = x509.load_pem_x509_certificate(
            answer['certificate'].encode())
        server_ca = answer.get('ca_certificates')
    encoded = (serialization.Encoding.DER,
               serialization.PublicFormat.SubjectPublicKeyInfo)
    if (cert.public_key().public_bytes(*encoded) !=
            request.public_key().public_bytes(*encoded)):
        raise Refused('the certificate is for another key')
    try:
        names = cert.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value.get_values_for_type(
                x509.UniformResourceIdentifier)
    except x509.ExtensionNotFound:
        names = []
    if names != [identity(project_id)]:
        raise Refused('the certificate names %s, not the project' % names)
    if due(_expires(cert)):
        raise Refused('the certificate runs out %s, before the next '
                      'would be due' % _expires(cert))
    return cert, server_ca


def issue(context, project_id, capsule_uuid, share_ids=()):
    """A new key and a certificate for one VM of the project.

    context: of who starts the VM. The shares it mounts are let to the
    project's identity with it, unless signing is done here.

    Returns the metadata for its sandbox registration.

    Raises VolumeNotPrepared, with one of two sentences for the tenant
    and whoever starts VMs for them: see zun.compute.reasons. Why is in
    the log, with addresses the tenant is not to read.
    """
    try:
        return _issue(context, project_id, capsule_uuid, share_ids)
    except exception.VolumeNotPrepared:
        raise
    except Refused as e:
        LOG.error('No storage certificate for capsule %(uuid)s: %(err)s',
                  {'uuid': capsule_uuid, 'err': e})
        raise exception.VolumeNotPrepared(reasons.CERTIFICATE_REFUSED)
    except Exception as e:
        # A warning: whether this is news is the caller's to say. A sweep
        # retrying a capsule whose share is gone gets here every time.
        LOG.warning('No storage certificate for capsule %(uuid)s yet: '
                    '%(err)s', {'uuid': capsule_uuid, 'err': e})
        raise exception.VolumeNotPrepared(reasons.CERTIFICATE_NOT_OBTAINED)


def _issue(context, project_id, capsule_uuid, share_ids):
    rules = []
    if not _local():
        rules = [manila.grant_certificate_identity(
            context, share_id, access_to(project_id))
            for share_id in sorted(share_ids)]
    key = ec.generate_private_key(ec.SECP256R1())
    request = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, capsule_uuid)]))
        .sign(key, hashes.SHA256()))
    cert, server_ca = _signed(context, project_id, request, rules)
    if not server_ca:
        path = (CONF.volume.storage_tls_server_ca or
                CONF.volume.storage_tls_ca_cert)
        if not path:
            raise Refused('neither Manila nor storage_tls_server_ca says '
                          'whom a VM is to believe to be the file server')
        server_ca = _read(path).decode()
    metadata = {
        CA: server_ca,
        CERT: _pem(cert),
        KEY: key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode(),
        REQUEST: _pem(request),
        EXPIRES: _expires(cert),
    }
    if rules:
        metadata[RULES] = ','.join(rules)
    return metadata


def remaining(expires):
    """How long the certificate that runs out then is still good for."""
    return (datetime.datetime.fromisoformat(expires) -
            timeutils.utcnow(with_timezone=True))


def due(expires):
    return remaining(expires) < datetime.timedelta(
        days=CONF.volume.storage_tls_renew_days)


def renew(project_id, request_pem, rules=''):
    """A new certificate for the key a VM has.

    Asked with this service's own credentials: nobody is there whose token
    it could be. Returns the certificate and when it runs out.
    """
    request = x509.load_pem_x509_csr(request_pem.encode())
    cert, _server_ca = _signed(
        zun_context.get_admin_context(), project_id, request,
        [rule for rule in (rules or '').split(',') if rule])
    return _pem(cert), _expires(cert)


def server_name(address):
    """What the server's certificate has to name: the VM asks for this."""
    return str(ipaddress.ip_address(address))
