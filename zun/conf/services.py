# -*- encoding: utf-8 -*-
#
# Copyright © 2012 eNovance <licensing@enovance.com>
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

from oslo_config import cfg


periodic_opts = [
    cfg.IntOpt('periodic_interval_max',
               default=60,
               help='Max interval size between periodic tasks execution in '
                    'seconds.'),
    cfg.IntOpt('service_down_time',
               default=180,
               help='Max interval size between periodic tasks execution in '
                    'seconds.'),
    cfg.IntOpt('service_heartbeat_interval',
               default=60,
               min=1,
               help="""
Seconds between two heartbeats of a service.

A service is taken to be down when it has been silent for
``service_down_time``, which is read by whoever judges it and has to be
the same on every one of them, and a few heartbeats long: at three, a
single late heartbeat calls no healthy host down. The heartbeat is one
update of one row, on a timer of its own.
"""),
    cfg.IntOpt('host_down_after',
               default=120,
               min=70,
               help="""
Seconds without a heartbeat, after a host was forced down, before it is DOWN.

A host that is forced down by mistake goes on reporting, once a minute, and
that ends what was said of it. Until it had the time to, the ``host_status``
of its containers is UNKNOWN: whoever makes a container again elsewhere on
DOWN would run it twice. A shorter time than the default does not allow for
one late heartbeat.
"""),
    cfg.IntOpt('probe_exec_overhead',
               default=2,
               help='Seconds allowed on top of a probe timeoutSeconds for '
                    'getting into the container and back. The probe timeout '
                    'bounds the command itself; without this margin an exec '
                    'is cut off at the same moment the command is, and a '
                    'healthy container reports failures at random.'),
    cfg.IntOpt('probe_check_interval',
               default=2,
               help='Seconds between checks for probes that are due. This is '
                    'the resolution of periodSeconds, not a period itself: a '
                    'probe asking for less than this gets this instead.'),
    cfg.IntOpt('sync_container_state_interval',
               default=60,
               help="""
Interval to sync container states between the database and the docker.

The interval that Zun checks the actual container state and
the state that Zun has recorded in its database. If they are inconsistent,
Zun will update the database according to the actual container state.

Possible values:
* 0: Will run at the default periodic interval.
* Any value < 0: Disables the option.
* Any positive integer in seconds.

"""),
]


ALL_OPTS = (periodic_opts)


def register_opts(conf):
    conf.register_opts(ALL_OPTS)


def list_opts():
    return {"DEFAULT": ALL_OPTS}
