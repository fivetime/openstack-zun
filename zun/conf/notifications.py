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


notifications_group = cfg.OptGroup(
    name='notifications',
    title='Notifications options',
    help="""
Which notifications zun sends, in addition to where oslo.messaging sends
them ([oslo_messaging_notifications]).
""")

# The same two options nova has, with the same meaning, so a deployment that
# reads nova's versioned notifications can read zun's from the same topic.
notifications_opts = [
    cfg.StrOpt(
        'notification_format',
        default='unversioned',
        choices=[
            ('both', 'Both the legacy unversioned and the new versioned '
                     'notifications are emitted'),
            ('versioned', 'Only the new versioned notifications are '
                          'emitted'),
            ('unversioned', 'Only the legacy unversioned notifications are '
                            'emitted'),
        ],
        help="""
Specifies which notification format shall be emitted.

The unversioned notifications are plain dicts on the topics set in
[oslo_messaging_notifications]; the versioned ones carry an
oslo.versionedobjects payload (``zun_object.name``, ``zun_object.version``,
``zun_object.data``) on ``versioned_notifications_topics``.
"""),
    cfg.ListOpt(
        'versioned_notifications_topics',
        default=['versioned_notifications'],
        help="""
Specifies the topics for the versioned notifications.

The legacy unversioned notifications go to the topics set in
[oslo_messaging_notifications] and are not affected by this.
"""),
]


def register_opts(conf):
    conf.register_group(notifications_group)
    conf.register_opts(notifications_opts, group=notifications_group)


def list_opts():
    return {notifications_group: notifications_opts}
