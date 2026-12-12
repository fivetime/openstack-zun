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
