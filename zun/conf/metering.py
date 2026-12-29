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

from oslo_config import cfg

metering_group = cfg.OptGroup(
    name='metering',
    title='Metering Options',
    help='What a node leaves for a collector that runs beside this service '
         'and does not ask it anything')

metering_opts = [
    cfg.StrOpt('record_dir',
               help="""
A directory on the node in which zun-compute keeps one small JSON file for
each container and capsule the node holds: whose it is, what was allocated to
it and its state, as ``GET /v1/hosts/{host}/stats`` describes it, without a
reading. A collector on the node reads the files, so what tenants hold goes on
being sampled while zun-compute is stopped; nothing of a tenant's own is in
them. They are readable by any user of the node and must not be mounted into
a tenant's container.

Name one on a file system that a reboot empties, such as below ``/run`` of the
host: after a reboot the files are of before it, and are right again only once
zun-compute has compared them with the database. Left on a disk they would be
read meanwhile, for containers that may have been moved to another node while
this one was down. Restarting zun-compute alone leaves them where they are.

Nothing is written when this is not set.
"""),
    cfg.IntOpt('record_interval',
               default=60, min=10,
               help="""
How often, in seconds, the files are compared with the database: what is
missing is written, what is no longer on the node is removed. Changes made by
this service are written as they are made; this catches those made elsewhere.
"""),
]


def register_opts(conf):
    conf.register_group(metering_group)
    conf.register_opts(metering_opts, group=metering_group)


def list_opts():
    return {metering_group: metering_opts}
