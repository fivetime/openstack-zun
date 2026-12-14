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

⚠️ Prototype: the CA key is read from a file on the compute node. A node
that is broken into can then name any project. It belongs with a signing
service the nodes ask.
"""

import datetime
import ipaddress

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID
from cryptography.x509.oid import NameOID
from oslo_utils import timeutils

import zun.conf

CONF = zun.conf.CONF

# What the server is told to look for in a certificate, per project.
IDENTITY = 'urn:openstack:project:%s'

# The mount options that make the VM present its certificate.
MOUNT_OPTIONS = ['xprtsec=mtls']

# The keys of a sandbox registration's metadata the Kata runtime hands on.
CA = 'tls.ca'
CERT = 'tls.cert'
KEY = 'tls.key'

# Clocks differ; a certificate not yet valid is refused.
BACKDATED = datetime.timedelta(minutes=5)


def enabled():
    return bool(CONF.volume.storage_tls_ca_cert and
                CONF.volume.storage_tls_ca_key)


def identity(project_id):
    return IDENTITY % project_id


def _read(path):
    with open(path, 'rb') as f:
        return f.read()


def issue(project_id, capsule_uuid):
    """A new key and a certificate for one VM of the project.

    Returns the metadata for its sandbox registration.
    """
    ca_pem = _read(CONF.volume.storage_tls_ca_cert)
    ca = x509.load_pem_x509_certificate(ca_pem)
    ca_key = serialization.load_pem_private_key(
        _read(CONF.volume.storage_tls_ca_key), password=None)
    key = ec.generate_private_key(ec.SECP256R1())
    now = timeutils.utcnow(with_timezone=True)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, capsule_uuid)]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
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
    server_ca = CONF.volume.storage_tls_server_ca
    return {
        CA: (_read(server_ca) if server_ca else ca_pem).decode(),
        CERT: cert.public_bytes(serialization.Encoding.PEM).decode(),
        KEY: key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode(),
    }


def server_name(address):
    """What the server's certificate has to name: the VM asks for this."""
    return str(ipaddress.ip_address(address))
