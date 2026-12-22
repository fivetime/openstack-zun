# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from oslo_config import cfg

image_cache_group = cfg.OptGroup(
    name='image_cache',
    title='Image Cache Options',
    help='Pulling the images of capsules through a Harbor project of the '
         'tenant that owns them')

image_cache_opts = [
    cfg.StrOpt('controller_url',
               help="""
URL of the oci-omnirelay controller, without a path, for example
``https://omnirelay-controller.example.com``. It names the Harbor project a
tenant's images are cached in and the robot account to pull them with.

When this is not set, nodes pull images from the registry their names say, and
the pull policy of a capsule's container has no effect: its image is always
pulled.

Set it for the API as well as for every node. The API then lets any tenant
choose the pull policy of a container, which is safe only where every node has
this option, and those that run capsules use the ``cri`` capsule driver:
anything else judges the policy by the images on the node, which tenants share.
"""),
    cfg.BoolOpt('containers',
                default=True,
                help="""
Whether containers created through the Container API pull through the cache
as well. Capsules do whenever ``controller_url`` is set.

Turn it off to move capsules first, while what the containers' images are
named by still has to be moved to the tenants' own Harbor projects: with it
off they pull from the registry their names say, as without a controller, and
the API keeps their pull policy for those the policy rule allows.
"""),
    cfg.DictOpt('former_cache_projects',
                default={},
                help="""
Projects of the same Harbor that images were pulled through before, and the
registry behind each, for example ``cache-dockerhub:docker.io``. An image named
by such a project is pulled through the tenant's own instead, so that a
container created before can be rebuilt.
"""),
    cfg.ListOpt('former_push_prefix',
                default=[],
                help="""
What came before the project ID in the names of the Harbor projects a tenant
pushed to before, for example ``team-``; more than one where the project was
renamed more than once. An image named by such a project is taken from the one
the controller names instead. Only the tenant's own: that of another project is
refused as ever.
"""),
    cfg.StrOpt('cafile',
               help='CA certificates to verify the controller and Harbor '
                    'with, besides those trusted anyway: the controller can '
                    'have a certificate of an internal CA while Harbor has a '
                    'public one.'),
    cfg.IntOpt('ready_timeout',
               default=60, min=0,
               help='How long, in seconds, a pull waits for the Harbor '
                    'project of a tenant to be made.'),
    cfg.IntOpt('sync_timeout',
               default=10, min=0,
               help='How long, in seconds, a pull waits for a credential '
                    'that was just registered to reach the relay. The image '
                    'is pulled afterwards either way.'),
    cfg.IntOpt('store_after',
               default=180, min=0,
               help='How long, in seconds, after a pull the tenant\'s Harbor '
                    'project is checked for the image. Harbor stores what '
                    'passes through a cache project only once its layers '
                    'have, and a node that had them asks for the manifest '
                    'alone: if it is not stored by then, the layers are read '
                    'through Harbor once, which costs the image\'s size in '
                    'traffic.'),
]


def register_opts(conf):
    conf.register_group(image_cache_group)
    conf.register_opts(image_cache_opts, group=image_cache_group)


def list_opts():
    return {image_cache_group: image_cache_opts}
