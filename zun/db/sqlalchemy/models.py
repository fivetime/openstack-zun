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

"""
SQLAlchemy models for container service
"""

from oslo_db.sqlalchemy import models
from oslo_serialization import jsonutils as json
from oslo_utils import timeutils
from sqlalchemy import BigInteger
from sqlalchemy import Boolean
from sqlalchemy import Column
from sqlalchemy import DateTime
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy import Float
from sqlalchemy import ForeignKey
from sqlalchemy import Index
from sqlalchemy import Integer
from sqlalchemy import orm
from sqlalchemy import schema
from sqlalchemy import sql
from sqlalchemy import String
from sqlalchemy import Text
from sqlalchemy.types import TypeDecorator, TEXT
from urllib import parse as urlparse

from zun.common import consts
import zun.conf


def MediumText():
    return Text().with_variant(MEDIUMTEXT(), 'mysql')


def table_args():
    engine_name = urlparse.urlparse(zun.conf.CONF.database.connection).scheme
    if engine_name == 'mysql':
        return {'mysql_engine': zun.conf.CONF.database.mysql_engine,
                'mysql_charset': "utf8"}
    return None


class JsonEncodedType(TypeDecorator):
    """Abstract base type serialized as json-encoded string in db."""
    type = None
    impl = TEXT

    def process_bind_param(self, value, dialect):
        if value is None:
            # Save default value according to current type to keep the
            # interface the consistent.
            value = self.type()
        elif not isinstance(value, self.type):
            raise TypeError(_("%s supposes to store %s objects, but %s given")
                            % (self.__class__.__name__,
                               self.type.__name__,
                               type(value).__name__))
        serialized_value = json.dumps(value)
        return serialized_value

    def process_result_value(self, value, dialect):
        if value is not None:
            value = json.loads(value)
        return value


class JSONEncodedDict(JsonEncodedType):
    """Represents dict serialized as json-encoded string in db."""
    type = dict


class JSONEncodedList(JsonEncodedType):
    """Represents list serialized as json-encoded string in db."""
    type = list


class ZunBase(models.TimestampMixin,
              models.ModelBase):

    metadata = None

    def as_dict(self):
        d = {}
        for c in self.__table__.columns:
            d[c.name] = self[c.name]
        return d


Base = orm.declarative_base(cls=ZunBase)


class ZunService(Base):
    """Represents health status of various zun services"""
    __tablename__ = 'zun_service'
    __table_args__ = (
        schema.UniqueConstraint("host", "binary",
                                name="uniq_zun_service0host0binary"),
        table_args()
    )

    id = Column(Integer, primary_key=True)
    host = Column(String(255))
    binary = Column(String(255))
    disabled = Column(Boolean, default=False)
    disabled_reason = Column(String(255))
    last_seen_up = Column(DateTime, nullable=True)
    forced_down = Column(Boolean, default=False)
    #: Since when the host has been forced down and not heard from, by the
    #: clock of the database. Any heartbeat empties it, and then what
    #: forced_down says is no proof any more that the host is off.
    fenced_at = Column(DateTime, nullable=True)
    #: Whether the host, since it last started, has found itself holding
    #: nothing but what the records put on it. False from its first
    #: heartbeat after a start until a sweep has removed everything else,
    #: and false again whenever it is forced down.
    cleaned = Column(Boolean, nullable=False, default=False,
                     server_default=sql.false())
    report_count = Column(Integer, nullable=False, default=0)
    # The seconds between two heartbeats, as the service runs. Null for
    # one that has not said.
    heartbeat_interval = Column(Integer, nullable=True)
    availability_zone = Column(String(255), nullable=True)


class ContainerMove(Base):
    """A container or capsule taken from a host that lost power to another.

    Kept after the object itself is gone: what the host it left still
    holds of it is removed by this record, when that host is back.
    """

    __tablename__ = 'container_move'
    __table_args__ = (
        schema.UniqueConstraint('uuid', name='uniq_container_move0uuid'),
        schema.UniqueConstraint('under_way',
                                name='uniq_container_move0under_way'),
        Index('container_move_source_host_idx', 'source_host',
              'source_cleaned'),
        Index('container_move_resource_uuid_idx', 'resource_uuid'),
        table_args()
    )

    id = Column(Integer, primary_key=True, nullable=False)
    uuid = Column(String(36), nullable=False)
    resource_uuid = Column(String(36), nullable=False)
    resource_type = Column(String(16), nullable=False)
    project_id = Column(String(255), nullable=True)
    source_host = Column(String(255), nullable=False)
    source_container_id = Column(String(255), nullable=True)
    dest_host = Column(String(255), nullable=True)
    status = Column(String(20), nullable=False)
    reason = Column(String(64), nullable=True)
    detail = Column(String(255), nullable=True)
    finished_at = Column(DateTime, nullable=True)
    source_cleaned = Column(Boolean, nullable=False, default=False,
                            server_default=sql.false())
    #: The object's uuid while the move is under way, empty once ended.
    under_way = Column(String(36), nullable=True)
    #: What the host it was from had connected of its volumes: let go in
    #: Cinder by the move, on the host only by the host, when it is back.
    source_volumes = Column(JSONEncodedList, nullable=True)


class Container(Base):
    """Represents a container."""

    __tablename__ = 'container'
    __table_args__ = (
        schema.UniqueConstraint('uuid', name='uniq_container0uuid'),
        schema.UniqueConstraint(
            'project_id', 'client_token',
            name='uniq_container0project_id0client_token'),
        table_args()
    )
    id = Column(Integer, primary_key=True)
    project_id = Column(String(255))
    user_id = Column(String(255))
    uuid = Column(String(36))
    # What its maker calls it; one of each in a project.
    client_token = Column(String(255))
    # What a capsule's template called this member; Zun names it itself.
    given_name = Column(String(255))
    # The seconds a capsule's containers are given to stop by themselves.
    grace_period = Column(Integer)
    # The member a capsule failed on, by the name its template gave.
    failed_container = Column(String(255))
    # A capsule's marks for its own addresses: {mark: podIP or podIPs}.
    address_placeholders = Column(JSONEncodedDict)
    container_id = Column(String(36))
    name = Column(String(255))
    image = Column(String(255))
    cpu = Column(Float)
    cpu_policy = Column(String(255), default='shared')
    cpuset = Column(JSONEncodedDict, nullable=True)
    command = Column(JSONEncodedList)
    memory = Column(String(255))
    status = Column(String(20))
    status_reason = Column(Text, nullable=True)
    task_state = Column(String(20))
    environment = Column(JSONEncodedDict)
    workdir = Column(String(255))
    ports = Column(JSONEncodedList)
    hostname = Column(String(63))
    labels = Column(JSONEncodedDict)
    addresses = Column(JSONEncodedDict)
    image_pull_policy = Column(Text, nullable=True)
    host = Column(String(255))
    restart_policy = Column(JSONEncodedDict)
    status_detail = Column(String(50))
    interactive = Column(Boolean, default=False)
    tty = Column(Boolean, default=False)
    image_driver = Column(String(255))
    websocket_url = Column(String(255))
    websocket_token = Column(String(255))
    logs_url = Column(String(255))
    logs_token = Column(String(255))
    security_groups = Column(JSONEncodedList)
    auto_remove = Column(Boolean, default=False)
    runtime = Column(String(32))
    disk = Column(Integer, default=0)
    auto_heal = Column(Boolean, default=False)
    # Flavor-driven per-container limits the BSS passes through the API.
    # All nullable: absent means "operator default / runtime default".
    pids_limit = Column(Integer, nullable=True)
    swap = Column(Integer, nullable=True)              # MB, -1 = unlimited
    # What the container's process returned. docker reports it and callers
    # script against it; without it `docker run false` looks like success.
    exit_code = Column(Integer, nullable=True)
    health = Column(String(16), nullable=True)
    # What the runtime did by itself, which nobody asked for and so no
    # operation records: how often it started the process again, whether
    # the process last ended for want of memory (null where the runtime
    # cannot tell), and when it last ended.
    restart_count = Column(Integer, nullable=True)
    oom_killed = Column(Boolean, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    # What the runtime's healthcheck last found, check by check: the
    # verdict above says how it stands, these say why. The last five, as
    # docker keeps them, and how many in a row have failed.
    health_log = Column(JSONEncodedList, nullable=True)
    failing_streak = Column(Integer, nullable=True)
    # Counts the changes a notification reports, under the row's lock, so
    # two of them can be put in order whatever order they arrive in.
    sequence = Column(Integer, nullable=True)
    # Which user the container's process runs as, as docker writes it:
    # `uid`, `uid:gid`, `name` or `name:group`.
    user = Column(String(255), nullable=True)
    # Resolvers and search domains for the container. Not merely a
    # convenience: a container that inherits the host's resolver has its
    # queries forwarded from the host's namespace, where the tenant's
    # network -- and so its DNS records -- cannot be reached.
    dns = Column(JSONEncodedList, nullable=True)
    dns_search = Column(JSONEncodedList, nullable=True)
    # API 1.53: create-time options docker has (migration e1f2a3b4c5d6).
    dns_options = Column(JSONEncodedList, nullable=True)
    extra_hosts = Column(JSONEncodedList, nullable=True)
    ulimits = Column(JSONEncodedList, nullable=True)
    shm_size = Column(Integer, nullable=True)            # MiB
    read_only = Column(Boolean, nullable=True)           # the rootfs
    init = Column(Boolean, nullable=True)
    group_add = Column(JSONEncodedList, nullable=True)
    oom_score_adj = Column(Integer, nullable=True)
    tmpfs = Column(JSONEncodedDict, nullable=True)       # path -> options
    blkio_weight = Column(Integer, nullable=True)      # 10..1000 relative
    device_read_bps = Column(BigInteger, nullable=True)   # bytes/s on rootfs dev
    device_write_bps = Column(BigInteger, nullable=True)
    device_read_iops = Column(Integer, nullable=True)
    device_write_iops = Column(Integer, nullable=True)
    capsule_id = Column(Integer,
                        ForeignKey('container.id', ondelete='CASCADE'))
    started_at = Column(DateTime)
    privileged = Column(Boolean, default=False)
    healthcheck = Column(JSONEncodedDict)
    exposed_ports = Column(JSONEncodedDict)
    registry_id = Column(Integer,
                         ForeignKey('registry.id'),
                         nullable=True)
    container_type = Column(Integer, index=True,
                            default=consts.TYPE_CONTAINER,
                            server_default=str(consts.TYPE_CONTAINER))
    annotations = Column(MediumText())
    cni_metadata = Column(MediumText())
    entrypoint = Column(JSONEncodedList)


class VolumeMapping(Base):
    """Represents a volume mapping."""

    __tablename__ = 'volume_mapping'
    __table_args__ = (
        schema.UniqueConstraint('uuid', name='uniq_volume0uuid'),
        table_args()
    )
    uuid = Column(String(36), nullable=False)
    id = Column(Integer, primary_key=True, nullable=False)
    project_id = Column(String(255), nullable=True)
    user_id = Column(String(255), nullable=True)
    volume_id = Column(Integer,
                       ForeignKey('volume.id', ondelete="CASCADE"),
                       nullable=False)
    container_path = Column(String(255), nullable=True)
    # Per-volume io ceilings for this attachment. They live on the mapping,
    # not on the volume: the same volume attached to a different container
    # under a different flavor gets that flavor's ceilings.
    read_bps = Column(BigInteger, nullable=True)
    write_bps = Column(BigInteger, nullable=True)
    read_iops = Column(Integer, nullable=True)
    write_iops = Column(Integer, nullable=True)
    read_only = Column(Boolean, nullable=True)
    # API 1.73: what of the volume is mounted (migration b5c7d9e1f3a6).
    sub_path = Column(String(1024), nullable=True)
    # API 1.54: a contents file's mode and owner (migration f2a3b4c5d6e7).
    file_mode = Column(Integer, nullable=True)
    file_uid = Column(BigInteger, nullable=True)
    file_gid = Column(BigInteger, nullable=True)
    # Not a foreign key (migration a3d7c9e1f5b2): a mapping whose volume
    # could not be disconnected outlives its container, until it is.
    container_uuid = Column(String(36))
    container = orm.relationship(
        Container,
        backref=orm.backref('volume'),
        foreign_keys=container_uuid,
        primaryjoin='and_(VolumeMapping.container_uuid==Container.uuid)')


class Volume(Base):
    """Represents a volume."""

    __tablename__ = 'volume'
    __table_args__ = (
        schema.UniqueConstraint('uuid', name='uniq_volume0uuid'),
        table_args()
    )
    uuid = Column(String(36), nullable=False)
    id = Column(Integer, primary_key=True, nullable=False)
    project_id = Column(String(255), nullable=True)
    user_id = Column(String(255), nullable=True)
    cinder_volume_id = Column(String(36), nullable=True)
    volume_provider = Column(String(36), nullable=False)
    connection_info = Column(MediumText())
    host = Column(String(255), nullable=True)
    auto_remove = Column(Boolean, default=False)
    contents = Column(MediumText())


class ExecInstance(Base):
    """Represents an exec instance."""

    __tablename__ = 'exec_instance'
    __table_args__ = (
        schema.UniqueConstraint(
            'container_id', 'exec_id',
            name='uniq_exec_instance0container_id_exec_id'),
        table_args()
    )
    id = Column(Integer, primary_key=True, nullable=False)
    container_id = Column(Integer,
                          ForeignKey('container.id', ondelete="CASCADE"),
                          nullable=False)
    exec_id = Column(String(255), nullable=False)
    token = Column(String(255), nullable=True)
    url = Column(String(255), nullable=True)
    container = orm.relationship(
        Container,
        backref=orm.backref('exec_instances'),
        foreign_keys=container_id,
        primaryjoin='and_(ExecInstance.container_id==Container.id)')


class Image(Base):
    """Represents an image. """

    __tablename__ = 'image'
    __table_args__ = (
        schema.UniqueConstraint(
            'repo', 'tag', 'host', name='uniq_image0repotaghost'),
        table_args()
    )
    id = Column(Integer, primary_key=True)
    project_id = Column(String(255))
    user_id = Column(String(255))
    uuid = Column(String(36))
    image_id = Column(String(255))
    repo = Column(String(255))
    tag = Column(String(255))
    size = Column(String(255))
    host = Column(String(255))


class ResourceProvider(Base):
    """Represents an resource provider. """

    __tablename__ = 'resource_provider'
    __table_args__ = (
        schema.UniqueConstraint('uuid', name='uniq_resource_provider0uuid'),
        table_args()
    )
    id = Column(Integer, primary_key=True, nullable=False)
    uuid = Column(String(36), nullable=False)
    name = Column(String(255), nullable=False)
    root_provider = Column(String(36), nullable=False)
    parent_provider = Column(String(36), nullable=True)
    can_host = Column(Integer, default=0)


class ResourceClass(Base):
    """Represents an resource class. """

    __tablename__ = 'resource_class'
    __table_args__ = (
        schema.UniqueConstraint('uuid', name='uniq_resource_class0uuid'),
        table_args()
    )
    id = Column(Integer, primary_key=True, nullable=False)
    uuid = Column(String(36), nullable=False)
    name = Column(String(255), nullable=False)


class Inventory(Base):
    """Represents an inventory. """

    __tablename__ = 'inventory'
    __table_args__ = (
        Index('inventory_resource_provider_id_idx',
              'resource_provider_id'),
        Index('inventory_resource_class_id_idx',
              'resource_class_id'),
        Index('inventory_resource_provider_resource_class_idx',
              'resource_provider_id', 'resource_class_id'),
        schema.UniqueConstraint(
            'resource_provider_id', 'resource_class_id',
            name='uniq_inventory0resource_provider_resource_class'),
        table_args()
    )
    id = Column(Integer, primary_key=True, nullable=False)
    resource_provider_id = Column(Integer, nullable=False)
    resource_class_id = Column(Integer, nullable=False)
    total = Column(Integer, nullable=False)
    reserved = Column(Integer, nullable=False)
    min_unit = Column(Integer, nullable=False)
    max_unit = Column(Integer, nullable=False)
    step_size = Column(Integer, nullable=False)
    allocation_ratio = Column(Float, nullable=False)
    is_nested = Column(Integer, nullable=False)
    blob = Column(JSONEncodedList)
    resource_provider = orm.relationship(
        "ResourceProvider",
        primaryjoin=('and_(Inventory.resource_provider_id == '
                     'ResourceProvider.id)'),
        foreign_keys=resource_provider_id)


class Allocation(Base):
    """Represents an allocation. """

    __tablename__ = 'allocation'
    __table_args__ = (
        Index('allocation_resource_provider_class_used_idx',
              'resource_provider_id', 'resource_class_id', 'used'),
        Index('allocation_resource_class_id_idx', 'resource_class_id'),
        Index('allocation_consumer_id_idx', 'consumer_id'),
        table_args()
    )
    id = Column(Integer, primary_key=True, nullable=False)
    resource_provider_id = Column(Integer, nullable=False)
    resource_class_id = Column(Integer, nullable=False)
    consumer_id = Column(String(36), nullable=False)
    used = Column(Integer, nullable=False)
    is_nested = Column(Integer, nullable=False)
    blob = Column(JSONEncodedList)
    resource_provider = orm.relationship(
        "ResourceProvider",
        primaryjoin=('and_(Allocation.resource_provider_id == '
                     'ResourceProvider.id)'),
        foreign_keys=resource_provider_id)


class ComputeNode(Base):
    """Represents a compute node. """

    __tablename__ = 'compute_node'
    __table_args__ = (
        schema.UniqueConstraint('rp_uuid', name='uniq_compute_node0rp_uuid'),
        table_args()
    )
    uuid = Column(String(36), primary_key=True, nullable=False)
    rp_uuid = Column(String(36), nullable=False)
    hostname = Column(String(255), nullable=False)
    numa_topology = Column(JSONEncodedDict, nullable=True)
    mem_total = Column(Integer, nullable=False, default=0)
    mem_free = Column(Integer, nullable=False, default=0)
    mem_available = Column(Integer, nullable=False, default=0)
    mem_used = Column(Integer, nullable=False, default=0)
    total_containers = Column(Integer, nullable=False, default=0)
    running_containers = Column(Integer, nullable=False, default=0)
    paused_containers = Column(Integer, nullable=False, default=0)
    stopped_containers = Column(Integer, nullable=False, default=0)
    cpus = Column(Integer, nullable=False, default=0)
    cpu_used = Column(Float, nullable=False, default=0.0)
    architecture = Column(String(32), nullable=True)
    os_type = Column(String(32), nullable=True)
    os = Column(String(64), nullable=True)
    kernel_version = Column(String(128), nullable=True)
    labels = Column(JSONEncodedDict)
    # Json string PCI Stats
    # '[{"vendor_id":"8086", "product_id":"1234", "count":3 }, ...]'
    pci_stats = Column(Text)
    disk_total = Column(Integer, nullable=False, default=0)
    disk_used = Column(Integer, nullable=False, default=0)
    disk_quota_supported = Column(Boolean, nullable=False, default=sql.false(),
                                  server_default=sql.false())
    runtimes = Column(JSONEncodedList, nullable=True)
    capsule_runtimes = Column(JSONEncodedList, nullable=True)
    container_driver = Column(String(64), nullable=True)
    enable_cpu_pinning = Column(Boolean, nullable=False, default=sql.false(),
                                server_default=sql.false())


class PciDevice(Base):
    """Represents a PCI host device that can be passed through to instances."""

    __tablename__ = 'pci_device'
    __table_args__ = (
        Index('ix_pci_device_compute_node_uuid',
              'compute_node_uuid'),
        Index('ix_pci_device_container_uuid',
              'container_uuid'),
        Index('ix_pci_device_compute_node_uuid_parent_addr',
              'compute_node_uuid', 'parent_addr'),
        schema.UniqueConstraint(
            "compute_node_uuid", "address",
            name="uniq_pci_device0compute_node_uuid0address")
    )
    id = Column(Integer, primary_key=True)
    uuid = Column(String(36))
    compute_node_uuid = Column(String(36), ForeignKey('compute_node.uuid'),
                               nullable=False)

    # physical address of device domain:bus:slot.func (0000:09:01.1)
    address = Column(String(12), nullable=False)

    vendor_id = Column(String(4), nullable=False)
    product_id = Column(String(4), nullable=False)
    dev_type = Column(String(8), nullable=False)
    dev_id = Column(String(255))

    # label is abstract device name, that is used to unify devices with the
    # same functionality with different addresses or host.
    label = Column(String(255), nullable=False)

    status = Column(String(36), nullable=False)
    # the request_id is used to identify a device that is allocated for a
    # particular request
    request_id = Column(String(36), nullable=True)

    extra_info = Column(Text)

    container_uuid = Column(String(36))

    numa_node = Column(Integer, nullable=True)

    parent_addr = Column(String(12), nullable=True)
    container = orm.relationship(Container, backref="pci_device",
                                 foreign_keys=container_uuid,
                                 primaryjoin='and_('
                                 'PciDevice.container_uuid == Container.uuid)')


class ContainerAction(Base):
    """Represents a container action.

    The intention is that there will only be one of these pre user request. A
    lookup by(container_uuid, request_id) should always return a single result.
    """

    __tablename__ = 'container_actions'
    __table_args__ = (
        Index('container_uuid_idx', 'container_uuid'),
        Index('request_id_idx', 'request_id')
    )

    id = Column(Integer, primary_key=True, nullable=False)
    action = Column(String(255))
    container_uuid = Column(String(36),
                            ForeignKey('container.uuid', ondelete='CASCADE'),
                            nullable=False)
    request_id = Column(String(255))
    user_id = Column(String(255))
    project_id = Column(String(255))
    start_time = Column(DateTime, default=timeutils.utcnow)
    finish_time = Column(DateTime)
    message = Column(String(255))
    container = orm.relationship(
        "Container", backref="container_actions",
        foreign_keys=container_uuid,
        primaryjoin='and_(ContainerAction.container_uuid == Container.uuid)'
    )


class ContainerActionEvent(Base):
    """Track events that occur during an ContainerAction."""
    __tablename__ = 'container_actions_events'
    __table_args__ = ()

    id = Column(Integer, primary_key=True, nullable=False)
    event = Column(String(255))
    action_id = Column(Integer,
                       ForeignKey('container_actions.id', ondelete='CASCADE'),
                       nullable=False)
    start_time = Column(DateTime, default=timeutils.utcnow)
    finish_time = Column(DateTime)
    result = Column(String(255))
    traceback = Column(Text)
    details = Column(Text)


class Quota(Base):
    """Represents a single quota override for a project

    If there is no row for a given project id and resource, then the
    default for the quota class is used. If there is no row for a
    given quota class and resource, then the default for the deployment
    is used. If the row is present but the hard limit is None then the
    resource is unlimited.
    """

    __tablename__ = 'quotas'
    __table_args__ = (
        schema.UniqueConstraint(
            'project_id', 'resource',
            name='uniq_quotas0project_id0resource'),
    )
    id = Column(Integer, primary_key=True, nullable=False)
    project_id = Column(String(255), index=True)
    resource = Column(String(255), nullable=False)
    hard_limit = Column(Integer)


class QuotaClass(Base):
    """Represents a single quota override for a quota class

    If there is no row for a given quota class and resource, then the
    default for the deployment is used. If the row is present but the
    hard limit is None, then the resource is unlimited.
    """

    __tablename__ = 'quota_classes'
    __table_args__ = (
        Index('quota_classes_class_name_idx', 'class_name'),
    )
    id = Column(Integer, primary_key=True, nullable=False)
    class_name = Column(String(255))
    resource = Column(String(255))
    hard_limit = Column(Integer)


class QuotaUsage(Base):
    """Respents the current usage for a given resource."""

    __tablename__ = 'quota_usages'
    id = Column(Integer, primary_key=True)

    project_id = Column(String(255), index=True)
    resource = Column(String(255), nullable=False)

    in_use = Column(Integer, nullable=False)
    reserved = Column(Integer, nullable=False)

    @property
    def total(self):
        return self.in_use + self.reserved

    until_refresh = Column(Integer, nullable=True)


class QuotaLock(Base):
    """A row for each project, written by whatever takes from its quota.

    Counting what a project has and adding to it have to be one step. The
    write makes them one: a second request waits for the row, and on
    another node of a Galera cluster, where row locks are not seen, it is
    the one that fails to commit and is run again.
    """

    __tablename__ = 'quota_locks'
    project_id = Column(String(255), primary_key=True)
    serial = Column(BigInteger, nullable=False, default=0)


class QuotaReservation(Base):
    """What a container is being resized to, until its record says so.

    The absolute size and not the difference: once the record holds it,
    the reservation adds nothing. It expires, so an operation that was
    lost takes nothing from the project for good.
    """

    __tablename__ = 'quota_reservations'
    id = Column(Integer, primary_key=True, nullable=False)
    project_id = Column(String(255), index=True, nullable=False)
    container_uuid = Column(String(36), nullable=False)
    cpu = Column(Float, nullable=True)
    memory = Column(Integer, nullable=True)
    expires_at = Column(DateTime, nullable=False)


class Network(Base):
    """Represents a network. """

    __tablename__ = 'network'
    __table_args__ = (
        schema.UniqueConstraint('uuid', name='uniq_network0uuid'),
        schema.UniqueConstraint('neutron_net_id', 'host',
                                name='uniq_network0neutron_net_id_host'),
        table_args()
    )
    id = Column(Integer, primary_key=True)
    name = Column(String(255))
    neutron_net_id = Column(String(255))
    host = Column(String(255))
    network_id = Column(String(255))
    project_id = Column(String(255))
    user_id = Column(String(255))
    uuid = Column(String(36))


class Registry(Base):
    """Represents a registry. """

    __tablename__ = 'registry'
    __table_args__ = (
        schema.UniqueConstraint('uuid', name='uniq_registry0uuid'),
        table_args()
    )
    id = Column(Integer, primary_key=True)
    project_id = Column(String(255))
    user_id = Column(String(255))
    uuid = Column(String(36))
    name = Column(String(255))
    domain = Column(String(255), nullable=False)
    username = Column(String(255))
    password = Column(String(255))


class ImageDigest(Base):
    """What a tenant's image name stood for when it was last pulled. """

    __tablename__ = 'image_digest'
    __table_args__ = (
        schema.UniqueConstraint(
            'project_id', 'architecture', 'image_key',
            name='uniq_image_digest0project_id0architecture0image_key'),
        table_args()
    )
    id = Column(Integer, primary_key=True)
    project_id = Column(String(255), nullable=False)
    architecture = Column(String(32), nullable=False)
    # The SHA-256 of image. A database that compares text without its case
    # would take the tags V1 and v1 for one.
    image_key = Column(String(64), nullable=False)
    image = Column(String(512), nullable=False)
    digest = Column(String(255), nullable=False)
