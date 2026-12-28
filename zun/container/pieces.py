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

"""What a container wrote, as pieces that each name their stream."""

STDOUT = 'stdout'
STDERR = 'stderr'


def gathered(pieces):
    """(stream, data) pairs as [[stream, data], ...], in their order.

    Neighbours of one stream are joined and empty ones left out: what is
    kept is where the output changed streams, which is all a reader of
    the two needs and far fewer pieces than lines.
    """
    apart = []
    for stream, data in pieces:
        if not data:
            continue
        if apart and apart[-1][0] == stream:
            apart[-1][1].append(data)
        else:
            apart.append([stream, [data]])
    # Joined once: a line at a time copied all that was before each line.
    return [[stream, b''.join(parts)] for stream, parts in apart]
