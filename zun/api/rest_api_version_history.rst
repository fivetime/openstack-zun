REST API Version History
========================

This documents the changes made to the REST API with every
microversion change. The description for each version should be a
verbose one which has enough information to be suitable for use in
user documentation.

1.1
---

  This is the initial version of the v1.1 API which supports
  microversions. The v1.1 API is from the REST API users's point of
  view exactly the same as v1.0 except with strong input validation.

  A user can specify a header in the API request::

    OpenStack-API-Version: <version>

  where ``<version>`` is any valid api version for this API.

  If no version is specified then the API will behave as if a version
  request of v1.1 was requested.

1.2
---

  Add a new attribute 'nets' to the request to create a container.
  Users can use this attribute to specify one or multiple networks for
  the container. Each network could specify the neutron network, neutron
  port, or a v4/v6 IP address. For examples::

    [{'port': '1234567'}]
    [{'v4-fixed-ip': '127.0.0.1'}]
    [{'network': 'test'}]
    [{'network': 'test2'}]
    [{'v6-fixed-ip': '2f:33:45'}]

1.3
---

  Add 'auto_remove' field for creating a container.
  With this field, the container will be automatically removed if it exists.
  The new one will be created instead.

1.4
---

  Add host list api.
  Users can use this api to list all the zun compute hosts.
  Add get host api
  Users can use this api to get details of a zun compute host.

1.5
---

  Add a new attribute 'runtime' to the request to create a container.
  Users can use this attribute to choose runtime for their containers.
  The specified runtime should be configured by admin to run with Zun.
  The default runtime for Zun is runc.

1.6
---

  Add detach a network from a container api.
  Users can use this api to detach a neutron network from a container.

1.7
---

  Disallow non-admin users to force delete containers
  Only Admin User can use "delete --force" to force delete a container.

1.8
---

  Add attach a network to a container.
  Users can use this api to attach a neutron network to a container.

1.9
---

  Add a new attribute 'hostname' to the request to create a container.
  Users can use this attribute to specify container's hostname.

1.10
----

  Make container delete API async. Delete operation for a container
  can take long time, so making it async to improve user experience.

1.11
----

  Add a new attribute 'mounts' to the request to create a container.
  Users can use this attribute to specify one or multiple mounts for
  the container. Each mount could specify the source and destination.
  The source is the Cinder volume id or name, and the destination is
  the path where the file or directory will be mounted in the container.
  For examples:

    [{'source': 'my-vol', 'destination': '/data'}]

1.12
----

  Add a new attribute 'stop' to the request to delete containers.
  Users can use this attribute to stop and delete the container without
  using the --force option.

1.13
----

  Add a new api for a list of networks on a container.
  Users can use this api to list up neutron network on a container.

1.14
----

  Remove the container rename endpoint (POST /containers/<container>/rename).
  The equivalent functionality is re-introduced by the patch endpoint
  (PATCH /containers/<container>). To rename a container, users can send
  a request to the endpoint with the data in the following form:

    {'name': '<new-name>'}

1.15
----

  Remove the APIs for adding/removing security group to/from a container.
  These APIs are removed because they are proxy APIs to Neutron.

1.16
----

  Modify restart_policy to capsule spec content to align with Kubernetes.

1.17
----

  Add parameter ``port`` to the network_detach API. This allow users to
  detach a container from a neutron port.

1.18
----

  Modify the response of network_list
  (GET /v1/containers/{container_ident}/network_list) API. The normal response
  will be something like::

    {
        "networks": [
            {
                "port_id": "5be06e49-70dc-4984-94a2-1b946bb136fb",
                "net_id": "7e6b5e1b-9b44-4f55-b4e3-16a1ead98161",
                "fixed_ips" [
                    "ip_address": "30.30.30.10",
                    "version": 4,
                    "subnet_id": "ae8d7cce-859e-432f-8a33-d7d8834ccd14"
                ]
            }
        ]
    }

1.19
----

  Introduce an API endpoint for resizing a container, such as changing the
  CPU or memory of the container.

1.20
----

  Convert type of 'command' from string to list

1.21
----

  Support privileged container

1.22
----

  Add healthcheck to container create

1.23
----

  Add support for file injection when creating a container.
  The content of the file is sent to Zun server via parameter 'mounts'.

1.24
----

  Add a parameter 'exposed_ports' to the request of creating a container.
  This parameter is of the following form:

    "exposed_ports": { "<port>/<protocol>: {}" }

  where 'port' is the container's port and 'protocol' is either 'tcp' or 'udp'.
  If this parameter is specified, Zun will create a security group and open
  the exposed port. This parameter cannot be used together with the
  'security_groups' parameter because Zun will manage the security groups of
  the container.

1.25
----

  The get_archive endpoint returns a encoded archived file data by using
  Base64 algorithm.
  The put_archive endpoint take a Base64-encoded archived file data as input.

1.26
----

  Introduce Quota support API

1.27
----

  Introduce API for deleting network. By default, this is an admin API.

1.28
----

  Add a new attribute 'cpu_policy'.
  Users can use this attribute to determine which CPU policy the container uses.

1.29
----

  Add a new attribute 'enable_cpu_pinning' to 'host' resource.

1.30
----

  Introduce API endpoint for create/read/update/delete private registry.

1.31
----

  Add 'registry_id' to container resource.
  This attribute indicate the registry from which the container pulls images.

1.32
----

  Make capsule deletion asynchronized.
  API request to delete a capsule will return without waiting for the
  capsule to be deleted.

1.33
----

  Add 'finish_time' to container action resource.
  If the action is finished, 'finish_time' shows the finish time.
  Otherwise, this field will be None.

1.34
----

  Add 'init_containers' to capsule.
  This field contains a list of init_container information.

1.35
----

  Support processing 'ports' field in capsule's container.
  Users can leverage this field to open ports of a container.
  For example::

    spec:
      containers:
      - image: "nginx"
        ports:
        - containerPort: 80
          protocol: TCP

1.36
----

  Add 'tty' to container.
  This field indicate if the container should allocate a TTY for itself.

1.37
----

  Add 'tty' and 'stdin' to capsule.
  Containers in capsule can specify these two fields.

1.38
----

  Add 'annotations' to capsule.
  This field stores metadata of the capsule in key-value format.

1.39
----

  Add 'host' parameter on POST /v1/containers.
  This field is used to request a host to run the container.

1.40
----

  Add 'entrypoint' parameter on POST /v1/containers.
  This field is used to overwrite the default ENTRYPOINT of the image.

1.41
----

  Add exit_code to the container -- what its process returned.

1.42
----

  Filter the container list by label.

1.43
----

  Follow a container's logs instead of reading them once.

1.44
----

  Add started_at to the container -- when its current run began.

1.45
----

  Let a capsule template name its runtime, availability zone,
  architecture and security groups.

1.46
----

  Report a capsule's network counters beside its container stats.

1.47
----

  Add size_rw and size_measured_at to the container: what it has
  written over its image, as last reported by its host Superseded by
  1.55, which measures when asked.

1.48
----

  Add ?raw=true to container stats: the counters themselves, before
  anything is computed from them.

1.49
----

  Add health to the container: the runtime's verdict on its
  healthcheck (starting, healthy, unhealthy), which a caller waiting
  for a dependency to be ready has to be able to read.

1.50
----

  Add user to the container: which user its process runs as. Without
  it a container that asked to drop to an unprivileged user ran as
  root, and nothing said so.

1.51
----

  Add exposed_ports to the container response: the ports it declares
  it listens on. A declaration, as docker's --expose is; it opens
  nothing.

1.52
----

  Add read_only to a mount: the attachment is bound read-only. Without
  it a file handed in as a secret could be rewritten by the container,
  and grown until the node's disk was full.

1.53
----

  Add create-time options docker has: extra_hosts, dns_options,
  ulimits, shm_size (MiB), read_only (the rootfs), init, group_add,
  oom_score_adj, tmpfs, and healthcheck start_period and disable. A
  driver that cannot apply one refuses the create rather than dropping
  it.

1.54
----

  Add an environment value of null (the image's variable is removed);
  commit message, author, changes and pause; stop signal; execute
  detach; put_archive copy_uidgid and no_overwrite_dir_non_dir; a
  contents mount's mode, uid and gid; and [volume] max_contents_size.

1.55
----

  Stop reporting usage on a schedule. size_rw and size_measured_at are
  measured when asked (size=true on list and show) and are null
  otherwise; raw stats are read from the node when asked, with
  interval (1-5 s) for two readings that far apart. Nothing is kept
  from reports any more.

1.56
----

  Add GET /v1/hosts/{host}/stats: a reading of every container,
  capsule and (asked for) capsule container on a host in one call,
  with owner, allocation and type; a capsule container names its
  capsule and says its allocation is counted there. Policy host:stats,
  admin or the service role.

1.57
----

  Execute takes timeout: seconds to wait for a run command, up to
  [api] max_execute_timeout (300 by default). The RPC waits that long
  plus a margin rather than the global rpc_response_timeout. Without
  it, [docker] execute_timeout or [container_driver] cri_exec_timeout
  as before.

1.58
----

  A command run and waited for (execute run=true, and the capsule
  execute) answers stdout and stderr apart, beside output, with
  stdout_encoding/stderr_encoding (utf-8, or base64 for bytes that are
  not UTF-8, which used to fail the request), and
  output_truncated/output_replaced naming the streams cut at [compute]
  exec_output_limit or not UTF-8. The X-Zun-Output-Truncated and
  X-Zun-Output-Replaced headers say the same to callers of any
  version.

1.59
----

  Execute stream=true (with run=true, not interactive or detach)
  starts nothing and waits for nothing: it answers an exec_id and a
  proxy_url at once, and the command starts when a websocket client
  connects there (v5.channel.k8s.io frames: 0 stdin, 1 stdout, 2
  stderr, 3 a Status at the end, 255 to close stdin). stdin=true opens
  stdin. timeout, if given, is enforced by the proxy. The capsule
  execute takes the same.

1.60
----

  A host reports capsule_runtimes beside runtimes: the runtimes a
  capsule can name there, which come from the capsule driver
  (containerd's CRI handlers) rather than the container driver
  (dockerd's daemon.json), and which the scheduler now places a
  capsule's runtime by. null for a host whose zun-compute has not
  reported them yet; such a host is judged by runtimes.

1.61
----

  A capsule's initContainers are held to the same fields as its
  containers, and securityContext takes privileged, allowed by the
  capsule:create:privileged policy rule (admin by default).

1.62
----

  An init container takes restartPolicy: Always, which makes it a
  native sidecar, as in a pod. A failed init container under OnFailure
  or Always is run again with back-off instead of failing the capsule.

1.63
----

  Add 'labels' parameter on PATCH /v1/containers/{id}. The labels given
  replace those of the container, whatever its state. They are the labels
  the API answers, filters and meters by; the copy the container runtime
  was given when the container was created is not changed. A request with
  'labels' is refused by an older version.

1.64
----

  Add 'volume_type' to a mount of POST /v1/containers: the Cinder volume
  type, by name or ID, that a volume made from a 'size' is made with.
  Without it the volume is of Cinder's default type, as before. A type
  Cinder does not have is refused with 400 and nothing is left behind. A
  mount that names an existing volume ('source') or is of type 'bind' is
  refused with it, and so is a request of an older version.

1.65
----

  Add ``restart_count``, ``oom_killed`` and ``finished_at`` to the
  container.

  What a runtime does to a container by itself was read by nothing: a
  container restarted under its policy said nothing of how often, one
  ended for want of memory looked like any other that returned 137, and
  the moment a process ended could only be had as the moment somebody
  looked.

  ``restart_count`` is the runtime's own count. ``oom_killed`` is true
  when the runtime says the process was ended for want of memory, false
  when it says it was not, and null where it cannot tell -- a container
  in its own virtual machine runs out of memory inside it, where the
  node's runtime does not see. ``finished_at`` is when the process last
  ended, null for one that never has.

1.66
----

  Add ``health_log`` and ``failing_streak`` to the container.

  ``health`` says how a container's healthcheck stands and nothing of
  why: an unhealthy container could not be asked what its check had
  printed. ``health_log`` is the last five checks, oldest first, each
  with ``start`` and ``end`` (when it ran), ``exit_code`` (what it
  returned) and ``output`` (what it printed, to 4096 characters).
  ``failing_streak`` is how many in a row have failed. Both are null for
  a container with no healthcheck, and are as of the last time the
  container was looked at: a ``show`` looks, and so does the node once a
  minute and whenever the verdict changes.

1.67
----

  Add ``stream`` to the attach of a container.

  The websocket an attach answers with is the runtime's own, and carries
  bytes each way and nothing else: a client whose input has ended cannot
  say so without closing it, and closing it gives up the output. A
  command that reads its input to the end -- ``tar xf -`` -- then waits
  for as long as the client holds on, and what it prints afterwards has
  nowhere to go. ``GET /containers/{id}/attach?stream=true`` answers
  ``proxy_url`` and ``protocol`` as a streamed exec does (1.59): the same
  proxy, token and framing, with the channel that ends the input. The
  output arrives as standard output and standard error apart for a
  container without a terminal; the session ends with a Status carrying
  the container's exit code. A client that leaves does not stop the
  container. With ``logs=true`` as well, the stream begins with what the
  container has written so far: for a client that could only attach once
  the container was running, and would have missed its first lines.

1.68
----

  Add ``tty``, ``user`` and ``workdir`` to a streamed execute, and
  ``environment`` to its body.

  A streamed command (1.59) was given pipes and nothing else: a shell
  started that way prints no prompt, and an editor refuses to start.
  With ``tty=true`` it is run on a terminal, and its output arrives as
  one stream, as a terminal's does. The terminal is sized with
  ``execute_resize`` and the ``exec_id`` answered. ``user`` is who the
  command runs as -- a name or a number, with a group after a colon --
  and ``workdir`` the directory it starts in. The request's body may be
  ``{"environment": {"NAME": "value"}}``: variables set for the command
  over those of the container. In the body and not the address, which
  is written to logs. All four are refused without ``stream=true``.

1.69
----

  Add ``restart_policy`` to the update of a container.

  A restart policy could be given only when a container was created;
  changing it meant making the container again. ``PATCH
  /v1/containers/{id}`` takes ``restart_policy`` in the form the create
  does -- ``{"Name": "unless-stopped"}``, with ``MaximumRetryCount`` for
  ``on-failure`` -- and the runtime acts on the new policy from then on,
  whether the container is running or not. ``null`` and ``{"Name":
  "no"}`` both mean none. A container created to be removed when it
  stops is refused any other policy.

1.70
----

  Attach to a container as a stream before it is started.

  ``GET /v1/containers/{id}/attach?stream=true`` (1.67) was refused
  unless the container was running, so what it wrote between its start
  and the attach was lost: the first prompt of a shell, and everything
  a short command said. It is now answered for a container in
  ``Created`` or ``Stopped`` as well. The runtime is attached to before
  the websocket's upgrade is answered, so a client that starts the
  container after that misses nothing, and is given nothing an earlier
  run wrote. An attach that is not a stream still needs a running one.

1.71
----

  Size the terminal of a container before it is started.

  ``POST /v1/containers/{id}/resize`` was refused unless the container
  was running, and a start is answered seconds after the process began.
  A program that reads the size of its terminal as it begins found none.
  The resize is now taken for a container in ``Created`` or ``Stopped``
  as well: the size is kept on its node, and set as the container starts.

  A container in ``Restarting`` can be stopped, whatever the version
  asked for. Only one in ``Running`` could, so a container its restart
  policy kept starting could not be stopped between two runs.

1.72
----

  Attach a volume when its container starts.

  A mount of ``POST /v1/containers`` that gives a volume as ``source`` can
  set ``attach_at_start``. The volume is then attached by the container's
  first start (or restart) and not by its create, so it may be attached to
  another container until then: a container can be made to take the place
  of one that still runs. A start whose volume something else holds is
  refused with 400, unless the holder is being deleted, which the node
  waits for. A start that could not attach a volume leaves the container
  in ``Created`` with the reason, to be started again. Once attached, the
  volume is held until the container is deleted, as before.

1.73
----

  Bound what a container of a capsule can store, and mount part of a volume.

  ``resources.requests`` of a container in a capsule template takes
  ``disk``, in GiB: the size of the writable layer of its root filesystem.
  Without it the default of the node applies, as it does for a container.

  A ``volumeMounts`` entry takes ``subPath``: a directory or a file in the
  volume, relative to its root, to be mounted in place of the whole. A
  directory that is not there is made. It applies to ``emptyDir`` and
  ``cinder`` volumes, on a node that keeps them inside the VM of the
  capsule.

  ``readOnly`` of a ``volumeMounts`` entry was accepted and ignored. The
  mount is now read-only, whatever the version asked for.

1.74
----

  A container's ``command`` and ``args`` in a capsule template are those
  of a pod. ``command`` takes the place of the image's ``ENTRYPOINT`` and
  ``args`` of its ``CMD``, each on its own; a ``command`` without
  ``args`` runs without the ``CMD``. Before 1.74 both went in place of the
  ``CMD``, one after the other, so an image with an ``ENTRYPOINT`` ran it
  with the ``command`` as arguments.

1.75
----

  A container in a capsule template takes ``registry``: the name or UUID of
  a registry of the same project, whose user name and password its image is
  pulled with, as a container's does since 1.31. They are sent only to the
  host in the ``domain`` of the registry, and read again for every pull, a
  restart's included. A registry that a container names cannot be deleted.

1.76
----

  The quotas of a project, and of a quota class, have two more resources.
  Both take ``-1`` for no limit.

  ``image_size``: the size in GiB an image may have for a container of the
  project to run it, as the sum of its compressed layers. It limits each
  image and not their sum, so its ``in_use`` is always 0. A container whose
  image is larger goes to ``Error`` with a ``status_reason`` that says so.

  ``image_pulls``: how many images each host pulls at the same time for the
  project. A pull over it waits for another on the host to end. The hosts
  count for themselves, so its ``in_use`` is always 0 as well. A change of
  either takes up to 30 seconds to reach a host.

1.77
----

  A mount of a container can be a share: ``{"type": "share", "source":
  <the ID of a Manila share>, "destination": <path>}``, with ``read_only``
  if it is to be. The share has to be one of the project, and is mounted
  from where Manila says it is exported. It is the same files in every
  container that mounts it, on whichever hosts they run.

  The container's own virtual machine mounts the share, so it has to run
  under a runtime that has one, on a host that is set up for it. A request
  that no host can serve is refused as one with no valid host is. ``size``,
  ``volume_type``, ``attach_at_start``, the I/O limits and the ``mode``,
  ``uid`` and ``gid`` of a file do not apply to a share and are refused
  with one. A share is not deleted with its container.

1.78
----

  A container's two streams, told apart where they were one.

  ``GET /v1/containers/{id}/attach?stream=true`` (1.67) is answered for a
  container made without input as well. It was refused, as the attach
  that carries bytes each way still is: such a container has nothing to
  type into. But its client was then left the session that follows the
  log, in which standard output and standard error are one, and the
  stream is the session that carries them apart. Nothing the client
  sends on it reaches the container.

  ``GET /v1/containers/{id}/logs?apart=true`` answers
  ``[[stream, text], ...]``: what was written, in the order it was
  written, each piece with ``stdout`` or ``stderr`` before it and
  neighbours of one stream joined. ``timestamps``, ``tail`` and ``since``
  mean what they do without it; ``follow``, and ``stdout`` or ``stderr``
  set to false, are refused with it. Left out, the answer is the one text
  it has always been, at this version as at any other.

1.79
----

  The ``spec`` of a capsule takes two more fields of a pod's.

  ``hostAliases``: ``[{"ip": <address>, "hostnames": [<name>, ...]}, ...]``,
  written to the ``/etc/hosts`` of its containers. At most 1024 names, of
  60000 bytes together with their addresses.

  ``dnsConfig``: ``{"options": [{"name": "ndots", "value": "5"}, {"name":
  "edns0"}]}``, the options of its resolver. At most 32; a ``value`` is a
  number and may be left out. Any other key of ``dnsConfig`` is refused.

  Both were ignored before. An older version refuses them.

1.80
----

  ``GET /v1/containers/<id>/get_archive`` takes ``stat_only=true``: ``stat``
  is what is at the path and ``data`` is empty. Nothing of it is read, however
  large.

  At every version, an archive larger than ``[compute] archive_max_mb`` is
  refused with 413. It was a 500 or a 504 before, after it had been read whole.

1.81
----

  Containers and capsules have ``host_status``, wherever they are shown, with
  the values nova uses:

  * ``UP``: the node reports.
  * ``MAINTENANCE``: it reports, and takes nothing new. What it has runs on.
  * ``UNKNOWN``: it has not been heard from, or has been since it was forced
    down. Whether the container runs is not known; it may well.
  * ``DOWN``: the node has been forced down, and has not been heard from for
    ``[DEFAULT]host_down_after`` seconds since (120); until then it is
    ``UNKNOWN``, as one forced down by mistake reports by then. ``forced_down`` is to be set only on a node proved to be off.
  * empty: the container is on no node.

  It differs from nova in two ways. A heartbeat ends ``DOWN``, although
  ``forced_down`` stays; and a disabled node that is silent is ``UNKNOWN``.

  ``container:get_one:host_status`` and ``capsule:get:host_status`` say who
  sees it: administrators and the owner. nova shows it to administrators only.

  ``GET /v1/services`` has ``fenced``, whether the node was forced down and is
  silent since, and ``fenced_at``, since when.

1.82
----

  ``GET /v1/containers`` and ``GET /v1/capsules`` take ``fields``, a list
  separated by commas of ``uuid``, ``name``, ``host``, ``status``,
  ``task_state``, ``project_id``, ``user_id``, ``created_at`` and
  ``updated_at``. Each entry of the answer then has those and ``uuid`` and
  nothing else, and nothing else is read: one query for a page, and none for
  the containers of a capsule. For a caller that lists everything to learn
  what exists. Paging, order, ``all_projects`` and the filters that are
  columns work as without it; ``labels`` and ``size`` are refused with it.

1.83
----

  ``GET /v1/capsules`` takes ``host``, the capsules on that host, and
  ``labels``, given as for containers: ``labels=k=v,other`` keeps those that
  carry ``k`` with the value ``v`` and carry ``other`` with any value. Labels
  are matched after a page is read, so a page can hold fewer than ``limit``
  and still have a ``next``; they are refused together with ``fields``.
  Before this version both were taken and ignored.

1.84
----

  ``GET /v1/services`` has ``cleaned``, whether the node since it last started
  has removed everything the records do not put on it, and ``moves_to_clean``,
  how many containers and capsules moved from it are still on it. With
  ``fenced`` they say when a node that was forced down may be let back: not
  fenced, cleaned, and nothing to clean.

  ``PUT /v1/services/force_down`` with ``forced_down`` false takes
  ``if_cleaned``: with it the flag is taken off only if those three hold, in
  one step with the check, and the answer is 409 otherwise. Taking the flag
  off is asked of the policy ``zun-service:clear_forced_down``, and setting it
  of ``zun-service:force_down`` as before; setting it, also when it is set
  already, makes the node not ``cleaned``.

1.85
----

  ``POST /v1/capsules/{id}/evacuate`` makes a capsule again on another host
  after its own lost power: on the same ports, so with the same addresses,
  with its volumes attached there and everything in it started anew. It is
  taken only from a host that was forced down and has not been heard from
  for ``[DEFAULT] host_down_after`` seconds. The answer is 202 and the move;
  asked again while the move is under way, it is the same move, and the move
  is taken on from wherever a step left it. ``host`` in the body names the
  host to make it on. ``DELETE`` on the same path gives the move up: what was
  made is unmade and the capsule ends as ``Error``; 404 when no move was ever
  asked for, 409 when it has been moved.

  A capsule that is not moved is answered 409, and ``errors[0].code`` says
  why: ``move.host-not-fenced``, ``move.fenced-too-recent`` (with
  ``retry_after`` seconds there and in ``Retry-After``), ``move.finished``,
  ``move.being-deleted``, ``move.no-compatible-host``, ``move.busy``.

  ``GET /v1/moves`` lists the moves: ``uuid``, ``resource_uuid``,
  ``resource_type``, ``source_host``, ``dest_host``, ``status`` (``claimed``,
  ``releasing``, ``scheduling``, ``rebuilding``, ``abandoning``; ended:
  ``done``, ``error``, ``abandoned``), ``reason``, ``detail``, ``created_at``,
  ``updated_at``, ``finished_at``, ``source_cleaned``. Filters:
  ``source_host``, ``dest_host``, ``status`` (several with commas),
  ``resource_type``, ``resource_uuid``; ``limit``, ``marker`` (a move's uuid),
  ``sort_key``, ``sort_dir``. Both are for administrators by default
  (``capsule:evacuate``, ``move:get_all``).

  A capsule has ``move_status``: ``moving`` while it is being made on another
  host, ``waiting`` when that cannot go on for now and will be tried again,
  ``failed`` when the move was given up or cannot be made and the capsule is
  the ``Error`` that left; null otherwise.

1.86
----

  Add ``client_token`` to the body of ``POST /v1/capsules``, beside
  ``template``: what the caller calls the capsule, at most 255 characters,
  unique in its project. A second request with the token of a capsule the
  project has is refused with 409, ``code``
  ``capsule.duplicate-client-token``, and the ``uuid`` of that capsule;
  nothing of the second is kept. The token is free again once the capsule is
  deleted. A capsule shows its ``client_token``, null when it was made
  without one.

1.87
----

  Add ``address_placeholders`` to a capsule's ``spec``: an object whose keys
  are marks of 32 lowercase hexadecimal digits the caller made up, and whose
  values say what each stands for, ``podIP`` (the capsule's first address) or
  ``podIPs`` (all of them, with commas). Where a mark is written in the value
  of a variable, in a command or in an argument of a container or an init
  container, the container is started with the address in its place. The
  addresses are the first of each family over the capsule's networks by name,
  IPv4 before IPv6. Probes and hooks are left as given. The capsule's record
  keeps the marks, which are not shown.

1.88
----

  Add ``failed_container`` to a capsule: the container or init container
  the capsule failed on when it was created, rebuilt, or made on another
  host after a move, by the ``name`` the template gave it. A container the
  template did not name is given by the name Zun shows it under, as is any
  container of a capsule made before this version. Null when what failed was
  not one container's -- the sandbox, the network, a volume, the scheduling
  -- and null again once the capsule runs. Each attempt writes what it found:
  a name does not outlive a later attempt that failed on something else.
  Containers are made in the order of the template, init containers first,
  and the first failure ends the attempt, so the one named is the first that
  failed and says nothing of those after it. While an init container or a
  sidecar is being tried again the capsule is still ``Creating``, and names
  it. ``status_reason`` is as before.

1.89
----

  Add ``terminationGracePeriodSeconds`` to a capsule's ``spec``: the seconds
  its containers are given to stop by themselves when the capsule is
  deleted. Each is asked to stop, with the signal its image names, and
  killed when the time is up; the main containers at once, each with the
  whole of the time, then the sidecars with what is left, the last started
  first, and none with less than 2 seconds. A capsule that asks for none is
  stopped as it always was, with no time at all. The node allows no more
  than its ``capsule_grace_period_max``.

  Add ``grace_period`` to the delete of a capsule, in seconds, which takes
  the place of what the template asked for. ``0`` asks the containers to
  stop and gives them 2 seconds; only a forced delete kills at once. A
  capsule that is already being stopped and is deleted again with a shorter
  time is stopped by that; a longer one changes nothing.

  Add ``lifecycle`` to a container of a capsule, and to an init container
  with ``restartPolicy: Always``, with ``preStop``: what is done before the
  container is stopped, either ``exec`` with a ``command`` run in the
  container or ``sleep`` with ``seconds``. It is done when the capsule is
  deleted and when the container is stopped for a probe that failed, before
  the container is asked to stop, and its time is part of what the container
  is given; it is not done for a container that ended by itself, nor with no
  time at all. One that fails keeps nothing back. A sidecar's begins with
  those of the main containers. An ``httpGet`` is not taken: nothing outside
  a capsule reaches it. A failure is counted in the container's
  ``healthcheck.k8s_lifecycle``: ``pre_stop_failures``, which only grows,
  ``pre_stop_failed_at`` and ``pre_stop_failure``, one of ``exited``,
  ``timeout`` and ``could-not-run``. What a hook printed is not kept.

  A capsule shows ``grace_period``: the seconds it will be given, which is
  what its template asked for or, where that is more,
  ``capsule_grace_period_max``; null for one that asked for none.

  ``lifecycle`` takes ``postStart`` as well, in the same form: what is done
  as soon as the container has started, before its start is reported and
  before the next container is made. It has no time limit of its own, and
  a delete does not wait for it. A container whose ``postStart`` fails is
  stopped, its ``preStop`` first. A capsule whose ``restartPolicy`` is
  ``Never`` then fails, with ``failed_container`` and the status reason
  ``PostStart hook of container <name> failed: <why>``; under another
  policy, and for a sidecar always, the container is restarted as one that
  ended, with its back-off, and its ``postStart`` is run again. A failure is
  counted as that of a ``preStop`` is: ``post_start_failures``,
  ``post_start_failed_at`` and ``post_start_failure``.

1.90
----

  Add ``host_heartbeat_interval`` to the listing of capsules, beside
  ``capsules``: the seconds between two heartbeats of the hosts the listed
  capsules are on, the longest among them. One who reads ``host_status``
  and waits before it takes a silent host for a failed one waits by this,
  and not by a number of its own. Each ``zun-compute`` records the interval
  it runs with (``service_heartbeat_interval``), so it is what the hosts
  do and not what the file of the answering ``zun-api`` says; a host that
  is silent keeps the number it last recorded.

  The number speaks for the page it comes with. It is left out when one of
  those hosts has not recorded one -- a ``zun-compute`` older than this --
  or has no service, when no listed capsule is on a host, and for a caller
  who may not see ``host_status``. Capsules that have no host yet do not
  count. A listing asked for with ``fields`` does not carry it.

  As with the other fields this fork adds, it is served to every version.

1.91
----

  Add ``mounts`` to a container shown by itself (``GET
  /v1/containers/{id}``): which volume it has at which path. One entry for
  each volume, with ``type`` (the volume provider), ``source`` (the id of
  the volume), ``destination`` (the path in the container), ``read_only``
  and ``auto_remove`` (whether the volume was made for the container and
  goes with it). A volume asked for by size alone is in the project's
  volumes under an id nothing else connected to its container. Files
  written into a container are not volumes and are not listed. The listing
  of containers does not carry it.

  As with the other fields this fork adds, it is served to every version.

1.92
----

  Add ``mounts`` to the listing of containers (``GET /v1/containers``), as
  1.91 added it to a container shown by itself. One query for the page. A
  listing asked for with ``fields`` does not carry it.

  A volume made for a container -- asked for by size alone, deleted with
  it -- may be given as ``source`` to another container, with
  ``attach_at_start``. It is then handed on: deleted with the last
  container that has it, and so not with the first. This is what a client
  does that replaces a container and keeps its data: it creates the new
  container with the old one's volume, deletes the old one and starts the
  new one. Before, the volume went with the old container. It is never left
  to nobody: it stays a volume made for a container.

  As with the other fields this fork adds, it is served to every version.

1.93
----

  ``attach_at_start`` of a mount applies to a volume made from a ``size``
  as well as to one given as ``source``. Such a volume is attached when
  its container starts and let go of when it stops, and so can be mounted
  by the container that takes the place of a stopped one. It stays the
  container's on record, and is deleted with the last container that has
  it.

