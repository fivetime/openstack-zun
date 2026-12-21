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

"""A new interface says which address is its own, to those who knew another.
"""

import socket
import struct
from unittest import mock

from zun.cni import announce
from zun.cni.binding import base as b_base
from zun.tests import base

MAC = 'fa:16:3e:01:02:03'
RAW = bytes.fromhex('fa163e010203')


class FramesTest(base.TestCase):

    def test_an_ipv4_address_is_a_gratuitous_arp_request(self):
        frame = announce.frame_for(MAC, '10.0.0.7')

        self.assertEqual(b'\xff' * 6 + RAW + b'\x08\x06', frame[:14])
        hw, proto, hlen, plen, op = struct.unpack('!HHBBH', frame[14:22])
        self.assertEqual((1, 0x0800, 6, 4, 1), (hw, proto, hlen, plen, op))
        mine = socket.inet_aton('10.0.0.7')
        # Sender and target are the one address: nobody is asked.
        self.assertEqual(RAW + mine + b'\xff' * 6 + mine, frame[22:42])

    def test_an_ipv6_address_is_an_unsolicited_advertisement(self):
        frame = announce.frame_for(MAC, 'fd00::7')

        self.assertEqual(bytes.fromhex('333300000001') + RAW + b'\x86\xdd',
                         frame[:14])
        ip6, icmp = frame[14:54], frame[54:]
        self.assertEqual(58, ip6[6])
        # A neighbour takes it only from the link itself.
        self.assertEqual(255, ip6[7])
        self.assertEqual(len(icmp), struct.unpack('!H', ip6[4:6])[0])
        mine = socket.inet_pton(socket.AF_INET6, 'fd00::7')
        self.assertEqual(mine, ip6[8:24])
        self.assertEqual(socket.inet_pton(socket.AF_INET6, 'ff02::1'),
                         ip6[24:40])
        self.assertEqual(136, icmp[0])
        # Override, and neither router nor solicited.
        self.assertEqual(0x20, icmp[4])
        self.assertEqual(mine, icmp[8:24])
        self.assertEqual(b'\x02\x01' + RAW, icmp[24:32])
        # What a receiver computes over the pseudo header comes to zero.
        pseudo = ip6[8:40] + struct.pack('!IxxxB', len(icmp), 58)
        self.assertEqual(0, announce._checksum(pseudo + icmp))


class SendingTest(base.TestCase):

    def setUp(self):
        super().setUp()
        self.sent = []
        opened = mock.patch.object(announce, '_socket_in')
        self.socket = opened.start().return_value
        self.socket.send.side_effect = self.sent.append
        self.addCleanup(opened.stop)
        sleep = mock.patch.object(announce.time, 'sleep')
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_each_address_is_said_and_said_again(self):
        announce._say('/ns', 'eth0', MAC, ['10.0.0.7', 'fd00::7'])

        once = [announce.frame_for(MAC, '10.0.0.7'),
                announce.frame_for(MAC, 'fd00::7')]
        self.assertEqual(once * len(announce.AT), self.sent)
        self.socket.close.assert_called_once_with()

    def test_an_interface_that_went_away_ends_it_quietly(self):
        self.socket.send.side_effect = OSError('gone')

        announce._say('/ns', 'eth0', MAC, ['10.0.0.7'])

        self.socket.close.assert_called_once_with()

    def test_a_socket_that_cannot_be_opened_fails_nothing(self):
        announce._socket_in.side_effect = OSError('no such namespace')

        announce.addresses('/ns', 'eth0', MAC, ['10.0.0.7'], wait=True)

    def test_the_binding_announces_what_it_configured(self):
        vif = {'network': {'subnets': [
            {'cidr': {'version': 4, 'prefixlen': 24}, 'routes': [],
             'ips': [{'address': '10.0.0.7'}]}]}}
        ipdb = mock.MagicMock()
        ipdb.__enter__.return_value = ipdb
        iface = ipdb.interfaces.__getitem__.return_value
        iface.__enter__.return_value = iface
        iface.__getitem__.side_effect = {'address': MAC}.__getitem__
        with mock.patch.object(b_base, 'get_ipdb', return_value=ipdb), \
                mock.patch.object(announce, 'addresses') as said:
            b_base._configure(vif, 'eth0', '/ns', False)

        said.assert_called_once_with('/ns', 'eth0', MAC, ['10.0.0.7'])
